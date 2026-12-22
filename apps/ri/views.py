import logging
from datetime import date, timedelta
from decimal import Decimal
from urllib.parse import quote, urlencode

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.files.base import ContentFile
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Case, IntegerField, Prefetch, Q, Value, When
from django.db.models.functions import Coalesce
from django.http import FileResponse, Http404, HttpResponse, HttpResponseBadRequest, HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from apps.auditoria.models import Auditoria
from apps.auditoria.services import registrar as auditar
from apps.core.email_tracking import (
    assunto_contem_codigo,
    montar_assunto_com_codigo,
    montar_codigo_rastreio,
    montar_codigo_rastreio_complementar,
)
from apps.core.models import TravaFilaRpaEace
from apps.escolas.models import Escola, LogRpaEaceMip
from apps.escolas.rpa_mip_lote import logs_mip_para_fila

from .forms import (
    PlanilhaEaceUploadForm,
    RelatorioFaturamentoEaceMateriaisForm,
    RelatorioFaturamentoEaceMateriaisNovoForm,
    RiDataAtivacaoForm,
    RiEmailFinanceiroForm,
    RiHistoricoForm,
    RiItemIxcForm,
    RiItemIxcKitForm,
    RiItemIxcProdutoFormSet,
    RiItemRelatorioEaceForm,
    RiItemRelatorioEaceKitForm,
    RiItemRelatorioEaceProdutoFormSet,
)
from .cancelamento_eace import CancelamentoEaceError, cancelar_pela_eace, motivo_bloqueio_cancelamento
from .envio_financeiro import enviar_ao_financeiro, texto_canal
from .models import (
    Documento,
    EmailFinanceiroLog,
    EnvioFinanceiro,
    FaturamentoComplementar,
    KitPadrao,
    LogRpaEace,
    PlanilhaEace,
    Ri,
    RiHistorico,
    RiItemIxc,
    RiItemRelatorioEace,
)
from .services import (
    # Faturamento complementar (v1.6.0).
    FaturamentoComplementarError,
    catalogo_faturamento_complementar,
    gerar_planilha_faturamento_complementar,
    montar_corpo_email_complementar,
    montar_itens_faturamento_complementar,
    osps_do_ri,
    resolver_osp_complementar,
    RI_BLOQUEADO_FATURAMENTO_CONCLUIDO,
    RI_SEM_LINHA_NA_PLANILHA,
    PlanilhaEaceSincronizacaoError,
    PlanilhaFaturamentoError,
    avancar_implantacao_com_lado3,
    comparar_kit_e_produtos_ixc_relatorio,
    comparar_status_escola_relatorio,
    consultar_pendencias_portal_eace,
    cancelar_log_rpa_eace,
    criar_log_rpa_eace_manual,
    marcar_log_rpa_eace_concluido_manualmente,
    CFOPS_PLANILHA_FATURAMENTO,
    MENSAGEM_CFOP_OBRIGATORIO,
    gerar_planilha_faturamento,
    # FEAT-037: relatório "Administrador > Relatório > Faturamento EACE
    # Materiais" — monta as linhas (RN-082/RN-083) e a versão .xlsx delas.
    gerar_planilha_relatorio_faturamento_eace_materiais,
    # RN-087: mesmo relatório, versão .zip com o PDF/XML de cada Nota
    # Fiscal (documentos de verdade, não só o número da coluna).
    gerar_zip_arquivos_relatorio_faturamento_eace_materiais,
    montar_relatorio_faturamento_eace_materiais,
    # Versão "(NOVO)" do relatório acima: 1 linha por NF-e recebida do
    # financeiro, pela data da NF (bate com o Relatório do financeiro,
    # 2026-11-11).
    gerar_planilha_relatorio_faturamento_eace_materiais_novo,
    gerar_zip_arquivos_relatorio_faturamento_eace_materiais_novo,
    CANCELADA_NO_FINANCEIRO,
    CANCELADA_PELA_EACE,
    montar_relatorio_faturamento_eace_materiais_novo,
    total_valor_relatorio_faturamento_eace_materiais_novo,
    montar_corpo_email_financeiro,
    nome_arquivo_planilha_faturamento,
    sincronizar_divergencia_kit_relatorio,
    # FEAT-024/RN-022: Sincronizador do Lado Relatório EACE a partir da
    # Planilha EACE (RN-021), casada com o catálogo pelo INEP.
    sincronizar_relatorio_eace_da_planilha,
    # FEAT-025/RN-023: mesmo Sincronizador aplicado ao RI atual de cada
    # Escola de uma vez, a partir do card "Arquivo ativo".
    sincronizar_relatorio_eace_de_todas_as_ri,
    trocar_status_com_log,
    validar_notas_fiscais_financeiro,
    # RN-018: mesma resolução de preço por catálogo já usada na planilha de
    # faturamento (RN-013) — reaproveitada aqui para o Valor Unitário do
    # Lado Relatório EACE, que (diferente do Lado IXC) precisa de um valor
    # real, não 0,00.
    _resolver_catalogo_ixc,
    # RN-051 (2026-09-02): mesma checagem usada por `gerar_planilha_
    # faturamento` — reaproveitada aqui para decidir se a opção de status
    # "Envio de Email para Faturamento" pode aparecer na tela de detalhe.
    itens_faltando_para_planilha_faturamento,
)

User = get_user_model()
logger = logging.getLogger(__name__)

# RF-16/17/18 e architecture.md ("Fluxo de e-mail com o financeiro"):
# destinatários fixos, nunca em lote — 1 e-mail por INEP.
DESTINATARIOS_FINANCEIRO = ["hilber.lustosa@speedcsc.com.br", "financeiro@speedcsc.com.br"]
COPIA_FINANCEIRO = [
    "logistica-l@speedcsc.com.br",
    "posvendas@megainfraestrutura.com.br",
]

# RN-001: só estes status são trocados manualmente pelo usuário. Fora daqui
# ficam "Implantação EACE" (só nasce assim, ninguém troca para ele) e os dois
# automáticos ("Aguardando financeiro", "Resposta Financeiro" — quem troca é
# o sistema, ver seção 5 dos requisitos).
STATUS_RI_MANUAIS = [
    Ri.ANDAMENTO,
    Ri.ENVIO_EMAIL_FATURAMENTO,
    # Pedido do usuário (2026-09-26): "Aguardando validação EACE" saiu do
    # RI — a marcação manual do anexo feito no EACE leva direto para
    # "Faturamento RI Concluído" (mesmas regras de origem e RN-099).
    Ri.FATURAMENTO_RI_CONCLUIDO,
    Ri.CORRECAO_MEGA,
]

# Par (valor, rótulo) só dos status manuais acima — usado tanto pelo grid
# (FEAT-007) quanto pela resposta HTMX de `ri_status_update_view`
# (FEAT-019), para os dois montarem o mesmo <select>.
STATUS_RI_EDITAVEIS = [
    (valor, rotulo) for valor, rotulo in Ri.STATUS_CHOICES if valor in STATUS_RI_MANUAIS
]

# Pedido do usuário (2026-09-25): filtro "Status do RI" do grid de
# Equipamentos também oferece os status do MIP refletidos no RI (INEP em
# LOTE ou em "Processo Concluído", `Escola.status_mip_refletido_no_ri`) —
# valor com prefixo para não colidir com os valores do `Ri.status`
# ("faturamento_concluido" existe nos dois).
PREFIXO_FILTRO_STATUS_MIP = "mip:"
STATUS_RI_OPCOES_FILTRO_GRID = list(Ri.STATUS_CHOICES) + [
    (f"{PREFIXO_FILTRO_STATUS_MIP}{valor}", f"MIP: {rotulo}")
    for valor, rotulo in Escola.STATUS_MIP_CHOICES
    if valor != Escola.AGUARDANDO_VALIDACAO_EACE
]

# RN-008 (2026-08-26): tamanho da página da linha do tempo do RI — pedido
# do usuário para não carregar o histórico inteiro de uma vez.
HISTORICO_ITENS_POR_PAGINA = 10

# RN-020 (2026-08-27): com o RI em "Faturamento Concluído", os campos do
# Lado IXC e do Lado Relatório EACE ficam bloqueados para os dois perfis —
# mensagem única reaproveitada por toda view que mexe nesses dois lados.
MENSAGEM_BLOQUEIO_FATURAMENTO_CONCLUIDO = (
    'INEP em "Processo Concluído" (MIP) — os campos do Lado Relatório EACE '
    "ficam bloqueados até o Administrador trocar o status (RN-020)."
)

# RN-052 (revista 2026-09-25): Lado IXC editável em qualquer status, só por
# Administrador e Analista — mensagem única reaproveitada por toda view
# que mexe nesse lado.
MENSAGEM_LADO_IXC_SOMENTE_LEITURA = (
    "Os campos do Lado IXC só podem ser editados por Administrador ou Analista (RN-052)."
)


def _assunto_sugerido_email(escola, hoje):
    """FEAT-008 (RN-009/RN-050): assunto sugerido do e-mail ao financeiro
    — código de rastreio + INEP + nome da escola. Reaproveitado pelo grid
    (RF-05) e pela tela de detalhe do RI (RN-051), para os dois montarem
    o mesmo texto."""
    codigo = montar_codigo_rastreio(escola.inep, hoje)
    return montar_assunto_com_codigo(codigo, f"Faturamento EACE — INEP {escola.inep} — {escola.nome}")


def _pronto_para_envio_email_financeiro(ri):
    """RN-051 (2026-09-02): True quando o RI pode ir para "Envio de Email
    para Faturamento" hoje — mesma regra usada por `_validar_transicao_
    status_ri` (divergência aberta bloqueante + pré-requisitos da
    planilha de faturamento, RN-013). Usada pela tela de detalhe do RI
    para decidir se essa opção aparece no <select> de status — sem
    esconder, o usuário poderia escolher um destino que o backend ia
    recusar de qualquer forma."""
    if ri.divergencias.filter(resolvida_em__isnull=True, bloqueia=True).exists():
        return False
    return not itens_faltando_para_planilha_faturamento(ri)


def _status_ri_opcoes_disponiveis(ri):
    """RN-051 (2026-09-02): opções manuais de status para o <select> da
    tela de detalhe — "Envio de Email para Faturamento" só entra quando
    pronto para envio hoje (`_pronto_para_envio_email_financeiro`) OU
    quando já é o status atual do RI (mantém visível/selecionado mesmo
    que algo tenha mudado depois, ex.: item excluído — mesmo tratamento
    gracioso já usado para status automático em `_status_form.html`).

    RN-066 (2026-09-05): a partir de "Implantação EACE", a única opção
    oferecida é "Em Andamento".

    RN-067 (2026-09-05, pedido do usuário): "Aguardando validação EACE" e
    "Faturamento Concluído" só entram na lista a partir de "Resposta
    Financeiro" (ou de onde o backend já aceitava chegar até eles - ver
    `_validar_transicao_status_ri`); de "Em Andamento" (e de qualquer outro
    status anterior) os dois somem do <select>. Também retirada "Correção
    MEGA" fora de "Em Andamento" (mesma origem exigida no backend), por
    consistência - só não fazia parte do pedido original.

    Em todos os casos, o próprio destino continua na lista quando já é o
    status atual do RI (senão o <select> nem conseguiria mostrá-lo como
    selecionado) - mesma regra geral do "Envio de Email para Faturamento"
    acima. Tudo aqui só evita sugerir um destino que o backend já recusa;
    não substitui a validação de `_validar_transicao_status_ri`."""
    if ri.status == Ri.IMPLANTACAO_EACE:
        return [(valor, rotulo) for valor, rotulo in STATUS_RI_EDITAVEIS if valor == Ri.ANDAMENTO]
    return [
        (valor, rotulo)
        for valor, rotulo in STATUS_RI_EDITAVEIS
        if (
            valor != Ri.ENVIO_EMAIL_FATURAMENTO
            or ri.status == Ri.ENVIO_EMAIL_FATURAMENTO
            or _pronto_para_envio_email_financeiro(ri)
        )
        and (
            valor != Ri.FATURAMENTO_RI_CONCLUIDO
            or ri.status in (Ri.AGUARDANDO_ANEXO_PORTAL_EACE, Ri.FATURAMENTO_RI_CONCLUIDO)
        )
        and (valor != Ri.CORRECAO_MEGA or ri.status in (Ri.ANDAMENTO, Ri.CORRECAO_MEGA))
    ]


def _bloqueado_faturamento_concluido(ri):
    """RN-020: True quando o RI está em "Faturamento Concluído" — os
    campos do Lado Relatório EACE ficam bloqueados para os dois perfis
    (Administrador e Analista) enquanto o RI estiver nesse status; voltam
    a ficar liberados assim que o status muda (só o Administrador troca,
    ver `_validar_transicao_status_ri`). O Lado IXC não usa mais esta
    função — tem regra própria e mais restritiva (RN-052,
    `_lado_ixc_editavel`), que já cobre este status como um dos "qualquer
    outro status" bloqueados.

    Pedido do usuário (2026-09-26): também com o MIP em "Processo
    Concluído" (RI em "Faturamento RI Concluído"), `Ri.faturamento_encerrado`."""
    return ri.faturamento_encerrado


# Pedido do usuário (2026-09-25; a formalizar pelo Orquestrador em
# business_rules.md): com o faturamento encerrado — MIP em "Processo
# Concluído" ou RI legado em "Faturamento Concluído" (`Ri.
# faturamento_encerrado`, revisto em 2026-09-26) — só o Administrador volta a mexer no RI:
# status (RN-020), Lado IXC, Data de Ativação, responsável e
# processamentos RPA. Mensagem no histórico continua liberada.
MENSAGEM_RI_SOMENTE_ADMINISTRADOR = (
    'INEP em "Processo Concluído" (MIP) — só o Administrador pode alterar.'
)


MENSAGEM_STATUS_RI_CONTROLADO_PELO_MIP = (
    'INEP no MIP: o RI fica em "Faturamento RI Concluído" — altere o Status (MIP) na tela do MIP.'
)


def _ri_somente_administrador(ri, user):
    return ri.faturamento_encerrado and not user.is_administrador


def _mensagem_lado_ixc_bloqueado(user, ri):
    if _ri_somente_administrador(ri, user):
        return MENSAGEM_RI_SOMENTE_ADMINISTRADOR
    return MENSAGEM_LADO_IXC_SOMENTE_LEITURA


def _lado_ixc_editavel(user, ri=None):
    """RN-052 (revista 2026-09-25, pedido do usuário; a formalizar pelo
    Orquestrador em business_rules.md): os campos do Lado IXC (2º lado:
    RN-011 KIT Instalado + Produtos, RN-014 Município/Estado, RN-048
    CNPJ/CNPJ Fictício) são editáveis em QUALQUER status do RI, só para
    Administrador e Analista — antes só em "Em Andamento", o que obrigava
    a voltar o status (ex.: de "Aguardando E-mail Financeiro") só para
    corrigir um dado. Toda alteração continua registrada no histórico do
    RI (`_registrar_log_campo`, RN-008). Visualizador segue somente
    leitura (também barrado em POST pelo `VisualizadorAccessMiddleware`).
    Não afeta o Lado Relatório EACE (RN-020, `_bloqueado_faturamento_
    concluido`, segue valendo sem alteração).

    Com `ri` em "Faturamento Concluído", só Administrador
    (`_ri_somente_administrador`, pedido do usuário 2026-09-25)."""
    if ri is not None and _ri_somente_administrador(ri, user):
        return False
    return user.is_administrador or user.perfil == user.PERFIL_ANALISTA


def _total_itens_ri(itens, lote=None):
    """RN-097 (nova, a formalizar pelo Orquestrador em business_rules.md;
    pedido do usuário, 2026-09-12): soma Quantidade × Valor Unitário de
    uma lista/queryset de itens de 1 lado do RI (`RiItemEace`/
    `RiItemIxc`/`RiItemRelatorioEace`) — usado para o total exibido
    abaixo de cada um dos 3 lados na tela do RI (`ri_detail_view`).
    `None` sem nenhum item lançado — não confundir com um total zero, que
    sugeriria itens já lançados sem custo (mesmo critério de
    `apps.escolas.services._valor_total_itens`, que serve o mesmo papel
    no MIP).

    Correção (bug reportado pelo usuário, INEP 35277423, 2026-09-12):
    item recém-lançado nasce com Valor Unitário 0 (RN-004/RN-011 — não é
    mais digitado no lançamento, só corrigido depois editando o item) —
    somar esse 0 direto fazia o total do lado parecer "sem total" (R$
    0,00), mesmo com item de verdade lançado. Confirmado com o usuário:
    item com Valor Unitário 0 busca o Valor de equipamento atual no
    catálogo (`KitPadrao.valor_faturavel`) para a soma, em vez de somar 0
    — mesmo critério já usado na referência do Lado 1 sem item lançado e
    no MIP (nunca soma o valor gravado no item, sempre busca no
    catálogo). Sem correspondência no catálogo, o item continua
    contribuindo 0 — só troca a fonte do valor, nunca inventa um valor
    sem base (CLAUDE.md §9). `RiItemEace` (Lado 1) não tem campo
    `eh_kit` — é sempre o Kit fechado (RN-010), daí o `getattr(...,
    True)` abaixo."""
    itens = list(itens)
    if not itens:
        return None
    total = Decimal("0")
    for item in itens:
        valor_unitario = item.valor_unitario
        if valor_unitario == 0:
            catalogo_item = KitPadrao.resolver_por_item(
                item.descricao_item, eh_kit=getattr(item, "eh_kit", True), lote=lote
            )
            if catalogo_item:
                valor_unitario = catalogo_item.valor_faturavel
        total += item.quantidade * valor_unitario
    return total


def _requisicao_htmx(request):
    """FEAT-019: identifica requisição feita pelo HTMX (header enviado
    automaticamente por toda troca `hx-*`) — usado para responder com um
    fragmento (out-of-band) em vez de redirecionar/renderizar a página
    inteira. Sem esse header (JavaScript/HTMX indisponível), o fluxo
    tradicional de POST + redirect continua funcionando sem alteração."""
    return request.headers.get("HX-Request") == "true"


def _validar_transicao_status_ri(ri, novo_status, usuario):
    """RN-001/RN-003: regras já fechadas do ciclo de vida do RI (FEAT-006
    iniciada fora de ordem, ver `checklist.md`). Retorna None se a
    transição for permitida, ou uma mensagem explicando o bloqueio."""
    if ri.escola.status_mip:
        # Pedido do usuário (2026-09-26): INEP no MIP fica no RI como
        # "Faturamento RI Concluído" — quem controla é o Status (MIP).
        return MENSAGEM_STATUS_RI_CONTROLADO_PELO_MIP
    # RN-066 (2026-09-05): pedido do usuário — a partir de "Implantação
    # EACE", a única transição manual permitida é para "Em Andamento".
    # Antes desta regra, "Implantação EACE" não tinha guarda de destino
    # própria: por só não estar em STATUS_RI_MANUAIS (RN-001), o <select>
    # (`_status_ri_opcoes_disponiveis`) oferecia todos os status manuais a
    # partir dele, deixando pular etapas do fluxo (ex.: ir direto para
    # "Envio de Email para Faturamento") sem passar por "Em Andamento".
    if ri.status == Ri.IMPLANTACAO_EACE and novo_status != Ri.ANDAMENTO:
        return 'A partir de "Implantação EACE", só é possível mudar o status para "Em Andamento" (RN-066).'
    if novo_status not in STATUS_RI_MANUAIS:
        # RN-019: exceção do Administrador — força a saída de "Aguardando
        # financeiro" direto para "Resposta Financeiro" (mesmo destino do
        # gatilho automático), sem esperar a resposta do financeiro chegar.
        # Analista não tem essa opção, igual aos demais status automáticos.
        if (
            ri.status == Ri.AGUARDANDO_FINANCEIRO
            and novo_status == Ri.AGUARDANDO_ANEXO_PORTAL_EACE
            and getattr(usuario, "is_administrador", False)
        ):
            return None
        return "Esse status só é alterado automaticamente pelo sistema."
    if novo_status == Ri.CORRECAO_MEGA and ri.status != Ri.ANDAMENTO:
        return 'Só é possível marcar "Correção MEGA" a partir de "Em Andamento".'
    if ri.status == Ri.CORRECAO_MEGA and novo_status != Ri.ANDAMENTO:
        return '"Correção MEGA" só retorna manualmente para "Em Andamento".'
    if (
        ri.status == Ri.ANDAMENTO
        and novo_status == Ri.ENVIO_EMAIL_FATURAMENTO
        and ri.divergencias.filter(resolvida_em__isnull=True, bloqueia=True).exists()
    ):
        return "Bloqueado: há divergência aberta que impede o envio ao financeiro (RN-003)."
    # RN-051 (2026-09-02) — decisão deliberada, não esquecimento: KIT/Data
    # de Ativação/Município/Estado/CNPJ/CNPJ Fictício NÃO travam esta
    # transição — mesmo espírito da RN-013/RN-014 (esses campos só são
    # exigidos na hora de GERAR a planilha/enviar o e-mail, nunca a cada
    # mudança de status/campo). A tela de detalhe só ESCONDE a opção
    # "Envio de Email para Faturamento" do <select> quando não está pronta
    # (`_status_ri_opcoes_disponiveis`) — não bloqueia aqui, para não
    # repetir o mesmo problema que a RN-014 já corrigiu uma vez (usuário
    # ficando travado por um campo sem relação com a ação que queria
    # fazer). Quem enviar direto por fora da tela (ou com a opção ainda
    # visível de uma checagem desatualizada) esbarra do mesmo jeito no
    # `PlanilhaFaturamentoError` de `gerar_planilha_faturamento`.
    # FEAT-010/RF-10: marcação manual do anexo no portal EACE só a partir
    # de "Resposta Financeiro" — mesmo destino do gatilho automático
    # (RF-19).
    if novo_status == Ri.FATURAMENTO_RI_CONCLUIDO and ri.status != Ri.AGUARDANDO_ANEXO_PORTAL_EACE:
        return 'Só é possível marcar o anexo feito no EACE a partir de "Resposta Financeiro" (RN-001).'
    # RN-099 (2026-09-14): a troca manual acima (RN-001) é o mesmo destino
    # do avanço automático do RPA EACE (RN-056) — mas, sem esta checagem,
    # ela era aceita mesmo com log de RPA ainda pendente/na fila/erro
    # (usuário reportou INEP 53005015 entrando no MIP com RPA sem terminar
    # de rodar). Mesmo critério do avanço automático
    # (`_avancar_status_se_todos_os_logs_sucesso`): só libera quando não
    # sobra nenhum log fora de "Sucesso".
    if (
        novo_status == Ri.FATURAMENTO_RI_CONCLUIDO
        and ri.logs_rpa_eace.filter(faturamento_complementar__isnull=True)
        .exclude(resultado__in=LogRpaEace.RESULTADOS_IGNORADOS_NO_AVANCO).exists()
    ):
        return (
            'Bloqueado: há log de RPA EACE ainda pendente ou com erro para este RI '
            '(RN-056/RN-099) — resolva ou reprocesse antes de marcar o anexo manualmente.'
        )
    return None


def _nome_usuario(usuario):
    """RN-012: rótulo de exibição do responsável (nome completo, ou
    username quando o usuário não tem nome cadastrado; "Não atribuído"
    quando o RI ainda não tem responsável)."""
    if not usuario:
        return "Não atribuído"
    return usuario.get_full_name() or usuario.username


def _registrar_log_campo(ri, usuario, campo, valor_anterior, valor_novo, planilha_eace=None):
    """RN-008 (esclarecida em 2026-08-26): grava uma entrada de log
    automático — cadastro ou alteração de campo — na linha do tempo do RI.
    Reaproveitado por toda ação que precisa registrar "campo mudou de X
    para Y": troca de responsável (RN-012), e cadastro/edição/exclusão dos
    itens do Lado IXC e do Relatório EACE. `valor_anterior=""` identifica
    um cadastro novo (sem valor anterior), não uma alteração."""
    RiHistorico.objects.create(
        ri=ri,
        tipo=RiHistorico.LOG_CAMPO,
        autor=usuario,
        campo=campo,
        valor_anterior=valor_anterior,
        valor_novo=valor_novo,
        planilha_eace=planilha_eace,
    )
    # FEAT-011/RF-12: mesmo evento também vira registro de auditoria
    # técnica — cobre responsável (RN-012) e cadastro/edição/exclusão dos
    # itens do Lado IXC e do Relatório EACE, únicos chamadores desta
    # função.
    auditar(
        usuario,
        Auditoria.ALTERACAO_CAMPO,
        entidade="Ri",
        entidade_id=ri.pk,
        campo=campo,
        valor_anterior=valor_anterior,
        valor_novo=valor_novo,
    )


def _resumo_item_ixc(descricao, quantidade, valor_unitario=None):
    """Texto gravado no log (RN-008) para um item do Lado IXC/Relatório
    EACE. Omitido no cadastro do Lado IXC (nasce sempre 0, RN-011, mesmo
    critério já usado na listagem visual); incluído nos demais casos —
    edição do Lado IXC (valor digitado de fato) e cadastro/edição do Lado
    Relatório EACE (valor resolvido do catálogo, RN-018)."""
    resumo = f"{descricao} — {quantidade} un."
    if valor_unitario is not None:
        resumo += f" — R$ {valor_unitario:.2f}"
    return resumo


def _registrar_historico_sincronizador(ri, usuario, resultado, origem, planilha=None):
    """RN-062/RN-008: grava na linha do tempo do RI todo item criado,
    atualizado (Quantidade/Valor mudou de uma planilha para outra) ou
    removido (não veio mais na Planilha EACE ativa) por uma sincronização
    — mesmo padrão de rótulo já usado para item criado. `origem`
    distingue o Sincronizador individual (FEAT-024, "Sincronizador") do em
    lote (FEAT-025, "Sincronizador em lote"), único texto que muda entre
    as duas chamadas. `resultado["atualizados"]`/`resultado["removidos"]`
    só vêm preenchidos fora de "Implantação EACE"/"Em Andamento" (RN-062,
    `sincronizar_relatorio_eace_da_planilha`). `planilha` (FEAT-059): a
    Planilha EACE usada na sincronização, ligada a cada entrada."""
    for item in resultado["criados"]:
        campo = (
            f"KIT Instalado (Relatório EACE, {origem})"
            if item.eh_kit
            else f"Produto (Relatório EACE, {origem})"
        )
        _registrar_log_campo(
            ri, usuario, campo, "",
            _resumo_item_ixc(item.descricao_item, item.quantidade, item.valor_unitario),
            planilha_eace=planilha,
        )
    for item, resumo_anterior in resultado["atualizados"]:
        campo = (
            f"KIT Instalado (Relatório EACE, {origem})"
            if item.eh_kit
            else f"Produto (Relatório EACE, {origem})"
        )
        _registrar_log_campo(
            ri, usuario, campo, resumo_anterior,
            _resumo_item_ixc(item.descricao_item, item.quantidade, item.valor_unitario),
            planilha_eace=planilha,
        )
    for descricao_item, quantidade, valor_unitario, eh_kit in resultado["removidos"]:
        _registrar_log_campo(
            ri, usuario, f"Item do Relatório EACE (removido, {origem})",
            _resumo_item_ixc(descricao_item, quantidade, valor_unitario),
            "Removido — não veio mais na Planilha EACE ativa",
            planilha_eace=planilha,
        )


# RN-008/RN-014/RN-048: rótulo de log de cada campo do formulário único de
# Data de Ativação/Município/Estado/CNPJ/CNPJ Fictício do Lado IXC
# (`RiDataAtivacaoForm`).
ROTULOS_CAMPO_ATIVACAO_IXC = {
    "data_ativacao": "Data de Ativação",
    "mes_operacao_ixc": "Mês da Operação (Lado IXC)",
    "municipio_ixc": "Município (Lado IXC)",
    "estado_ixc": "Estado (Lado IXC)",
    "cnpj": "CNPJ (Lado IXC)",
    "cnpj_ficticio": "CNPJ Fictício (Lado IXC)",
}


def _texto_campo_ativacao(valor, campo=None):
    """Formata valor anterior/novo do log de Data de Ativação/Mês da
    Operação/Município/Estado (RN-008) — data em dd/mm/aaaa, Mês da
    Operação (RN-053) pelo nome (ex.: "Agosto") em vez do número salvo,
    texto vazio para `None`."""
    if hasattr(valor, "strftime"):
        return valor.strftime("%d/%m/%Y")
    if campo == "mes_operacao_ixc" and valor:
        return dict(Ri.MESES_OPERACAO_CHOICES).get(valor, str(valor))
    return str(valor or "")


def _trocar_responsavel_com_log(ri, novo_responsavel, usuario):
    """RN-012: reatribui o responsável do RI e grava o log na linha do
    tempo (mesmo padrão de `_trocar_status_com_log`)."""
    responsavel_anterior = _nome_usuario(ri.responsavel)
    ri.responsavel = novo_responsavel
    ri.save(update_fields=["responsavel", "atualizado_em"])
    _registrar_log_campo(ri, usuario, "Responsável", responsavel_anterior, _nome_usuario(novo_responsavel))


@login_required
def grid_inep_view(request):
    """FEAT-007: grid principal de INEPs, 5 colunas (RF-05/RF-20): INEP,
    Nome da escola, Endereço, Status de conexão (Escola, RF-20) e Status do
    RI (RN-001) — com filtro próprio para cada um dos dois status e
    drill-down dos itens EACE/IXC daquele INEP (RF-06). Uma linha por
    INEP/Escola; Status do RI é o do RI mais recente dela, quando existir.
    "Responsável" (RN-012) não é coluna desta tabela — aparece só dentro do
    drill-down, editável. O cadastro do RI e dos itens é feito na tela da
    FEAT-004 (`ri_detail`).

    RN-103 (2026-09-16): revisa a RN-092 (2026-09-10) — o INEP deixa de
    "sair" deste grid quando `Escola.status_mip` avança para "Aguardando
    validação EACE"/"Faturamento Concluído"/qualquer status do LOTE.
    Grid de Equipamentos e grid do MIP (Projeto > MIP) voltam a mostrar
    sempre o mesmo universo de INEPs — nenhum dos dois esconde o INEP
    que aparece no outro. `status_mip` continua existindo e sendo
    gravado do mesmo jeito (handoff automático, RN-092), só não filtra
    mais a visibilidade aqui.
    """
    q = (request.GET.get("q") or "").strip()
    status_conexao_filtro = (request.GET.get("status_conexao") or "").strip()
    status_ri_filtro = (request.GET.get("status_ri") or "").strip()
    divergencia_filtro = (request.GET.get("divergencia") or "").strip() == "1"

    escolas = Escola.objects.order_by("nome")
    if q:
        escolas = escolas.filter(
            Q(inep__icontains=q)
            | Q(nome__icontains=q)
            | Q(municipio__icontains=q)
            | Q(estado__icontains=q)
        )
    if status_conexao_filtro:
        escolas = escolas.filter(status_conexao=status_conexao_filtro)

    # Prefetch unico evita N+1: todas as Escolas da pagina trazem seus RIs
    # (mais recente primeiro) e, de cada RI, os itens, as divergencias e a
    # resposta do financeiro (RECEBIDO mais recente, `to_attr` evita nova
    # consulta por linha ao ler `respostas_financeiro_recebidas[0]`).
    escolas = escolas.prefetch_related(
        # Selo "MIP: <status>" da coluna de status (pedido do usuário,
        # 2026-09-25, `Escola.status_mip_refletido_no_ri`) — evita 1
        # consulta de LOTE por linha.
        "lotes",
        Prefetch(
            "ris",
            queryset=Ri.objects.order_by("-criado_em").prefetch_related(
                "itens_eace", "itens_ixc", "itens_relatorio_eace", "divergencias",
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
        )
    )

    # Catálogo carregado uma única vez (fora do loop) para resolver o Kit
    # declarado de cada escola em memória — evita 1 consulta por linha do
    # Grid (RN-010, mesmo cruzamento de `ri_detail_view`).
    catalogo_kits = list(KitPadrao.objects.all())

    # Pedido do usuário (2026-12-22): o complementar de RI é RI — respondido
    # pelo financeiro e com NF ainda não enviada ao portal (log do robô
    # fora de Sucesso/Atenção/Cancelado), ele entra no card/filtro
    # "Resposta Financeiro" igual ao RI normal, mesmo com o status do RI
    # sem mudar (o complementar nunca muda o status do RI). 1 consulta só.
    ris_complementar_resposta_financeiro = set(
        LogRpaEace.objects.filter(faturamento_complementar__status=FaturamentoComplementar.RESPONDIDO)
        .exclude(resultado__in=LogRpaEace.RESULTADOS_IGNORADOS_NO_AVANCO)
        .values_list("ri_id", flat=True)
    )

    hoje = timezone.localdate()
    linhas = []
    total_divergencia = 0
    total_resposta_financeiro = 0
    for escola in escolas:
        ris_da_escola = list(escola.ris.all())
        ri_atual = ris_da_escola[0] if ris_da_escola else None
        divergencia_aberta = bool(ri_atual) and any(
            d.resolvida_em is None for d in ri_atual.divergencias.all()
        )
        if divergencia_aberta:
            total_divergencia += 1
        # RN-016: card de contagem de INEPs em "Resposta Financeiro" —
        # mesma lógica do total de divergência, contado antes do filtro de
        # Status do RI para o card continuar visível mesmo filtrando por
        # outro status.
        complementar_resposta_financeiro = bool(ri_atual) and ri_atual.pk in ris_complementar_resposta_financeiro
        em_resposta_financeiro = bool(ri_atual) and (
            ri_atual.status == Ri.AGUARDANDO_ANEXO_PORTAL_EACE or complementar_resposta_financeiro
        )
        if em_resposta_financeiro:
            total_resposta_financeiro += 1

        if status_ri_filtro.startswith(PREFIXO_FILTRO_STATUS_MIP):
            # Opção "MIP: <status>" do filtro (pedido do usuário,
            # 2026-09-25) — mesmo critério do selo da coluna de status
            # (`Escola.status_mip_refletido_no_ri`).
            if not (
                escola.status_mip == status_ri_filtro[len(PREFIXO_FILTRO_STATUS_MIP):]
                and escola.status_mip_refletido_no_ri
            ):
                continue
        elif status_ri_filtro == Ri.AGUARDANDO_ANEXO_PORTAL_EACE:
            if not em_resposta_financeiro:
                continue
        elif status_ri_filtro and (not ri_atual or ri_atual.status != status_ri_filtro):
            continue
        # Card "Com divergência" vira filtro (mesmo padrão do card
        # "Resposta Financeiro", RN-016) — checado depois de contar
        # `total_divergencia` acima, para o card continuar mostrando o
        # total mesmo com outro filtro (status/divergência) já ativo.
        if divergencia_filtro and not divergencia_aberta:
            continue

        # Mesma referência mostrada no card "Kit declarado" da tela de
        # detalhe (RN-010) — usada no drill-down quando ainda não existe
        # item de fato lançado (`RiItemEace`), para o Grid não divergir do
        # que a tela de detalhe já mostra como dado da EACE.
        kit_declarado_resolvido = KitPadrao.resolver_kit_declarado(
            escola.kit_inicial, lote=escola.lote, catalogo=catalogo_kits
        )
        kit_declarado_referencia = (
            kit_declarado_resolvido.descricao_curta
            if kit_declarado_resolvido
            else escola.kit_inicial
        )

        # Data em que o financeiro respondeu o e-mail (RF-08) — `data_hora`
        # do `EmailFinanceiroLog` RECEBIDO mais recente do RI atual, já
        # trazido pelo prefetch acima (sem consulta nova por linha).
        data_resposta_financeiro = (
            ri_atual.respostas_financeiro_recebidas[0].data_hora
            if ri_atual and ri_atual.respostas_financeiro_recebidas
            else None
        )

        linha = {
            "escola": escola,
            "ri": ri_atual,
            "divergencia_aberta": divergencia_aberta,
            "complementar_resposta_financeiro": complementar_resposta_financeiro,
            "kit_declarado_referencia": kit_declarado_referencia,
            "data_resposta_financeiro": data_resposta_financeiro,
            # RN-051/RN-066: mesma lista filtrada por RI já usada na tela de
            # detalhe (`_status_ri_opcoes_disponiveis`) - antes o <select>
            # do drill-down usava a lista global `STATUS_RI_EDITAVEIS`, sem
            # filtrar por regra nenhuma (nem RN-051, nem a nova RN-066).
            "status_ri_opcoes_disponiveis": _status_ri_opcoes_disponiveis(ri_atual) if ri_atual else [],
        }
        # FEAT-008: assunto sugerido (com o código de rastreio RN-009) para
        # pré-preencher a tela de composição de e-mail — só quando o botão
        # "Compor e-mail" pode aparecer para esse INEP.
        # RN-050 (2026-09-02): nome da escola incluído no assunto, a pedido
        # do usuário — o financeiro recebe muitos e-mails por INEP e o
        # nome ajuda a identificar a escola sem abrir o e-mail.
        if ri_atual and ri_atual.status == Ri.ENVIO_EMAIL_FATURAMENTO:
            linha["assunto_sugerido"] = _assunto_sugerido_email(escola, hoje)
        linhas.append(linha)

    paginator = Paginator(linhas, 25)
    page_obj = paginator.get_page(request.GET.get("page"))

    return render(
        request,
        "ri/grid_inep.html",
        {
            "page_obj": page_obj,
            "total_inep": escolas.count(),
            "total_divergencia": total_divergencia,
            "total_resposta_financeiro": total_resposta_financeiro,
            "status_resposta_financeiro": Ri.AGUARDANDO_ANEXO_PORTAL_EACE,
            # RN-019: exceção do Administrador — botão para forçar a saída
            # manual de "Aguardando financeiro", no drill-down do grid.
            "usuario_administrador": request.user.is_administrador,
            "q": q,
            "status_conexao_filtro": status_conexao_filtro,
            "status_ri_filtro": status_ri_filtro,
            "divergencia_filtro": divergencia_filtro,
            "status_conexao_opcoes": Escola.STATUS_CONEXAO_CHOICES,
            "status_ri_opcoes": STATUS_RI_OPCOES_FILTRO_GRID,
            "status_ri_manuais": STATUS_RI_MANUAIS,
            # RN-012: usuários do sistema para o <select> de reatribuição do
            # responsável, dentro do drill-down.
            "usuarios": User.objects.order_by("username"),
            # FEAT-008: pré-preenchem a tela de composição de e-mail; "De" é
            # sempre o remetente do sistema (não editável), Para/Cc/Assunto
            # o usuário pode editar antes de enviar.
            "remetente_financeiro": settings.DEFAULT_FROM_EMAIL,
            "cfops_planilha_faturamento": CFOPS_PLANILHA_FATURAMENTO,
            "para_financeiro_sugestao": ", ".join(DESTINATARIOS_FINANCEIRO),
            "cc_financeiro_sugestao": ", ".join(COPIA_FINANCEIRO),
        },
    )


@login_required
def ri_status_update_view(request, pk):
    """Troca manual de status do RI direto pelo drill-down do grid (início
    da FEAT-006 fora de ordem, autorizado pelo usuário em 2026-08-22) — só
    os status "trocados pelo usuário" (RN-001) ficam disponíveis; os
    automáticos ("Aguardando financeiro", "Resposta Financeiro") e
    o inicial ("Implantação EACE") não aparecem aqui.

    FEAT-019: via HTMX, responde com um fragmento (formulário + badge do
    grid + mensagem) em vez de recarregar a página — preserva rolagem e
    filtros. Sem o header do HTMX, mantém o POST + redirect de sempre."""
    ri = get_object_or_404(Ri, pk=pk)
    next_url = request.POST.get("next") or ""
    if not next_url.startswith("/"):
        next_url = reverse("grid_inep")
    # RN-051 (2026-09-02): mesmo padrão de `ri_responsavel_update_view` —
    # qual dos dois formulários (drill-down do grid ou tela de detalhe)
    # deve ser reposto na resposta HTMX.
    origem = request.POST.get("origem") or "grid"

    if request.method == "POST":
        novo_status = request.POST.get("status")
        erro = _validar_transicao_status_ri(ri, novo_status, request.user)
        if erro:
            messages.error(request, erro)
        else:
            trocar_status_com_log(ri, novo_status, request.user)
            messages.success(request, "Status do RI atualizado.")

    if _requisicao_htmx(request):
        if origem == "detail":
            return _fragmento_status_detail_htmx(request, ri, next_url)
        return _fragmento_status_htmx(request, ri, next_url)
    return redirect(next_url)


def _fragmento_status_htmx(request, ri, next_url):
    """FEAT-019: fragmento out-of-band devolvido a `ri_status_update_view`
    quando a troca vem do HTMX — repõe o formulário de status com o valor
    real (inclusive quando a troca foi rejeitada), o badge de status na
    linha resumida do grid e o toast de mensagem, sem recarregar a página."""
    html = render_to_string(
        "ri/_status_form.html",
        {
            "ri": ri,
            "next_url": next_url,
            "status_ri_manuais": STATUS_RI_MANUAIS,
            "status_ri_opcoes_disponiveis": _status_ri_opcoes_disponiveis(ri),
            # RN-019: exceção do Administrador — botão para forçar a saída
            # manual de "Aguardando financeiro".
            "usuario_administrador": request.user.is_administrador,
            "status_resposta_financeiro": Ri.AGUARDANDO_ANEXO_PORTAL_EACE,
        },
        request=request,
    )
    html += render_to_string(
        "ri/_status_badge_grid.html",
        {
            "ri": ri,
            "escola": ri.escola,
            "divergencia_aberta": ri.divergencias.filter(resolvida_em__isnull=True).exists(),
        },
        request=request,
    )
    html += render_to_string("core/_messages.html", request=request)
    return HttpResponse(html)


def _fragmento_status_detail_htmx(request, ri, next_url):
    """RN-051 (2026-09-02): fragmento out-of-band devolvido a
    `ri_status_update_view` quando a troca vem da tela de detalhe do RI —
    repõe o pill de status do cabeçalho (com a lista de opções já
    filtrada pela regra de negócio de hoje) e o bloco de ação "Enviar
    e-mail" (aparece/some conforme o novo status, sem precisar de F5)."""
    status_ri_opcoes_disponiveis = _status_ri_opcoes_disponiveis(ri)
    html = render_to_string(
        "ri/_status_pill_detail.html",
        {
            "ri": ri,
            "next_url": next_url,
            "status_ri_manuais": STATUS_RI_MANUAIS,
            "status_ri_opcoes_disponiveis": status_ri_opcoes_disponiveis,
            "usuario_administrador": request.user.is_administrador,
        },
        request=request,
    )
    html += render_to_string(
        "ri/_acao_envio_email_detail.html",
        {
            "ri": ri,
            "escola": ri.escola,
            "next_url": next_url,
            "assunto_sugerido": _assunto_sugerido_email(ri.escola, timezone.localdate()),
            "remetente_financeiro": settings.DEFAULT_FROM_EMAIL,
            "cfops_planilha_faturamento": CFOPS_PLANILHA_FATURAMENTO,
            "para_financeiro_sugestao": ", ".join(DESTINATARIOS_FINANCEIRO),
            "cc_financeiro_sugestao": ", ".join(COPIA_FINANCEIRO),
        },
        request=request,
    )
    html += render_to_string("core/_messages.html", request=request)
    return HttpResponse(html)


def _posicoes_na_fila():
    """RN-058: posição (1-based) de cada log "Na fila" - a fila é única
    para todo o sistema, não por RI, então a posição também precisa ser
    calculada contra todos os logs "Na fila" que existirem, não só os
    deste RI.

    FEAT-061: mesma ordem em que os robôs pegam (prioridade individual,
    fila prioritária, ordem de chegada), contando RI e MIP juntos."""
    from .fila_rpa_eace import RI, posicoes_na_fila

    return {pk: posicao for (tipo, pk), posicao in posicoes_na_fila().items() if tipo == RI}


def _rotular_documentos_pdf(documentos_pdf):
    """RN-057 (melhoria 2026-09-04): o nome do arquivo ("1617_04-09-2026_
    NOME_MEGA INFRA.pdf") não diz o que tem dentro - usuário reportou não
    ter como saber, antes de disparar a RPA, qual NF é de qual produto
    (Kit Wi-Fi, Nobreak etc.) nem qual valor esperar, e só descobria o
    valor errado depois de um "Erro (valor_divergente)". Reaproveita a
    mesma extração de PDF da RPA (`extrair_dados_nota_fiscal`, RN-057) só
    pra exibir Produto/Valor junto de cada opção do select - não abre
    portal nem faz rede, só lê o arquivo local. Nunca quebra a tela: PDF
    ilegível ou lib ausente (ambiente sem Playwright/pdfplumber) só deixa
    o rótulo sem o complemento."""
    try:
        from apps.integracoes.eace.extrair_dados_pdf import extrair_dados_nota_fiscal
    except ImportError:
        return documentos_pdf

    documentos_pdf = list(documentos_pdf)
    for doc in documentos_pdf:
        try:
            dados = extrair_dados_nota_fiscal(doc.arquivo.path)
        except Exception:
            logger.exception("Falha ao ler dados da NF %s pra exibir no select.", doc.pk)
            continue
        if dados.get("produto") or dados.get("valor"):
            partes = [p for p in (dados.get("produto"), f'R$ {dados["valor"]}' if dados.get("valor") else "") if p]
            doc.rotulo_nf = " — ".join(partes)
    return documentos_pdf


def _contexto_logs_rpa_eace(ri, next_url, oob=True):
    """FEAT-033 (Fase 2/3): contexto para `_logs_rpa_eace_detail.html`,
    reaproveitado por `ri_detail_view` e `_fragmento_logs_rpa_eace_htmx` -
    calcula `existe_log_ativo` 1 vez só (RN-058: liga o polling da tela só
    enquanto fizer sentido - "Na fila" ou "Processando" -, evita
    `hx-trigger="every Ns"` parado pra sempre num RI sem nada acontecendo)
    e a posição de cada log "Na fila" (`_posicoes_na_fila`, RN-058: fila é
    única pro sistema todo).

    `oob=False` quando esta seção é a resposta direta de uma consulta de
    polling (`ri_logs_rpa_eace_status_view`) - nesse caso o próprio
    `hx-get`/`hx-trigger` do elemento é quem pede a atualização, então a
    resposta não pode also se marcar `hx-swap-oob` (as duas coisas competem
    pelo mesmo elemento e a atualização automática trava, só volta a
    funcionar com F5 - bug real reportado pelo usuário em 2026-09-03).
    `oob=True` (padrão) é usado quando esta seção viaja concatenada com
    outros fragmentos numa resposta `hx-swap="none"` (disparo do log).

    Correção (2026-09-05): a seção mostrava os logs só com o RI em
    "Resposta Financeiro" e sumia sozinha assim que o RI avançava de
    status (RN-056) - usuário reportou que precisa dela continuar visível
    depois, pra auditoria (ex.: conferir quais Notas Fiscais foram
    concluídas manualmente, RN-065). Agora o gate é só "existe algum log"
    - uma vez criado (RN-056), o log nunca some da tela, esteja o RI em
    "Resposta Financeiro" ou já tenha avançado (ou até voltado, FEAT-010).
    Seguro mostrar o formulário de Disparar RPA junto: por construção, um
    RI só avança de "Resposta Financeiro" quando TODOS os logs já são
    "Sucesso" - então nesse ponto o `{% else %}` do template (onde mora o
    formulário) nunca bate, só o bloco de resultado final."""
    logs_rpa_eace = list(
        ri.logs_rpa_eace.select_related("documento_pdf", "documento_xml", "faturamento_complementar").all()
    )
    if not logs_rpa_eace:
        # Melhoria (pedido do usuário, 2026-09-07): usuário reportou um RI
        # em "Resposta Financeiro" sem a seção de Notas Fiscais aparecer
        # (INEP 35271561) - causa real: RN-016 avança o status a QUALQUER
        # resposta do financeiro, mesmo "fora do padrão" (sem PDF/XML
        # anexado, ver `sincronizar_email_financeiro`), e sem PDF/XML não
        # há Nota Fiscal (`LogRpaEace`) pra criar. Antes disso só ficava
        # registrado no Histórico de Comunicação, fácil de passar batido -
        # aviso aqui avisa direto onde o usuário esperava ver a automação.
        aviso_resposta_fora_padrao = ri.status in (
            Ri.AGUARDANDO_ANEXO_PORTAL_EACE, Ri.FATURAMENTO_RI_CONCLUIDO,
        )
        return {
            "ri": ri, "logs_rpa_eace": [], "documentos_pdf": [], "documentos_xml": [],
            "next_url": next_url, "existe_log_ativo": False, "oob": oob,
            "aviso_resposta_fora_padrao": aviso_resposta_fora_padrao,
        }

    posicoes = _posicoes_na_fila()
    # Faturamento complementar (v1.6.0): as NFs do complementar ficam num
    # bloco próprio ("NF complementar C<n>"), com numeração própria, e fora
    # da referência posicional abaixo (não desalinham o `zip`).
    logs_normais = [log for log in logs_rpa_eace if not log.faturamento_complementar_id]
    logs_complementares = [log for log in logs_rpa_eace if log.faturamento_complementar_id]
    for indice, log in enumerate(logs_normais, start=1):
        log.posicao_na_fila = posicoes.get(log.pk)
        # RN-058 (correção 2026-09-08): numeração fixa por log, não mais
        # `forloop.counter` do template — o polling de cada card agora é
        # individual (`ri_log_rpa_eace_card_status_view`), então o card
        # sozinho (fora do `{% for %}` da lista completa) também precisa
        # saber seu próprio número.
        log.numero_nf = indice
    contagem_por_complementar = {}
    for log in logs_complementares:
        log.posicao_na_fila = posicoes.get(log.pk)
        numero = contagem_por_complementar.get(log.faturamento_complementar_id, 0) + 1
        contagem_por_complementar[log.faturamento_complementar_id] = numero
        log.numero_nf = numero

    # Melhoria (pedido do usuário, 2026-09-05): usuário reportou escolher às
    # vezes o PDF errado pra cada "Nota Fiscal #N" e só descobrir depois de
    # um "Erro (valor divergente)" - pediu pra ver OSP/Produto/Valor de cada
    # uma ANTES de escolher, pra se guiar. Já existiu uma versão disso
    # consultando o portal EACE ao vivo (RN-063), removida por pedido do
    # próprio usuário no mesmo dia (lenta, exigia clique); desta vez optou
    # explicitamente por usar o dado JÁ sincronizado localmente (Lado
    # Relatório EACE/RN-022) em vez de consultar o portal de novo -
    # instantâneo, mas pode estar desatualizado em relação ao portal.
    # Sem chave real ligando 1 log a 1 item (o e-mail do financeiro só diz
    # "recebi N PDF/N XML", RN-016), a correspondência é só posicional (1º
    # item com OSP preenchido == "Nota Fiscal #1" etc.) - serve de guia, não
    # de garantia.
    itens_com_osp = list(ri.itens_relatorio_eace.exclude(num_osp="").order_by("id"))
    # Log "Cancelado" (NF errada) fica fora da correspondência posicional —
    # senão empurraria a referência das NFs seguintes.
    logs_validos = [log for log in logs_normais if log.resultado != LogRpaEace.CANCELADO]
    for log, item in zip(logs_validos, itens_com_osp):
        item.valor_total = item.valor_unitario * item.quantidade
        log.item_referencia = item

    return {
        "ri": ri,
        "logs_rpa_eace": logs_rpa_eace,
        "logs_rpa_eace_normais": logs_normais,
        "logs_rpa_eace_complementares": logs_complementares,
        "documentos_pdf": _rotular_documentos_pdf(ri.documentos.filter(tipo=Documento.NOTA_FISCAL_PDF)),
        "documentos_xml": ri.documentos.filter(tipo=Documento.XML),
        "next_url": next_url,
        "existe_log_ativo": any(
            log.resultado in (LogRpaEace.NA_FILA, LogRpaEace.PROCESSANDO) for log in logs_rpa_eace
        ),
        "oob": oob,
    }


@login_required
def ri_log_rpa_eace_disparar_view(request, pk):
    """FEAT-033 (Fase 3, RN-056/RN-057/RN-058): enfileira 1 log para o RPA
    de anexo no portal EACE, depois de o usuario escolher o par PDF+XML
    entre os `Documento` daquela resposta do financeiro. Não executa na
    hora — quem executa de fato é o processo consumidor único da fila
    (`apps/ri/services.py`, `processar_proximo_da_fila_rpa_eace`), que
    garante no máximo 1 execução por vez em todo o sistema (RN-058).

    Grava o resultado ("Sucesso"/"Erro" + motivo) e os dados extraidos do
    PDF no proprio log (RN-057) só quando o consumidor processar; quando
    todos os logs do RI ficam "Sucesso", o consumidor avança o status
    para "Aguardando validação EACE" sozinho (RN-056) - a transição
    manual que já existia (`FEAT-010`) continua disponível como
    alternativa (RN-019, mesmo padrão de exceção manual).
    """
    log = get_object_or_404(LogRpaEace.objects.select_related("ri", "ri__escola"), pk=pk)
    ri = log.ri
    next_url = request.POST.get("next") or ""
    if not next_url.startswith("/"):
        next_url = reverse("ri_detail", kwargs={"inep": ri.escola.inep})

    if request.method == "POST" and _ri_somente_administrador(ri, request.user):
        messages.error(request, MENSAGEM_RI_SOMENTE_ADMINISTRADOR)
    elif request.method == "POST" and log.resultado in LogRpaEace.RESULTADOS_ENVIADOS:
        # Pedido do usuário (2026-09-03): depois de "Sucesso" os dados não
        # podem mais ser editados/reenviados - o template já esconde o
        # formulário nesse caso (`_logs_rpa_eace_detail.html`), isso aqui é
        # a validação no backend (defesa em profundidade).
        messages.error(
            request,
            "Esta Nota Fiscal já foi processada com sucesso e não pode ser reenviada.",
        )
    elif request.method == "POST":
        pdf_id = request.POST.get("documento_pdf") or None
        xml_id = request.POST.get("documento_xml") or None
        documento_pdf = (
            ri.documentos.filter(pk=pdf_id, tipo=Documento.NOTA_FISCAL_PDF).first() if pdf_id else None
        )
        documento_xml = (
            ri.documentos.filter(pk=xml_id, tipo=Documento.XML).first() if xml_id else None
        )

        if not documento_pdf or not documento_xml:
            messages.error(request, "Escolha 1 PDF e 1 XML antes de disparar a RPA.")
        else:
            if log.faturamento_complementar_id:
                # Faturamento complementar (v1.6.0): OSP do complementar
                # (gravada no log ou casada pelo valor do PDF escolhido).
                osp = log.num_osp or resolver_osp_complementar(log.faturamento_complementar, documento_pdf)
                if osp and osp != log.num_osp:
                    log.num_osp = osp
            else:
                osp = ri.itens_relatorio_eace.exclude(num_osp="").values_list("num_osp", flat=True).first()
            if not osp and log.faturamento_complementar_id:
                messages.error(
                    request,
                    f"Não foi possível definir a OSP desta NF complementar "
                    f"{log.faturamento_complementar.rotulo}: o valor do PDF não bate com nenhum item do "
                    "complementar. Confira o PDF escolhido.",
                )
            elif not osp:
                messages.error(
                    request,
                    'RI sem "Num OSP" (Sincronizador da Planilha EACE, FEAT-024) - '
                    "não é possível disparar a RPA sem saber a OSP no portal.",
                )
            else:
                # RN-058 (Fase 3): só enfileira - reseta tentativas (disparo
                # novo/"Tentar novamente" é um ciclo novo de reprocessamento,
                # não continuação do anterior) e manda pro final da fila.
                era_reprocessamento = log.resultado == LogRpaEace.ERRO
                log.documento_pdf = documento_pdf
                log.documento_xml = documento_xml
                log.resultado = LogRpaEace.NA_FILA
                log.motivo_erro = ""
                log.tentativas = 0
                log.enfileirado_em = timezone.now()
                log.save()
                # Correção (2026-09-14): usuário reportou (INEP 35203185) não
                # existir, na linha do tempo do RI, nenhum registro de que a
                # RPA foi acionada nem de quem acionou - só o resultado final
                # (`_registrar_execucao_rpa_eace`, RN-059) ficava gravado, e
                # só depois de o consumidor processar. Este disparo manual (o
                # único passo desse fluxo com usuário logado de fato) passa a
                # gravar sua própria entrada, com autor real.
                RiHistorico.objects.create(
                    ri=ri,
                    tipo=RiHistorico.LOG_CAMPO,
                    autor=request.user,
                    campo=f"RPA EACE (Nota Fiscal #{log.pk})",
                    valor_novo=(
                        "Reenviado manualmente para a fila do RPA EACE (tentar novamente)."
                        if era_reprocessamento
                        else "Disparo manual: enviado para a fila do RPA EACE."
                    ),
                )
                auditar(
                    request.user,
                    Auditoria.EXECUCAO_RPA_EACE,
                    entidade="LogRpaEace",
                    entidade_id=log.pk,
                    campo="resultado",
                    valor_novo=LogRpaEace.NA_FILA,
                )
                messages.success(request, "Nota Fiscal enviada para a fila do RPA EACE.")

    if _requisicao_htmx(request):
        return _fragmento_logs_rpa_eace_htmx(request, ri, next_url)
    return redirect(next_url)


@login_required
def ri_log_rpa_eace_marcar_manual_view(request, pk):
    """RN-065 (2026-09-05): usuário reportou precisar marcar 1 Nota
    Fiscal como concluída manualmente (ex.: anexou direto no portal EACE
    por fora, sem passar pela RPA) - sem isso o RI nunca avança de
    "Resposta Financeiro" enquanto sobrar 1 log que não seja "Sucesso"
    (RN-056). Disponível nos mesmos estados que aceitam "Disparar RPA"
    (Pendente/Erro, ver `_logs_rpa_eace_detail.html`) - nunca a partir de
    "Sucesso", "Na fila" ou "Processando"."""
    log = get_object_or_404(LogRpaEace.objects.select_related("ri", "ri__escola"), pk=pk)
    ri = log.ri
    next_url = request.POST.get("next") or ""
    if not next_url.startswith("/"):
        next_url = reverse("ri_detail", kwargs={"inep": ri.escola.inep})

    if request.method == "POST" and _ri_somente_administrador(ri, request.user):
        messages.error(request, MENSAGEM_RI_SOMENTE_ADMINISTRADOR)
    elif request.method == "POST":
        if log.resultado in (LogRpaEace.SUCESSO, LogRpaEace.ATENCAO, LogRpaEace.NA_FILA, LogRpaEace.PROCESSANDO):
            messages.error(
                request,
                "Esta Nota Fiscal não pode ser marcada como manual neste estado "
                f"({log.get_resultado_display()}).",
            )
        else:
            marcar_log_rpa_eace_concluido_manualmente(log, usuario=request.user)
            messages.success(request, "Nota Fiscal marcada como concluída manualmente.")

    if _requisicao_htmx(request):
        return _fragmento_logs_rpa_eace_htmx(request, ri, next_url)
    return redirect(next_url)


# Processamento RPA manual (pedido do usuário, 2026-09-25): limite do
# upload de PDF/XML da NF corrigida recebida por fora do e-mail.
TAMANHO_MAXIMO_ARQUIVO_NF_MANUAL = 10 * 1024 * 1024


def _erro_arquivo_nf_manual(arquivo, extensao, rotulo):
    if not arquivo:
        return f"Selecione o arquivo {rotulo}."
    if not arquivo.name.lower().endswith(extensao):
        return f"O arquivo {rotulo} precisa ter a extensão {extensao}."
    if arquivo.size > TAMANHO_MAXIMO_ARQUIVO_NF_MANUAL:
        return f"O arquivo {rotulo} passa do limite de 10 MB."
    return None


@login_required
def ri_log_rpa_eace_criar_manual_view(request, pk):
    """Pedido do usuário (2026-09-25; a formalizar pelo Orquestrador em
    business_rules.md): cria um processamento RPA EACE novo a partir de
    PDF+XML enviados pelo usuário (NF corrigida que o financeiro mandou
    por fora do e-mail) e já coloca na fila (`criar_log_rpa_eace_manual`).
    Qualquer status do RI; Administrador e Analista."""
    ri = get_object_or_404(Ri.objects.select_related("escola"), pk=pk)
    next_url = request.POST.get("next") or ""
    if not next_url.startswith("/"):
        next_url = reverse("ri_detail", kwargs={"inep": ri.escola.inep})
    if request.user.is_visualizador:
        return HttpResponseForbidden("Somente Administrador ou Analista pode criar processamento manual.")

    if request.method == "POST" and _ri_somente_administrador(ri, request.user):
        messages.error(request, MENSAGEM_RI_SOMENTE_ADMINISTRADOR)
    elif request.method == "POST":
        arquivo_pdf = request.FILES.get("arquivo_pdf")
        arquivo_xml = request.FILES.get("arquivo_xml")
        erro = (
            _erro_arquivo_nf_manual(arquivo_pdf, ".pdf", "PDF da Nota Fiscal")
            or _erro_arquivo_nf_manual(arquivo_xml, ".xml", "XML")
        )
        if not erro and not ri.itens_relatorio_eace.exclude(num_osp="").exists():
            # Mesmo pré-requisito de "Processar" (`ri_log_rpa_eace_disparar_view`).
            erro = (
                'RI sem "Num OSP" (Sincronizador da Planilha EACE, FEAT-024) - '
                "não é possível disparar a RPA sem saber a OSP no portal."
            )
        if erro:
            messages.error(request, erro)
        else:
            criar_log_rpa_eace_manual(ri, arquivo_pdf, arquivo_xml, usuario=request.user)
            messages.success(request, "Processamento manual criado e enviado para a fila do RPA EACE.")

    if _requisicao_htmx(request):
        return _fragmento_logs_rpa_eace_htmx(request, ri, next_url)
    return redirect(next_url)


@login_required
def ri_log_rpa_eace_cancelar_view(request, pk):
    """Pedido do usuário (2026-09-25; a formalizar pelo Orquestrador em
    business_rules.md): cancela 1 processamento com NF errada — só
    "Pendente"/"Erro", motivo obrigatório. Cancelado não conta mais para o
    INEP (RN-056/RN-099). Qualquer status do RI; Administrador e Analista."""
    log = get_object_or_404(LogRpaEace.objects.select_related("ri", "ri__escola"), pk=pk)
    ri = log.ri
    next_url = request.POST.get("next") or ""
    if not next_url.startswith("/"):
        next_url = reverse("ri_detail", kwargs={"inep": ri.escola.inep})
    if request.user.is_visualizador:
        return HttpResponseForbidden("Somente Administrador ou Analista pode cancelar processamento.")

    if request.method == "POST" and _ri_somente_administrador(ri, request.user):
        messages.error(request, MENSAGEM_RI_SOMENTE_ADMINISTRADOR)
    elif request.method == "POST":
        motivo = (request.POST.get("motivo_cancelamento") or "").strip()
        if log.resultado not in (LogRpaEace.PENDENTE, LogRpaEace.ERRO):
            messages.error(
                request,
                "Só é possível cancelar processamento Pendente ou com Erro "
                f"(atual: {log.get_resultado_display()}).",
            )
        elif not motivo:
            messages.error(request, "Informe o motivo do cancelamento.")
        else:
            cancelar_log_rpa_eace(log, motivo[:200], usuario=request.user)
            messages.success(request, "Processamento cancelado — não conta mais para este INEP.")

    if _requisicao_htmx(request):
        return _fragmento_logs_rpa_eace_htmx(request, ri, next_url)
    return redirect(next_url)


@login_required
def ri_consultar_pendencias_eace_view(request, pk):
    """RN-063 (melhoria 2026-09-04): dispara 1 consulta somente-leitura ao
    portal EACE (`consultar_pendencias_portal_eace`) - roda na hora,
    dentro da própria requisição (pode levar dezenas de segundos, mesma
    ordem de grandeza de "Disparar RPA"), sem passar pela fila do RPA
    (RN-058): não sobe arquivo, então não concorre pela mesma garantia de
    "1 execução por vez" - só evita rodar junto de um upload real em
    andamento, pra não abrir 2 navegadores contra o mesmo login."""
    ri = get_object_or_404(Ri.objects.select_related("escola"), pk=pk)
    next_url = request.POST.get("next") or ""
    if not next_url.startswith("/"):
        next_url = reverse("ri_detail", kwargs={"inep": ri.escola.inep})

    if request.method == "POST" and _ri_somente_administrador(ri, request.user):
        messages.error(request, MENSAGEM_RI_SOMENTE_ADMINISTRADOR)
    elif request.method == "POST":
        if ri.logs_rpa_eace.filter(resultado=LogRpaEace.PROCESSANDO).exists():
            messages.error(
                request,
                "Uma Nota Fiscal está sendo enviada ao portal agora - tente consultar as "
                "pendências de novo assim que terminar.",
            )
        else:
            from apps.integracoes.eace.rpa import RpaEaceIndisponivel

            try:
                resultado = consultar_pendencias_portal_eace(ri)
            except ValueError:
                messages.error(
                    request,
                    'RI sem "Num OSP" (Sincronizador da Planilha EACE, FEAT-024) - '
                    "não é possível consultar o portal sem saber a OSP.",
                )
            except RpaEaceIndisponivel as exc:
                messages.error(request, str(exc))
            else:
                if resultado.sucesso:
                    messages.success(request, "Pendências do portal EACE atualizadas.")
                else:
                    messages.error(
                        request,
                        f"Não foi possível consultar o portal EACE (motivo: {resultado.motivo}).",
                    )

    if _requisicao_htmx(request):
        return _fragmento_logs_rpa_eace_htmx(request, ri, next_url)
    return redirect(next_url)


@login_required
def ri_validar_notas_fiscais_view(request, pk):
    """Botão "Validar Notas Fiscais" (tela do RI, após resposta do
    financeiro, RN-016): roda `validar_notas_fiscais_financeiro` (apps/ri/
    services.py), que confere se o financeiro faturou a Nota Fiscal (PDF
    recebido por e-mail) conforme os itens já confirmados no Lado
    Relatório EACE (3º lado). Roda na hora, dentro da própria requisição
    (mesmo padrão de "Consultar pendências no portal EACE") — só lê
    arquivos já salvos localmente, sem abrir navegador nem rede. Resultado
    fica gravado no histórico do RI (`RiHistorico.VALIDACAO_NF`); nunca
    bloqueia o fluxo do RI."""
    ri = get_object_or_404(Ri.objects.select_related("escola"), pk=pk)
    next_url = request.POST.get("next") or ""
    if not next_url.startswith("/"):
        next_url = reverse("ri_detail", kwargs={"inep": ri.escola.inep})

    if request.method == "POST" and _ri_somente_administrador(ri, request.user):
        messages.error(request, MENSAGEM_RI_SOMENTE_ADMINISTRADOR)
    elif request.method == "POST":
        resultados = validar_notas_fiscais_financeiro(ri, request.user)
        if not resultados:
            messages.error(
                request, "Nenhuma Nota Fiscal (PDF) recebida do financeiro para validar."
            )
        else:
            divergentes = [r for r in resultados if not r["ok"]]
            if divergentes:
                messages.error(
                    request,
                    f"{len(divergentes)} de {len(resultados)} Nota(s) Fiscal(is) com "
                    "divergência — ver detalhes no Histórico de comunicação.",
                )
            else:
                messages.success(
                    request,
                    f"{len(resultados)} Nota(s) Fiscal(is) conferem com o Relatório EACE.",
                )

    if _requisicao_htmx(request):
        historico_page_obj = Paginator(
            ri.historico.select_related("autor", "planilha_eace").prefetch_related(Prefetch("documentos", queryset=Documento.todos.all())),
            HISTORICO_ITENS_POR_PAGINA,
        ).get_page(1)
        return _fragmento_historico_htmx(request, ri, RiHistoricoForm(), historico_page_obj)
    return redirect(next_url)


@login_required
def ri_logs_rpa_eace_status_view(request, inep):
    """FEAT-033 (Fase 3, RN-058): endpoint leve para a tela consultar o
    estado dos logs periodicamente (`hx-trigger="every Ns"`) - a execução
    agora acontece no processo consumidor da fila, não na hora do clique
    (ver `ri_log_rpa_eace_disparar_view`), então a tela precisa perguntar
    de novo para saber quando um log saiu de "Na fila"/"Processando"."""
    escola = get_object_or_404(Escola, inep=inep)
    ri = Ri.objects.filter(escola=escola).order_by("-criado_em").first()
    if not ri:
        return HttpResponse("")
    return _fragmento_logs_rpa_eace_htmx(
        request, ri, request.GET.get("next") or "", incluir_mensagens=False, oob_logs=False,
    )


@login_required
def ri_log_rpa_eace_card_status_view(request, pk):
    """Polling POR CARD (correção 2026-09-08 — bug real reportado pelo
    usuário): antes, o polling de 5s trocava a `outerHTML` da SEÇÃO
    INTEIRA (`logs-rpa-eace-{{ ri.pk }}`, todos os cards de Nota Fiscal
    juntos) só para atualizar a barra de progresso de 1 log
    "Processando" — qualquer PDF/XML já escolhido no `<select>` de
    OUTRA Nota Fiscal ainda pendente ia embora junto a cada troca,
    impedindo o usuário de preparar a próxima NF enquanto uma primeira
    estava rodando. Agora só o card do próprio log que está "Na fila"/
    "Processando" faz polling de si mesmo (`hx-trigger` no card
    individual, `ri/_log_rpa_eace_card.html`) — os demais cards nunca são
    tocados por esse polling, então nenhuma seleção alheia se perde.

    Mesmo raciocínio de `oob=False` já aplicado em
    `ri_logs_rpa_eace_status_view` (RN-058, correção 2026-09-03): a
    resposta é o próprio alvo do `hx-get`/`hx-trigger` do card, então não
    pode also se marcar `hx-swap-oob` (as duas coisas competiriam pelo
    mesmo elemento)."""
    log = get_object_or_404(LogRpaEace.objects.select_related("ri", "ri__escola"), pk=pk)
    contexto = _contexto_logs_rpa_eace(log.ri, request.GET.get("next") or "", oob=False)
    log_atualizado = next((item for item in contexto["logs_rpa_eace"] if item.pk == log.pk), log)
    return render(
        request,
        "ri/_log_rpa_eace_card.html",
        {
            "log": log_atualizado,
            "next_url": contexto["next_url"],
            "documentos_pdf": contexto["documentos_pdf"],
            "documentos_xml": contexto["documentos_xml"],
        },
    )


def _fragmento_logs_rpa_eace_htmx(request, ri, next_url, incluir_mensagens=True, oob_logs=True):
    """FEAT-033 (Fase 2/3): fragmento devolvido a
    `ri_log_rpa_eace_disparar_view` (e ao polling de
    `ri_logs_rpa_eace_status_view`) - repõe a seção de logs (com o
    resultado/dados extraídos atualizados) e o pill de status (pode ter
    avançado sozinho, RN-056). `incluir_mensagens=False` no polling evita
    reenviar o toast (`core/_messages.html`) a cada consulta automática -
    são só mensagens de verdade novas (ex.: `messages.success` de outra
    ação), não haveria nada de novo pra mostrar.

    `oob_logs=False` no polling (bug real reportado pelo usuário em
    2026-09-03: a seção de logs só atualizava sozinha com F5) - a própria
    consulta de polling já tem como alvo direto esse elemento
    (`hx-get`/`hx-trigger` nele mesmo), então marcar a resposta também
    como `hx-swap-oob` faz as duas trocas competirem pelo mesmo elemento e
    a atualização automática trava. No disparo do log (`hx-swap="none"`
    no form), a seção de logs só chega à tela via OOB mesmo - por isso o
    padrão continua `True` ali."""
    html = render_to_string(
        "ri/_logs_rpa_eace_detail.html",
        _contexto_logs_rpa_eace(ri, next_url, oob=oob_logs),
        request=request,
    )
    html += render_to_string(
        "ri/_status_pill_detail.html",
        {
            "ri": ri,
            "next_url": next_url,
            "status_ri_manuais": STATUS_RI_MANUAIS,
            "status_ri_opcoes_disponiveis": _status_ri_opcoes_disponiveis(ri),
            "usuario_administrador": request.user.is_administrador,
        },
        request=request,
    )
    if incluir_mensagens:
        html += render_to_string("core/_messages.html", request=request)
    return HttpResponse(html)


# FEAT-048: valores aceitos pelo filtro "Status" da tela "Projeto > Fila"
# - "andamento" (padrão, pedido explícito do usuário) e "todos" não são
# `resultado` de verdade, só atalhos pra um grupo deles; os 4 do meio são
# o próprio `LogRpaEace.resultado`. "Pendente" fica fora de propósito -
# log criado mas ainda não disparado (RN-058) não chegou a entrar na
# fila, não é o que esta tela se propõe a mostrar (nem com "Todos").
STATUS_FILTRO_FILA_RPA_EACE_ANDAMENTO = "andamento"
STATUS_FILTRO_FILA_RPA_EACE_TODOS = "todos"
STATUS_FILTRO_FILA_RPA_EACE_CHOICES = [
    (STATUS_FILTRO_FILA_RPA_EACE_ANDAMENTO, "Em andamento (Na fila + Processando)"),
    (LogRpaEace.NA_FILA, "Na fila"),
    (LogRpaEace.PROCESSANDO, "Processando"),
    (LogRpaEace.SUCESSO, "Processado"),
    (LogRpaEace.ATENCAO, "Atenção (NF já estava no portal)"),
    (LogRpaEace.ERRO, "Erro"),
    (STATUS_FILTRO_FILA_RPA_EACE_TODOS, "Todos"),
]


def _parse_data_processamento_filtro(valor):
    """`<input type="date">` manda sempre `AAAA-MM-DD` (ISO, padrão do
    HTML5) quando preenchido - `None` (filtro ignorado) pra qualquer outra
    coisa, nunca erro 500 (CLAUDE.md §9)."""
    try:
        return date.fromisoformat((valor or "").strip())
    except ValueError:
        return None


@login_required
def fila_rpa_eace_view(request):
    """FEAT-048 (a formalizar pelo Orquestrador em business_rules.md;
    pedido do usuário, 2026-09-14): "Projeto > Fila" - grid único com
    TODOS os logs do RPA EACE do sistema (não mais por RI), pra
    acompanhar de um só lugar a fila serializada (RN-058). Filtros: INEP,
    Status e Data Processamento.

    Por padrão (`?status` ausente/"andamento") mostra só o que está em
    andamento - "Na fila" e "Processando" - pedido explícito do usuário;
    "Todos" acrescenta o que já terminou ("Sucesso"/"Erro"); um status
    específico (ex.: "Erro") filtra só ele.

    RN (pedido do usuário, 2026-09-14): a tela nunca carrega tudo do
    banco pra paginar em Python - `Paginator` recebe a `QuerySet` já
    filtrada (não uma lista), então cada página vira 1 `SELECT ... LIMIT
    10 OFFSET N` (+ 1 `COUNT` pro total de páginas) - só os 10 registros
    da página atual saem do banco, mesmo com milhares de logs finalizados
    acumulados ("Todos"/"Processado"/"Erro").

    Ordenado por prioridade (Processando > Na fila > finalizados) só nas
    2 visões que misturam mais de 1 `resultado` ("Em andamento"/"Todos");
    com um status específico escolhido, ordena só por ele (fila em ordem
    de chegada - RN-058 -, finalizados do mais recente pro mais antigo).
    Reaproveita `_posicoes_na_fila` (já usado no card por RI) pra a
    posição de cada "Na fila" na página atual - a fila é única pro
    sistema todo, a posição não muda ao olhar daqui em vez de dentro do
    RI."""
    inep_filtro = (request.GET.get("inep") or "").strip()
    status_filtro = request.GET.get("status") or STATUS_FILTRO_FILA_RPA_EACE_ANDAMENTO
    if status_filtro not in dict(STATUS_FILTRO_FILA_RPA_EACE_CHOICES):
        status_filtro = STATUS_FILTRO_FILA_RPA_EACE_ANDAMENTO
    data_processamento_filtro = _parse_data_processamento_filtro(request.GET.get("data_processamento"))

    qs = LogRpaEace.objects.select_related("ri", "ri__escola", "documento_pdf", "robo")

    if status_filtro == STATUS_FILTRO_FILA_RPA_EACE_TODOS:
        qs = qs.filter(resultado__in=(
            LogRpaEace.NA_FILA, LogRpaEace.PROCESSANDO, LogRpaEace.SUCESSO, LogRpaEace.ATENCAO, LogRpaEace.ERRO,
        ))
    elif status_filtro == STATUS_FILTRO_FILA_RPA_EACE_ANDAMENTO:
        qs = qs.filter(resultado__in=(LogRpaEace.NA_FILA, LogRpaEace.PROCESSANDO))
    else:
        qs = qs.filter(resultado=status_filtro)

    if inep_filtro:
        qs = qs.filter(ri__escola__inep__icontains=inep_filtro)

    if data_processamento_filtro:
        # RN-058: sem 1 único campo "data de processamento" pra todo
        # `resultado` (finalizado usa `executado_em`; "Na fila" só tem
        # `enfileirado_em`; nunca disparado só tem `criado_em`) - filtra
        # pela mesma data que a coluna "Quando" da tabela mostra pra
        # aquela linha (`COALESCE`, resolvido no banco).
        qs = qs.annotate(
            data_efetiva=Coalesce("executado_em", "enfileirado_em", "criado_em")
        ).filter(data_efetiva__date=data_processamento_filtro)

    if status_filtro in (STATUS_FILTRO_FILA_RPA_EACE_ANDAMENTO, STATUS_FILTRO_FILA_RPA_EACE_TODOS):
        qs = qs.annotate(
            prioridade=Case(
                When(resultado=LogRpaEace.PROCESSANDO, then=Value(0)),
                When(resultado=LogRpaEace.NA_FILA, then=Value(1)),
                default=Value(2),
                output_field=IntegerField(),
            )
        ).order_by("prioridade", "-prioritario", "enfileirado_em", "criado_em")
    elif status_filtro in (LogRpaEace.SUCESSO, LogRpaEace.ATENCAO, LogRpaEace.ERRO):
        qs = qs.order_by("-executado_em", "-criado_em")
    else:
        qs = qs.order_by("-prioritario", "enfileirado_em", "criado_em")

    paginator = Paginator(qs, 10)
    page_obj = paginator.get_page(request.GET.get("page"))

    from .fila_rpa_eace import BDO, MIP, RI, posicoes_na_fila

    posicoes = posicoes_na_fila()
    for log in page_obj:
        if log.resultado == LogRpaEace.NA_FILA:
            log.posicao_na_fila = posicoes.get((RI, log.pk))

    page_mip = Paginator(
        logs_mip_para_fila(status_filtro, inep_filtro, data_processamento_filtro), 10
    ).get_page(request.GET.get("page_mip"))
    for log in page_mip:
        if log.resultado == LogRpaEaceMip.NA_FILA:
            log.posicao_na_fila = posicoes.get((MIP, log.pk))
    configuracao_fila = TravaFilaRpaEace.configuracao()
    # NFs do BDO (2026-11-13): mesmo worker; o BDO nao e por INEP (o filtro de INEP nao se aplica)
    from apps.escolas.leitura_eace_bdo import mensagem_motivo_bdo
    from apps.escolas.models import NotaFiscalBdo
    from apps.escolas.nf_bdo import notas_para_fila

    page_bdo = Paginator(notas_para_fila(status_filtro, data_processamento_filtro), 10).get_page(request.GET.get("page_bdo"))
    for nota in page_bdo:
        nota.motivo_erro_legivel = mensagem_motivo_bdo(nota.motivo_erro) if nota.motivo_erro else ""
        # FEAT-061: só a NF do BDO com prioridade tem posição na fila do RI/MIP.
        nota.posicao_na_fila = posicoes.get((BDO, nota.pk)) if nota.situacao == NotaFiscalBdo.NA_FILA else None

    return render(
        request,
        "ri/fila_rpa_eace.html",
        {
            "page_obj": page_obj,
            "status_filtro": status_filtro,
            "status_opcoes": STATUS_FILTRO_FILA_RPA_EACE_CHOICES,
            "inep_filtro": inep_filtro,
            "data_processamento_filtro": data_processamento_filtro,
            # Pedido do usuário (2026-09-29): a mesma fila leva também o
            # envio da NF dos LOTEs do MIP (`apps.escolas.rpa_mip_lote`,
            # log próprio) - seção "MIP" abaixo da tabela do RI, mesmos
            # filtros, paginação própria (`?page_mip=`); totais somam os 2.
            "page_mip": page_mip,
            "page_bdo": page_bdo,
            # FEAT-061: prioridade da fila (só o Administrador altera).
            "configuracao_fila": configuracao_fila,
            "fila_prioritaria_opcoes": TravaFilaRpaEace.FILA_PRIORITARIA_CHOICES,
            # Painel para TV (pedido do usuário, 2026-11-11) - botão só
            # aparece com FILA_TV_TOKEN configurado.
            "fila_tv_url": (
                reverse("fila_tv", kwargs={"token": settings.FILA_TV_TOKEN}) if settings.FILA_TV_TOKEN else ""
            ),
            "total_na_fila": LogRpaEace.objects.filter(resultado=LogRpaEace.NA_FILA).count()
            + LogRpaEaceMip.objects.filter(resultado=LogRpaEaceMip.NA_FILA).count()
            + NotaFiscalBdo.objects.filter(situacao=NotaFiscalBdo.NA_FILA).count(),
            "total_processando": LogRpaEace.objects.filter(resultado=LogRpaEace.PROCESSANDO).count()
            + LogRpaEaceMip.objects.filter(resultado=LogRpaEaceMip.PROCESSANDO).count()
            + NotaFiscalBdo.objects.filter(situacao=NotaFiscalBdo.PROCESSANDO).count(),
        },
    )


@login_required
@require_POST
def fila_rpa_eace_prioridade_view(request):
    """FEAT-061: define a fila prioritária ("RI", "MIP" ou nenhuma). Só o
    Administrador. Vale até alguém desligar (pedido do usuário)."""
    if not request.user.is_administrador:
        return HttpResponseForbidden("Somente Administrador pode alterar a prioridade da fila.")
    fila = (request.POST.get("fila_prioritaria") or "").strip()
    if fila not in dict(TravaFilaRpaEace.FILA_PRIORITARIA_CHOICES):
        messages.error(request, "Fila inválida.")
        return redirect("fila_rpa_eace")
    configuracao = TravaFilaRpaEace.configuracao()
    anterior = configuracao.get_fila_prioritaria_display()
    configuracao.fila_prioritaria = fila
    configuracao.fila_prioritaria_por = request.user
    configuracao.fila_prioritaria_em = timezone.now()
    configuracao.save(update_fields=["fila_prioritaria", "fila_prioritaria_por", "fila_prioritaria_em"])
    auditar(
        request.user, Auditoria.ALTERACAO_CAMPO, entidade="FilaRpaEace", entidade_id=configuracao.pk,
        campo="Fila prioritária", valor_anterior=anterior, valor_novo=configuracao.get_fila_prioritaria_display(),
    )
    if fila:
        messages.success(request, f"Prioridade da fila: {fila} passa na frente (prioridade individual continua valendo mais).")
    else:
        messages.success(request, "Prioridade da fila desligada: a fila volta para a ordem de chegada.")
    return redirect("fila_rpa_eace")


@login_required
@require_POST
def fila_rpa_eace_priorizar_view(request, tipo, pk):
    """FEAT-061: marca/desmarca um processo "Na fila" como prioritário
    (passa na frente de tudo, inclusive da fila prioritária). Só o
    Administrador; quem já está "Processando" não é interrompido."""
    from apps.escolas.models import NotaFiscalBdo

    from .fila_rpa_eace import BDO, MIP, RI

    if not request.user.is_administrador:
        return HttpResponseForbidden("Somente Administrador pode priorizar processos da fila.")
    modelo = {RI: LogRpaEace, MIP: LogRpaEaceMip, BDO: NotaFiscalBdo}.get(tipo)
    if modelo is None:
        raise Http404
    log = get_object_or_404(modelo, pk=pk)
    situacao = log.situacao if tipo == BDO else log.resultado
    if situacao != modelo.NA_FILA:
        messages.error(request, 'Só dá para priorizar um processo que está "Na fila".')
        return redirect("fila_rpa_eace")
    priorizar = request.POST.get("prioritario") == "1"
    log.prioritario = priorizar
    log.priorizado_por = request.user if priorizar else None
    log.priorizado_em = timezone.now() if priorizar else None
    log.save(update_fields=["prioritario", "priorizado_por", "priorizado_em"])
    rotulo = f"{tipo} #{log.pk}"
    if tipo == RI:
        # Linha do tempo do RI + auditoria (`_registrar_log_campo` faz as 2).
        _registrar_log_campo(
            log.ri, request.user, f"RPA EACE (Nota Fiscal #{log.pk})", "",
            "Prioridade na fila" if priorizar else "Prioridade na fila retirada",
        )
    else:
        auditar(
            request.user, Auditoria.ALTERACAO_CAMPO, entidade="FilaRpaEace", entidade_id=log.pk,
            campo=f"Prioridade ({rotulo})", valor_anterior="", valor_novo="Sim" if priorizar else "Não",
        )
    messages.success(
        request, f"{rotulo} {'vai na frente da fila' if priorizar else 'voltou para a ordem normal da fila'}.",
    )
    return redirect("fila_rpa_eace")


@login_required
def ri_responsavel_update_view(request, pk):
    """RN-012: reatribuição manual do responsável do RI, a partir de um
    <select> com os usuários do sistema — usado tanto pelo drill-down do
    grid (FEAT-007) quanto pela tela de detalhe (FEAT-004). Mesma
    permissão de edição do resto do RI (RN-004: Administrador e Analista,
    sem perfil exclusivo).

    FEAT-019: via HTMX, responde com um fragmento (formulário + mensagem)
    em vez de recarregar a página; o campo `origem` (grid ou detail) diz
    qual dos dois formulários — o do drill-down do grid ou o do
    cabeçalho da tela de detalhe — deve ser reposto. Sem o header do
    HTMX, mantém o POST + redirect de sempre."""
    ri = get_object_or_404(Ri, pk=pk)
    next_url = request.POST.get("next") or ""
    if not next_url.startswith("/"):
        next_url = reverse("grid_inep")
    origem = request.POST.get("origem") or "grid"

    if request.method == "POST" and _ri_somente_administrador(ri, request.user):
        messages.error(request, MENSAGEM_RI_SOMENTE_ADMINISTRADOR)
    elif request.method == "POST":
        novo_responsavel_id = request.POST.get("responsavel")
        if not novo_responsavel_id:
            messages.error(request, "Selecione um responsável.")
        else:
            novo_responsavel = get_object_or_404(User, pk=novo_responsavel_id)
            if novo_responsavel_id != str(ri.responsavel_id):
                _trocar_responsavel_com_log(ri, novo_responsavel, request.user)
            messages.success(request, "Responsável do RI atualizado.")

    if _requisicao_htmx(request):
        return _fragmento_responsavel_htmx(request, ri, next_url, origem)
    return redirect(next_url)


def _fragmento_responsavel_htmx(request, ri, next_url, origem):
    """FEAT-019: fragmento out-of-band devolvido a
    `ri_responsavel_update_view` quando a troca vem do HTMX."""
    template = (
        "ri/_responsavel_form_detail.html" if origem == "detail" else "ri/_responsavel_form_grid.html"
    )
    contexto = {"ri": ri, "next_url": next_url, "usuarios": User.objects.order_by("username")}
    html = render_to_string(template, contexto, request=request)
    html += render_to_string("core/_messages.html", request=request)
    return HttpResponse(html)


MIME_PLANILHA_FATURAMENTO = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

# Vencimento da NF = data de geração da planilha (envio do e-mail ou
# clique em "Baixar planilha") + 30 dias corridos — não a própria data
# de geração (correção 2026-08-31, RN-013 desatualizada nesse ponto).
DIAS_VENCIMENTO_PLANILHA_FATURAMENTO = 30


@login_required
def ri_enviar_email_financeiro_view(request, pk):
    """FEAT-008/RF-16-18, RN-009: recebe o envio da tela de composição de
    e-mail (De automático/Para/Cc/Assunto/Anexo/Mensagem), aberta pelo
    botão único do grid. Gera a planilha de faturamento com os itens do
    lado IXC (sempre anexada, RN-013 — substitui o PDF gerado antes)
    mais o anexo extra opcional, envia o e-mail com os dados confirmados
    na tela, registra o envio (`EmailFinanceiroLog` e linha do tempo da
    FEAT-014) e muda o status do RI para "Aguardando financeiro"
    (automático, RF-18). O código de rastreio (RN-009) é garantido no
    assunto mesmo que o usuário o edite/remova na tela."""
    ri = get_object_or_404(Ri, pk=pk)
    next_url = request.POST.get("next") or ""
    if not next_url.startswith("/"):
        next_url = reverse("grid_inep")

    if request.method == "POST":
        if ri.status != Ri.ENVIO_EMAIL_FATURAMENTO:
            messages.error(request, 'Esse RI não está em "Envio de Email para faturamento".')
            return redirect(next_url)

        form = RiEmailFinanceiroForm(request.POST, request.FILES)
        if not form.is_valid():
            for erros_campo in form.errors.values():
                for erro in erros_campo:
                    messages.error(request, erro)
            return redirect(next_url)

        # RN-013: sem a planilha não há o que anexar/enviar — bloqueia
        # antes de mexer em qualquer outro dado do RI (mesma mensagem
        # objetiva do botão "Baixar planilha").
        cfop = form.cleaned_data["cfop"]
        try:
            planilha_bytes = gerar_planilha_faturamento(
                ri,
                data_vencimento=timezone.localdate()
                + timedelta(days=DIAS_VENCIMENTO_PLANILHA_FATURAMENTO),
                cfop=cfop,
            )
        except PlanilhaFaturamentoError as erro:
            messages.error(request, str(erro))
            return redirect(next_url)

        destinatarios = form.cleaned_data["para"]
        copia = form.cleaned_data["cc"]
        mensagem = form.cleaned_data["mensagem"]

        ri.observacoes_envio_financeiro = mensagem
        ri.dados_financeiro_confirmados_em = timezone.now()
        ri.save(
            update_fields=[
                "observacoes_envio_financeiro",
                "dados_financeiro_confirmados_em",
                "atualizado_em",
            ]
        )

        # RN-009: o código de rastreio precisa sobreviver mesmo se o
        # usuário editar o campo Assunto na tela de composição.
        codigo = montar_codigo_rastreio(ri.escola.inep, timezone.localdate())
        assunto = form.cleaned_data["assunto"]
        if codigo not in assunto:
            assunto = montar_assunto_com_codigo(codigo, assunto)

        corpo = montar_corpo_email_financeiro(ri)
        nome_planilha = nome_arquivo_planilha_faturamento(ri.escola)

        anexo_extra = form.cleaned_data.get("anexo_extra")
        # E-mail primeiro; se falhar, o financeiro recebe pela integração
        # (pedido do usuário, 2026-11-13 - envio_financeiro.py).
        envio = enviar_ao_financeiro(
            ri=ri,
            assunto=assunto,
            corpo=corpo,
            para=destinatarios,
            copia=copia,
            nome_planilha=nome_planilha,
            planilha_bytes=planilha_bytes,
            tipo_planilha=MIME_PLANILHA_FATURAMENTO,
            usuario=request.user,
            anexo_extra=(
                (anexo_extra.name, anexo_extra.read(), anexo_extra.content_type) if anexo_extra else None
            ),
        )

        EmailFinanceiroLog.objects.create(
            ri=ri,
            direcao=EmailFinanceiroLog.ENVIADO,
            remetente=settings.DEFAULT_FROM_EMAIL,
            destinatarios=(
                "Para: " + ", ".join(destinatarios) + "; Cc: " + ", ".join(copia)
            ),
            assunto=assunto,
            anexo_pdf=nome_planilha,
        )
        auditar(
            request.user,
            Auditoria.ENVIO_EMAIL,
            entidade="Ri",
            entidade_id=ri.pk,
            campo="assunto",
            valor_novo=assunto,
            ip_origem=request.META.get("REMOTE_ADDR"),
        )
        entrada_email = RiHistorico(
            ri=ri,
            tipo=RiHistorico.EMAIL,
            autor=request.user,
            mensagem=(
                f"E-mail enviado ao financeiro (CFOP {cfop}). Assunto: {assunto}" + texto_canal(envio)
            ),
        )
        entrada_email.anexo.save(nome_planilha, ContentFile(planilha_bytes), save=False)
        entrada_email.save()

        trocar_status_com_log(ri, Ri.AGUARDANDO_FINANCEIRO, request.user)
        if envio.canal == EnvioFinanceiro.API:
            messages.warning(
                request,
                "O servidor de e-mail está fora do ar: a planilha foi enviada ao financeiro pela integração "
                "direta entre os sistemas. Status do RI atualizado.",
            )
        else:
            messages.success(request, "E-mail enviado ao financeiro. Status do RI atualizado.")

    return redirect(next_url)


@login_required
def ri_baixar_planilha_financeiro_view(request, pk):
    """FEAT-017/RN-013: baixa a mesma planilha de faturamento que seria
    anexada ao e-mail (sem enviar nada), para o usuário validar os dados
    antes de confirmar o envio — botão "Baixar planilha" na tela de
    composição (FEAT-008)."""
    ri = get_object_or_404(Ri, pk=pk)
    next_url = request.GET.get("next") or ""
    if not next_url.startswith("/"):
        next_url = reverse("grid_inep")

    try:
        planilha_bytes = gerar_planilha_faturamento(
            ri,
            data_vencimento=timezone.localdate()
            + timedelta(days=DIAS_VENCIMENTO_PLANILHA_FATURAMENTO),
            # mesmo CFOP escolhido na janela (o link leva o valor da lista);
            # vazio bloqueia (pedido do usuário, 2026-12-15)
            cfop=request.GET.get("cfop") or "",
        )
    except PlanilhaFaturamentoError as erro:
        messages.error(request, str(erro))
        return redirect(next_url)

    nome_planilha = nome_arquivo_planilha_faturamento(ri.escola)
    resposta = HttpResponse(planilha_bytes, content_type=MIME_PLANILHA_FATURAMENTO)
    # Nome da escola pode ter acento — filename comum (fallback ASCII) +
    # filename* (RFC 5987/6266) para o navegador mostrar o nome completo.
    nome_ascii = nome_planilha.encode("ascii", "ignore").decode("ascii") or "faturamento.xlsx"
    resposta["Content-Disposition"] = (
        f'attachment; filename="{nome_ascii}"; filename*=UTF-8\'\'{quote(nome_planilha)}'
    )
    return resposta


MENSAGEM_COMPLEMENTAR_SEM_PERMISSAO = (
    "O faturamento complementar só pode ser feito por Administrador ou Analista."
)


def _pode_faturamento_complementar(user, ri):
    """Faturamento complementar (v1.6.0): mesma permissão do envio normal ao
    financeiro - Administrador e Analista; com o INEP em "Processo
    Concluído" (MIP), só Administrador (`_lado_ixc_editavel`). Vale em
    qualquer status do RI."""
    return ri is not None and _lado_ixc_editavel(user, ri)


def _assunto_sugerido_complementar(escola, hoje, numero):
    codigo = montar_codigo_rastreio_complementar(escola.inep, hoje, numero)
    return montar_assunto_com_codigo(
        codigo, f"Faturamento EACE complementar — INEP {escola.inep} — {escola.nome}"
    )


def _contexto_cancelamento_eace(ri, user):
    """Botão "Cancelado pela EACE" da tela do RI: só aparece com e-mail enviado ao financeiro neste processo; mesma
    permissão do envio (Administrador e Analista). Bloqueado (MIP, robô rodando, complementar): botão desabilitado
    com o motivo."""
    if ri is None or not _lado_ixc_editavel(user, ri):
        return {"pode_cancelar_eace": False}
    bloqueio = motivo_bloqueio_cancelamento(ri)
    if bloqueio == "Este RI não tem e-mail enviado ao financeiro para cancelar.":
        return {"pode_cancelar_eace": False}
    return {"pode_cancelar_eace": True, "bloqueio_cancelar_eace": bloqueio}


@login_required
@require_POST
def ri_cancelar_eace_view(request, pk):
    """Processo cancelado pela EACE (pedido do usuário, 2026-11-13): com o motivo, o RI volta para "Implantação
    EACE" e o envio ao financeiro, a resposta e os logs do RPA deixam de valer (`cancelamento_eace.py`)."""
    ri = get_object_or_404(Ri.objects.select_related("escola"), pk=pk)
    next_url = request.POST.get("next") or ""
    if not next_url.startswith("/"):
        next_url = reverse("ri_detail", kwargs={"inep": ri.escola.inep})
    if not _lado_ixc_editavel(request.user, ri):
        messages.error(request, "Você não tem permissão para cancelar o processo deste RI.")
        return redirect(next_url)
    try:
        cancelar_pela_eace(ri, request.POST.get("motivo"), request.user, request.META.get("REMOTE_ADDR"))
    except CancelamentoEaceError as erro:
        messages.error(request, str(erro))
    else:
        messages.success(request, 'Processo cancelado pela EACE: o RI voltou para "Implantação EACE". O e-mail '
                                  "enviado e a resposta do financeiro ficaram só no histórico, e o financeiro é "
                                  "avisado pela integração.")
    return redirect(next_url)


def _contexto_faturamento_complementar(ri, user):
    """Dados do modal "Faturamento complementar" na tela do RI."""
    if ri is None:
        return {"pode_faturamento_complementar": False}
    complementares = list(
        ri.faturamentos_complementares.select_related("historico_envio", "enviado_por").order_by("numero")
    )
    rascunho = next((c for c in complementares if c.status == FaturamentoComplementar.RASCUNHO), None)
    numero = rascunho.numero if rascunho else FaturamentoComplementar.proximo_numero(ri)
    catalogo = list(catalogo_faturamento_complementar(ri.escola))
    for kit in catalogo:
        kit.rotulo_complementar = kit.descricao_curta or kit.descricao
    return {
        "pode_faturamento_complementar": _pode_faturamento_complementar(user, ri),
        "complementares": [c for c in complementares if c.status != FaturamentoComplementar.RASCUNHO],
        "complementar_rascunho": rascunho,
        "complementar_numero": numero,
        "complementar_catalogo": catalogo,
        "complementar_osps": osps_do_ri(ri),
        "complementar_assunto_sugerido": _assunto_sugerido_complementar(ri.escola, timezone.localdate(), numero),
    }


def _linhas_complementar_do_post(post):
    produtos = post.getlist("item_produto")
    quantidades = post.getlist("item_quantidade")
    osps = post.getlist("item_osp")
    valores = post.getlist("item_valor")
    total = max(len(produtos), len(quantidades))
    return [
        (
            produtos[i] if i < len(produtos) else "",
            quantidades[i] if i < len(quantidades) else "",
            osps[i] if i < len(osps) else "",
            valores[i] if i < len(valores) else "",
        )
        for i in range(total)
    ]


@login_required
def ri_faturamento_complementar_view(request, pk):
    """Faturamento complementar (pedido do usuário, 2026-11-12, v1.6.0):
    janela "Faturamento complementar" da tela do RI. `acao=baixar` gera e
    devolve a planilha (guarda o rascunho C<n>); `acao=enviar` envia a
    planilha ao financeiro com o código `RI-AAAAMMDD-INEP-C<n>` no assunto.
    Os itens ficam só no `FaturamentoComplementar` e no histórico do RI -
    não alteram o 2º/3º lado, o status do RI nem o do MIP. Qualquer status
    do RI; mesma permissão do envio normal (`_pode_faturamento_complementar`)."""
    ri = get_object_or_404(Ri.objects.select_related("escola"), pk=pk)
    next_url = request.POST.get("next") or ""
    if not next_url.startswith("/"):
        next_url = reverse("ri_detail", kwargs={"inep": ri.escola.inep})
    if request.method != "POST":
        return redirect(next_url)
    if not _pode_faturamento_complementar(request.user, ri):
        messages.error(
            request,
            MENSAGEM_RI_SOMENTE_ADMINISTRADOR
            if _ri_somente_administrador(ri, request.user)
            else MENSAGEM_COMPLEMENTAR_SEM_PERMISSAO,
        )
        return redirect(next_url)

    acao = request.POST.get("acao")
    if acao not in ("baixar", "enviar"):
        messages.error(request, "Ação inválida.")
        return redirect(next_url)
    cfop = request.POST.get("cfop") or ""
    if not cfop:
        messages.error(request, MENSAGEM_CFOP_OBRIGATORIO)
        return redirect(next_url)
    if cfop not in dict(CFOPS_PLANILHA_FATURAMENTO):
        messages.error(request, f"CFOP inválido: {cfop}. Escolha um CFOP da lista.")
        return redirect(next_url)
    try:
        itens = montar_itens_faturamento_complementar(ri, _linhas_complementar_do_post(request.POST))
    except FaturamentoComplementarError as erro:
        messages.error(request, f"Faturamento complementar: {erro}")
        return redirect(next_url)

    destinatarios = copia = None
    if acao == "enviar":
        form = RiEmailFinanceiroForm(request.POST)
        if not form.is_valid():
            for erros_campo in form.errors.values():
                for erro in erros_campo:
                    messages.error(request, erro)
            return redirect(next_url)
        destinatarios = form.cleaned_data["para"]
        copia = form.cleaned_data["cc"]

    hoje = timezone.localdate()
    with transaction.atomic():
        # Um rascunho por RI: "Baixar planilha" e "Enviar" reaproveitam o
        # mesmo C<n> até o envio (a numeração não pula).
        Ri.objects.select_for_update().filter(pk=ri.pk).first()
        complementar = ri.faturamentos_complementares.filter(status=FaturamentoComplementar.RASCUNHO).first()
        if complementar is None:
            complementar = FaturamentoComplementar(
                ri=ri, numero=FaturamentoComplementar.proximo_numero(ri), criado_por=request.user,
            )
        complementar.itens = itens
        complementar.cfop = cfop
        complementar.observacoes = (request.POST.get("observacoes") or "").strip()
        complementar.data_vencimento = hoje + timedelta(days=DIAS_VENCIMENTO_PLANILHA_FATURAMENTO)
        complementar.save()

    try:
        planilha_bytes = gerar_planilha_faturamento_complementar(complementar)
    except PlanilhaFaturamentoError as erro:
        messages.error(request, str(erro))
        return redirect(next_url)
    nome_planilha = nome_arquivo_planilha_faturamento(ri.escola, complementar=complementar.numero)

    if acao == "baixar":
        resposta = HttpResponse(planilha_bytes, content_type=MIME_PLANILHA_FATURAMENTO)
        nome_ascii = nome_planilha.encode("ascii", "ignore").decode("ascii") or "faturamento_complementar.xlsx"
        resposta["Content-Disposition"] = (
            f'attachment; filename="{nome_ascii}"; filename*=UTF-8\'\'{quote(nome_planilha)}'
        )
        return resposta

    codigo = montar_codigo_rastreio_complementar(ri.escola.inep, hoje, complementar.numero)
    assunto = form.cleaned_data["assunto"]
    if not assunto_contem_codigo(assunto, codigo):
        assunto = montar_assunto_com_codigo(codigo, assunto)
    # E-mail primeiro; se falhar, o financeiro recebe pela integração
    # (pedido do usuário, 2026-11-13 - envio_financeiro.py).
    envio = enviar_ao_financeiro(
        ri=ri,
        complementar=complementar,
        assunto=assunto,
        corpo=montar_corpo_email_complementar(complementar),
        para=destinatarios,
        copia=copia,
        nome_planilha=nome_planilha,
        planilha_bytes=planilha_bytes,
        tipo_planilha=MIME_PLANILHA_FATURAMENTO,
        usuario=request.user,
    )

    EmailFinanceiroLog.objects.create(
        ri=ri,
        direcao=EmailFinanceiroLog.ENVIADO,
        remetente=settings.DEFAULT_FROM_EMAIL,
        destinatarios="Para: " + ", ".join(destinatarios) + "; Cc: " + ", ".join(copia),
        assunto=assunto,
        anexo_pdf=nome_planilha,
        faturamento_complementar=complementar,
    )
    auditar(
        request.user,
        Auditoria.ENVIO_EMAIL,
        entidade="Ri",
        entidade_id=ri.pk,
        campo="faturamento_complementar",
        valor_novo=assunto,
        ip_origem=request.META.get("REMOTE_ADDR"),
    )
    resumo_itens = "; ".join(
        f"{item['descricao']} x{item['quantidade']}" + (f" (OSP {item['num_osp']})" if item.get("num_osp") else "")
        for item in itens
    )
    entrada_email = RiHistorico(
        ri=ri,
        tipo=RiHistorico.EMAIL,
        autor=request.user,
        faturamento_complementar=complementar,
        mensagem=(
            f"Faturamento complementar {complementar.rotulo} enviado ao financeiro (CFOP {cfop}, "
            f"total R$ {complementar.total:.2f}). Itens: {resumo_itens}."
            + (f" Observações: {complementar.observacoes}." if complementar.observacoes else "")
            + f" Assunto: {assunto}"
            + texto_canal(envio)
        ),
    )
    entrada_email.anexo.save(nome_planilha, ContentFile(planilha_bytes), save=False)
    entrada_email.save()

    complementar.status = FaturamentoComplementar.ENVIADO
    complementar.codigo_rastreio = codigo
    complementar.assunto = assunto
    complementar.enviado_por = request.user
    complementar.enviado_em = timezone.now()
    complementar.historico_envio = entrada_email
    complementar.save(
        update_fields=["status", "codigo_rastreio", "assunto", "enviado_por", "enviado_em", "historico_envio"]
    )
    if envio.canal == EnvioFinanceiro.API:
        messages.warning(
            request,
            f"O servidor de e-mail está fora do ar: o faturamento complementar {complementar.rotulo} foi "
            "enviado ao financeiro pela integração direta entre os sistemas. O status do RI não mudou.",
        )
    else:
        messages.success(
            request,
            f"Faturamento complementar {complementar.rotulo} enviado ao financeiro. O status do RI não mudou.",
        )
    return redirect(next_url)


@login_required
@never_cache
def ri_detail_view(request, inep):
    """FEAT-004: cadastro manual do RI e dos 3 lados de um INEP já
    existente (Escola) — Kit declarado (1º), IXC (2º) e Relatório EACE
    (3º, novo em 2026-08-22). Sem RI ainda, a tela só oferece iniciar um
    (`ri_iniciar`). Kit declarado e Relatório EACE só aceitam lançar item
    novo — nunca editar ou excluir um já salvo (RN-002/RN-003); IXC aceita
    editar e excluir. Lançamento do IXC (RN-011, ajustada em 2026-08-24):
    "KIT Instalado" (obrigatório) + "Produtos" via "+" — descrição dos dois
    vem do catálogo `KitPadrao` (aba LPU do CONSOLIDADO EACE.xlsx,
    RN-010/FEAT-015), filtrado por `Escola.lote`; cada linha vira um
    `RiItemIxc` normal.

    `@never_cache` (bug reportado pelo usuário, 2026-08-24): sem cabeçalho
    de cache, o navegador guardava uma cópia antiga desta página e a
    reexibia num F5 comum — o bloco "Produtos" aparecia com linhas que na
    verdade eram de uma versão anterior renderizada em memória do próprio
    navegador, não do servidor (o formset sempre nasce com 0 linhas aqui;
    confirmado lendo o contexto de resposta direto, sem passar pelo
    navegador). `never_cache` força o navegador a sempre buscar a versão
    atual no servidor.
    """
    escola = get_object_or_404(Escola, inep=inep)
    ri = (
        Ri.objects.filter(escola=escola)
        .order_by("-criado_em")
        .prefetch_related("itens_eace", "itens_ixc", "itens_relatorio_eace")
        .first()
    )

    # RN-010 ampliada/FEAT-016: parte das escolas tem Escola.kit_inicial só
    # com o número do KIT (ex.: "4"), não o texto completo — resolve pelo
    # catálogo para exibir a descrição de verdade. Usa a Descrição curta
    # (RN-011), mesma nomenclatura já usada no Lado IXC — a completa tem o
    # qualificador entre parênteses e não cabe no campo. Sem
    # correspondência, mostra o dado bruto mesmo (nenhum valor inventado,
    # CLAUDE.md §9).
    itens_eace_existentes = list(ri.itens_eace.all()) if ri else []
    kit_declarado_resolvido = KitPadrao.resolver_kit_declarado(
        escola.kit_inicial, lote=escola.lote
    )
    if itens_eace_existentes:
        # Bug reportado pelo usuário (2026-08-26): com o item do 1º lado já
        # lançado (Django admin), este campo mostrava a pré-visualização
        # calculada de Escola.kit_inicial — podendo divergir do que foi de
        # fato registrado (ex.: Escola.kit_inicial mudou depois, ou o
        # lançamento corrigiu o dado, RN-002). Com item lançado, o campo
        # passa a refletir o item real (o mais recente, já que correção
        # não edita — lança um novo, RN-002) em vez da pré-visualização.
        kit_declarado_descricao = max(
            itens_eace_existentes, key=lambda item: item.criado_em
        ).descricao_item
    else:
        kit_declarado_descricao = (
            kit_declarado_resolvido.descricao_curta
            if kit_declarado_resolvido
            else escola.kit_inicial
        )

    # RN-011 (ajuste, 2026-08-26): 1 KIT por INEP — RI que já tem um KIT
    # lançado (`eh_kit=True`) não pode lançar outro; para trocar, o
    # usuário edita ou exclui o item já lançado (RN-004).
    kit_ja_lancado = bool(ri and ri.itens_ixc.filter(eh_kit=True).exists())
    # RN-018 (2026-08-26): mesmo limite de 1 KIT, agora também no Lado
    # Relatório EACE — com a diferença de que, lá, editar/excluir o item
    # KIT continua liberado (exceção pontual à imutabilidade da RN-003).
    kit_ja_lancado_eace = bool(ri and ri.itens_relatorio_eace.filter(eh_kit=True).exists())

    kit_form = RiItemIxcKitForm(escola=escola)
    produto_formset = RiItemIxcProdutoFormSet(form_kwargs={"escola": escola})
    # RN-089 (2026-09-09): segundo bloco "+" do Lado IXC — itens da LPU
    # sem valor de equipamento (RN-055), lançados do mesmo jeito que um
    # Produto comum (formset próprio, prefixo "produto_servico" pra não
    # colidir com o de cima).
    produto_servico_formset = RiItemIxcProdutoFormSet(
        form_kwargs={"escola": escola, "somente_servico": True}, prefix="produto_servico"
    )
    data_ativacao_form = RiDataAtivacaoForm(instance=ri, escola=escola)
    # RN-018: mesmos campos do bloco do Lado IXC acima, com prefixo próprio
    # para não colidir com os ids/nomes do outro formulário na mesma
    # página (os dois usam a mesma classe de campo "kit"/"produto").
    kit_form_eace = RiItemRelatorioEaceKitForm(escola=escola, prefix="eace")
    produto_formset_eace = RiItemRelatorioEaceProdutoFormSet(
        form_kwargs={"escola": escola}, prefix="eace_produto"
    )
    historico_form = RiHistoricoForm()

    if ri and request.method == "POST":
        acao = request.POST.get("acao")
        if acao == "salvar_ixc" and not _lado_ixc_editavel(request.user, ri):
            # RN-052: Lado IXC só aceita lançamento/edição de Administrador
            # ou Analista — checado antes de instanciar/validar o formulário.
            messages.error(request, _mensagem_lado_ixc_bloqueado(request.user, ri))
            return redirect("ri_detail", inep=inep)
        if acao in (
            "salvar_relatorio_eace", "sincronizar_planilha_eace",
        ) and _bloqueado_faturamento_concluido(ri):
            # RN-020: bloqueio do Lado Relatório EACE, para os dois perfis —
            # checado antes de instanciar/validar qualquer formulário.
            messages.error(request, MENSAGEM_BLOQUEIO_FATURAMENTO_CONCLUIDO)
            return redirect("ri_detail", inep=inep)
        if acao == "salvar_ixc":
            # RN-011 (2026-08-24, formulário único): usuário pediu para não
            # ter dois botões de salvar no mesmo bloco — KIT Instalado,
            # Produtos e Data Ativação são validados e salvos juntos numa
            # submissão só. Cada um é opcional nessa submissão (ex.: só
            # atualizar a Data Ativação, sem lançar KIT nem Produto).
            # Quantidade do KIT sempre 1 (kit fechado da escola). Valor
            # unitário (ajuste do usuário): não é mais digitado — nasce 0,
            # corrigido depois editando o item (RN-004).
            kit_form = RiItemIxcKitForm(request.POST, escola=escola)
            produto_formset = RiItemIxcProdutoFormSet(
                request.POST, form_kwargs={"escola": escola}
            )
            # RN-089 (2026-09-09): segundo bloco "+" — mesmo mecanismo do
            # bloco de Produtos acima, catálogo trocado (itens só com
            # valor de serviço na LPU, RN-055).
            produto_servico_formset = RiItemIxcProdutoFormSet(
                request.POST, form_kwargs={"escola": escola, "somente_servico": True},
                prefix="produto_servico",
            )
            data_ativacao_form = RiDataAtivacaoForm(request.POST, instance=ri)
            if (
                kit_form.is_valid() and produto_formset.is_valid()
                and produto_servico_formset.is_valid() and data_ativacao_form.is_valid()
            ):
                if kit_form.kit_selecionado and kit_ja_lancado:
                    messages.error(
                        request,
                        "Este RI já tem um KIT lançado — só é permitido um "
                        "KIT por INEP. Para trocar, edite ou exclua o item "
                        "já lançado (acima) antes de lançar outro.",
                    )
                    return redirect("ri_detail", inep=inep)
                linhas_preenchidas = [
                    dados
                    for dados in produto_formset.cleaned_data
                    if dados and dados.get("produto")
                ]
                # RN-089: linhas do segundo bloco ("só serviço"), mesma
                # extração das linhas do bloco de Produtos acima.
                linhas_preenchidas_servico = [
                    dados
                    for dados in produto_servico_formset.cleaned_data
                    if dados and dados.get("produto")
                ]
                data_mudou = data_ativacao_form.has_changed()
                if (
                    kit_form.kit_selecionado or linhas_preenchidas
                    or linhas_preenchidas_servico or data_mudou
                ):
                    if kit_form.kit_selecionado:
                        item_kit = RiItemIxc.objects.create(
                            ri=ri,
                            descricao_item=kit_form.descricao_selecionada,
                            quantidade=1,
                            valor_unitario=Decimal("0"),
                            # RN-013: marca o item como o "KIT Instalado" —
                            # a planilha de faturamento usa isso para
                            # escolher a aba fixa "NF KIT" em vez do
                            # catálogo de produtos avulsos.
                            eh_kit=True,
                        )
                        _registrar_log_campo(
                            ri, request.user, "KIT Instalado (Lado IXC)", "",
                            _resumo_item_ixc(item_kit.descricao_item, item_kit.quantidade),
                        )
                    for dados in linhas_preenchidas:
                        produto = dados["produto"]
                        item_produto = RiItemIxc.objects.create(
                            ri=ri,
                            # RN-011: Descrição curta (sem o qualificador entre
                            # parênteses do catálogo) — mesmo texto já mostrado
                            # no select do "+".
                            descricao_item=produto.descricao_curta or produto.descricao,
                            quantidade=dados["quantidade"],
                            valor_unitario=Decimal("0"),
                        )
                        _registrar_log_campo(
                            ri, request.user, "Produto (Lado IXC)", "",
                            _resumo_item_ixc(item_produto.descricao_item, item_produto.quantidade),
                        )
                    # RN-089: mesmo lançamento acima, para os itens do
                    # segundo bloco ("só serviço") — vira `RiItemIxc`
                    # normal (Valor unitário nasce 0, igual aos demais).
                    for dados in linhas_preenchidas_servico:
                        produto = dados["produto"]
                        item_produto = RiItemIxc.objects.create(
                            ri=ri,
                            descricao_item=produto.descricao_curta or produto.descricao,
                            quantidade=dados["quantidade"],
                            valor_unitario=Decimal("0"),
                        )
                        _registrar_log_campo(
                            ri, request.user, "Produto (Lado IXC)", "",
                            _resumo_item_ixc(item_produto.descricao_item, item_produto.quantidade),
                        )
                    if data_mudou:
                        # RN-008: valor anterior vem do `initial` do form —
                        # capturado do RI ainda em memória no momento da
                        # instanciação (`RiDataAtivacaoForm(request.POST,
                        # instance=ri)`), antes de `is_valid()` já ter
                        # escrito os valores novos na própria instância.
                        campos_alterados = data_ativacao_form.changed_data
                        valores_anteriores = {
                            campo: data_ativacao_form.initial.get(campo) for campo in campos_alterados
                        }
                        data_ativacao_form.save()
                        for campo in campos_alterados:
                            _registrar_log_campo(
                                ri, request.user, ROTULOS_CAMPO_ATIVACAO_IXC[campo],
                                _texto_campo_ativacao(valores_anteriores[campo], campo=campo),
                                _texto_campo_ativacao(getattr(ri, campo), campo=campo),
                            )
                    # RN-003: recalcula o confronto formal contra o Lado
                    # Relatório EACE a cada mudança do Lado IXC.
                    sincronizar_divergencia_kit_relatorio(ri)
                    messages.success(request, "Atendimento IXC atualizado.")
                    return redirect("ri_detail", inep=inep)
                if kit_ja_lancado or ri.data_ativacao:
                    # RN-011 (correção 2026-09-02, bug reportado pelo
                    # usuário): reenviar o formulário sem nenhuma alteração
                    # nova (ex.: clique duplo em "Salvar", ou visitar a tela
                    # já preenchida e clicar "Salvar" sem mudar nada) caía
                    # sempre na mensagem "Selecione um KIT..." — enganosa
                    # quando o KIT e/ou a Data de Ativação já estão
                    # lançados/preenchidos (visíveis na própria tela).
                    # Mensagem neutra quando já existe algo salvo; mantém a
                    # original só quando realmente nada foi preenchido
                    # ainda (nem KIT, nem Data de Ativação).
                    messages.error(request, "Nenhuma alteração para salvar.")
                else:
                    messages.error(
                        request,
                        "Selecione um KIT, um produto ou informe a Data de Ativação.",
                    )
                # Post/Redirect/Get: sem isso, a resposta do POST fica na
                # mesma URL e um F5 do usuário reenvia o formulário — o
                # navegador repete a submissão (e a mensagem de erro volta
                # a aparecer) mesmo sem clicar em "Salvar" de novo (bug
                # reportado pelo usuário, 2026-08-26).
                return redirect("ri_detail", inep=inep)
        elif acao == "salvar_relatorio_eace":
            # RN-018 (2026-08-26): mesmo mecanismo do Lado IXC (RN-011) —
            # "KIT Instalado" (no máximo um por INEP, RN-015) e 0 ou mais
            # "Produtos" via "+", ambos escolhidos no catálogo `KitPadrao`.
            # Diferente do Lado IXC, o Valor Unitário não nasce 0 — vem do
            # catálogo (mesma resolução usada na planilha de faturamento,
            # RN-013), porque aqui a informação tem uso real (RN-003).
            kit_form_eace = RiItemRelatorioEaceKitForm(request.POST, escola=escola, prefix="eace")
            produto_formset_eace = RiItemRelatorioEaceProdutoFormSet(
                request.POST, form_kwargs={"escola": escola}, prefix="eace_produto"
            )
            if kit_form_eace.is_valid() and produto_formset_eace.is_valid():
                if kit_form_eace.kit_selecionado and kit_ja_lancado_eace:
                    messages.error(
                        request,
                        "Este RI já tem um KIT lançado no Relatório EACE — só é "
                        "permitido um KIT por INEP. Para trocar, edite ou exclua o "
                        "item já lançado (acima) antes de lançar outro.",
                    )
                    return redirect("ri_detail", inep=inep)
                linhas_preenchidas = [
                    dados
                    for dados in produto_formset_eace.cleaned_data
                    if dados and dados.get("produto")
                ]
                if kit_form_eace.kit_selecionado or linhas_preenchidas:
                    if kit_form_eace.kit_selecionado:
                        descricao = kit_form_eace.descricao_selecionada
                        instancia = kit_form_eace.instancia_selecionada
                        if instancia:
                            valor_unitario_kit = instancia.valor_faturavel
                        else:
                            # "Outro" — sem instância de catálogo escolhida
                            # direto; cai para a mesma resolução por número
                            # de Access Points já usada na planilha de
                            # faturamento (RN-013). Sem correspondência,
                            # 0,00 — nenhum valor inventado (CLAUDE.md §9).
                            catalogo = _resolver_catalogo_ixc(descricao, True, escola.lote)
                            valor_unitario_kit = catalogo.valor_faturavel if catalogo else Decimal("0")
                        item_kit = RiItemRelatorioEace.objects.create(
                            ri=ri,
                            descricao_item=descricao,
                            quantidade=1,
                            valor_unitario=valor_unitario_kit,
                            eh_kit=True,
                        )
                        _registrar_log_campo(
                            ri, request.user, "KIT Instalado (Relatório EACE)", "",
                            _resumo_item_ixc(
                                item_kit.descricao_item, item_kit.quantidade, item_kit.valor_unitario
                            ),
                        )
                    for dados in linhas_preenchidas:
                        produto = dados["produto"]
                        descricao = produto.descricao_curta or produto.descricao
                        item_produto = RiItemRelatorioEace.objects.create(
                            ri=ri,
                            descricao_item=descricao,
                            quantidade=dados["quantidade"],
                            # Já temos a instância do catálogo escolhida no
                            # select — sem precisar re-resolver por descrição.
                            valor_unitario=produto.valor_faturavel,
                        )
                        _registrar_log_campo(
                            ri, request.user, "Produto (Relatório EACE)", "",
                            _resumo_item_ixc(
                                item_produto.descricao_item, item_produto.quantidade, item_produto.valor_unitario
                            ),
                        )
                    # RN-003: recalcula o confronto formal contra o Lado
                    # IXC a cada mudança do Lado Relatório EACE.
                    sincronizar_divergencia_kit_relatorio(ri)
                    avancar_implantacao_com_lado3(ri, usuario=request.user)
                    messages.success(request, "Relatório EACE atualizado.")
                    return redirect("ri_detail", inep=inep)
                # Nada preenchido nesta submissão. Se já existe item lançado
                # neste lado (manualmente ou pelo Sincronizador, FEAT-024) —
                # caso comum de clicar "Salvar" por engano depois de
                # sincronizar, já que o campo "Kit" some da tela com o
                # limite de 1 por INEP (RN-015) — a mensagem deixa claro que
                # os dados já estão salvos, em vez de soar como um erro.
                if ri.itens_relatorio_eace.exists():
                    messages.success(
                        request,
                        "Os itens do Relatório EACE já estão salvos — nada novo para "
                        'lançar (use o "+" para adicionar mais produtos).',
                    )
                else:
                    messages.error(request, "Selecione um KIT ou um produto para lançar.")
                return redirect("ri_detail", inep=inep)
        elif acao == "sincronizar_planilha_eace":
            # RN-022/FEAT-024: reprocessa a Planilha EACE ativa (RN-021) e
            # lança os itens casados com o catálogo, igual a um
            # lançamento manual (RN-018) — não substitui o preenchimento
            # manual, que continua disponível antes e depois de
            # sincronizar.
            try:
                resultado = sincronizar_relatorio_eace_da_planilha(ri)
            except PlanilhaEaceSincronizacaoError as erro:
                messages.error(request, str(erro))
                return redirect("ri_detail", inep=inep)

            _registrar_historico_sincronizador(
                ri, request.user, resultado, "Sincronizador", PlanilhaEace.ativa()
            )

            partes = []
            if resultado["criados"]:
                partes.append(f"{len(resultado['criados'])} item(ns) lançado(s)")
            # RN-062: só vêm preenchidos fora de "Implantação EACE"/"Em
            # Andamento" — nesses 2 status a mensagem continua idêntica à
            # de sempre (listas sempre vazias).
            if resultado["atualizados"]:
                partes.append(f"{len(resultado['atualizados'])} atualizado(s) (planilha trouxe dado novo)")
            if resultado["removidos"]:
                partes.append(
                    f"{len(resultado['removidos'])} removido(s) (não vieram mais na planilha)"
                )
            if resultado["duplicados"]:
                partes.append(f"{len(resultado['duplicados'])} já lançado(s) antes")
            if resultado["sem_correspondencia"]:
                partes.append(
                    f"{len(resultado['sem_correspondencia'])} sem correspondência no catálogo"
                )
            if resultado["kit_ignorado"]:
                partes.append(f"{len(resultado['kit_ignorado'])} KIT ignorado (já havia um lançado)")
            if resultado["quantidade_invalida"]:
                partes.append(
                    f"{len(resultado['quantidade_invalida'])} com quantidade inválida na planilha"
                )
            resumo = "Sincronização: " + (", ".join(partes) if partes else "nada para lançar") + "."
            if resultado["criados"] or resultado["atualizados"] or resultado["removidos"]:
                messages.success(request, resumo)
            else:
                messages.error(request, resumo)
            return redirect("ri_detail", inep=inep)
        elif acao == "adicionar_historico":
            historico_form = RiHistoricoForm(request.POST, request.FILES)
            if historico_form.is_valid():
                entrada = historico_form.save(commit=False)
                entrada.ri = ri
                entrada.autor = request.user
                entrada.tipo = (
                    RiHistorico.MENSAGEM
                    if entrada.mensagem.strip()
                    else RiHistorico.ANEXO
                )
                entrada.save()
                messages.success(request, "Registro adicionado ao histórico do RI.")
                if not _requisicao_htmx(request):
                    return redirect("ri_detail", inep=inep)
                # FEAT-019: via HTMX não redireciona — o formulário volta
                # limpo para a próxima entrada e o fragmento é montado mais
                # abaixo, junto com o restante do contexto da página.
                historico_form = RiHistoricoForm()

    # RN-014: alerta visual (não bloqueante) quando Município/Estado do
    # Lado IXC divergem do cadastro da Escola — só quando os dois lados
    # têm valor preenchido; comparação sem diferenciar caixa/espaços para
    # não acusar falso positivo por formatação.
    def _diverge(valor_ixc, valor_escola):
        valor_ixc = (valor_ixc or "").strip().casefold()
        valor_escola = (valor_escola or "").strip().casefold()
        return bool(valor_ixc and valor_escola and valor_ixc != valor_escola)

    divergencia_municipio_ixc = ri and _diverge(ri.municipio_ixc, escola.municipio)
    divergencia_estado_ixc = ri and _diverge(ri.estado_ixc, escola.estado)

    # RN-002 (esclarecida em 2026-08-26): mesma mecânica visual acima
    # (RN-014), campo único — "Kit declarado" (1º lado, já resolvido em
    # `kit_declarado_descricao`) × "KIT Instalado" do Lado IXC (2º lado,
    # item com `eh_kit=True`, já vem prefetched em `itens_ixc`, sem query
    # nova). Não persiste em `Ri.kit_informado_ixc`/`Ri.divergencia_kit`
    # (campos criados antes da RN-002 ser reescrita como confronto item a
    # item, hoje sem uso) — computado na renderização, mesmo padrão do
    # alerta de Município/Estado; decisão técnica reversível (CLAUDE.md §9).
    kit_instalado_item = (
        next((item for item in ri.itens_ixc.all() if item.eh_kit), None) if ri else None
    )
    divergencia_kit = ri and _diverge(
        kit_instalado_item.descricao_item if kit_instalado_item else "", kit_declarado_descricao
    )

    # RN-003 (2026-08-26): confronto formal Lado IXC × Lado Relatório EACE
    # — recalculado na renderização (mesmo padrão dos alertas acima) para
    # destacar em vermelho os itens do Lado IXC divergentes; a persistência
    # em `RiDivergencia` (bloqueia o envio ao financeiro) já foi feita nas
    # ações que mudam algum dos dois lados (`sincronizar_divergencia_kit_relatorio`).
    divergencia_kit_relatorio = comparar_kit_e_produtos_ixc_relatorio(ri) if ri else None

    # RN-046 (2026-08-28): divergência de "Status escola" (coluna T) entre
    # os próprios itens do Lado Relatório EACE — mesmo padrão de cálculo
    # na renderização acima; não bloqueia nada, só destaca em vermelho
    # todos os itens do Lado 3 quando houver mais de um valor entre eles.
    divergencia_status_escola = comparar_status_escola_relatorio(ri) if ri else None

    # RN-008 (2026-08-26): linha do tempo paginada (10 por página) — evita
    # trazer todo o histórico do RI de uma vez, algo que tende a crescer
    # bastante agora que cadastro/edição/exclusão dos itens do Lado IXC e
    # do Relatório EACE também geram entrada. Página seguinte só é
    # consultada quando o usuário clica (Paginator faz LIMIT/OFFSET, não
    # busca tudo em memória).
    historico_page_obj = None
    if ri:
        historico_paginator = Paginator(
            ri.historico.select_related("autor", "planilha_eace").prefetch_related(Prefetch("documentos", queryset=Documento.todos.all())), HISTORICO_ITENS_POR_PAGINA
        )
        historico_page_obj = historico_paginator.get_page(request.GET.get("historico_page"))

    # FEAT-019: só a ação "adicionar_historico" tem versão HTMX (linha do
    # tempo sem reload); as demais ações desta tela continuam com o
    # POST + redirect/render tradicional, fora do escopo desta feature.
    if (
        request.method == "POST"
        and request.POST.get("acao") == "adicionar_historico"
        and _requisicao_htmx(request)
    ):
        return _fragmento_historico_htmx(request, ri, historico_form, historico_page_obj)

    # RN-051 (2026-09-02): status do RI editável direto na tela de detalhe
    # (mesmo padrão do drill-down do grid) — "Envio de Email para
    # Faturamento" só aparece no <select> quando as regras de negócio do
    # envio (RN-013) estão satisfeitas hoje; o botão/modal "Enviar e-mail"
    # aparece logo abaixo quando o RI já está nesse status. Os dois
    # atualizam via HTMX ao trocar o status, sem precisar de F5.
    status_ri_opcoes_disponiveis = _status_ri_opcoes_disponiveis(ri) if ri else []

    # RN-052 (revista 2026-09-25): sem permissão de edição, os campos do
    # Lado IXC ganham o atributo `disabled` — protege também no back-end,
    # já que um campo `disabled` do Django ignora valor submetido e sempre
    # usa o inicial.
    lado_ixc_editavel = bool(ri) and _lado_ixc_editavel(request.user, ri)
    if ri and not lado_ixc_editavel:
        for campo in kit_form.fields.values():
            campo.disabled = True
        for campo in data_ativacao_form.fields.values():
            campo.disabled = True
        for subform in produto_formset.forms:
            for campo in subform.fields.values():
                campo.disabled = True
        for subform in produto_servico_formset.forms:
            for campo in subform.fields.values():
                campo.disabled = True

    # RN-097: total de cada um dos 3 lados, exibido abaixo da lista de
    # itens (escondido do Visualizador direto no template, RN-093/RN-096
    # — aqui é só o cálculo). `None` sem RI ainda (nenhum item possível).
    if ri and itens_eace_existentes:
        total_lado1 = _total_itens_ri(itens_eace_existentes, lote=escola.lote)
    elif ri and kit_declarado_resolvido:
        # RN-097 (correção, 2026-09-12): usuário reportou que o Lado 1 do
        # RI nunca mostrava total, diferente do MIP — Lado 1 não é lançado
        # nesta tela (RN-010), então quase nunca tem `RiItemEace`; sem
        # esta referência, `total_lado1` ficaria sempre "nenhum item
        # lançado" mesmo quando o MIP já mostra um valor pro mesmo Kit.
        # Mesma referência já usada acima pra `kit_declarado_descricao`
        # (mesmo critério de `apps.escolas.services.
        # _resolver_lado_kit_declarado`) — mas em Valor de equipamento
        # (`valor_faturavel`), não Valor de serviço (RN-067: RI sempre
        # mostra equipamento, nunca o valor de serviço do MIP).
        total_lado1 = kit_declarado_resolvido.valor_faturavel
    else:
        total_lado1 = None
    total_lado2 = _total_itens_ri(ri.itens_ixc.all(), lote=escola.lote) if ri else None
    total_lado3 = _total_itens_ri(ri.itens_relatorio_eace.all(), lote=escola.lote) if ri else None

    return render(
        request,
        "ri/ri_detail.html",
        {
            "escola": escola,
            "kit_declarado_descricao": kit_declarado_descricao,
            "ri": ri,
            "total_lado1": total_lado1,
            "total_lado2": total_lado2,
            "total_lado3": total_lado3,
            "kit_form": kit_form,
            "kit_ja_lancado": kit_ja_lancado,
            # RN-020: com o RI em "Faturamento Concluído", os campos do
            # Lado Relatório EACE ficam somente leitura.
            "ri_bloqueado_faturamento_concluido": bool(ri) and _bloqueado_faturamento_concluido(ri),
            # RN-052: Lado IXC só é editável com o RI em "Em Andamento".
            "lado_ixc_editavel": lado_ixc_editavel,
            "produto_formset": produto_formset,
            # RN-089: segundo bloco "+" — itens da LPU sem valor de
            # equipamento, lançados do mesmo jeito que um Produto comum.
            "produto_servico_formset": produto_servico_formset,
            "data_ativacao_form": data_ativacao_form,
            "divergencia_municipio_ixc": divergencia_municipio_ixc,
            "divergencia_estado_ixc": divergencia_estado_ixc,
            "divergencia_kit": divergencia_kit,
            "divergencia_kit_relatorio": divergencia_kit_relatorio,
            "divergencia_status_escola": divergencia_status_escola,
            "kit_form_eace": kit_form_eace,
            "kit_ja_lancado_eace": kit_ja_lancado_eace,
            "produto_formset_eace": produto_formset_eace,
            "historico_form": historico_form,
            "historico": historico_page_obj,
            # RN-012: usuários do sistema para o <select> de reatribuição do
            # responsável.
            "usuarios": User.objects.order_by("username"),
            # RN-051: status editável + ação "Enviar e-mail" na própria tela.
            "status_ri_manuais": STATUS_RI_MANUAIS,
            "status_ri_opcoes_disponiveis": status_ri_opcoes_disponiveis,
            "usuario_administrador": request.user.is_administrador,
            "assunto_sugerido": _assunto_sugerido_email(escola, timezone.localdate()) if ri else "",
            "remetente_financeiro": settings.DEFAULT_FROM_EMAIL,
            "cfops_planilha_faturamento": CFOPS_PLANILHA_FATURAMENTO,
            "para_financeiro_sugestao": ", ".join(DESTINATARIOS_FINANCEIRO),
            "cc_financeiro_sugestao": ", ".join(COPIA_FINANCEIRO),
            # Faturamento complementar (v1.6.0): botão + modal na tela do RI.
            **_contexto_faturamento_complementar(ri, request.user),
            # Processo cancelado pela EACE (2026-11-13): botão + janela do motivo.
            **_contexto_cancelamento_eace(ri, request.user),
            # FEAT-033 (Fase 2/3, RN-056/RN-057/RN-058): logs de anexo no
            # portal EACE (log/seleção manual + estado "Na fila").
            **(_contexto_logs_rpa_eace(ri, request.get_full_path()) if ri else {
                "logs_rpa_eace": [], "documentos_pdf": [], "documentos_xml": [],
                "existe_log_ativo": False, "oob": True,
            }),
        },
    )


def _fragmento_historico_htmx(request, ri, historico_form, historico_page_obj):
    """FEAT-019: fragmento out-of-band devolvido por `ri_detail_view`
    quando um novo registro de histórico (RN-008) chega via HTMX — repõe
    a linha do tempo inteira (formulário limpo + entradas + paginação) e
    o toast de mensagem, sem recarregar a página."""
    html = render_to_string(
        "ri/_historico_panel.html",
        {"ri": ri, "historico_form": historico_form, "historico": historico_page_obj},
        request=request,
    )
    html += render_to_string("core/_messages.html", request=request)
    return HttpResponse(html)


@login_required
def planilha_eace_view(request):
    """FEAT-023/RN-021: tela "Administrador > Planilha EACE" — upload do
    arquivo usado pelo Sincronizador do Lado Relatório EACE (RN-022). Ação
    restrita a Administrador, mesmo critério das demais ações
    administrativas (RN-004)."""
    if not request.user.is_administrador:
        return HttpResponseForbidden("Somente Administrador pode acessar esta tela.")

    if request.method == "POST":
        form = PlanilhaEaceUploadForm(request.POST, request.FILES)
        if form.is_valid():
            PlanilhaEace.substituir(form.cleaned_data["arquivo"], request.user)
            messages.success(request, "Planilha EACE importada com sucesso.")
            return redirect("planilha_eace")
        mensagens_erro = [erro for erros in form.errors.values() for erro in erros]
        messages.error(request, "Não foi possível importar: " + " ".join(mensagens_erro))
    else:
        form = PlanilhaEaceUploadForm()

    return render(request, "ri/planilha_eace.html", {
        "form": form,
        "planilha_ativa": PlanilhaEace.ativa(),
        # FEAT-059: todas as planilhas importadas, da mais nova para a
        # mais antiga.
        "historico_planilhas": PlanilhaEace.objects.select_related("enviado_por"),
    })


@login_required
def planilha_eace_download_view(request, pk):
    """FEAT-059: baixa uma Planilha EACE do histórico (a ativa ou uma
    anterior), com o nome original do arquivo. Restrita a Administrador,
    como a tela."""
    if not request.user.is_administrador:
        return HttpResponseForbidden("Somente Administrador pode acessar esta tela.")
    planilha = get_object_or_404(PlanilhaEace, pk=pk)
    if not planilha.arquivo or not planilha.arquivo.storage.exists(planilha.arquivo.name):
        raise Http404("Arquivo da planilha não encontrado.")
    return FileResponse(
        planilha.arquivo.open("rb"), as_attachment=True, filename=planilha.nome_original
    )


@login_required
def planilha_eace_sincronizar_todas_view(request):
    """FEAT-025/RN-023: botão "Sincronizar todas as RI" do card "Arquivo
    ativo" — aplica o Sincronizador do Lado Relatório EACE (RN-022/
    FEAT-024) ao RI atual de cada Escola de uma vez, sem precisar abrir RI
    por RI. Ação restrita a Administrador, mesmo critério da tela
    (RN-021)."""
    if not request.user.is_administrador:
        return HttpResponseForbidden("Somente Administrador pode acessar esta tela.")
    if request.method != "POST":
        return redirect("planilha_eace")

    try:
        processados = sincronizar_relatorio_eace_de_todas_as_ri()
    except PlanilhaEaceSincronizacaoError as erro:
        messages.error(request, str(erro))
        return redirect("planilha_eace")

    total_atualizados = 0
    planilha = PlanilhaEace.ativa()

    for ri, resultado in processados:
        if resultado in (RI_BLOQUEADO_FATURAMENTO_CONCLUIDO, RI_SEM_LINHA_NA_PLANILHA):
            continue

        # RN-023/RN-008/RN-062: cada item criado, atualizado ou removido
        # pelo lote entra na linha do tempo do RI correspondente, igual ao
        # Sincronizador individual (FEAT-024) — mesmo rótulo, só
        # identificando a origem em lote.
        _registrar_historico_sincronizador(ri, request.user, resultado, "Sincronizador em lote", planilha)

        if resultado["criados"] or resultado["atualizados"] or resultado["removidos"]:
            total_atualizados += 1

    # RN-023 (ajustada em 2026-08-27): usuário pediu só a contagem de
    # INEPs atualizados — o detalhamento (já sincronizado, bloqueado,
    # sem linha na planilha, sem correspondência) não é o que ele
    # precisa ver na mensagem; quem quiser investigar um INEP específico
    # sem novidade abre o RI dele.
    messages.success(request, f"Sincronização em lote: {total_atualizados} INEP(s) atualizado(s).")
    return redirect("planilha_eace")


@login_required
def relatorio_administrador_view(request):
    """FEAT-037: tela "Administrador > Relatório" — página com os cards de
    relatório disponíveis ("Faturamento EACE Materiais" e a versão
    "(NOVO)", resumida em INEP/NF/VALOR/Nº OSP), mesmo padrão de submenu
    com cards já usado em "Dashboard > Relatórios"
    (`core/dashboard_relatorios.html`). Ação restrita a Administrador,
    mesmo critério das demais telas administrativas (RN-004)."""
    if not request.user.is_administrador:
        return HttpResponseForbidden("Somente Administrador pode acessar esta tela.")
    return render(request, "ri/relatorio_administrador.html")


@login_required
def relatorio_faturamento_eace_materiais_view(request):
    """FEAT-037: card "Faturamento EACE Materiais" — formulário de período
    (Data início/Data fim, GET) e tabela do relatório (RN-082/RN-083),
    reaproveitada pelo botão "Exportar Excel" da própria tela. Ação
    restrita a Administrador, mesmo critério das demais telas
    administrativas (RN-004)."""
    if not request.user.is_administrador:
        return HttpResponseForbidden("Somente Administrador pode acessar esta tela.")

    form = RelatorioFaturamentoEaceMateriaisForm(request.GET or None)
    linhas = None
    total_equipamentos = None
    if form.is_bound and form.is_valid():
        linhas = montar_relatorio_faturamento_eace_materiais(
            form.cleaned_data["data_inicio"], form.cleaned_data["data_fim"]
        )
        # Pedido do usuário (2026-09-08): soma de "Equipamentos R$" de
        # acordo com o período filtrado — mesma base de linhas já
        # calculada para a tabela, sem consulta extra.
        total_equipamentos = sum(
            (linha["equipamentos_valor"] for linha in linhas), Decimal("0")
        )

    return render(request, "ri/relatorio_faturamento_eace_materiais.html", {
        "form": form,
        "linhas": linhas,
        "total_equipamentos": total_equipamentos,
    })


@login_required
def relatorio_faturamento_eace_materiais_exportar_view(request):
    """FEAT-037: botão "Exportar Excel" da tela acima — mesmo filtro
    (querystring), gera o `.xlsx` na hora, sem guardar arquivo (mesmo
    padrão de download direto já usado em `ri_baixar_planilha_
    financeiro_view`). Ação restrita a Administrador, mesmo critério da
    tela (RN-004)."""
    if not request.user.is_administrador:
        return HttpResponseForbidden("Somente Administrador pode acessar esta tela.")

    form = RelatorioFaturamentoEaceMateriaisForm(request.GET or None)
    if not form.is_valid():
        return HttpResponseBadRequest("Informe Data início e Data fim válidas.")

    data_inicio = form.cleaned_data["data_inicio"]
    data_fim = form.cleaned_data["data_fim"]
    linhas = montar_relatorio_faturamento_eace_materiais(data_inicio, data_fim)
    conteudo = gerar_planilha_relatorio_faturamento_eace_materiais(linhas)

    resposta = HttpResponse(
        conteudo,
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    nome_arquivo = f"FATURAMENTO EACE MATERIAIS - {data_inicio:%d-%m-%Y} a {data_fim:%d-%m-%Y}.xlsx"
    resposta["Content-Disposition"] = f'attachment; filename="{nome_arquivo}"'
    return resposta


@login_required
def relatorio_faturamento_eace_materiais_exportar_arquivos_view(request):
    """FEAT-037/RN-087: botão "Exportar Arquivos (.zip)" da tela acima —
    mesmo filtro (querystring) do "Exportar Excel", devolve em 1 `.zip` a
    Nota Fiscal (PDF) e o XML de cada INEP do período, os documentos de
    verdade já inseridos no portal da EACE. Ação restrita a Administrador,
    mesmo critério da tela (RN-004)."""
    if not request.user.is_administrador:
        return HttpResponseForbidden("Somente Administrador pode acessar esta tela.")

    form = RelatorioFaturamentoEaceMateriaisForm(request.GET or None)
    if not form.is_valid():
        return HttpResponseBadRequest("Informe Data início e Data fim válidas.")

    data_inicio = form.cleaned_data["data_inicio"]
    data_fim = form.cleaned_data["data_fim"]
    linhas = montar_relatorio_faturamento_eace_materiais(data_inicio, data_fim)
    conteudo = gerar_zip_arquivos_relatorio_faturamento_eace_materiais(linhas)

    resposta = HttpResponse(conteudo, content_type="application/zip")
    nome_arquivo = f"FATURAMENTO EACE MATERIAIS - ARQUIVOS - {data_inicio:%d-%m-%Y} a {data_fim:%d-%m-%Y}.zip"
    resposta["Content-Disposition"] = f'attachment; filename="{nome_arquivo}"'
    return resposta


@login_required
def relatorio_faturamento_eace_materiais_novo_view(request):
    """Card "Faturamento EACE Materiais (NOVO)" — mesmo formulário de
    período (Data início/Data fim, GET) do relatório original, mais Hora
    início/Hora fim opcionais (pedido do usuário, 2026-10-15), tabela
    resumida em INEP/NF/VALOR/Nº OSP (pedido do usuário, 2026-09-22). Ação
    restrita a Administrador, mesmo critério das demais telas
    administrativas (RN-004)."""
    if not request.user.is_administrador:
        return HttpResponseForbidden("Somente Administrador pode acessar esta tela.")

    form = RelatorioFaturamentoEaceMateriaisNovoForm(request.GET or None)
    linhas = None
    total_valor = total_canceladas = total_canceladas_eace = None
    filtro_querystring = ""
    if form.is_bound and form.is_valid():
        dados = form.cleaned_data
        linhas = montar_relatorio_faturamento_eace_materiais_novo(
            dados["data_inicio"], dados["data_fim"], dados["hora_inicio"], dados["hora_fim"], dados["processo"],
            dados["cancelados"],
        )
        total_valor = total_valor_relatorio_faturamento_eace_materiais_novo(linhas)
        # Cancelados no financeiro e pela EACE em totais separados.
        canceladas = [linha for linha in linhas if linha["situacao"] == CANCELADA_NO_FINANCEIRO]
        canceladas_eace = [linha for linha in linhas if linha["situacao"] == CANCELADA_PELA_EACE]
        total_canceladas = total_valor_relatorio_faturamento_eace_materiais_novo(canceladas) if canceladas else None
        total_canceladas_eace = (total_valor_relatorio_faturamento_eace_materiais_novo(canceladas_eace)
                                 if canceladas_eace else None)
        # Mesmo filtro repassado aos botões "Exportar Excel" e
        # "Exportar Arquivos (.zip)".
        filtro = {"data_inicio": f"{dados['data_inicio']:%Y-%m-%d}", "data_fim": f"{dados['data_fim']:%Y-%m-%d}"}
        if dados["hora_inicio"]:
            filtro["hora_inicio"] = f"{dados['hora_inicio']:%H:%M}"
        if dados["hora_fim"]:
            filtro["hora_fim"] = f"{dados['hora_fim']:%H:%M}"
        if dados["processo"]:
            filtro["processo"] = dados["processo"]
        if dados["cancelados"] != "sem":
            filtro["cancelados"] = dados["cancelados"]
        filtro_querystring = urlencode(filtro)

    return render(request, "ri/relatorio_faturamento_eace_materiais_novo.html", {
        "form": form,
        "linhas": linhas,
        "total_valor": total_valor,
        "total_canceladas": total_canceladas,
        "total_canceladas_eace": total_canceladas_eace,
        "filtro_querystring": filtro_querystring,
    })


@login_required
def relatorio_faturamento_eace_materiais_novo_exportar_view(request):
    """Botão "Exportar Excel" da tela acima — mesmo filtro (querystring),
    gera o `.xlsx` na hora, sem guardar arquivo (mesmo padrão do
    relatório original). Ação restrita a Administrador, mesmo critério da
    tela (RN-004)."""
    if not request.user.is_administrador:
        return HttpResponseForbidden("Somente Administrador pode acessar esta tela.")

    form = RelatorioFaturamentoEaceMateriaisNovoForm(request.GET or None)
    if not form.is_valid():
        return HttpResponseBadRequest("Informe Data início e Data fim válidas.")

    data_inicio = form.cleaned_data["data_inicio"]
    data_fim = form.cleaned_data["data_fim"]
    hora_inicio = form.cleaned_data["hora_inicio"]
    hora_fim = form.cleaned_data["hora_fim"]
    linhas = montar_relatorio_faturamento_eace_materiais_novo(
        data_inicio, data_fim, hora_inicio, hora_fim, form.cleaned_data["processo"], form.cleaned_data["cancelados"],
    )
    conteudo = gerar_planilha_relatorio_faturamento_eace_materiais_novo(linhas)

    resposta = HttpResponse(
        conteudo,
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    inicio = f"{data_inicio:%d-%m-%Y}" + (f" {hora_inicio:%Hh%M}" if hora_inicio else "")
    fim = f"{data_fim:%d-%m-%Y}" + (f" {hora_fim:%Hh%M}" if hora_fim else "")
    nome_arquivo = f"FATURAMENTO EACE MATERIAIS (NOVO) - {inicio} a {fim}.xlsx"
    resposta["Content-Disposition"] = f'attachment; filename="{nome_arquivo}"'
    return resposta


@login_required
def relatorio_faturamento_eace_materiais_novo_exportar_arquivos_view(request):
    """Botão "Exportar Arquivos (.zip)" da tela "(NOVO)" — mesmo filtro
    (querystring, com Hora início/Hora fim) do "Exportar Excel", mesmo
    `.zip` de PDF/XML por INEP do relatório original (RN-087). Ação
    restrita a Administrador, mesmo critério da tela (RN-004)."""
    if not request.user.is_administrador:
        return HttpResponseForbidden("Somente Administrador pode acessar esta tela.")

    form = RelatorioFaturamentoEaceMateriaisNovoForm(request.GET or None)
    if not form.is_valid():
        return HttpResponseBadRequest("Informe Data início e Data fim válidas.")

    data_inicio = form.cleaned_data["data_inicio"]
    data_fim = form.cleaned_data["data_fim"]
    hora_inicio = form.cleaned_data["hora_inicio"]
    hora_fim = form.cleaned_data["hora_fim"]
    linhas = montar_relatorio_faturamento_eace_materiais_novo(
        data_inicio, data_fim, hora_inicio, hora_fim, form.cleaned_data["processo"], form.cleaned_data["cancelados"],
    )
    conteudo = gerar_zip_arquivos_relatorio_faturamento_eace_materiais_novo(linhas)

    resposta = HttpResponse(conteudo, content_type="application/zip")
    inicio = f"{data_inicio:%d-%m-%Y}" + (f" {hora_inicio:%Hh%M}" if hora_inicio else "")
    fim = f"{data_fim:%d-%m-%Y}" + (f" {hora_fim:%Hh%M}" if hora_fim else "")
    nome_arquivo = f"FATURAMENTO EACE MATERIAIS (NOVO) - ARQUIVOS - {inicio} a {fim}.zip"
    resposta["Content-Disposition"] = f'attachment; filename="{nome_arquivo}"'
    return resposta


@login_required
def ri_iniciar_view(request, inep):
    """Cria o RI inicial do INEP, status "Implantação EACE" (RN-001), se
    ainda não existir nenhum RI para essa escola."""
    escola = get_object_or_404(Escola, inep=inep)
    if request.method == "POST" and not Ri.objects.filter(escola=escola).exists():
        Ri.objects.create(
            escola=escola, status=Ri.IMPLANTACAO_EACE, responsavel=request.user
        )
        messages.success(request, "RI iniciado para este INEP.")
    return redirect("ri_detail", inep=inep)


@login_required
def ri_item_ixc_update_view(request, item_pk):
    """Edição do item do lado IXC — Administrador e Analista (RN-004)."""
    item = get_object_or_404(RiItemIxc, pk=item_pk)
    inep = item.ri.escola.inep
    if not _lado_ixc_editavel(request.user, item.ri):
        messages.error(request, _mensagem_lado_ixc_bloqueado(request.user, item.ri))
        return redirect("ri_detail", inep=inep)
    if request.method == "POST":
        valor_anterior = _resumo_item_ixc(item.descricao_item, item.quantidade, item.valor_unitario)
        form = RiItemIxcForm(request.POST, instance=item)
        if form.is_valid():
            form.save()
            _registrar_log_campo(
                item.ri, request.user, "Item do Lado IXC (editado)", valor_anterior,
                _resumo_item_ixc(item.descricao_item, item.quantidade, item.valor_unitario),
            )
            # RN-003: recalcula o confronto formal contra o Lado Relatório
            # EACE a cada mudança do Lado IXC.
            sincronizar_divergencia_kit_relatorio(item.ri)
            messages.success(request, "Item do atendimento IXC atualizado.")
        else:
            messages.error(
                request, "Não foi possível salvar o item IXC: dados inválidos."
            )
    return redirect("ri_detail", inep=inep)


@login_required
def ri_item_ixc_delete_view(request, item_pk):
    """Exclusão do item do lado IXC — só Administrador (RN-004)."""
    item = get_object_or_404(RiItemIxc, pk=item_pk)
    inep = item.ri.escola.inep
    if not _lado_ixc_editavel(request.user, item.ri):
        messages.error(request, _mensagem_lado_ixc_bloqueado(request.user, item.ri))
        return redirect("ri_detail", inep=inep)
    if not request.user.is_administrador:
        return HttpResponseForbidden("Somente Administrador pode excluir itens.")
    if request.method == "POST":
        ri = item.ri
        valor_anterior = _resumo_item_ixc(item.descricao_item, item.quantidade, item.valor_unitario)
        item.delete()
        _registrar_log_campo(ri, request.user, "Item do Lado IXC (excluído)", valor_anterior, "Excluído")
        # RN-003: recalcula o confronto formal contra o Lado Relatório
        # EACE a cada mudança do Lado IXC.
        sincronizar_divergencia_kit_relatorio(ri)
        messages.success(request, "Item do atendimento IXC excluído.")
    return redirect("ri_detail", inep=inep)


@login_required
def ri_item_relatorio_eace_update_view(request, item_pk):
    """RN-018 (ampliada, 2026-08-27): edição do item do Relatório EACE —
    exceção à imutabilidade geral da RN-003, hoje liberada para qualquer
    item desse lado (KIT ou Produto), não só o marcado como KIT. Usuário
    pediu a ampliação depois de sincronizar itens da Planilha EACE
    (FEAT-024) e não conseguir corrigir um Produto casado errado (ex.:
    "Nobreak") — o mesmo problema valeria para qualquer lançamento manual.
    Administrador e Analista (RN-004), mesma permissão do Lado IXC."""
    item = get_object_or_404(RiItemRelatorioEace, pk=item_pk)
    inep = item.ri.escola.inep
    if _bloqueado_faturamento_concluido(item.ri):
        messages.error(request, MENSAGEM_BLOQUEIO_FATURAMENTO_CONCLUIDO)
        return redirect("ri_detail", inep=inep)
    if request.method == "POST":
        valor_anterior = _resumo_item_ixc(item.descricao_item, item.quantidade, item.valor_unitario)
        form = RiItemRelatorioEaceForm(request.POST, instance=item)
        if form.is_valid():
            form.save()
            _registrar_log_campo(
                item.ri, request.user, "Item do Relatório EACE (editado)", valor_anterior,
                _resumo_item_ixc(item.descricao_item, item.quantidade, item.valor_unitario),
            )
            # RN-003: recalcula o confronto formal contra o Lado IXC a
            # cada mudança do Lado Relatório EACE.
            sincronizar_divergencia_kit_relatorio(item.ri)
            messages.success(request, "Item do Relatório EACE atualizado.")
        else:
            messages.error(
                request, "Não foi possível salvar o item do Relatório EACE: dados inválidos."
            )
    return redirect("ri_detail", inep=inep)


@login_required
def ri_item_relatorio_eace_delete_view(request, item_pk):
    """RN-018 (ampliada, 2026-08-27): exclusão de qualquer item do
    Relatório EACE (KIT ou Produto) — mesma exceção da edição acima, só
    Administrador (RN-004)."""
    item = get_object_or_404(RiItemRelatorioEace, pk=item_pk)
    inep = item.ri.escola.inep
    if _bloqueado_faturamento_concluido(item.ri):
        messages.error(request, MENSAGEM_BLOQUEIO_FATURAMENTO_CONCLUIDO)
        return redirect("ri_detail", inep=inep)
    if not request.user.is_administrador:
        return HttpResponseForbidden("Somente Administrador pode excluir itens.")
    if request.method == "POST":
        ri = item.ri
        valor_anterior = _resumo_item_ixc(item.descricao_item, item.quantidade, item.valor_unitario)
        item.delete()
        _registrar_log_campo(
            ri, request.user, "Item do Relatório EACE (excluído)", valor_anterior, "Excluído"
        )
        # RN-003: recalcula o confronto formal contra o Lado IXC a cada
        # mudança do Lado Relatório EACE.
        sincronizar_divergencia_kit_relatorio(ri)
        messages.success(request, "Item do Relatório EACE excluído.")
    return redirect("ri_detail", inep=inep)
