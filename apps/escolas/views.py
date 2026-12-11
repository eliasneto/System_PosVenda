import datetime
import io
import zipfile
from decimal import Decimal
from itertools import zip_longest
from urllib.parse import quote, urlencode

# from django.conf import settings  # só usado por "remetente_lote" (e-mail do LOTE comentado, pedido do usuário, 2026-09-15)
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db.models import DateField, OuterRef, Prefetch, Q, Subquery
from django.http import HttpResponse, HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from apps.auditoria.models import Auditoria
from apps.auditoria.services import registrar as auditar
from apps.ri.cancelamento_eace import (
    CancelamentoEaceError,
    cancelar_faturamento_mip,
    motivo_bloqueio_cancelamento_faturamento_mip,
)
from apps.ri.forms import RiHistoricoForm, RiItemIxcProdutoFormSet
from apps.ri.models import Documento, EmailFinanceiroLog, FaturamentoComplementar, KitPadrao, Ri, RiHistorico, RiItemIxc
from apps.ri.services import sincronizar_divergencia_kit_relatorio

from .complementar_lado2 import (
    SomaComplementarError,
    complementares_do_mip,
    desfazer_soma_lado2,
    pode_somar_lado2,
    somar_ao_lado2,
)
# `LoteEmailForm` — e-mail do LOTE comentado (pedido do usuário, 2026-09-15, ver `.forms`).
from .forms import LoteNotasFiscaisZipUploadForm, NotasFiscaisMipUploadForm, PlanilhaRelatorioEaceMipUploadForm
from .models import Escola, EscolaItemRelatorioEaceMip, Lote, NotasFiscaisMip, PlanilhaRelatorioEaceMip
from .rpa_mip_lote import estados_rpa_mip_dos_lotes
from .services import (
    MIME_PLANILHA_FATURAMENTO_IMPLANTACAO,
    LoteMipError,
    PlanilhaFaturamentoImplantacaoError,
    RelatorioEaceMipSincronizacaoError,
    _resolver_lado3_relatorio_eace_mip,
    _resolver_lado3_relatorio_eace_ri,
    _resolver_lado_ixc,
    _valor_servico,
    _valor_total_itens,
    aplicar_status_lote_mip,
    aplicar_status_lotes_mip_em_massa,
    criar_lote_mip,
    criar_lotes_mip_em_massa,
    desfazer_lote_mip,
    desfazer_reprovacao_lote_mip,
    reprovar_lote_mip,
    # enviar_email_lote, montar_assunto_email_lote, montar_corpo_email_lote — e-mail do LOTE comentado (pedido do usuário, 2026-09-15, ver `.services`).
    escolas_com_lado3_preenchido_no_arquivo_ativo,
    escolas_elegiveis_lote_mip,
    lotes_mip_previstos_em_massa,
    planilhas_faturamento_implantacao_lote,
    rateio_relatorio_eace_mip_da_escola,
    refletir_status_mip_no_ri,
    alternar_pausa_mip,
    escolas_no_grid_mip,
    retirar_do_grid_mip,
    sincronizar_notas_fiscais_mip_lote_em_andamento,
    sincronizar_relatorio_eace_mip_de_todas_as_escolas,
)

# Mesmo tamanho de página do histórico do RI (`apps.ri.views.
# HISTORICO_ITENS_POR_PAGINA`) — o painel é o mesmo (`ri/_historico_
# panel.html`), reaproveitado aqui sem importar o módulo de views do RI só
# por essa constante.
HISTORICO_ITENS_POR_PAGINA = 10

# Valor do filtro "Status (MIP)" do grid do MIP para INEP ainda sem Status (MIP).
STATUS_MIP_FILTRO_SEM = "sem"


@login_required
def mip_inep_view(request):
    """Projeto > MIP: visão dos INEPs (Escola) cujo RI atual está em
    "Aguardando validação EACE" — INEP, nome, Estado, Município e Valor
    Total dos Lados IXC/EACE (RN-076/RN-077 abaixo; RN-078 abaixo troca a
    coluna Endereço por Estado/Município separados) — com drill-down dos
    mesmos 2 primeiros lados do RI (Kit declarado EACE e IXC; RiItemEace/
    RiItemIxc), só de leitura (editar status/RI continua em Projeto >
    Equipamentos, `ri.views.grid_inep_view`). Diferença combinada com o
    usuário: os valores mostrados são o Valor de serviço (`KitPadrao.
    valor_servico`), não o Valor de equipamento (`KitPadrao.
    valor_faturavel`) usado no RI.

    RN-076 (a criar): coluna "Valor Total (IXC)" no lugar da coluna Lote
    (usuário pediu pra tirar Lote e colocar o valor total do INEP) — soma
    quantidade × Valor de serviço de cada item do Lado IXC (2º) daquele
    INEP (`_valor_total_itens`, abaixo). Não usa o Lado 1 (Kit declarado)
    — só o Lado IXC, como pedido.

    RN-077 (a criar): coluna "Valor Total (EACE)", na sequência da
    RN-076 — mesma soma (`_valor_total_itens`), agora sobre o Lado 3
    (Relatório EACE, `EscolaItemRelatorioEaceMip`). Quando os dois totais
    (IXC e EACE) são conhecidos e diferem, o valor do Lado EACE aparece em
    amarelo (decidido pelo template) — sem um dos dois lados ter total
    ainda, não há o que comparar.

    RN-078 (a criar): coluna Endereço removida do grid (usuário pediu) —
    no lugar dela, Estado e Município separados (mesmos campos que já
    apareciam juntos na coluna Município/UF, removida também pra não
    duplicar o dado). Puramente de template, sem cálculo novo — usa
    `Escola.estado`/`Escola.municipio` direto.

    RN-079 (a criar): filtros Estado (`?estado=`) e Município
    (`?municipio=`), ambos do tipo lista (`<select>`) — pedido explícito
    do usuário. Estado só lista as UFs que já têm pelo menos 1 INEP na
    base do grid (Validação EACE, RN-074); um valor fora dessa lista (URL
    montada à mão) é ignorado, sem erro. Município só é filtrável depois
    de um Estado escolhido — sem Estado selecionado, o filtro de
    Município é sempre ignorado, mesmo vindo na URL — e lista só os
    municípios daquele Estado dentro da mesma base. Mesmo padrão de
    filtro por `<select>` + botão "Filtrar" já usado no Grid de
    Equipamentos (`ri.views.grid_inep_view`, "Status de conexão"/"Status
    do RI") — sem auto-envio ao trocar: o usuário escolhe o Estado,
    clica em "Filtrar", e só então o Município daquele Estado fica
    disponível pra escolher.

    RN-080 (a criar): linha de total geral abaixo do grid — soma "Valor
    Total (IXC)" e "Valor Total (EACE)" (RN-076/RN-077) de todos os INEPs
    que passaram pelos filtros já aplicados (busca, data, Estado/
    Município, divergência, período), não só da página atual. Pedido
    explícito do usuário: os totais têm que "refletir os filtros" — por
    isso são somados sobre `linhas` já filtrada, antes da paginação.

    RN-081 (a criar; revista em 2026-09-14, pedido do usuário): bolinha
    verde/vermelha no grid — verde quando o INEP TEM item lançado no
    Lado Relatório EACE (3º, `valor_total_lado3 is not None`, calculado
    ao vivo a cada linha); vermelho quando o Lado 3 nunca recebeu nenhum
    item. Não depende mais de o INEP ter aparecido especificamente na
    ÚLTIMA vez que "Sincronizar todos os INEPs" rodou
    (`Escola.encontrado_relatorio_eace_mip`) — um INEP com dado de uma
    sincronização anterior (Valor Total IXC/EACE já batendo, inclusive)
    não pode ficar vermelho só porque a rodada mais recente não trouxe
    ele de novo (bug reportado pelo usuário, INEP 35583972). Divergência
    de VALOR entre IXC e EACE (quando os dois têm dado mas os totais
    diferem) é sinalizada à parte, no próprio valor (RN-077), não pela
    bolinha.

    `Escola.encontrado_relatorio_eace_mip` decide quem entra no grid
    (pedido do usuário, 2026-09-30: só INEP que veio no Relatório EACE
    (MIP)); a antiga lista separada "Fora da Validação EACE" saiu da tela.

    RN-074 (revista por RN-092, e de novo por RN-104): usuário pediu para
    a lista deixar de mostrar todos os INEPs cadastrados (RN-066) e
    passar a mostrar só os que estão na etapa "Aguardando validação
    EACE". RN-103 (2026-09-16) tinha revisado isso para mostrar todo
    mundo (mesmo universo do Grid de Equipamentos); RN-104 (2026-09-17,
    a formalizar pelo Orquestrador em business_rules.md) desfaz essa
    parte a pedido do usuário — o grid do MIP volta a mostrar só
    `Escola.status_mip == "Aguardando Validação EACE"` (campo próprio do
    MIP, RN-092 — não mais `Ri.status` direto como na RN-074 original).
    Sem esse status (nenhum RI ainda, RI em outra etapa, "Em Andamento",
    ou já no ciclo do LOTE), o INEP não aparece nesta lista, mas continua
    acessível direto por `/mip/<inep>/` (`mip_detail_view`, sem esse
    filtro) e sempre visível no Grid de Equipamentos
    (`ri.views.grid_inep_view`, que a RN-104 NÃO mexe — usuário pediu
    explicitamente que o INEP não suma de lá ao entrar em "Aguardando
    Validação EACE"). LOTE (Aguardando Encerramento/Em Faturamento/
    Processo Concluído) continua com tela própria ("MIP (LOTE)",
    `mip_lote_inep_view`), sem relação com este filtro.

    3º lado (Relatório EACE) vem de `EscolaItemRelatorioEaceMip`, lançado
    pelo Sincronizador da planilha do MIP (RN-069/RN-070, "Administrador
    > Relatório EACE (MIP)") — tabela própria, independente do Lado 3 do
    RI (RN-067).

    RN-071: confronto de Valor de serviço entre o Lado IXC (2º) e o Lado
    Relatório EACE do MIP (3º) — usuário pediu "o mesmo card de
    divergente que tem na RI". Como a divergência é calculada em memória
    (não é campo do banco), a paginação segue o mesmo padrão já usado
    pelo Grid de Equipamentos (`ri.views.grid_inep_view`, RN-003): pagina
    a lista `linhas` já filtrada, não o queryset de `Escola`.

    RN-073 (a criar): card "No período" — resolve a pendência de uso do
    período (Data inicial/Data final) do Relatório EACE do MIP (RN-069,
    editado à parte do upload desde a mudança pedida pelo usuário): conta
    os INEPs com pelo menos um item do Lado 3 (`EscolaItemRelatorioEaceMip`,
    RN-070) cuja Data Emissão ACS cai dentro do período da planilha ativa
    — mesmo padrão de card/filtro do "Com divergência" (RN-071). Sem
    planilha ativa ou sem período definido ainda, não há o que comparar:
    o card não aparece (decidido pelo template) e o filtro `?periodo=1`
    é ignorado. Não confundir com o filtro de data da RN-075 abaixo — são
    períodos de coisas diferentes (Data Emissão ACS da planilha × Data de
    Ativação do Lado IXC do RI).

    RN-075 (revista em 2026-09-09): filtro por Data inicial/Data final
    (`?data_inicial=`/`?data_final=`, formato ISO) da Data de Ativação
    (`Ri.data_ativacao`) do RI atual — campo do Lado IXC (2º lado,
    RN-011), preenchido manualmente pelo usuário. Antes desta revisão o
    filtro usava a data em que o RI entrou em "Aguardando validação
    EACE" (log de status, `RiHistorico`); usuário pediu para trocar pela
    Data de Ativação do Lado 2. RI sem Data de Ativação preenchida não
    casa com nenhuma data — some da lista assim que um dos dois filtros é
    preenchido, para não arriscar mostrar (ou esconder) um INEP fora do
    período por falta de dado (CLAUDE.md §9). Filtro resolvido no banco
    (Subquery correlacionada ao RI atual já calculado abaixo), sem novo
    N+1.
    """
    q = (request.GET.get("q") or "").strip()
    divergencia_filtro = (request.GET.get("divergencia") or "").strip() == "1"
    data_inicial_validacao = _parse_data_filtro(request.GET.get("data_inicial"))
    data_final_validacao = _parse_data_filtro(request.GET.get("data_final"))
    if data_inicial_validacao and data_final_validacao and data_inicial_validacao > data_final_validacao:
        messages.error(request, "A data inicial não pode ser depois da data final — filtro de data ignorado.")
        data_inicial_validacao = None
        data_final_validacao = None

    planilha_ativa = PlanilhaRelatorioEaceMip.ativa()
    periodo_definido = bool(planilha_ativa and planilha_ativa.data_inicial and planilha_ativa.data_final)
    periodo_filtro = periodo_definido and (request.GET.get("periodo") or "").strip() == "1"
    escolas_no_periodo_ids = set()
    if periodo_definido:
        escolas_no_periodo_ids = set(
            EscolaItemRelatorioEaceMip.objects.filter(
                data_emissao_acs__range=(planilha_ativa.data_inicial, planilha_ativa.data_final)
            ).values_list("escola_id", flat=True)
        )

    # RN-104 (2026-09-17, a formalizar pelo Orquestrador em
    # business_rules.md; desfaz a RN-103, 2026-09-16, a pedido do
    # usuário): o grid volta a exigir `Escola.status_mip ==
    # "Aguardando Validação EACE"` — não mostra mais toda Escola
    # cadastrada (revisto em 2026-10-13, abaixo: qualquer Status (MIP),
    # desde que o INEP tenha vindo na planilha). O Grid de Equipamentos
    # (`ri.views.grid_inep_view`) continua mostrando toda Escola sempre —
    # RN-104 não mexe nele.
    ri_atual_qs = Ri.objects.filter(escola=OuterRef("pk")).order_by("-criado_em")
    # Pedido do usuário (2026-09-30): só entra no MIP o INEP que veio no
    # Relatório EACE (MIP) — apareceu na planilha ativa na última
    # sincronização (`Escola.encontrado_relatorio_eace_mip`, RN-081).
    # Pedido do usuário (2026-10-13, revê a RN-104 neste ponto): o grid
    # lista todo INEP que veio na planilha, em qualquer Status (MIP), mais
    # os "Aguardando Validação EACE" que não vieram (bolinha vermelha) —
    # `escolas_no_grid_mip`. Coluna e filtro (`?status_mip=`) de Status
    # (MIP); "sem" = INEP ainda sem Status (MIP). Criar LOTE continua com
    # a regra própria (`escolas_elegiveis_lote_mip`).
    escolas = escolas_no_grid_mip()
    status_mip_filtro = (request.GET.get("status_mip") or "").strip()
    status_presentes = set(escolas.values_list("status_mip", flat=True).distinct())
    status_mip_opcoes = [
        (valor, rotulo) for valor, rotulo in Escola.STATUS_MIP_CHOICES if valor in status_presentes
    ]
    if None in status_presentes or "" in status_presentes:
        status_mip_opcoes.append((STATUS_MIP_FILTRO_SEM, "Sem Status (MIP)"))
    if status_mip_filtro not in {valor for valor, _ in status_mip_opcoes}:
        status_mip_filtro = ""

    # RN-079 (a criar): opções do filtro Estado — só os estados que já
    # têm pelo menos 1 INEP na base do grid ("Validação EACE"), calculado
    # antes de qualquer outro filtro (busca, data, o próprio Estado) —
    # pedido do usuário, pra lista não encolher enquanto ele ainda está
    # escolhendo. Município só é filtrável depois de um Estado escolhido
    # (também pedido do usuário) — lista vem só dos municípios daquele
    # Estado, na mesma base.
    estado_filtro = (request.GET.get("estado") or "").strip()
    municipio_filtro = (request.GET.get("municipio") or "").strip()
    estados_disponiveis = list(
        escolas.exclude(estado="").order_by("estado").values_list("estado", flat=True).distinct()
    )
    if estado_filtro not in estados_disponiveis:
        estado_filtro = ""
    municipios_disponiveis = []
    if estado_filtro:
        municipios_disponiveis = list(
            escolas.filter(estado=estado_filtro)
            .exclude(municipio="")
            .order_by("municipio")
            .values_list("municipio", flat=True)
            .distinct()
        )
    if municipio_filtro not in municipios_disponiveis:
        municipio_filtro = ""
    if estado_filtro:
        escolas = escolas.filter(estado=estado_filtro)
        if municipio_filtro:
            escolas = escolas.filter(municipio=municipio_filtro)
    if status_mip_filtro == STATUS_MIP_FILTRO_SEM:
        escolas = escolas.filter(Q(status_mip__isnull=True) | Q(status_mip=""))
    elif status_mip_filtro:
        escolas = escolas.filter(status_mip=status_mip_filtro)

    if data_inicial_validacao or data_final_validacao:
        # RN-075 (revista em 2026-09-09): Data de Ativação (`Ri.
        # data_ativacao`) do RI atual — campo do Lado IXC (2º lado),
        # preenchido manualmente pelo usuário. RI sem essa data
        # preenchida não casa com o filtro (fica de fora), mesmo padrão
        # de "sem dado, some da lista" já usado antes desta revisão.
        data_ativacao_ri_atual = Subquery(
            ri_atual_qs.values("data_ativacao")[:1],
            output_field=DateField(),
        )
        escolas = escolas.annotate(data_ativacao_ri_atual=data_ativacao_ri_atual)
        if data_inicial_validacao:
            escolas = escolas.filter(data_ativacao_ri_atual__gte=data_inicial_validacao)
        if data_final_validacao:
            escolas = escolas.filter(data_ativacao_ri_atual__lte=data_final_validacao)

    escolas = escolas.order_by("nome")
    if q:
        escolas = escolas.filter(
            Q(inep__icontains=q)
            | Q(nome__icontains=q)
            | Q(municipio__icontains=q)
            | Q(estado__icontains=q)
        )
    total_inep = escolas.count()

    escolas = escolas.prefetch_related(
        Prefetch(
            "ris",
            queryset=Ri.objects.order_by("-criado_em").prefetch_related(
                "itens_eace",
                "itens_ixc",
                # Data em que o financeiro respondeu o e-mail (RF-08) —
                # `to_attr` evita nova consulta por linha (mesmo padrão do
                # Grid de Equipamentos, `ri.views.grid_inep_view`).
                Prefetch(
                    "emails_financeiro",
                    # Faturamento complementar (v1.6.0): a resposta de um
                    # complementar não muda a Data Faturamento.
                    queryset=EmailFinanceiroLog.objects.filter(
                        direcao=EmailFinanceiroLog.RECEBIDO, faturamento_complementar__isnull=True,
                    ).order_by("-data_hora"),
                    to_attr="respostas_financeiro_recebidas",
                ),
            ),
        ),
        "itens_relatorio_eace_mip",
    )

    # Catálogo carregado uma única vez (fora do loop) para resolver o
    # Valor de serviço de cada item em memória — evita 1 consulta por
    # item (mesmo padrão do Grid de Equipamentos, RN-010).
    catalogo_kits = list(KitPadrao.objects.all())

    linhas = []
    total_divergencia = 0
    total_periodo = 0
    for escola in escolas:
        ris_da_escola = list(escola.ris.all())
        ri_atual = ris_da_escola[0] if ris_da_escola else None
        divergencia = _comparar_valor_servico_ixc_relatorio_mip(ri_atual, escola, escola.lote, catalogo_kits)
        if divergencia["diverge"]:
            total_divergencia += 1
        no_periodo = escola.pk in escolas_no_periodo_ids
        if no_periodo:
            total_periodo += 1
        # Cards "Com divergência" e "No período" viram filtro (mesmo
        # padrão do RN-003 no Grid de Equipamentos) — checados depois de
        # contar os totais, para os cards continuarem mostrando o total
        # mesmo com algum filtro já ativo.
        if divergencia_filtro and not divergencia["diverge"]:
            continue
        if periodo_filtro and not no_periodo:
            continue
        lado2_ixc = _resolver_lado_ixc(ri_atual, escola.lote, catalogo_kits)
        lado3_relatorio_eace_mip = _resolver_lado3_relatorio_eace_mip(escola)
        valor_total_lado2, valor_total_lado2_incompleto = _valor_total_itens(lado2_ixc)
        valor_total_lado3, valor_total_lado3_incompleto = _valor_total_itens(lado3_relatorio_eace_mip)
        # RN-081 (revista em 2026-09-14, pedido do usuário — bug
        # reportado com o INEP 35583972): a bolinha deixa de refletir só
        # o resultado da ÚLTIMA vez que "Sincronizar todos os INEPs"
        # rodou (`Escola.encontrado_relatorio_eace_mip`) e passa a
        # refletir se o INEP TEM item lançado no Lado Relatório EACE
        # (3º), não importa de qual sincronização veio. Antes desta
        # revisão, um INEP com Valor Total (IXC) = Valor Total (EACE) já
        # batendo (dado de uma sincronização anterior) ficava vermelho
        # só porque a rodada mais recente não trouxe ele de novo —
        # confuso, porque nada mudou no dado em si. Verde:
        # `valor_total_lado3 is not None` (há pelo menos 1 item lançado,
        # então dá pra validar/comparar com o IXC). Vermelho: Lado 3
        # nunca recebeu nenhum item — não há o que validar ainda. A
        # divergência de VALOR entre os 2 lados (quando os dois têm dado
        # mas os totais diferem) continua sinalizada como já era —
        # destaque no próprio valor (`valor_total_diverge`, logo abaixo),
        # não mais pela bolinha; o usuário confirmou que esse destaque já
        # é suficiente ("isso o sistema já faz hoje").
        # Pedido do usuário (2026-10-13): INEP que não veio no Relatório
        # EACE (MIP) fica sempre vermelho, mesmo com dado de antes.
        veio_na_planilha = escola.encontrado_relatorio_eace_mip is True
        status_planilha_mip = "verde" if veio_na_planilha and valor_total_lado3 is not None else "vermelho"
        # RN-077 (a criar): destaque em amarelo do valor do Lado 3 quando
        # os dois totais são conhecidos e diferem — sem um dos dois lados
        # ter total (nenhum item lançado ainda), não há o que comparar
        # (mesmo critério da RN-003/RN-071 pra divergência item a item).
        valor_total_diverge = (
            valor_total_lado2 is not None
            and valor_total_lado3 is not None
            and valor_total_lado2 != valor_total_lado3
        )
        # Data em que o financeiro respondeu o e-mail (RF-08) — mesmo dado
        # do Grid de Equipamentos (`ri.views.grid_inep_view`), lido do RI
        # atual deste INEP (RN-068: RI e MIP compartilham o mesmo RI).
        data_resposta_financeiro = (
            ri_atual.respostas_financeiro_recebidas[0].data_hora
            if ri_atual and ri_atual.respostas_financeiro_recebidas
            else None
        )
        linhas.append(
            {
                "escola": escola,
                "lado1_kit_declarado": _resolver_lado_kit_declarado(escola, ri_atual, catalogo_kits),
                "lado2_ixc": lado2_ixc,
                "lado3_relatorio_eace_mip": lado3_relatorio_eace_mip,
                "valor_total_lado2": valor_total_lado2,
                "valor_total_lado2_incompleto": valor_total_lado2_incompleto,
                "valor_total_lado3": valor_total_lado3,
                "valor_total_lado3_incompleto": valor_total_lado3_incompleto,
                "valor_total_diverge": valor_total_diverge,
                "status_planilha_mip": status_planilha_mip,
                "veio_na_planilha": veio_na_planilha,
                "divergencia_aberta": divergencia["diverge"],
                "itens_ixc_divergentes_pks": divergencia["itens_ixc_divergentes_pks"],
                "itens_mip_divergentes_pks": divergencia["itens_mip_divergentes_pks"],
                "data_resposta_financeiro": data_resposta_financeiro,
            }
        )

    # RN-080 (a criar): linha de total geral abaixo do grid, somando
    # "Valor Total (IXC)" e "Valor Total (EACE)" de todos os INEPs que
    # passaram pelos filtros já aplicados acima (busca, data, Estado/
    # Município, divergência, período) — não só da página atual
    # (`linhas` ainda não foi paginado aqui). Usuário pediu
    # explicitamente que os totais "reflitam os filtros".
    total_geral_lado2 = sum(
        (linha["valor_total_lado2"] for linha in linhas if linha["valor_total_lado2"] is not None), Decimal("0.00")
    )
    total_geral_lado2_incompleto = any(linha["valor_total_lado2_incompleto"] for linha in linhas)
    total_geral_lado3 = sum(
        (linha["valor_total_lado3"] for linha in linhas if linha["valor_total_lado3"] is not None), Decimal("0.00")
    )
    total_geral_lado3_incompleto = any(linha["valor_total_lado3_incompleto"] for linha in linhas)

    # FEAT-044/RN-098 (a formalizar pelo Orquestrador em business_rules.md;
    # pedido do usuário, 2026-09-14; correção 2026-09-14 - bug real
    # reportado pelo usuário, INEP 52171205): botão "Criar LOTE", ao lado
    # do Total geral (RN-080) — só aparece com Estado e Município
    # preenchidos (Data inicial/final são opcionais, ver
    # `escolas_elegiveis_lote_mip`/`criar_lote_mip`) e mostra quantos
    # INEPs do filtro atual são elegíveis (`escolas_elegiveis_lote_mip`,
    # mesma regra que `mip_lote_criar_view` usa pra criar de fato — nunca
    # recalculada 2 vezes com critérios diferentes).
    # FEAT-050 (a formalizar pelo Orquestrador em business_rules.md;
    # pedido do usuário, 2026-09-14): a lista de verdade (não só a
    # contagem) alimenta o modal de revisão (`_modal_criar_lote.html`) —
    # 1 checkbox por INEP elegível, todos marcados por padrão, pra o
    # usuário poder desmarcar quem não deveria entrar antes de confirmar.
    escolas_elegiveis_lote = []
    filtro_lote_completo = bool(estado_filtro and municipio_filtro)
    if filtro_lote_completo:
        escolas_elegiveis_lote = escolas_elegiveis_lote_mip(
            estado_filtro, municipio_filtro, data_inicial_validacao, data_final_validacao
        )
    total_elegiveis_lote = len(escolas_elegiveis_lote)
    # RN a formalizar (pedido do usuário, 2026-09-24): rateio de cada INEP
    # elegível (mesmo INEP com mais de 1 Cidade na planilha da EACE, ex.:
    # "Brasília"/"Brasília2") — alimenta a seta de detalhe do modal de
    # revisão (`_modal_criar_lote.html`). Calculado aqui (não no template)
    # porque o template não pode chamar função com argumento; `escola`
    # continua acessível dentro do dict, mesmo padrão já usado por
    # `linha.escolas`/`item.escola` em `mip_lote_inep.html`.
    escolas_elegiveis_lote_detalhe = [
        {
            "escola": escola,
            "rateio": rateio_relatorio_eace_mip_da_escola(escola),
            # Pedido do usuário (2026-09-25): valor total de cada INEP no
            # modal (Valor Total (IXC), ver `escolas_elegiveis_lote_mip`).
            "valor_total": escola.valor_total_lote_mip,
        }
        for escola in escolas_elegiveis_lote
    ]

    # Pedido do usuário (2026-09-30): a lista separada "Fora da Validação
    # EACE" (RN-081) saiu da tela — o MIP mostra só o grid dos INEPs que
    # vieram no Relatório EACE (MIP).

    paginator = Paginator(linhas, 25)
    page_obj = paginator.get_page(request.GET.get("page"))

    return render(
        request,
        "escolas/mip_inep.html",
        {
            "page_obj": page_obj,
            "total_inep": total_inep,
            "status_mip_filtro": status_mip_filtro,
            "status_mip_opcoes": status_mip_opcoes,
            "total_divergencia": total_divergencia,
            "divergencia_filtro": divergencia_filtro,
            "planilha_ativa": planilha_ativa,
            "total_periodo": total_periodo,
            "periodo_filtro": periodo_filtro,
            "data_inicial_validacao": data_inicial_validacao,
            "data_final_validacao": data_final_validacao,
            "estado_filtro": estado_filtro,
            "estados_disponiveis": estados_disponiveis,
            "municipio_filtro": municipio_filtro,
            "municipios_disponiveis": municipios_disponiveis,
            "total_geral_lado2": total_geral_lado2,
            "total_geral_lado2_incompleto": total_geral_lado2_incompleto,
            "total_geral_lado3": total_geral_lado3,
            "total_geral_lado3_incompleto": total_geral_lado3_incompleto,
            "filtro_lote_completo": filtro_lote_completo,
            "total_elegiveis_lote": total_elegiveis_lote,
            "escolas_elegiveis_lote": escolas_elegiveis_lote,
            "escolas_elegiveis_lote_detalhe": escolas_elegiveis_lote_detalhe,
            "q": q,
        },
    )


@login_required
def mip_lote_criar_view(request):
    """FEAT-044/RN-098 (a formalizar pelo Orquestrador em business_rules.md;
    pedido do usuário, 2026-09-14; correção 2026-09-14 — Data inicial/
    final viraram opcionais): botão "Criar LOTE" da tela "Projeto > MIP"
    (`mip_inep.html`) — POST com os mesmos filtros já usados no grid
    (Estado, Município obrigatórios; Data inicial, Data final opcionais;
    RN-079/RN-075), enviados como campos ocultos do próprio `<form>` de
    filtro (nenhum campo novo na tela, só o botão). Toda a regra
    (elegibilidade, criação do `Lote`, troca de Status (MIP) e histórico)
    fica em `apps.escolas.services.criar_lote_mip` — esta view só lê o
    POST, delega e converte erro de negócio em mensagem.

    FEAT-050 (a formalizar pelo Orquestrador em business_rules.md; pedido
    do usuário, 2026-09-14): o clique em "Criar LOTE" agora abre um modal
    de revisão (`_modal_criar_lote.html`) com 1 checkbox por INEP
    elegível, todos marcados por padrão — o usuário pode desmarcar quem
    não deveria entrar antes de confirmar. `escola_ids` (`getlist`, um
    valor por checkbox marcado) chega vazio se o usuário desmarcar
    todos."""
    if request.method != "POST":
        return redirect("mip_inep")

    estado = (request.POST.get("estado") or "").strip()
    municipio = (request.POST.get("municipio") or "").strip()
    data_inicial = _parse_data_filtro(request.POST.get("data_inicial"))
    data_final = _parse_data_filtro(request.POST.get("data_final"))
    escola_ids = request.POST.getlist("escola_ids")
    # Rateio manual (pedido do usuário, 2026-10-13): partes do botão
    # "Ratear" do modal, 1 par Cidade/valor por linha — validadas em
    # `criar_lote_mip`.
    rateio_manual = {}
    for escola_id in escola_ids:
        cidades = request.POST.getlist(f"rateio_cidade_{escola_id}")
        valores = request.POST.getlist(f"rateio_valor_{escola_id}")
        if cidades or valores:
            rateio_manual[escola_id] = list(zip_longest(cidades, valores, fillvalue=""))
    # Filtros devolvidos pro grid em caso de erro — usuário não perde o
    # que já tinha escolhido (mesmos 4 campos, formato bruto do POST).
    filtros_originais = {
        chave: valor
        for chave, valor in {
            "estado": estado,
            "municipio": municipio,
            "data_inicial": request.POST.get("data_inicial"),
            "data_final": request.POST.get("data_final"),
        }.items()
        if valor
    }

    try:
        lote = criar_lote_mip(
            estado, municipio, data_inicial, data_final, request.user,
            escola_ids=escola_ids, rateio_manual=rateio_manual,
        )
    except LoteMipError as erro:
        messages.error(request, str(erro))
        return redirect(f"{reverse('mip_inep')}?{urlencode(filtros_originais)}")

    messages.success(
        request,
        f'{lote} criado com {lote.escolas.count()} INEP(s) — Status (MIP) alterado para '
        '"Aguardando Encerramento LOTE".',
    )
    return redirect("mip_lote_inep")


@login_required
def mip_lotes_em_massa_previa_view(request):
    """LOTE em massa (pedido do usuário, 2026-10-13): conteúdo do modal
    "Criar LOTEs em massa", carregado por HTMX só quando o usuário clica —
    1 LOTE previsto por cidade (`lotes_mip_previstos_em_massa`), com os
    filtros de Estado e Data do grid. Visualizador é barrado pelo
    `VisualizadorAccessMiddleware` (URL fora da lista de leitura)."""
    data_inicial = _parse_data_filtro(request.GET.get("data_inicial"))
    data_final = _parse_data_filtro(request.GET.get("data_final"))
    if data_inicial and data_final and data_inicial > data_final:
        data_inicial = data_final = None
    estado = (request.GET.get("estado") or "").strip()
    return render(
        request,
        "escolas/_lotes_em_massa_conteudo.html",
        {
            "lotes_previstos": lotes_mip_previstos_em_massa(data_inicial, data_final, estado),
            "estado_filtro": estado,
            "data_inicial": data_inicial,
            "data_final": data_final,
        },
    )


@login_required
def mip_lotes_em_massa_criar_view(request):
    """Confirma o modal do LOTE em massa (pedido do usuário, 2026-10-13):
    cria 1 LOTE por cidade marcada (`cidades`, valor "UF|Município"). As
    cidades desmarcadas não viram LOTE — seus INEPs continuam no MIP."""
    if request.method != "POST":
        return redirect("mip_inep")

    data_inicial = _parse_data_filtro(request.POST.get("data_inicial"))
    data_final = _parse_data_filtro(request.POST.get("data_final"))
    cidades = []
    for chave in request.POST.getlist("cidades"):
        estado, separador, municipio = chave.partition("|")
        if separador and estado.strip() and municipio.strip():
            cidades.append((estado.strip(), municipio.strip()))
    if not cidades:
        messages.error(request, "Nenhum LOTE selecionado — marque ao menos 1 cidade.")
        return redirect("mip_inep")

    lotes_criados, erros = criar_lotes_mip_em_massa(cidades, data_inicial, data_final, request.user)
    for erro in erros:
        messages.error(request, erro)
    if not lotes_criados:
        return redirect("mip_inep")
    messages.success(
        request,
        f"{len(lotes_criados)} LOTE(s) criado(s) em massa: {', '.join(str(lote) for lote in lotes_criados)}.",
    )
    return redirect("mip_lote_inep")


@login_required
def mip_lote_inep_view(request):
    """Projeto > MIP (LOTE) (FEAT-044/RN-098, a formalizar pelo
    Orquestrador em business_rules.md): lista os `Lote` já criados — ID
    do LOTE, Estado, Município, Data início/fim e quantidade de INEPs; ao
    expandir, mostra os INEPs daquele LOTE (mesmo padrão de drill-down já
    usado no grid "Projeto > MIP", `mip_inep.html`), com Valor Total
    (IXC)/(EACE) de cada um (RN-076/RN-077) — escondido do Visualizador,
    mesmo critério da RN-096.

    FEAT-045 (a formalizar pelo Orquestrador; pedido do usuário,
    2026-09-14) — pedido do usuário (2026-09-15): o botão "Enviar e-mail"
    (modal `_modal_enviar_email_lote.html`) e o assunto/corpo sugeridos
    (`montar_assunto_email_lote`/`montar_corpo_email_lote`) foram
    comentados; cada linha agora mostra só o campo de troca de status
    (`mip_lote_status_update_view`).

    RN-XXX (a criar pelo Orquestrador; pedido do usuário, 2026-09-23): o
    "Valor total" mostrado abaixo da tabela estava somando só os LOTEs da
    página atual (25 por vez), não o valor geral. Correção: `linhas_lote`
    passa a ser calculado para TODOS os LOTEs do filtro atual (mesmo
    padrão do "Total geral" do grid `mip_inep.html`, RN-080 — soma antes
    de paginar) e só então é paginado em memória (`Paginator` recebe a
    lista já pronta, não mais o queryset). Some junto: filtro por Status
    (`?status=<valor>`, agora só pelos cards do resumo — o `<select>`
    dedicado foi removido a pedido do usuário) e um resumo com o Valor
    Total agrupado por Status (`resumo_por_status`, sempre sobre TODOS os
    LOTEs do filtro de Estado/Município/INEP abaixo, independente do
    Status escolhido) — cada card do resumo também funciona como atalho de
    filtro, mesmo padrão dos cards "Com divergência"/"No período" do
    grid MIP (RN-071/RN-073).

    RN-XXX (a criar pelo Orquestrador; pedido do usuário, 2026-09-23):
    filtros Estado (`?estado=`)/Município (`?municipio=`) — mesmo padrão
    de `<select>` dependente do grid `mip_inep.html` (RN-079): Município
    só fica disponível depois de um Estado escolhido, listando só os
    municípios daquele Estado — e INEP (`?inep=`, busca parcial), que
    filtra os LOTEs que têm pelo menos 1 INEP batendo com o texto
    digitado. `querystring_extra` carrega esses 3 filtros pros links dos
    cards de Status e da paginação, pra nenhum filtro se perder ao trocar
    de Status/página."""
    status_filtro = (request.GET.get("status") or "").strip()
    if status_filtro not in dict(Lote.STATUS_CHOICES):
        status_filtro = ""

    estado_filtro = (request.GET.get("estado") or "").strip()
    municipio_filtro = (request.GET.get("municipio") or "").strip()
    inep_filtro = (request.GET.get("inep") or "").strip()
    # RN-XXX (a formalizar pelo Orquestrador em business_rules.md; pedido
    # do usuário, 2026-09-24): filtro "Nota Fiscal" ("Com NF"/"Sem NF") —
    # filtra os INEPs mostrados dentro do drill-down de cada LOTE (ícone
    # de download da Nota Fiscal por INEP, RN-XXX anterior); LOTE sem
    # nenhum INEP batendo o filtro some da lista principal também (mesmo
    # critério do filtro por INEP, `?inep=`, acima — reflete no resumo
    # por Status e no Valor total geral). A coluna "Valor Total do LOTE"
    # de cada linha continua somando TODOS os INEPs do LOTE, não só os
    # exibidos no drill-down — o filtro decide quais LOTEs/INEPs aparecem,
    # não recalcula o valor por INEP individual.
    nf_filtro = (request.GET.get("nf") or "").strip()
    if nf_filtro not in ("com", "sem"):
        nf_filtro = ""
    # Pedido do usuário (2026-11-07): card "NF do financeiro" - LOTEs que já receberam a NFS-e enviada pelo Módulo
    # Financeiro (`Lote.nf_financeiro_recebida_em`, API `mip_lot_invoice_view`); clicar filtra (`?nf_financeiro=1`).
    nf_financeiro_filtro = request.GET.get("nf_financeiro") == "1"

    estados_disponiveis = list(
        Lote.objects.exclude(estado="").order_by("estado").values_list("estado", flat=True).distinct()
    )
    if estado_filtro not in estados_disponiveis:
        estado_filtro = ""
    municipios_disponiveis = []
    if estado_filtro:
        municipios_disponiveis = list(
            Lote.objects.filter(estado=estado_filtro)
            .exclude(municipio="")
            .order_by("municipio")
            .values_list("municipio", flat=True)
            .distinct()
        )
    if municipio_filtro not in municipios_disponiveis:
        municipio_filtro = ""

    querystring_extra = "&" + urlencode(
        [
            par
            for par in (
                ("estado", estado_filtro), ("municipio", municipio_filtro),
                ("inep", inep_filtro), ("nf", nf_filtro), ("nf_financeiro", "1" if nf_financeiro_filtro else ""),
            )
            if par[1]
        ]
    )
    if querystring_extra == "&":
        querystring_extra = ""

    lotes_qs = Lote.objects.prefetch_related(
        Prefetch(
            "escolas",
            queryset=Escola.objects.order_by("nome").prefetch_related(
                Prefetch("ris", queryset=Ri.objects.order_by("-criado_em").prefetch_related("itens_ixc")),
                "itens_relatorio_eace_mip",
                "notas_fiscais_mip",
            ),
        )
    ).order_by("-criado_em")
    if estado_filtro:
        lotes_qs = lotes_qs.filter(estado=estado_filtro)
        if municipio_filtro:
            lotes_qs = lotes_qs.filter(municipio=municipio_filtro)
    if inep_filtro:
        lotes_qs = lotes_qs.filter(escolas__inep__icontains=inep_filtro).distinct()

    # Catálogo carregado uma única vez (fora do loop) — mesmo padrão
    # anti-N+1 do grid do MIP (RN-010/RN-076).
    catalogo_kits = list(KitPadrao.objects.all())
    linhas_lote_todos = []
    for registro_lote in lotes_qs:
        escolas_do_lote = []
        for escola in registro_lote.escolas.all():
            ris_da_escola = list(escola.ris.all())
            ri_atual = ris_da_escola[0] if ris_da_escola else None
            valor_total_lado2, incompleto2 = _valor_total_itens(
                _resolver_lado_ixc(ri_atual, escola.lote, catalogo_kits)
            )
            valor_total_lado3, _incompleto3 = _valor_total_itens(
                _resolver_lado3_relatorio_eace_mip(escola)
            )
            # Pedido do usuário (2026-10-07): no LOTE importado em massa o
            # INEP vale o faturado na planilha (`Lote.valores_faturados_
            # planilha`); nos demais, o Valor Total (IXC) de sempre.
            valor_faturado_planilha = registro_lote.valor_faturado_planilha(escola)
            escolas_do_lote.append(
                {
                    "escola": escola,
                    "valor_total_lado2": valor_total_lado2,
                    "valor_total_lado2_incompleto": incompleto2 and valor_faturado_planilha is None,
                    "valor_total_lado3": valor_total_lado3,
                    "valor_no_lote": valor_faturado_planilha if valor_faturado_planilha is not None else valor_total_lado2,
                    "valor_faturado_planilha": valor_faturado_planilha,
                    "rateio_manual": [
                        {"cidade": parte["cidade"], "valor": Decimal(parte["valor"])}
                        for parte in (registro_lote.rateio_manual or {}).get(escola.inep, [])
                    ],
                    "valor_planilha_diverge_ixc": (
                        valor_faturado_planilha is not None and valor_faturado_planilha != valor_total_lado2
                    ),
                    # RN ampliada (bug real reportado pelo usuário,
                    # 2026-09-24): INEP rateado pode ter mais de 1 Nota
                    # Fiscal (`NotaFiscalMip`, 1 por fração/Cidade) —
                    # lista, não mais um único arquivo.
                    "notas_fiscais": registro_lote.notas_fiscais_da_escola(escola),
                }
            )
        # Pedido do usuário (2026-09-16): coluna "Valor Total do LOTE" na
        # tabela principal — soma o Valor Total (IXC) (no LOTE importado em
        # massa, o faturado na planilha — `valor_no_lote`) de todos os INEPs do
        # LOTE (mesmo valor que vai pra planilha de faturamento,
        # `gerar_planilha_faturamento_implantacao_lote`/H10), não o EACE.
        # Mesmo padrão de "Total geral" do grid `mip_inep.html` (RN-080):
        # ignora INEP sem total (None) na soma e marca com "*" quando
        # algum item ficou incompleto (sem Valor de serviço no catálogo).
        valor_total_lote = sum(
            (item["valor_no_lote"] for item in escolas_do_lote if item["valor_no_lote"] is not None),
            Decimal("0.00"),
        )
        valor_total_lote_incompleto = any(item["valor_total_lado2_incompleto"] for item in escolas_do_lote)

        if nf_filtro == "com":
            escolas_exibidas = [item for item in escolas_do_lote if item["notas_fiscais"]]
        elif nf_filtro == "sem":
            escolas_exibidas = [item for item in escolas_do_lote if not item["notas_fiscais"]]
        else:
            escolas_exibidas = escolas_do_lote
        if nf_filtro and not escolas_exibidas:
            # LOTE sem nenhum INEP batendo o filtro de NF some da lista
            # (nada pra exibir no drill-down) — mesmo critério do filtro
            # por INEP (`?inep=`) acima: reflete no resumo por Status e
            # no Valor total geral também, igual aos demais filtros desta
            # tela (Estado/Município/INEP/Status).
            continue

        linhas_lote_todos.append(
            {
                "lote": registro_lote,
                "escolas": escolas_exibidas,
                "valor_total_lote": valor_total_lote,
                # Valor "cru" (`str(Decimal)`, sem separador de milhar/
                # localização) pro JS somar via `parseFloat` — pedido do
                # usuário (2026-09-16): resumo abaixo da tabela soma só os
                # LOTEs marcados no checkbox (mesmo checkbox do "Baixar
                # planilhas (.zip)"); sem nenhum marcado, soma todos os
                # LOTEs do filtro atual.
                "valor_total_lote_str": str(valor_total_lote),
                "valor_total_lote_incompleto": valor_total_lote_incompleto,
                # "assunto_sugerido"/"corpo_sugerido" — e-mail do LOTE comentado (pedido do usuário, 2026-09-15).
            }
        )

    resumo_por_status = []
    for status_valor, status_label in Lote.STATUS_CHOICES:
        linhas_do_status = [linha for linha in linhas_lote_todos if linha["lote"].status == status_valor]
        resumo_por_status.append(
            {
                "status": status_valor,
                "label": status_label,
                "total_lotes": len(linhas_do_status),
                "valor_total": sum((linha["valor_total_lote"] for linha in linhas_do_status), Decimal("0.00")),
                "incompleto": any(linha["valor_total_lote_incompleto"] for linha in linhas_do_status),
            }
        )

    total_nf_financeiro = sum(1 for linha in linhas_lote_todos if linha["lote"].nf_financeiro_recebida_em)
    if nf_financeiro_filtro:
        linhas_lote_todos = [linha for linha in linhas_lote_todos if linha["lote"].nf_financeiro_recebida_em]
    linhas_lote_filtradas = (
        [linha for linha in linhas_lote_todos if linha["lote"].status == status_filtro]
        if status_filtro
        else linhas_lote_todos
    )
    paginator = Paginator(linhas_lote_filtradas, 25)
    page_obj = paginator.get_page(request.GET.get("page"))
    linhas_lote = page_obj.object_list
    # RN-XXX (a formalizar pelo Orquestrador; pedido do usuário, 2026-09-29):
    # estado do botão "Enviar ao portal EACE" de cada LOTE da página - 1
    # consulta para todos os últimos envios, NF comum calculada sobre o
    # prefetch acima (`escolas` + `notas_fiscais_mip`), sem N+1.
    estados_rpa_mip = estados_rpa_mip_dos_lotes([linha["lote"] for linha in linhas_lote])
    for linha in linhas_lote:
        linha["rpa_mip"] = estados_rpa_mip[linha["lote"].pk]

    # Pedido do usuário (2026-10-15): LOTE reprovado não entra em total de
    # faturamento - só aparece somado no próprio filtro "Reprovado".
    linhas_somadas = [
        linha for linha in linhas_lote_filtradas
        if status_filtro == Lote.REPROVADO or linha["lote"].status != Lote.REPROVADO
    ]
    valor_total_geral = sum((linha["valor_total_lote"] for linha in linhas_somadas), Decimal("0.00"))
    valor_total_geral_incompleto = any(linha["valor_total_lote_incompleto"] for linha in linhas_somadas)
    valor_total_todos_status = sum(
        (linha["valor_total_lote"] for linha in linhas_lote_todos if linha["lote"].status != Lote.REPROVADO),
        Decimal("0.00"),
    )

    return render(
        request,
        "escolas/mip_lote_inep.html",
        {
            "page_obj": page_obj,
            "status_filtro": status_filtro,
            "status_filtro_label": dict(Lote.STATUS_CHOICES).get(status_filtro, ""),
            "estado_filtro": estado_filtro,
            "municipio_filtro": municipio_filtro,
            "inep_filtro": inep_filtro,
            "nf_filtro": nf_filtro,
            "nf_financeiro_filtro": nf_financeiro_filtro,
            "total_nf_financeiro": total_nf_financeiro,
            "estados_disponiveis": estados_disponiveis,
            "municipios_disponiveis": municipios_disponiveis,
            "querystring_extra": querystring_extra,
            "resumo_por_status": resumo_por_status,
            "valor_total_geral": valor_total_geral,
            "valor_total_geral_incompleto": valor_total_geral_incompleto,
            "valor_total_todos_status": valor_total_todos_status,
            "linhas_lote": linhas_lote,
            # "remetente_lote": settings.DEFAULT_FROM_EMAIL,  # só usado pelo modal de e-mail comentado (pedido do usuário, 2026-09-15)
        },
    )


# Pedido do usuario (2026-09-15): envio de e-mail do LOTE comentado (nao
# sera usado por enquanto). View mantida comentada (nao apagada) para
# reativacao futura -- ver apps.escolas.services.enviar_email_lote.
# @login_required
# def mip_lote_enviar_email_view(request, pk):
    # """FEAT-045 (a formalizar pelo Orquestrador em business_rules.md;
    # pedido do usuário, 2026-09-14): recebe o envio do modal de composição
    # de e-mail do LOTE (`escolas/_modal_enviar_email_lote.html`, mesmo
    # padrão do modal do RI, `ri/_modal_enviar_email.html`). Delega o envio
    # e o registro no histórico de cada INEP para
    # `apps.escolas.services.enviar_email_lote`."""
    # lote = get_object_or_404(Lote, pk=pk)
    # next_url = request.POST.get("next") or ""
    # if not next_url.startswith("/"):
        # next_url = reverse("mip_lote_inep")

    # if request.method != "POST":
        # return redirect(next_url)

    # form = LoteEmailForm(request.POST, request.FILES)
    # if not form.is_valid():
        # for erros_campo in form.errors.values():
            # for erro in erros_campo:
                # messages.error(request, erro)
        # return redirect(next_url)

    # try:
        # enviar_email_lote(
            # lote,
            # para=form.cleaned_data["para"],
            # assunto=form.cleaned_data["assunto"],
            # mensagem=form.cleaned_data["mensagem"],
            # anexo_extra=form.cleaned_data.get("anexo_extra"),
            # usuario=request.user,
        # )
    # except (LoteMipError, PlanilhaFaturamentoImplantacaoError) as erro:
        # messages.error(request, str(erro))
        # return redirect(next_url)

    # messages.success(request, f"E-mail do {lote} enviado.")
    # return redirect(next_url)


@login_required
def mip_lote_baixar_planilha_view(request, pk):
    """FEAT-045 (a formalizar pelo Orquestrador em business_rules.md;
    pedido do usuário, 2026-09-14): baixa a mesma planilha de faturamento
    de implantação que seria anexada ao e-mail do LOTE (sem enviar nada) —
    mesmo padrão do botão "Baixar planilha" do RI
    (`apps.ri.views.ri_baixar_planilha_financeiro_view`), para o usuário
    conferir os dados antes de confirmar o envio.

    RN a formalizar (pedido do usuário, 2026-09-24): quando o LOTE tem
    algum INEP rateado (`planilhas_faturamento_implantacao_lote` devolve
    mais de 1 arquivo), o download vira um .zip com 1 arquivo por Cidade
    em vez do único .xlsx de sempre — mesmo padrão de nome/mensagem de
    erro do "Baixar planilhas (.zip)" de vários LOTEs
    (`mip_lote_baixar_planilhas_zip_view`, abaixo). Sem rateio, continua
    baixando o único .xlsx, exatamente como antes."""
    lote = get_object_or_404(Lote, pk=pk)
    next_url = request.GET.get("next") or ""
    if not next_url.startswith("/"):
        next_url = reverse("mip_lote_inep")

    try:
        planilhas = planilhas_faturamento_implantacao_lote(lote, data_envio=timezone.localdate())
    except PlanilhaFaturamentoImplantacaoError as erro:
        messages.error(request, str(erro))
        return redirect(next_url)

    if len(planilhas) == 1:
        nome_planilha, workbook = planilhas[0]
        planilha_stream = io.BytesIO()
        workbook.save(planilha_stream)

        resposta = HttpResponse(planilha_stream.getvalue(), content_type=MIME_PLANILHA_FATURAMENTO_IMPLANTACAO)
        # Nome do município pode ter acento — filename comum (fallback ASCII) +
        # filename* (RFC 5987/6266), mesmo padrão de
        # `apps.ri.views.ri_baixar_planilha_financeiro_view`.
        nome_ascii = nome_planilha.encode("ascii", "ignore").decode("ascii") or "faturamento.xlsx"
        resposta["Content-Disposition"] = (
            f'attachment; filename="{nome_ascii}"; filename*=UTF-8\'\'{quote(nome_planilha)}'
        )
        return resposta

    zip_stream = io.BytesIO()
    with zipfile.ZipFile(zip_stream, "w", zipfile.ZIP_DEFLATED) as arquivo_zip:
        for nome_planilha, workbook in planilhas:
            planilha_stream = io.BytesIO()
            workbook.save(planilha_stream)
            arquivo_zip.writestr(nome_planilha, planilha_stream.getvalue())

    resposta = HttpResponse(zip_stream.getvalue(), content_type="application/zip")
    nome_zip = f"faturamento_implantacao_{lote}_rateio.zip".replace(" ", "_")
    resposta["Content-Disposition"] = f'attachment; filename="{nome_zip}"'
    return resposta


@login_required
def mip_lote_baixar_planilhas_zip_view(request):
    """Pedido do usuário (2026-09-15): botão "Baixar planilhas (.zip)" da
    tela "Projeto > MIP (LOTE)" — o usuário marca vários LOTEs (1 checkbox
    por linha, fora de qualquer `<form>` da linha — usam o atributo HTML
    `form="form-baixar-planilhas-lotes"` pra submeter aqui, já que cada
    linha tem forms próprios de status/desfazer) e baixa, num único .zip,
    a planilha de faturamento de implantação de cada LOTE marcado — mesma
    `planilhas_faturamento_implantacao_lote` já usada pelo botão "Baixar
    planilha" individual (`mip_lote_baixar_planilha_view`) e pelo e-mail
    do LOTE (comentado). Se 1 LOTE marcado não tiver planilha gerável
    (ex.: sem nenhum INEP), aborta o .zip inteiro e mostra o erro —
    decisão do Dev (2026-09-15, reversível/baixo risco, CLAUDE.md §9):
    mais simples e claro do que devolver um .zip parcial sem avisar qual
    LOTE ficou de fora.

    RN a formalizar (pedido do usuário, 2026-09-24): LOTE com algum INEP
    rateado entra neste .zip com mais de 1 arquivo (1 por Cidade,
    `planilhas_faturamento_implantacao_lote`), em vez de só 1 — mesmo
    critério do "Baixar planilha" individual.

    Pedido do usuário (2026-10-13): com LOTE marcado, baixa só os marcados
    (pontual); sem nenhum marcado, baixa todos os LOTEs em "Em Andamento
    MIP"."""
    if request.method != "POST":
        return redirect("mip_lote_inep")

    lote_ids = [pk for pk in request.POST.getlist("lote_ids") if str(pk).isdigit()]
    if lote_ids:
        lotes = list(Lote.objects.filter(pk__in=lote_ids).order_by("pk"))
    else:
        lotes = list(Lote.objects.filter(status=Lote.EM_ANDAMENTO).order_by("pk"))
        if not lotes:
            messages.error(request, 'Nenhum LOTE em "Em Andamento MIP" para baixar.')
            return redirect("mip_lote_inep")

    zip_stream = io.BytesIO()
    with zipfile.ZipFile(zip_stream, "w", zipfile.ZIP_DEFLATED) as arquivo_zip:
        for lote in lotes:
            try:
                planilhas = planilhas_faturamento_implantacao_lote(lote, data_envio=timezone.localdate())
            except PlanilhaFaturamentoImplantacaoError as erro:
                messages.error(request, f"{lote}: {erro}")
                return redirect("mip_lote_inep")
            for nome_planilha, workbook in planilhas:
                planilha_stream = io.BytesIO()
                workbook.save(planilha_stream)
                arquivo_zip.writestr(nome_planilha, planilha_stream.getvalue())

    resposta = HttpResponse(zip_stream.getvalue(), content_type="application/zip")
    resposta["Content-Disposition"] = 'attachment; filename="faturamento_implantacao_lotes.zip"'
    return resposta


@login_required
def mip_lote_notas_fiscais_upload_view(request, pk):
    """Pedido do usuário (2026-09-17): depois que o financeiro gera as
    Notas Fiscais de todo o LOTE, ele devolve tudo junto num único .zip —
    esta view recebe esse arquivo e deixa disponível para download na
    tela "Projeto > MIP (LOTE)" (`lote.arquivo_notas_fiscais_zip.url`, sem
    view própria de download). No máximo 1 arquivo por LOTE — um novo
    upload substitui o anterior (`Lote.substituir_notas_fiscais_zip`), o
    mesmo botão serve tanto para o primeiro envio quanto para trocar o
    arquivo depois."""
    lote = get_object_or_404(Lote, pk=pk)
    next_url = request.POST.get("next") or ""
    if not next_url.startswith("/"):
        next_url = reverse("mip_lote_inep")

    if request.method != "POST":
        return redirect(next_url)

    form = LoteNotasFiscaisZipUploadForm(request.POST, request.FILES)
    if not form.is_valid():
        mensagens_erro = [erro for erros in form.errors.values() for erro in erros]
        messages.error(request, "Não foi possível enviar o arquivo: " + " ".join(mensagens_erro))
        return redirect(next_url)

    lote.substituir_notas_fiscais_zip(form.cleaned_data["arquivo"], request.user)
    messages.success(request, f"Notas Fiscais (.zip) de {lote} enviado com sucesso.")
    return redirect(next_url)


@login_required
def mip_lote_status_update_view(request, pk):
    """FEAT-046 (a formalizar pelo Orquestrador em business_rules.md;
    pedido do usuário, 2026-09-14): troca o Status do LOTE entre "Em
    Andamento", "Em Faturamento" e "Processo Concluído".

    Pedido do usuário (2026-09-15): o envio de e-mail do LOTE foi
    comentado (`apps.escolas.services.enviar_email_lote`) — o campo de
    troca de status deixou de depender dele (`Lote.status ==
    Lote.EMAIL_ENVIADO`) e passa a ficar disponível direto a partir de
    "Aguardando Encerramento LOTE"; só fica bloqueado quando o LOTE já
    chegou em "Processo Concluído" (fim do processo, sem volta por aqui).

    Aplica a mudança a TODOS os INEPs do LOTE de uma vez, tudo ou nada
    (`transaction.atomic`), só no Status (MIP) de cada um — pedido do
    usuário (2026-09-26): "Em Andamento" não reabre mais o RI (antes
    reabria, RN-092). Cada INEP ganha uma entrada no próprio histórico
    (pedido explícito do usuário: "Tudo isso deve ser enviado para os
    históricos dos INEPS")."""
    lote = get_object_or_404(Lote, pk=pk)
    next_url = request.POST.get("next") or ""
    if not next_url.startswith("/"):
        next_url = reverse("mip_lote_inep")

    if request.method != "POST":
        return redirect(next_url)

    novo_status = (request.POST.get("status") or "").strip()
    if novo_status not in (Lote.EM_ANDAMENTO, Lote.EM_FATURAMENTO, Lote.FATURAMENTO_CONCLUIDO):
        messages.error(request, "Status inválido.")
        return redirect(next_url)
    if lote.status == Lote.REPROVADO:
        messages.error(request, f'{lote} está reprovado — use "Desfazer reprovação".')
        return redirect(next_url)
    if lote.status == Lote.FATURAMENTO_CONCLUIDO and not request.user.is_administrador:
        # Pedido do usuário (2026-10-14): só o Administrador reabre um LOTE
        # em "Processo Concluído" - mesmo critério do Status (MIP) do INEP.
        messages.error(
            request,
            f'{lote} já está em "Processo Concluído" — só o Administrador pode trocar o status.',
        )
        return redirect(next_url)

    # Pedido do usuário (2026-09-26): "Em Andamento MIP" deixou de reabrir o
    # RI — os três status só trocam o Status (MIP) de cada INEP; o RI
    # continua em "Faturamento RI Concluído" (`refletir_status_mip_no_ri`).
    aplicar_status_lote_mip(lote, novo_status, request.user)
    messages.success(request, f'{lote} atualizado para "{lote.get_status_display()}".')

    return redirect(next_url)


def _next_url_lote(request):
    next_url = request.POST.get("next") or ""
    return next_url if next_url.startswith("/") else reverse("mip_lote_inep")


@login_required
@require_POST
def mip_lote_reprovar_view(request, pk):
    """Pedido do usuário (2026-10-15): "Reprovar" do LOTE em "Processo
    Concluído" que o cliente reprovou - só o Administrador, com motivo
    (`reprovar_lote_mip`)."""
    if not request.user.is_administrador:
        return HttpResponseForbidden("Somente Administrador pode reprovar um LOTE.")
    lote = get_object_or_404(Lote, pk=pk)
    try:
        reprovar_lote_mip(lote, request.POST.get("motivo"), request.user)
    except LoteMipError as erro:
        messages.error(request, str(erro))
    else:
        messages.success(request, f"{lote} reprovado. Os INEPs podem entrar num LOTE novo para refaturar.")
    return redirect(_next_url_lote(request))


@login_required
@require_POST
def mip_lote_desfazer_reprovacao_view(request, pk):
    """Volta o LOTE reprovado para "Processo Concluído" - só o
    Administrador (`desfazer_reprovacao_lote_mip`)."""
    if not request.user.is_administrador:
        return HttpResponseForbidden("Somente Administrador pode desfazer a reprovação de um LOTE.")
    lote = get_object_or_404(Lote, pk=pk)
    try:
        desfazer_reprovacao_lote_mip(lote, request.user)
    except LoteMipError as erro:
        messages.error(request, str(erro))
    else:
        messages.success(request, f'Reprovação de {lote} desfeita — voltou para "Processo Concluído".')
    return redirect(_next_url_lote(request))


@login_required
def mip_lote_status_em_massa_view(request):
    """Pedido do usuário (2026-09-30): troca o Status de vários LOTEs
    marcados de uma vez — mesmos checkboxes do "Baixar planilhas (.zip)"
    (botão com `formaction` apontando para cá). Regra em
    `apps.escolas.services.aplicar_status_lotes_mip_em_massa`."""
    next_url = request.POST.get("next") or ""
    if not next_url.startswith("/"):
        next_url = reverse("mip_lote_inep")
    if request.method != "POST":
        return redirect(next_url)

    novo_status = (request.POST.get("status") or "").strip()
    if novo_status not in (Lote.EM_ANDAMENTO, Lote.EM_FATURAMENTO, Lote.FATURAMENTO_CONCLUIDO):
        messages.error(request, "Escolha o novo status antes de alterar os LOTEs marcados.")
        return redirect(next_url)
    lote_ids = [pk for pk in request.POST.getlist("lote_ids") if pk.isdigit()]
    if not lote_ids:
        messages.error(request, "Selecione ao menos um LOTE para alterar o status.")
        return redirect(next_url)

    alterados, pulados = aplicar_status_lotes_mip_em_massa(lote_ids, novo_status, request.user)
    rotulo = dict(Lote.STATUS_CHOICES)[novo_status]
    if alterados:
        messages.success(request, f'{len(alterados)} LOTE(s) atualizado(s) para "{rotulo}".')
    if pulados:
        messages.error(
            request,
            f'{len(pulados)} LOTE(s) não foram alterados ("Processo Concluído" só o Administrador altera; '
            '"Reprovado" só pelo "Desfazer reprovação"): '
            + ", ".join(str(lote) for lote in pulados) + ".",
        )
    return redirect(next_url)


@login_required
def mip_retirar_grid_view(request):
    """Pedido do usuário (2026-09-30): botão "Retirar da lista" do grid do
    MIP — 1 INEP (ícone da linha) ou vários (caixas de seleção). Regra em
    `apps.escolas.services.retirar_do_grid_mip`; confirmação no navegador
    (`onsubmit="return confirm(...)"`)."""
    next_url = request.POST.get("next") or ""
    if not next_url.startswith("/"):
        next_url = reverse("mip_inep")
    if request.method != "POST":
        return redirect(next_url)

    retirados = retirar_do_grid_mip(request.POST.getlist("escola_ids"), request.user)
    if retirados:
        messages.success(request, f"{retirados} INEP(s) retirado(s) do grid do MIP.")
    else:
        messages.error(request, "Nenhum INEP selecionado para retirar do grid.")
    return redirect(next_url)


@login_required
def mip_pausar_view(request):
    """Pedido do usuário (2026-10-13): botão "Pausar"/"Retomar" do grid do
    MIP — INEP pausado continua na lista, mas fica fora da criação de LOTE.
    Regra em `apps.escolas.services.alternar_pausa_mip`."""
    next_url = request.POST.get("next") or ""
    if not next_url.startswith("/"):
        next_url = reverse("mip_inep")
    if request.method != "POST":
        return redirect(next_url)

    pausar = request.POST.get("acao") == "pausar"
    alterados = alternar_pausa_mip(request.POST.getlist("escola_ids"), pausar, request.user)
    if alterados:
        messages.success(request, f"{alterados} INEP(s) {'pausado(s)' if pausar else 'retomado(s)'} no MIP.")
    else:
        messages.error(request, "Nenhum INEP selecionado para pausar ou retomar.")
    return redirect(next_url)


@login_required
def mip_lote_desfazer_view(request, pk):
    """FEAT-049 (a formalizar pelo Orquestrador em business_rules.md;
    pedido do usuário, 2026-09-14): botão "Desfazer LOTE" da tela
    "Projeto > MIP (LOTE)" — confirmação simples (`onsubmit="return
    confirm(...)"`, mesmo padrão já usado nos botões de excluir do RI/MIP,
    ex.: `ri_item_ixc_delete`) antes de enviar o POST. Toda a regra
    (elegibilidade, troca de Status (MIP) de cada INEP, histórico e
    exclusão do `Lote`) fica em `apps.escolas.services.desfazer_lote_mip`
    — esta view só lê o POST, delega e converte erro de negócio em
    mensagem."""
    lote = get_object_or_404(Lote, pk=pk)
    next_url = request.POST.get("next") or ""
    if not next_url.startswith("/"):
        next_url = reverse("mip_lote_inep")

    if request.method != "POST":
        return redirect(next_url)

    identificacao_lote = str(lote)
    try:
        desfazer_lote_mip(lote, request.user)
    except LoteMipError as erro:
        messages.error(request, str(erro))
        return redirect(next_url)

    messages.success(
        request,
        f'{identificacao_lote} desfeito — os INEPs voltaram para "Aguardando Validação EACE" no MIP.',
    )
    return redirect(next_url)


def _registrar_log_campo_mip(ri, usuario, campo, valor_anterior, valor_novo):
    """Mesmo padrão de `apps.ri.views._registrar_log_campo` (RN-008) —
    duplicado aqui (função pequena, evita importar símbolo privado de
    outro app) para o log da troca de Status (MIP)."""
    RiHistorico.objects.create(
        ri=ri,
        tipo=RiHistorico.LOG_CAMPO,
        autor=usuario,
        campo=campo,
        valor_anterior=valor_anterior,
        valor_novo=valor_novo,
    )
    auditar(
        usuario,
        Auditoria.ALTERACAO_CAMPO,
        entidade="Ri",
        entidade_id=ri.pk,
        campo=campo,
        valor_anterior=valor_anterior,
        valor_novo=valor_novo,
    )


@login_required
def mip_detail_view(request, inep):
    """Tela aberta ao clicar em qualquer card do MIP — mesma estrutura de
    3 lados da tela do RI (`ri_detail`): Kit declarado (1º), IXC (2º) e
    Relatório EACE (3º, `EscolaItemRelatorioEaceMip`), mais o histórico de
    comunicação do RI atual daquele INEP logo abaixo. Reaproveita o
    histórico do RI (`RiHistorico`/`ri/_historico_panel.html`) em vez de
    um histórico próprio do MIP — o formulário de nova mensagem do painel
    posta direto para `ri_detail` (mesmo endpoint que o RI já usa), então
    as duas telas leem e escrevem o mesmo histórico daquele RI (decisão
    combinada com o usuário, 2026-09-07). Sem RI ainda para o INEP, não há
    onde gravar histórico — mostra só um aviso, sem o painel.

    RN-092 (2026-09-10; revista no mesmo dia): os 3 lados continuam só
    leitura aqui — igual a antes. A tela ganha um controle pra trocar o
    Status (MIP) entre os 3 valores; ao escolher "Em Andamento", o
    `Ri.status` muda de verdade para "andamento" e o lançamento/edição do
    Lado IXC passa a ficar liberado em Projeto > Equipamentos, com o
    mesmo formulário e acesso de sempre (RN-011/RN-052) — não duplicado
    aqui. RN-104 (2026-09-17): essa troca tira o INEP do grid principal
    do MIP (`mip_inep_view`, que só lista "Aguardando Validação EACE"),
    mas ele nunca sai do Grid de Equipamentos (`ri.views.grid_inep_view`,
    que continua mostrando toda Escola sempre) — a edição continua
    exclusiva do RI (RN-067).

    RN-092 (ampliação, 2026-09-10, mesmo dia): exceção pontual — com
    `Escola.status_mip == "Aguardando Validação EACE"`, a tela ganha um
    lançamento/exclusão próprio, só para os itens do catálogo "só valor
    de serviço" (RN-089 — LPU sem "Equipamentos (R$)"). Esses itens nunca
    são usados pelo RI (só pelo Valor de Serviço do MIP, RN-067/RN-076),
    então não faz sentido exigir mandar o INEP de volta pra "Em
    Andamento" (reabrindo o RI inteiro) só para incluir/remover um
    desses.

    RN ampliada (a formalizar pelo Orquestrador em business_rules.md;
    pedido do usuário, 2026-09-24): a exclusão deixou de ser restrita ao
    catálogo "só valor de serviço" — Administrador pode excluir qualquer
    Produto avulso do Lado IXC por aqui (`mip_item_ixc_delete_view`),
    nunca o KIT. O lançamento (adicionar item novo) continua restrito ao
    catálogo "só valor de serviço" de sempre, sem mudança.

    RN-095 (nova, a formalizar pelo Orquestrador em business_rules.md;
    pedido do usuário, 2026-09-12): com `Escola.status_mip ==
    "Aguardando Validação EACE"`, o card do Lado 3 ganha também os dados
    do Relatório EACE da própria RI (`_resolver_lado3_relatorio_eace_ri`)
    — mostrados acima dos dados do MIP de sempre, separados por uma linha
    horizontal (decidida pelo template), só para o usuário bater
    visualmente os 2 relatórios. Puramente de leitura — não grava nada,
    não muda o Sincronizador de nenhum dos 2 lados nem o valor exibido
    (RN-067 continua valendo). Fora desse status, o card continua
    idêntico a antes.
    """
    escola = get_object_or_404(Escola, inep=inep)
    ri = (
        Ri.objects.filter(escola=escola)
        .order_by("-criado_em")
        .prefetch_related("itens_eace", "itens_ixc", "itens_relatorio_eace")
        .first()
    )

    catalogo_kits = list(KitPadrao.objects.all())
    lado1_kit_declarado = _resolver_lado_kit_declarado(escola, ri, catalogo_kits)
    lado2_ixc = _resolver_lado_ixc(ri, escola.lote, catalogo_kits)
    lado3_relatorio_eace_mip = _resolver_lado3_relatorio_eace_mip(escola)
    # RN ampliada (bug real reportado pelo usuário, 2026-09-24): INEP
    # rateado pode ter mais de 1 Nota Fiscal (`NotaFiscalMip`, 1 por
    # fração/Cidade) — lista, não mais um único arquivo.
    notas_fiscais_mip = list(escola.notas_fiscais_mip.filter(lote_reprovado__isnull=True))
    # RN-095: dados da própria RI só para comparação visual (ver docstring
    # acima) — calculado só quando o template vai exibi-lo, para não
    # gastar consulta/CPU à toa nos outros 2 status do MIP.
    lado3_relatorio_eace_ri = (
        _resolver_lado3_relatorio_eace_ri(ri, escola.lote, catalogo_kits)
        if escola.status_mip == Escola.AGUARDANDO_VALIDACAO_EACE
        else []
    )
    divergencia_valor_servico = _comparar_valor_servico_ixc_relatorio_mip(ri, escola, escola.lote, catalogo_kits)
    lado2_nf_recebida_em = _resolver_lado2_nf_recebida_em(ri)
    # RN-097 (nova, a formalizar pelo Orquestrador em business_rules.md;
    # pedido do usuário, 2026-09-12): total de cada lado, mesma soma já
    # usada no grid (RN-076/RN-077, `_valor_total_itens`) — escondido do
    # Visualizador direto no template (RN-096).
    valor_total_lado1, valor_total_lado1_incompleto = _valor_total_itens(lado1_kit_declarado)
    valor_total_lado2, valor_total_lado2_incompleto = _valor_total_itens(lado2_ixc)
    valor_total_lado3, valor_total_lado3_incompleto = _valor_total_itens(lado3_relatorio_eace_mip)

    # FEAT-044/FEAT-046/RN-098 (a formalizar pelo Orquestrador em
    # business_rules.md; pedido do usuário, 2026-09-14): "Aguardando
    # Encerramento LOTE" e "Em Faturamento" nunca são escolhidos
    # manualmente aqui — são só o resultado automático de `criar_lote_mip`
    # (botão "Criar LOTE") e da troca de status do LOTE
    # (`mip_lote_status_update_view`, tela "Projeto > MIP (LOTE)"). Sem
    # essa exclusão, o usuário poderia colocar um INEP nesses status sem
    # ele pertencer a nenhum `Lote` de verdade. "Email em LOTE enviado"
    # (`EMAIL_LOTE_ENVIADO`) nem aparece mais em `STATUS_MIP_CHOICES` —
    # e-mail do LOTE comentado (pedido do usuário, 2026-09-15).
    status_mip_opcoes_editavel = [
        (valor, rotulo)
        for valor, rotulo in Escola.STATUS_MIP_CHOICES
        if valor not in (Escola.AGUARDANDO_ENCERRAMENTO_LOTE, Escola.EM_FATURAMENTO_LOTE, Escola.REPROVADO_MIP)
    ]

    somente_servico_editavel = escola.status_mip == Escola.AGUARDANDO_VALIDACAO_EACE
    produto_servico_formset = None
    if somente_servico_editavel and ri:
        produto_servico_formset = RiItemIxcProdutoFormSet(
            form_kwargs={"escola": escola, "somente_servico": True}, prefix="produto_servico_mip",
        )

    historico_form = None
    historico_page_obj = None
    if ri:
        historico_form = RiHistoricoForm()
        historico_paginator = Paginator(
            ri.historico.select_related("autor").prefetch_related(Prefetch("documentos", queryset=Documento.todos.all())),
            HISTORICO_ITENS_POR_PAGINA,
        )
        historico_page_obj = historico_paginator.get_page(request.GET.get("historico_page"))

    return render(
        request,
        "escolas/mip_detail.html",
        {
            "escola": escola,
            "ri": ri,
            "lado1_kit_declarado": lado1_kit_declarado,
            "lado2_ixc": lado2_ixc,
            "lado3_relatorio_eace_mip": lado3_relatorio_eace_mip,
            "lado3_relatorio_eace_ri": lado3_relatorio_eace_ri,
            "notas_fiscais_mip": notas_fiscais_mip,
            "valor_total_lado1": valor_total_lado1,
            "valor_total_lado1_incompleto": valor_total_lado1_incompleto,
            "valor_total_lado2": valor_total_lado2,
            "valor_total_lado2_incompleto": valor_total_lado2_incompleto,
            "valor_total_lado3": valor_total_lado3,
            "valor_total_lado3_incompleto": valor_total_lado3_incompleto,
            "divergencia_valor_servico": divergencia_valor_servico,
            "lado2_nf_recebida_em": lado2_nf_recebida_em,
            "historico_form": historico_form,
            "historico": historico_page_obj,
            "status_mip_opcoes": status_mip_opcoes_editavel,
            "lote_do_inep": escola.lotes.order_by("-criado_em").first(),
            "somente_servico_editavel": somente_servico_editavel,
            "produto_servico_formset": produto_servico_formset,
            # FEAT-060: complementares do INEP, com a prévia da soma ao Lado 2.
            "complementares_lado2": complementares_do_mip(
                escola, ri, escola.lote, catalogo_kits, valor_total_lado3 if not valor_total_lado3_incompleto else None,
            ),
            "pode_somar_complementar": pode_somar_lado2(request.user),
            **_contexto_cancelar_faturamento_mip(escola, ri, request.user),
        },
    )


def _contexto_cancelar_faturamento_mip(escola, ri, user):
    """Botão "Cancelar faturamento" da tela do MIP (pedido do usuário, 2026-11-18): só o Administrador, só com o
    INEP no MIP; bloqueado (LOTE, robô rodando, complementar) aparece desabilitado com o motivo."""
    if not user.is_administrador or not escola.status_mip or ri is None:
        return {"pode_cancelar_faturamento_mip": False}
    return {
        "pode_cancelar_faturamento_mip": True,
        "bloqueio_cancelar_faturamento_mip": motivo_bloqueio_cancelamento_faturamento_mip(ri),
    }


@login_required
@require_POST
def mip_cancelar_faturamento_view(request, inep):
    """NF já gerada que o cliente cancelou (pedido do usuário, 2026-11-18): com o motivo, o faturamento do RI
    deixa de valer (fica só no histórico), o INEP sai do MIP e o RI volta para "Implantação EACE" para refazer o
    processo (`apps.ri.cancelamento_eace.cancelar_faturamento_mip`). Só o Administrador."""
    if not request.user.is_administrador:
        return HttpResponseForbidden("Somente Administrador pode cancelar o faturamento.")
    escola = get_object_or_404(Escola, inep=inep)
    ri = Ri.objects.filter(escola=escola).order_by("-criado_em").first()
    if ri is None:
        messages.error(request, "Este INEP não tem RI.")
        return redirect("mip_detail", inep=inep)
    try:
        cancelar_faturamento_mip(ri, request.POST.get("motivo"), request.user, request.META.get("REMOTE_ADDR"))
    except CancelamentoEaceError as erro:
        messages.error(request, str(erro))
        return redirect("mip_detail", inep=inep)
    messages.success(
        request,
        f'Faturamento do INEP {inep} cancelado: o RI voltou para "Implantação EACE" e o INEP saiu do MIP. As NFs, '
        "o e-mail e os logs do RPA ficaram só no histórico, e o financeiro é avisado pela integração.",
    )
    return redirect("ri_detail", inep=inep)


@login_required
def mip_status_update_view(request, inep):
    """RN-092 (revista em 2026-09-26, pedido do usuário): troca o Status
    (MIP). Nenhum status reabre mais o RI — ele fica em "Faturamento RI
    Concluído" (`refletir_status_mip_no_ri`), inclusive com "Em
    Andamento MIP" (antes voltava o RI para "Em Andamento").

    FEAT-044/FEAT-046/RN-098 (a formalizar pelo Orquestrador em
    business_rules.md; 2026-09-14): "Aguardando Encerramento LOTE" e "Em
    Faturamento" nunca são aceitos aqui — o `<select>` já não oferece
    essas opções (`mip_detail_view`), mas o bloqueio abaixo é o reforço de
    sempre contra POST montado à mão (mesmo critério do
    `HttpResponseForbidden` usado em outras views deste módulo). Só
    `criar_lote_mip`/`mip_lote_status_update_view` gravam esses status."""
    escola = get_object_or_404(Escola, inep=inep)
    if request.method != "POST":
        return redirect("mip_detail", inep=inep)

    novo_status = (request.POST.get("status_mip") or "").strip()
    if (
        novo_status not in dict(Escola.STATUS_MIP_CHOICES)
        or novo_status in (Escola.AGUARDANDO_ENCERRAMENTO_LOTE, Escola.EM_FATURAMENTO_LOTE, Escola.REPROVADO_MIP)
    ):
        messages.error(request, "Status inválido.")
        return redirect("mip_detail", inep=inep)
    if novo_status == escola.status_mip:
        return redirect("mip_detail", inep=inep)
    # LOTE reprovado não prende o INEP (pedido do usuário, 2026-10-15).
    lote = escola.lotes.exclude(status=Lote.REPROVADO).order_by("-criado_em").first()
    if lote:
        # Pedido do usuário (2026-10-14): INEP em LOTE só muda de status
        # pelo LOTE (`mip_lote_status_update_view`), que leva todos os
        # INEPs junto - trocar só o INEP deixava o LOTE com outro status.
        messages.error(request, f"O INEP está no {lote} — altere o status pela tela MIP (LOTE).")
        return redirect("mip_detail", inep=inep)
    if escola.status_mip == Escola.FATURAMENTO_CONCLUIDO and not request.user.is_administrador:
        # Pedido do usuário (2026-09-25): com "Processo Concluído", só o
        # Administrador volta a mexer no INEP/RI.
        messages.error(request, 'Só o Administrador pode alterar o status a partir de "Processo Concluído".')
        return redirect("mip_detail", inep=inep)

    status_anterior = escola.get_status_mip_display()
    escola.status_mip = novo_status
    escola.save(update_fields=["status_mip"])
    ri_atual = Ri.objects.filter(escola=escola).order_by("-criado_em").first()
    if ri_atual:
        _registrar_log_campo_mip(
            ri_atual, request.user, "Status (MIP)", status_anterior, escola.get_status_mip_display(),
        )
        refletir_status_mip_no_ri(escola, ri_atual, request.user)
    messages.success(request, "Status (MIP) atualizado.")
    return redirect("mip_detail", inep=inep)


@login_required
def mip_item_ixc_somente_servico_salvar_view(request, inep):
    """RN-092 (ampliação, 2026-09-10): lançamento de equipamento "só valor
    de serviço" (RN-089 — catálogo LPU sem "Equipamentos (R$)") direto no
    MIP, só com `Escola.status_mip == "Aguardando Validação EACE"`. Nunca
    o KIT nem um Produto normal — só esse catálogo restrito (a própria
    queryset do formset já filtra, `RiItemIxcProdutoForm`)."""
    escola = get_object_or_404(Escola, inep=inep)
    if escola.status_mip != Escola.AGUARDANDO_VALIDACAO_EACE:
        messages.error(
            request,
            'Só é possível lançar equipamento (valor de serviço) com o Status (MIP) em '
            '"Aguardando Validação EACE".',
        )
        return redirect("mip_detail", inep=inep)
    ri = Ri.objects.filter(escola=escola).order_by("-criado_em").first()
    if not ri:
        messages.error(request, "Este INEP ainda não tem RI.")
        return redirect("mip_detail", inep=inep)
    if request.method != "POST":
        return redirect("mip_detail", inep=inep)

    formset = RiItemIxcProdutoFormSet(
        request.POST, form_kwargs={"escola": escola, "somente_servico": True}, prefix="produto_servico_mip",
    )
    if not formset.is_valid():
        messages.error(request, "Não foi possível salvar: verifique os itens selecionados.")
        return redirect("mip_detail", inep=inep)

    linhas_preenchidas = [dados for dados in formset.cleaned_data if dados and dados.get("produto")]
    for dados in linhas_preenchidas:
        produto = dados["produto"]
        item = RiItemIxc.objects.create(
            ri=ri, descricao_item=produto.descricao_curta or produto.descricao,
            quantidade=dados["quantidade"], valor_unitario=Decimal("0"),
        )
        _registrar_log_campo_mip(
            ri, request.user, "Equipamento (valor de serviço, via MIP)", "",
            f"{item.descricao_item} — {item.quantidade} un.",
        )
    if linhas_preenchidas:
        sincronizar_divergencia_kit_relatorio(ri)
        messages.success(request, "Equipamento lançado.")
    return redirect("mip_detail", inep=inep)


@login_required
def mip_item_ixc_delete_view(request, item_pk):
    """RN-092 (ampliação, 2026-09-10) ampliada (RN a formalizar pelo
    Orquestrador em business_rules.md; pedido do usuário, 2026-09-24):
    exclusão de item do Lado IXC (2º) direto pelo MIP — antes restrita ao
    catálogo "só valor de serviço" (RN-089), agora vale para qualquer
    Produto avulso lançado no Lado IXC (Nobreak, Access Point adicional,
    Switch etc.), nunca o KIT (`item.eh_kit`) — ele sustenta outras regras
    (RN-015 "só 1 KIT por INEP", divergência, sincronização do RI) e
    precisaria de um fluxo próprio para ser removido com segurança. Só
    Administrador (RN-004), só com `Escola.status_mip == "Aguardando
    Validação EACE"` (mesmos critérios de sempre desta tela). Toda
    exclusão grava no histórico do RI (`_registrar_log_campo_mip`, RN-008)
    — pedido explícito do usuário: "sempre colocando a alteração no
    histórico"."""
    item = get_object_or_404(RiItemIxc, pk=item_pk)
    ri = item.ri
    escola = ri.escola
    inep = escola.inep
    if escola.status_mip != Escola.AGUARDANDO_VALIDACAO_EACE:
        messages.error(
            request,
            'Só é possível excluir item do Lado IXC com o Status (MIP) em '
            '"Aguardando Validação EACE".',
        )
        return redirect("mip_detail", inep=inep)
    if item.eh_kit:
        return HttpResponseForbidden("O KIT não pode ser excluído por aqui.")
    if not request.user.is_administrador:
        return HttpResponseForbidden("Somente Administrador pode excluir itens.")
    if request.method == "POST":
        resumo = f"{item.descricao_item} — {item.quantidade} un."
        item.delete()
        _registrar_log_campo_mip(
            ri, request.user, "Equipamento (Lado IXC, via MIP) excluído", resumo, "Excluído",
        )
        sincronizar_divergencia_kit_relatorio(ri)
        messages.success(request, "Item excluído.")
    return redirect("mip_detail", inep=inep)


@login_required
@require_POST
def mip_complementar_somar_lado2_view(request, inep, pk):
    """FEAT-060: soma o faturamento complementar ao Lado 2 (IXC) do INEP."""
    return _somar_ou_desfazer_complementar(request, inep, pk, desfazer=False)


@login_required
@require_POST
def mip_complementar_desfazer_soma_lado2_view(request, inep, pk):
    """FEAT-060: desfaz a soma do complementar ao Lado 2 (IXC)."""
    return _somar_ou_desfazer_complementar(request, inep, pk, desfazer=True)


def _somar_ou_desfazer_complementar(request, inep, pk, desfazer):
    if not pode_somar_lado2(request.user):
        return HttpResponseForbidden("O perfil Visualizador é só leitura.")
    complementar = get_object_or_404(FaturamentoComplementar, pk=pk, ri__escola__inep=inep)
    try:
        if desfazer:
            desfazer_soma_lado2(complementar, request.user)
            messages.success(request, f"Soma do complementar {complementar.rotulo} desfeita: o Lado 2 voltou ao que era.")
        else:
            somar_ao_lado2(complementar, request.user)
            messages.success(request, f"Complementar {complementar.rotulo} somado ao Lado 2.")
    except SomaComplementarError as erro:
        messages.error(request, str(erro))
    return redirect("mip_detail", inep=inep)


@login_required
def relatorio_eace_mip_view(request):
    """FEAT-034/FEAT-035: tela "Administrador > Relatório EACE (MIP)" —
    upload da planilha de origem do Lado 3 (Relatório EACE) do MIP.
    Mesmo padrão de arquivo único da Planilha EACE do RI (`apps.ri.views.
    planilha_eace_view`), em tela própria para não misturar com a
    planilha do RI. Ação restrita a Administrador, mesmo critério das
    demais ações administrativas (RN-004).

    RN-090 (2026-09-09; revoga a edição de período trazida pela
    RN-069/RN-073): usuário pediu para tirar as datas (Data inicial/Data
    final) da tela de importar/sincronizar — a tela volta a ser só o
    upload do arquivo. `PlanilhaRelatorioEaceMip.data_inicial/data_final`
    continuam existindo no modelo (o card "No período" do Grid do MIP
    ainda os lê, mantido como está por pedido do usuário), só que a partir
    de agora nenhuma tela os preenche."""
    if not request.user.is_administrador:
        return HttpResponseForbidden("Somente Administrador pode acessar esta tela.")

    planilha_ativa = PlanilhaRelatorioEaceMip.ativa()

    if request.method == "POST":
        upload_form = PlanilhaRelatorioEaceMipUploadForm(request.POST, request.FILES)
        if upload_form.is_valid():
            PlanilhaRelatorioEaceMip.substituir(upload_form.cleaned_data["arquivo"], request.user)
            # Pedido do usuário (2026-10-13): planilha nova já atualiza o
            # grid do MIP no upload. Com INEP de Lado 3 já preenchido, a
            # sincronização espera a escolha Sobrepor/Só os vazios na tela.
            if escolas_com_lado3_preenchido_no_arquivo_ativo():
                messages.warning(
                    request,
                    "Relatório EACE (MIP) importado. Escolha abaixo se sobrepõe os dados já lançados "
                    "para concluir a sincronização e atualizar o grid do MIP.",
                )
                return redirect("relatorio_eace_mip")
            try:
                resultado = sincronizar_relatorio_eace_mip_de_todas_as_escolas(usuario=request.user)
            except RelatorioEaceMipSincronizacaoError as erro:
                messages.error(request, str(erro))
                return redirect("relatorio_eace_mip")
            messages.success(
                request,
                "Relatório EACE (MIP) importado e sincronizado: "
                f"{resultado['escolas_atualizadas']} INEP(s) atualizado(s). Grid do MIP atualizado.",
            )
            return redirect("relatorio_eace_mip")
        mensagens_erro = [erro for erros in upload_form.errors.values() for erro in erros]
        messages.error(request, "Não foi possível importar: " + " ".join(mensagens_erro))
    else:
        upload_form = PlanilhaRelatorioEaceMipUploadForm()

    # Pedido do usuário (2026-09-16): quando o arquivo ativo tem INEP com
    # o Lado 3 já preenchido, o botão "Sincronizar todos os INEPs"
    # pergunta se é pra sobrepor esses dados — calculado aqui (e não só
    # na hora de sincronizar de verdade) pra tela já nascer sabendo se
    # mostra a pergunta ou o botão direto de sempre.
    total_escolas_com_lado3_preenchido = (
        escolas_com_lado3_preenchido_no_arquivo_ativo() if planilha_ativa else 0
    )

    return render(request, "escolas/relatorio_eace_mip.html", {
        "form": upload_form,
        "planilha_ativa": planilha_ativa,
        "total_escolas_com_lado3_preenchido": total_escolas_com_lado3_preenchido,
        "notas_fiscais_ativa": NotasFiscaisMip.ativa(),
        # `prefix` obrigatório aqui (correção 2026-09-24 — bug real
        # reportado pelo usuário: nome do arquivo escolhido no card "Notas
        # Fiscais" aparecia no card da planilha EACE acima): os 2 forms
        # desta tela têm um campo "arquivo" cada — sem prefixo, os 2
        # gerariam o mesmo `id="id_arquivo"`/`name="arquivo"` na mesma
        # página, e o navegador resolve `<label for="id_arquivo">`/
        # `getElementById` sempre para o 1º elemento (o da planilha),
        # nunca para o do .zip.
        "notas_fiscais_form": NotasFiscaisMipUploadForm(prefix="notas_fiscais"),
    })


@login_required
def relatorio_eace_mip_sincronizar_todas_view(request):
    """Botão "Sincronizar todos os INEPs" do card "Arquivo ativo" —
    usuário pediu "as mesmas regras de sincronização do RI": aplica
    `sincronizar_relatorio_eace_mip_de_todas_as_escolas` (RN-070) ao
    arquivo ativo (RN-069), lançando os itens do Lado 3 do MIP por
    Escola. Ação restrita a Administrador, mesmo critério da tela
    (RN-004).

    Pedido do usuário (2026-09-16): quando existe INEP do arquivo com o
    Lado 3 já preenchido, o template mostra 2 botões em vez de 1 —
    "Sobrepor" (`sobrepor=1`) e "Somente cadastrar os vazios"
    (`sobrepor=0`) — o valor clicado vem neste campo do POST. Sem
    conflito nenhum no arquivo, o template manda só o botão de sempre,
    já com `sobrepor=1` (comportamento idêntico ao de antes desta
    mudança). Repassa `request.user` ao service — cada item alterado
    grava o antes/depois e o autor no histórico do RI (RN-068)."""
    if not request.user.is_administrador:
        return HttpResponseForbidden("Somente Administrador pode acessar esta tela.")
    if request.method != "POST":
        return redirect("relatorio_eace_mip")

    sobrepor = (request.POST.get("sobrepor") or "1") == "1"
    try:
        resultado = sincronizar_relatorio_eace_mip_de_todas_as_escolas(sobrepor=sobrepor, usuario=request.user)
    except RelatorioEaceMipSincronizacaoError as erro:
        messages.error(request, str(erro))
        return redirect("relatorio_eace_mip")

    mensagem = f"Sincronização em lote: {resultado['escolas_atualizadas']} INEP(s) atualizado(s)."
    if resultado["escolas_puladas_ja_preenchidas"]:
        mensagem += (
            f" {resultado['escolas_puladas_ja_preenchidas']} INEP(s) que já tinham dado no Lado 3 "
            "foram mantidos sem alteração."
        )
    if resultado["escolas_protegidas_mip_concluido"]:
        mensagem += (
            f" {resultado['escolas_protegidas_mip_concluido']} INEP(s) com o MIP em \"Processo Concluído\" "
            "não tiveram o Lado 3 alterado."
        )
    messages.success(request, mensagem)
    return redirect("relatorio_eace_mip")


@login_required
def relatorio_eace_mip_notas_fiscais_upload_view(request):
    """RN-XXX (a formalizar pelo Orquestrador em business_rules.md; pedido
    do usuário, 2026-09-24): upload avulso do .zip de Notas Fiscais do
    processo de faturamento do MIP, na tela "Administrador > Relatório
    EACE (MIP)" — 1 arquivo por vez, substituível (`NotasFiscaisMip.
    substituir`). Sem relação com o .zip de Notas Fiscais por LOTE
    (`Lote.arquivo_notas_fiscais_zip`/`mip_lote_notas_fiscais_upload_view`,
    tela "Projeto > MIP (LOTE)") — aquele continua servindo só para
    anexar/baixar o retorno de UM LOTE específico; este só guarda o
    arquivo e informa a quantidade de Notas Fiscais (.pdf) lidas dele
    (`NotasFiscaisMipUploadForm.clean_arquivo`, via `apps.escolas.
    services.contar_notas_fiscais_zip`), sem abrir nenhum PDF. Ação
    restrita a Administrador, mesmo critério das demais ações desta tela
    (RN-004)."""
    if not request.user.is_administrador:
        return HttpResponseForbidden("Somente Administrador pode acessar esta tela.")
    if request.method != "POST":
        return redirect("relatorio_eace_mip")

    form = NotasFiscaisMipUploadForm(request.POST, request.FILES, prefix="notas_fiscais")
    if not form.is_valid():
        mensagens_erro = [erro for erros in form.errors.values() for erro in erros]
        messages.error(request, "Não foi possível enviar o arquivo: " + " ".join(mensagens_erro))
        return redirect("relatorio_eace_mip")

    quantidade_notas_fiscais = form.cleaned_data["quantidade_notas_fiscais"]
    NotasFiscaisMip.substituir(form.cleaned_data["arquivo"], quantidade_notas_fiscais, request.user)
    messages.success(
        request,
        f"Notas Fiscais (.zip) enviado com sucesso — "
        f"{quantidade_notas_fiscais} nota(s) fiscal(is) lida(s) do arquivo.",
    )
    return redirect("relatorio_eace_mip")


@login_required
def relatorio_eace_mip_notas_fiscais_sincronizar_view(request):
    """Botão "Sincronizar Notas Fiscais dos INEPs" (RN-XXX, a formalizar
    pelo Orquestrador em business_rules.md; pedido do usuário,
    2026-09-24), card "Notas Fiscais (.zip/.rar)" da tela "Administrador
    > Relatório EACE (MIP)" — delega toda a regra (abrir o .zip/.rar
    ativo, casar cada PDF pelo "CÓDIGO INEPS", gravar em cada `Escola` de
    um `Lote` "Em Andamento") para `apps.escolas.services.
    sincronizar_notas_fiscais_mip_lote_em_andamento`; esta view só lê o
    POST, delega e converte erro de negócio em mensagem — mesmo padrão de
    `relatorio_eace_mip_sincronizar_todas_view` (Lado 3, xlsx), agora para
    as Notas Fiscais. Ação restrita a Administrador, mesmo critério das
    demais ações desta tela (RN-004)."""
    if not request.user.is_administrador:
        return HttpResponseForbidden("Somente Administrador pode acessar esta tela.")
    if request.method != "POST":
        return redirect("relatorio_eace_mip")

    try:
        resultado = sincronizar_notas_fiscais_mip_lote_em_andamento()
    except RelatorioEaceMipSincronizacaoError as erro:
        messages.error(request, str(erro))
        return redirect("relatorio_eace_mip")

    mensagem = (
        f"Sincronização de Notas Fiscais: {resultado['total_sincronizadas']} de "
        f"{resultado['total_escolas_em_andamento']} INEP(s) em \"Em Andamento\" receberam Nota Fiscal."
    )
    if resultado["total_sincronizadas"] < resultado["total_escolas_em_andamento"]:
        mensagem += " Os demais não têm Nota Fiscal correspondente no arquivo ativo."
    if resultado["total_pdfs_sem_inep_reconhecido"]:
        mensagem += (
            f" {resultado['total_pdfs_sem_inep_reconhecido']} Nota(s) Fiscal(is) do arquivo não tinham "
            '"CÓDIGO INEPS" reconhecível e foram ignoradas.'
        )
    messages.success(request, mensagem)
    return redirect("relatorio_eace_mip")


def _resolver_lado_kit_declarado(escola, ri, catalogo):
    """1º lado (Kit declarado EACE) — mesmos itens do RI (`RiItemEace`)
    quando já lançados; sem lançamento ainda, cai na mesma referência
    calculada ao vivo que o Grid de Equipamentos já usa (RN-010), a
    partir de `Escola.kit_inicial`. Este lado é sempre o Kit fechado (não
    existe produto avulso aqui, RN-010) — por isso cruza com o catálogo
    pelo número de Access Points, igual ao Lado IXC quando é o KIT
    Instalado (`eh_kit=True`)."""
    itens = list(ri.itens_eace.all()) if ri else []
    if itens:
        return [
            {
                "descricao": item.descricao_item,
                "quantidade": item.quantidade,
                "valor_servico": _valor_servico(item.descricao_item, True, escola.lote, catalogo),
            }
            for item in itens
        ]
    kit_resolvido = KitPadrao.resolver_kit_declarado(escola.kit_inicial, lote=escola.lote, catalogo=catalogo)
    if not kit_resolvido:
        return []
    return [
        {
            "descricao": kit_resolvido.descricao_curta or kit_resolvido.descricao,
            "quantidade": 1,
            "valor_servico": kit_resolvido.valor_servico,
            "referencia": True,
        }
    ]


def _resolver_lado2_nf_recebida_em(ri):
    """Data do recebimento do e-mail do financeiro com a Nota Fiscal (PDF +
    XML, RF-08) mais recente do RI atual — pedido do usuário para aparecer
    junto do Lado 2 (IXC) do MIP. `Documento.recebido_em` é gravado no
    instante em que cada arquivo daquela resposta é salvo (`apps.ri.
    services._salvar_documento`); um RI com mais de uma Nota Fiscal usa só
    a mais recente (decisão combinada com o usuário, 2026-09-07) — não uma
    lista por Nota Fiscal."""
    if not ri:
        return None
    return (
        Documento.objects.filter(ri=ri, recebido_em__isnull=False)
        .order_by("-recebido_em")
        .values_list("recebido_em", flat=True)
        .first()
    )


def _comparar_valor_servico_ixc_relatorio_mip(ri, escola, lote, catalogo):
    """RN-071 (a criar): confronto de **Valor de serviço** entre o Lado
    IXC (2º, `RiItemIxc` do RI atual) e o Lado Relatório EACE do MIP
    (3º, `EscolaItemRelatorioEaceMip`) — usuário pediu explicitamente
    "as mesmas regras" do confronto formal do RI (RN-003,
    `apps.ri.services.comparar_kit_e_produtos_ixc_relatorio`): KIT
    comparado isolado (no máximo 1 de cada lado), Produtos comparados
    como conjunto por Descrição. Diferença pedida: compara Valor de
    serviço — nunca Quantidade nem Valor de equipamento (RN-067) — já
    que os dois lados resolvem o mesmo valor a partir do catálogo
    `KitPadrao`; uma diferença aqui normalmente indica que o catálogo
    mudou depois da última sincronização do Lado 3 (RN-070). Sem os
    dois lados terem algum item, não há divergência (mesmo critério da
    RN-003, ajuste de 2026-09-02)."""
    itens_ixc = list(ri.itens_ixc.all()) if ri else []
    itens_mip = list(escola.itens_relatorio_eace_mip.all())
    if not itens_ixc or not itens_mip:
        return {
            "diverge": False,
            "kit_diverge": False,
            "produtos_divergentes": {},
            "itens_ixc_divergentes_pks": set(),
            "itens_mip_divergentes_pks": set(),
        }

    kit_ixc = next((item for item in itens_ixc if item.eh_kit), None)
    kit_mip = next((item for item in itens_mip if item.eh_kit), None)
    valor_kit_ixc = _valor_servico(kit_ixc.descricao_item, True, lote, catalogo) if kit_ixc else None
    valor_kit_mip = kit_mip.valor_servico if kit_mip else None
    kit_diverge = (kit_ixc is None) != (kit_mip is None) or bool(
        kit_ixc and kit_mip and valor_kit_ixc != valor_kit_mip
    )

    produtos_ixc = {
        item.descricao_item: _valor_servico(item.descricao_item, False, lote, catalogo)
        for item in itens_ixc if not item.eh_kit
    }
    produtos_mip = {item.descricao_item: item.valor_servico for item in itens_mip if not item.eh_kit}
    produtos_divergentes = {
        descricao: (produtos_ixc.get(descricao), produtos_mip.get(descricao))
        for descricao in set(produtos_ixc) | set(produtos_mip)
        if produtos_ixc.get(descricao) != produtos_mip.get(descricao)
    }

    itens_ixc_divergentes_pks = {
        item.pk
        for item in itens_ixc
        if (item.eh_kit and kit_diverge) or (not item.eh_kit and item.descricao_item in produtos_divergentes)
    }
    # Mesmo critério acima, mas para os itens do Lado 3 (Relatório EACE
    # do MIP) — usuário pediu para destacar em vermelho também o nome do
    # produto divergente desse lado, não só do Lado IXC.
    itens_mip_divergentes_pks = {
        item.pk
        for item in itens_mip
        if (item.eh_kit and kit_diverge) or (not item.eh_kit and item.descricao_item in produtos_divergentes)
    }

    return {
        "diverge": kit_diverge or bool(produtos_divergentes),
        "kit_diverge": kit_diverge,
        "produtos_divergentes": produtos_divergentes,
        "itens_ixc_divergentes_pks": itens_ixc_divergentes_pks,
        "itens_mip_divergentes_pks": itens_mip_divergentes_pks,
    }


def _parse_data_filtro(valor):
    """RN-075 (a criar): parser tolerante do `?data_inicial=`/`?data_final=`
    do filtro por data de entrada em "Aguardando validação EACE" —
    formato "dd/mm/aaaa", mesmo padrão usado no resto do sistema. Campo
    de texto com máscara (`data-mascara-data`, template), não `<input
    type="date">` nativo — usuário pediu pra tirar o placeholder "mm/dd/
    yyyy" desse widget, que segue o idioma/formato do navegador do
    usuário em vez do da página. Valor ausente ou mal formado vira `None`
    (filtro simplesmente não aplicado), nunca erro 500."""
    valor = (valor or "").strip()
    if not valor:
        return None
    try:
        return datetime.datetime.strptime(valor, "%d/%m/%Y").date()
    except ValueError:
        return None
