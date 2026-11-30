"""API de equipamentos por INEP (`apps.escolas.api_equipamentos`, FEAT-058): Lado 1/2 e status do RI."""

from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from apps.ri.models import KitPadrao, Ri, RiItemEace, RiItemIxc

from .models import Escola, EscolaItemRelatorioEaceMip

TOKEN = "token-equipamentos-teste"
KIT_8AP = "Kit Cobertura Wi-Fi - 8 Access Points"


@override_settings(EQUIPAMENTOS_API_TOKEN=TOKEN)
class EquipamentosApiTests(TestCase):
    def setUp(self):
        KitPadrao.objects.create(descricao=KIT_8AP, lote=9, valor_equipamento="1000.00", valor_servico="250.00")
        self.cabo = KitPadrao.objects.create(
            descricao="Cabo de rede (material e serviço)", lote=9, valor_equipamento="50.00", valor_servico="10.00",
        )
        self.escola = Escola.objects.create(
            inep="10000801", nome="Escola API Equipamentos", lote=9, estado="SP", municipio="Alumínio",
            kit_inicial=KIT_8AP, status_mip=Escola.FATURAMENTO_CONCLUIDO,
        )
        self.ri = Ri.objects.create(escola=self.escola, status=Ri.FATURAMENTO_RI_CONCLUIDO)
        RiItemEace.objects.create(ri=self.ri, descricao_item=KIT_8AP, quantidade=1, valor_unitario="1000.00")
        RiItemIxc.objects.create(ri=self.ri, descricao_item=KIT_8AP, quantidade=1, valor_unitario="0.00", eh_kit=True)
        RiItemIxc.objects.create(ri=self.ri, descricao_item=self.cabo.descricao_curta, quantidade=3,
                                 valor_unitario="0.00", eh_kit=False)
        EscolaItemRelatorioEaceMip.objects.create(escola=self.escola, descricao_item=KIT_8AP, quantidade=1,
                                                  valor_servico="250.00", eh_kit=True)

    def _get(self, url, token=TOKEN, **params):
        headers = {"HTTP_AUTHORIZATION": f"Bearer {token}"} if token else {}
        return self.client.get(url, params, **headers)

    def _detail(self, inep):
        return self._get(reverse("api_equipamentos_inep", kwargs={"inep": inep}))

    def test_detalhe_traz_lado1_lado2_e_o_status_do_ri(self):
        resp = self._detail("10000801")
        self.assertEqual(resp.status_code, 200)
        dados = resp.json()
        self.assertEqual((dados["inep"], dados["escola"], dados["uf"], dados["municipio"], dados["lote"]),
                         ("10000801", "Escola API Equipamentos", "SP", "Alumínio", 9))
        self.assertEqual(dados["ri_id"], self.ri.pk)
        self.assertEqual(dados["status"], {"codigo": "faturamento_ri_concluido", "descricao": "Faturamento RI Concluído"})
        self.assertEqual(dados["lado1"], {
            "itens": [{"descricao": KIT_8AP, "quantidade": 1, "valor_servico": "250.00", "referencia": False}],
            "valor_total": "250.00", "valor_total_incompleto": False,
        })
        self.assertEqual(dados["lado2"]["itens"], [
            {"descricao": KIT_8AP, "quantidade": 1, "valor_servico": "250.00", "eh_kit": True},
            {"descricao": self.cabo.descricao_curta, "quantidade": 3, "valor_servico": "10.00", "eh_kit": False},
        ])
        self.assertEqual(dados["lado2"]["valor_total"], "280.00")
        self.assertNotIn("lado3", dados)  # pedido do usuário (2026-11-30): só Lado 1 e Lado 2

    def test_status_e_do_ri_mais_recente(self):
        Ri.objects.create(escola=self.escola, status=Ri.AGUARDANDO_FINANCEIRO)
        dados = self._detail("10000801").json()
        self.assertEqual(dados["status"]["codigo"], "aguardando_financeiro")
        self.assertEqual(dados["lado2"]["itens"], [])  # RI novo ainda sem itens
        self.assertIsNone(dados["lado2"]["valor_total"])

    def test_escola_sem_ri_usa_referencia_do_kit_declarado_e_status_nulo(self):
        Escola.objects.create(inep="10000802", nome="Escola sem RI", lote=9, kit_inicial=KIT_8AP, status_mip=Escola.FATURAMENTO_CONCLUIDO)
        dados = self._detail("10000802").json()
        self.assertIsNone(dados["status"])
        self.assertIsNone(dados["ri_id"])
        self.assertEqual(dados["lado1"]["itens"],
                         [{"descricao": KIT_8AP, "quantidade": 1, "valor_servico": "250.00", "referencia": True}])
        self.assertEqual(dados["lado2"], {"itens": [], "valor_total": None, "valor_total_incompleto": False})

    def test_item_fora_do_catalogo_nao_inventa_valor(self):
        RiItemIxc.objects.create(ri=self.ri, descricao_item="Produto fora do catálogo", quantidade=1,
                                 valor_unitario="0.00", eh_kit=False)
        lado2 = self._detail("10000801").json()["lado2"]
        self.assertIsNone(lado2["itens"][-1]["valor_servico"])
        self.assertEqual(lado2["valor_total"], "280.00")
        self.assertTrue(lado2["valor_total_incompleto"])

    def test_so_traz_inep_com_mip_concluido(self):
        """Pedido do usuário (2026-11-30): só INEP com o MIP em "Processo Concluído"."""
        for inep, status_mip in [("10000811", None), ("10000812", Escola.AGUARDANDO_VALIDACAO_EACE),
                                 ("10000813", Escola.EM_FATURAMENTO_LOTE), ("10000814", Escola.REPROVADO_MIP)]:
            escola = Escola.objects.create(inep=inep, nome="Fora", status_mip=status_mip)
            Ri.objects.create(escola=escola, status=Ri.FATURAMENTO_RI_CONCLUIDO)
            self.assertEqual(self._detail(inep).status_code, 404)
        dados = self._get(reverse("api_equipamentos_ineps")).json()
        self.assertEqual([e["inep"] for e in dados["ineps"]], ["10000801"])
        self.assertEqual(dados["total"], 1)

    def test_inep_inexistente_404(self):
        self.assertEqual(self._detail("99999999").status_code, 404)

    def test_lista_paginada_e_filtro_por_varios_ineps(self):
        Escola.objects.create(inep="10000803", nome="Outra", status_mip=Escola.FATURAMENTO_CONCLUIDO)
        Escola.objects.create(inep="10000804", nome="Mais uma", status_mip=Escola.FATURAMENTO_CONCLUIDO)
        url = reverse("api_equipamentos_ineps")
        dados = self._get(url, page_size=2).json()
        self.assertEqual((dados["total"], dados["total_paginas"], dados["pagina"]), (3, 2, 1))
        self.assertEqual([e["inep"] for e in dados["ineps"]], ["10000801", "10000803"])
        filtrado = self._get(url, inep="10000804, 10000801").json()
        self.assertEqual([e["inep"] for e in filtrado["ineps"]], ["10000801", "10000804"])
        self.assertEqual(self._get(url, page=9).status_code, 404)
        self.assertEqual(self._get(url, page="abc").status_code, 400)

    def test_lista_sem_n_mais_1(self):
        for numero in range(5):
            escola = Escola.objects.create(inep=f"1100000{numero}", nome="Escola", lote=9, kit_inicial=KIT_8AP,
                                           status_mip=Escola.FATURAMENTO_CONCLUIDO)
            ri = Ri.objects.create(escola=escola, status=Ri.ANDAMENTO)
            RiItemIxc.objects.create(ri=ri, descricao_item=KIT_8AP, quantidade=1, valor_unitario="0", eh_kit=True)
        with CaptureQueriesContext(connection) as poucas:
            self._get(reverse("api_equipamentos_ineps"))
        for numero in range(5, 10):
            Escola.objects.create(inep=f"1100000{numero}", nome="Escola", lote=9, kit_inicial=KIT_8AP, status_mip=Escola.FATURAMENTO_CONCLUIDO)
        with CaptureQueriesContext(connection) as muitas:
            self._get(reverse("api_equipamentos_ineps"))
        self.assertEqual(len(poucas), len(muitas))

    def test_token(self):
        url = reverse("api_equipamentos_ineps")
        self.assertEqual(self._get(url, token=None).status_code, 401)
        self.assertEqual(self._get(url, token="errado").status_code, 401)
        with override_settings(EQUIPAMENTOS_API_TOKEN=""):
            self.assertEqual(self._get(url).status_code, 503)

    def test_token_do_financeiro_nao_vale_aqui(self):
        with override_settings(FINANCEIRO_API_TOKEN="token-financeiro"):
            resp = self._get(reverse("api_equipamentos_ineps"), token="token-financeiro")
        self.assertEqual(resp.status_code, 401)

    def test_so_get(self):
        resp = self.client.post(reverse("api_equipamentos_ineps"), HTTP_AUTHORIZATION=f"Bearer {TOKEN}")
        self.assertEqual(resp.status_code, 405)


class EquipmentReportViewTests(TestCase):
    """Relatório aberto (sem login) em /relatorios/equipamentos/ — mesmos dados da API (pedido do usuário, 2026-11-30)."""

    def setUp(self):
        KitPadrao.objects.create(descricao=KIT_8AP, lote=9, valor_equipamento="1000.00", valor_servico="250.00")
        concluida = Escola.objects.create(inep="10000901", nome="Escola Relatorio Concluida", lote=9,
                                          kit_inicial=KIT_8AP, status_mip=Escola.FATURAMENTO_CONCLUIDO)
        ri = Ri.objects.create(escola=concluida, status=Ri.FATURAMENTO_RI_CONCLUIDO)
        RiItemIxc.objects.create(ri=ri, descricao_item=KIT_8AP, quantidade=1, valor_unitario="0.00", eh_kit=True)
        Escola.objects.create(inep="10000902", nome="Escola Relatorio Em Andamento", status_mip=Escola.EM_ANDAMENTO)
        self.url = reverse("relatorio_equipamentos")

    def _dados(self, resp):
        import json
        texto = resp.content.decode()
        inicio = texto.index('<script id="dados" type="application/json">') + len('<script id="dados" type="application/json">')
        return json.loads(texto[inicio:texto.index("</script>", inicio)])

    def test_abre_sem_login_so_com_mip_concluido_e_sem_lado3(self):
        resp = self.client.get(self.url)
        self.assertEqual(resp.status_code, 200)
        dados = self._dados(resp)
        self.assertEqual([e["inep"] for e in dados], ["10000901"])
        self.assertEqual(dados[0]["lado2"]["valor_total"], "250.00")
        self.assertNotIn("lado3", dados[0])

    def test_abre_para_usuario_sem_acesso_liberado_e_visualizador(self):
        from django.contrib.auth import get_user_model
        User = get_user_model()
        for username, extra in [("rel-bloqueado", {"acesso_liberado": False}),
                                ("rel-visualizador", {"acesso_liberado": True, "perfil": User.PERFIL_VISUALIZADOR})]:
            self.client.force_login(User.objects.create_user(username=username, password="senha-teste-123", **extra))
            self.assertEqual(self.client.get(self.url).status_code, 200, username)

    def test_so_get(self):
        self.assertEqual(self.client.post(self.url).status_code, 405)
