"""FEAT-060 (pedido do usuário, 2026-12-11): somar o faturamento
complementar ao Lado 2 (IXC) pela tela do MIP.

O complementar é faturado à parte e não mexe no Lado 2 (v1.6.0), mas a
planilha do MIP vem com o valor cheio (KIT final + produtos a mais). Por
INEP, o usuário soma o complementar ao Lado 2 para os lados baterem:

- KIT do complementar troca o KIT do Lado 2 (o complementar traz o KIT
  final, cobrando só a diferença de equipamento);
- produto do complementar soma à quantidade do mesmo produto no Lado 2
  (ou entra como item novo).

Manual de propósito: em alguns INEPs o item já foi lançado no Lado 2 antes
do complementar, e somar de novo dobraria a quantidade. A tela mostra o
total que o Lado 2 vai ficar ao lado do total da planilha do MIP antes de
confirmar. Fica registrado no complementar (para não somar duas vezes e
para desfazer) e no histórico do RI.
"""

from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from apps.auditoria.models import Auditoria
from apps.auditoria.services import registrar as auditar
from apps.ri.models import FaturamentoComplementar, Ri, RiHistorico, RiItemIxc
from apps.ri.services import sincronizar_divergencia_kit_relatorio

from .models import Escola
from .services import _valor_servico, _valor_total_itens

STATUS_QUE_PODEM_SOMAR = (FaturamentoComplementar.ENVIADO, FaturamentoComplementar.RESPONDIDO)


class SomaComplementarError(Exception):
    """Mensagem pronta para o usuário."""


def pode_somar_lado2(usuario):
    """Todos os perfis (pedido do usuário, 2026-12-11), menos o Visualizador,
    que é só leitura no sistema inteiro (RN-093)."""
    return usuario.is_authenticated and not usuario.is_visualizador


def _itens_do_complementar(complementar):
    """KIT (o último, se vier mais de um) e produtos somados por descrição."""
    kit = ""
    produtos = {}
    for item in complementar.itens:
        descricao = (item.get("descricao") or "").strip()
        quantidade = int(item.get("quantidade") or 0)
        if not descricao or quantidade < 1:
            continue
        if item.get("eh_kit"):
            kit = descricao
        else:
            produtos[descricao] = produtos.get(descricao, 0) + quantidade
    return kit, produtos


def _lado2_atual(ri):
    """[{descricao, quantidade, eh_kit}] do Lado 2, na ordem de lançamento."""
    return [
        {"descricao": item.descricao_item, "quantidade": item.quantidade, "eh_kit": item.eh_kit}
        for item in ri.itens_ixc.order_by("id")
    ]


def _lado2_somado(lado2, kit, produtos):
    """Como o Lado 2 fica depois da soma (sem gravar)."""
    resultado = [dict(item) for item in lado2]
    if kit:
        kits = [item for item in resultado if item["eh_kit"]]
        if kits:
            kits[0]["descricao"] = kit
        else:
            resultado.insert(0, {"descricao": kit, "quantidade": 1, "eh_kit": True})
    for descricao, quantidade in produtos.items():
        existente = next((i for i in resultado if not i["eh_kit"] and i["descricao"] == descricao), None)
        if existente:
            existente["quantidade"] += quantidade
        else:
            resultado.append({"descricao": descricao, "quantidade": quantidade, "eh_kit": False})
    return resultado


def _total_servico(itens, lote, catalogo):
    total, incompleto = _valor_total_itens([
        {"quantidade": i["quantidade"], "valor_servico": _valor_servico(i["descricao"], i["eh_kit"], lote, catalogo)}
        for i in itens
    ])
    return None if incompleto else total


def motivo_bloqueio(escola, ri, complementar):
    """Texto do motivo quando o complementar não pode ser somado agora; vazio quando pode."""
    if complementar.somado_lado2_em:
        return "Este complementar já foi somado ao Lado 2."
    if complementar.status not in STATUS_QUE_PODEM_SOMAR:
        return "Complementar em rascunho: envie ao financeiro antes de somar."
    if escola.status_mip != Escola.AGUARDANDO_VALIDACAO_EACE:
        return 'Só é possível somar com o Status (MIP) em "Aguardando Validação EACE".'
    if ri is None or complementar.ri_id != ri.pk:
        return "O complementar não é do RI atual deste INEP."
    return ""


def complementares_do_mip(escola, ri, lote, catalogo, valor_total_lado3):
    """Dados do bloco "Faturamento complementar" do Lado 2 na tela do MIP.

    Para cada complementar não somado, a prévia: total do Lado 2 depois da
    soma, se bate com a planilha do MIP e os produtos que já estão no Lado
    2 (aviso de que a quantidade vai aumentar)."""
    if ri is None:
        return []
    lado2 = _lado2_atual(ri)
    total_atual = _total_servico(lado2, lote, catalogo)
    resultado = []
    for complementar in ri.faturamentos_complementares.select_related("somado_lado2_por").order_by("numero"):
        kit, produtos = _itens_do_complementar(complementar)
        dados = {
            "complementar": complementar,
            "kit": kit,
            "produtos": produtos,
            "bloqueio": motivo_bloqueio(escola, ri, complementar),
        }
        if not complementar.somado_lado2_em:
            depois = _lado2_somado(lado2, kit, produtos)
            total_depois = _total_servico(depois, lote, catalogo)
            dados.update({
                "total_atual": total_atual,
                "total_depois": total_depois,
                "bate_com_lado3": total_depois is not None and total_depois == valor_total_lado3,
                "produtos_ja_no_lado2": [
                    {"descricao": d, "atual": a["quantidade"], "depois": a["quantidade"] + q}
                    for d, q in produtos.items()
                    for a in lado2
                    if not a["eh_kit"] and a["descricao"] == d
                ],
            })
        resultado.append(dados)
    return resultado


def _log(ri, usuario, campo, anterior, novo):
    RiHistorico.objects.create(
        ri=ri, tipo=RiHistorico.LOG_CAMPO, autor=usuario, campo=campo,
        valor_anterior=anterior, valor_novo=novo,
    )
    auditar(
        usuario, Auditoria.ALTERACAO_CAMPO, entidade="Ri", entidade_id=ri.pk,
        campo=campo, valor_anterior=anterior, valor_novo=novo,
    )


def _ri_atual(escola):
    return Ri.objects.filter(escola=escola).order_by("-criado_em").first()


def somar_ao_lado2(complementar, usuario):
    """Grava a soma do complementar no Lado 2. Levanta `SomaComplementarError`."""
    with transaction.atomic():
        complementar = FaturamentoComplementar.objects.select_for_update().select_related("ri__escola").get(
            pk=complementar.pk
        )
        ri = complementar.ri
        escola = ri.escola
        bloqueio = motivo_bloqueio(escola, _ri_atual(escola), complementar)
        if bloqueio:
            raise SomaComplementarError(bloqueio)
        kit, produtos = _itens_do_complementar(complementar)
        if not kit and not produtos:
            raise SomaComplementarError("O complementar não tem itens para somar.")
        rotulo = f"complementar {complementar.rotulo}"

        kit_anterior = ""
        if kit:
            item_kit = ri.itens_ixc.filter(eh_kit=True).order_by("id").first()
            if item_kit:
                kit_anterior = item_kit.descricao_item
                if kit_anterior != kit:
                    item_kit.descricao_item = kit
                    item_kit.save(update_fields=["descricao_item"])
            else:
                RiItemIxc.objects.create(ri=ri, descricao_item=kit, quantidade=1, valor_unitario=Decimal("0"), eh_kit=True)
            _log(ri, usuario, f"KIT Instalado (Lado IXC, {rotulo} somado via MIP)", kit_anterior, kit)

        for descricao, quantidade in produtos.items():
            item = ri.itens_ixc.filter(eh_kit=False, descricao_item=descricao).order_by("id").first()
            if item:
                anterior = item.quantidade
                item.quantidade = anterior + quantidade
                item.save(update_fields=["quantidade"])
            else:
                anterior = 0
                item = RiItemIxc.objects.create(ri=ri, descricao_item=descricao, quantidade=quantidade, valor_unitario=Decimal("0"))
            _log(
                ri, usuario, f"Produto (Lado IXC, {rotulo} somado via MIP)",
                f"{descricao} — {anterior} un." if anterior else "", f"{descricao} — {item.quantidade} un.",
            )

        complementar.somado_lado2_em = timezone.now()
        complementar.somado_lado2_por = usuario
        complementar.soma_lado2 = {
            "kit_anterior": kit_anterior,
            "kit_novo": kit,
            "produtos": [{"descricao": d, "quantidade": q} for d, q in produtos.items()],
        }
        complementar.save(update_fields=["somado_lado2_em", "somado_lado2_por", "soma_lado2"])
        sincronizar_divergencia_kit_relatorio(ri)
    return complementar


def desfazer_soma_lado2(complementar, usuario):
    """Volta o Lado 2 ao que era antes da soma. Recusa se o Lado 2 mudou
    depois de um jeito que não dá para desfazer com segurança."""
    with transaction.atomic():
        complementar = FaturamentoComplementar.objects.select_for_update().select_related("ri__escola").get(
            pk=complementar.pk
        )
        ri = complementar.ri
        escola = ri.escola
        if not complementar.somado_lado2_em:
            raise SomaComplementarError("Este complementar não foi somado ao Lado 2.")
        if escola.status_mip != Escola.AGUARDANDO_VALIDACAO_EACE:
            raise SomaComplementarError('Só é possível desfazer com o Status (MIP) em "Aguardando Validação EACE".')
        soma = complementar.soma_lado2 or {}
        rotulo = f"complementar {complementar.rotulo}"

        kit_novo = soma.get("kit_novo") or ""
        item_kit = None
        if kit_novo:
            item_kit = ri.itens_ixc.filter(eh_kit=True).order_by("id").first()
            if item_kit is None or item_kit.descricao_item != kit_novo:
                raise SomaComplementarError("O KIT do Lado 2 mudou depois da soma — ajuste pelo RI.")
        produtos = []
        for produto in soma.get("produtos") or []:
            item = ri.itens_ixc.filter(eh_kit=False, descricao_item=produto["descricao"]).order_by("id").first()
            if item is None or item.quantidade < produto["quantidade"]:
                raise SomaComplementarError(f"{produto['descricao']} mudou no Lado 2 depois da soma — ajuste pelo RI.")
            produtos.append((item, produto["quantidade"]))

        if item_kit is not None:
            kit_anterior = soma.get("kit_anterior") or ""
            if kit_anterior:
                item_kit.descricao_item = kit_anterior
                item_kit.save(update_fields=["descricao_item"])
            else:
                item_kit.delete()
            _log(ri, usuario, f"KIT Instalado (Lado IXC, {rotulo} desfeito via MIP)", kit_novo, kit_anterior or "Excluído")
        for item, quantidade in produtos:
            anterior = item.quantidade
            resumo_anterior = f"{item.descricao_item} — {anterior} un."
            if anterior == quantidade:
                item.delete()
                resumo_novo = "Excluído"
            else:
                item.quantidade = anterior - quantidade
                item.save(update_fields=["quantidade"])
                resumo_novo = f"{item.descricao_item} — {item.quantidade} un."
            _log(ri, usuario, f"Produto (Lado IXC, {rotulo} desfeito via MIP)", resumo_anterior, resumo_novo)

        complementar.somado_lado2_em = None
        complementar.somado_lado2_por = None
        complementar.soma_lado2 = {}
        complementar.save(update_fields=["somado_lado2_em", "somado_lado2_por", "soma_lado2"])
        sincronizar_divergencia_kit_relatorio(ri)
    return complementar
