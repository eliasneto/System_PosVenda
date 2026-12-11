"""Robôs do RPA EACE em paralelo (ADR-009; pedido do usuário, 2026-11-10).

Emenda a RN-058/ADR-008 ("no máximo 1 execução do portal por vez"): cada
robô ativo cadastrado no admin (`apps.core.models.RoboRpaEace`) é 1
processo próprio, com navegador e login próprios, consumindo a MESMA fila
(envios do RI e do MIP, ordem de chegada). Garantias para um não atrapalhar
o outro:

1. **Reserva sob trava** - `reservar_proximo_envio` escolhe e marca o item
   "Processando" dentro de uma transação que trava a linha única de
   `TravaFilaRpaEace`; 2 robôs nunca reservam ao mesmo tempo, então nunca
   pegam o mesmo item. A trava é solta antes de abrir o navegador - a
   execução roda em paralelo.
2. **1 robô por INEP** - um item cujo INEP (ou LOTE, no MIP) já está
   "Processando" em outro robô é pulado; o robô pega o próximo livre. Evita
   2 robôs mexendo no mesmo pedido do portal e a corrida no avanço do
   status do RI (RN-056) entre 2 NFs do mesmo INEP.
3. **Cada robô recupera só o que é seu** - log preso em "Processando" só
   volta para a fila quando o robô dono não está rodando (`robo` no log).
"""

from __future__ import annotations

from django.db import transaction
from django.db.models import Q

from apps.core.models import RoboRpaEace, TravaFilaRpaEace
from apps.escolas.models import LogRpaEaceMip, NotaFiscalBdo
from apps.escolas.nf_bdo import executar_envio_nf_bdo, reservar_nota_bdo
from apps.escolas.rpa_mip_lote import executar_envio_mip, recuperar_envios_mip_interrompidos

from .models import LogRpaEace, RiItemRelatorioEace
from .services import _recuperar_logs_processando_orfaos, executar_log_rpa_eace

RI = "RI"
MIP = "MIP"
BDO = "BDO"  # NF do BDO - só entra aqui com prioridade (FEAT-061)

# Quantos itens "Na fila" de cada tipo olhar por reserva, procurando um de
# INEP livre - a fila real fica bem abaixo disso.
LIMITE_CANDIDATOS = 300


def filtro_dos_robos(robo_ids) -> Q:
    """Logs cujo robô está em `robo_ids` (`None` = robô padrão do .env)."""
    robo_ids = set(robo_ids)
    filtro = Q(robo_id__in=[pk for pk in robo_ids if pk is not None])
    if None in robo_ids:
        filtro |= Q(robo__isnull=True)
    return filtro


def recuperar_envios_interrompidos(filtro: Q) -> list[str]:
    """Devolve para a fila (ou Erro "interrompido", na 2ª vez - RN-058) os
    envios RI/MIP "Processando" que casam com `filtro`. Devolve os ids
    recuperados, prefixados pelo tipo."""
    with transaction.atomic():
        ri = _recuperar_logs_processando_orfaos(filtro)
    mip = recuperar_envios_mip_interrompidos(filtro)
    return [f"{RI}#{pk}" for pk in ri] + [f"{MIP}#{pk}" for pk in mip]


def recuperar_envios_de_robos_parados(robos_rodando) -> list[str]:
    """Supervisor: tudo "Processando" de um robô que não tem processo
    rodando agora só pode ser resto de um processo que morreu no meio."""
    return recuperar_envios_interrompidos(~filtro_dos_robos(robos_rodando))


def _ineps_ocupados() -> tuple[set[str], set[int]]:
    ineps = set(
        LogRpaEace.objects.filter(resultado=LogRpaEace.PROCESSANDO).values_list("ri__escola__inep", flat=True)
    )
    ineps |= set(
        LogRpaEaceMip.objects.filter(resultado=LogRpaEaceMip.PROCESSANDO).values_list(
            "lote__escolas__inep", flat=True
        )
    )
    lotes = set(
        LogRpaEaceMip.objects.filter(resultado=LogRpaEaceMip.PROCESSANDO).values_list("lote_id", flat=True)
    )
    ineps.discard(None)
    return ineps, lotes


def _osps_por_ri(ri_ids) -> dict[int, set[str]]:
    """OSPs dos itens de cada RI (`RiItemRelatorioEace.num_osp`) - a NF do RI
    é anexada em uma delas (`services._resolver_osp_da_nota_fiscal`)."""
    osps: dict[int, set[str]] = {}
    for ri_id, osp in RiItemRelatorioEace.objects.filter(ri_id__in=set(ri_ids)).exclude(num_osp="").values_list(
        "ri_id", "num_osp"
    ):
        osps.setdefault(ri_id, set()).add(osp.strip())
    return osps


def _osps_ocupadas() -> set[str]:
    """Pedido do usuário (2026-11-11): 1 robô por OSP. O botão "Enviar
    notas" da OSP envia TODAS as notas anexadas nela - 2 robôs na mesma OSP
    (INEPs diferentes) poderiam enviar a nota um do outro antes da hora."""
    ri_ids = LogRpaEace.objects.filter(resultado=LogRpaEace.PROCESSANDO).values_list("ri_id", flat=True)
    ocupadas = set().union(*_osps_por_ri(ri_ids).values()) if ri_ids else set()
    # Faturamento complementar (v1.6.0): a NF complementar vai na OSP gravada no log.
    ocupadas |= {
        osp.strip() for osp in LogRpaEace.objects.filter(resultado=LogRpaEace.PROCESSANDO)
        .exclude(num_osp="").values_list("num_osp", flat=True)
    }
    return ocupadas


def fila_do_item(tipo, log):
    """Fila do item para a prioridade da fila: "RI", "MIP", "BDO_RE" ou "BDO_RI"."""
    if tipo == BDO:
        return f"{BDO}_{log.boletim.tipo}"
    return tipo


def chave_de_ordem(tipo, log, fila_prioritaria=""):
    """FEAT-061 (pedido do usuário, 2026-12-11): ordem da fila.

    1. Processo marcado como prioritário (prioridade individual) - vale
       mais que a prioridade da fila;
    2. itens da fila prioritária (RI, MIP, BDO RE ou BDO RI), quando houver uma;
    3. ordem de chegada (`enfileirado_em`; no empate o RI vem antes - mesmo
       critério do worker único anterior)."""
    return (
        0 if log.prioritario else 1,
        0 if fila_prioritaria and fila_do_item(tipo, log) == fila_prioritaria else 1,
        log.enfileirado_em or log.criado_em,
        {RI: 0, MIP: 1}.get(tipo, 2),
        log.pk,
    )


def _notas_bdo_com_prioridade(fila_prioritaria):
    """NFs do BDO que entram na fila de RI/MIP: só as prioritárias e as da
    fila prioritária do BDO. Sem prioridade, o BDO continua no fim (depois
    de RI, MIP e da Leitura EACE do BDO), como antes."""
    filtro = Q(prioritario=True)
    if fila_prioritaria in (TravaFilaRpaEace.FILA_BDO_RE, TravaFilaRpaEace.FILA_BDO_RI):
        filtro |= Q(boletim__tipo=fila_prioritaria.split("_", 1)[1])
    return (
        NotaFiscalBdo.objects.filter(filtro, situacao=NotaFiscalBdo.NA_FILA)
        .select_related("boletim")
        .order_by("-prioritario", "enfileirado_em", "pk")[:LIMITE_CANDIDATOS]
    )


def _itens_na_fila(fila_prioritaria):
    # Prioritários primeiro também na consulta, para nunca ficarem de fora
    # do limite de candidatos.
    ris = (
        LogRpaEace.objects.filter(resultado=LogRpaEace.NA_FILA)
        .select_related("ri__escola")
        .order_by("-prioritario", "enfileirado_em", "id")[:LIMITE_CANDIDATOS]
    )
    mips = (
        LogRpaEaceMip.objects.filter(resultado=LogRpaEaceMip.NA_FILA)
        .prefetch_related("lote__escolas")
        .order_by("-prioritario", "enfileirado_em", "id")[:LIMITE_CANDIDATOS]
    )
    itens = [(RI, log) for log in ris] + [(MIP, log) for log in mips]
    itens += [(BDO, nota) for nota in _notas_bdo_com_prioridade(fila_prioritaria)]
    itens.sort(key=lambda item: chave_de_ordem(item[0], item[1], fila_prioritaria))
    return itens


def posicoes_na_fila():
    """Posição (1-based) de cada item "Na fila" na ordem em que os robôs vão
    pegar, RI, MIP e BDO com prioridade juntos: `{(tipo, pk): posição}`. Não
    conta os pulos por INEP/OSP ocupado (decididos só na hora da reserva)."""
    fila_prioritaria = TravaFilaRpaEace.configuracao().fila_prioritaria
    return {
        (tipo, log.pk): posicao
        for posicao, (tipo, log) in enumerate(_itens_na_fila(fila_prioritaria), start=1)
    }


def _candidatos(fila_prioritaria=""):
    """Itens "Na fila" de RI e MIP na ordem de `chave_de_ordem`."""
    for tipo, log in _itens_na_fila(fila_prioritaria):
        if tipo == RI:
            yield tipo, log, {log.ri.escola.inep}
        elif tipo == MIP:
            yield tipo, log, {escola.inep for escola in log.lote.escolas.all()}
        else:  # BDO: não é por INEP (sem trava por INEP/OSP, como antes)
            yield tipo, log, set()


def reservar_proximo_envio(robo: RoboRpaEace | None):
    """Marca "Processando" (com o robô) o primeiro envio da fila (ordem de
    `chave_de_ordem`) cujo INEP/LOTE/OSP não esteja com outro robô. O que já
    está "Processando" nunca é interrompido: a prioridade vale para a
    próxima reserva. Devolve `(tipo, log)` ou `None` se não houver nada
    livre."""
    with transaction.atomic():
        TravaFilaRpaEace.objects.select_for_update().get_or_create(pk=1)
        fila_prioritaria = TravaFilaRpaEace.objects.values_list("fila_prioritaria", flat=True).get(pk=1)
        ineps_ocupados, lotes_ocupados = _ineps_ocupados()
        osps_ocupadas = _osps_ocupadas()
        candidatos = list(_candidatos(fila_prioritaria))
        osps_ri = _osps_por_ri(log.ri_id for tipo, log, _ in candidatos if tipo == RI)
        for tipo, log, ineps in candidatos:
            if tipo == BDO:
                if reservar_nota_bdo(log.pk, robo):
                    return tipo, log.pk
                continue
            if ineps & ineps_ocupados:
                continue
            if tipo == MIP and log.lote_id in lotes_ocupados:
                continue
            # 1 robô por OSP (conservador: RI com itens em 2 OSPs espera as 2).
            if tipo == RI and (osps_ri.get(log.ri_id, set()) | ({log.num_osp.strip()} if log.num_osp else set())) & osps_ocupadas:
                continue
            modelo = LogRpaEace if tipo == RI else LogRpaEaceMip
            reservado = modelo.objects.filter(pk=log.pk, resultado=modelo.NA_FILA).update(
                resultado=modelo.PROCESSANDO, etapa_atual="", progresso_pct=0, robo=robo,
            )
            if reservado:
                return tipo, log.pk
    return None


def executar_envio_reservado(tipo: str, log_id: int) -> dict:
    """Roda o RPA do envio já reservado - fora da trava, em paralelo com
    os outros robôs."""
    if tipo == RI:
        log = LogRpaEace.objects.select_related(
            "ri", "ri__escola", "documento_pdf", "documento_xml",
        ).get(pk=log_id)
        return executar_log_rpa_eace(log)
    if tipo == BDO:
        nota = executar_envio_nf_bdo(log_id)
        return {"log_id": nota.pk, "resultado": nota.get_situacao_display(), "motivo": nota.motivo_erro}
    log = LogRpaEaceMip.objects.select_related("lote", "nota_fiscal").get(pk=log_id)
    return executar_envio_mip(log)
