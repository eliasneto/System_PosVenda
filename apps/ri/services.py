"""FEAT-008 (RF-16/17/18): monta a planilha de faturamento (RN-013) e o
corpo do e-mail enviados ao financeiro a partir dos itens do lado IXC +
observações do usuário — mantém a view enxuta (CLAUDE.md §11). FEAT-009
(RF-08/09/19): polling da resposta do financeiro na mesma caixa."""

import copy
import csv
import io
import logging
import os
import re
import unicodedata
import zipfile
from collections import OrderedDict, defaultdict
from datetime import datetime, time, timedelta
from datetime import timezone as dt_timezone
from decimal import Decimal, InvalidOperation
from email import message_from_bytes, policy
from email.header import decode_header
from email.utils import parseaddr
from urllib.parse import quote

import openpyxl
import requests
from django.conf import settings
from django.core.files.base import ContentFile
from django.db import transaction
from django.db.models import Count, DecimalField, F, Max, OuterRef, Prefetch, Q, Subquery, Sum
from django.utils import timezone
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from apps.auditoria.models import Auditoria
from apps.auditoria.services import registrar as auditar
from apps.core.email_tracking import extrair_codigo_complementar, extrair_primeiro_inep_rastreio
from apps.escolas.models import Escola

from .models import (
    Documento,
    EmailFinanceiroLog,
    EmailFinanceiroSync,
    FaturamentoComplementar,
    KitPadrao,
    LogRpaEace,
    NfCanceladaFinanceiro,
    PlanilhaEace,
    Ri,
    RiDivergencia,
    RiHistorico,
    RiItemIxc,
    RiItemRelatorioEace,
    _derivar_numero_access_points,
)

logger = logging.getLogger(__name__)


def _linhas_itens_ixc(ri):
    """RN-013: mesma origem de preço da planilha de faturamento — o
    catálogo `KitPadrao` (via `_resolver_catalogo_ixc`), nunca
    `RiItemIxc.valor_unitario` (nasce 0,00, RN-011). Sem isso o corpo do
    e-mail mostrava todo item e o total zerados."""
    escola = ri.escola
    linhas = [["Descrição", "Quantidade", "Valor unitário", "Subtotal"]]
    total = Decimal("0")
    for item in ri.itens_ixc.all():
        catalogo = _resolver_catalogo_ixc(item.descricao_item, item.eh_kit, escola.lote)
        valor_unitario = catalogo.valor_faturavel if catalogo else Decimal("0")
        subtotal = item.quantidade * valor_unitario
        total += subtotal
        linhas.append(
            [
                item.descricao_item,
                str(item.quantidade),
                f"R$ {valor_unitario:.2f}",
                f"R$ {subtotal:.2f}",
            ]
        )
    return linhas, total


def montar_corpo_email_financeiro(ri):
    """Texto simples (mesmos dados do PDF, RF-17) para o corpo do e-mail."""
    escola = ri.escola
    linhas, total = _linhas_itens_ixc(ri)
    partes = [
        f"Escola: {escola.nome}",
        f"INEP: {escola.inep}",
        f"Endereço: {escola.endereco or 'Não informado'}"
        + (f" — {escola.municipio}/{escola.estado}" if escola.municipio else ""),
        "",
        "Itens (lado IXC):",
    ]
    for descricao, quantidade, valor_unitario, subtotal in linhas[1:]:
        partes.append(f"- {descricao} — {quantidade} un. — {valor_unitario} — {subtotal}")
    partes.append(f"\nValor total: R$ {total:.2f}")
    if ri.observacoes_envio_financeiro:
        partes.append(f"\nObservações: {ri.observacoes_envio_financeiro}")
    return "\n".join(partes)


# ==========================================
# FEAT-017/RN-013 (2026-08-26): planilha de faturamento anexada ao e-mail
# do financeiro, no lugar do PDF — cópia preenchida da planilha-modelo
# mantida pelo financeiro (`doc/FATURAMENTO MATERIAS EACE.xlsx`), com uma
# aba por produto distinto lançado no Lado IXC (KIT incluso). O conteúdo
# da coluna F é copiado direto para a Nota Fiscal: só os 4 trechos citados
# na RN-013 são trocados, todo o resto do texto/estrutura da planilha-
# modelo é preservado byte a byte.
#
# Ajuste (2026-08-26, pedido do usuário): a 1ª versão bloqueava o envio
# quando o produto não tinha `KitPadrao.aba_planilha_financeiro` cadastrado
# à mão. Usuário reportou que isso trava todo produto novo, já que não dá
# pra saber de antemão qual produto vai ser lançado — passa a CRIAR a aba
# automaticamente (clonando o layout de uma aba já existente na planilha-
# modelo) quando não há correspondência. `aba_planilha_financeiro`
# continua existindo, agora como atalho opcional para juntar produtos
# parecidos numa aba só (ex.: Rack 3U/5U/7U → aba "RACK"); sem preenchê-lo,
# cada produto ganha a própria aba, nomeada com a descrição dele.
#
# RN-088 (nova, a formalizar pelo Orquestrador em business_rules.md;
# pedido do usuário, 2026-09-09): agrupamento passa a usar o Lado
# Relatório EACE (3º lado, `RiItemRelatorioEace`), não mais o Lado IXC —
# é o único lado que guarda o Num OSP (RN-022), e o financeiro emite 1
# Nota Fiscal + 1 XML por OSP. Quando o mesmo tipo de equipamento (mesma
# aba) tiver mais de 1 OSP diferente lançado no RI, cada OSP ganha a
# própria aba — nunca soma quantidade/valor de OSPs diferentes numa aba
# só. Com um único OSP (caso comum), o título da aba continua exatamente
# igual a hoje, sem sufixo (decisão confirmada pelo usuário, 2026-09-09).

CAMINHO_PLANILHA_FATURAMENTO_MODELO = settings.BASE_DIR / "doc" / "FATURAMENTO MATERIAS EACE.xlsx"

# RN-013: todo KIT (Unidade Escola/Escola-Mês) usa esta aba fixa — o nome
# real na planilha-modelo tem um espaço sobrando no final ("NF KIT "),
# por isso a busca (`_encontrar_aba`) ignora espaços nas pontas.
ABA_KIT_PLANILHA_FATURAMENTO = "NF KIT"

# Excel proíbe estes caracteres em nome de aba e limita a 31 caracteres.
_CARACTERES_INVALIDOS_ABA = re.compile(r"[\[\]:\*\?/\\]")

# Caracteres proibidos em nome de arquivo (Windows) + quebra de linha (não
# pode vazar para o header Content-Disposition).
_CARACTERES_INVALIDOS_ARQUIVO = re.compile(r'[\\/:*?"<>|\r\n]')

# Escola.nome permite até 255 caracteres (há escola cadastrada com 100) —
# corta o nome no arquivo antes de estourar `RiHistorico.anexo`
# (FileField max_length=255, já com folga pro prefixo `upload_to` e pro
# sufixo que o Django acrescenta em caso de nome duplicado).
_TAMANHO_MAXIMO_NOME_ARQUIVO_PLANILHA = 200


def nome_arquivo_planilha_faturamento(escola, complementar=None):
    """Ajuste 2026-08-31 (pedido do usuário): o .xlsx anexado no e-mail do
    financeiro (e baixado pelo botão "Baixar planilha") passa a se chamar
    "FATURAMENTO MATERIAS EACE - <INEP> - <nome da escola>.xlsx", em vez do
    genérico "faturamento_<inep>.xlsx" — facilita achar o arquivo certo
    quando o financeiro recebe e-mail de várias escolas."""
    # Faturamento complementar (v1.6.0): `complementar` = número n do
    # complementar → "FATURAMENTO MATERIAS EACE - COMPLEMENTAR C<n> - ...".
    prefixo = "FATURAMENTO MATERIAS EACE"
    if complementar:
        prefixo += f" - COMPLEMENTAR C{complementar}"
    nome_escola = _CARACTERES_INVALIDOS_ARQUIVO.sub("", escola.nome or "").strip()
    nome = f"{prefixo} - {escola.inep} - {nome_escola}.xlsx"
    excedente = len(nome) - _TAMANHO_MAXIMO_NOME_ARQUIVO_PLANILHA
    if excedente > 0:
        nome_escola = nome_escola[: max(len(nome_escola) - excedente, 0)].rstrip()
        nome = f"{prefixo} - {escola.inep} - {nome_escola}.xlsx"
    return nome

_RE_OBS_INEP = re.compile(r"(INEP:\s*)\S+")
_RE_OBS_ITEM_LPU = re.compile(r"(ITEM LPU:\s*).*?(?=\s+MUNICIPIO/UF:)", re.DOTALL)
_RE_OBS_MUNICIPIO_UF = re.compile(r"(MUNICIPIO/UF:\s*).*?(?=\s+VENCIMENTO:)", re.DOTALL)
_RE_OBS_VENCIMENTO = re.compile(r"(VENCIMENTO:\s*)\S+")


class PlanilhaFaturamentoError(Exception):
    """RN-013/RN-014/RN-048: bloqueia a geração da planilha (envio de
    e-mail ou download) — falta KIT, Data de Ativação, Município, Estado,
    CNPJ ou CNPJ Fictício do Lado IXC, ou a planilha-modelo não tem
    nenhuma aba para basear a criação automática de uma aba nova."""


def _juntar_com_e(itens):
    """"a, b e c" — junção em português para a mensagem de campos
    faltando (RN-013/RN-014)."""
    itens = list(itens)
    if len(itens) <= 1:
        return itens[0] if itens else ""
    return ", ".join(itens[:-1]) + " e " + itens[-1]


def _nome_aba_valido(nome):
    """Nome de aba do Excel: no máximo 31 caracteres, sem `[ ] : * ? / \\`."""
    limpo = _CARACTERES_INVALIDOS_ABA.sub("", nome or "").strip()
    return limpo[:31] or "Produto"


def _substituir_observacoes_nf(texto_modelo, *, inep, item_lpu, municipio, uf, data_str):
    """RN-013: troca só INEP/ITEM LPU/MUNICIPIO-UF/VENCIMENTO no texto já
    existente na célula F10 daquela aba — preserva literalmente o resto
    (nº de contrato, texto legal, espaçamento) já cadastrado na planilha-
    modelo; texto copiado para a Nota Fiscal, não pode mudar de estrutura."""
    texto = _RE_OBS_INEP.sub(lambda m: m.group(1) + inep, texto_modelo, count=1)
    texto = _RE_OBS_ITEM_LPU.sub(lambda m: m.group(1) + item_lpu, texto, count=1)
    texto = _RE_OBS_MUNICIPIO_UF.sub(lambda m: m.group(1) + f"{municipio}/{uf}", texto, count=1)
    texto = _RE_OBS_VENCIMENTO.sub(lambda m: m.group(1) + data_str, texto, count=1)
    return texto


def _encontrar_aba(workbook, nome):
    alvo = (nome or "").strip().casefold()
    for aba in workbook.worksheets:
        if aba.title.strip().casefold() == alvo:
            return aba
    return None


def _obter_ou_criar_aba(workbook, nome, aba_modelo):
    """RN-013 (ajuste 2026-08-26): usa a aba já existente com esse nome
    (ex.: "NF KIT", ou uma aba de produto já cadastrada antes) ou cria uma
    nova clonando o layout/formatação de `aba_modelo` — nenhum produto
    fica bloqueado por falta de cadastro prévio.

    Correção (2026-08-26): `Workbook.copy_worksheet` (openpyxl) copia
    célula, formatação e mesclagem, mas NÃO copia imagem — limitação
    conhecida da biblioteca. Sem isso, a logo do financeiro (a mesma
    imagem já presente em toda aba da planilha-modelo) sumia de toda aba
    criada automaticamente, ficando só na primeira aba (a que já existia
    no modelo, nunca clonada). Copiada manualmente aqui.

    RN-054 (2026-09-03): mesma limitação do `copy_worksheet` vale para
    `sheet_view` — a aba nova nascia com as linhas de grade do Excel
    visíveis (padrão do openpyxl) mesmo a `aba_modelo` tendo essa opção
    desligada (toda aba do modelo nasce sem grade); usuário via a "NF
    KIT" sem grade e qualquer aba criada automaticamente (produto sem aba
    cadastrada) com grade. Copiada manualmente aqui, igual à imagem."""
    aba = _encontrar_aba(workbook, nome)
    if aba is not None:
        return aba
    nova = workbook.copy_worksheet(aba_modelo)
    nova.title = _nome_aba_valido(nome)
    for imagem in aba_modelo._images:
        nova.add_image(copy.deepcopy(imagem))
    nova.sheet_view.showGridLines = aba_modelo.sheet_view.showGridLines
    return nova


def _resolver_catalogo_ixc(descricao, eh_kit, lote):
    """RN-013/RN-010: preço vem sempre do catálogo `KitPadrao`, nunca do
    `RiItemIxc.valor_unitario` gravado no item (nasce 0,00, RN-011). KIT
    cruza pelo número de Access Points (mesmo critério de
    `resolver_kit_declarado`/RN-010 ampliada) — `descricao_item` guarda a
    forma curta ("Kit Cobertura Wi-Fi - N Access Points"), que não bate
    com `KitPadrao.descricao` (forma completa), só com o número. Lógica
    movida para `KitPadrao.resolver_por_item` (reuso pela tela MIP) —
    esta função vira um atalho fino para não precisar trocar as várias
    chamadas já existentes neste arquivo."""
    return KitPadrao.resolver_por_item(descricao, eh_kit=eh_kit, lote=lote)


def _item_lpu_e_aba(descricao, eh_kit, catalogo):
    """RN-013: texto do ITEM LPU e nome da aba a usar. KIT sempre usa a
    aba fixa e o texto "KIT N" (N = número de Access Points, extraído da
    própria descrição). Produto avulso usa `KitPadrao.aba_planilha_
    financeiro` quando cadastrado (permite juntar vários produtos numa
    aba só); sem cadastro, usa a própria descrição do produto — a aba é
    criada automaticamente com esse nome (`_obter_ou_criar_aba`)."""
    if eh_kit:
        numero = _derivar_numero_access_points(descricao)
        texto = f"KIT {numero}" if numero else descricao
        return texto, ABA_KIT_PLANILHA_FATURAMENTO
    nome = (catalogo.aba_planilha_financeiro if catalogo else "") or descricao
    return nome, nome


def itens_faltando_para_planilha_faturamento(ri, itens=None):
    """RN-013/RN-014/RN-048/RN-088: lista o que falta preencher para gerar
    a planilha de faturamento (KIT Instalado, Data de Ativação, Município,
    Estado, CNPJ, CNPJ Fictício do Lado IXC; itens do Lado Relatório EACE)
    — lista vazia quando está tudo pronto. Extraída de `gerar_planilha_
    faturamento` (RN-051, 2026-09-02) para ser reaproveitada pela tela de
    detalhe do RI, que usa a mesma checagem para decidir se a opção de
    status "Envio de Email para Faturamento" pode aparecer — sem isso, o
    RI iria para esse status sem conseguir de fato enviar.

    `itens`, quando informado (já carregado pelo chamador), evita 1
    consulta repetida — usado por `gerar_planilha_faturamento`, que
    precisa da mesma lista logo em seguida para validar o KIT Instalado."""
    if itens is None:
        itens = list(ri.itens_ixc.all())
    faltando = []
    if not itens:
        faltando.append("nenhum item lançado (KIT ou produto)")
    elif not any(item.eh_kit for item in itens):
        faltando.append("o KIT Instalado")
    faltando += cabecalho_faltando_para_planilha_faturamento(ri)
    # RN-088 (2026-09-09): a planilha agora monta as abas a partir do Lado
    # Relatório EACE (3º lado, é de lá que vem o Num OSP usado para separar
    # por Nota Fiscal) — sem nenhum item lançado lá (Sincronizador ainda
    # não rodou pra este RI), não tem como montar nem uma aba.
    if not ri.itens_relatorio_eace.exists():
        faltando.append("os itens do Lado Relatório EACE (rode o Sincronizador)")
    return faltando


def cabecalho_faltando_para_planilha_faturamento(ri):
    """Dados do cabeçalho da planilha que vêm do Lado IXC (Data de Ativação,
    Município, Estado, CNPJ, CNPJ Fictício) - parte de `itens_faltando_
    para_planilha_faturamento`, reaproveitada sozinha pelo faturamento
    complementar (v1.6.0), que traz os próprios itens."""
    faltando = []
    if not ri.data_ativacao:
        faltando.append("a Data de Ativação")
    if not (ri.municipio_ixc or "").strip():
        faltando.append("o Município (Lado IXC)")
    if not (ri.estado_ixc or "").strip():
        faltando.append("o Estado (Lado IXC)")
    if not (ri.cnpj or "").strip():
        faltando.append("o CNPJ (Lado IXC)")
    if not (ri.cnpj_ficticio or "").strip():
        faltando.append("o CNPJ Fictício (Lado IXC)")
    return faltando


def _titulos_abas_por_osp(grupos):
    """RN-088 (2026-09-09): título de aba por chave `(aba_nome_base, osp)`.
    Quando o mesmo `aba_nome_base` (ex.: "RACK") tiver mais de 1 OSP entre
    os itens do Lado Relatório EACE, cada OSP ganha a própria aba, título
    sufixado com o OSP para diferenciar — nunca soma quantidade/valor de
    OSPs diferentes numa aba só, porque o financeiro emite 1 Nota Fiscal +
    1 XML por OSP. Com um único OSP (caso comum, inclusive quando nenhum
    item ainda tem OSP preenchido), o título continua exatamente o
    `aba_nome_base`, sem sufixo — não muda o nome de aba que o financeiro
    já reconhece. Trunca só a base (nunca o sufixo do OSP) pra caber no
    limite de 31 caracteres do Excel."""
    osps_por_base = defaultdict(set)
    for aba_nome_base, osp in grupos:
        osps_por_base[aba_nome_base].add(osp)

    titulos = {}
    for chave in grupos:
        aba_nome_base, osp = chave
        if len(osps_por_base[aba_nome_base]) == 1:
            titulos[chave] = aba_nome_base
            continue
        sufixo = f" - OSP {osp}" if osp else " - Sem OSP"
        base = _CARACTERES_INVALIDOS_ABA.sub("", aba_nome_base or "").strip()
        base = base[: max(31 - len(sufixo), 0)]
        titulos[chave] = f"{base}{sufixo}" if base else sufixo.strip(" -")
    return titulos


# CFOP escrito nas células C10 (dados do destinatário) e D16 (local de
# entrega) de cada aba — escolhido na janela "Enviar e-mail" (pedido do
# usuário, 2026-11-09): 5117 é o de sempre (o mesmo do modelo, entrega
# futura); 5102-004 é o do faturamento novo (venda, processo especial do
# Módulo Financeiro). Padrão 5117 — quem não mexe continua como antes.
CFOP_ANTIGO = "5117"
CFOP_NOVO = "5102-004"
CFOPS_PLANILHA_FATURAMENTO = (
    (CFOP_ANTIGO, "5117 – antigo (entrega futura)"),
    (CFOP_NOVO, "5102-004 – novo (venda)"),
    # Pedido do usuário (2026-12-16): 5405 é o CFOP de SP — faltou na lista de 2026-12-15.
    ("5405", "5405 – SP"),
    ("6108-002", "6108-002 – TO"),
    ("6108-003", "6108-003 – RS / SC"),
    ("6108-004", "6108-004 – PR"),
    ("6108-005", "6108-005 – GO"),
    ("6108-006", "6108-006 – MT / MS"),
    ("6108-007", "6108-007 – DF"),
)
# Pedido do usuário (2026-12-15): a lista abre no CFOP do estado da escola
# (o usuário pode trocar). Estado fora desta tabela ou não identificado:
# lista em branco, e nada é gerado/enviado até o usuário escolher.
CFOP_POR_UF = {
    "SP": "5405",
    "TO": "6108-002",
    "RS": "6108-003",
    "SC": "6108-003",
    "PR": "6108-004",
    "GO": "6108-005",
    "MT": "6108-006",
    "MS": "6108-006",
    "DF": "6108-007",
}
MENSAGEM_CFOP_OBRIGATORIO = "Selecione o CFOP da planilha antes de baixar ou enviar."


def cfop_sugerido_para_ri(ri):
    """CFOP que já vem marcado na lista: o do estado da escola (cadastro
    da escola; sem ele, o Estado do Lado IXC). "" quando não há regra."""
    uf = (ri.escola.estado or ri.estado_ixc or "").strip().upper()
    return CFOP_POR_UF.get(uf, "")


def gerar_planilha_faturamento(ri, data_vencimento, cfop=CFOP_ANTIGO):
    """RN-013: cópia preenchida da planilha-modelo do financeiro
    (`doc/FATURAMENTO MATERIAS EACE.xlsx`), uma aba por produto distinto
    lançado no Lado Relatório EACE daquele RI (KIT incluso, RN-011);
    demais abas do modelo (produtos não lançados neste RI) não entram na
    cópia final. Produto sem aba já cadastrada ganha uma aba nova, criada
    na hora clonando o layout de uma aba existente (ajuste 2026-08-26) —
    nada fica bloqueado por falta de cadastro prévio no catálogo.

    RN-013/RN-014 (2026-08-26)/RN-048 (2026-09-01)/RN-088 (2026-09-09):
    KIT, Data de Ativação, Município, Estado, CNPJ e CNPJ Fictício do Lado
    IXC, e os itens do Lado Relatório EACE, são exigidos só AQUI — na hora
    de gerar a planilha (envio de e-mail ou download), não a cada "Salvar"
    do Lado IXC (RN-011). Isso evita travar o lançamento de um Produto
    novo, ou uma correção de Data de Ativação, por causa de um campo sem
    relação com aquela ação — o usuário só precisa ter tudo preenchido até
    o momento de enviar/baixar. Levanta `PlanilhaFaturamentoError` — sem
    gerar nada — listando tudo que falta de uma vez.

    Agrupado pela ABA de destino + Num OSP (RN-088), não pela descrição
    exata do item: vários produtos do catálogo (ex.: "Rack 3U", "Rack 5U")
    podem apontar para a mesma aba (ex.: "RACK", via `KitPadrao.
    aba_planilha_financeiro`) — o valor da aba soma o subtotal (quantidade
    × valor do catálogo) de cada um deles, não só a quantidade de um
    produto só; mas nunca soma itens com OSP diferente entre si (RN-088 —
    pedido do usuário, 2026-09-09: o financeiro emite 1 Nota Fiscal + 1
    XML por OSP, então cada OSP precisa da própria aba).

    RN-053 (2026-09-03): célula `A20` de cada aba ("OPERAÇÃO COMPRA E
    VENDA  - <MÊS>/<ANO>") passa a ser escrita a cada geração, no lugar do
    texto fixo copiado do modelo. Mês vem de `Ri.mes_operacao_ixc`
    (select do Lado IXC, nasce no mês corrente — RiDataAtivacaoForm); sem
    valor salvo (RI antigo, nunca reaberto pelo Lado IXC), usa o mês
    corrente no momento de gerar. Ano NUNCA vem do RI — é sempre
    `timezone.now().year`, para virar sozinho depois de 31/12.

    CFOP (pedido do usuário, 2026-11-09): `cfop` vai em C10 e D16 de todas
    as abas (5117 antigo, padrão, ou 5102-004 novo — `CFOPS_PLANILHA_
    FATURAMENTO`); outro valor levanta `PlanilhaFaturamentoError`."""
    valor_cfop = _valor_cfop_planilha(cfop)
    itens = list(ri.itens_ixc.all())
    faltando = itens_faltando_para_planilha_faturamento(ri, itens=itens)
    if faltando:
        raise PlanilhaFaturamentoError(
            "Antes de enviar o e-mail ou baixar a planilha, preencha no "
            f"Lado IXC: {_juntar_com_e(faltando)}."
        )

    escola = ri.escola

    # RN-088: fonte agora é o Lado Relatório EACE (3º lado) — único lado
    # com o Num OSP (RN-022); `itens_faltando_para_planilha_faturamento`
    # já garantiu que não está vazio.
    itens_eace = list(ri.itens_relatorio_eace.all())
    grupos = OrderedDict()  # (aba_nome_base, osp) -> {"item_lpu", "subtotal", "quantidade_total"}
    for item in sorted(itens_eace, key=lambda item: item.criado_em):
        catalogo = _resolver_catalogo_ixc(item.descricao_item, item.eh_kit, escola.lote)
        item_lpu, aba_nome_base = _item_lpu_e_aba(item.descricao_item, item.eh_kit, catalogo)
        valor_unitario = catalogo.valor_faturavel if catalogo else Decimal("0")
        chave = (aba_nome_base, item.num_osp)
        grupo = grupos.setdefault(
            chave, {"item_lpu": item_lpu, "subtotal": Decimal("0"), "quantidade_total": 0}
        )
        grupo["subtotal"] += valor_unitario * item.quantidade
        grupo["quantidade_total"] += item.quantidade
        # Último item lançado prevalece no texto do ITEM LPU — um RI só
        # tem mais de uma variação na mesma aba num cenário raro (ex.:
        # correção trocando o tamanho do KIT); a soma do valor continua
        # correta mesmo assim.
        grupo["item_lpu"] = item_lpu

    return _preencher_planilha_faturamento(ri, grupos, data_vencimento, valor_cfop)


def _valor_cfop_planilha(cfop):
    if not cfop:
        raise PlanilhaFaturamentoError(MENSAGEM_CFOP_OBRIGATORIO)
    if cfop not in dict(CFOPS_PLANILHA_FATURAMENTO):
        raise PlanilhaFaturamentoError(f"CFOP inválido: {cfop}. Escolha um CFOP da lista.")
    # 5117 continua número, como no modelo; "5102-004" vai como texto
    return int(cfop) if cfop.isdigit() else cfop


def _preencher_planilha_faturamento(ri, grupos, data_vencimento, valor_cfop):
    """Cópia preenchida da planilha-modelo: 1 aba por grupo `(aba, OSP)` de
    `grupos` (`{"item_lpu", "subtotal", "quantidade_total"}`), com o
    cabeçalho do RI. Usada pelo faturamento normal (grupos do Lado Relatório
    EACE) e pelo complementar (grupos dos itens do complementar)."""
    escola = ri.escola
    data_str = data_vencimento.strftime("%d/%m/%Y")
    titulos_por_chave = _titulos_abas_por_osp(grupos)

    workbook = openpyxl.load_workbook(CAMINHO_PLANILHA_FATURAMENTO_MODELO)
    if not workbook.worksheets:
        raise PlanilhaFaturamentoError(
            "A planilha-modelo (doc/FATURAMENTO MATERIAS EACE.xlsx) não tem "
            "nenhuma aba para basear a criação automática de uma aba nova."
        )
    aba_modelo = workbook.worksheets[0]

    # RN-053: mês vem do Lado IXC (select, nasce no mês corrente); ano é
    # sempre o corrente no momento de gerar, nunca o do RI — dobra
    # sozinho para o ano seguinte assim que vira 1º de janeiro.
    agora = timezone.now()
    mes_nome = dict(Ri.MESES_OPERACAO_CHOICES).get(
        ri.mes_operacao_ixc or agora.month, ""
    )
    texto_operacao = f"OPERAÇÃO COMPRA E VENDA  - {mes_nome.upper()}/{agora.year}"

    abas_usadas = set()
    for chave, dados in grupos.items():
        aba_nome_base, _osp = chave
        aba = _obter_ou_criar_aba(workbook, titulos_por_chave[chave], aba_modelo)

        aba["A20"] = texto_operacao
        aba["E10"] = data_vencimento
        aba["F10"] = _substituir_observacoes_nf(
            aba["F10"].value or "",
            inep=escola.inep,
            item_lpu=dados["item_lpu"],
            municipio=ri.municipio_ixc,
            uf=ri.estado_ixc,
            data_str=data_str,
        )
        aba["H10"] = float(dados["subtotal"])
        aba["C10"] = valor_cfop
        aba["D16"] = valor_cfop
        # RN-048: CNPJ/CNPJ Fictício do Lado IXC, digitados manualmente —
        # mesma linha 16 do Município/Estado/nome da escola abaixo.
        aba["A16"] = ri.cnpj
        aba["B16"] = ri.cnpj_ficticio
        aba["C16"] = escola.nome
        aba["F16"] = escola.endereco
        aba["G16"] = ri.municipio_ixc
        aba["H16"] = ri.estado_ixc
        # Pedido do usuário (2026-08-31): produto avulso (não KIT) com mais
        # de 1 unidade lançada mostra a quantidade entre parênteses ao lado
        # do nome — ex.: "Nobreak (6)". KIT nunca leva esse sufixo (a
        # unidade faturada já é "KIT N", não a contagem de equipamentos).
        # Compara com `aba_nome_base` (não o título, que pode ter sufixo
        # de OSP, RN-088) — o critério é "é a aba do KIT", não o texto.
        nome_equipamento = dados["item_lpu"]
        if aba_nome_base != ABA_KIT_PLANILHA_FATURAMENTO and dados["quantidade_total"] > 1:
            nome_equipamento = f"{nome_equipamento} ({dados['quantidade_total']})"
        aba["I16"] = nome_equipamento
        abas_usadas.add(aba.title)

    for aba in list(workbook.worksheets):
        if aba.title not in abas_usadas:
            workbook.remove(aba)

    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()



# ==========================================
# Faturamento complementar (pedido do usuário, 2026-11-12, v1.6.0): NFs a
# mais para um INEP já faturado. Os itens vêm do mesmo catálogo do Lado IXC
# (KIT + Produtos com valor de equipamento), preço do catálogo
# (`KitPadrao.valor_faturavel`), e ficam só no `FaturamentoComplementar` -
# não mexem no 2º/3º lado nem no status do RI/MIP.


class FaturamentoComplementarError(Exception):
    """Itens do faturamento complementar inválidos (mensagem para a tela)."""


def catalogo_faturamento_complementar(escola):
    """Mesmo catálogo do Lado IXC (`apps.ri.forms._catalogo_ixc`): KIT
    (Unidade "Escola") + Produtos com "Equipamentos (R$)" (RN-055) - item só
    de serviço sairia com R$ 0,00. Filtrado pelo Lote da escola."""
    qs = KitPadrao.objects.filter(
        Q(unidade__istartswith="escola") | Q(valor_equipamento__isnull=False)
    )
    if escola and escola.lote is not None:
        qs = qs.filter(lote=escola.lote)
    return qs.order_by(F("numero_access_points").asc(nulls_last=True), "descricao")


NUM_OSP_MAX_LENGTH = 50  # = LogRpaEace.num_osp / RiItemRelatorioEace.num_osp


def osps_do_ri(ri):
    """OSPs distintas do Lado Relatório EACE (3º lado), na ordem dos itens."""
    return list(dict.fromkeys(
        osp.strip()
        for osp in ri.itens_relatorio_eace.exclude(num_osp="").order_by("id").values_list("num_osp", flat=True)
        if osp.strip()
    ))


def _valor_unitario_complementar(texto, valor_catalogo):
    """Valor digitado na tela ("1234.56", "1234,56" ou "1.234,56"), com 2
    casas; em branco, o do catálogo. `None` quando inválido ou <= 0."""
    if not texto:
        return valor_catalogo
    texto = texto.replace("R$", "").replace(" ", "")
    if "," in texto:
        texto = texto.replace(".", "").replace(",", ".")
    try:
        valor = Decimal(texto).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError):
        return None
    return valor if valor > 0 else None


def montar_itens_faturamento_complementar(ri, linhas):
    """Valida as linhas da tela (`[(kit_padrao_id, quantidade, num_osp,
    valor_unitario)]`) e devolve os itens do complementar (formato de
    `FaturamentoComplementar.itens`). Valor unitário é editável (pedido do
    usuário, 2026-11-19): vale o digitado (> 0); em branco/ausente, o do
    catálogo NESTE momento. Num OSP é
    editável (pedido do usuário, 2026-11-19): vale o que foi digitado, mesmo
    fora das OSPs do RI; em branco, com mais de 1 OSP no RI é obrigatório,
    com 1 só vale ela, sem OSP no RI fica vazio. Levanta
    `FaturamentoComplementarError`."""
    catalogo = {str(item.pk): item for item in catalogo_faturamento_complementar(ri.escola)}
    osps = osps_do_ri(ri)
    itens, erros = [], []
    for indice, linha in enumerate(linhas, start=1):
        kit_id, quantidade, num_osp = linha[:3]
        valor_texto = str(linha[3] if len(linha) > 3 else "").strip()
        kit_id = str(kit_id or "").strip()
        quantidade_texto = str(quantidade or "").strip()
        num_osp = (num_osp or "").strip()
        if not kit_id and not quantidade_texto:
            continue  # linha em branco
        kit = catalogo.get(kit_id)
        if kit is None:
            erros.append(f"Item {indice}: escolha um KIT/produto da lista.")
            continue
        try:
            quantidade_int = int(quantidade_texto)
        except ValueError:
            quantidade_int = 0
        if quantidade_int < 1:
            erros.append(f"Item {indice}: informe a quantidade (1 ou mais).")
            continue
        valor_unitario = _valor_unitario_complementar(valor_texto, kit.valor_faturavel)
        if valor_unitario is None:
            erros.append(f"Item {indice}: informe um valor unitário válido (maior que zero).")
            continue
        if len(num_osp) > NUM_OSP_MAX_LENGTH:
            erros.append(f"Item {indice}: Num OSP muito longo (máximo {NUM_OSP_MAX_LENGTH} caracteres).")
            continue
        if not num_osp:
            if len(osps) > 1:
                erros.append(f"Item {indice}: informe o Num OSP (este RI tem mais de uma OSP).")
                continue
            num_osp = osps[0] if osps else ""
        eh_kit = kit.kit_fechado_por_escola
        descricao = kit.descricao_curta or kit.descricao
        item_lpu, aba = _item_lpu_e_aba(descricao, eh_kit, kit)
        itens.append({
            "kit_padrao_id": kit.pk,
            "descricao": descricao,
            "eh_kit": eh_kit,
            "quantidade": quantidade_int,
            "valor_unitario": str(valor_unitario),
            "item_lpu": item_lpu,
            "aba": aba,
            "num_osp": num_osp,
        })
    if erros:
        raise FaturamentoComplementarError(" ".join(erros))
    if not itens:
        raise FaturamentoComplementarError("Inclua ao menos 1 item no faturamento complementar.")
    return itens


def gerar_planilha_faturamento_complementar(complementar):
    """Mesma planilha do faturamento normal (`gerar_planilha_faturamento`:
    modelo, células, CFOP, vencimento e cabeçalho do RI), com as abas
    montadas só dos itens do complementar - agrupados por (aba, OSP), como
    no normal. Exige os mesmos dados de cabeçalho do Lado IXC, mas não os
    itens do 2º/3º lado."""
    ri = complementar.ri
    valor_cfop = _valor_cfop_planilha(complementar.cfop or CFOP_ANTIGO)
    faltando = cabecalho_faltando_para_planilha_faturamento(ri)
    if faltando:
        raise PlanilhaFaturamentoError(
            "Antes de gerar a planilha do faturamento complementar, preencha no "
            f"Lado IXC: {_juntar_com_e(faltando)}."
        )
    if not complementar.itens:
        raise PlanilhaFaturamentoError("O faturamento complementar não tem itens.")
    grupos = OrderedDict()
    for item in complementar.itens:
        chave = (item["aba"], item.get("num_osp") or "")
        grupo = grupos.setdefault(
            chave, {"item_lpu": item["item_lpu"], "subtotal": Decimal("0"), "quantidade_total": 0}
        )
        grupo["subtotal"] += Decimal(str(item["valor_unitario"])) * int(item["quantidade"])
        grupo["quantidade_total"] += int(item["quantidade"])
        grupo["item_lpu"] = item["item_lpu"]
    data_vencimento = complementar.data_vencimento or timezone.localdate()
    return _preencher_planilha_faturamento(ri, grupos, data_vencimento, valor_cfop)


def montar_corpo_email_complementar(complementar):
    """Corpo do e-mail do faturamento complementar - mesmos dados da
    planilha, em texto simples."""
    ri = complementar.ri
    escola = ri.escola
    partes = [
        f"FATURAMENTO COMPLEMENTAR {complementar.rotulo}",
        f"Escola: {escola.nome}",
        f"INEP: {escola.inep}",
        f"Endereço: {escola.endereco or 'Não informado'}"
        + (f" — {ri.municipio_ixc}/{ri.estado_ixc}" if ri.municipio_ixc else ""),
        f"CFOP: {complementar.cfop}",
        "",
        "Itens complementares:",
    ]
    for item in complementar.itens:
        valor_unitario = Decimal(str(item["valor_unitario"]))
        subtotal = valor_unitario * int(item["quantidade"])
        osp = f" — OSP {item['num_osp']}" if item.get("num_osp") else ""
        partes.append(
            f"- {item['descricao']} — {item['quantidade']} un. — R$ {valor_unitario:.2f} — R$ {subtotal:.2f}{osp}"
        )
    partes.append(f"\nValor total: R$ {complementar.total:.2f}")
    if complementar.observacoes:
        partes.append(f"\nObservações: {complementar.observacoes}")
    return "\n".join(partes)


def _valores_por_osp_complementar(complementar):
    """{OSP: [valores possíveis de NF]} - a NF do financeiro sai 1 por aba
    da planilha (aba + OSP), então o valor dela é o subtotal da aba; o
    subtotal de cada item sozinho também é aceito."""
    valores = defaultdict(list)
    por_aba = defaultdict(Decimal)
    for item in complementar.itens:
        subtotal = Decimal(str(item["valor_unitario"])) * int(item["quantidade"])
        osp = item.get("num_osp") or ""
        por_aba[(item["aba"], osp)] += subtotal
        valores[osp].append(subtotal)
    for (_aba, osp), total in por_aba.items():
        valores[osp].append(total)
    return valores


def _valor_numerico_nf_pdf(documento_pdf):
    """Valor Total da NF lido do PDF (float) ou `None` se não der para ler."""
    if not documento_pdf:
        return None
    try:
        from apps.integracoes.eace.extrair_dados_pdf import extrair_dados_nota_fiscal

        valor = extrair_dados_nota_fiscal(documento_pdf.arquivo.path).get("valor") or ""
        return float(valor.replace(".", "").replace(",", ".")) if valor else None
    except Exception:
        logger.exception("Falha ao ler o valor do PDF %s.", getattr(documento_pdf, "pk", None))
        return None


def resolver_osp_complementar(complementar, documento_pdf=None):
    """OSP de uma NF do faturamento complementar: com 1 OSP só nos itens,
    ela; com várias, a OSP cujo item/aba do COMPLEMENTAR tem o mesmo valor
    do PDF (nunca os itens do 3º lado). Sem casar, `""`."""
    osps = complementar.osps
    if len(osps) <= 1:
        return osps[0] if osps else ""
    valor_pdf = _valor_numerico_nf_pdf(documento_pdf)
    if valor_pdf is None:
        return ""
    candidatas = {
        osp for osp, valores in _valores_por_osp_complementar(complementar).items()
        if osp and any(abs(float(valor) - valor_pdf) < 0.01 for valor in valores)
    }
    return candidatas.pop() if len(candidatas) == 1 else ""


def trocar_status_com_log(ri, novo_status, usuario):
    """FEAT-006/RN-008: troca o status do RI e grava o log automático na
    linha do tempo (FEAT-014) — reaproveitado pela troca manual (drill-
    down, view), pela automática de envio (RF-18) e pela automática de
    recebimento (RF-19, `sincronizar_respostas_financeiro` abaixo).
    `usuario=None` é válido (RiHistorico.autor aceita nulo) — a leitura da
    caixa de e-mail é uma rotina automática, sem usuário logado.

    FEAT-010/RF-11: ao concluir manualmente, grava `concluido_em`.

    RN-092 (2026-09-10): o handoff pro MIP (`Escola.status_mip`) acontece
    em `Ri.save()` (models.py), não aqui — cobre também quem cria/atualiza
    um RI direto (`Ri.objects.create(...)`, comandos de gestão, admin),
    sem depender de passar por esta função."""
    status_anterior = ri.get_status_display()
    ri.status = novo_status
    campos_alterados = ["status", "atualizado_em"]
    if novo_status == Ri.FATURAMENTO_RI_CONCLUIDO:
        ri.concluido_em = timezone.now()
        campos_alterados.append("concluido_em")
    ri.save(update_fields=campos_alterados)
    RiHistorico.objects.create(
        ri=ri,
        tipo=RiHistorico.LOG_STATUS,
        autor=usuario,
        campo="Status do RI",
        valor_anterior=status_anterior,
        valor_novo=ri.get_status_display(),
    )
    auditar(
        usuario,
        Auditoria.TRANSICAO_STATUS,
        entidade="Ri",
        entidade_id=ri.pk,
        campo="Status do RI",
        valor_anterior=status_anterior,
        valor_novo=ri.get_status_display(),
    )


def _cesta_itens(itens):
    """RN-003 (2026-08-26): soma a Quantidade por Descrição — usado para
    comparar o conjunto de "Produtos" entre o Lado IXC e o Lado Relatório
    EACE (mesmo produto lançado em mais de uma linha conta como uma soma
    só, não uma linha a mais para casar)."""
    cesta = {}
    for item in itens:
        cesta[item.descricao_item] = cesta.get(item.descricao_item, 0) + item.quantidade
    return cesta


def comparar_kit_e_produtos_ixc_relatorio(ri):
    """RN-003 (2026-08-26): confronto formal entre o Lado IXC (2º lado) e
    o Lado Relatório EACE (3º lado) — Descrição (qual KIT/Produto do
    catálogo `KitPadrao` foi escolhido, RN-011/RN-018) e Quantidade, sem
    Valor Unitário (o Lado IXC nasce sempre 0,00, RN-011 — comparar valor
    acusaria divergência em todo item, sem relação com o faturamento
    real).

    Consulta os itens direto no banco (não usa `ri.itens_ixc.all()`/
    `ri.itens_relatorio_eace.all()`) para nunca ler um cache de
    `prefetch_related` desatualizado logo depois de criar/editar/excluir
    um item na mesma requisição.

    Retorna um dicionário usado tanto para persistir a divergência formal
    (`sincronizar_divergencia_kit_relatorio`, abaixo) quanto para destacar
    em vermelho os itens do Lado IXC na tela (`ri_detail_view`).

    RN-003 (ajustada em 2026-09-02, pedido do usuário): com um dos dois
    lados (IXC ou Relatório EACE) totalmente vazio — nenhum KIT nem
    Produto lançado ainda nesse lado — não há divergência nenhuma; o
    confronto só faz sentido quando os dois lados já têm algum valor
    lançado. Antes desta correção, um RI com só o Lado Relatório EACE
    preenchido (ex.: recém-sincronizado, Lado IXC ainda não iniciado)
    entrava como "Com divergência" no Grid de INEPs (FEAT-007) só por o
    outro lado estar vazio, sem nenhuma inconsistência real entre os dois."""
    itens_ixc = list(RiItemIxc.objects.filter(ri=ri))
    itens_eace = list(RiItemRelatorioEace.objects.filter(ri=ri))

    if not itens_ixc or not itens_eace:
        return {
            "diverge": False,
            "kit_diverge": False,
            "kit_ixc_descricao": next(
                (item.descricao_item for item in itens_ixc if item.eh_kit), None
            ),
            "kit_eace_descricao": next(
                (item.descricao_item for item in itens_eace if item.eh_kit), None
            ),
            "produtos_divergentes": {},
            "itens_ixc_divergentes_pks": set(),
        }

    kit_ixc = next((item for item in itens_ixc if item.eh_kit), None)
    kit_eace = next((item for item in itens_eace if item.eh_kit), None)
    kit_diverge = (kit_ixc is None) != (kit_eace is None) or bool(
        kit_ixc and kit_eace and kit_ixc.descricao_item != kit_eace.descricao_item
    )

    produtos_ixc = _cesta_itens(item for item in itens_ixc if not item.eh_kit)
    produtos_eace = _cesta_itens(item for item in itens_eace if not item.eh_kit)
    produtos_divergentes = {
        descricao: (produtos_ixc.get(descricao, 0), produtos_eace.get(descricao, 0))
        for descricao in set(produtos_ixc) | set(produtos_eace)
        if produtos_ixc.get(descricao, 0) != produtos_eace.get(descricao, 0)
    }

    itens_ixc_divergentes_pks = {
        item.pk
        for item in itens_ixc
        if (item.eh_kit and kit_diverge) or (not item.eh_kit and item.descricao_item in produtos_divergentes)
    }

    return {
        "diverge": kit_diverge or bool(produtos_divergentes),
        "kit_diverge": kit_diverge,
        "kit_ixc_descricao": kit_ixc.descricao_item if kit_ixc else None,
        "kit_eace_descricao": kit_eace.descricao_item if kit_eace else None,
        "produtos_divergentes": produtos_divergentes,
        "itens_ixc_divergentes_pks": itens_ixc_divergentes_pks,
    }


def comparar_status_escola_relatorio(ri):
    """RN-046 (2026-08-28): compara o "Status escola" (coluna T da
    Planilha EACE, RN-024) gravado por item no Lado Relatório EACE. Não é
    um confronto entre lados diferentes (como a RN-002/RN-003 acima) — é
    entre os próprios itens do Lado 3 do mesmo RI, por isso não existe um
    lado de referência "correto": havendo qualquer divergência, todos os
    itens ficam marcados (decisão do usuário, sem meio-termo de maioria).

    Item sem valor (lançado manualmente, fora do Sincronizador) não entra
    na comparação. Só computado na renderização (mesmo padrão de
    `divergencia_kit`/`divergencia_municipio_ixc` em `views.py`) — é só um
    alerta visual, não bloqueia nenhuma transição de status, então não
    precisa de uma tabela `RiDivergencia` própria."""
    valores = sorted(
        {item.status_escola for item in ri.itens_relatorio_eace.all() if item.status_escola}
    )
    return {"diverge": len(valores) > 1, "valores": valores}


def _descricao_divergencia_kit_relatorio(resultado):
    """Texto gravado em `RiDivergencia.descricao` (RN-003) — lista o que
    diverge, para quem for resolver (Lado IXC) entender o motivo sem abrir
    os dois painéis lado a lado."""
    partes = []
    if resultado["kit_diverge"]:
        partes.append(
            "KIT Instalado — Lado IXC: {} / Relatório EACE: {}.".format(
                resultado["kit_ixc_descricao"] or "nenhum lançado",
                resultado["kit_eace_descricao"] or "nenhum lançado",
            )
        )
    for descricao, (quantidade_ixc, quantidade_eace) in sorted(resultado["produtos_divergentes"].items()):
        partes.append(
            f"{descricao} — Lado IXC: {quantidade_ixc} un. / Relatório EACE: {quantidade_eace} un."
        )
    return " ".join(partes)


def sincronizar_divergencia_kit_relatorio(ri):
    """RN-003 (2026-08-26): recalcula o confronto formal (Lado IXC × Lado
    Relatório EACE) e mantém 1 único registro de `RiDivergencia`
    (`tipo=kit_relatorio`) sincronizado com o resultado — chamado depois
    de qualquer lançamento, edição ou exclusão de item nesses dois lados
    (`ri_detail_view` — ações `salvar_ixc`/`salvar_relatorio_eace` —,
    `ri_item_ixc_update_view`, `ri_item_ixc_delete_view`,
    `ri_item_relatorio_eace_update_view`,
    `ri_item_relatorio_eace_delete_view`). Não acumula 1 registro por item
    divergente — só há 1 divergência aberta por RI para este confronto,
    coerente com o bloqueio já implementado em `_validar_transicao_status_ri`
    (`ri.divergencias...exists()`, `apps/ri/views.py`).

    Retorna o resultado do confronto (`comparar_kit_e_produtos_ixc_relatorio`)
    para quem chamou reaproveitar, sem precisar recalcular de novo."""
    resultado = comparar_kit_e_produtos_ixc_relatorio(ri)
    aberta = ri.divergencias.filter(
        tipo=RiDivergencia.TIPO_KIT_RELATORIO, resolvida_em__isnull=True
    ).first()

    if not resultado["diverge"]:
        if aberta:
            aberta.resolvida_em = timezone.now()
            aberta.save(update_fields=["resolvida_em"])
        return resultado

    descricao = _descricao_divergencia_kit_relatorio(resultado)
    if aberta:
        if aberta.descricao != descricao:
            aberta.descricao = descricao
            aberta.save(update_fields=["descricao"])
    else:
        RiDivergencia.objects.create(
            ri=ri, tipo=RiDivergencia.TIPO_KIT_RELATORIO, bloqueia=True, descricao=descricao,
        )
    return resultado


# ==========================================
# Botão "Validar Notas Fiscais" (a formalizar pelo Orquestrador em
# business_rules.md/checklist.md): confere se o financeiro faturou a Nota
# Fiscal (PDF recebido por e-mail, RN-016) conforme os itens já
# confirmados no Lado Relatório EACE (3º lado, RN-088/RN-046).
# ==========================================


def _valor_brl_para_decimal(valor):
    """Converte "1.733,47" (formato BR, mesmo do DANFE) em
    Decimal("1733.47") — `None` quando inválido/vazio, nunca inventa valor
    (CLAUDE.md §9)."""
    if not valor:
        return None
    try:
        return Decimal(str(valor).strip().replace(".", "").replace(",", "."))
    except (InvalidOperation, ValueError):
        return None


def _valores_decimais_iguais(v1, v2, tolerancia=Decimal("0.01")):
    if v1 is None or v2 is None:
        return False
    return abs(v1 - v2) < tolerancia


def _item_lpu_esperado(item, catalogo, lote):
    """Texto "ITEM LPU" que a Nota Fiscal deste item deveria trazer — mesmo
    cálculo usado para nomear a aba da planilha de faturamento enviada ao
    financeiro (RN-013, `_item_lpu_e_aba`) — conferido contra o que a
    automação de validação lê do DANFE (`extrair_item_lpu`)."""
    catalogo_resolvido = KitPadrao.resolver_por_item(
        item.descricao_item, eh_kit=item.eh_kit, lote=lote, catalogo=catalogo
    )
    texto_item_lpu, _aba = _item_lpu_e_aba(item.descricao_item, item.eh_kit, catalogo_resolvido)
    return texto_item_lpu


def _normalizar_item_lpu(texto):
    """Chave de comparação do "ITEM LPU" — sem acento, sem diferença de
    maiúsculas e espaços (pedido do usuário, 2026-10-29, INEP 35281177/NF
    2982): o SAP do financeiro tira o acento ao imprimir o DANFE ("Conversor
    de midia Gigabit Ethernet") e o Relatório EACE mantém ("mídia"); com a
    comparação literal o conversor nunca casava."""
    sem_acento = unicodedata.normalize("NFKD", texto or "")
    sem_acento = "".join(c for c in sem_acento if not unicodedata.combining(c))
    return " ".join(sem_acento.split()).casefold()


def _itens_relatorio_eace_candidatos_por_item_lpu(ri, item_lpu_pdf, catalogo):
    """Fallback de casamento (pedido do usuário, 2026-09-17 — INEP
    53005090/NF 1622: Descrição, Quantidade e Valor batiam certinho, mas o
    sistema acusava "nenhum item vinculado" só porque o Sincronizador
    ainda não tinha preenchido `nota_fiscal`, RN-046 — a Planilha EACE nem
    sempre traz a coluna "Nota Fiscal" já preenchida no momento da
    sincronização). Casa pelo mesmo texto "ITEM LPU" entre os itens que
    ainda não têm NENHUMA Nota Fiscal vinculada — só usado quando o
    casamento é único; mais de 1 candidato é ambíguo, não arrisca escolher
    errado."""
    if not item_lpu_pdf:
        return []
    lote = ri.escola.lote
    return [
        item for item in ri.itens_relatorio_eace.filter(nota_fiscal="")
        if _normalizar_item_lpu(_item_lpu_esperado(item, catalogo, lote)) == _normalizar_item_lpu(item_lpu_pdf)
    ]


def _comparar_nota_fiscal_com_relatorio_eace(ri, documento, dados, catalogo):
    """1 Nota Fiscal (PDF) contra os itens do Lado Relatório EACE (3º
    lado) — casada de preferência pelo número da Nota Fiscal (RN-046,
    `RiItemRelatorioEace.nota_fiscal`), com fallback por Produto/
    Equipamento (ITEM LPU, `_itens_relatorio_eace_candidatos_por_item_lpu`)
    quando esse vínculo ainda não existe. Mesmo lado que origina a
    planilha de faturamento enviada ao financeiro (RN-088). Retorna
    sempre o mesmo formato de dict (`documento_id`, `arquivo`,
    `numero_nf`, `ok`, `motivos`, `avisos`), usado tanto para o resumo
    quanto para o detalhe gravado no histórico
    (`_registrar_historico_validacao_nf`)."""
    base = {"documento_id": documento.pk, "arquivo": documento.arquivo.name}

    if dados["ilegivel"]:
        return {
            **base, "numero_nf": "", "ok": False, "avisos": [],
            "motivos": ["PDF ilegível (arquivo ausente, corrompido ou sem texto)."],
        }

    numero_nf = dados["numero_nf"]
    motivos = []
    if not numero_nf:
        motivos.append("Número da Nota Fiscal não encontrado no PDF.")
    if not dados["itens"]:
        motivos.append("Nenhum item de produto/serviço encontrado no PDF.")
    if motivos:
        return {**base, "numero_nf": numero_nf, "ok": False, "motivos": motivos, "avisos": []}

    itens_sistema = list(ri.itens_relatorio_eace.filter(nota_fiscal=numero_nf))
    casado_por_item_lpu = False
    if not itens_sistema:
        candidatos = _itens_relatorio_eace_candidatos_por_item_lpu(ri, dados["item_lpu"], catalogo)
        if len(candidatos) == 1:
            itens_sistema = candidatos
            casado_por_item_lpu = True

    if not itens_sistema:
        return {
            **base, "numero_nf": numero_nf, "ok": False, "avisos": [],
            "motivos": [
                f'Nenhum item do Relatório EACE (3º lado) está vinculado à Nota Fiscal Nº '
                f'"{numero_nf}", nem foi possível casar com segurança pelo Produto/Equipamento '
                "(ITEM LPU) — confira manualmente."
            ],
        }

    quantidade_sistema = sum(item.quantidade for item in itens_sistema)
    valor_total_sistema = sum(item.quantidade * item.valor_unitario for item in itens_sistema)
    quantidade_pdf = sum(_valor_brl_para_decimal(item["quantidade"]) or Decimal("0") for item in dados["itens"])
    valor_total_pdf = sum(_valor_brl_para_decimal(item["valor_total"]) or Decimal("0") for item in dados["itens"])

    if quantidade_pdf != quantidade_sistema:
        motivos.append(f"Quantidade: NF traz {quantidade_pdf}, sistema espera {quantidade_sistema}.")
    if not _valores_decimais_iguais(valor_total_pdf, valor_total_sistema):
        motivos.append(f"Valor Total: NF traz R$ {valor_total_pdf}, sistema espera R$ {valor_total_sistema}.")

    # Valor Unitário só é comparável de forma direta no caso mais comum (1
    # item do sistema casado com 1 item na NF — RN-046: a Nota Fiscal
    # "cobre a Quantidade inteira daquele item, não por unidade"). Com mais
    # de 1 item somado na mesma Nota Fiscal, fica só a checagem de
    # Quantidade/Valor Total acima — não há como casar cada item da NF com
    # o item certo do sistema sem arriscar um falso positivo.
    if len(itens_sistema) == 1 and len(dados["itens"]) == 1:
        valor_unitario_sistema = itens_sistema[0].valor_unitario
        valor_unitario_pdf = _valor_brl_para_decimal(dados["itens"][0]["valor_unitario"])
        if not _valores_decimais_iguais(valor_unitario_pdf, valor_unitario_sistema):
            motivos.append(
                f"Valor Unitário: NF traz R$ {valor_unitario_pdf}, sistema espera R$ {valor_unitario_sistema}."
            )

    item_lpu_pdf = dados["item_lpu"]
    itens_lpu_esperados = sorted(
        {_item_lpu_esperado(item, catalogo, ri.escola.lote) for item in itens_sistema}
    )
    if (
        item_lpu_pdf
        and itens_lpu_esperados
        and _normalizar_item_lpu(item_lpu_pdf) not in {_normalizar_item_lpu(t) for t in itens_lpu_esperados}
    ):
        motivos.append(
            f'Produto/Equipamento: NF traz "{item_lpu_pdf}", sistema espera '
            f"{' ou '.join(itens_lpu_esperados)}."
        )

    # Pedido do usuário (2026-10-16): sem o CNPJ da EACE na NF o portal
    # mostra o AVISO "Não identificamos o CNPJ da EACE nessa NF" no envio.
    if not dados.get("cnpj_eace", True):
        from apps.integracoes.eace.extrair_dados_pdf import CNPJ_EACE_FORMATADO

        motivos.append(f"CNPJ da EACE ({CNPJ_EACE_FORMATADO}) não encontrado na Nota Fiscal.")

    avisos = []
    if casado_por_item_lpu:
        avisos.append(
            "Casado pelo Produto/Equipamento (ITEM LPU), não pelo Número da Nota Fiscal — "
            "este item ainda não está vinculado a esta Nota Fiscal no Relatório EACE "
            "(rode o Sincronizador para confirmar)."
        )

    return {
        **base, "numero_nf": numero_nf, "ok": not motivos, "motivos": motivos, "avisos": avisos,
        "quantidade_pdf": str(quantidade_pdf), "quantidade_sistema": str(quantidade_sistema),
        "valor_total_pdf": str(valor_total_pdf), "valor_total_sistema": str(valor_total_sistema),
        "item_lpu_pdf": item_lpu_pdf,
    }


def _registrar_historico_validacao_nf(ri, usuario, resultados):
    """Grava o resultado do botão "Validar Notas Fiscais" na linha do
    tempo do RI (`RiHistorico.VALIDACAO_NF`) — resumo curto em `mensagem`
    (limite de 250 caracteres), detalhe completo por Nota Fiscal em
    `resultado_validacao_nf` (JSON). Nunca bloqueia o fluxo do RI — é só
    um registro para o usuário decidir o que fazer com uma divergência
    encontrada (decisão explícita do usuário, 2026-09-17).

    Só grava entrada nova quando o resultado muda em relação à última
    validação já registrada (pedido do usuário, 2026-09-17: clicar várias
    vezes sem nada ter mudado não pode gerar histórico infinito) — a
    mensagem de sucesso/erro na tela (`ri_validar_notas_fiscais_view`)
    continua aparecendo normalmente mesmo quando nada é gravado."""
    ultima_entrada = (
        ri.historico.filter(tipo=RiHistorico.VALIDACAO_NF).order_by("-criado_em").first()
    )
    if ultima_entrada and ultima_entrada.resultado_validacao_nf == resultados:
        return

    divergentes = [r for r in resultados if not r["ok"]]
    if resultados:
        resumo = (
            f"{len(resultados)} Nota(s) Fiscal(is) validada(s) contra o Relatório EACE — "
            f"{len(resultados) - len(divergentes)} OK, {len(divergentes)} com divergência."
        )
    else:
        resumo = "Nenhuma Nota Fiscal (PDF) recebida do financeiro para validar."
    entrada = RiHistorico.objects.create(
        ri=ri, tipo=RiHistorico.VALIDACAO_NF, autor=usuario,
        mensagem=resumo[:250], resultado_validacao_nf=resultados,
    )
    documentos_ids = [r["documento_id"] for r in resultados if r.get("documento_id")]
    if documentos_ids:
        entrada.documentos.set(documentos_ids)


def _documentos_nf_do_ultimo_email_financeiro(ri):
    """RN-005/RN-016: só os PDF de Nota Fiscal do ÚLTIMO e-mail de resposta
    do financeiro — nunca de uma resposta anterior. Necessário porque
    `Documento.ativo` fica sempre `True` para todo PDF já recebido
    (`_salvar_documento`, correção 2026-09-02: o financeiro pode responder
    com mais de 1 Nota Fiscal no mesmo e-mail, então salvar uma nova NF não
    pode aposentar a anterior) — filtrar só por `ativo=True` acumularia
    Notas Fiscais de respostas antigas junto da mais recente (pedido do
    usuário, 2026-09-17: NF enviada errada pro RPA, corrigida e reenviada
    pelo financeiro não pode continuar aparecendo na validação ao lado da
    corrigida). Usa a entrada `RiHistorico.EMAIL` mais recente — cada
    resposta do financeiro grava 1 entrada dessas, com só os `Documento`
    daquela resposta vinculados (`entrada_email.documentos.set(...)`,
    `_processar_mensagem`); um envio AO financeiro (FEAT-008) também usa
    `tipo=EMAIL`, mas nunca preenche `documentos` (usa `anexo`), então não
    interfere aqui — só devolve lista vazia até a próxima resposta chegar."""
    # Faturamento complementar (v1.6.0): entradas do complementar não
    # contam - aqui é só o faturamento normal.
    ultimo_email = (
        ri.historico.filter(tipo=RiHistorico.EMAIL, faturamento_complementar__isnull=True)
        .order_by("-criado_em")
        .first()
    )
    if not ultimo_email:
        return []
    return list(ultimo_email.documentos.filter(tipo=Documento.NOTA_FISCAL_PDF).order_by("id"))


def _ids_documentos_so_de_logs_cancelados(ri):
    """Pedido do usuário (2026-09-25): PDF/XML de processamento RPA
    cancelado (NF errada) não conta para o INEP — nem nos relatórios. Só
    sai o documento que não está ligado a nenhum log ainda válido (o mesmo
    `Documento` pode ter sido escolhido em mais de 1 log)."""
    cancelados, validos = set(), set()
    for log in ri.logs_rpa_eace.all():
        destino = cancelados if log.resultado == LogRpaEace.CANCELADO else validos
        destino.update(pk for pk in (log.documento_pdf_id, log.documento_xml_id) if pk)
    return cancelados - validos


def _documentos_nf_vigentes(ri):
    """PDFs de Nota Fiscal que valem para o INEP nos relatórios: os do
    último e-mail do financeiro (`_documentos_nf_do_ultimo_email_
    financeiro`) + os de processamento RPA manual (NF corrigida recebida
    por fora do e-mail, pedido do usuário 2026-09-25), sem os de
    processamento cancelado."""
    documentos = {doc.pk: doc for doc in _documentos_nf_do_ultimo_email_financeiro(ri)}
    for log in ri.logs_rpa_eace.all():
        if log.criado_manualmente and log.resultado != LogRpaEace.CANCELADO and log.documento_pdf:
            documentos.setdefault(log.documento_pdf.pk, log.documento_pdf)
    excluidos = _ids_documentos_so_de_logs_cancelados(ri)
    return [doc for pk, doc in sorted(documentos.items()) if pk not in excluidos]


def validar_notas_fiscais_financeiro(ri, usuario):
    """Botão "Validar Notas Fiscais" (tela do RI, a formalizar pelo
    Orquestrador em business_rules.md): confere se o financeiro faturou a
    Nota Fiscal (PDF recebido por e-mail, RN-016) conforme os itens já
    confirmados no Lado Relatório EACE (3º lado) — mesmo lado que origina
    a planilha de faturamento enviada ao financeiro (RN-088) e que carrega
    o número da Nota Fiscal por item (RN-046). O casamento entre o PDF e o
    item do sistema é feito pelo número da Nota Fiscal (lido do cabeçalho
    do DANFE, `extrair_numero_nf`) — dentro dele, confere Quantidade,
    Valor Unitário e Valor Total; o texto "ITEM LPU" (Dados Adicionais do
    DANFE) é conferido no lugar da Descrição fiscal do produto, que não
    bate com o nome interno do equipamento (ex.: NF mostra "Conversor de
    Mídia", sistema usa "Switch" — confirmado lendo um DANFE real,
    `doc/Nota Fiscal.pdf`, decisão do usuário em 2026-09-17).

    Roda 1 vez por clique, para os PDF de Nota Fiscal do ÚLTIMO e-mail de
    resposta do financeiro (`_documentos_nf_do_ultimo_email_financeiro`) —
    nunca de uma resposta anterior já corrigida/substituída — mais os de
    processamento RPA manual e sem os de processamento cancelado
    (`_documentos_nf_vigentes`, pedido do usuário 2026-09-25, mesma fonte
    dos relatórios "Faturamento EACE Materiais"). Só lê arquivo
    já salvo localmente, sem abrir portal nem gastar rede. Resultado (por
    PDF: OK/divergente + motivos) fica gravado no histórico do RI, nunca
    bloqueia o fluxo — `RiDivergencia.TIPO_NF_FINANCEIRO` (catálogo
    formal, P-03) fica fora deste primeiro corte, decisão técnica
    reversível e conservadora (CLAUDE.md §9)."""
    from apps.integracoes.eace.extrair_dados_pdf import extrair_dados_validacao_nf

    documentos_nf = _documentos_nf_vigentes(ri)
    catalogo = list(KitPadrao.objects.all())
    resultados = []
    for documento in documentos_nf:
        try:
            dados = extrair_dados_validacao_nf(documento.arquivo.path)
        except Exception:
            logger.exception("Falha ao ler PDF da NF %s para validação.", documento.pk)
            resultados.append({
                "documento_id": documento.pk, "arquivo": documento.arquivo.name,
                "numero_nf": "", "ok": False, "avisos": [],
                "motivos": ["Não foi possível ler o arquivo PDF (ver logs)."],
            })
            continue
        resultados.append(_comparar_nota_fiscal_com_relatorio_eace(ri, documento, dados, catalogo))

    _registrar_historico_validacao_nf(ri, usuario, resultados)
    return resultados


# ==========================================
# FEAT-024 (RN-022): Sincronizador do Lado Relatório EACE — reprocessa o
# arquivo ativo da Planilha EACE (RN-021) sob demanda, filtra pelo INEP do
# RI e lança os itens casados com o catálogo `KitPadrao` como
# `RiItemRelatorioEace`, igual a um lançamento manual (RN-018).
# ==========================================


class PlanilhaEaceSincronizacaoError(Exception):
    """RN-022: bloqueia o Sincronizador — sem Planilha EACE ativa, ou sem
    nenhuma linha para o INEP do RI. Não é um erro de sistema, só falta de
    dado — mesma família de `PlanilhaFaturamentoError`."""


# RN-021 (ajuste 2026-09-02, pedido do usuário): a Planilha EACE chega em
# 2 formatos possíveis — já "tratada" à mão (`;`, sem aspas, formato que
# este sistema sempre aceitou) ou o arquivo bruto exportado direto do
# sistema da EACE (`,`, campos entre aspas — a vírgula também aparece
# dentro dos valores numéricos, formato BR: "21.765,83", só funciona por
# causa das aspas). Detecta sozinho qual dos dois foi enviado, pelo
# cabeçalho — usuário não precisa mais tratar o arquivo à mão antes de
# subir, só anexar o que a EACE manda mesmo.
DELIMITADORES_PLANILHA_EACE = (";", ",")


def _cabecalho_planilha_eace(texto, delimitador):
    """Colunas da 1ª linha de `texto`, já separadas pelo `delimitador`
    informado — usado só para descobrir qual delimitador o arquivo usa de
    fato (`detectar_delimitador_planilha_eace`, abaixo). `csv.reader`
    (não split manual) para respeitar aspas quando houver — a Planilha
    EACE bruta cita os campos, e um título de coluna nunca tem o
    delimitador dentro dele, mas um valor de dado poderia."""
    primeira_linha = texto.split("\n", 1)[0]
    linha = next(csv.reader(io.StringIO(primeira_linha), delimiter=delimitador), [])
    return {coluna.strip() for coluna in linha}


def detectar_delimitador_planilha_eace(texto):
    """RN-021: tenta cada delimitador suportado, nesta ordem, e usa o
    primeiro cujo cabeçalho reconhece todas as colunas obrigatórias
    (`PlanilhaEace.COLUNAS_OBRIGATORIAS`). `None` quando nenhum dos dois
    reconhece — arquivo fora do padrão dos dois formatos aceitos."""
    obrigatorias = set(PlanilhaEace.COLUNAS_OBRIGATORIAS)
    for delimitador in DELIMITADORES_PLANILHA_EACE:
        if obrigatorias <= _cabecalho_planilha_eace(texto, delimitador):
            return delimitador
    return None


def _agrupar_linhas_planilha_eace_por_inep(planilha):
    """RN-022/RN-023: lê o arquivo ativo da Planilha EACE (RN-021) uma
    única vez e agrupa as linhas por "Projeto" (INEP) — mesma normalização
    (8 dígitos, zero à esquerda) já usada na importação de Escola
    (RN-007). Reaproveitado pelo Sincronizador em lote (FEAT-025), que
    processa muitos INEPs de uma vez e não pode reabrir/reler o arquivo a
    cada RI."""
    with planilha.arquivo.open("rb") as arquivo:
        texto = arquivo.read().decode("utf-8-sig")
    # RN-021: o upload (`PlanilhaEaceUploadForm`) já validou que o
    # arquivo está num dos 2 formatos aceitos — aqui só detecta de novo
    # qual dos dois é, sem guardar estado extra no model. `;` como último
    # recurso defensivo (nunca deveria faltar os dois, dado o que o
    # upload já exigiu).
    delimitador = detectar_delimitador_planilha_eace(texto) or ";"
    leitor = csv.DictReader(io.StringIO(texto), delimiter=delimitador)
    agrupado = {}
    for linha in leitor:
        projeto_bruto = (linha.get("Projeto") or "").strip()
        try:
            projeto = str(int(projeto_bruto)).zfill(8)
        except ValueError:
            continue
        agrupado.setdefault(projeto, []).append(linha)
    return agrupado


def _linhas_planilha_eace_para_inep(planilha, inep):
    """RN-022: linhas da Planilha EACE ativa (RN-021) para 1 INEP."""
    return _agrupar_linhas_planilha_eace_por_inep(planilha).get(inep, [])


def casar_planilha_eace_com_catalogo(descricao_planilha, lote):
    """RN-022: casa a "Descrição do Item" da Planilha EACE com o catálogo
    `KitPadrao`. Promovida de `_casar_planilha_com_catalogo` (nome
    público, 2026-09-07) para o Sincronizador do Lado 3 do MIP
    (`apps.escolas.services`, RN-070) reaproveitar a mesma regra de
    casamento, sem duplicá-la — mesmo padrão já usado por
    `KitPadrao.resolver_por_item` (FEAT-034). A Descrição real da
    planilha traz sufixos que o texto
    limpo do catálogo não tem (ex.: "Kit Cobertura Wi-Fi - 12 Access
    Points - Equip - MEGA - CO"), então a comparação exata de texto não
    serve nos dois casos:

    - KIT: mesmo critério de `numero_access_points` já usado no Kit
      Declarado (RN-010 ampliada/FEAT-016) — extrai o número de Access
      Points da descrição e cruza com o catálogo (Unidade "Escola"/
      "Escola-Mês"), restrito ao Lote quando informado.
    - Produto avulso: a Descrição curta do catálogo precisa ser um
      prefixo (sem diferenciar maiúsculas/minúsculas) da Descrição da
      planilha — cobre o mesmo padrão de sufixo (fornecedor/UF) visto nos
      KITs.

    Sem correspondência, devolve `(None, None)` — nenhum valor inventado
    (CLAUDE.md §9). Retorna `(instancia_catalogo, eh_kit)`."""
    numero = _derivar_numero_access_points(descricao_planilha)
    if numero is not None:
        candidato = KitPadrao.resolver_kit_declarado(str(numero), lote=lote)
        return (candidato, True) if candidato else (None, None)

    descricao_normalizada = (descricao_planilha or "").strip().casefold()
    if not descricao_normalizada:
        return None, None
    qs = KitPadrao.objects.exclude(unidade__istartswith="escola")
    if lote is not None:
        qs = qs.filter(lote=lote)
    for candidato in qs:
        referencia = (candidato.descricao_curta or candidato.descricao).strip().casefold()
        if referencia and descricao_normalizada.startswith(referencia):
            return candidato, False
    return None, None


def quantidade_planilha_eace(valor_bruto):
    """"Qtde Produto" da planilha pode vir com separador decimal
    brasileiro (vírgula) — devolve `None` (em vez de inventar 1) quando o
    valor não é um número válido. Promovida de `_quantidade_planilha_eace`
    (nome público, 2026-09-07) — mesmo motivo de
    `casar_planilha_eace_com_catalogo`, acima."""
    texto = (valor_bruto or "").strip().replace(".", "").replace(",", ".")
    try:
        quantidade = int(Decimal(texto))
    except Exception:
        return None
    return quantidade if quantidade > 0 else None


def _valores_fechados_da_linha(linha):
    """RN-022 (ampliada)/RN-046: os 4 campos fechados do Lado Relatório
    EACE — só o Sincronizador preenche, nunca o formulário manual — lidos
    direto da linha da planilha que originou o item. Centraliza a leitura
    usada tanto na criação do item quanto na atualização de um já
    lançado (`_atualizar_campos_fechados_item_existente`, abaixo)."""
    return {
        "num_osp": (linha.get("Num OSP") or "").strip(),
        "validacao_osp": (linha.get("Validação OSP") or "").strip(),
        "nota_fiscal": (linha.get("Nota Fiscal") or "").strip(),
        "status_escola": (linha.get("Status escola") or "").strip(),
    }


def _resumo_item_relatorio_eace(item):
    """RN-062: texto gravado no histórico do RI (RN-008) para o "antes"/
    "depois" de um item do Lado Relatório EACE — mesmo formato já usado em
    `corrigir_valor_itens_relatorio_eace`."""
    return f"{item.descricao_item} — {item.quantidade} un. — R$ {item.valor_unitario:.2f}"


def _atualizar_campos_fechados_item_existente(item_existente, linha):
    """RN-022 (ampliada)/RN-046 (correção, 2026-08-28): item já lançado
    (KIT ou Produto) nunca ganha outro registro ao sincronizar de novo
    (mesma Descrição + Quantidade) — antes deste ajuste, os 4 campos
    fechados (Num OSP, Validação OSP, Nota Fiscal, "Status Equip") só
    eram gravados na criação; um item sincronizado antes de a EACE emitir
    a Nota Fiscal (ou antes de "Status Equip" existir) ficava para sempre
    sem o valor, mesmo depois de subir uma planilha nova com o dado
    presente. Usuário confirmou (2026-08-28) que quer os 4 sempre
    atualizados a cada nova planilha, não só na criação.

    Só atualiza o campo cujo valor novo veio preenchido e é diferente do
    já gravado — planilha com a coluna vazia nunca apaga um valor já
    salvo (mesmo critério conservador da RN-046 original: falta de dado
    não é tratada como "backfill negativo"). `item_existente=None` é
    válido — cobre o caso do KIT ignorado por RN-015 quando é um KIT
    diferente do já lançado (nenhum item para atualizar)."""
    if item_existente is None:
        return
    campos_alterados = []
    for campo, valor_novo in _valores_fechados_da_linha(linha).items():
        if valor_novo and getattr(item_existente, campo) != valor_novo:
            setattr(item_existente, campo, valor_novo)
            campos_alterados.append(campo)
    if campos_alterados:
        item_existente.save(update_fields=campos_alterados)


def sincronizar_relatorio_eace_da_planilha(ri, planilha=None, linhas_por_inep=None):
    """RN-022/FEAT-024: reprocessa o arquivo ativo da Planilha EACE
    (RN-021) sob demanda, filtra pelo INEP do RI e lança os itens casados
    com o catálogo como `RiItemRelatorioEace` — igual a um lançamento
    manual (RN-018): Descrição curta do catálogo, Quantidade da planilha
    (KIT sempre 1, mesmo critério da RN-018), Valor Unitário do catálogo
    — nunca o valor bruto da planilha, que é só conferência (o próprio
    usuário confirmou que já deve bater com o do catálogo).

    Item já lançado (mesma Descrição + Quantidade, e para Produto avulso
    também mesmo Num OSP — RN-094) não duplica ao sincronizar de novo —
    mas os 4 campos fechados (Num OSP, Validação OSP, Nota Fiscal, "Status
    Equip") são atualizados nele quando a planilha ativa trouxer um valor
    novo e diferente do já gravado (correção 2026-08-28,
    `_atualizar_campos_fechados_item_existente`): cobre o caso real de a
    EACE emitir a Nota Fiscal só depois de o item já ter sido
    sincronizado sem ela. RI que já tem um KIT lançado nesse lado
    (RN-015) não ganha outro — a linha da planilha some para a lista
    "kit_ignorado" em vez de bloquear o resto da sincronização, mas o KIT
    já lançado também recebe essa atualização. Item sem correspondência
    no catálogo, ou com Quantidade inválida, nunca é lançado — fica nas
    listas devolvidas para o usuário decidir (CLAUDE.md §9).

    RN-094 (nova, a formalizar pelo Orquestrador em business_rules.md;
    correção de bug, 2026-09-11): a chave de casamento de Produto avulso
    passa a incluir o Num OSP da linha (a de KIT continua só por
    Descrição — RN-015 permite no máximo 1 por INEP, independente do
    OSP). A Planilha EACE real pode trazer 2 linhas com a mesma Descrição
    para o mesmo INEP, vindas de provisões/OSP diferentes (ex.: 2 Nobreak
    comprados em 2 Ordens de Serviço Provisórias distintas) — antes desta
    correção, a 2ª linha colidia com a 1ª (mesma Descrição + Quantidade)
    e virava "duplicado" dela, perdendo o item e sobrescrevendo o Num OSP
    já gravado no lugar de criar um segundo item (caso real do NEP
    53005015, 2 Nobreak com OSP diferente — reportado pelo usuário,
    2026-09-11). Item lançado manualmente (Num OSP em branco) continua
    sendo "confirmado" pela 1ª linha real da mesma Descrição, preenchendo
    o Num OSP nele em vez de virar um item novo ao lado (mesmo
    comportamento de antes desta correção).

    RN-022 (ampliada, 2026-08-27): também grava Num OSP, Validação OSP e
    Nota Fiscal (colunas "Num OSP"/"Validação OSP"/"Nota Fiscal" da mesma
    linha) — campos fechados, só para exibição, nunca preenchidos fora do
    Sincronizador.

    RN-046 (2026-08-28): a coluna "Status escola" é gravada por item
    (`RiItemRelatorioEace.status_escola`), para exibição no Lado 3 e para
    o alerta de divergência entre produtos do mesmo RI
    (`comparar_status_escola_relatorio`).

    RN-024 (2026-08-27, **retirada em 2026-09-02**): esta função chegou a
    concluir o RI automaticamente (`Ri.status = FATURAMENTO_CONCLUIDO`)
    quando alguma linha trazia "Status escola" = "Conectada". Usuário
    pediu a remoção — sincronizar o Relatório EACE não deve mais alterar
    o status do RI, só lançar os itens do Lado 3. Ver `business_rules.md`
    (RN-024 marcada como retirada).

    `planilha`/`linhas_por_inep` são atalhos internos do Sincronizador em
    lote (RN-023/FEAT-025): quando informados, pulam a busca da Planilha
    ativa e a releitura do arquivo, já feitas uma única vez para todos os
    RIs do lote. Chamada normal (botão individual do RI) não informa
    nenhum dos dois — comportamento idêntico ao de antes.

    RN-062 (2026-09-04): fora de "Implantação EACE"/"Em Andamento", a
    Planilha EACE ativa passa a ser a fonte de verdade do Lado 3 para
    aquele INEP — usuário reportou que rodar uma planilha nova com menos
    equipamentos que a anterior não removia os itens que sumiram (ex.:
    planilha 1 com 3 equipamentos, planilha 2 com 2 — o 3º item antigo
    ficava para sempre). A partir desses status, cada sincronização:
    - Reconhece o mesmo item quando só a Quantidade/Valor mudou (casa por
      Descrição, não mais por Descrição+Quantidade) e ATUALIZA em vez de
      criar um item duplicado.
    - Remove o item que a planilha ativa não traz mais para aquele INEP —
      mas só quando `origem_sincronizador=True` (o próprio Sincronizador
      lançou/confirmou esse item antes); item lançado manualmente nunca é
      removido por uma sincronização (decisão do usuário, 2026-09-04).
    - Grava, na linha do tempo do RI (RN-008), o antes/depois de toda
      criação/atualização/remoção causada por este modo (`resultado
      ["atualizados"]`/`resultado["removidos"]`, abaixo) — view que chama
      esta função é quem grava (mesmo padrão já usado para `criados`).
    Em "Implantação EACE"/"Em Andamento" o comportamento é o de sempre
    (casamento por Descrição+Quantidade, nunca remove) — usuário confirmou
    que o histórico só importa a partir dali.

    Levanta `PlanilhaEaceSincronizacaoError` só quando não há nada para
    processar (sem Planilha EACE ativa, ou sem nenhuma linha para o
    INEP) — a view converte em mensagem de erro."""
    if planilha is None:
        planilha = PlanilhaEace.ativa()
        if not planilha:
            raise PlanilhaEaceSincronizacaoError(
                "Nenhuma Planilha EACE ativa. Envie o arquivo em Administrador > "
                "Planilha EACE antes de sincronizar."
            )

    escola = ri.escola
    if linhas_por_inep is not None:
        linhas = linhas_por_inep.get(escola.inep, [])
    else:
        linhas = _linhas_planilha_eace_para_inep(planilha, escola.inep)
    if not linhas:
        raise PlanilhaEaceSincronizacaoError(
            f"Nenhum item encontrado na Planilha EACE para o INEP {escola.inep}."
        )

    # RN-062: fora de "Implantação EACE"/"Em Andamento" a planilha ativa
    # vira a fonte de verdade do Lado 3 (ver docstring) — nesses 2 status
    # iniciais, mantém o comportamento de sempre (só soma, nunca remove).
    substituir_pela_ultima_planilha = ri.status not in (Ri.IMPLANTACAO_EACE, Ri.ANDAMENTO)

    itens_existentes_lista = list(ri.itens_relatorio_eace.all())
    # RN-062: índice por Descrição — casa KIT (RN-015 permite no máximo 1
    # por INEP, independente do OSP) e, no modo "substituir pela última
    # planilha", também reconhece o mesmo Produto avulso quando só a
    # Quantidade/Valor mudou de uma planilha para outra.
    itens_existentes_por_descricao = {item.descricao_item: item for item in itens_existentes_lista}
    # RN-094 (2026-09-11): índice de Produto avulso por Descrição + Num
    # OSP. Sem isto, 2 linhas com a mesma Descrição e Num OSP diferentes
    # no mesmo INEP (2 provisões/OSP distintos comprando o mesmo
    # equipamento, ex.: 2 Nobreak) colidiam no índice só por Descrição — a
    # 2ª linha virava "duplicado" da 1ª, perdendo o item e sobrescrevendo
    # o Num OSP já gravado (caso real do NEP 53005015). Item lançado
    # manualmente nasce com Num OSP em branco — fica indexado em
    # `(descrição, "")`, e a 1ª linha real com essa Descrição o "confirma"
    # (fallback logo abaixo, no loop), preenchendo o Num OSP nele em vez
    # de criar um item novo ao lado.
    itens_existentes_por_descricao_osp = {
        (item.descricao_item, item.num_osp): item for item in itens_existentes_lista
    }
    itens_confirmados = set()  # RN-094: por pk do item (2 itens podem repetir a Descrição, acima).
    kit_existente_no_ri = next((item for item in itens_existentes_lista if item.eh_kit), None)
    kit_ja_lancado = kit_existente_no_ri is not None

    resultado = {
        "criados": [],
        "duplicados": [],
        "sem_correspondencia": [],
        "kit_ignorado": [],
        "quantidade_invalida": [],
        # RN-062: só preenchidos no modo "substituir pela última planilha".
        "atualizados": [],  # [(item, resumo_anterior)]
        "removidos": [],  # [(descricao_item, quantidade, valor_unitario, eh_kit)]
    }

    for linha in linhas:
        descricao_planilha = (linha.get("Descrição do Item") or "").strip()
        if not descricao_planilha:
            continue

        catalogo, eh_kit = casar_planilha_eace_com_catalogo(descricao_planilha, escola.lote)
        if not catalogo:
            resultado["sem_correspondencia"].append(descricao_planilha)
            continue

        if eh_kit:
            quantidade = 1  # RN-018: KIT sempre quantidade 1 (kit fechado da escola).
        else:
            quantidade = quantidade_planilha_eace(linha.get("Qtde Produto"))
            if quantidade is None:
                resultado["quantidade_invalida"].append(descricao_planilha)
                continue

        descricao_item = catalogo.descricao_curta or catalogo.descricao
        num_osp_linha = (linha.get("Num OSP") or "").strip()
        item_mesma_descricao = itens_existentes_por_descricao.get(descricao_item)
        # RN-094: Produto avulso casa também pelo Num OSP da linha — KIT
        # continua casando só por Descrição (`item_mesma_descricao`, acima
        # — RN-015 permite no máximo 1 KIT por INEP, independente do OSP).
        if eh_kit:
            item_correspondente = item_mesma_descricao
        else:
            item_correspondente = itens_existentes_por_descricao_osp.get((descricao_item, num_osp_linha))
            if item_correspondente is None and num_osp_linha:
                # Item lançado manualmente (Num OSP em branco) confirmado
                # pela 1ª linha real desta Descrição (RN-062) — a chave
                # "sem OSP" sai do índice assim que usada, para uma 2ª
                # linha com outro Num OSP (2 equipamentos de verdade, não
                # o mesmo item) não reaproveitar o mesmo slot.
                item_correspondente = itens_existentes_por_descricao_osp.pop((descricao_item, ""), None)
                if item_correspondente is not None:
                    itens_existentes_por_descricao_osp[(descricao_item, num_osp_linha)] = item_correspondente

        # RN-015 (estendida pela RN-018): comportamento de sempre (RN-046)
        # preservado fora do modo RN-062 — KIT já lançado sempre cai em
        # "kit_ignorado", mesmo com a mesma Descrição (só os campos
        # fechados são atualizados nele, logo abaixo). Dentro do modo
        # RN-062, quando o KIT já lançado é a MESMA Descrição desta linha,
        # cai no bloco de atualização abaixo em vez de "kit_ignorado" —
        # só permite ignorar/bloquear quando a planilha traz um KIT
        # diferente do já lançado (RN-015 continua valendo: nunca 2 KIT).
        if eh_kit and kit_ja_lancado and not (
            substituir_pela_ultima_planilha and item_mesma_descricao is not None
        ):
            resultado["kit_ignorado"].append(descricao_item)
            _atualizar_campos_fechados_item_existente(item_mesma_descricao, linha)
            # RN-062: o KIT já lançado (RN-015, sempre 1 por INEP) fica
            # protegido de remoção mesmo sem ser confirmado por esta linha
            # — é justamente o caso de a planilha trazer um KIT diferente
            # do já lançado, que esta regra ignora de propósito; sem isto,
            # o KIT que deveria ficar intacto seria removido no final por
            # "não veio na planilha".
            if kit_existente_no_ri is not None:
                itens_confirmados.add(kit_existente_no_ri.pk)
            continue

        if substituir_pela_ultima_planilha and item_correspondente is not None:
            # RN-062: mesmo item de antes (mesma Descrição, e para Produto
            # avulso também mesmo Num OSP — RN-094) — atualiza em vez de
            # duplicar, mesmo que a Quantidade/Valor tenha mudado.
            itens_confirmados.add(item_correspondente.pk)
            valor_unitario_novo = catalogo.valor_faturavel
            if (
                item_correspondente.quantidade != quantidade
                or item_correspondente.valor_unitario != valor_unitario_novo
            ):
                resumo_anterior = _resumo_item_relatorio_eace(item_correspondente)
                item_correspondente.quantidade = quantidade
                item_correspondente.valor_unitario = valor_unitario_novo
                item_correspondente.origem_sincronizador = True
                item_correspondente.save(
                    update_fields=["quantidade", "valor_unitario", "origem_sincronizador"]
                )
                resultado["atualizados"].append((item_correspondente, resumo_anterior))
            else:
                resultado["duplicados"].append(descricao_item)
                if not item_correspondente.origem_sincronizador:
                    item_correspondente.origem_sincronizador = True
                    item_correspondente.save(update_fields=["origem_sincronizador"])
            _atualizar_campos_fechados_item_existente(item_correspondente, linha)
            continue

        if item_correspondente is not None and item_correspondente.quantidade == quantidade:
            resultado["duplicados"].append(descricao_item)
            _atualizar_campos_fechados_item_existente(item_correspondente, linha)
            continue

        item = RiItemRelatorioEace.objects.create(
            ri=ri,
            descricao_item=descricao_item,
            quantidade=quantidade,
            valor_unitario=catalogo.valor_faturavel,
            eh_kit=eh_kit,
            # RN-062: item nasce já marcado como vindo do Sincronizador só
            # quando esta sincronização opera no modo "substituir pela
            # última planilha" — fora dele, mantém `False` (irrelevante,
            # nenhuma remoção acontece fora desse modo).
            origem_sincronizador=substituir_pela_ultima_planilha,
            # RN-022 (ampliada)/RN-046: campos fechados, só de exibição —
            # lidos direto da mesma linha da planilha que originou o item.
            **_valores_fechados_da_linha(linha),
        )
        itens_existentes_por_descricao[descricao_item] = item
        itens_existentes_por_descricao_osp[(descricao_item, num_osp_linha)] = item
        resultado["criados"].append(item)
        if eh_kit:
            kit_ja_lancado = True

    if substituir_pela_ultima_planilha:
        # RN-062: item que o Sincronizador tinha lançado/confirmado antes,
        # mas que a planilha ativa não traz mais para este INEP — remove e
        # registra o "antes" no histórico (a view grava o "depois").  Item
        # lançado manualmente (`origem_sincronizador=False`) nunca entra
        # aqui, mesmo ausente da planilha.
        # RN-094: itera a lista original de itens já existentes (por
        # pk), não mais um dicionário por Descrição — desde que 2 itens
        # podem compartilhar a mesma Descrição (Produto avulso com Num OSP
        # diferente), aquele dicionário descartava um dos dois antes mesmo
        # de chegar aqui.
        for item in itens_existentes_lista:
            if item.pk in itens_confirmados or not item.origem_sincronizador:
                continue
            resultado["removidos"].append(
                (item.descricao_item, item.quantidade, item.valor_unitario, item.eh_kit)
            )
            item.delete()

    if resultado["criados"] or resultado["atualizados"] or resultado["removidos"]:
        sincronizar_divergencia_kit_relatorio(ri)
    # Itens já carregados acima — evita 1 consulta por RI no "Sincronizar
    # todas as RI" (mesmo cuidado de N+1 do RN-062).
    tem_lado3 = len(itens_existentes_lista) - len(resultado["removidos"]) + len(resultado["criados"]) > 0
    avancar_implantacao_com_lado3(ri, tem_lado3=tem_lado3)

    return resultado


def avancar_implantacao_com_lado3(ri, usuario=None, tem_lado3=None):
    """Pedido do usuário (2026-09-26; a formalizar pelo Orquestrador em
    business_rules.md): RI em "Implantação EACE" com o Lado Relatório EACE
    (3º lado) preenchido vai para "Em Andamento" — pelo Sincronizador
    (`usuario=None`, rotina automática) ou por lançamento manual. Única
    exceção à RN-024 retirada (sincronizar não mexia no status do RI)."""
    if ri.status != Ri.IMPLANTACAO_EACE:
        return
    if tem_lado3 is None:
        tem_lado3 = ri.itens_relatorio_eace.exists()
    if tem_lado3:
        trocar_status_com_log(ri, Ri.ANDAMENTO, usuario=usuario)


# RI "bloqueado pelo status" no resumo do lote (RN-023) — mesmo texto usado
# pela view para não duplicar a string em dois lugares.
RI_BLOQUEADO_FATURAMENTO_CONCLUIDO = "bloqueado_status"
RI_SEM_LINHA_NA_PLANILHA = "sem_linha_planilha"


def sincronizar_relatorio_eace_de_todas_as_ri():
    """RN-023/FEAT-025: aplica `sincronizar_relatorio_eace_da_planilha` ao
    RI "atual" (o mais recente) de cada Escola de uma vez só — mesmo
    critério de "RI atual" já usado no grid (FEAT-007) — sem precisar abrir
    RI por RI. Só levanta `PlanilhaEaceSincronizacaoError` quando não há
    Planilha EACE ativa (nada a processar); pendência de um RI (sem linha
    na planilha para o INEP dele, ou bloqueado pelo status "Faturamento
    Concluído", RN-020) nunca interrompe os demais — entra no resumo
    devolvido, para o Administrador decidir/agir manualmente (CLAUDE.md
    §9).

    RN-049 (2026-09-02): Escola sem nenhum RI ainda, mas com linha na
    Planilha EACE ativa para o INEP dela, ganha um RI novo aqui mesmo —
    nasce com status "Implantação EACE" (`Ri.IMPLANTACAO_EACE`, mesmo
    padrão do "Iniciar RI" manual, `ri_iniciar_view`), e o Sincronizador
    processa os itens do Lado Relatório EACE nele em seguida, na mesma
    passada. Escola sem nenhuma linha na planilha continua sem RI — não
    cria um RI vazio sem motivo (CLAUDE.md §9).

    Devolve uma lista de `(ri, resultado)`, na mesma ordem de `Escola`
    (por nome); `resultado` é o dicionário de
    `sincronizar_relatorio_eace_da_planilha` para quem foi processado, ou
    uma das constantes `RI_BLOQUEADO_FATURAMENTO_CONCLUIDO`/
    `RI_SEM_LINHA_NA_PLANILHA` para quem foi pulado."""
    planilha = PlanilhaEace.ativa()
    if not planilha:
        raise PlanilhaEaceSincronizacaoError(
            "Nenhuma Planilha EACE ativa. Envie o arquivo em Administrador > "
            "Planilha EACE antes de sincronizar."
        )
    # Arquivo lido e agrupado por INEP 1 única vez para o lote inteiro —
    # `sincronizar_relatorio_eace_da_planilha` reabrir o arquivo a cada RI
    # não escalaria com o número de Escolas do sistema.
    linhas_por_inep = _agrupar_linhas_planilha_eace_por_inep(planilha)

    # Mesmo prefetch do grid (FEAT-007): 1 consulta para todas as Escolas,
    # 1 para todos os RIs (já ordenados, o primeiro de cada Escola é o
    # atual) — evita N+1 ao processar o sistema inteiro de uma vez.
    escolas = Escola.objects.order_by("nome").prefetch_related(
        Prefetch("ris", queryset=Ri.objects.order_by("-criado_em"))
    )

    processados = []
    for escola in escolas:
        ris_da_escola = list(escola.ris.all())
        if not ris_da_escola:
            # RN-049: só cria o RI quando há de fato algo pra sincronizar
            # (linha na planilha pra este INEP) — senão continua sem RI,
            # igual ao comportamento de antes.
            if not linhas_por_inep.get(escola.inep):
                continue
            ri = Ri.objects.create(escola=escola, status=Ri.IMPLANTACAO_EACE)
        else:
            ri = ris_da_escola[0]
        if ri.faturamento_encerrado:
            processados.append((ri, RI_BLOQUEADO_FATURAMENTO_CONCLUIDO))
            continue
        try:
            resultado = sincronizar_relatorio_eace_da_planilha(
                ri, planilha=planilha, linhas_por_inep=linhas_por_inep
            )
        except PlanilhaEaceSincronizacaoError:
            # Só pode ser "sem linha para o INEP" — a Planilha ativa já foi
            # conferida acima, antes do laço.
            processados.append((ri, RI_SEM_LINHA_NA_PLANILHA))
            continue
        processados.append((ri, resultado))

    return processados


# ==========================================
# Correção pontual de dados (2026-08-31, a pedido do usuário via
# `python manage.py copiar_itens_relatorio_eace_para_ixc`): NÃO é um novo
# Sincronizador nem altera o comportamento de RN-022/RN-023 daqui pra
# frente — usuário confirmou (CLAUDE.md §9) que é execução única para
# corrigir RIs já sincronizados no Lado Relatório EACE (3º lado) que ainda
# não têm nenhum item lançado no Lado IXC (2º lado). Copia os mesmos itens
# para o Lado IXC só quando o RI está "conectado" — `Ri.status ==
# FATURAMENTO_CONCLUIDO` (RN-024) — e TODOS os itens do Lado 3 daquele RI
# já estão com Nota Fiscal preenchida (usuário confirmou, 2026-08-31, que
# "Validação OSP" não entra no filtro — só NF + conectada).
#
# "Conectado" usa `Ri.status`, não o campo `RiItemRelatorioEace.status_escola`
# (RN-046): checado nos dados reais em 2026-08-31, quase todo item
# existente tem esse campo em branco — RIs concluídos antes de a RN-046
# existir (2026-08-28) nunca tiveram o campo backfillado, porque o
# Sincronizador em lote pula RI já em "Faturamento Concluído"
# (`RI_BLOQUEADO_FATURAMENTO_CONCLUIDO`, RN-020) e nunca mais revisita os
# itens. `Ri.status == FATURAMENTO_CONCLUIDO` é o sinal confiável — só
# chega nesse status via RN-024 (achou "Conectada" na planilha em algum
# sync passado) ou conclusão manual, os dois casos válidos aqui.
# ==========================================


def identificar_ris_lado3_com_nf_sem_lado2():
    """Levanta os RIs elegíveis para a cópia Lado 3 → Lado 2 (ver cabeçalho
    acima) e a contagem de RIs pulados, para o management command reportar
    antes de gravar qualquer coisa (execução em modo simulação por
    padrão).

    Devolve `(elegiveis, pulados_status_incompleto, pulados_ja_tem_lado2)`:
    - `elegiveis`: lista de `Ri` prontos para a cópia.
    - `pulados_status_incompleto`: RI "Faturamento Concluído" com pelo
      menos 1 item do Lado 3 sem Nota Fiscal.
    - `pulados_ja_tem_lado2`: RI que já tem ao menos 1 item lançado no Lado
      IXC — nunca sobrescrito por esta correção.
    """
    ris = (
        Ri.objects.filter(Ri.q_faturamento_encerrado())
        .prefetch_related("itens_relatorio_eace", "itens_ixc")
    )

    elegiveis = []
    pulados_status_incompleto = 0
    pulados_ja_tem_lado2 = 0

    for ri in ris:
        itens_lado3 = list(ri.itens_relatorio_eace.all())
        todos_com_nf = bool(itens_lado3) and all(item.nota_fiscal for item in itens_lado3)
        if not todos_com_nf:
            pulados_status_incompleto += 1
            continue
        if ri.itens_ixc.exists():
            pulados_ja_tem_lado2 += 1
            continue
        elegiveis.append(ri)

    return elegiveis, pulados_status_incompleto, pulados_ja_tem_lado2


def copiar_itens_lado3_para_lado2(ris_elegiveis):
    """Aplica a cópia identificada por `identificar_ris_lado3_com_nf_sem_lado2`:
    para cada RI, cria no Lado IXC uma réplica exata (descrição,
    quantidade, valor unitário, `eh_kit`) de cada item já lançado no Lado
    Relatório EACE, registra o log da linha do tempo (RN-008) e recalcula
    a divergência formal Lado IXC × Lado Relatório EACE (RN-003) — mesma
    chamada já feita depois de qualquer lançamento manual nesses lados.
    Não valida de novo os critérios de elegibilidade (responsabilidade de
    quem chamou). Devolve o total de itens criados."""
    total_itens = 0
    with transaction.atomic():
        for ri in ris_elegiveis:
            for item in ri.itens_relatorio_eace.all():
                novo_item = RiItemIxc.objects.create(
                    ri=ri,
                    descricao_item=item.descricao_item,
                    quantidade=item.quantidade,
                    valor_unitario=item.valor_unitario,
                    eh_kit=item.eh_kit,
                )
                resumo = f"{novo_item.descricao_item} — {novo_item.quantidade} un. (copiado do Lado Relatório EACE)"
                campo = "KIT Instalado (Lado IXC)" if novo_item.eh_kit else "Produto (Lado IXC)"
                RiHistorico.objects.create(
                    ri=ri,
                    tipo=RiHistorico.LOG_CAMPO,
                    autor=None,
                    campo=campo,
                    valor_anterior="",
                    valor_novo=resumo,
                )
                auditar(
                    None,
                    Auditoria.ALTERACAO_CAMPO,
                    entidade="Ri",
                    entidade_id=ri.pk,
                    campo=campo,
                    valor_anterior="",
                    valor_novo=resumo,
                )
                total_itens += 1
            sincronizar_divergencia_kit_relatorio(ri)

    return total_itens


# ==========================================
# Correção pontual de dados (2026-08-31, a pedido do usuário via
# `python manage.py corrigir_valor_itens_relatorio_eace`): o commit que
# criou `KitPadrao.valor_faturavel` (só equipamento, sem somar serviço —
# antes o Valor Unitário do KIT/Produto faturado vinha inflado com
# equipamento + serviço) corrigiu a resolução de preço só para itens
# NOVOS (Sincronizador e lançamento manual, RN-018). O valor gravado é um
# "retrato histórico" (mesmo motivo da RN-018, não é FK pro catálogo) —
# nunca recalculado sozinho depois de gravado. Item do Lado Relatório
# EACE (3º lado) lançado/sincronizado ANTES dessa correção continua com o
# valor antigo, inflando "Valor já Faturado" (RN-026) e qualquer outro
# lugar que leia `RiItemRelatorioEace.valor_unitario`.
# ==========================================


def identificar_itens_relatorio_eace_valor_desatualizado():
    """Levanta os itens do Lado Relatório EACE cujo Valor Unitário
    gravado não bate com `KitPadrao.valor_faturavel` (o valor correto, só
    equipamento) — mesma resolução de catálogo já usada para itens novos
    (`_resolver_catalogo_ixc`, RN-013/018: KIT casa pelo número de Access
    Points, Produto casa por descrição + Lote da escola).

    Devolve `(desatualizados, sem_catalogo)`:
    - `desatualizados`: lista de `(item, valor_correto)`.
    - `sem_catalogo`: itens cujo catálogo não foi encontrado (KIT sem
      número de Access Points reconhecível na descrição, ou Produto sem
      cadastro para o Lote da escola) — não dá pra saber o valor correto,
      ficam de fora sem alterar nada."""
    desatualizados = []
    sem_catalogo = []
    itens = RiItemRelatorioEace.objects.select_related("ri__escola")
    for item in itens:
        catalogo = _resolver_catalogo_ixc(item.descricao_item, item.eh_kit, item.ri.escola.lote)
        if catalogo is None:
            sem_catalogo.append(item)
            continue
        valor_correto = catalogo.valor_faturavel
        if valor_correto != item.valor_unitario:
            desatualizados.append((item, valor_correto))
    return desatualizados, sem_catalogo


def corrigir_valor_itens_relatorio_eace(desatualizados):
    """Aplica a correção identificada por
    `identificar_itens_relatorio_eace_valor_desatualizado`: grava o valor
    correto em cada item, registra o log da linha do tempo (RN-008) e
    recalcula a divergência formal Lado IXC × Lado Relatório EACE (RN-003)
    1 vez por RI afetado. Devolve o total de itens corrigidos."""
    ris_afetados = {}
    with transaction.atomic():
        for item, valor_correto in desatualizados:
            valor_anterior = f"{item.descricao_item} — {item.quantidade} un. — R$ {item.valor_unitario:.2f}"
            item.valor_unitario = valor_correto
            item.save(update_fields=["valor_unitario"])
            valor_novo = f"{item.descricao_item} — {item.quantidade} un. — R$ {item.valor_unitario:.2f}"
            RiHistorico.objects.create(
                ri=item.ri,
                tipo=RiHistorico.LOG_CAMPO,
                autor=None,
                campo="Item do Relatório EACE (valor corrigido)",
                valor_anterior=valor_anterior,
                valor_novo=valor_novo,
            )
            auditar(
                None,
                Auditoria.ALTERACAO_CAMPO,
                entidade="Ri",
                entidade_id=item.ri_id,
                campo="Item do Relatório EACE (valor corrigido)",
                valor_anterior=valor_anterior,
                valor_novo=valor_novo,
            )
            ris_afetados[item.ri_id] = item.ri
        for ri in ris_afetados.values():
            sincronizar_divergencia_kit_relatorio(ri)

    return len(desatualizados)


# ==========================================
# FEAT-009 (RF-08/RF-09/RF-19, RN-005/RN-009): leitura da resposta do
# financeiro na caixa própria do sistema, por polling (~5 min,
# architecture.md "Fluxo de e-mail com o financeiro") via Microsoft Graph
# (delta query) — IMAP com usuário/senha foi tentado e não funciona mais
# nessa caixa (Basic Auth aposentada pela Microsoft; confirmado em
# 2026-08-25 direto com o servidor real: "AUTHENTICATE failed. Provided
# authentication mechanism is not supported."). Reaproveita só o *padrão*
# de código já usado no `modulo-posVenda`
# (`apps/integracoes/email/sincronizar_respostas_email_cotacao.py`) — o
# app do Azure (Client ID/Secret/Tenant) é exclusivo deste sistema; nunca
# reaproveitar `GRAPH_EMAIL_REPLIES_*` (aquele é do modulo-posVenda; usar
# os dois juntos criaria uma dependência entre sistemas independentes,
# decisão confirmada pelo usuário em 2026-08-25). A cadência do polling em
# si (agendamento) é responsabilidade do DevOps; esta rotina só faz uma
# passada e devolve.
#
# Escopo desta primeira versão (RN-005): confere que a resposta tem a
# mesma quantidade de PDF e XML — 1 ou mais Notas Fiscais no mesmo e-mail,
# correção 2026-09-02 — e que o INEP é identificável pelo código de
# rastreio do assunto (RN-009) — isso já é o critério completo descrito na
# exceção da RN-005 ("quantidade de PDF diferente da de XML, ou sem INEP
# identificável" não bloqueia, só alerta). Comparar o CONTEÚDO da Nota Fiscal/XML contra os
# itens do lado IXC para detectar divergência "NF × financeiro" (RN-003)
# não está implementado aqui: a RN-003 já registra em aberto o critério
# exato de casamento entre itens, e não há especificação de que campo do
# XML da NFe corresponde a qual dado do RI — decisão de negócio pendente,
# não uma lacuna técnica (CLAUDE.md §9, "nunca inventar regra ausente").
# ==========================================

GRAPH_BASE_URL = "https://graph.microsoft.com/v1.0"


class EmailFinanceiroSyncError(Exception):
    """Falha ao autenticar/ler a caixa do financeiro no Microsoft Graph —
    não é o caso de "e-mail fora do padrão" (RN-005), que não é erro."""


def _graph_habilitado():
    return bool(
        settings.GRAPH_FINANCEIRO_ENABLED
        and settings.GRAPH_FINANCEIRO_CLIENT_ID
        and settings.GRAPH_FINANCEIRO_CLIENT_SECRET
        and settings.GRAPH_FINANCEIRO_TENANT_ID
    )


def _resolver_caixa():
    caixa = (settings.GRAPH_FINANCEIRO_MAILBOX or settings.DEFAULT_FROM_EMAIL or "").strip().lower()
    if not caixa:
        raise EmailFinanceiroSyncError(
            "Não foi possível determinar a caixa monitorada do financeiro "
            "(GRAPH_FINANCEIRO_MAILBOX/DEFAULT_FROM_EMAIL vazios)."
        )
    return caixa


def _obter_token():
    """Isolado à parte para o teste substituir por um dublê — fala com o
    Microsoft Graph de verdade, não dá para testar direto."""
    tenant_id = settings.GRAPH_FINANCEIRO_TENANT_ID.strip()
    resposta = requests.post(
        f"https://login.microsoftonline.com/{tenant_id}/oauth2/v2.0/token",
        data={
            "client_id": settings.GRAPH_FINANCEIRO_CLIENT_ID,
            "client_secret": settings.GRAPH_FINANCEIRO_CLIENT_SECRET,
            "grant_type": "client_credentials",
            "scope": "https://graph.microsoft.com/.default",
        },
        timeout=settings.GRAPH_FINANCEIRO_TIMEOUT,
    )
    try:
        corpo = resposta.json()
    except ValueError:
        corpo = {"raw": resposta.text}

    if resposta.status_code >= 400 or "access_token" not in corpo:
        raise EmailFinanceiroSyncError(
            f"Falha ao autenticar no Microsoft Graph: "
            f"{corpo.get('error_description') or corpo.get('error') or corpo}"
        )
    return corpo["access_token"]


def _graph_get(url, token, params=None):
    resposta = requests.get(
        url,
        headers={"Authorization": f"Bearer {token}"},
        params=params,
        timeout=settings.GRAPH_FINANCEIRO_TIMEOUT,
    )
    if resposta.status_code >= 400:
        raise EmailFinanceiroSyncError(f"Falha na leitura do Microsoft Graph: {resposta.text}")
    return resposta


def _buscar_mime(caixa, id_mensagem, token):
    """`Accept: message/rfc822` devolve o e-mail bruto — mesmo formato que
    `_processar_mensagem` já sabe interpretar (parsing testado à parte,
    sem depender de rede)."""
    url = f"{GRAPH_BASE_URL}/users/{quote(caixa, safe='')}/messages/{quote(id_mensagem, safe='')}/$value"
    resposta = requests.get(
        url,
        headers={"Authorization": f"Bearer {token}", "Accept": "message/rfc822"},
        timeout=settings.GRAPH_FINANCEIRO_TIMEOUT,
    )
    if resposta.status_code >= 400:
        raise EmailFinanceiroSyncError(f"Falha ao baixar a mensagem do Microsoft Graph: {resposta.text}")
    return resposta.content


def _parametros_iniciais():
    """Primeira sincronização (sem delta link salvo ainda): limita à janela
    de dias configurada, não ao histórico inteiro da caixa."""
    desde = timezone.now() - timedelta(days=settings.GRAPH_FINANCEIRO_INITIAL_LOOKBACK_DAYS)
    desde_utc = desde.astimezone(dt_timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {
        "changeType": "created",
        "$select": "id,internetMessageId,subject,from,receivedDateTime",
        "$filter": f"receivedDateTime ge {desde_utc}",
        "$top": "50",
    }


def _decodificar_cabecalho(valor):
    """Assunto de e-mail pode vir em "encoded-word" MIME (`=?UTF-8?B?...?=`)
    — decodifica para texto simples antes de procurar o código de
    rastreio (RN-009)."""
    if not valor:
        return ""
    partes = decode_header(valor)
    texto = ""
    for fragmento, codificacao in partes:
        if isinstance(fragmento, bytes):
            texto += fragmento.decode(codificacao or "utf-8", errors="replace")
        else:
            texto += fragmento
    return texto


def _classificar_anexos(mensagem):
    """Separa os anexos do e-mail em PDF e XML (RN-005) pelo Content-Type —
    ignora o corpo do e-mail (texto/HTML sem `Content-Disposition:
    attachment`)."""
    pdfs = []
    xmls = []
    for parte in mensagem.walk():
        if parte.get_content_disposition() != "attachment":
            continue
        tipo = parte.get_content_type()
        payload = parte.get_payload(decode=True)
        if not payload:
            continue
        nome = parte.get_filename() or ""
        if tipo == "application/pdf" or nome.lower().endswith(".pdf"):
            pdfs.append((nome or "nota_fiscal.pdf", payload))
        elif tipo in ("text/xml", "application/xml") or nome.lower().endswith(".xml"):
            xmls.append((nome or "nota_fiscal.xml", payload))
    return pdfs, xmls


def _salvar_documento(ri, tipo, nome_arquivo, payload):
    """RF-08/RN-005 (correção 2026-09-02): grava cada arquivo recebido como
    um novo `Documento`, sem aposentar os anteriores do mesmo tipo. Antes,
    salvar um novo PDF/XML desativava o anterior (pensado para "resposta
    corrigida" substituindo a antiga) — mas o financeiro pode responder com
    mais de 1 Nota Fiscal no mesmo e-mail (usuário reportou, INEP
    35095874: vieram 2 NFs, 2 PDF + 2 XML), e desativar o 1º PDF ao salvar
    o 2º, na mesma resposta, perderia a primeira NF. `versao` continua
    incrementando por tipo, só como registro histórico de ordem de
    chegada — `ativo` fica sempre `True` (o model já expõe o campo para uma
    eventual necessidade futura de aposentar algum documento à parte)."""
    ultima_versao = (
        Documento.objects.filter(ri=ri, tipo=tipo).order_by("-versao").values_list("versao", flat=True).first()
        or 0
    )
    documento = Documento(ri=ri, tipo=tipo, versao=ultima_versao + 1, ativo=True, recebido_em=timezone.now())
    documento.arquivo.save(nome_arquivo, ContentFile(payload), save=False)
    documento.save()
    return documento


# RN-016 (correção 2026-09-02): domínio de e-mail do financeiro de verdade
# (mesmo domínio de `DESTINATARIOS_FINANCEIRO`, em `apps/ri/views.py`) —
# único remetente aceito para uma mensagem contar como "resposta do
# financeiro" e avançar o status do RI. Usuário reportou falso positivo
# (INEP 35271561): o código de rastreio (RN-009) identifica só o RI de
# origem, não confirma quem respondeu — qualquer remetente com o código no
# assunto (reencaminhamento, "Responder a todos", teste manual) avançava o
# status sem o financeiro ter respondido de fato.
DOMINIO_FINANCEIRO = "speedcsc.com.br"


def _remetente_e_do_financeiro(remetente):
    """True só quando o endereço do cabeçalho "From" é do domínio do
    financeiro (`DOMINIO_FINANCEIRO`) — ignora nome de exibição
    ("Fulano <fulano@dominio>") e caixa (maiúsculas/minúsculas)."""
    _, endereco = parseaddr(remetente or "")
    dominio = endereco.rsplit("@", 1)[-1].lower() if "@" in endereco else ""
    return dominio == DOMINIO_FINANCEIRO



_RE_NUMERO_NO_NOME = re.compile(r"^(\d+)")


def _parear_pdf_xml_por_nome(pdfs, xmls):
    """Pares (índice do PDF, índice do XML) pelos nomes originais dos
    anexos: mesmo nome sem extensão ou, sem isso, o mesmo número no início
    ("<nº da NF>_..."); o que sobrar é pareado pela ordem."""
    def _base(nome):
        return os.path.splitext(os.path.basename(nome or ""))[0].strip().casefold()

    def _numero(nome):
        achado = _RE_NUMERO_NO_NOME.match(os.path.basename(nome or ""))
        return achado.group(1) if achado else None

    livres = list(range(len(xmls)))
    pares = {}
    for criterio in (_base, _numero):
        for i, (nome_pdf, _) in enumerate(pdfs):
            if i in pares:
                continue
            chave = criterio(nome_pdf)
            if not chave:
                continue
            for j in livres:
                if criterio(xmls[j][0]) == chave:
                    pares[i] = j
                    livres.remove(j)
                    break
    for i in range(len(pdfs)):
        if i not in pares and livres:
            pares[i] = livres.pop(0)
    return [(i, pares.get(i)) for i in range(len(pdfs))]


def _processar_resposta_complementar(pdfs, xmls, assunto, remetente, codigo, mensagem_id_externo, via_api=False):
    """Faturamento complementar (v1.6.0): resposta do financeiro a um
    e-mail com `RI-AAAAMMDD-INEP-C<n>` no assunto. Mesmo processo da
    resposta normal (`Documento` por arquivo, `EmailFinanceiroLog`
    RECEBIDO, histórico "E-mail"), mas: os `LogRpaEace` abertos são só os
    das NFs deste complementar (1 por PDF, já com o PDF/XML e a OSP do
    complementar) e o status do RI/MIP nunca muda."""
    complementar = (
        FaturamentoComplementar.objects.select_related("ri", "ri__escola")
        .filter(codigo_rastreio=codigo)
        .order_by("-pk")
        .first()
    )
    if not complementar:
        logger.warning("E-mail do financeiro com código de complementar %s sem registro no sistema.", codigo)
        return "sem_ri_aguardando"
    ri = complementar.ri

    if not via_api and not _remetente_e_do_financeiro(remetente):
        logger.warning(
            "E-mail do complementar %s veio de remetente fora do domínio do financeiro (%s) — "
            "ignorado, remetente: %r",
            codigo, DOMINIO_FINANCEIRO, remetente,
        )
        return "remetente_nao_reconhecido"

    padrao_ok = len(pdfs) == len(xmls) and len(pdfs) >= 1
    status_leitura = EmailFinanceiroLog.OK if padrao_ok else EmailFinanceiroLog.FORA_DO_PADRAO

    documentos_recebidos = []
    if padrao_ok:
        docs_pdf = [_salvar_documento(ri, Documento.NOTA_FISCAL_PDF, nome, payload) for nome, payload in pdfs]
        docs_xml = [_salvar_documento(ri, Documento.XML, nome, payload) for nome, payload in xmls]
        documentos_recebidos = docs_pdf + docs_xml
        for indice_pdf, indice_xml in _parear_pdf_xml_por_nome(pdfs, xmls):
            documento_pdf = docs_pdf[indice_pdf]
            LogRpaEace.objects.create(
                ri=ri,
                faturamento_complementar=complementar,
                documento_pdf=documento_pdf,
                documento_xml=docs_xml[indice_xml] if indice_xml is not None else None,
                num_osp=resolver_osp_complementar(complementar, documento_pdf),
            )

    EmailFinanceiroLog.objects.create(
        ri=ri,
        direcao=EmailFinanceiroLog.RECEBIDO,
        remetente=remetente,
        assunto=assunto,
        anexo_pdf=", ".join(nome for nome, _ in pdfs) if padrao_ok else "",
        status_leitura=status_leitura,
        mensagem_id_externo=mensagem_id_externo or "",
        faturamento_complementar=complementar,
    )
    auditar(
        None,
        Auditoria.RECEBIMENTO_EMAIL,
        entidade="Ri",
        entidade_id=ri.pk,
        campo="assunto",
        valor_novo=assunto,
    )

    if padrao_ok:
        resumo = (
            f"Resposta do faturamento complementar {complementar.rotulo} recebida do financeiro "
            f"({len(pdfs)} Nota(s) Fiscal(is) complementar(es)). Status do RI mantido. Assunto: {assunto}"
        )
    else:
        resumo = (
            f"Resposta do faturamento complementar {complementar.rotulo} fora do padrão (quantidade "
            f"de PDF diferente da de XML; recebido {len(pdfs)} PDF e {len(xmls)} XML). "
            f"Status do RI mantido. Assunto: {assunto}"
        )
    if via_api:
        resumo += SUFIXO_RESPOSTA_VIA_API
    entrada_email = RiHistorico.objects.create(
        ri=ri, tipo=RiHistorico.EMAIL, autor=None, mensagem=resumo, faturamento_complementar=complementar,
    )
    if documentos_recebidos:
        entrada_email.documentos.set(documentos_recebidos)

    complementar.status = FaturamentoComplementar.RESPONDIDO
    complementar.respondido_em = timezone.now()
    complementar.historico_resposta = entrada_email
    complementar.save(update_fields=["status", "respondido_em", "historico_resposta"])

    if not padrao_ok:
        logger.warning("RI %s: %s", ri.pk, resumo)
        return "fora_do_padrao"
    return "identificados"


# Resposta do financeiro que chegou pela integração (API), não pela caixa
# de e-mail (pedido do usuário, 2026-11-13: e-mail fora do ar após ataque).
SUFIXO_RESPOSTA_VIA_API = " (Recebida pela integração direta com o financeiro: o e-mail estava fora do ar.)"


def _processar_mensagem(bruto, mensagem_id_externo):
    """Processa uma mensagem já baixada do Graph (bytes RFC822, formato
    igual ao de um `.eml`). Devolve uma string com o resultado
    (`"identificados"`, `"fora_do_padrao"`, `"sem_codigo"`,
    `"sem_ri_aguardando"`, `"remetente_nao_reconhecido"` ou `"duplicado"`)
    — usada só para contagem."""
    if mensagem_id_externo and EmailFinanceiroLog.todos.filter(
        mensagem_id_externo=mensagem_id_externo
    ).exists():
        # O delta query do Graph pode reentregar a mesma mensagem entre
        # passadas (garantia "ao menos uma vez", não "exatamente uma vez").
        return "duplicados"

    mensagem = message_from_bytes(bruto, policy=policy.default)
    assunto = _decodificar_cabecalho(mensagem.get("Subject", ""))
    remetente = mensagem.get("From", "")
    pdfs, xmls = _classificar_anexos(mensagem)
    return processar_resposta_financeiro(assunto, remetente, pdfs, xmls, mensagem_id_externo)


def processar_resposta_financeiro(assunto, remetente, pdfs, xmls, mensagem_id_externo, via_api=False):
    """Resposta do financeiro com as NFs (PDF/XML), venha do e-mail
    (`_processar_mensagem`) ou da integração (`api_envio_financeiro`,
    `via_api=True`): o mesmo processo nos dois casos (documentos, logs do
    RPA EACE, histórico, status), para as automações seguirem iguais.
    `mensagem_id_externo` é o Message-ID da resposta, o mesmo no e-mail e
    na API: a segunda chegada cai em "duplicados". Pela API o remetente
    não é conferido pelo domínio (quem chama já se autenticou com o token
    do financeiro)."""
    if mensagem_id_externo and EmailFinanceiroLog.todos.filter(
        mensagem_id_externo=mensagem_id_externo
    ).exists():
        return "duplicados"

    inep = extrair_primeiro_inep_rastreio(assunto)
    if not inep:
        logger.warning("E-mail do financeiro sem código de rastreio no assunto: %r", assunto)
        return "sem_codigo"

    # Faturamento complementar (v1.6.0): "RI-AAAAMMDD-INEP-C<n>" no assunto
    # é a resposta de um complementar - processada à parte (abre só os logs
    # das NFs dele e não mexe no status do RI).
    codigo_complementar = extrair_codigo_complementar(assunto)
    if codigo_complementar:
        return _processar_resposta_complementar(
            pdfs, xmls, assunto, remetente, codigo_complementar, mensagem_id_externo, via_api=via_api
        )

    # Correção (pedido do usuário, 2026-09-25; a formalizar pelo
    # Orquestrador em business_rules.md — revisão da RN-016): a resposta do
    # financeiro é processada no RI mais recente do INEP em QUALQUER
    # status — antes só "Aguardando financeiro" era buscado, e com o RI em
    # outro status (ex.: usuário voltou para "Em Andamento" para corrigir
    # dados) os PDF/XML se perdiam, ficava só um aviso "NÃO processada" na
    # linha do tempo. O status só avança quando o RI está em "Aguardando
    # financeiro" (decisão do usuário: nos demais status, mantém o atual).
    ri = Ri.objects.filter(escola__inep=inep).order_by("-criado_em").first()
    if not ri:
        logger.warning(
            "E-mail do financeiro com INEP %s identificado, mas não existe RI para esse INEP.",
            inep,
        )
        return "sem_ri_aguardando"

    # Processo cancelado pela EACE (pedido do usuário, 2026-11-13): a
    # resposta que chega depois do cancelamento não volta a valer - fica só
    # registrada (escondida, para a auditoria e para não reprocessar).
    from .cancelamento_eace import resposta_de_processo_cancelado

    cancelamento = resposta_de_processo_cancelado(ri, assunto)
    if cancelamento:
        EmailFinanceiroLog.objects.create(
            ri=ri, direcao=EmailFinanceiroLog.RECEBIDO, remetente=remetente, assunto=assunto,
            status_leitura=EmailFinanceiroLog.FORA_DO_PADRAO, mensagem_id_externo=mensagem_id_externo or "",
            cancelamento_eace=cancelamento,
        )
        RiHistorico.objects.create(
            ri=ri, tipo=RiHistorico.EMAIL, autor=None,
            mensagem=(f"Resposta do financeiro ignorada: o processo foi cancelado pela EACE em "
                      f"{timezone.localtime(cancelamento.criado_em):%d/%m/%Y %H:%M}. Assunto: {assunto}")[:250],
        )
        logger.warning("RI %s: resposta de processo cancelado pela EACE ignorada (%s).", ri.pk, assunto)
        return "cancelados"

    if not via_api and not _remetente_e_do_financeiro(remetente):
        # RN-016 (correção 2026-09-02): código de rastreio no assunto não
        # basta — só remetente do domínio do financeiro conta como resposta
        # de verdade. Não altera o status nem grava log/histórico (mesmo
        # padrão de "sem_codigo"/"sem_ri_aguardando" acima): alerta só no
        # log do servidor, para não bloquear nada nem gerar ruído na linha
        # do tempo do RI.
        logger.warning(
            "E-mail com código de rastreio do RI %s veio de remetente fora do "
            "domínio do financeiro (%s) — ignorado, remetente: %r",
            ri.pk, DOMINIO_FINANCEIRO, remetente,
        )
        return "remetente_nao_reconhecido"

    # RN-005 (correção 2026-09-02): financeiro pode responder com mais de 1
    # Nota Fiscal no mesmo e-mail (1 PDF + 1 XML por NF, pareados pelo
    # número da NF no nome do arquivo) — usuário reportou (INEP 35095874)
    # que vinham 2 NFs (2 PDF + 2 XML) e os 4 arquivos eram descartados por
    # não bater com o padrão antigo (exatamente 1 PDF + 1 XML). "No
    # padrão" passa a ser quantidade de PDF igual à de XML, qualquer
    # quantidade ≥ 1 — fora do padrão de verdade é quantidade diferente
    # (algo de fato incompleto, ex.: 2 PDF e 1 XML).
    padrao_ok = len(pdfs) == len(xmls) and len(pdfs) >= 1
    status_leitura = EmailFinanceiroLog.OK if padrao_ok else EmailFinanceiroLog.FORA_DO_PADRAO

    anexo_pdf_nome = ", ".join(nome for nome, _ in pdfs) if padrao_ok else ""
    documentos_recebidos = []
    if padrao_ok:
        for nome, payload in pdfs:
            documentos_recebidos.append(_salvar_documento(ri, Documento.NOTA_FISCAL_PDF, nome, payload))
        for nome, payload in xmls:
            documentos_recebidos.append(_salvar_documento(ri, Documento.XML, nome, payload))
        # RN-056 (FEAT-033, Fase 2): 1 log de RPA por Nota Fiscal esperada -
        # nenhum PDF/XML e pre-selecionado, o usuario escolhe manualmente
        # o par em cada log (padrao_ok ja garante len(pdfs) == len(xmls)).
        for _ in range(len(pdfs)):
            LogRpaEace.objects.create(ri=ri)

    EmailFinanceiroLog.objects.create(
        ri=ri,
        direcao=EmailFinanceiroLog.RECEBIDO,
        remetente=remetente,
        assunto=assunto,
        anexo_pdf=anexo_pdf_nome,
        status_leitura=status_leitura,
        mensagem_id_externo=mensagem_id_externo or "",
    )
    auditar(
        None,
        Auditoria.RECEBIMENTO_EMAIL,
        entidade="Ri",
        entidade_id=ri.pk,
        campo="assunto",
        valor_novo=assunto,
    )

    if padrao_ok and len(pdfs) == 1:
        resumo = f"E-mail de resposta do financeiro recebido. Assunto: {assunto}"
    elif padrao_ok:
        resumo = (
            f"E-mail de resposta do financeiro recebido ({len(pdfs)} Notas Fiscais). "
            f"Assunto: {assunto}"
        )
    else:
        resumo = (
            f"E-mail de resposta do financeiro fora do padrão (quantidade de PDF "
            f"diferente da de XML; recebido {len(pdfs)} PDF e {len(xmls)} XML). "
            f"Assunto: {assunto}"
        )
    avanca_status = ri.status == Ri.AGUARDANDO_FINANCEIRO
    if not avanca_status:
        resumo = (
            f'{resumo} (RI em "{ri.get_status_display()}" — status mantido, '
            'não avançou para "Resposta Financeiro").'
        )
    if via_api:
        resumo += SUFIXO_RESPOSTA_VIA_API
    entrada_email = RiHistorico.objects.create(ri=ri, tipo=RiHistorico.EMAIL, autor=None, mensagem=resumo)
    if documentos_recebidos:
        # RN-008 (correção 2026-08-27): referencia os `Documento` já
        # salvos, em vez de duplicar o arquivo numa entrada separada —
        # PDF e XML ficam disponíveis para download na própria entrada do
        # e-mail, não em cards à parte na linha do tempo.
        entrada_email.documentos.set(documentos_recebidos)

    # RN-016: qualquer resposta do financeiro avança o RI para "Resposta
    # Financeiro" — válida ou fora do padrão. Antes, só a resposta no
    # padrão fazia essa transição; a fora do padrão ficava parada em
    # "Aguardando financeiro", visível só pelo alerta no log. Revisão
    # 2026-09-25: só a partir de "Aguardando financeiro" (ver acima).
    if avanca_status:
        trocar_status_com_log(ri, Ri.AGUARDANDO_ANEXO_PORTAL_EACE, usuario=None)

    if not padrao_ok:
        logger.warning("RI %s: %s", ri.pk, resumo)
        return "fora_do_padrao"

    return "identificados"


def sincronizar_respostas_financeiro():
    """Uma passada de polling (RF-08/RF-19): lê as mensagens novas da caixa
    do financeiro desde a última passada (delta query do Microsoft Graph),
    identifica o RI pelo código de rastreio (RN-009), confirma que o
    remetente é do domínio do financeiro (RN-016, correção 2026-09-02) e
    processa a resposta (RN-005). Mensagem sem código reconhecível, sem RI
    correspondente aguardando, de remetente fora do domínio do financeiro,
    ou fora do padrão de anexo nunca bloqueia — só gera alerta no log
    (`logger.warning`, visível em `docker compose logs web`)."""
    if not _graph_habilitado():
        raise EmailFinanceiroSyncError(
            "Sincronização do Microsoft Graph desabilitada — defina "
            "GRAPH_FINANCEIRO_ENABLED/CLIENT_ID/CLIENT_SECRET/TENANT_ID no .env."
        )

    resultado = {
        "processados": 0,
        "identificados": 0,
        "fora_do_padrao": 0,
        "sem_codigo": 0,
        "sem_ri_aguardando": 0,
        "remetente_nao_reconhecido": 0,
        "duplicados": 0,
        "cancelados": 0,
    }

    caixa = _resolver_caixa()
    estado = EmailFinanceiroSync.obter_configuracao(caixa)

    try:
        token = _obter_token()
        url = (
            estado.delta_link
            or f"{GRAPH_BASE_URL}/users/{quote(caixa, safe='')}/mailFolders/inbox/messages/delta"
        )
        params = None if estado.delta_link else _parametros_iniciais()
        delta_link_final = None
        paginas = 0
        # Correção 2026-09-28 (produção, INEPs 35010328 e 17052556): falha
        # ao baixar/processar uma mensagem (rede instável, erro de banco)
        # era só registrada e o delta link avançava mesmo assim — a
        # mensagem nunca mais voltava no delta e a resposta do financeiro
        # se perdia. Com alguma falha, o cursor anterior é mantido e a
        # próxima passada relê as mesmas mensagens (as já processadas caem
        # em "duplicados" pelo `mensagem_id_externo`).
        falhas = 0

        while url:
            paginas += 1
            if paginas > settings.GRAPH_FINANCEIRO_MAX_PAGES_PER_RUN:
                raise EmailFinanceiroSyncError(
                    "A sincronização excedeu o limite de páginas desta execução."
                )

            resposta = _graph_get(url, token, params=params)
            dados = resposta.json()
            params = None

            for item in dados.get("value", []):
                if "@removed" in item:
                    continue

                id_mensagem = (item.get("id") or "").strip()
                if not id_mensagem:
                    continue

                resultado["processados"] += 1
                mensagem_id_externo = (item.get("internetMessageId") or "").strip() or id_mensagem
                try:
                    bruto = _buscar_mime(caixa, id_mensagem, token)
                    # Atômico: uma falha no meio não deixa Documento/log
                    # parcial que a nova tentativa duplicaria.
                    with transaction.atomic():
                        chave = _processar_mensagem(bruto, mensagem_id_externo)
                    resultado[chave] += 1
                except Exception as erro:
                    falhas += 1
                    logger.exception("Erro ao processar mensagem do Graph %s.", id_mensagem)
                    auditar(
                        None,
                        Auditoria.ERRO,
                        entidade="EmailFinanceiroSync",
                        campo=type(erro).__name__,
                        valor_novo=f"Mensagem {id_mensagem}: {erro}",
                    )

            proxima = dados.get("@odata.nextLink")
            delta_link_final = dados.get("@odata.deltaLink") or delta_link_final
            url = proxima

        estado.ultima_sincronizacao_em = timezone.now()
        if falhas:
            estado.ultimo_erro = (
                f"{falhas} mensagem(ns) com erro nesta passada — cursor do delta "
                "mantido para nova tentativa na próxima passada."
            )
            logger.warning("Sincronização do financeiro: %s", estado.ultimo_erro)
        else:
            if delta_link_final:
                estado.delta_link = delta_link_final
            estado.ultimo_erro = ""
        estado.save()
    except EmailFinanceiroSyncError as erro:
        estado.ultimo_erro = str(erro)
        estado.save(update_fields=["ultimo_erro", "atualizado_em"])
        raise

    return resultado


def _buscar_id_mensagem_por_internet_message_id(caixa, internet_message_id, token):
    """Resolve o ID interno do Graph (exigido por `_buscar_mime`, na URL
    `/messages/{id}/$value`) a partir do `internetMessageId` (cabeçalho
    Message-ID do e-mail) — são IDs diferentes: `EmailFinanceiroLog.
    mensagem_id_externo` guarda o `internetMessageId` (preferido em
    `sincronizar_respostas_financeiro`, só cai pro ID do Graph quando o
    cabeçalho vem vazio), mas o download de 1 mensagem específica exige o
    ID opaco do Graph. `None` quando a mensagem não é encontrada na caixa
    (ex.: apagada) — quem chamar decide o que fazer."""
    valor_escapado = internet_message_id.replace("'", "''")
    url = f"{GRAPH_BASE_URL}/users/{quote(caixa, safe='')}/messages"
    resposta = _graph_get(
        url, token,
        params={"$filter": f"internetMessageId eq '{valor_escapado}'", "$select": "id", "$top": "1"},
    )
    itens = resposta.json().get("value", [])
    return itens[0]["id"] if itens else None


def _documentos_com_arquivo_ausente():
    """Documento cujo arquivo sumiu do storage — achado em produção
    (2026-09-08, RN a formalizar pelo Orquestrador): o serviço
    `email_scheduler` rodou um tempo sem o volume nomeado do `media/`
    (`docker-compose.hml.yml`), então o arquivo era gravado no
    filesystem efêmero do próprio container, nunca no volume que
    `web`/`rpa_eace_worker` enxergam — o registro no banco continua
    existindo, intacto, só o arquivo em si desaparece na próxima
    recriação do container. Não há flag pra isso no modelo (o dado nunca
    devia sumir sozinho), por isso a checagem é sempre contra o storage
    de verdade, não contra um campo salvo."""
    faltando = []
    for documento in Documento.objects.select_related("ri", "ri__escola").order_by("ri_id", "tipo", "versao"):
        try:
            existe = documento.arquivo.name and documento.arquivo.storage.exists(documento.arquivo.name)
        except Exception:
            existe = False
        if not existe:
            faltando.append(documento)
    return faltando


def recuperar_documentos_perdidos(ri_id=None, aplicar=False):
    """Recupera `Documento` cujo arquivo sumiu do storage (
    `_documentos_com_arquivo_ausente`) buscando de novo o e-mail
    original na caixa do financeiro, pelo `mensagem_id_externo` já salvo
    em `EmailFinanceiroLog` (RN-009/FEAT-009), e regravando os MESMOS
    bytes no MESMO `Documento` (mesma PK, mesmo nome de arquivo já
    salvo) — nunca cria registro novo, nunca duplica, nunca move/apaga
    nada na caixa de e-mail (só lê).

    Só recupera automaticamente o caso inequívoco: exatamente 1
    `EmailFinanceiroLog` (RECEBIDO, status OK, com `mensagem_id_externo`
    preenchido) para o RI, com a mesma quantidade de PDF/XML da resposta
    batendo exatamente com a quantidade de `Documento` do mesmo tipo já
    existente pra esse RI. Qualquer ambiguidade (0 ou mais de 1 e-mail
    encontrado, contagem diferente, mensagem não existe mais na caixa,
    RI sem e-mail de financeiro registrado) é reportada para revisão
    manual — nunca resolvida com uma suposição (CLAUDE.md §9).

    `aplicar=False` (padrão) só simula e relata o que faria, sem gravar
    nada — mesmo padrão de `--aplicar` já usado em
    `importar_escolas_planilha` (`apps.escolas`). Devolve uma lista de
    dicts, 1 por RI afetado: `{"ri_id", "inep", "status" ("recuperado"/
    "simulado"/"pulado"), "motivo", "documentos_recuperados" (pks)}`."""
    if not _graph_habilitado():
        raise EmailFinanceiroSyncError(
            "Sincronização do Microsoft Graph desabilitada — defina "
            "GRAPH_FINANCEIRO_ENABLED/CLIENT_ID/CLIENT_SECRET/TENANT_ID no .env."
        )
    caixa = _resolver_caixa()

    documentos_faltando = _documentos_com_arquivo_ausente()
    if ri_id is not None:
        documentos_faltando = [d for d in documentos_faltando if d.ri_id == ri_id]

    por_ri = OrderedDict()
    for documento in documentos_faltando:
        por_ri.setdefault(documento.ri_id, []).append(documento)

    resultado = []
    token = None
    for ri_id_atual, docs_faltando in por_ri.items():
        ri = docs_faltando[0].ri
        inep = ri.escola.inep if (ri and ri.escola) else "?"
        linha = {"ri_id": ri_id_atual, "inep": inep, "documentos_recuperados": []}

        logs_email = list(
            EmailFinanceiroLog.objects.filter(
                ri_id=ri_id_atual, direcao=EmailFinanceiroLog.RECEBIDO, status_leitura=EmailFinanceiroLog.OK,
            ).exclude(mensagem_id_externo="")
        )
        if len(logs_email) != 1:
            linha["status"] = "pulado"
            linha["motivo"] = (
                f"{len(logs_email)} e-mail(s) de resposta do financeiro encontrado(s) para este RI "
                "(esperado exatamente 1) — recuperação automática não é segura, revisar manualmente."
            )
            resultado.append(linha)
            continue

        if token is None:
            try:
                token = _obter_token()
            except EmailFinanceiroSyncError as erro:
                linha["status"] = "pulado"
                linha["motivo"] = f"Falha ao autenticar no Microsoft Graph: {erro}"
                resultado.append(linha)
                continue

        log_email = logs_email[0]
        try:
            id_mensagem = _buscar_id_mensagem_por_internet_message_id(caixa, log_email.mensagem_id_externo, token)
            if not id_mensagem:
                linha["status"] = "pulado"
                linha["motivo"] = "Mensagem não encontrada mais na caixa do financeiro (pode ter sido apagada)."
                resultado.append(linha)
                continue
            bruto = _buscar_mime(caixa, id_mensagem, token)
        except EmailFinanceiroSyncError as erro:
            linha["status"] = "pulado"
            linha["motivo"] = f"Falha ao buscar a mensagem no Microsoft Graph: {erro}"
            resultado.append(linha)
            continue

        mensagem = message_from_bytes(bruto, policy=policy.default)
        pdfs, xmls = _classificar_anexos(mensagem)

        existentes_pdf = list(
            Documento.objects.filter(ri_id=ri_id_atual, tipo=Documento.NOTA_FISCAL_PDF).order_by("versao")
        )
        existentes_xml = list(
            Documento.objects.filter(ri_id=ri_id_atual, tipo=Documento.XML).order_by("versao")
        )
        if len(pdfs) != len(existentes_pdf) or len(xmls) != len(existentes_xml):
            linha["status"] = "pulado"
            linha["motivo"] = (
                f"Quantidade de anexo não bate: e-mail tem {len(pdfs)} PDF/{len(xmls)} XML, "
                f"banco tem {len(existentes_pdf)} PDF/{len(existentes_xml)} XML — revisar manualmente."
            )
            resultado.append(linha)
            continue

        docs_faltando_pks = {d.pk for d in docs_faltando}
        pendente_gravar = [
            (documento, payload)
            for documento, (_, payload) in zip(existentes_pdf, pdfs)
            if documento.pk in docs_faltando_pks
        ] + [
            (documento, payload)
            for documento, (_, payload) in zip(existentes_xml, xmls)
            if documento.pk in docs_faltando_pks
        ]

        if not aplicar:
            linha["status"] = "simulado"
            linha["motivo"] = f"{len(pendente_gravar)} documento(s) seriam regravados (rode com --aplicar)."
            linha["documentos_recuperados"] = [d.pk for d, _ in pendente_gravar]
            resultado.append(linha)
            continue

        erro_gravacao = None
        for documento, payload in pendente_gravar:
            nome_gravado = documento.arquivo.storage.save(documento.arquivo.name, ContentFile(payload))
            if nome_gravado != documento.arquivo.name:
                # Nunca deveria acontecer (o nome antigo não existe mais no
                # storage, então não há colisão a evitar) — mas se
                # acontecer, não finge que deu certo: registra e para.
                erro_gravacao = (
                    f"Storage gravou com nome diferente do esperado ({nome_gravado!r} em vez de "
                    f"{documento.arquivo.name!r}) — abortado, revisar manualmente."
                )
                break
        if erro_gravacao:
            linha["status"] = "pulado"
            linha["motivo"] = erro_gravacao
        else:
            linha["status"] = "recuperado"
            linha["motivo"] = f"{len(pendente_gravar)} documento(s) regravado(s) com sucesso."
            linha["documentos_recuperados"] = [d.pk for d, _ in pendente_gravar]
        resultado.append(linha)

    return resultado


def _registrar_execucao_rpa_eace(log):
    """FEAT-033 (RN-058): pedido do usuário (2026-09-03) - cada tentativa
    de execução do RPA de anexo no portal EACE fica registrada na mesma
    linha do tempo do RI onde já aparecem as trocas de status e outras
    alterações de campo (`RiHistorico`, RN-008/FEAT-014), e não só no
    estado atual do `LogRpaEace` (que um reprocessamento sobrescreve por
    cima). Segue o mesmo padrão de `trocar_status_com_log`: grava tanto
    na linha do tempo (visível pro usuário) quanto em `Auditoria` (log
    técnico, sem tela dedicada)."""
    resumo = (
        f"{log.get_resultado_display()} (tentativa {log.tentativas}) - "
        f"NF: INEP {log.inep_pdf or '?'}, {log.produto_pdf or '?'}, "
        f"R$ {log.valor_pdf or '?'} | Portal: R$ {log.valor_portal or '?'}"
    )
    if log.motivo_erro:
        resumo += f" | Motivo: {log.motivo_erro_legivel} ({log.motivo_erro})"
    RiHistorico.objects.create(
        ri=log.ri,
        tipo=RiHistorico.LOG_CAMPO,
        autor=None,
        campo=f"RPA EACE (Nota Fiscal #{log.pk})",
        valor_novo=resumo[:255],
    )
    auditar(
        None,
        Auditoria.EXECUCAO_RPA_EACE,
        entidade="LogRpaEace",
        entidade_id=log.pk,
        campo="resultado",
        valor_novo=resumo,
    )


def _resolver_osp_da_nota_fiscal(ri, documento_pdf):
    """RN-064 (correção 2026-09-04): resolve a OSP do item que esta Nota
    Fiscal representa - não "qualquer" OSP do RI. Usuário reportou (INEP
    53005090, RI 202): o RI tem itens em OSPs DIFERENTES (Nobreak numa
    OSP, Kit Wi-Fi/Access Point Adicional em outra) - pegar a 1ª OSP não
    vazia do RI inteiro, sem olhar pra qual NF está sendo processada,
    mandava a NF certa pra OSP errada. Corrigir a OSP do item não
    resolvia nada, porque o código nunca chegava a usar esse valor: o
    item mais antigo (de outra OSP) sempre "ganhava" primeiro.

    Casa pelo Valor extraído do PDF (RN-057) contra `valor_unitario *
    quantidade` de cada `RiItemRelatorioEace` - a Nota Fiscal traz o
    valor TOTAL do item (usuário reportou: item de 3 Access Points teve
    valor unitário R$ 699,09 corrigido "pra" R$ 2.097,27 achando que
    estava errado - na verdade R$ 699,09 × 3 já é R$ 2.097,27; a correção
    "quebrou" o dado, e o Sincronizador reverteu certo na sincronização
    seguinte). Comparar só o unitário (sem multiplicar) só bate por
    coincidência quando quantidade É 1 - por isso o Nobreak/Kit Wi-Fi
    (quantidade 1) pareciam funcionar e só o item de 3 unidades falhava.
    Sem match (PDF ilegível, valor não bate com nenhum item) cai no
    comportamento antigo (1ª OSP não vazia) como último recurso - nunca
    bloqueia o disparo por causa de um valor que não foi possível ler."""
    itens = list(ri.itens_relatorio_eace.exclude(num_osp=""))
    if not itens:
        return None
    if len(itens) == 1 or not documento_pdf:
        return itens[0].num_osp

    from apps.integracoes.eace.extrair_dados_pdf import extrair_dados_nota_fiscal

    try:
        valor_pdf = extrair_dados_nota_fiscal(documento_pdf.arquivo.path).get("valor") or ""
        valor_pdf_num = float(valor_pdf.replace(".", "").replace(",", ".")) if valor_pdf else None
    except Exception:
        valor_pdf_num = None

    if valor_pdf_num is not None:
        for item in itens:
            valor_total_item = float(item.valor_unitario) * item.quantidade
            if abs(valor_pdf_num - valor_total_item) < 0.01:
                return item.num_osp

        # Correção (2026-09-16, INEP 35010264 em produção): valor do PDF foi
        # LIDO com sucesso, só que não bate com NENHUM item deste RI -
        # diferente do caso "PDF ilegível" citado no docstring acima (ali o
        # fallback é seguro porque `anexar_nota_fiscal` barra o PDF sem valor
        # ANTES de abrir o portal, não importa qual OSP foi escolhida). Aqui
        # a Nota Fiscal tem um valor real que diverge de TODOS os itens deste
        # RI - cair no "último recurso" (1º item) quando o RI tem itens em
        # OSPs DIFERENTES arriscava mandar a RPA pra uma OSP que nem é a
        # dela, podendo casar por coincidência com outra linha "Pendente" de
        # valor igual só que de outro produto (ver `valor_ambiguo`/
        # `valor_divergente` em `apps/integracoes/eace/rpa.py`) - escondendo
        # a divergência real atrás de um match por coincidência numérica.
        # Só arrisca o "último recurso" quando não há ambiguidade de OSP
        # nenhuma (todos os itens do RI na mesma OSP) - nesse caso a OSP
        # certa é sempre a mesma, batendo o valor ou não.
        if len({item.num_osp for item in itens}) > 1:
            return None

    return itens[0].num_osp


def _recuperar_logs_processando_orfaos(filtro=None):
    """RN-058 (correção 2026-09-08 — bug real reportado pelo usuário: "2
    processamentos em paralelo"): o consumidor é 1 processo por
    invocação (`while true; do processar_fila_rpa_eace; sleep 5; done`,
    `docker-compose.hml.yml`/`docker-compose.yml`) - a execução da RPA em
    si e a atualização final do resultado ("Sucesso"/"Erro"/de volta pra
    fila) acontecem de forma síncrona, DENTRO da mesma invocação que
    marcou "Processando"; só depois disso a invocação termina e o `sleep
    5`/próxima invocação começam. Por isso, achar um log ainda
    "Processando" bem no INÍCIO de uma passada nova só pode significar
    que a invocação anterior morreu no meio (container recriado num
    deploy, OOM, crash do Playwright) antes de terminar de atualizar o
    resultado - nunca uma execução de verdade ainda em andamento (essa
    outra invocação já teria seguido até o fim antes desta sequer
    começar). Um log assim fica "Processando" pra sempre, sem nunca ser
    escolhido de novo pelo `select_for_update` (que só olha "Na fila") -
    e a tela mostra a barra de progresso parada indefinidamente, dando a
    impressão de uma 2ª execução "ao vivo" que na verdade é só esse
    fantasma.

    Reaproveita a mesma regra de 1 reprocessamento automático já usada
    pra erro não mapeado (RN-058): volta pra fila numa tentativa nova, ou
    vira erro definitivo (`motivo_erro="interrompido"`) na 2ª
    interrupção - nunca fica preso "Processando" de vez."""
    # ADR-009: com robôs em paralelo, `filtro` restringe aos logs de robôs
    # que NÃO estão rodando (`apps.ri.fila_rpa_eace`) - senão um robô
    # derrubaria o envio que outro ainda está fazendo.
    orfaos_qs = LogRpaEace.objects.select_for_update().filter(resultado=LogRpaEace.PROCESSANDO)
    if filtro is not None:
        orfaos_qs = orfaos_qs.filter(filtro)
    orfaos = list(orfaos_qs)
    for log in orfaos:
        log.tentativas += 1
        if log.tentativas < 2:
            # Emenda RN-058 (2026-11-11): mantém o lugar na fila - a
            # execução interrompida pode ter deixado PDF+XML anexados no
            # portal sem o "Enviar notas".
            log.resultado = LogRpaEace.NA_FILA
        else:
            log.resultado = LogRpaEace.ERRO
        log.motivo_erro = "interrompido"
        log.etapa_atual = ""
        log.progresso_pct = 0
        log.save(
            update_fields=[
                "resultado", "motivo_erro", "tentativas", "enfileirado_em", "etapa_atual", "progresso_pct",
            ]
        )
        _registrar_execucao_rpa_eace(log)
    return [log.pk for log in orfaos]


def processar_proximo_da_fila_rpa_eace():
    """RN-058 (FEAT-033, Fase 3): 1 passada do processo consumidor da fila
    do RPA EACE - pega o log "Na fila" mais antigo (FIFO), marca
    "Processando" (visível na tela enquanto a RPA roda de verdade, pode
    levar dezenas de segundos) e executa o núcleo do RPA
    (`apps/integracoes/eace/rpa.py`), decidindo o próximo estado:

    - sucesso -> "Sucesso", grava os dados do PDF; se todos os logs do RI
      estiverem "Sucesso", avança o status (RN-056).
    - erro de regra de negócio (RN-057, `MOTIVOS_REGRA_DE_NEGOCIO`) ->
      "Erro" definitivo já na 1ª tentativa - repetir não muda o dado.
    - erro não mapeado (falha técnica/de ambiente) com menos de 2
      tentativas -> volta pro final da fila (novo `enfileirado_em`) para
      1 reprocessamento automático.
    - erro não mapeado na 2ª tentativa -> "Erro" definitivo.

    Cada tentativa (inclusive as que voltam pra fila) gera 1 registro na
    linha do tempo do RI e em `Auditoria` (`_registrar_execucao_rpa_eace`)
    - histórico permanente, já que `LogRpaEace` sobrescreve os dados da
    tentativa anterior.

    A troca para "Processando" é gravada e **comitada** antes de chamar a
    RPA (não fica dentro da mesma transação até o fim) - é ela mesma,
    junto com `select_for_update(skip_locked=True)`, quem garante no
    máximo 1 execução por vez (RN-058): assim que sai de "Na fila", outro
    processo consumidor (rodando por engano ao mesmo tempo) não acha mais
    esse log na fila. Segurar a transação aberta pelos minutos que a RPA
    pode levar seguraria também o lock/conexão com o banco à toa.

    Retorna um dict descrevendo o que aconteceu, ou `None` se a fila
    estava vazia (nada a fazer nesta passada).

    Antes de tudo, recupera log "Processando" órfão de uma invocação
    anterior interrompida (`_recuperar_logs_processando_orfaos`,
    correção 2026-09-08) - e para por aqui nesta passada (mesmo "1
    passada, 1 coisa acontece por vez" de sempre): a reprocessagem de
    verdade fica pra próxima invocação do loop, ~5s depois, igual a
    qualquer outro reprocessamento automático de erro não mapeado."""
    from apps.integracoes.eace.rpa import (
        MOTIVOS_REGRA_DE_NEGOCIO,
        RpaEaceIndisponivel,
        anexar_nota_fiscal,
    )

    with transaction.atomic():
        orfaos_recuperados = _recuperar_logs_processando_orfaos()
    if orfaos_recuperados:
        return {"orfaos_recuperados": orfaos_recuperados}

    with transaction.atomic():
        log = (
            LogRpaEace.objects.select_for_update(skip_locked=True)
            .select_related("ri", "ri__escola", "documento_pdf", "documento_xml")
            .filter(resultado=LogRpaEace.NA_FILA)
            .order_by("enfileirado_em")
            .first()
        )
        if not log:
            return None
        log.resultado = LogRpaEace.PROCESSANDO
        # Zera a barra de progresso de uma tentativa anterior (RN-058:
        # reprocessamento reusa o mesmo log) - pedido do usuário
        # (2026-09-03) pra acompanhar em tempo real cada etapa da RPA.
        log.etapa_atual = ""
        log.progresso_pct = 0
        log.save(update_fields=["resultado", "etapa_atual", "progresso_pct"])
    # Transação acima já comitada - "Processando" visível pra quem
    # consultar (tela via polling) mesmo antes da RPA terminar.
    return executar_log_rpa_eace(log)


def executar_log_rpa_eace(log):
    """Executa o RPA de um `LogRpaEace` já reservado ("Processando") e
    decide o próximo estado (RN-058) - separado da reserva para os robôs
    paralelos (ADR-009, `apps.ri.fila_rpa_eace`), que reservam com a trava
    da fila e executam fora dela."""
    from apps.integracoes.eace.rpa import (
        MOTIVOS_REGRA_DE_NEGOCIO,
        RpaEaceIndisponivel,
        anexar_nota_fiscal,
    )

    def _reportar_progresso(etapa, percentual):
        # Update direto (sem carregar/salvar o objeto `log` inteiro) -
        # roda dezenas de vezes durante a execução, precisa ser rápido e
        # não pode arriscar sobrescrever outro campo do `log` em memória.
        #
        # RN-058 (correção 2026-09-04): `sync_playwright()` implementa a API
        # síncrona por cima de greenlet + um event loop asyncio rodando na
        # mesma thread - o Django enxerga esse loop (`asyncio.get_running_
        # loop()`) e bloqueia qualquer ORM chamado daqui com
        # `SynchronousOnlyOperation`, mesmo o código sendo síncrono de
        # verdade (mesmo falso positivo documentado do Django em notebooks
        # Jupyter). `DJANGO_ALLOW_ASYNC_UNSAFE` é o escape-hatch oficial do
        # próprio Django pra esse caso - liga só ao redor desta chamada e
        # desliga em seguida (não abre thread/conexão nova: evitou lock
        # wait timeout no MySQL quando testado com `TestCase`, que roda o
        # teste inteiro numa transação aberta na mesma conexão).
        anterior = os.environ.get("DJANGO_ALLOW_ASYNC_UNSAFE")
        os.environ["DJANGO_ALLOW_ASYNC_UNSAFE"] = "true"
        try:
            LogRpaEace.objects.filter(pk=log.pk).update(etapa_atual=etapa, progresso_pct=percentual)
        finally:
            if anterior is None:
                os.environ.pop("DJANGO_ALLOW_ASYNC_UNSAFE", None)
            else:
                os.environ["DJANGO_ALLOW_ASYNC_UNSAFE"] = anterior

    ri = log.ri
    complementar = log.faturamento_complementar if log.faturamento_complementar_id else None
    if complementar is not None:
        # Faturamento complementar (v1.6.0): OSP gravada no log (ou casada
        # pelo valor do PDF com os itens do COMPLEMENTAR) - nunca pelos
        # itens do 3º lado.
        osp = log.num_osp or resolver_osp_complementar(complementar, log.documento_pdf)
        if osp and osp != log.num_osp:
            log.num_osp = osp
    else:
        osp = _resolver_osp_da_nota_fiscal(ri, log.documento_pdf)

    if not osp or not log.documento_pdf or not log.documento_xml:
        # Estado inconsistente (a view só enfileira com os 2 documentos e
        # a OSP já confirmados) - erro definitivo, sem reprocessar (não é
        # uma falha técnica passageira).
        log.resultado = LogRpaEace.ERRO
        log.motivo_erro = "fila_sem_osp_ou_documento"
        log.tentativas += 1
        log.executado_em = timezone.now()
        log.save()
        _registrar_execucao_rpa_eace(log)
        return {"log_id": log.pk, "resultado": log.resultado, "motivo": log.motivo_erro}

    try:
        resultado_rpa = anexar_nota_fiscal(
            osp=osp,
            inep=ri.escola.inep,
            caminho_pdf=log.documento_pdf.arquivo.path,
            caminho_xml=log.documento_xml.arquivo.path,
            progresso_callback=_reportar_progresso,
        )
    except RpaEaceIndisponivel:
        resultado_rpa = None
        motivo = "ambiente_indisponivel"
    except Exception:
        logger.exception("Erro inesperado ao executar o RPA EACE (log %s).", log.pk)
        resultado_rpa = None
        motivo = "erro_inesperado"
    else:
        motivo = resultado_rpa.motivo

    log.tentativas += 1
    log.executado_em = timezone.now()

    if resultado_rpa is not None and resultado_rpa.dados_pdf:
        dados_pdf = resultado_rpa.dados_pdf
        log.inep_pdf = dados_pdf.get("inep") or ""
        log.produto_pdf = dados_pdf.get("produto") or ""
        log.valor_pdf = dados_pdf.get("valor") or ""
    if resultado_rpa is not None:
        log.valor_portal = resultado_rpa.valor_portal or ""

    if resultado_rpa is not None and resultado_rpa.sucesso:
        log.resultado = LogRpaEace.SUCESSO
        log.motivo_erro = ""
    elif motivo == "documento_ja_enviado" and complementar is not None:
        # Faturamento complementar (v1.6.0): sem linha "Pendente" com o
        # valor da NF complementar no portal é erro, não "Atenção" - a NF
        # complementar não é uma NF que "já estava lá".
        log.resultado = LogRpaEace.ERRO
        log.motivo_erro = "complementar_sem_linha_pendente"
    elif motivo == "documento_ja_enviado":
        # Pedido do usuário (2026-11-11): NF já está no portal - "Atenção",
        # não "Erro" (conta como enviada para o avanço do RI, RN-056).
        log.resultado = LogRpaEace.ATENCAO
        log.motivo_erro = motivo
    else:
        erro_de_regra_de_negocio = motivo in MOTIVOS_REGRA_DE_NEGOCIO
        if not erro_de_regra_de_negocio and log.tentativas < 2:
            # RN-058: erro não mapeado, ainda cabe reprocessamento - volta
            # pra fila em vez de virar erro definitivo. Emenda 2026-11-11
            # (pedido do usuário, fila de 385 itens): mantém o lugar
            # original (`enfileirado_em` não muda), então a nova tentativa
            # vem logo em seguida - antes, ia pro fim e o PDF+XML já
            # anexados ficavam "Pendente" no portal por ~20 h.
            log.resultado = LogRpaEace.NA_FILA
            log.motivo_erro = motivo or ""
        else:
            log.resultado = LogRpaEace.ERRO
            log.motivo_erro = motivo or ""

    log.save()
    _registrar_execucao_rpa_eace(log)

    # Faturamento complementar (v1.6.0): NF complementar nunca mexe no
    # status do RI.
    if log.resultado in LogRpaEace.RESULTADOS_ENVIADOS and not log.faturamento_complementar_id:
        _avancar_status_se_todos_os_logs_sucesso(ri)

    return {"log_id": log.pk, "resultado": log.resultado, "motivo": log.motivo_erro}


def rpa_eace_concluida(ri):
    """RN-056: todas as Notas Fiscais da RPA EACE do RI terminaram — ao
    menos 1 "Sucesso" e nenhum log fora de "Sucesso"/"Cancelado". As NFs
    de faturamento complementar (v1.6.0) não contam."""
    logs = ri.logs_rpa_eace.filter(faturamento_complementar__isnull=True)
    return (
        logs.filter(resultado__in=LogRpaEace.RESULTADOS_ENVIADOS).exists()
        and not logs.exclude(resultado__in=LogRpaEace.RESULTADOS_IGNORADOS_NO_AVANCO).exists()
    )


def _avancar_status_se_todos_os_logs_sucesso(ri, usuario=None):
    """RN-056: avança o status do RI de "Resposta Financeiro" para
    "Faturamento RI Concluído" (pedido do usuário, 2026-09-26; antes
    "Aguardando validação EACE") quando TODOS os logs derem "Sucesso" -
    automático (RPA de verdade) ou manual (RN-065). Extraído à parte pra
    ser reaproveitado pelos dois caminhos sem duplicar a condição.

    Log "Cancelado" (NF errada, pedido do usuário 2026-09-25) não conta —
    mas precisa sobrar ao menos 1 "Sucesso", senão cancelar todos avançaria
    o RI sem nenhuma NF anexada."""
    if ri.status == Ri.AGUARDANDO_ANEXO_PORTAL_EACE and rpa_eace_concluida(ri):
        trocar_status_com_log(ri, Ri.FATURAMENTO_RI_CONCLUIDO, usuario=usuario)


def marcar_log_rpa_eace_concluido_manualmente(log, usuario):
    """RN-065 (2026-09-05): usuário reportou precisar marcar 1 Nota
    Fiscal como concluída manualmente (ex.: anexou direto no portal EACE
    por fora, sem passar pela RPA) - sem isso o RI nunca avança de
    "Resposta Financeiro" enquanto sobrar 1 log que não seja "Sucesso"
    (RN-056), mesmo com o trabalho de verdade já feito manualmente.

    Grava o mesmo resultado "Sucesso" da RPA automática, só que com
    `concluido_manualmente=True` pra distinguir na tela (nunca finge que
    foi a automação que fez), e segue o mesmo critério de avanço de
    status (RN-056) - manual ou automático conta igual pra liberar o
    RI."""
    log.resultado = LogRpaEace.SUCESSO
    log.concluido_manualmente = True
    log.motivo_erro = ""
    log.executado_em = timezone.now()
    log.save(update_fields=["resultado", "concluido_manualmente", "motivo_erro", "executado_em"])

    RiHistorico.objects.create(
        ri=log.ri,
        tipo=RiHistorico.LOG_CAMPO,
        autor=usuario,
        campo=f"RPA EACE (Nota Fiscal #{log.pk})",
        valor_novo="Concluído manualmente (anexado direto no portal EACE, fora da automação).",
    )
    auditar(
        usuario,
        Auditoria.EXECUCAO_RPA_EACE,
        entidade="LogRpaEace",
        entidade_id=log.pk,
        campo="resultado",
        valor_novo="concluido_manualmente",
    )
    if not log.faturamento_complementar_id:
        _avancar_status_se_todos_os_logs_sucesso(log.ri, usuario=usuario)


@transaction.atomic
def criar_log_rpa_eace_manual(ri, arquivo_pdf, arquivo_xml, usuario):
    """Pedido do usuário (2026-09-25; a formalizar pelo Orquestrador em
    business_rules.md): o financeiro às vezes manda a NF corrigida por
    fora, sem responder o e-mail (RN-016 não cria log nenhum nesse caso).
    O usuário sobe o PDF+XML na tela; os dois viram `Documento` do RI
    (mesma gravação da resposta do financeiro, `_salvar_documento`) e o
    log novo já entra na fila do RPA (RN-058), igual a "Processar"."""
    documento_pdf = _salvar_documento(ri, Documento.NOTA_FISCAL_PDF, arquivo_pdf.name, arquivo_pdf.read())
    documento_xml = _salvar_documento(ri, Documento.XML, arquivo_xml.name, arquivo_xml.read())
    log = LogRpaEace.objects.create(
        ri=ri,
        documento_pdf=documento_pdf,
        documento_xml=documento_xml,
        resultado=LogRpaEace.NA_FILA,
        enfileirado_em=timezone.now(),
        criado_manualmente=True,
    )
    entrada = RiHistorico.objects.create(
        ri=ri,
        tipo=RiHistorico.LOG_CAMPO,
        autor=usuario,
        campo=f"RPA EACE (Nota Fiscal #{log.pk})",
        valor_novo=(
            f"Processamento manual criado com NF recebida por fora do e-mail "
            f"({arquivo_pdf.name} + {arquivo_xml.name}) e enviado para a fila do RPA EACE."
        )[:255],
    )
    entrada.documentos.add(documento_pdf, documento_xml)
    auditar(
        usuario,
        Auditoria.EXECUCAO_RPA_EACE,
        entidade="LogRpaEace",
        entidade_id=log.pk,
        campo="resultado",
        valor_novo="criado_manualmente",
    )
    return log


def cancelar_log_rpa_eace(log, motivo, usuario):
    """Pedido do usuário (2026-09-25; a formalizar pelo Orquestrador em
    business_rules.md): NF errada — o log "Pendente"/"Erro" é cancelado
    com motivo obrigatório e deixa de contar para o INEP (RN-056/RN-099);
    só o processamento novo e os já processados seguem valendo. Os
    `Documento` do log não são apagados (podem estar ligados a outro log
    e ficam para auditoria)."""
    valor_anterior = log.get_resultado_display()
    log.resultado = LogRpaEace.CANCELADO
    log.motivo_cancelamento = motivo
    log.cancelado_por = usuario
    log.cancelado_em = timezone.now()
    log.save(update_fields=["resultado", "motivo_cancelamento", "cancelado_por", "cancelado_em"])

    RiHistorico.objects.create(
        ri=log.ri,
        tipo=RiHistorico.LOG_CAMPO,
        autor=usuario,
        campo=f"RPA EACE (Nota Fiscal #{log.pk})",
        valor_anterior=valor_anterior,
        valor_novo=f"Cancelado — motivo: {motivo}"[:255],
    )
    auditar(
        usuario,
        Auditoria.EXECUCAO_RPA_EACE,
        entidade="LogRpaEace",
        entidade_id=log.pk,
        campo="resultado",
        valor_anterior=valor_anterior,
        valor_novo=LogRpaEace.CANCELADO,
    )
    if not log.faturamento_complementar_id:
        _avancar_status_se_todos_os_logs_sucesso(log.ri, usuario=usuario)


def consultar_pendencias_portal_eace(ri):
    """RN-063 (melhoria 2026-09-04): consulta somente-leitura do grid do
    portal EACE para CADA OSP distinta deste RI - mostra Produto/Valor de
    cada linha "Pendente" ao lado do Produto/Valor de cada NF no select
    de "Disparar RPA" (RN-057 já lê essa mesma informação, só que hoje
    escondida dentro da tentativa de upload de verdade). Gravado direto
    no `Ri` (`pendencias_portal_eace`/`_consultado_em`/`_motivo_erro`) -
    não passa pela fila do RPA (RN-058): é 1 consulta pontual, disparada
    e concluída na mesma requisição (não sobe arquivo nem precisa de
    exclusividade contra os uploads reais, mas evita rodar junto de um
    log "Processando" para não abrir 2 navegadores ao mesmo tempo contra
    o mesmo login do portal).

    RN-064 (correção 2026-09-04): um RI pode ter itens em OSPs
    DIFERENTES (usuário reportou, INEP 53005090: Nobreak numa OSP, Kit
    Wi-Fi/Access Point Adicional em outra) - consultar só a 1ª OSP não
    vazia escondia as pendências das outras. Cada linha devolvida marca
    de qual OSP veio (`linha["osp"]`); só levanta erro (`_motivo_erro`)
    se TODAS as OSPs falharem - falha parcial mostra o que deu certo e
    loga a OSP que falhou (visível em `docker compose logs web`).

    Levanta `RpaEaceIndisponivel` (Playwright/Chromium ausentes) e
    `ValueError` (sem "Num OSP") pro chamador decidir a mensagem - mesmo
    padrão de erro de `ri_log_rpa_eace_disparar_view`."""
    from apps.integracoes.eace.rpa import ResultadoConsultaPendencias, consultar_pendencias_eace

    osps = list(
        ri.itens_relatorio_eace.exclude(num_osp="").values_list("num_osp", flat=True).distinct()
    )
    if not osps:
        raise ValueError("sem_osp")

    linhas = []
    motivos_erro = []
    ultimo_resultado = None
    for osp in osps:
        resultado = consultar_pendencias_eace(osp=osp, inep=ri.escola.inep)
        ultimo_resultado = resultado
        if resultado.sucesso:
            for linha in resultado.linhas or []:
                linhas.append({**linha, "osp": osp})
        else:
            logger.warning("Consulta de pendências falhou para a OSP %s: %s", osp, resultado.motivo)
            motivos_erro.append(f"{osp}:{resultado.motivo}")

    sucesso_geral = len(motivos_erro) < len(osps)
    ri.pendencias_portal_eace = linhas
    ri.pendencias_portal_eace_consultado_em = timezone.now()
    ri.pendencias_portal_eace_motivo_erro = "" if sucesso_geral else "; ".join(motivos_erro)
    ri.save(update_fields=[
        "pendencias_portal_eace", "pendencias_portal_eace_consultado_em", "pendencias_portal_eace_motivo_erro",
    ])
    # Devolve o resultado agregado pro chamador (mensagem de tela) - só a
    # última tentativa em `dataclass` puro não bastaria com múltiplas
    # OSPs, então monta 1 na hora com o resumo do conjunto.
    return ResultadoConsultaPendencias(
        sucesso=sucesso_geral,
        motivo=None if sucesso_geral else "; ".join(motivos_erro),
        linhas=linhas,
    )


def _itens_relatorio_eace_faturados():
    """Pedido do usuário (2026-09-26): "Valor já Faturado" = mesmo valor do
    card "Faturamento RI Concluído" (`montar_faturamento_por_status_ri`) —
    Lado Relatório EACE do RI mais recente de cada INEP, com esse RI em
    "Faturamento RI Concluído"."""
    ri_atual = Ri.objects.filter(escola=OuterRef("escola")).order_by("-criado_em").values("pk")[:1]
    ris_faturados = Ri.objects.filter(status=Ri.FATURAMENTO_RI_CONCLUIDO, pk=Subquery(ri_atual))
    return RiItemRelatorioEace.objects.filter(ri__in=ris_faturados)


def montar_dashboard_financeiro(estado=None, municipio=None, kit=None, produto=None):
    """FEAT-026 (RN-025/RN-026): valores dos 2 primeiros cards do
    dashboard financeiro (`core/home.html`).

    "Valor Total do Projeto" soma, para todas as Escolas do sistema, o
    valor do Kit Declarado (RN-010) + o valor do Nobreak inicial (RN-017,
    correção 2026-08-27) — os dois resolvidos pelo catálogo `KitPadrao`.
    O catálogo é pequeno (LPU) e é carregado 1 única vez, cruzado em
    memória com cada Escola (mesma técnica de `catalogo=` já usada pelo
    Grid de INEPs, FEAT-007) — evita 1 consulta por escola.

    "Valor já faturado" soma `quantidade * valor_unitario` dos itens do
    Lado Relatório EACE (3º lado) só dos RIs com status "Faturamento
    Concluído" — 1 única consulta agregada no banco.

    Escola sem correspondência no catálogo (Kit ou Nobreak) contribui com
    R$ 0,00 nessa parte do total (RN-025 — opção conservadora, mesma
    pendência de decisão ainda aberta na RN-010).

    `estado` (RN-027, FEAT-026 ampliada, 2026-08-27): quando informado
    (UF de `Escola.estado`), os 2 cards passam a somar só as escolas (card
    1) e os RIs (card 2, via `ri__escola__estado`) daquele estado — mesmo
    clique do gráfico "Faturado por Estado" (`montar_faturamento_por_estado`).

    `municipio` (RN-027 ampliada, 2026-08-27): drill-down de 1 nível —
    clicar num município do gráfico "Faturado por Município" (dentro do
    estado selecionado) filtra ainda mais os 2 cards. Só é aplicado junto
    com `estado` (nome de município se repete entre estados diferentes;
    sem o estado, filtrar só por município misturaria cidades homônimas
    de UFs distintas).

    `kit`/`produto` (ampliação, 2026-08-28, pedido do usuário — navegação
    cruzada com o dashboard Equipamentos): usuário reportou que ao clicar
    "Ver Faturamento de UF" vindo de um Kit/Equipamento Complementar
    filtrado, o Faturamento tinha que "mostrar o valor daquele filtro",
    não o valor geral do estado. `kit` restringe os 2 cards a só aquele
    tipo de Kit — meta (Card 1) some do Nobreak, conta só o Kit
    filtrado; faturado (Card 2) soma só os itens daquele Kit
    (`eh_kit=True`). `produto` restringe só o Card 2 (Valor Faturado) —
    Equipamento Complementar nunca é programado antes do projeto
    (confirmado pelo usuário), não tem meta; `tem_meta=False` sinaliza o
    template a esconder o Card 1 e a comparação com meta nesse caso.
    `kit`/`produto` nunca vêm juntos (mutuamente exclusivos na origem —
    dashboard Equipamentos só filtra 1 de cada vez)."""
    duas_casas = Decimal("0.01")
    catalogo = list(KitPadrao.objects.all())
    tem_meta = not produto

    escolas_qs = Escola.objects.only("kit_inicial", "nobreak_inicial", "lote")
    if estado:
        escolas_qs = escolas_qs.filter(estado=estado)
        if municipio:
            escolas_qs = escolas_qs.filter(municipio=municipio)

    # Pedido do usuário (2026-09-26): meta = só o equipamento inicial do
    # projeto (Kit + Nobreak declarados, `valor_faturavel`), sem o serviço
    # — mesmo critério dos lados do RI. Vale também para a meta por
    # Estado/Município (`montar_faturamento_por_estado`/`_por_municipio`).
    valor_total_projeto = Decimal("0")
    if tem_meta:
        for escola in escolas_qs:
            kit_resolvido = KitPadrao.resolver_kit_declarado(
                escola.kit_inicial, lote=escola.lote, catalogo=catalogo
            )
            if kit_resolvido:
                descricao = kit_resolvido.descricao_curta or kit_resolvido.descricao
                if not kit or descricao == kit:
                    valor_total_projeto += kit_resolvido.valor_faturavel
            if not kit:
                # Nobreak só entra na meta geral (sem filtro de Kit) — ao
                # filtrar 1 tipo de Kit específico, a meta é só dele.
                nobreak = KitPadrao.resolver_nobreak_declarado(
                    escola.nobreak_inicial, lote=escola.lote, catalogo=catalogo
                )
                if nobreak:
                    valor_total_projeto += nobreak.valor_faturavel
    valor_total_projeto = valor_total_projeto.quantize(duas_casas)

    itens_relatorio_eace_qs = _itens_relatorio_eace_faturados()
    if estado:
        itens_relatorio_eace_qs = itens_relatorio_eace_qs.filter(ri__escola__estado=estado)
        if municipio:
            itens_relatorio_eace_qs = itens_relatorio_eace_qs.filter(ri__escola__municipio=municipio)
    if kit:
        itens_relatorio_eace_qs = itens_relatorio_eace_qs.filter(descricao_item=kit, eh_kit=True)
    elif produto:
        itens_relatorio_eace_qs = itens_relatorio_eace_qs.filter(descricao_item=produto, eh_kit=False)
    valor_faturado = itens_relatorio_eace_qs.aggregate(
        total=Sum(
            F("quantidade") * F("valor_unitario"),
            output_field=DecimalField(max_digits=14, decimal_places=2),
        )
    )["total"] or Decimal("0")
    # RN-026: soma agregada no banco — SQLite (dev/teste) nem sempre devolve
    # a mesma escala decimal do MySQL (produção, `DB_ENGINE=mysql`); força
    # 2 casas para a exibição em R$ ficar sempre consistente entre os dois.
    valor_faturado = Decimal(valor_faturado).quantize(duas_casas)

    diferenca = valor_total_projeto - valor_faturado
    meta_atingida = diferenca <= 0
    valor_faltante = max(diferenca, Decimal("0"))
    valor_excedente = max(-diferenca, Decimal("0"))

    if valor_total_projeto > 0:
        # Correção (2026-08-27, pedido do usuário): sem cap — quando o valor
        # faturado ultrapassa a meta, o texto/badge deve mostrar mais de
        # 100% (ex.: 120%), não travar em 100%.
        percentual_faturado_pct = (valor_faturado / valor_total_projeto) * 100
    else:
        percentual_faturado_pct = Decimal("100") if valor_faturado > 0 else Decimal("0")
    # A barra de 2 segmentos (verde/vermelho) do card 2 é geometricamente
    # limitada a 100% da altura do contêiner — usa uma % capada só para as
    # alturas em CSS; o texto/badge usa a % real (sem cap) acima.
    percentual_faturado_barra_pct = min(percentual_faturado_pct, Decimal("100"))
    percentual_faltante_pct = Decimal("100") - percentual_faturado_barra_pct

    return {
        "valor_total_projeto": valor_total_projeto,
        "valor_faturado": valor_faturado,
        "valor_faltante": valor_faltante,
        "valor_excedente": valor_excedente,
        "meta_atingida": meta_atingida,
        "percentual_faturado_pct": percentual_faturado_pct,
        "percentual_faltante_pct": percentual_faltante_pct,
        # RN-026: valores prontos para `style="height: ...%"` — formatados em
        # Python (ponto decimal sempre), nunca via filtro de template, que
        # localizaria para vírgula (CSS inválido, ex.: "40,00%"). Sempre
        # 0..100 (capados), diferente de `percentual_faturado_pct` acima.
        "percentual_faturado_css": f"{percentual_faturado_barra_pct:.2f}",
        "percentual_faltante_css": f"{percentual_faltante_pct:.2f}",
        "estado_filtrado": estado,
        "municipio_filtrado": municipio if estado else None,
        "kit_filtrado": kit,
        "produto_filtrado": produto,
        "tem_meta": tem_meta,
    }


def _valor_lado1(ri, catalogo, kit=None, produto=None):
    """Pedido do usuário (2026-09-26): card "Implantação EACE" do dashboard
    Faturamento soma o Lado 1 (1º status, ainda sem Lado 3) — mesma conta
    do total do Lado 1 na tela do RI (RN-097): itens lançados (`RiItemEace`)
    ou, sem item, o Kit declarado resolvido pelo catálogo (valor de
    equipamento) — mais o Nobreak declarado (equipamento), igual à meta
    de `montar_dashboard_financeiro` (só sem filtro de Kit). Lado 1 não
    tem produto — filtro de `produto` zera."""
    if produto:
        return Decimal("0")
    escola = ri.escola
    itens = list(ri.itens_eace.all())
    total = Decimal("0")
    if itens:
        for item in itens:
            if kit and item.descricao_item != kit:
                continue
            valor_unitario = item.valor_unitario
            if valor_unitario == 0:
                catalogo_item = KitPadrao.resolver_por_item(
                    item.descricao_item, eh_kit=True, lote=escola.lote, catalogo=catalogo
                )
                if catalogo_item:
                    valor_unitario = catalogo_item.valor_faturavel
            total += Decimal(item.quantidade) * valor_unitario
    else:
        resolvido = KitPadrao.resolver_kit_declarado(escola.kit_inicial, lote=escola.lote, catalogo=catalogo)
        if resolvido and (not kit or (resolvido.descricao_curta or resolvido.descricao) == kit):
            total += resolvido.valor_faturavel
    if not kit:
        nobreak = KitPadrao.resolver_nobreak_declarado(escola.nobreak_inicial, lote=escola.lote, catalogo=catalogo)
        if nobreak:
            total += nobreak.valor_faturavel
    return total


def montar_faturamento_por_status_ri(
    estado=None, municipio=None, kit=None, produto=None, status_selecionado=None, uf_selecionada=None
):
    """Pedido do usuário (2026-09-25; a formalizar pelo Orquestrador em
    business_rules.md): 1 card por status do RI no dashboard Faturamento,
    com a soma do Lado Relatório EACE (3º lado) do RI mais recente de cada
    INEP — `quantidade × valor_unitario` dos itens, mesma conta do card
    "Valor já Faturado" (RN-026; revisto no mesmo dia, pedido do usuário:
    antes somava o Lado IXC pelo catálogo). Mesmos filtros dos cards do
    dashboard (`estado`/`municipio`/`kit`/`produto`, ver
    `montar_dashboard_financeiro`).

    Devolve `{"cards": [...], "por_estado": [...]}` — `cards`: 1 dict por
    status, na ordem de `Ri.STATUS_CHOICES`, inclusive os zerados;
    `por_estado` (pedido do usuário, 2026-09-25: clicar no card abre o
    status por Estado): só com `status_selecionado`, 1 linha por UF com
    valor e quantidade de INEPs, maior valor primeiro. Com `uf_selecionada`
    (pedido do usuário, mesmo dia: clicar no estado mostra os INEPs dele,
    não os municípios), a linha daquela UF traz `ineps` — 1 dict por INEP
    (inep, nome, valor), maior valor primeiro."""
    duas_casas = Decimal("0.01")

    ris_qs = Ri.objects.select_related("escola").prefetch_related("itens_relatorio_eace", "itens_eace").order_by(
        "escola_id", "-criado_em"
    )
    catalogo = list(KitPadrao.objects.all())
    if estado:
        ris_qs = ris_qs.filter(escola__estado=estado)
        if municipio:
            ris_qs = ris_qs.filter(escola__municipio=municipio)

    por_status = {valor: {"valor": Decimal("0"), "quantidade_ineps": 0, "sem_valor": 0} for valor, _ in Ri.STATUS_CHOICES}
    por_estado = {}
    escola_vista = None
    for ri in ris_qs:
        if ri.escola_id == escola_vista:
            continue  # só o RI mais recente de cada INEP
        escola_vista = ri.escola_id
        if ri.status not in por_status:
            continue
        if ri.status == Ri.IMPLANTACAO_EACE:
            valor_ri = _valor_lado1(ri, catalogo, kit=kit, produto=produto)
        else:
            valor_ri = Decimal("0")
            for item in ri.itens_relatorio_eace.all():
                # Mesmo filtro de Kit/Equipamento do card "Valor já Faturado".
                if kit and not (item.eh_kit and item.descricao_item == kit):
                    continue
                if produto and not (not item.eh_kit and item.descricao_item == produto):
                    continue
                valor_ri += Decimal(item.quantidade) * item.valor_unitario
        por_status[ri.status]["valor"] += valor_ri
        por_status[ri.status]["quantidade_ineps"] += 1
        # Pedido do usuário (2026-09-26): INEP ainda sem valor (Lado 3; Lado
        # 1 em "Implantação EACE") — contado à parte.
        sem_valor = valor_ri == 0
        por_status[ri.status]["sem_valor"] += sem_valor
        if ri.status == status_selecionado:
            uf = (ri.escola.estado or "").upper() or "Sem UF"
            linha_uf = por_estado.setdefault(
                uf, {"valor": Decimal("0"), "quantidade_ineps": 0, "sem_valor": 0, "ineps": []}
            )
            linha_uf["valor"] += valor_ri
            linha_uf["quantidade_ineps"] += 1
            linha_uf["sem_valor"] += sem_valor
            if uf == uf_selecionada:
                linha_uf["ineps"].append(
                    {"inep": ri.escola.inep, "nome": ri.escola.nome, "valor": valor_ri.quantize(duas_casas)}
                )

    linhas_estado = sorted(
        (
            {
                "estado": uf,
                "valor": dados["valor"].quantize(duas_casas),
                "quantidade_ineps": dados["quantidade_ineps"],
                "sem_valor": dados["sem_valor"],
                "ineps": sorted(dados["ineps"], key=lambda item: (-item["valor"], item["inep"])),
            }
            for uf, dados in por_estado.items()
        ),
        key=lambda linha: (-linha["valor"], linha["estado"]),
    )
    maior = max((linha["valor"] for linha in linhas_estado), default=Decimal("0"))
    for linha in linhas_estado:
        # Barra proporcional ao maior valor da lista (não há meta por status).
        linha["percentual_css"] = f"{(linha['valor'] / maior * 100) if maior > 0 else 0:.1f}"

    return {
        "cards": [
            {
                "status": valor,
                "rotulo": rotulo,
                "valor": por_status[valor]["valor"].quantize(duas_casas),
                "quantidade_ineps": por_status[valor]["quantidade_ineps"],
                "sem_valor": por_status[valor]["sem_valor"],
            }
            for valor, rotulo in Ri.STATUS_CHOICES
        ],
        "por_estado": linhas_estado,
    }


def montar_faturamento_por_estado():
    """FEAT-026 (ampliação, 2026-08-27): dados do gráfico "Faturado por
    Estado" — 1 linha por UF de `Escola.estado` (não vazio), com o valor
    já faturado (mesma regra da RN-026: só itens do Lado Relatório EACE de
    RIs em "Faturamento Concluído") e a meta daquele estado (Kit + Nobreak
    inicial das escolas da UF, mesmo cálculo por escola da RN-025). Clicar
    numa linha filtra os 2 cards por aquele estado
    (`montar_dashboard_financeiro(estado=...)`).

    A barra é proporcional a quanto da própria meta do estado já foi
    faturado — mesma semântica dos 2 cards de cima (RN-026), não ao valor
    bruto faturado comparado entre estados. Ordenado por essa mesma %,
    do maior (mais perto de bater a meta) para o menor (2026-08-27,
    pedido do usuário) — não pelo valor bruto faturado.

    UF sem nenhum item faturado ainda entra com R$ 0,00 — não fica de
    fora do gráfico, para o usuário poder comparar até quem ainda não
    faturou nada. Escola sem Estado cadastrado não entra (não há UF para
    agrupar); é uma lacuna de cadastro, não tratada aqui."""
    duas_casas = Decimal("0.01")
    catalogo = list(KitPadrao.objects.all())

    meta_por_uf = {}
    for escola in Escola.objects.exclude(estado="").only(
        "kit_inicial", "nobreak_inicial", "lote", "estado"
    ):
        kit = KitPadrao.resolver_kit_declarado(
            escola.kit_inicial, lote=escola.lote, catalogo=catalogo
        )
        nobreak = KitPadrao.resolver_nobreak_declarado(
            escola.nobreak_inicial, lote=escola.lote, catalogo=catalogo
        )
        valor = Decimal("0")
        if kit:
            valor += kit.valor_faturavel
        if nobreak:
            valor += nobreak.valor_faturavel
        meta_por_uf[escola.estado] = meta_por_uf.get(escola.estado, Decimal("0")) + valor

    faturado_por_uf = dict(
        _itens_relatorio_eace_faturados()
        .values("ri__escola__estado")
        .annotate(
            total=Sum(
                F("quantidade") * F("valor_unitario"),
                output_field=DecimalField(max_digits=14, decimal_places=2),
            )
        )
        .values_list("ri__escola__estado", "total")
    )

    linhas = []
    for uf, meta in meta_por_uf.items():
        meta = meta.quantize(duas_casas)
        faturado = Decimal(faturado_por_uf.get(uf) or Decimal("0")).quantize(duas_casas)
        if meta > 0:
            percentual = min((faturado / meta) * 100, Decimal("100"))
        else:
            percentual = Decimal("100") if faturado > 0 else Decimal("0")
        linhas.append({
            "estado": uf,
            "valor": faturado,
            "meta": meta,
            "percentual": percentual,
            # Ponto decimal sempre (CSS de `style="width: ...%"` — nunca vírgula).
            "percentual_css": f"{percentual:.2f}",
        })
    # Ordena pela % da meta já faturada (100% primeiro), não pelo valor bruto.
    linhas.sort(key=lambda linha: linha["percentual"], reverse=True)

    return linhas


def montar_faturamento_por_municipio(estado):
    """FEAT-026 (ampliação, 2026-08-27): drill-down de 1 nível do gráfico
    "Faturado por Estado" — usuário pediu que, ao clicar num estado, o
    mesmo gráfico expanda mostrando os Municípios daquele estado, com as
    mesmas informações (valor faturado, meta e barra proporcional).

    Mesma regra da RN-027, só que agrupando por `Escola.municipio` dentro
    do `estado` informado (obrigatório — nome de município se repete
    entre UFs diferentes, RN-027 ampliada). Município sem faturamento
    ainda entra com R$ 0,00; escola sem Município cadastrado não entra.
    Ordenado pela % da meta já faturada, do maior para o menor (mesmo
    critério do gráfico de Estado). Sem `estado`, retorna lista vazia
    (não há o que expandir)."""
    if not estado:
        return []

    duas_casas = Decimal("0.01")
    catalogo = list(KitPadrao.objects.all())

    meta_por_municipio = {}
    escolas_qs = (
        Escola.objects.filter(estado=estado)
        .exclude(municipio="")
        .only("kit_inicial", "nobreak_inicial", "lote", "municipio")
    )
    for escola in escolas_qs:
        kit = KitPadrao.resolver_kit_declarado(
            escola.kit_inicial, lote=escola.lote, catalogo=catalogo
        )
        nobreak = KitPadrao.resolver_nobreak_declarado(
            escola.nobreak_inicial, lote=escola.lote, catalogo=catalogo
        )
        valor = Decimal("0")
        if kit:
            valor += kit.valor_faturavel
        if nobreak:
            valor += nobreak.valor_faturavel
        meta_por_municipio[escola.municipio] = (
            meta_por_municipio.get(escola.municipio, Decimal("0")) + valor
        )

    faturado_por_municipio = dict(
        _itens_relatorio_eace_faturados()
        .filter(ri__escola__estado=estado)
        .values("ri__escola__municipio")
        .annotate(
            total=Sum(
                F("quantidade") * F("valor_unitario"),
                output_field=DecimalField(max_digits=14, decimal_places=2),
            )
        )
        .values_list("ri__escola__municipio", "total")
    )

    linhas = []
    for municipio, meta in meta_por_municipio.items():
        meta = meta.quantize(duas_casas)
        faturado = Decimal(faturado_por_municipio.get(municipio) or Decimal("0")).quantize(duas_casas)
        if meta > 0:
            percentual = min((faturado / meta) * 100, Decimal("100"))
        else:
            percentual = Decimal("100") if faturado > 0 else Decimal("0")
        linhas.append({
            "municipio": municipio,
            "valor": faturado,
            "meta": meta,
            "percentual": percentual,
            "percentual_css": f"{percentual:.2f}",
        })
    # Ordena pela % da meta já faturada (100% primeiro), não pelo valor bruto
    # (mesmo critério do gráfico "Faturado por Estado", pedido do usuário).
    linhas.sort(key=lambda linha: linha["percentual"], reverse=True)

    return linhas


# ==========================================
# FEAT-026 (submenu "Equipamentos" do dashboard, pedido do usuário,
# 2026-08-28): card "Equipamentos Programados". Critério de aceite ainda
# não formalizado em business_rules.md/checklist.md (nasceu como
# placeholder "sem cards definidos", mesmo caso já registrado da RN-027 —
# nota para o Orquestrador deixada no checklist.md).
# ==========================================


def montar_dashboard_equipamentos(estado=None, kit=None, produto=None):
    """3 cards: "Kits Programados", "Kits Instalados" e "Nobreaks
    Programados", mais o detalhamento "Produtos Complementares"
    (ampliação, 2026-08-28, pedido do usuário) — equipamento avulso (ex.:
    Rack, Switch, Access Point adicional) lançado no Lado Relatório EACE
    além do Kit e do Nobreak; usuário confirmou que essa lista também vem
    do Lado 3. Ver docstring do bloco de "Produtos Complementares" mais
    abaixo para os detalhes.

    Definição revista com o usuário 3 vezes no mesmo dia (2026-08-28):
    1ª versão somava a Quantidade cadastrada em `RiItemEace` (1º lado do
    RI), mas essa tabela tinha só 9 registros lançados para as 2.622
    escolas do projeto real — Lote 1 fica bloqueado sem a planilha de
    Quantidade/Valor e Lote 2/3 dependem de lançamento manual no admin
    (RN-010), então quase nada tinha sido lançado ainda; sem uso prático.
    2ª versão somava o `numero_access_points` do Kit de cada escola — o
    usuário reportou, vendo o app real, que isso ultrapassava 20 mil,
    quando "Kits Programados" deveria ser 1 por escola (no máximo 2.622).
    3ª versão manteve 1 Kit por escola no card, mas ainda expunha o total
    de Access Points (escolas × tamanho do Kit) no detalhamento "Kits por
    Produto" — usuário esclareceu que esse número (ex.: 267 escolas × 15 =
    4.005) não corresponde a nada real no inventário dele; "Access
    Points" é só o nome/tamanho do tipo de Kit, não uma contagem de
    equipamento físico que se multiplica pela quantidade de escolas.
    Versão final: nenhum card ou detalhamento multiplica escola por
    tamanho de Kit — só contagem de escolas, em todo lugar.

    "Kits Instalados" (ampliação, 2026-08-28, pedido do usuário): 1ª
    versão usava `Escola.status_conexao` "conectado" (RN-007) — usuário
    corrigiu, apontando que o dado certo é o Kit lançado no Lado
    Relatório EACE (3º lado, `RiItemRelatorioEace.eh_kit=True`) de RIs com
    status "Faturamento Concluído" — mesma fonte já usada no card "Valor
    já Faturado" (RN-026), o Lado que é literalmente baixado da EACE
    depois da instalação (ao contrário do Lado IXC/2º lado, digitado
    manualmente pelo técnico, que tinha só 2 dos 368 RIs em Faturamento
    Concluído com Kit lançado — dado quase inexistente). Conta escolas
    distintas (não RIs) para não contar 2x uma escola com mais de 1 RI
    concluído histórico.

    Fonte de dado do "Kits Programados"/"Nobreaks Programados" é a mesma
    já usada no card "Valor Total do Projeto"
    (RN-025): `Escola.kit_inicial` + `Escola.nobreak_inicial` (RN-017)
    resolvidos pelo catálogo `KitPadrao` — dado que já existe para as
    2.622 escolas.

    Kit e Nobreak são contados em cards separados (pedido do usuário,
    2026-08-28) — são unidades de natureza diferente (Kit de rede Wi-Fi ×
    equipamento de energia), somar os dois num único total não faz
    sentido para leitura.

    Para cada Escola do sistema (visão global, sem filtro de período/
    lote/status, mesmo recorte da RN-025): "Kits Programados" conta 1 por
    escola com Kit Declarado resolvido no catálogo; "Nobreaks Programados"
    conta 1 por escola com Nobreak resolvido no catálogo (RN-017: item
    fixo). Escola sem correspondência no catálogo (Kit ou Nobreak) não
    soma nessa parte — mesma regra conservadora da RN-025, não trava o
    dashboard nem inventa quantidade (CLAUDE.md §9).

    `estado` (ampliação, 2026-08-28): quando informado (UF de
    Escola.estado), os 3 cards e o detalhamento "Kits por Produto" passam
    a contar só as escolas daquele estado — mesmo clique do gráfico "Kits
    Instalados por Estado" (`montar_kits_instalados_por_estado`), mesmo
    padrão do filtro por estado já usado no dashboard Faturamento
    (RN-027).

    `kit`/`produto` (ampliação, 2026-08-28, pedido do usuário): clique
    numa linha de "Kits por Produto"/"Produtos Complementares" — mesmo
    padrão de clique do `estado`, os 3 filtros são combináveis (o usuário
    pode filtrar estado + kit ao mesmo tempo, por exemplo). `kit`
    restringe "Kits Programados"/"Kits Instalados"/o próprio
    detalhamento a só aquele tipo de Kit (Descrição); `produto` restringe
    só "Produtos Complementares" — Kit e Produto Complementar são eixos
    independentes, um filtro não afeta o outro.

    Também devolve, por tipo de Kit (Descrição), a quantidade de escolas
    Programadas e Instaladas com aquele Kit (maior Programados primeiro)
    — pedido do usuário (2026-08-28): ao filtrar por estado, o total do
    card "Kits Instalados" sozinho não dizia quais tipos de Kit formam
    aquele número; agora cada linha do detalhamento mostra as 2 contagens
    lado a lado, já dentro do recorte de estado selecionado. Uma
    Descrição pode aparecer só do lado Instalados (sem Programados) se o
    texto gravado no Lado Relatório EACE não bater com o resolvido agora
    pelo catálogo a partir de `Escola.kit_inicial` — nenhuma linha é
    descartada nesse caso, para não esconder Kit instalado (CLAUDE.md
    §9). Nobreak não entra nesse detalhamento — é um item único, já
    coberto pelo próprio card.

    Também devolve `percentual_kits_instalados_pct`/`kits_meta_atingida`
    (ampliação, 2026-08-28, pedido do usuário) — badge de % igual ao já
    usado no card "Valor já Faturado" (RN-026): % de Kits Instalados
    sobre Kits Programados, sem teto (podendo passar de 100% se as 2
    fontes divergirem num recorte), "meta atingida" só com meta real
    alcançada/ultrapassada."""
    catalogo = list(KitPadrao.objects.all())
    escolas_qs = Escola.objects.only("kit_inicial", "nobreak_inicial", "lote")
    if estado:
        escolas_qs = escolas_qs.filter(estado=estado)

    total_kits = 0
    total_nobreaks = 0
    kits_por_produto = {}
    for escola in escolas_qs:
        kit_resolvido = KitPadrao.resolver_kit_declarado(
            escola.kit_inicial, lote=escola.lote, catalogo=catalogo
        )
        nobreak = KitPadrao.resolver_nobreak_declarado(
            escola.nobreak_inicial, lote=escola.lote, catalogo=catalogo
        )
        if kit_resolvido:
            descricao = kit_resolvido.descricao_curta or kit_resolvido.descricao
            if not kit or descricao == kit:
                total_kits += 1
                kits_por_produto[descricao] = kits_por_produto.get(descricao, 0) + 1
        if nobreak:
            total_nobreaks += 1

    kits_instalados_qs = RiItemRelatorioEace.objects.filter(
        Ri.q_faturamento_encerrado("ri__"), eh_kit=True
    )
    if estado:
        kits_instalados_qs = kits_instalados_qs.filter(ri__escola__estado=estado)
    if kit:
        kits_instalados_qs = kits_instalados_qs.filter(descricao_item=kit)
    total_kits_instalados = kits_instalados_qs.values("ri__escola_id").distinct().count()

    instalados_por_produto = dict(
        kits_instalados_qs.values("descricao_item")
        .annotate(total=Count("ri__escola_id", distinct=True))
        .values_list("descricao_item", "total")
    )

    # União das 2 origens (RN-025-style, CLAUDE.md §9): uma Descrição só do
    # lado Instalados (sem Programados no recorte atual) ainda aparece —
    # não descarta Kit instalado por não bater com o catálogo resolvido
    # agora a partir de Escola.kit_inicial.
    todas_descricoes = set(kits_por_produto) | set(instalados_por_produto)
    linhas = sorted(
        (
            {
                "descricao_item": descricao,
                "quantidade_total": kits_por_produto.get(descricao, 0),
                "instalados_total": instalados_por_produto.get(descricao, 0),
            }
            for descricao in todas_descricoes
        ),
        key=lambda linha: (-linha["quantidade_total"], -linha["instalados_total"], linha["descricao_item"]),
    )

    # Produtos Complementares (ampliação, 2026-08-28, pedido do usuário):
    # equipamento avulso lançado no Lado Relatório EACE (3º lado, mesma
    # fonte confirmada pelo usuário para "Kits Instalados") além do Kit
    # (eh_kit=True) e do Nobreak (descrição fixa "Nobreak", também
    # lançado avulso às vezes — excluído daqui por já ter card/linha
    # próprios). Diferente do Kit (quantidade sempre 1, RN-018), o campo
    # Quantidade aqui é uma contagem real por escola (ex.: 2 Racks) — soma
    # legítima, não é o mesmo problema do "267 × 15 Access Points" (RN-010
    # ampliada) resolvido antes: aqui a Quantidade não vem embutida na
    # Descrição, é um dado lançado à parte. Nunca programado antes do
    # projeto (usuário) — só aparece depois que alguém lança/confirma a
    # instalação, por isso não tem par "Programado" como o Kit.
    produtos_complementares_qs = RiItemRelatorioEace.objects.filter(
        Ri.q_faturamento_encerrado("ri__"), eh_kit=False
    ).exclude(descricao_item="Nobreak")
    if estado:
        produtos_complementares_qs = produtos_complementares_qs.filter(ri__escola__estado=estado)
    if produto:
        produtos_complementares_qs = produtos_complementares_qs.filter(descricao_item=produto)
    produtos_complementares = list(
        produtos_complementares_qs.values("descricao_item")
        .annotate(
            quantidade_total=Sum("quantidade"),
            escolas_total=Count("ri__escola_id", distinct=True),
        )
        .order_by("-quantidade_total", "descricao_item")
    )

    # Badge de % (pedido do usuário, 2026-08-28): mesmo padrão do card
    # "Valor já Faturado" (RN-026) — % sem teto (instalado pode superar o
    # programado num recorte com divergência entre as 2 fontes), "meta
    # atingida" só quando há meta real e ela foi alcançada/ultrapassada.
    if total_kits > 0:
        percentual_kits_instalados_pct = (total_kits_instalados / total_kits) * 100
    else:
        percentual_kits_instalados_pct = 100 if total_kits_instalados > 0 else 0
    kits_meta_atingida = total_kits > 0 and total_kits_instalados >= total_kits

    return {
        "total_kits_programados": total_kits,
        "total_kits_instalados": total_kits_instalados,
        "total_nobreaks_programados": total_nobreaks,
        "kits_por_produto": linhas,
        "produtos_complementares": produtos_complementares,
        "estado_filtrado": estado,
        "kit_filtrado": kit,
        "produto_filtrado": produto,
        "percentual_kits_instalados_pct": percentual_kits_instalados_pct,
        "kits_meta_atingida": kits_meta_atingida,
    }


def montar_kits_instalados_por_estado(kit=None):
    """FEAT-026 (submenu Equipamentos, ampliação 2026-08-28, pedido do
    usuário): dados do gráfico "Kits Instalados por Estado" — mesmo
    padrão visual e de cálculo do gráfico "Faturado por Estado" (RN-027),
    adaptado pra contagem de Kits em vez de R$.

    1 linha por UF de `Escola.estado` (não vazio), com a quantidade de
    Kits já instalados e a meta de Kits Programados daquele estado.
    "Instalado" é o Kit lançado no Lado Relatório EACE (3º lado,
    `RiItemRelatorioEace.eh_kit=True`) de RI com status "Faturamento
    Concluído" — mesma fonte do card "Valor já Faturado" (RN-026),
    corrigida pelo usuário (1ª versão usava `status_conexao`/RN-007).
    "Programado" é o mesmo critério do card "Kits Programados" (Kit
    reconhecido no catálogo `KitPadrao`). Clicar numa linha filtra os 3
    cards por aquele estado (`montar_dashboard_equipamentos(estado=...)`).

    A barra é proporcional a quanto da meta do estado já foi instalado —
    mesma semântica do gráfico de Faturamento, não ao valor bruto
    instalado comparado entre estados. Ordenado por essa mesma %, do
    maior (mais perto de bater a meta) para o menor.

    UF sem nenhum Kit instalado ainda entra com 0 — não fica de fora do
    gráfico. Escola sem Estado cadastrado, ou sem Kit reconhecido no
    catálogo, não entra na meta (mesma regra conservadora da RN-025 — não
    trava, não inventa).

    `kit` (ampliação, 2026-08-28, pedido do usuário): quando informado
    (clique numa linha de "Kits por Produto"), restringe Programado e
    Instalado a só aquele tipo de Kit — mostra a distribuição por estado
    de 1 Kit específico, combinável com o clique de estado."""
    catalogo = list(KitPadrao.objects.all())

    programados_por_uf = {}
    escolas_qs = Escola.objects.exclude(estado="").only("kit_inicial", "lote", "estado")
    for escola in escolas_qs:
        kit_resolvido = KitPadrao.resolver_kit_declarado(
            escola.kit_inicial, lote=escola.lote, catalogo=catalogo
        )
        if not kit_resolvido:
            continue
        descricao = kit_resolvido.descricao_curta or kit_resolvido.descricao
        if not kit or descricao == kit:
            programados_por_uf[escola.estado] = programados_por_uf.get(escola.estado, 0) + 1

    instalados_qs = RiItemRelatorioEace.objects.filter(
        Ri.q_faturamento_encerrado("ri__"), eh_kit=True
    ).exclude(ri__escola__estado="")
    if kit:
        instalados_qs = instalados_qs.filter(descricao_item=kit)
    instalados_por_uf = dict(
        instalados_qs.values("ri__escola__estado")
        .annotate(total=Count("ri__escola_id", distinct=True))
        .values_list("ri__escola__estado", "total")
    )

    linhas = []
    for uf, meta in programados_por_uf.items():
        instalado = instalados_por_uf.get(uf, 0)
        if meta > 0:
            percentual = min((instalado / meta) * 100, 100)
        else:
            percentual = 100 if instalado > 0 else 0
        linhas.append({
            "estado": uf,
            "valor": instalado,
            "meta": meta,
            "percentual": percentual,
            "percentual_css": f"{percentual:.2f}",
        })
    # Ordena pela % da meta já instalada (100% primeiro), mesmo critério
    # do gráfico "Faturado por Estado".
    linhas.sort(key=lambda linha: linha["percentual"], reverse=True)

    return linhas


def montar_produtos_complementares_por_estado(produto):
    """FEAT-026 (ampliação, 2026-08-28, pedido do usuário): usuário
    apontou que clicar num Equipamento Complementar precisa "filtrar a
    página toda" e mostrar "o estado que está aquele equipamento" — sem
    isso, o clique só filtrava o bloco "Equipamentos Complementares",
    sem dar acesso ao gráfico por estado nem ao link cruzado pro
    Faturamento (que só aparece com um estado selecionado). Esta função
    devolve 1 linha por UF onde aquele Equipamento Complementar
    específico aparece, com a Quantidade e as escolas — clicar numa
    linha define `estado`, que já dispara o link "Ver Faturamento de UF"
    existente (mesmo padrão do Kit) — é ali que o usuário vê "o valor no
    filtro de faturamento".

    Sem `produto` informado devolve lista vazia: misturar Rack + Switch +
    Access Point adicional num único total por estado não conta uma
    história clara (são equipamentos de natureza diferente) — só faz
    sentido depois que o usuário escolhe 1 Equipamento Complementar
    específico (mesmo racional de não somar Kits de tamanhos diferentes,
    resolvido antes nesta mesma FEAT).

    Diferente do gráfico de Kits, não tem "meta"/"programado" (RN-025 não
    se aplica — usuário confirmou que esses itens nunca são programados
    antes do projeto) — só a Quantidade real por estado, maior primeiro."""
    if not produto:
        return []

    linhas = list(
        RiItemRelatorioEace.objects.filter(
            Ri.q_faturamento_encerrado("ri__"), eh_kit=False, descricao_item=produto,
        )
        .exclude(ri__escola__estado="")
        .values("ri__escola__estado")
        .annotate(
            quantidade_total=Sum("quantidade"),
            escolas_total=Count("ri__escola_id", distinct=True),
        )
        .order_by("-quantidade_total", "ri__escola__estado")
    )
    return [
        {
            "estado": linha["ri__escola__estado"],
            "quantidade_total": linha["quantidade_total"],
            "escolas_total": linha["escolas_total"],
        }
        for linha in linhas
    ]


# ==========================================
# FEAT-037 (submenu "Relatório" do Administrador, pedido do usuário,
# 2026-09-08): relatório "Faturamento EACE Materiais" — mesmas colunas de
# `doc/FATURAMENTO EACE VALIDAÇÃO FINANCEIRA.xlsx` (planilha hoje montada
# à mão pelo financeiro), geradas a partir dos dados que o sistema já tem,
# por um período de datas.
# ==========================================

# RN-082 (revista em 2026-09-09): entram no relatório os RI cujo status
# foi alterado para "Aguardando validação EACE" **vindo de "Resposta
# Financeiro"** (RN-008/`trocar_status_com_log`, log automático em
# `RiHistorico`) dentro do período informado — não o status atual do RI
# (que pode já ter avançado para "Faturamento Concluído" depois). Exige
# a origem "Resposta Financeiro" porque esse é o único caminho que
# corresponde a um envio de verdade pro portal EACE (RPA automático,
# RN-056, ou marcação manual "por fora", RN-065); sem esse filtro, uma
# reabertura de RI já concluído pra correção ("Faturamento Concluído" →
# "Aguardando validação EACE", o Administrador pode reabrir) também
# contava como se fosse um envio novo, inflando o relatório com escolas
# que não foram enviadas ao EACE naquele período (bug reportado pelo
# usuário, 2026-09-09: 17 escolas enviadas de verdade, relatório
# mostrando 44). Usa a transição mais recente dentro do período quando o
# RI passou por esse status mais de uma vez no mesmo período.
# Rótulo fixo: o status saiu de `Ri.STATUS_CHOICES` (2026-09-26), mas
# continua no histórico dos RIs antigos.
_LABEL_AGUARDANDO_VALIDACAO_EACE = "Aguardando validação EACE"
# Pedido do usuário (2026-09-26): o avanço automático da RPA passou a
# gravar "Faturamento RI Concluído" — mesmo envio ao portal EACE.
_LABEL_FATURAMENTO_RI_CONCLUIDO = dict(Ri.STATUS_CHOICES)[Ri.FATURAMENTO_RI_CONCLUIDO]
_LABEL_RESPOSTA_FINANCEIRO = dict(Ri.STATUS_CHOICES)[Ri.AGUARDANDO_ANEXO_PORTAL_EACE]

# RN-083 (nova, a formalizar pelo Orquestrador): classificação dos itens
# avulsos (fora do KIT) nas 5 colunas fixas de equipamento — por palavra-
# chave no texto da Descrição, não pelo campo `KitPadrao.
# aba_planilha_financeiro` (nasce em branco na importação da LPU e só é
# preenchido manualmente pelo admin, RN-013 — não dá pra confiar que está
# preenchido para todo item). Confirmado pelo usuário (2026-09-08).
_CATEGORIAS_EQUIPAMENTO_RELATORIO_FATURAMENTO = (
    ("nobreak", "NOBREAK"),
    ("conversor", "CONVERSOR"),
    ("rack", "RACK"),
    ("switch", "SWITCH"),
    ("access point", "ACCESS POINT"),
)


def _categoria_equipamento_relatorio_faturamento(descricao):
    texto = (descricao or "").strip().lower()
    for palavra_chave, categoria in _CATEGORIAS_EQUIPAMENTO_RELATORIO_FATURAMENTO:
        if palavra_chave in texto:
            return categoria
    return None


def _juntar_valores_unicos(valores):
    """Junta valores não vazios, sem repetir, na ordem em que apareceram
    (ex.: mais de 1 Nota Fiscal/Num OSP do mesmo tipo no mesmo RI) — mesmo
    separador "/" já usado à mão na planilha original."""
    vistos = []
    for valor in valores:
        valor = (valor or "").strip()
        if valor and valor not in vistos:
            vistos.append(valor)
    return "/".join(vistos)


def _kit_wifi_estimado_relatorio_faturamento(escola, catalogo):
    """RN-010 ampliada: número de Access Points do Kit declarado pela EACE
    antes do projeto (`Escola.kit_inicial`, 1º lado) — mesma resolução já
    usada no resto do sistema (catálogo primeiro; texto só com o número,
    direto; senão extrai da Descrição). `None` sem correspondência
    nenhuma, sem inventar valor (CLAUDE.md §9)."""
    kit_inicial = (escola.kit_inicial or "").strip()
    if not kit_inicial:
        return None
    resolvido = KitPadrao.resolver_kit_declarado(kit_inicial, lote=escola.lote, catalogo=catalogo)
    if resolvido and resolvido.numero_access_points:
        return resolvido.numero_access_points
    if kit_inicial.isdigit():
        return int(kit_inicial)
    return _derivar_numero_access_points(kit_inicial)


def _dados_nf_do_documento(documento, extrair):
    """`numero_nf`/`item_lpu` do PDF da NF - lê o PDF só na 1ª vez e guarda
    em `Documento.dados_nf_lidos` (correção 2026-11-11: o relatório de
    faturamento relia todos os PDFs a cada abertura e estourava os 60 s do
    Nginx com 504). Falha de leitura não é guardada (tenta de novo)."""
    if documento.dados_nf_lidos is not None:
        return documento.dados_nf_lidos
    try:
        dados = extrair(documento.arquivo.path)
    except Exception:
        logger.exception("Falha ao ler PDF da NF %s para o relatório de faturamento.", documento.pk)
        return None
    guardar = {"numero_nf": dados.get("numero_nf") or "", "item_lpu": dados.get("item_lpu") or ""}
    Documento.objects.filter(pk=documento.pk).update(dados_nf_lidos=guardar)
    documento.dados_nf_lidos = guardar
    return guardar


def _resolver_notas_fiscais_por_item_lpu(ri, catalogo):
    """Fallback de leitura, só para o relatório "Faturamento EACE
    Materiais" (pedido do usuário, 2026-09-17) — nunca grava nada no
    banco. `RiItemRelatorioEace.nota_fiscal` é um campo fechado (RN-022:
    só o Sincronizador preenche, a partir da coluna "Nota Fiscal" da
    Planilha EACE) — quando essa coluna ainda não veio preenchida, o item
    fica sem Nota Fiscal ali mesmo já existindo uma de verdade (PDF já
    recebido do financeiro). Resolve lendo os PDF do último e-mail do
    financeiro (`_documentos_nf_do_ultimo_email_financeiro`) e casando
    pelo texto "ITEM LPU" — mesmo critério de `validar_notas_fiscais_
    financeiro`, inclusive a mesma regra de não escolher em caso de
    ambiguidade (mais de 1 PDF com o mesmo ITEM LPU).

    Retorna `{item.pk: numero_nf}` só para os itens sem `nota_fiscal`
    próprio; item já vinculado pelo Sincronizador nem entra aqui."""
    itens_sem_nf = [item for item in ri.itens_relatorio_eace.all() if not item.nota_fiscal]
    if not itens_sem_nf:
        return {}

    # Pedido do usuário (2026-09-25): inclui NF de processamento RPA manual
    # e tira NF de processamento cancelado (`_documentos_nf_vigentes`).
    documentos_nf = _documentos_nf_vigentes(ri)
    if not documentos_nf:
        return {}

    from apps.integracoes.eace.extrair_dados_pdf import extrair_dados_validacao_nf

    numeros_por_item_lpu = {}
    for documento in documentos_nf:
        dados = _dados_nf_do_documento(documento, extrair_dados_validacao_nf)
        if dados is None:
            continue
        if dados.get("item_lpu") and dados.get("numero_nf"):
            numeros_por_item_lpu.setdefault(dados["item_lpu"], set()).add(dados["numero_nf"])

    resolvidos = {}
    for item in itens_sem_nf:
        numeros = numeros_por_item_lpu.get(_item_lpu_esperado(item, catalogo, ri.escola.lote))
        if numeros and len(numeros) == 1:
            resolvidos[item.pk] = next(iter(numeros))
    return resolvidos


def _ris_relatorio_faturamento_eace_materiais(data_inicio, data_fim, hora_inicio=None, hora_fim=None):
    """RI e data da transição para "Aguardando validação EACE" (RN-082) no
    período [`data_inicio`, `data_fim`] — mesma seleção usada pelo
    relatório "Faturamento EACE Materiais" original e pela versão "(NOVO)"
    (`montar_relatorio_faturamento_eace_materiais_novo`), 1 fonte só para
    garantir que os 2 relatórios sempre listem os mesmos RI.

    `hora_inicio`/`hora_fim` (opcionais, só o "(NOVO)" usa - pedido do
    usuário, 2026-10-15): o período passa a ir de `data_inicio` +
    `hora_inicio` até `data_fim` + `hora_fim`, com o minuto da Hora fim
    inclusive, no fuso do sistema."""
    if hora_inicio or hora_fim:
        inicio = timezone.make_aware(datetime.combine(data_inicio, hora_inicio or time.min))
        fim = (
            timezone.make_aware(datetime.combine(data_fim, hora_fim)) + timedelta(minutes=1) if hora_fim
            else timezone.make_aware(datetime.combine(data_fim + timedelta(days=1), time.min))
        )
        filtro_periodo = {"criado_em__gte": inicio, "criado_em__lt": fim}
    else:
        filtro_periodo = {"criado_em__date__gte": data_inicio, "criado_em__date__lte": data_fim}
    transicoes_no_periodo = (
        RiHistorico.objects.filter(
            tipo=RiHistorico.LOG_STATUS,
            campo="Status do RI",
            valor_novo__in=(_LABEL_AGUARDANDO_VALIDACAO_EACE, _LABEL_FATURAMENTO_RI_CONCLUIDO),
            # RN-082 (revista): só a transição vinda de "Resposta
            # Financeiro" é um envio de verdade ao portal EACE — exclui
            # reabertura de RI já concluído ("Faturamento Concluído" →
            # "Aguardando validação EACE"), que não é um envio novo.
            valor_anterior=_LABEL_RESPOSTA_FINANCEIRO,
            **filtro_periodo,
        )
        .values("ri_id")
        .annotate(data_transicao=Max("criado_em"))
    )
    data_transicao_por_ri = {
        linha["ri_id"]: linha["data_transicao"] for linha in transicoes_no_periodo
    }
    if not data_transicao_por_ri:
        return [], {}

    ris = list(
        Ri.objects.filter(pk__in=data_transicao_por_ri.keys())
        .select_related("escola")
        .prefetch_related(
            "itens_ixc", "itens_relatorio_eace",
            Prefetch("logs_rpa_eace", queryset=LogRpaEace.objects.select_related("documento_pdf")),
        )
    )
    return ris, data_transicao_por_ri


def montar_relatorio_faturamento_eace_materiais(data_inicio, data_fim):
    """FEAT-037: linhas do relatório "Faturamento EACE Materiais" para o
    período [`data_inicio`, `data_fim`] (ambos `date`, inclusive) — 1 linha
    por RI que entrou em "Aguardando validação EACE" nesse período
    (RN-082). Fonte de cada bloco de coluna, confirmada pelo usuário
    (2026-09-08):

    - Kit declarado/UF/Município/Endereço/Velocidade: cadastro da Escola,
      com Município/UF preferindo o Lado IXC (`Ri.municipio_ixc`/
      `estado_ixc`) quando preenchido — mesmo dado usado na planilha de
      faturamento real (RN-013/`gerar_planilha_faturamento`), caindo para
      o cadastro da Escola quando o Lado IXC ainda não foi preenchido.
    - Quantidade de cada equipamento (KIT Instalado, AP Adicional,
      Nobreak, Conversor, Rack, Switch) e "Equipamentos R$": Lado IXC (2º
      lado, `RiItemIxc`) — mesma fonte da planilha de faturamento real
      (RN-013), Valor resolvido pelo catálogo (`KitPadrao.
      valor_faturavel`), nunca `RiItemIxc.valor_unitario` (nasce 0,00,
      RN-011).
    - Nota Fiscal (por tipo de equipamento) e Número de OSP: Lado
      Relatório EACE (3º lado, `RiItemRelatorioEace`) — único lado que
      guarda esses 2 dados (RN-018/RN-022). Quando `nota_fiscal` do item
      ainda está vazio (Sincronizador não vinculou), tenta resolver pelo
      PDF do último e-mail do financeiro antes de deixar em branco
      (`_resolver_notas_fiscais_por_item_lpu`, pedido do usuário,
      2026-09-17) — só leitura, não grava nada no campo fechado.
    - Status: sempre "ATIVO" — Observação: sempre em branco, o sistema não
      guarda um dado equivalente (RN-084)."""
    ris, data_transicao_por_ri = _ris_relatorio_faturamento_eace_materiais(data_inicio, data_fim)
    if not ris:
        return []

    catalogo = list(KitPadrao.objects.all())

    linhas = []
    for ri in ris:
        escola = ri.escola

        kit_wifi_instalado = None
        ap_adicional_estimado = 0
        quantidade_por_categoria = {"NOBREAK": 0, "CONVERSOR": 0, "RACK": 0, "SWITCH": 0}
        valor_equipamentos = Decimal("0")
        for item in ri.itens_ixc.all():
            if item.eh_kit:
                kit_wifi_instalado = _derivar_numero_access_points(item.descricao_item)
                resolvido = KitPadrao.resolver_por_item(
                    item.descricao_item, eh_kit=True, lote=escola.lote, catalogo=catalogo
                )
            else:
                categoria = _categoria_equipamento_relatorio_faturamento(item.descricao_item)
                if categoria == "ACCESS POINT":
                    ap_adicional_estimado += item.quantidade
                elif categoria in quantidade_por_categoria:
                    quantidade_por_categoria[categoria] += item.quantidade
                resolvido = KitPadrao.resolver_por_item(
                    item.descricao_item, eh_kit=False, lote=escola.lote, catalogo=catalogo
                )
            if resolvido:
                valor_equipamentos += Decimal(item.quantidade) * resolvido.valor_faturavel

        nota_fiscal_kit = []
        num_osps = []
        nota_fiscal_por_categoria = {
            "NOBREAK": [], "CONVERSOR": [], "RACK": [], "SWITCH": [], "ACCESS POINT": [],
        }
        # RN nova (pedido do usuário, 2026-09-17): quando o Sincronizador
        # ainda não vinculou `nota_fiscal` (campo fechado, RN-022), resolve
        # pelo ITEM LPU lendo o PDF do último e-mail do financeiro — não
        # grava nada no banco, só evita a coluna ficar em branco na tela/
        # `.xlsx` quando a Nota Fiscal já existe de verdade.
        notas_fiscais_resolvidas = _resolver_notas_fiscais_por_item_lpu(ri, catalogo)
        for item in ri.itens_relatorio_eace.all():
            if item.num_osp:
                num_osps.append(item.num_osp)
            numero_nf = item.nota_fiscal or notas_fiscais_resolvidas.get(item.pk, "")
            if item.eh_kit:
                if numero_nf:
                    nota_fiscal_kit.append(numero_nf)
                continue
            categoria = _categoria_equipamento_relatorio_faturamento(item.descricao_item)
            if categoria and numero_nf:
                nota_fiscal_por_categoria[categoria].append(numero_nf)

        linhas.append({
            "lote": escola.lote,
            "uf": (ri.estado_ixc or escola.estado or "").upper(),
            "municipio": ri.municipio_ixc or escola.municipio,
            "inep": escola.inep,
            "unidade_escolar": escola.nome,
            "endereco": escola.endereco,
            "velocidade": escola.velocidade_dl_minima,
            "kit_wifi_estimado": _kit_wifi_estimado_relatorio_faturamento(escola, catalogo),
            "kit_wifi_instalado": kit_wifi_instalado,
            "ap_adicional_estimado": ap_adicional_estimado or None,
            "nobreak": quantidade_por_categoria["NOBREAK"] or None,
            "conversor": quantidade_por_categoria["CONVERSOR"] or None,
            "rack": quantidade_por_categoria["RACK"] or None,
            "switch": quantidade_por_categoria["SWITCH"] or None,
            "equipamentos_valor": valor_equipamentos,
            "status": "ATIVO",
            "data_ativacao": ri.data_ativacao,
            "nota_fiscal_kit": _juntar_valores_unicos(nota_fiscal_kit),
            "nota_fiscal_nobreak": _juntar_valores_unicos(nota_fiscal_por_categoria["NOBREAK"]),
            "nota_fiscal_access_point": _juntar_valores_unicos(nota_fiscal_por_categoria["ACCESS POINT"]),
            "nota_fiscal_conversor": _juntar_valores_unicos(nota_fiscal_por_categoria["CONVERSOR"]),
            "nota_fiscal_rack": _juntar_valores_unicos(nota_fiscal_por_categoria["RACK"]),
            "nota_fiscal_switch": _juntar_valores_unicos(nota_fiscal_por_categoria["SWITCH"]),
            "numero_osps": _juntar_valores_unicos(num_osps),
            "observacao": "",
            "ri_id": ri.pk,
            "data_transicao": data_transicao_por_ri[ri.pk],
        })

    linhas.sort(key=lambda linha: (linha["data_transicao"], linha["inep"]))
    return linhas


# Correção pedida pelo usuário (2026-11-11): o relatório "(NOVO)" tem que
# bater com o Relatório do modulo-financeiro (Indicadores › Relatório,
# Data de referência "Autorização da NF-e") no mesmo período - o
# financeiro fatura, o pós-venda recebe e lança o mesmo valor no portal do
# cliente. Antes a linha vinha do Lado Relatório EACE (3º lado): o
# Sincronizador em lote apaga o item que some da Planilha EACE ativa
# (RN-062) e o KIT já faturado sumia do relatório (INEP 35010293 e mais 3
# em 11/11/2026), e o período era o da conclusão do RI. Agora a fonte é a
# própria NF-e recebida do financeiro (XML): número, valor (vNF), data e
# processo vêm do arquivo - nenhum valor de catálogo nem estimado.
_RE_DATA_NOME_ARQUIVO_NF = re.compile(r"^\d+_(\d{2})-(\d{2})-(\d{4})_")
# Forma de pagamento (tPag) da NF-e: o modulo-financeiro emite o processo
# especial com 18 (NF_ESPECIAL_FORMA_PAGAMENTO) e o clássico com 90 -
# conferido em 782 NF-e de nov/2026, 100% iguais ao processo gravado no
# financeiro. Outro código (ou NF com mais de um) fica "Não identificado".
PROCESSO_NF_POR_FORMA_PAGAMENTO = {"18": "especial", "90": "classico"}
PROCESSOS_NF = (("classico", "Clássico"), ("especial", "Especial"))
_ROTULO_PROCESSO_NF = dict(PROCESSOS_NF)
# Versão 2 (2026-11-12): passa a guardar a chave de acesso da NF-e, usada
# para tirar do relatório a NF cancelada no financeiro e baixada aqui.
_VERSAO_DADOS_XML_NF = 2
_RE_CHAVE_NFE = re.compile(r"\d{44}")


def _tag_xml(texto, tag):
    achado = re.search(rf"<{tag}>([^<]*)</{tag}>", texto)
    return achado.group(1).strip() if achado else ""


def ler_dados_xml_nf(conteudo, nome_arquivo=""):
    """Dados da NF-e lidos do XML recebido do financeiro (não grava nada):
    número, valor total (vNF), data da NF, data/hora da autorização na
    SEFAZ (dhRecbto), ITEM LPU (Dados Adicionais) e processo (pela forma
    de pagamento). A data da NF é a do nome do arquivo ("<nº>_<dd-mm-aaaa>_
    ..."), que o financeiro grava com a data em que registrou a NF-e
    autorizada (`nome_arquivo_nfe` do modulo-financeiro) - a mesma do
    filtro do relatório de lá. Sem esse padrão no nome (NF enviada por
    fora), vale a data da autorização na SEFAZ. Campo ausente fica vazio -
    nunca é estimado."""
    texto = conteudo.decode("utf-8", "ignore") if isinstance(conteudo, bytes) else conteudo
    autorizada = None
    if _tag_xml(texto, "dhRecbto"):
        try:
            autorizada = timezone.localtime(datetime.fromisoformat(_tag_xml(texto, "dhRecbto")))
        except ValueError:
            autorizada = None
    data_nf = None
    achado = _RE_DATA_NOME_ARQUIVO_NF.match(os.path.basename(nome_arquivo or ""))
    if achado:
        dia, mes, ano = (int(parte) for parte in achado.groups())
        try:
            data_nf = datetime(ano, mes, dia).date()
        except ValueError:
            data_nf = None
    if data_nf is None and autorizada:
        data_nf = autorizada.date()
    item_lpu = re.search(r"ITEM LPU:\s*(.*?)\s*(?:MUNICIPIO|$)", _tag_xml(texto, "infCpl"))
    processos = {PROCESSO_NF_POR_FORMA_PAGAMENTO.get(forma, "") for forma in re.findall(r"<tPag>(\d+)</tPag>", texto)}
    # Chave de acesso: a do protocolo de autorização (chNFe) ou, sem ele, o
    # Id da infNFe ("NFe" + 44 dígitos).
    chave = _tag_xml(texto, "chNFe")
    if not _RE_CHAVE_NFE.fullmatch(chave):
        achado_id = re.search(r'<infNFe[^>]*\bId="NFe(\d{44})"', texto)
        chave = achado_id.group(1) if achado_id else ""
    return {
        "versao": _VERSAO_DADOS_XML_NF,
        "numero_nf": _tag_xml(texto, "nNF"),
        "chave": chave,
        "valor": _tag_xml(texto, "vNF"),
        "data_nf": data_nf.isoformat() if data_nf else "",
        "autorizada_em": autorizada.isoformat() if autorizada else "",
        "item_lpu": item_lpu.group(1).strip() if item_lpu else "",
        "processo": processos.pop() if len(processos) == 1 else "",
    }


def _gravar_dados_xml_nf(documento_pk, dados):
    Documento.todos.filter(pk=documento_pk).update(dados_nf_lidos=dados)


def _dados_xml_nf_do_documento(documento):
    """`ler_dados_xml_nf` do XML - lê o arquivo só na 1ª vez e guarda em
    `Documento.dados_nf_lidos` (mesmo cache do PDF, `_dados_nf_do_
    documento`). Falha de leitura não é guardada (tenta de novo)."""
    dados = documento.dados_nf_lidos
    if isinstance(dados, dict) and dados.get("versao") == _VERSAO_DADOS_XML_NF:
        return dados
    try:
        with documento.arquivo.open("rb") as arquivo:
            conteudo = arquivo.read()
    except Exception:
        logger.exception("Falha ao ler o XML da NF %s para o relatório de faturamento.", documento.pk)
        return None
    dados = ler_dados_xml_nf(conteudo, documento.arquivo.name)
    _gravar_dados_xml_nf(documento.pk, dados)
    documento.dados_nf_lidos = dados
    return dados


def _chave_item_nf(dados):
    item = " ".join((dados.get("item_lpu") or "").split()).casefold()
    return f"lpu:{item}" if item else f"nf:{dados['numero_nf']}"


def notas_fiscais_vigentes_do_financeiro(ri):
    """NF-e que valem para o INEP: as recebidas do financeiro (XML), por
    remessa - cada resposta do financeiro por e-mail (`RiHistorico.EMAIL`
    com os `Documento` daquela resposta) e cada XML recebido por fora (ex.:
    processamento RPA manual) - da mais antiga para a mais recente. Para
    cada item (ITEM LPU da NF), vale a remessa mais recente que trouxe esse
    item: NF refaturada pelo financeiro (ex.: 4103 → 4185 no INEP 35008998)
    sai, e as NF dos outros itens da resposta anterior continuam. XML de
    processamento RPA cancelado não conta; a mesma NF recebida 2 vezes
    conta 1. Devolve [{**ler_dados_xml_nf, "documento": Documento}]."""
    excluidos = _ids_documentos_so_de_logs_cancelados(ri)
    remessas, vistos = [], set()
    for entrada in (
        ri.historico.filter(tipo=RiHistorico.EMAIL)
        .select_related("faturamento_complementar")
        .prefetch_related("documentos")
    ):
        xmls = [doc for doc in entrada.documentos.all() if doc.tipo == Documento.XML]
        if xmls:
            # Faturamento complementar (v1.6.0): a NF complementar soma, não
            # substitui a NF normal do mesmo ITEM LPU - chave própria por
            # complementar (`compl:<código>:...`). Dentro do MESMO
            # complementar, uma NF refaturada continua substituindo.
            complementar = entrada.faturamento_complementar
            prefixo = f"compl:{complementar.codigo_rastreio or complementar.pk}:" if complementar else ""
            remessas.append((entrada.criado_em, 0, entrada.pk, xmls, prefixo))
            vistos.update(doc.pk for doc in xmls)
    # `cancelamento_eace` explícito: o relatório NOVO com "Cancelados" pré-carrega
    # `ri.documentos` com os cancelados também, e o filtro reaproveita essa carga.
    for doc in ri.documentos.filter(tipo=Documento.XML, cancelamento_eace__isnull=True).exclude(pk__in=vistos):
        remessas.append((doc.recebido_em or doc.criado_em, 1, doc.pk, [doc], ""))
    remessas.sort(key=lambda remessa: remessa[:3])

    vigentes = {}
    for *_, documentos, prefixo in remessas:
        da_remessa = {}
        for doc in documentos:
            if doc.pk in excluidos:
                continue
            dados = _dados_xml_nf_do_documento(doc)
            if not dados or not dados["numero_nf"]:
                continue
            chave = prefixo + _chave_item_nf(dados)
            da_remessa.setdefault(chave, {})[dados["numero_nf"]] = {**dados, "documento": doc}
        vigentes.update(da_remessa)

    notas = {}
    for por_numero in vigentes.values():
        notas.update(por_numero)
    baixadas = _nfs_canceladas_baixadas(ri, notas.values())
    if baixadas:
        notas = {numero: nota for numero, nota in notas.items() if not _nf_cancelada_baixada(nota, ri, baixadas)}
    return sorted(notas.values(), key=lambda nota: (len(nota["numero_nf"]), nota["numero_nf"]))


CANCELADA_NO_FINANCEIRO = "Cancelada no financeiro"
CANCELADA_PELA_EACE = "Cancelada pela EACE"
# Os cancelados pela EACE ficam separados dos cancelados no financeiro (pedido do usuário, 2026-11-13).
FILTROS_CANCELADAS_NF = (
    ("sem", "Sem cancelados"),
    ("financeiro", "Cancelados"),
    ("eace", "Cancelados EACE"),
    ("todos", "Todos"),
)
_SITUACAO_DO_FILTRO = {"financeiro": CANCELADA_NO_FINANCEIRO, "eace": CANCELADA_PELA_EACE}


def notas_fiscais_canceladas_do_financeiro(ri):
    """NF-e recebidas do financeiro que não contam mais para o INEP (filtro "Cancelados" do relatório NOVO, pedido
    do usuário 2026-11-13): as canceladas no financeiro e já baixadas aqui, e as do processo cancelado pela EACE
    (`CancelamentoEace`). Mesmo formato de `notas_fiscais_vigentes_do_financeiro` + "situacao"; a mesma NF
    recebida 2 vezes conta 1."""
    notas = {}
    excluidos = _ids_documentos_so_de_logs_cancelados(ri)
    ativos = [doc for doc in ri.documentos.filter(tipo=Documento.XML, cancelamento_eace__isnull=True).order_by("criado_em")
              if doc.pk not in excluidos]
    lidas = [(doc, _dados_xml_nf_do_documento(doc)) for doc in ativos]
    lidas = [(doc, dados) for doc, dados in lidas if dados and dados["numero_nf"]]
    baixadas = _nfs_canceladas_baixadas(ri, [dados for _, dados in lidas])
    for doc, dados in lidas:
        if baixadas and _nf_cancelada_baixada(dados, ri, baixadas):
            notas.setdefault(dados["numero_nf"], {**dados, "documento": doc, "situacao": CANCELADA_NO_FINANCEIRO})
    for doc in Documento.todos.filter(ri=ri, tipo=Documento.XML, cancelamento_eace__isnull=False).order_by("criado_em"):
        dados = _dados_xml_nf_do_documento(doc)
        if dados and dados["numero_nf"]:
            notas.setdefault(dados["numero_nf"], {**dados, "documento": doc, "situacao": CANCELADA_PELA_EACE})
    return sorted(notas.values(), key=lambda nota: (len(nota["numero_nf"]), nota["numero_nf"]))


def _numero_nf_normalizado(numero):
    return (numero or "").strip().lstrip("0")


def _nfs_canceladas_baixadas(ri, notas):
    """NF canceladas no financeiro e já baixadas no pós-venda que podem ser
    deste INEP: as do mesmo INEP e as com a chave de alguma das `notas`."""
    chaves = [nota.get("chave") for nota in notas if nota.get("chave")]
    filtro = Q(inep=ri.escola.inep)
    if chaves:
        filtro |= Q(chave__in=chaves)
    return list(
        NfCanceladaFinanceiro.objects.filter(baixada_em__isnull=False).filter(filtro)
        .values_list("chave", "numero_nf", "inep")
    )


def _nf_cancelada_baixada(nota, ri, baixadas):
    """Pedido do usuário (2026-11-12): a NF cancelada no financeiro deixa de
    contar depois da baixa no pós-venda. Identifica pela chave de acesso
    (44 dígitos) quando os 2 lados têm; sem chave de um dos lados, pelo
    número da NF + INEP."""
    chave_nota = nota.get("chave") or ""
    numero_nota = _numero_nf_normalizado(nota["numero_nf"])
    for chave, numero_nf, inep in baixadas:
        if chave and chave_nota:
            if chave == chave_nota:
                return True
            continue
        if inep.strip() == ri.escola.inep and _numero_nf_normalizado(numero_nf) == numero_nota:
            return True
    return False


def _nf_no_periodo(nota, data_inicio, data_fim, inicio=None, fim=None):
    """Com hora: a autorização na SEFAZ dentro de [inicio, fim). Sem hora
    (ou XML sem a autorização): a data da NF dentro de [data_inicio,
    data_fim]."""
    if (inicio or fim) and nota["autorizada_em"]:
        autorizada = datetime.fromisoformat(nota["autorizada_em"])
        return (inicio is None or autorizada >= inicio) and (fim is None or autorizada < fim)
    if not nota["data_nf"]:
        return False
    return data_inicio <= datetime.fromisoformat(nota["data_nf"]).date() <= data_fim


def _osp_unica_do_ri(itens):
    """Pedido do usuário (2026-11-13, INEP 35058476: OSP 4225 nos itens e o
    relatório sem OSP): a Planilha EACE só traz o número da NF no item algum
    tempo depois de a NF ser anexada, então a NF nova ainda não casa pelo
    número. Sem dúvida de qual é, vale a OSP do RI: a única OSP dos itens
    ou, havendo mais de uma, a única entre os itens ainda sem NF. Senão
    vazio - nunca escolhe entre OSPs diferentes."""
    osps = {item.num_osp.strip() for item in itens if item.num_osp.strip()}
    if len(osps) == 1:
        return osps.pop()
    sem_nf = {item.num_osp.strip() for item in itens if item.num_osp.strip() and not item.nota_fiscal.strip()}
    return sem_nf.pop() if len(sem_nf) == 1 else ""


def montar_relatorio_faturamento_eace_materiais_novo(data_inicio, data_fim, hora_inicio=None, hora_fim=None,
                                                    processo="", cancelados="sem"):
    """Linhas do relatório "Faturamento EACE Materiais (NOVO)": 1 por NF-e
    recebida do financeiro e vigente (`notas_fiscais_vigentes_do_
    financeiro`) com a data da NF em [`data_inicio`, `data_fim`] - o mesmo
    período e o mesmo valor do Relatório do modulo-financeiro filtrado pela
    autorização da NF-e. `hora_inicio`/`hora_fim` (opcionais) passam a
    filtrar pela hora da autorização na SEFAZ, de `data_inicio` +
    `hora_inicio` até `data_fim` + `hora_fim` (minuto inclusive).
    `processo`: "classico"/"especial" (vazio = todos). O Nº OSP vem do item
    do Lado Relatório EACE com o mesmo número de NF; sem ele, a OSP do RI
    quando não há dúvida (`_osp_unica_do_ri`, "osp_do_ri") - só
    informativo, não muda o valor. `cancelados` (pedido do usuário,
    2026-11-13): "sem" (padrão: só as que valem), "financeiro" (só as
    canceladas no financeiro e baixadas aqui), "eace" (só as de processo
    cancelado pela EACE) ou "todos" (`notas_fiscais_canceladas_do_
    financeiro`); a coluna "situacao" diz qual."""
    inicio = fim = None
    if hora_inicio:
        inicio = timezone.make_aware(datetime.combine(data_inicio, hora_inicio))
    if hora_fim:
        fim = timezone.make_aware(datetime.combine(data_fim, hora_fim)) + timedelta(minutes=1)
    if inicio or fim:
        inicio = inicio or timezone.make_aware(datetime.combine(data_inicio, time.min))
        fim = fim or timezone.make_aware(datetime.combine(data_fim + timedelta(days=1), time.min))

    # A NF nunca chega ao pós-venda antes de ser emitida: só os RI com XML
    # recebido a partir da véspera de `data_inicio` (folga de fuso).
    desde = timezone.make_aware(datetime.combine(data_inicio - timedelta(days=1), time.min))
    gerenciador = Documento.objects if cancelados == "sem" else Documento.todos
    ri_ids = set(
        gerenciador.filter(tipo=Documento.XML, criado_em__gte=desde).values_list("ri_id", flat=True)
    )
    if not ri_ids:
        return []
    ris = (
        Ri.objects.filter(pk__in=ri_ids)
        .select_related("escola")
        .prefetch_related("itens_relatorio_eace", "logs_rpa_eace",
                          Prefetch("documentos", queryset=gerenciador.all()))
    )

    linhas = []
    for ri in ris:
        candidatas = []
        if cancelados in ("sem", "todos"):
            candidatas += [{**nota, "situacao": ""} for nota in notas_fiscais_vigentes_do_financeiro(ri)]
        if cancelados != "sem":
            vigentes = {nota["numero_nf"] for nota in candidatas}
            so_situacao = _SITUACAO_DO_FILTRO.get(cancelados)
            candidatas += [nota for nota in notas_fiscais_canceladas_do_financeiro(ri)
                           if nota["numero_nf"] not in vigentes
                           and (not so_situacao or nota["situacao"] == so_situacao)]
        notas = [
            nota for nota in candidatas
            if _nf_no_periodo(nota, data_inicio, data_fim, inicio, fim)
            and (not processo or nota["processo"] == processo)
        ]
        if not notas:
            continue
        osp_por_nf = {}
        itens = list(ri.itens_relatorio_eace.all())
        for item in itens:
            if item.nota_fiscal and item.num_osp:
                osp_por_nf.setdefault(item.nota_fiscal.strip(), item.num_osp)
        osp_do_ri = _osp_unica_do_ri(itens)
        # Faturamento complementar (v1.6.0): OSP gravada no log da NF.
        osp_por_xml = {
            log.documento_xml_id: log.num_osp
            for log in ri.logs_rpa_eace.all()
            if log.faturamento_complementar_id and log.num_osp and log.documento_xml_id
        }
        pdfs = [doc for doc in ri.documentos.all() if doc.tipo == Documento.NOTA_FISCAL_PDF]
        for nota in notas:
            numero = nota["numero_nf"]
            try:
                valor = Decimal(nota["valor"])
            except (InvalidOperation, TypeError):
                valor = None  # XML sem vNF: aparece sem valor, nunca estimado
            pdfs_da_nf = [doc.pk for doc in pdfs if os.path.basename(doc.arquivo.name).startswith(f"{numero}_")]
            linhas.append({
                "inep": ri.escola.inep,
                "nota_fiscal": numero,
                "data_nf": datetime.fromisoformat(nota["data_nf"]).date() if nota["data_nf"] else None,
                "processo": _ROTULO_PROCESSO_NF.get(nota["processo"], "Não identificado"),
                "valor": valor,
                "numero_osp": osp_por_nf.get(numero) or osp_por_xml.get(nota["documento"].pk) or osp_do_ri,
                # OSP deduzida do RI (a Planilha EACE ainda não ligou o número da NF ao item): a tela marca
                "osp_do_ri": not (osp_por_nf.get(numero) or osp_por_xml.get(nota["documento"].pk)) and bool(osp_do_ri),
                "ri_id": ri.pk,
                "documento_ids": [nota["documento"].pk, *pdfs_da_nf],
                "situacao": nota["situacao"],
            })

    linhas.sort(key=lambda linha: (linha["data_nf"] or data_inicio, linha["inep"],
                                   len(linha["nota_fiscal"]), linha["nota_fiscal"]))
    return linhas


# Mesma lista de colunas usada pela tela (`ri/relatorio_faturamento_eace_
# materiais.html`) e pelo export `.xlsx` — 1 fonte só, ordem garantida
# igual nos 2 lugares.
COLUNAS_RELATORIO_FATURAMENTO_EACE_MATERIAIS = (
    ("lote", "LOTE"),
    ("uf", "UF"),
    ("municipio", "MUNICÍPIO"),
    ("inep", "INEP"),
    ("unidade_escolar", "UNIDADE ESCOLAR"),
    ("endereco", "ENDEREÇO UNIDADE ESCOLAR"),
    ("velocidade", "VELOCIDADE"),
    ("kit_wifi_estimado", "KIT WIFI ESTIMADO"),
    ("kit_wifi_instalado", "KIT WIFI INSTALADO"),
    ("ap_adicional_estimado", "AP ADICIONAL ESTIMADO"),
    ("nobreak", "NOBREAK"),
    ("conversor", "CONVERSOR"),
    ("rack", "RACK"),
    ("switch", "SWITCH"),
    ("equipamentos_valor", "EQUIPAMENTOS R$"),
    ("status", "STATUS"),
    ("data_ativacao", "DATA DE ATIVAÇÃO"),
    ("nota_fiscal_kit", "NOTA FISCAL KIT"),
    ("nota_fiscal_nobreak", "NOTA FISCAL NOBREAK"),
    ("nota_fiscal_access_point", "NOTA FISCAL ACCESS POINT"),
    ("nota_fiscal_conversor", "NOTA FISCAL CONVERSOR"),
    ("nota_fiscal_rack", "NOTA FISCAL RACK"),
    ("nota_fiscal_switch", "NOTA FISCAL SWITCH"),
    ("numero_osps", "NUMERO OSPs"),
    ("observacao", "OBSERVAÇÃO"),
)


# RN-085 (nova, a formalizar pelo Orquestrador): o `.xlsx` exportado copia
# o padrão visual de `doc/FATURAMENTO EACE VALIDAÇÃO FINANCEIRA.xlsx`
# (fonte, cores, bordas e largura de coluna) — pedido do usuário
# (2026-09-08), lido direto do arquivo em `openpyxl` (fonte "Aptos
# Narrow", faixa de título azul FF153D64 com texto branco em negrito,
# borda fina nas linhas de dado, borda média no cabeçalho, gridlines
# ocultas). Data de Ativação em DD/MM/AAAA (padrão brasileiro já usado no
# resto do sistema) — o arquivo original usa "mm-dd-yy" (mês/dia/ano,
# formato americano), o que é uma inconsistência da planilha modelo, não
# reproduzida aqui.
_FONTE_PLANILHA = "Aptos Narrow"
_COR_FAIXA_TITULO = "FF153D64"
_COR_TEXTO_TITULO = "FFFFFFFF"
_FORMATO_MOEDA_PLANILHA = r'_-"R$"\ * #,##0.00_-;\-"R$"\ * #,##0.00_-;_-"R$"\ * "-"??_-;_-@_-'
_LARGURA_COLUNAS_PLANILHA = {
    "A": 5.11, "B": 3.55, "C": 19.66, "D": 14.0, "E": 95.33, "F": 101.11,
    "G": 12.44, "H": 10.11, "I": 11.0, "J": 14.0, "K": 10.66, "L": 12.55,
    "M": 10.66, "O": 19.22, "P": 17.33, "S": 11.89, "T": 13.44, "U": 13.44,
    "V": 11.89, "X": 14.44, "Y": 39.66,
}
# Unidade Escolar/Endereço/Observação são texto longo — alinhados à
# esquerda na planilha original; as demais colunas (código, quantidade,
# data...) são centralizadas.
_COLUNAS_ALINHADAS_A_ESQUERDA = {"unidade_escolar", "endereco", "observacao"}

_BORDA_FINA = Side(style="hair")
_BORDA_MEDIA = Side(style="medium")
_BORDA_LINHA_DADO = Border(left=_BORDA_FINA, right=_BORDA_FINA, top=_BORDA_FINA, bottom=_BORDA_FINA)
_BORDA_CABECALHO = Border(left=_BORDA_MEDIA, right=_BORDA_MEDIA, top=_BORDA_MEDIA, bottom=_BORDA_MEDIA)


def _escrever_cabecalho_planilha_faturamento_eace_materiais(aba, total_colunas, titulos_colunas):
    """Faixa de título (linha 1, mesclada) + cabeçalho das colunas (linha
    2), mesmo padrão visual de `doc/FATURAMENTO EACE VALIDAÇÃO
    FINANCEIRA.xlsx` (RN-085) — compartilhado pelo `.xlsx` do relatório
    "Faturamento EACE Materiais" original e da versão "(NOVO)"."""
    ultima_coluna = get_column_letter(total_colunas)

    aba.append(["EACE - APRENDER CONECTADO"] + [None] * (total_colunas - 1))
    aba.merge_cells(f"A1:{ultima_coluna}1")
    aba.row_dimensions[1].height = 15

    aba.append(list(titulos_colunas))
    aba.row_dimensions[2].height = 29.4

    for numero_coluna in range(1, total_colunas + 1):
        for numero_linha in (1, 2):
            celula = aba.cell(row=numero_linha, column=numero_coluna)
            celula.font = Font(name=_FONTE_PLANILHA, size=11, bold=True, color=_COR_TEXTO_TITULO)
            celula.fill = PatternFill(fill_type="solid", fgColor=_COR_FAIXA_TITULO)
            celula.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        aba.cell(row=2, column=numero_coluna).border = _BORDA_CABECALHO


def gerar_planilha_relatorio_faturamento_eace_materiais(linhas):
    """FEAT-037: cópia em `.xlsx` do relatório mostrado na tela — mesmas
    colunas e o mesmo padrão visual de `doc/FATURAMENTO EACE VALIDAÇÃO
    FINANCEIRA.xlsx` (RN-085). Conteúdo gerado do zero (não clona o
    arquivo modelo — ele só tinha valores digitados à mão, sem nenhuma
    fórmula para reaproveitar)."""
    chaves = [chave for chave, _ in COLUNAS_RELATORIO_FATURAMENTO_EACE_MATERIAIS]
    titulos = [titulo for _, titulo in COLUNAS_RELATORIO_FATURAMENTO_EACE_MATERIAIS]
    total_colunas = len(chaves)

    workbook = openpyxl.Workbook()
    aba = workbook.active
    aba.title = "CONSOLIDADO"
    aba.sheet_view.showGridLines = False

    _escrever_cabecalho_planilha_faturamento_eace_materiais(aba, total_colunas, titulos)

    coluna_data_ativacao = chaves.index("data_ativacao") + 1
    coluna_valor = chaves.index("equipamentos_valor") + 1
    coluna_unidade_escolar = chaves.index("unidade_escolar") + 1
    for linha in linhas:
        aba.append([linha.get(chave) for chave in chaves])
        numero_linha = aba.max_row
        for numero_coluna, chave in enumerate(chaves, start=1):
            celula = aba.cell(row=numero_linha, column=numero_coluna)
            celula.font = Font(name=_FONTE_PLANILHA, size=11)
            celula.border = _BORDA_LINHA_DADO
            celula.alignment = Alignment(
                horizontal="left" if chave in _COLUNAS_ALINHADAS_A_ESQUERDA else "center"
            )
        aba.cell(row=numero_linha, column=coluna_data_ativacao).number_format = "DD/MM/YYYY"
        aba.cell(row=numero_linha, column=coluna_valor).number_format = _FORMATO_MOEDA_PLANILHA

    # RN-086 (nova, a formalizar pelo Orquestrador; pedido do usuário
    # 2026-09-08): linha de total de "Equipamentos R$" somando só as
    # linhas do período filtrado — mesma soma mostrada na tela. Sem
    # linha nenhuma no período, não faz sentido mostrar total.
    if linhas:
        total_equipamentos = sum((linha["equipamentos_valor"] for linha in linhas), Decimal("0"))
        aba.append([None] * total_colunas)
        linha_total = aba.max_row
        aba.cell(row=linha_total, column=coluna_unidade_escolar, value="TOTAL DO PERÍODO")
        aba.cell(row=linha_total, column=coluna_valor, value=float(total_equipamentos))
        for numero_coluna in (coluna_unidade_escolar, coluna_valor):
            celula = aba.cell(row=linha_total, column=numero_coluna)
            celula.font = Font(name=_FONTE_PLANILHA, size=11, bold=True)
            celula.border = Border(top=_BORDA_MEDIA)
            celula.alignment = Alignment(
                horizontal="left" if numero_coluna == coluna_unidade_escolar else "center"
            )
        aba.cell(row=linha_total, column=coluna_valor).number_format = _FORMATO_MOEDA_PLANILHA

    for letra, largura in _LARGURA_COLUNAS_PLANILHA.items():
        aba.column_dimensions[letra].width = largura

    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


# Mesma lista de colunas usada pela tela e pelo export `.xlsx` do
# relatório "Faturamento EACE Materiais (NOVO)" — 1 fonte só, ordem
# garantida igual nos 2 lugares (mesmo padrão da versão original, acima).
COLUNAS_RELATORIO_FATURAMENTO_EACE_MATERIAIS_NOVO = (
    ("inep", "INEP"),
    ("nota_fiscal", "NF"),
    ("data_nf", "DATA DA NF"),
    ("processo", "PROCESSO"),
    ("valor", "VALOR"),
    ("numero_osp", "Nº OSP"),
    ("situacao", "SITUAÇÃO"),
)

_LARGURA_COLUNAS_PLANILHA_NOVO = {"A": 14.0, "B": 13.44, "C": 14.0, "D": 18.0, "E": 19.22, "F": 14.44, "G": 24.0}


def total_valor_relatorio_faturamento_eace_materiais_novo(linhas):
    """Soma do Valor das linhas (linha sem valor no XML não soma nada)."""
    return sum((linha["valor"] for linha in linhas if linha["valor"] is not None), Decimal("0"))


def gerar_planilha_relatorio_faturamento_eace_materiais_novo(linhas):
    """FEAT-XXX: `.xlsx` do relatório "Faturamento EACE Materiais (NOVO)"
    — mesmo padrão visual do `.xlsx` original (RN-085: fonte, cores,
    bordas, gridlines ocultas), só com as 4 colunas de `montar_relatorio_
    faturamento_eace_materiais_novo` (1 linha por item, sem deduplicar)."""
    chaves = [chave for chave, _ in COLUNAS_RELATORIO_FATURAMENTO_EACE_MATERIAIS_NOVO]
    titulos = [titulo for _, titulo in COLUNAS_RELATORIO_FATURAMENTO_EACE_MATERIAIS_NOVO]
    total_colunas = len(chaves)

    workbook = openpyxl.Workbook()
    aba = workbook.active
    aba.title = "CONSOLIDADO"
    aba.sheet_view.showGridLines = False

    _escrever_cabecalho_planilha_faturamento_eace_materiais(aba, total_colunas, titulos)

    coluna_valor = chaves.index("valor") + 1
    coluna_data = chaves.index("data_nf") + 1
    for linha in linhas:
        aba.append([
            float(linha["valor"]) if chave == "valor" and linha.get("valor") is not None else linha.get(chave)
            for chave in chaves
        ])
        numero_linha = aba.max_row
        for numero_coluna in range(1, total_colunas + 1):
            celula = aba.cell(row=numero_linha, column=numero_coluna)
            celula.font = Font(name=_FONTE_PLANILHA, size=11)
            celula.border = _BORDA_LINHA_DADO
            celula.alignment = Alignment(horizontal="center")
        aba.cell(row=numero_linha, column=coluna_valor).number_format = _FORMATO_MOEDA_PLANILHA
        aba.cell(row=numero_linha, column=coluna_data).number_format = "DD/MM/YYYY"

    # Mesmo padrão da versão original (RN-086): linha de total do Valor,
    # somando só as linhas do período filtrado.
    if linhas:
        total_valor = total_valor_relatorio_faturamento_eace_materiais_novo(linhas)
        aba.append([None] * total_colunas)
        linha_total = aba.max_row
        aba.cell(row=linha_total, column=1, value="TOTAL DO PERÍODO")
        aba.cell(row=linha_total, column=coluna_valor, value=float(total_valor))
        for numero_coluna in (1, coluna_valor):
            celula = aba.cell(row=linha_total, column=numero_coluna)
            celula.font = Font(name=_FONTE_PLANILHA, size=11, bold=True)
            celula.border = Border(top=_BORDA_MEDIA)
            celula.alignment = Alignment(horizontal="center")
        aba.cell(row=linha_total, column=coluna_valor).number_format = _FORMATO_MOEDA_PLANILHA

    for letra, largura in _LARGURA_COLUNAS_PLANILHA_NOVO.items():
        aba.column_dimensions[letra].width = largura

    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


# RN-087 (nova, a formalizar pelo Orquestrador em business_rules.md;
# pedido do usuário, 2026-09-09; corrigido em 2026-09-09 — 1ª versão só
# pegava `Documento` vinculado a um `LogRpaEace` com resultado "Sucesso",
# só existe pra quem passou pela RPA; a maioria dos RI chega em
# "Aguardando validação EACE" sem nunca ter um `LogRpaEace` — pelo
# Sincronizador em lote a partir da Planilha EACE, ou por avanço manual do
# Administrador, RN-019 — mesmo tendo Nota Fiscal/XML recebidos do
# financeiro e salvos em `Documento`. Zip vinha vazio mesmo com PDF/XML já
# salvos no sistema): botão "Exportar Arquivos (.zip)" da mesma tela —
# todo `Documento` (PDF e XML) já recebido do financeiro (RF-08) para cada
# INEP do período filtrado, não só o número digitado nas colunas "Nota
# Fiscal ..." do `.xlsx`. Um INEP sem nenhum `Documento` salvo (Nota
# Fiscal só lançada como texto, nunca recebida por e-mail neste sistema)
# simplesmente não entra no `.zip` — não tem arquivo pra exportar.
def gerar_zip_arquivos_relatorio_faturamento_eace_materiais(linhas):
    """FEAT-037: 1 arquivo `.zip` com o PDF e o XML recebidos do financeiro
    para os RI do relatório (mesmo `linhas` já montado por `montar_
    relatorio_faturamento_eace_materiais`, mesmo filtro de período da
    tela/`.xlsx`, reaproveitado sem consulta extra para achar os RI do
    período). 1 pasta por INEP dentro do `.zip` — um INEP pode ter mais de
    1 Nota Fiscal, cada uma com 1 PDF + 1 XML. Também usado pela versão
    "(NOVO)", cujas `linhas` repetem o mesmo RI (1 linha por item)."""
    ri_ids = list(dict.fromkeys(linha["ri_id"] for linha in linhas))
    # Pedido do usuário (2026-09-25): PDF/XML de processamento RPA
    # cancelado (NF errada) fica fora do .zip; os do processamento manual
    # já entram por serem `Documento` do RI.
    excluidos = set()
    for ri in Ri.objects.filter(pk__in=ri_ids).prefetch_related("logs_rpa_eace"):
        excluidos |= _ids_documentos_so_de_logs_cancelados(ri)
    documentos = (
        Documento.objects.filter(ri_id__in=ri_ids)
        .exclude(pk__in=excluidos)
        .select_related("ri__escola")
        .order_by("ri_id", "criado_em")
    )

    buffer = io.BytesIO()
    nomes_usados = set()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as arquivo_zip:
        for documento in documentos:
            if not documento.arquivo:
                continue
            inep = documento.ri.escola.inep
            nome_base = os.path.basename(documento.arquivo.name)
            nome_no_zip = f"{inep}/{nome_base}"
            if nome_no_zip in nomes_usados:
                # 2 Notas Fiscais do mesmo INEP com o mesmo nome de
                # arquivo original (uploads em meses diferentes não
                # colidem no storage, `upload_to="documentos_ri/%Y/%m/"`)
                # — desempata pelo id do Documento para não sobrescrever
                # 1 dos 2 dentro do .zip.
                raiz, extensao = os.path.splitext(nome_base)
                nome_no_zip = f"{inep}/{raiz}_{documento.pk}{extensao}"
            nomes_usados.add(nome_no_zip)
            arquivo_zip.write(documento.arquivo.path, arcname=nome_no_zip)
    return buffer.getvalue()


def gerar_zip_arquivos_relatorio_faturamento_eace_materiais_novo(linhas):
    """`.zip` da versão "(NOVO)": só o XML e o PDF das NF que estão nas
    `linhas` (`documento_ids` de cada linha), 1 pasta por INEP - NF fora do
    período ou substituída não entra."""
    ids = list(dict.fromkeys(pk for linha in linhas for pk in linha["documento_ids"]))
    documentos = Documento.todos.filter(pk__in=ids).select_related("ri__escola").order_by("ri_id", "criado_em")
    buffer = io.BytesIO()
    nomes_usados = set()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as arquivo_zip:
        for documento in documentos:
            if not documento.arquivo:
                continue
            nome_base = os.path.basename(documento.arquivo.name)
            nome_no_zip = f"{documento.ri.escola.inep}/{nome_base}"
            if nome_no_zip in nomes_usados:
                raiz, extensao = os.path.splitext(nome_base)
                nome_no_zip = f"{documento.ri.escola.inep}/{raiz}_{documento.pk}{extensao}"
            nomes_usados.add(nome_no_zip)
            arquivo_zip.write(documento.arquivo.path, arcname=nome_no_zip)
    return buffer.getvalue()
