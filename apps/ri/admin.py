from django.contrib import admin

from .models import (
    CancelamentoEace,
    Documento,
    EmailFinanceiroLog,
    EmailFinanceiroSync,
    EnvioFinanceiro,
    FaturamentoComplementar,
    KitPadrao,
    NfCanceladaFinanceiro,
    PlanilhaEace,
    Ri,
    RiDivergencia,
    RiHistorico,
    RiItemEace,
    RiItemIxc,
    RiItemRelatorioEace,
)


@admin.register(Ri)
class RiAdmin(admin.ModelAdmin):
    list_display = ("id", "escola", "status", "responsavel", "atualizado_em")
    list_filter = ("status",)
    search_fields = ("escola__inep", "escola__nome")


@admin.register(KitPadrao)
class KitPadraoAdmin(admin.ModelAdmin):
    """RN-010: catálogo de valores fixos por kit, cruzado com o Kit
    declarado (1º lado do RI) pela descrição e pelo Lote."""

    list_display = (
        "descricao", "descricao_curta", "aba_planilha_financeiro", "numero_access_points",
        "lote", "unidade", "valor_equipamento", "valor_servico", "valor_total", "atualizado_em",
    )
    # RN-013: campo editável direto na listagem — cadastro em lote da aba
    # da planilha de faturamento para os produtos já importados da LPU.
    list_editable = ("aba_planilha_financeiro",)
    list_filter = ("lote", "unidade")
    search_fields = ("descricao", "descricao_curta")


@admin.register(PlanilhaEace)
class PlanilhaEaceAdmin(admin.ModelAdmin):
    """RN-021/FEAT-059: só leitura por aqui — o upload é feito pela tela
    "Administrador > Planilha EACE" (FEAT-023), que marca a nova como em
    uso e guarda as anteriores como histórico."""

    list_display = ("nome_original", "enviado_por", "enviado_em", "em_uso")
    list_filter = ("em_uso",)
    readonly_fields = ("nome_original", "enviado_por", "enviado_em", "em_uso")

    def has_add_permission(self, request):
        return False


admin.site.register(RiItemEace)
admin.site.register(RiItemIxc)
admin.site.register(RiItemRelatorioEace)
admin.site.register(RiDivergencia)
admin.site.register(Documento)
admin.site.register(EmailFinanceiroLog)
admin.site.register(EmailFinanceiroSync)
admin.site.register(RiHistorico)


@admin.register(NfCanceladaFinanceiro)
class NfCanceladaFinanceiroAdmin(admin.ModelAdmin):
    list_display = ("numero_nf", "inep", "escola", "valor", "cancelada_em", "baixada_em", "baixada_por")
    search_fields = ("numero_nf", "inep", "escola", "chave", "id_financeiro")
    list_filter = ("baixada_em",)


@admin.register(FaturamentoComplementar)
class FaturamentoComplementarAdmin(admin.ModelAdmin):
    list_display = ("ri", "numero", "status", "codigo_rastreio", "enviado_em", "respondido_em")
    search_fields = ("codigo_rastreio", "ri__escola__inep")
    list_filter = ("status",)
    raw_id_fields = ("ri", "historico_envio", "historico_resposta")


@admin.register(EnvioFinanceiro)
class EnvioFinanceiroAdmin(admin.ModelAdmin):
    list_display = ("ri", "assunto", "canal", "criado_em", "coletado_em")
    search_fields = ("assunto", "message_id", "ri__escola__inep")
    list_filter = ("canal",)
    raw_id_fields = ("ri", "faturamento_complementar")


@admin.register(CancelamentoEace)
class CancelamentoEaceAdmin(admin.ModelAdmin):
    list_display = ("ri", "origem", "status_anterior", "criado_por", "criado_em", "confirmado_em")
    list_filter = ("origem",)
    search_fields = ("ri__escola__inep", "motivo")
    raw_id_fields = ("ri",)
