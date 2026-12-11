from django.urls import path

from . import (
    api_equipamentos, api_financeiro, views, views_bdo, views_relatorio_equipamentos, views_rpa_mip_lote,
    views_validacao_nf_mip,
)

urlpatterns = [
    # API do Módulo Financeiro (Entrada > IXC): planilhas de faturamento de implantação dos LOTEs (token Bearer)
    path("api/financeiro/mip/lotes/", api_financeiro.mip_lots_view, name="api_financeiro_mip_lotes"),
    path("api/financeiro/mip/lotes/<int:pk>/notas-fiscais/", api_financeiro.mip_lot_invoice_view,
         name="api_financeiro_mip_lote_notas_fiscais"),
    path("api/financeiro/mip/lotes/<int:pk>/planilhas/", api_financeiro.mip_lot_spreadsheets_view,
         name="api_financeiro_mip_lote_planilhas"),
    # API de equipamentos por INEP (FEAT-058): Lado 1/2/3 e status do RI (token Bearer próprio)
    path("api/equipamentos/ineps/", api_equipamentos.schools_view, name="api_equipamentos_ineps"),
    path("api/equipamentos/ineps/<str:inep>/", api_equipamentos.school_detail_view,
         name="api_equipamentos_inep"),
    # Relatório de equipamentos por INEP (FEAT-058): aberto, sem login (isento em apps/core/middleware.py)
    path("relatorios/equipamentos/", views_relatorio_equipamentos.equipment_report_view,
         name="relatorio_equipamentos"),
    path("mip/", views.mip_inep_view, name="mip_inep"),
    path("mip/retirar-do-grid/", views.mip_retirar_grid_view, name="mip_retirar_grid"),
    path("mip/pausar/", views.mip_pausar_view, name="mip_pausar"),
    path("mip/lote/", views.mip_lote_inep_view, name="mip_lote_inep"),
    path("mip/lote/criar/", views.mip_lote_criar_view, name="mip_lote_criar"),
    path("mip/lote/em-massa/previa/", views.mip_lotes_em_massa_previa_view, name="mip_lotes_em_massa_previa"),
    path("mip/lote/em-massa/criar/", views.mip_lotes_em_massa_criar_view, name="mip_lotes_em_massa_criar"),
    # e-mail do LOTE comentado (pedido do usuário, 2026-09-15) — ver apps.escolas.views.mip_lote_enviar_email_view
    # path("mip/lote/<int:pk>/enviar-email/", views.mip_lote_enviar_email_view, name="mip_lote_enviar_email"),
    path(
        "mip/lote/<int:pk>/baixar-planilha/",
        views.mip_lote_baixar_planilha_view,
        name="mip_lote_baixar_planilha",
    ),
    path(
        "mip/lote/baixar-planilhas-zip/",
        views.mip_lote_baixar_planilhas_zip_view,
        name="mip_lote_baixar_planilhas_zip",
    ),
    path("mip/lote/<int:pk>/status/", views.mip_lote_status_update_view, name="mip_lote_status_update"),
    path("mip/lote/status-em-massa/", views.mip_lote_status_em_massa_view, name="mip_lote_status_em_massa"),
    path("mip/lote/<int:pk>/desfazer/", views.mip_lote_desfazer_view, name="mip_lote_desfazer"),
    path("mip/lote/<int:pk>/reprovar/", views.mip_lote_reprovar_view, name="mip_lote_reprovar"),
    path(
        "mip/lote/<int:pk>/desfazer-reprovacao/", views.mip_lote_desfazer_reprovacao_view,
        name="mip_lote_desfazer_reprovacao",
    ),
    path(
        "mip/lote/<int:pk>/enviar-nf-portal/",
        views_rpa_mip_lote.rpa_mip_lote_enviar_view,
        name="rpa_mip_lote_enviar",
    ),
    path(
        "mip/lote/<int:pk>/enviar-nf-portal/status/",
        views_rpa_mip_lote.rpa_mip_lote_status_view,
        name="rpa_mip_lote_status",
    ),
    path(
        "mip/lote/<int:pk>/notas-fiscais/",
        views.mip_lote_notas_fiscais_upload_view,
        name="mip_lote_notas_fiscais_upload",
    ),
    path("bdo/", views_bdo.bdo_view, name="bdo"),
    path("bdo/recebiveis/", views_bdo.bdo_recebiveis_view, name="bdo_recebiveis"),
    path("bdo/<int:pk>/leitura-eace/", views_bdo.bdo_leitura_eace_view, name="bdo_leitura_eace"),
    path("bdo/<int:pk>/leitura-eace/status/", views_bdo.bdo_leitura_eace_status_view, name="bdo_leitura_eace_status"),
    path("bdo/recebiveis/medicao/", views_bdo.bdo_medicao_view, name="bdo_medicao"),
    path("bdo/nfs/enviar/", views_bdo.bdo_nf_remessa_view, name="bdo_nf_remessa"),
    path("bdo/nfs/<int:pk>/decidir/", views_bdo.bdo_nf_decidir_view, name="bdo_nf_decidir"),
    path("bdo/<int:pk>/nfs/fila/", views_bdo.bdo_nf_enfileirar_view, name="bdo_nf_enfileirar"),
    path("bdo/inep/<int:pk>/status-divergencia/", views_bdo.bdo_status_divergencia_view, name="bdo_status_divergencia"),
    path(
        "bdo/status-divergencia/massa/", views_bdo.bdo_status_divergencia_massa_view,
        name="bdo_status_divergencia_massa",
    ),
    path("validacao-mip-nf/", views_validacao_nf_mip.validacao_nf_mip_view, name="validacao_nf_mip"),
    path(
        "validacao-mip-nf/rodar/",
        views_validacao_nf_mip.validacao_nf_mip_rodar_view,
        name="validacao_nf_mip_rodar",
    ),
    path(
        "validacao-mip-nf/status/",
        views_validacao_nf_mip.validacao_nf_mip_status_view,
        name="validacao_nf_mip_status",
    ),
    path("mip/<str:inep>/", views.mip_detail_view, name="mip_detail"),
    path("mip/<str:inep>/status/", views.mip_status_update_view, name="mip_status_update"),
    path(
        "mip/<str:inep>/cancelar-faturamento/", views.mip_cancelar_faturamento_view,
        name="mip_cancelar_faturamento",
    ),
    path(
        "mip/<str:inep>/lado-ixc/servico/salvar/",
        views.mip_item_ixc_somente_servico_salvar_view,
        name="mip_item_ixc_somente_servico_salvar",
    ),
    path(
        "mip/<str:inep>/complementar/<int:pk>/somar-lado2/",
        views.mip_complementar_somar_lado2_view,
        name="mip_complementar_somar_lado2",
    ),
    path(
        "mip/<str:inep>/complementar/<int:pk>/desfazer-soma-lado2/",
        views.mip_complementar_desfazer_soma_lado2_view,
        name="mip_complementar_desfazer_soma_lado2",
    ),
    path(
        "mip/lado-ixc/<int:item_pk>/excluir/",
        views.mip_item_ixc_delete_view,
        name="mip_item_ixc_delete",
    ),
    path("administrador/relatorio-bdo/", views_bdo.relatorio_bdo_view, name="relatorio_bdo"),
    path(
        "administrador/relatorio-bdo/<int:pk>/mes-referencia/", views_bdo.bdo_mes_referencia_view,
        name="bdo_mes_referencia",
    ),
    path("administrador/relatorio-bdo/<int:pk>/pro-rata/", views_bdo.bdo_pro_rata_view, name="bdo_pro_rata"),
    path("administrador/relatorio-bdo/<int:pk>/tipo/", views_bdo.bdo_tipo_view, name="bdo_tipo"),
    path(
        "administrador/relatorio-eace-mip/",
        views.relatorio_eace_mip_view,
        name="relatorio_eace_mip",
    ),
    path(
        "administrador/relatorio-eace-mip/sincronizar-todas/",
        views.relatorio_eace_mip_sincronizar_todas_view,
        name="relatorio_eace_mip_sincronizar_todas",
    ),
    path(
        "administrador/relatorio-eace-mip/notas-fiscais/",
        views.relatorio_eace_mip_notas_fiscais_upload_view,
        name="relatorio_eace_mip_notas_fiscais_upload",
    ),
    path(
        "administrador/relatorio-eace-mip/notas-fiscais/sincronizar/",
        views.relatorio_eace_mip_notas_fiscais_sincronizar_view,
        name="relatorio_eace_mip_notas_fiscais_sincronizar",
    ),
]
