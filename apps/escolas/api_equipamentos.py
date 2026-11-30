"""API de equipamentos por INEP (FEAT-058): Lado 1 e Lado 2 do MIP e o status do RI.

Só leitura. Só entram os INEPs com o MIP concluído (`Escola.status_mip` = "Processo Concluído",
`FATURAMENTO_CONCLUIDO`; pedido do usuário, 2026-11-30) — na prática todos com o RI em "Faturamento RI Concluído".

Os mesmos dados da tela do MIP (`mip_detail_view`), montados pelas mesmas funções:

- Lado 1 (Kit declarado EACE): equipamentos definidos para instalação no início do projeto. Itens do RI
  (`RiItemEace`) quando lançados; sem lançamento, a referência do `Escola.kit_inicial` no catálogo (RN-010),
  marcada com `"referencia": true`.
- Lado 2 (IXC): o que foi instalado (`RiItemIxc` do RI atual).

O Lado 3 (Relatório EACE do MIP) não entra (pedido do usuário, 2026-11-30).

Cada lado traz os itens (descrição, quantidade, valor de serviço) e o total (quantidade × valor de serviço). Valor de
serviço sem correspondência no catálogo vem `null` e marca o total como incompleto — nunca é inventado.

`status` é o status do RI atual (o mais recente) da escola; `null` quando a escola ainda não tem RI.

Autenticação: header `Authorization: Bearer <EQUIPAMENTOS_API_TOKEN>` (token vazio = API desligada, 503).

- GET /api/equipamentos/ineps/?inep=11111111,22222222&page=1&page_size=100
  Lista paginada (ordem de INEP). `inep` é opcional e aceita vários separados por vírgula.
- GET /api/equipamentos/ineps/<inep>/
  Um INEP só (404 se não existir ou se o MIP dele não estiver concluído)."""

import hmac

from django.conf import settings
from django.core.paginator import EmptyPage, Paginator
from django.db.models import Prefetch
from django.http import JsonResponse
from django.views.decorators.http import require_GET

from apps.ri.models import KitPadrao, Ri

from .models import Escola
from .services import _resolver_lado_ixc, _valor_total_itens
from .views import _resolver_lado_kit_declarado

DEFAULT_PAGE_SIZE = 100
MAX_PAGE_SIZE = 1000


def _error(message, status):
    return JsonResponse({"erro": message}, status=status)


def _check_token(request):
    """None if the request carries the configured token; otherwise the error response."""
    expected = settings.EQUIPAMENTOS_API_TOKEN
    if not expected:
        return _error("API de equipamentos desligada (EQUIPAMENTOS_API_TOKEN vazio).", 503)
    header = request.headers.get("Authorization", "")
    received = header[7:].strip() if header.startswith("Bearer ") else ""
    if not received or not hmac.compare_digest(received.encode(), expected.encode()):
        return _error("Token inválido.", 401)
    return None


def _schools_queryset():
    latest_ris = Ri.objects.order_by("-criado_em", "-pk").prefetch_related("itens_eace", "itens_ixc")
    return (
        Escola.objects.filter(status_mip=Escola.FATURAMENTO_CONCLUIDO)
        .order_by("inep")
        .prefetch_related(Prefetch("ris", queryset=latest_ris))
    )


def _money(value):
    return str(value) if value is not None else None


def _side(items, extra_keys=()):
    total, incomplete = _valor_total_itens(items)
    return {
        "itens": [
            {
                "descricao": item["descricao"],
                "quantidade": item["quantidade"],
                "valor_servico": _money(item["valor_servico"]),
                **{key: item.get(key, False) for key in extra_keys},
            }
            for item in items
        ],
        "valor_total": _money(total),
        "valor_total_incompleto": incomplete,
    }


def _school_data(school, catalog):
    ris = school.ris.all()
    ri = ris[0] if ris else None
    return {
        "inep": school.inep,
        "escola": school.nome,
        "uf": school.estado,
        "municipio": school.municipio,
        "lote": school.lote,
        "ri_id": ri.pk if ri else None,
        "status": {"codigo": ri.status, "descricao": ri.get_status_display()} if ri else None,
        "lado1": _side(_resolver_lado_kit_declarado(school, ri, catalog), extra_keys=("referencia",)),
        "lado2": _side(_resolver_lado_ixc(ri, school.lote, catalog), extra_keys=("eh_kit",)),
    }


def concluded_schools_data():
    """Todos os INEPs com o MIP concluído, no mesmo formato da API — usado também pelo relatório aberto
    (`views_relatorio_equipamentos`)."""
    catalog = list(KitPadrao.objects.all())
    return [_school_data(school, catalog) for school in _schools_queryset()]


def _positive_int(text, default):
    if not text:
        return default
    try:
        value = int(text)
    except ValueError:
        return None
    return value if value > 0 else None


@require_GET
def schools_view(request):
    refused = _check_token(request)
    if refused:
        return refused
    page_number = _positive_int(request.GET.get("page"), 1)
    page_size = _positive_int(request.GET.get("page_size"), DEFAULT_PAGE_SIZE)
    if page_number is None or page_size is None:
        return _error("page e page_size devem ser números inteiros positivos.", 400)
    page_size = min(page_size, MAX_PAGE_SIZE)

    schools = _schools_queryset()
    ineps = [inep.strip() for inep in (request.GET.get("inep") or "").split(",") if inep.strip()]
    if ineps:
        schools = schools.filter(inep__in=ineps)

    paginator = Paginator(schools, page_size)
    try:
        page = paginator.page(page_number)
    except EmptyPage:
        return _error(f"Página {page_number} não existe (total de páginas: {paginator.num_pages}).", 404)

    catalog = list(KitPadrao.objects.all())
    return JsonResponse({
        "total": paginator.count,
        "pagina": page.number,
        "total_paginas": paginator.num_pages,
        "tamanho_pagina": page_size,
        "ineps": [_school_data(school, catalog) for school in page.object_list],
    })


@require_GET
def school_detail_view(request, inep):
    refused = _check_token(request)
    if refused:
        return refused
    school = _schools_queryset().filter(inep=inep).first()
    if school is None:
        return _error(f"INEP {inep} não encontrado ou sem o MIP concluído.", 404)
    return JsonResponse(_school_data(school, list(KitPadrao.objects.all())))
