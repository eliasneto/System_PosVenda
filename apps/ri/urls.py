from django.urls import path

from . import api_envio_financeiro, api_nfs_canceladas, views, views_fila_tv, views_nfs_canceladas

urlpatterns = [
    path("inep/", views.grid_inep_view, name="grid_inep"),
    path("fila-rpa-eace/", views.fila_rpa_eace_view, name="fila_rpa_eace"),
    path("fila-rpa-eace/prioridade/", views.fila_rpa_eace_prioridade_view, name="fila_rpa_eace_prioridade"),
    path(
        "fila-rpa-eace/<str:tipo>/<int:pk>/priorizar/", views.fila_rpa_eace_priorizar_view,
        name="fila_rpa_eace_priorizar",
    ),
    path("fila-tv/<str:token>/", views_fila_tv.fila_tv_view, name="fila_tv"),
    path("fila-tv/<str:token>/conteudo/", views_fila_tv.fila_tv_conteudo_view, name="fila_tv_conteudo"),
    path("fila-tv/<str:token>/planilha/", views_fila_tv.fila_tv_planilha_view, name="fila_tv_planilha"),
    path("painel-tecnico/<str:codigo>/", views_fila_tv.painel_tecnico_link_view, name="painel_tecnico_link"),
    path("painel-tecnico/<str:codigo>/conteudo/", views_fila_tv.painel_tecnico_link_conteudo_view,
         name="painel_tecnico_link_conteudo"),
    path("painel-tecnico/<str:codigo>/planilha/", views_fila_tv.painel_tecnico_link_planilha_view,
         name="painel_tecnico_link_planilha"),
    path("administrador/planilha-eace/", views.planilha_eace_view, name="planilha_eace"),
    path(
        "administrador/planilha-eace/sincronizar-todas/",
        views.planilha_eace_sincronizar_todas_view,
        name="planilha_eace_sincronizar_todas",
    ),
    path(
        "administrador/planilha-eace/<int:pk>/download/",
        views.planilha_eace_download_view,
        name="planilha_eace_download",
    ),
    path("administrador/relatorio/", views.relatorio_administrador_view, name="relatorio_administrador"),
    path(
        "administrador/relatorio/faturamento-eace-materiais/",
        views.relatorio_faturamento_eace_materiais_view,
        name="relatorio_faturamento_eace_materiais",
    ),
    path(
        "administrador/relatorio/faturamento-eace-materiais/exportar/",
        views.relatorio_faturamento_eace_materiais_exportar_view,
        name="relatorio_faturamento_eace_materiais_exportar",
    ),
    path(
        "administrador/relatorio/faturamento-eace-materiais/exportar-arquivos/",
        views.relatorio_faturamento_eace_materiais_exportar_arquivos_view,
        name="relatorio_faturamento_eace_materiais_exportar_arquivos",
    ),
    path(
        "administrador/relatorio/faturamento-eace-materiais-novo/",
        views.relatorio_faturamento_eace_materiais_novo_view,
        name="relatorio_faturamento_eace_materiais_novo",
    ),
    path(
        "administrador/relatorio/faturamento-eace-materiais-novo/exportar/",
        views.relatorio_faturamento_eace_materiais_novo_exportar_view,
        name="relatorio_faturamento_eace_materiais_novo_exportar",
    ),
    path(
        "administrador/relatorio/faturamento-eace-materiais-novo/exportar-arquivos/",
        views.relatorio_faturamento_eace_materiais_novo_exportar_arquivos_view,
        name="relatorio_faturamento_eace_materiais_novo_exportar_arquivos",
    ),
    path(
        "administrador/nfs-canceladas-financeiro/",
        views_nfs_canceladas.nfs_canceladas_financeiro_view,
        name="nfs_canceladas_financeiro",
    ),
    path(
        "administrador/nfs-canceladas-financeiro/baixar/",
        views_nfs_canceladas.nfs_canceladas_financeiro_baixar_lote_view,
        name="nfs_canceladas_financeiro_baixar_lote",
    ),
    path(
        "administrador/nfs-canceladas-financeiro/<int:pk>/baixar/",
        views_nfs_canceladas.nf_cancelada_financeiro_baixar_view,
        name="nf_cancelada_financeiro_baixar",
    ),
    # API de entrada do Módulo Financeiro (mesmo prefixo e token de apps/escolas/api_financeiro.py).
    path("api/financeiro/nfs-canceladas/", api_nfs_canceladas.nfs_canceladas_view,
         name="api_financeiro_nfs_canceladas"),
    # Segundo caminho do e-mail com o financeiro (envio_financeiro.py / api_envio_financeiro.py).
    path("api/financeiro/envios/", api_envio_financeiro.envios_pendentes_view,
         name="api_financeiro_envios"),
    path("api/financeiro/envios/confirmar/", api_envio_financeiro.confirmar_envio_view,
         name="api_financeiro_envios_confirmar"),
    path("api/financeiro/respostas/", api_envio_financeiro.resposta_financeiro_view,
         name="api_financeiro_respostas"),
    # Processo cancelado pela EACE (cancelamento_eace.py): o financeiro marca os e-mails dele.
    path("api/financeiro/cancelamentos/", api_envio_financeiro.cancelamentos_pendentes_view,
         name="api_financeiro_cancelamentos"),
    path("api/financeiro/cancelamentos/confirmar/", api_envio_financeiro.confirmar_cancelamento_view,
         name="api_financeiro_cancelamentos_confirmar"),
    path("inep/<str:inep>/", views.ri_detail_view, name="ri_detail"),
    path("inep/<str:inep>/iniciar/", views.ri_iniciar_view, name="ri_iniciar"),
    path("ri/<int:pk>/status/", views.ri_status_update_view, name="ri_status_update"),
    path(
        "ri/<int:pk>/responsavel/",
        views.ri_responsavel_update_view,
        name="ri_responsavel_update",
    ),
    path(
        "ri/<int:pk>/financeiro/enviar/",
        views.ri_enviar_email_financeiro_view,
        name="ri_enviar_email_financeiro",
    ),
    path(
        "ri/<int:pk>/financeiro/planilha/",
        views.ri_baixar_planilha_financeiro_view,
        name="ri_baixar_planilha_financeiro",
    ),
    # Processo cancelado pela EACE (cancelamento_eace.py).
    path("ri/<int:pk>/cancelar-eace/", views.ri_cancelar_eace_view, name="ri_cancelar_eace"),
    # Faturamento complementar (v1.6.0): baixar a planilha / enviar ao financeiro.
    path(
        "ri/<int:pk>/faturamento-complementar/",
        views.ri_faturamento_complementar_view,
        name="ri_faturamento_complementar",
    ),
    path(
        "ri/itens/ixc/<int:item_pk>/editar/",
        views.ri_item_ixc_update_view,
        name="ri_item_ixc_update",
    ),
    path(
        "ri/itens/ixc/<int:item_pk>/excluir/",
        views.ri_item_ixc_delete_view,
        name="ri_item_ixc_delete",
    ),
    path(
        "ri/itens/relatorio-eace/<int:item_pk>/editar/",
        views.ri_item_relatorio_eace_update_view,
        name="ri_item_relatorio_eace_update",
    ),
    path(
        "ri/itens/relatorio-eace/<int:item_pk>/excluir/",
        views.ri_item_relatorio_eace_delete_view,
        name="ri_item_relatorio_eace_delete",
    ),
    path(
        "ri/logs-rpa-eace/<int:pk>/disparar/",
        views.ri_log_rpa_eace_disparar_view,
        name="ri_log_rpa_eace_disparar",
    ),
    path(
        "ri/logs-rpa-eace/<int:pk>/marcar-manual/",
        views.ri_log_rpa_eace_marcar_manual_view,
        name="ri_log_rpa_eace_marcar_manual",
    ),
    path(
        "ri/logs-rpa-eace/<int:pk>/cancelar/",
        views.ri_log_rpa_eace_cancelar_view,
        name="ri_log_rpa_eace_cancelar",
    ),
    path(
        "ri/<int:pk>/logs-rpa-eace/criar-manual/",
        views.ri_log_rpa_eace_criar_manual_view,
        name="ri_log_rpa_eace_criar_manual",
    ),
    path(
        "inep/<str:inep>/logs-rpa-eace/status/",
        views.ri_logs_rpa_eace_status_view,
        name="ri_logs_rpa_eace_status",
    ),
    path(
        "ri/logs-rpa-eace/<int:pk>/status/",
        views.ri_log_rpa_eace_card_status_view,
        name="ri_log_rpa_eace_card_status",
    ),
    path(
        "ri/<int:pk>/pendencias-portal-eace/consultar/",
        views.ri_consultar_pendencias_eace_view,
        name="ri_consultar_pendencias_eace",
    ),
    path(
        "ri/<int:pk>/notas-fiscais/validar/",
        views.ri_validar_notas_fiscais_view,
        name="ri_validar_notas_fiscais",
    ),
]
