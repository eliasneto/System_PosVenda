"""Painel da fila do RPA EACE para TV (pedido do usuário, 2026-11-11).

Link direto, sem login, para deixar aberto numa televisão acompanhando o
processamento: `/fila-tv/<FILA_TV_TOKEN>/`. Só leitura - nenhuma ação, nenhum
link para dentro do sistema. A página se atualiza sozinha a cada 10 s
buscando só o conteúdo (`/conteudo/`), sem recarregar a página inteira.

Sem `FILA_TV_TOKEN` configurado, ou com o código errado no endereço, responde
404 (não revela que o painel existe).
"""

from __future__ import annotations

import math
import secrets
import time
from datetime import timedelta

from django.conf import settings
from django.db.models import Exists, OuterRef, Q
from django.http import Http404
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache

from apps.core.models import EstadoRobosRpaEace, RoboRpaEace
from types import SimpleNamespace

from apps.escolas.models import LogRpaEaceMip, NotaFiscalBdo

from .capacidade_robos import amostra_cpu as _amostra_cpu
from .models import LogRpaEace

INTERVALO_SEGUNDOS = 10
QTD_PROXIMOS = 8
QTD_ULTIMOS = 8
JANELA_RITMO_MINUTOS = 15  # ritmo da previsão "Fila zera em"


def _validar_token(token: str) -> None:
    esperado = settings.FILA_TV_TOKEN
    if not esperado or not secrets.compare_digest(token.encode(), esperado.encode()):
        raise Http404


def _item_ri(log: LogRpaEace) -> dict:
    escola = log.ri.escola
    return {
        "tipo": "RI",
        "inep": escola.inep,
        "nome": escola.nome,
        "nota": log.documento_pdf.arquivo.name.rsplit("/", 1)[-1] if log.documento_pdf else "",
        "log": log,
    }


def _item_mip(log: LogRpaEaceMip) -> dict:
    return {
        "tipo": "MIP",
        "inep": f"LOTE {log.lote.estado}",
        "nome": log.lote.municipio,
        "nota": log.nome_nota_fiscal,
        "log": log,
    }


# NF do BDO (2026-11-13) no mesmo formato dos logs do RI/MIP que o painel usa
_RESULTADO_BDO = {NotaFiscalBdo.NA_FILA: "na_fila", NotaFiscalBdo.PROCESSANDO: "processando",
                  NotaFiscalBdo.ANEXADA: "sucesso", NotaFiscalBdo.ERRO: "erro",
                  NotaFiscalBdo.JA_NO_PORTAL: "atencao"}  # 2026-12-11: card já com NF é informação


def _item_bdo(nota: NotaFiscalBdo) -> dict:
    from apps.escolas.leitura_eace_bdo import mensagem_motivo_bdo

    log = SimpleNamespace(
        resultado=_RESULTADO_BDO.get(nota.situacao, "erro"), robo=nota.robo, robo_id=nota.robo_id,
        etapa_atual=nota.etapa_atual, progresso_pct=nota.progresso_pct, executado_em=nota.finalizado_em,
        enfileirado_em=nota.enfileirado_em, criado_em=nota.criado_em, motivo_erro=nota.motivo_erro,
        motivo_erro_legivel=mensagem_motivo_bdo(nota.motivo_erro) if nota.motivo_erro else "",
        tentativas=1 if nota.situacao == NotaFiscalBdo.NA_FILA and nota.finalizado_em else 0,  # reenvio depois de erro
    )
    return {
        "tipo": "BDO",
        "inep": f"BDO {nota.boletim.numero}" if nota.boletim else "BDO",
        "nome": str(nota.municipio_bdo or ""),
        "nota": nota.nome_arquivo,
        "log": log,
    }


def _quando(item: dict):
    log = item["log"]
    return log.executado_em or log.enfileirado_em or log.criado_em


# Saúde do servidor no painel (pedido do usuário, 2026-11-11): o container
# lê /proc do Linux, que mostra a memória e a carga da máquina inteira (não
# só do container). Limites calibrados no incidente de 2026-11-11 (3,8 GB,
# swap cheio, metade das notas falhando): abaixo de 1 GB livre o Chromium
# dos robôs começa a ficar lento.
MEMORIA_CRITICA_MB = 1024
MEMORIA_ATENCAO_MB = 2048
# Uso REAL do processador (0-100%, todos os núcleos), medido em /proc/stat
# entre 2 leituras - correção 2026-11-11: antes era a carga média
# (loadavg / núcleos), que conta também quem espera a vez e passava de 100%
# (painel mostrava 152% com o processador em 95%).
CPU_ATENCAO_PCT = 85
CPU_CRITICA_PCT = 97
# Última leitura de /proc/stat (por processo do gunicorn): a próxima
# atualização do painel (~10 s depois) mede o uso nesse intervalo.
_ULTIMA_AMOSTRA_CPU: dict[str, tuple[float, int, int]] = {}


def _ler_meminfo(caminho="/proc/meminfo") -> dict[str, int]:
    valores = {}
    with open(caminho, encoding="ascii") as arquivo:
        for linha in arquivo:
            nome, _, resto = linha.partition(":")
            partes = resto.split()
            if partes:
                valores[nome] = int(partes[0])  # kB
    return valores


def uso_cpu_pct(caminho="/proc/stat", pausa=0.5) -> int:
    """% do tempo em que os núcleos estiveram ocupados desde a leitura
    anterior (se recente) ou numa janela curta de `pausa` segundos."""
    agora = time.monotonic()
    anterior = _ULTIMA_AMOSTRA_CPU.get(caminho)
    if anterior is None or not (1 <= agora - anterior[0] <= 120):
        total0, ocioso0 = _amostra_cpu(caminho)
        time.sleep(pausa)
        agora = time.monotonic()
    else:
        _, total0, ocioso0 = anterior
    total1, ocioso1 = _amostra_cpu(caminho)
    _ULTIMA_AMOSTRA_CPU[caminho] = (agora, total1, ocioso1)
    delta_total = total1 - total0
    if delta_total <= 0:
        return 0
    return max(0, min(100, round(100 * (delta_total - (ocioso1 - ocioso0)) / delta_total)))


def saude_servidor(meminfo="/proc/meminfo", stat="/proc/stat", cpu_pct: int | None = None) -> dict | None:
    """Memória livre e carga do processador do servidor, com o nível
    ("ok"/"atencao"/"critico") de cada uma e a mensagem do alerta. `None`
    fora do Linux (ex.: rodando direto no Windows). `cpu_pct`: o valor já
    medido pelo supervisor dos robôs; sem ele, mede aqui."""
    try:
        mem = _ler_meminfo(meminfo)
        if cpu_pct is None:
            cpu_pct = uso_cpu_pct(stat)
    except (OSError, ValueError, IndexError):
        return None
    livre_mb = mem.get("MemAvailable", 0) // 1024
    total_mb = mem.get("MemTotal", 0) // 1024
    swap_usado_mb = (mem.get("SwapTotal", 0) - mem.get("SwapFree", 0)) // 1024

    nivel_memoria = (
        "critico" if livre_mb < MEMORIA_CRITICA_MB else "atencao" if livre_mb < MEMORIA_ATENCAO_MB else "ok"
    )
    nivel_cpu = "critico" if cpu_pct >= CPU_CRITICA_PCT else "atencao" if cpu_pct >= CPU_ATENCAO_PCT else "ok"
    alertas = []
    if nivel_memoria == "critico":
        alertas.append(
            f"Memória do servidor quase no fim ({livre_mb / 1024:.1f} GB livre) - os robôs vão ficar lentos "
            "e falhar. Desative um robô no admin."
        )
    if nivel_cpu == "critico":
        alertas.append(
            f"Processador do servidor no limite ({cpu_pct}%) - as notas vão demorar mais. "
            "Se continuar, desative um robô no admin."
        )
    return {
        # em % (painel técnico, 2026-11-16), como o processador
        "memoria_pct": round(100 * (total_mb - livre_mb) / total_mb) if total_mb else 0,
        "livre_gb": f"{livre_mb / 1024:.1f}".replace(".", ","),
        "total_gb": f"{total_mb / 1024:.0f}",
        "swap_usado_gb": f"{swap_usado_mb / 1024:.1f}".replace(".", ",") if swap_usado_mb > 256 else "",
        "nivel_memoria": nivel_memoria,
        "cpu_pct": cpu_pct,
        "nivel_cpu": nivel_cpu,
        "alertas": alertas,
    }


def _previsao_fila_zerar(pendentes: int, saida_hora: int, agora) -> dict | None:
    """{"texto": "~2 h 30 min", "as": "16:40"} - `None` quando a fila já está
    vazia; {"texto": None} quando nada saiu da fila na última hora (sem
    ritmo para calcular)."""
    if not pendentes:
        return None
    if not saida_hora:
        return {"texto": None, "as": None}
    minutos = max(1, math.ceil(pendentes * 60 / saida_hora))
    horas, resto = divmod(minutos, 60)
    if not horas:
        texto = f"~{resto} min"
    elif horas >= 24:
        texto = f"~{math.ceil(minutos / 1440 * 10) / 10:g} dia(s)".replace(".", ",")
    else:
        texto = f"~{horas} h" + (f" {resto:02d} min" if resto else "")
    fim = timezone.localtime(agora + timedelta(minutes=minutos))
    mesmo_dia = fim.date() == timezone.localtime(agora).date()
    return {"texto": texto, "as": fim.strftime("%H:%M") if mesmo_dia else fim.strftime("%d/%m %H:%M")}


SEGUNDOS_MEDICAO_RECENTE = 30


def _cpu_do_supervisor(estado_robos, agora) -> int | None:
    """Processador do servidor medido pelo supervisor na mesma janela do uso
    de cada robô (correção 2026-11-17: medido aqui, em outra janela, a soma
    dos robôs passava do total). `None` se o supervisor não gravou há pouco
    (parado) - aí a tela mede por conta própria."""
    if (estado_robos and estado_robos.cpu_servidor_pct is not None and estado_robos.atualizado_em
            and agora - estado_robos.atualizado_em <= timedelta(seconds=SEGUNDOS_MEDICAO_RECENTE)):
        return estado_robos.cpu_servidor_pct
    return None


def contexto_fila_tv(agora=None, tecnico=False) -> dict:
    """`tecnico`: o painel técnico do admin (2026-11-16) - tudo do painel do usuário mais servidor (memória e
    processador em %), limite/capacidade/freio dos robôs e o uso de cada robô. O link do usuário não mostra nada
    disso."""
    agora = agora or timezone.now()
    inicio_do_dia = timezone.localtime(agora).replace(hour=0, minute=0, second=0, microsecond=0)
    uma_hora = agora - timedelta(hours=1)

    ri = LogRpaEace.objects.select_related("ri__escola", "documento_pdf", "robo")
    mip = LogRpaEaceMip.objects.select_related("lote", "robo")
    bdo = NotaFiscalBdo.objects.select_related("boletim", "municipio_bdo", "robo")

    processando = [_item_ri(log) for log in ri.filter(resultado=LogRpaEace.PROCESSANDO)]
    processando += [_item_mip(log) for log in mip.filter(resultado=LogRpaEaceMip.PROCESSANDO)]
    processando += [_item_bdo(nota) for nota in bdo.filter(situacao=NotaFiscalBdo.PROCESSANDO)]
    processando.sort(key=lambda item: (item["log"].robo.nome if item["log"].robo else ""))

    proximos = [_item_ri(log) for log in ri.filter(resultado=LogRpaEace.NA_FILA).order_by("enfileirado_em", "id")[:QTD_PROXIMOS]]
    proximos += [_item_mip(log) for log in mip.filter(resultado=LogRpaEaceMip.NA_FILA).order_by("enfileirado_em", "id")[:QTD_PROXIMOS]]
    proximos += [_item_bdo(nota) for nota in bdo.filter(situacao=NotaFiscalBdo.NA_FILA).order_by("enfileirado_em", "id")[:QTD_PROXIMOS]]
    proximos.sort(key=_quando)
    proximos = proximos[:QTD_PROXIMOS]

    # "Últimas execuções": toda tentativa grava `executado_em`, inclusive a
    # que falhou e voltou para a fila (resultado "Na fila" com motivo).
    ultimos = [_item_ri(log) for log in ri.filter(executado_em__isnull=False).order_by("-executado_em")[:QTD_ULTIMOS]]
    ultimos += [_item_mip(log) for log in mip.filter(executado_em__isnull=False).order_by("-executado_em")[:QTD_ULTIMOS]]
    ultimos += [_item_bdo(nota) for nota in bdo.filter(finalizado_em__isnull=False).order_by("-finalizado_em")[:QTD_ULTIMOS]]
    ultimos.sort(key=_quando, reverse=True)
    ultimos = ultimos[:QTD_ULTIMOS]

    def contar(qs_ri, qs_mip, qs_bdo=None):
        return qs_ri.count() + qs_mip.count() + (qs_bdo.count() if qs_bdo is not None else 0)

    sucesso_hoje = contar(
        LogRpaEace.objects.filter(resultado=LogRpaEace.SUCESSO, executado_em__gte=inicio_do_dia,
                                  concluido_manualmente=False),
        LogRpaEaceMip.objects.filter(resultado=LogRpaEaceMip.SUCESSO, executado_em__gte=inicio_do_dia),
        NotaFiscalBdo.objects.filter(situacao=NotaFiscalBdo.ANEXADA, finalizado_em__gte=inicio_do_dia),
    )
    atencao_hoje = contar(
        LogRpaEace.objects.filter(resultado=LogRpaEace.ATENCAO, executado_em__gte=inicio_do_dia),
        LogRpaEaceMip.objects.filter(resultado=LogRpaEaceMip.ATENCAO, executado_em__gte=inicio_do_dia),
        NotaFiscalBdo.objects.filter(situacao=NotaFiscalBdo.JA_NO_PORTAL, finalizado_em__gte=inicio_do_dia),
    )
    erro_hoje = contar(
        LogRpaEace.objects.filter(resultado=LogRpaEace.ERRO, executado_em__gte=inicio_do_dia),
        # Pedido do usuário (2026-12-11): reenviar o LOTE cria outro envio da mesma NF e o erro antigo ficava
        # contado até a meia-noite. Reenviado, ele sai, como no RI e no BDO (que reaproveitam o registro).
        LogRpaEaceMip.objects.filter(resultado=LogRpaEaceMip.ERRO, executado_em__gte=inicio_do_dia).exclude(
            Exists(LogRpaEaceMip.objects.filter(
                Q(nota_fiscal=OuterRef("nota_fiscal")) | Q(nome_nota_fiscal=OuterRef("nome_nota_fiscal")),
                lote=OuterRef("lote"), pk__gt=OuterRef("pk")))),
        NotaFiscalBdo.objects.filter(situacao=NotaFiscalBdo.ERRO, finalizado_em__gte=inicio_do_dia),
    )
    # Pedido do usuário (2026-11-11): o que está sendo reprocessado agora
    # ("Processando") não conta como falha - só conta o que terminou mal
    # (Erro) ou ainda espera a nova tentativa (Na fila); assim que a nova
    # tentativa dá certo, o log vira Sucesso e sai da contagem.
    tentativas_hora = contar(
        LogRpaEace.objects.filter(executado_em__gte=uma_hora).exclude(resultado=LogRpaEace.PROCESSANDO),
        LogRpaEaceMip.objects.filter(executado_em__gte=uma_hora).exclude(resultado=LogRpaEaceMip.PROCESSANDO),
        NotaFiscalBdo.objects.filter(finalizado_em__gte=uma_hora, situacao__in=(
            NotaFiscalBdo.ANEXADA, NotaFiscalBdo.ERRO, NotaFiscalBdo.JA_NO_PORTAL)),
    )
    sucesso_hora = contar(
        LogRpaEace.objects.filter(executado_em__gte=uma_hora, resultado__in=LogRpaEace.RESULTADOS_ENVIADOS),
        LogRpaEaceMip.objects.filter(executado_em__gte=uma_hora, resultado__in=(LogRpaEaceMip.SUCESSO, LogRpaEaceMip.ATENCAO)),
        NotaFiscalBdo.objects.filter(finalizado_em__gte=uma_hora, situacao__in=(
            NotaFiscalBdo.ANEXADA, NotaFiscalBdo.JA_NO_PORTAL)),
    )

    # Previsão de quando a fila zera (pedido do usuário, 2026-11-11): no
    # ritmo dos últimos 15 min (projetado para 1 hora), contando só o que
    # SAIU da fila (Sucesso, Atenção ou Erro definitivo) - a nova tentativa
    # volta para a fila, não conta. Janela curta de propósito: com 1 hora a
    # previsão levava 1 hora para refletir robôs ligados/desligados.
    janela = agora - timedelta(minutes=JANELA_RITMO_MINUTOS)
    saida_hora = contar(
        LogRpaEace.objects.filter(
            executado_em__gte=janela,
            resultado__in=(LogRpaEace.SUCESSO, LogRpaEace.ATENCAO, LogRpaEace.ERRO),
        ),
        LogRpaEaceMip.objects.filter(
            executado_em__gte=janela,
            resultado__in=(LogRpaEaceMip.SUCESSO, LogRpaEaceMip.ATENCAO, LogRpaEaceMip.ERRO),
        ),
        NotaFiscalBdo.objects.filter(finalizado_em__gte=janela, situacao__in=(
            NotaFiscalBdo.ANEXADA, NotaFiscalBdo.ERRO, NotaFiscalBdo.JA_NO_PORTAL)),
    ) * 60 // JANELA_RITMO_MINUTOS
    total_na_fila = contar(
        LogRpaEace.objects.filter(resultado=LogRpaEace.NA_FILA),
        LogRpaEaceMip.objects.filter(resultado=LogRpaEaceMip.NA_FILA),
        NotaFiscalBdo.objects.filter(situacao=NotaFiscalBdo.NA_FILA),
    )
    previsao = _previsao_fila_zerar(total_na_fila + len(processando), saida_hora, agora)

    ocupados = {item["log"].robo_id for item in processando}
    robos = [
        {"nome": robo.nome, "trabalhando": robo.pk in ocupados, "chave": str(robo.pk)}
        for robo in RoboRpaEace.objects.filter(ativo=True).order_by("pk")
    ]
    if not robos:
        robos = [{"nome": "Robô padrão", "trabalhando": bool(processando), "chave": "padrao"}]

    estado_robos = EstadoRobosRpaEace.objects.filter(pk=1).first() if tecnico else None
    if estado_robos:
        usos = estado_robos.robos_uso or {}
        for robo in robos:
            robo["uso"] = usos.get(robo["chave"])
        for item in processando:
            item["uso"] = usos.get(str(item["log"].robo_id) if item["log"].robo_id else "padrao")
    return {
        "tecnico": tecnico,
        "agora": agora,
        "processando": processando,
        "proximos": proximos,
        "ultimos": ultimos,
        "robos": robos,
        "total_na_fila": total_na_fila,
        "saida_hora": saida_hora,
        "previsao": previsao,
        "total_processando": len(processando),
        "sucesso_hoje": sucesso_hoje,
        "erro_hoje": erro_hoje,
        "atencao_hoje": atencao_hoje,
        "sucesso_hora": sucesso_hora,
        "falha_hora": tentativas_hora - sucesso_hora,
        "taxa_hora": round(100 * sucesso_hora / tentativas_hora) if tentativas_hora else None,
        "intervalo_segundos": INTERVALO_SEGUNDOS,
        "servidor": saude_servidor(cpu_pct=_cpu_do_supervisor(estado_robos, agora)) if tecnico else None,
        "estado_robos": estado_robos,
        # 1 minuto depois de uma redução e some (pedido do usuário, 2026-11-16)
        "aviso_freio": bool(estado_robos and estado_robos.freio_motivo and estado_robos.freio_aviso_ate
                            and estado_robos.freio_aviso_ate > agora),
    }


@never_cache
def fila_tv_view(request, token):
    _validar_token(token)
    return render(request, "ri/fila_tv.html", {
        **contexto_fila_tv(), "url_conteudo": reverse("fila_tv_conteudo", args=[token]),
        "url_planilha": reverse("fila_tv_planilha", args=[token]),
    })


@never_cache
def fila_tv_planilha_view(request, token):
    """Pedido do usuário (2026-11-11): planilha de relatório de tudo que foi
    processado (`relatorio_fila_tv.gerar_planilha`), com período opcional
    `?de=AAAA-MM-DD&ate=AAAA-MM-DD`."""
    _validar_token(token)
    return resposta_planilha(request)


def resposta_planilha(request):
    """A planilha do painel (link do usuário e painel técnico do admin)."""
    from datetime import date

    from django.http import HttpResponse

    from .relatorio_fila_tv import TIPOS, gerar_planilha

    def _data(nome):
        try:
            return date.fromisoformat(request.GET.get(nome) or "")
        except ValueError:
            return None

    de, ate = _data("de"), _data("ate")
    tipo = (request.GET.get("tipo") or "").upper()  # RI, MIP ou BDO (2026-11-16); vazio = todos
    tipo = tipo if tipo in TIPOS else ""
    nome = f"relatorio_rpa_eace_{f'{tipo.lower()}_' if tipo else ''}{timezone.localtime().strftime('%Y%m%d_%H%M')}.xlsx"
    resposta = HttpResponse(
        gerar_planilha(de, ate, tipo),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    resposta["Content-Disposition"] = f'attachment; filename="{nome}"'
    return resposta


@never_cache
def fila_tv_conteudo_view(request, token):
    _validar_token(token)
    return render(request, "ri/_fila_tv_conteudo.html", contexto_fila_tv())


# Painel técnico (pedido do usuário, 2026-11-16): dentro do admin do Django (`RoboRpaEaceAdmin.get_urls`, só equipe
# do admin) - o mesmo painel com servidor, limite/freio e o uso de cada robô.
def painel_tecnico_view(request):
    return render(request, "ri/fila_tv.html", {
        **contexto_fila_tv(tecnico=True), "url_conteudo": reverse("admin:core_roborpaeace_painel_tecnico_conteudo"),
        "url_planilha": reverse("admin:core_roborpaeace_painel_tecnico_planilha"),
    })


def painel_tecnico_conteudo_view(request):
    return render(request, "ri/_fila_tv_conteudo.html", contexto_fila_tv(tecnico=True))


# Link do painel técnico para entregar a quem precisa, sem login (`LinkPainelTecnico`, criado no admin): código
# inexistente ou link desativado -> 404, como o link da TV.
def _validar_link_tecnico(codigo: str) -> None:
    from apps.core.models import LinkPainelTecnico

    if not codigo or not LinkPainelTecnico.objects.filter(codigo=codigo, ativo=True).exists():
        raise Http404


@never_cache
def painel_tecnico_link_view(request, codigo):
    _validar_link_tecnico(codigo)
    return render(request, "ri/fila_tv.html", {
        **contexto_fila_tv(tecnico=True), "url_conteudo": reverse("painel_tecnico_link_conteudo", args=[codigo]),
        "url_planilha": reverse("painel_tecnico_link_planilha", args=[codigo]),
    })


@never_cache
def painel_tecnico_link_conteudo_view(request, codigo):
    _validar_link_tecnico(codigo)
    return render(request, "ri/_fila_tv_conteudo.html", contexto_fila_tv(tecnico=True))


@never_cache
def painel_tecnico_link_planilha_view(request, codigo):
    _validar_link_tecnico(codigo)
    return resposta_planilha(request)
