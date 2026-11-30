"""Relatório de equipamentos por INEP (FEAT-058): Lado 1 × Lado 2 e status do RI dos INEPs com o MIP concluído.

Rota aberta, sem login (pedido do usuário, 2026-11-30) — isenta em `apps.core.middleware`. Só leitura: os mesmos
dados da API (`api_equipamentos.concluded_schools_data`), calculados a cada acesso; filtros e CSV rodam no navegador."""

from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.http import require_GET

from .api_equipamentos import concluded_schools_data


@require_GET
def equipment_report_view(request):
    return render(request, "escolas/relatorio_equipamentos.html",
                  {"dados": concluded_schools_data(), "gerado_em": timezone.localtime()})
