"""FEAT-060: somar o faturamento complementar ao Lado 2 (IXC) pela tela do MIP."""

from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from apps.escolas.models import Escola, EscolaItemRelatorioEaceMip
from apps.ri.models import FaturamentoComplementar, KitPadrao, Ri, RiHistorico, RiItemIxc

User = get_user_model()


class SomarComplementarLado2Tests(TestCase):
    """Cenário do INEP 35285997: RI com KIT 9 + Nobreak, complementar C1
    trocando para o KIT 14, planilha do MIP com KIT 14 + Nobreak."""

    def setUp(self):
        for aps, servico in ((9, "20673.51"), (14, "28281.06")):
            KitPadrao.objects.create(
                descricao=f"Kit Cobertura Wi-Fi - {aps} Access Points (serviços, materiais e equipamentos)",
                descricao_curta=f"Kit Cobertura Wi-Fi - {aps} Access Points",
                numero_access_points=aps, lote=9, unidade="Escola",
                valor_equipamento=Decimal("1000.00"), valor_servico=Decimal(servico),
            )
        KitPadrao.objects.create(
            descricao="Nobreak (serviço, material, equipamento)", descricao_curta="Nobreak",
            lote=9, unidade="Unidade", valor_equipamento=Decimal("1551.93"), valor_servico=Decimal("380.39"),
        )
        self.analista = User.objects.create_user(username="analista-c", password="x", perfil=User.PERFIL_ANALISTA)
        self.visualizador = User.objects.create_user(
            username="visual-c", password="x", perfil=User.PERFIL_VISUALIZADOR,
        )
        self.escola = Escola.objects.create(
            inep="35285997", nome="Escola Complementar", lote=9, status_mip=Escola.AGUARDANDO_VALIDACAO_EACE,
        )
        self.ri = Ri.objects.create(escola=self.escola, status=Ri.FATURAMENTO_RI_CONCLUIDO)
        self.kit = RiItemIxc.objects.create(
            ri=self.ri, descricao_item="Kit Cobertura Wi-Fi - 9 Access Points", quantidade=1,
            valor_unitario=Decimal("0"), eh_kit=True,
        )
        self.nobreak = RiItemIxc.objects.create(
            ri=self.ri, descricao_item="Nobreak", quantidade=1, valor_unitario=Decimal("0"),
        )
        EscolaItemRelatorioEaceMip.objects.create(
            escola=self.escola, descricao_item="Kit Cobertura Wi-Fi - 14 Access Points", quantidade=1,
            valor_servico=Decimal("28281.06"),
        )
        EscolaItemRelatorioEaceMip.objects.create(
            escola=self.escola, descricao_item="Nobreak", quantidade=1, valor_servico=Decimal("380.39"),
        )
        self.complementar = FaturamentoComplementar.objects.create(
            ri=self.ri, numero=1, status=FaturamentoComplementar.RESPONDIDO,
            itens=[{
                "descricao": "Kit Cobertura Wi-Fi - 14 Access Points", "eh_kit": True, "quantidade": 1,
                "valor_unitario": "6181.17",
            }],
        )
        self.url_detalhe = reverse("mip_detail", kwargs={"inep": self.escola.inep})
        self.url_somar = reverse(
            "mip_complementar_somar_lado2", kwargs={"inep": self.escola.inep, "pk": self.complementar.pk},
        )
        self.url_desfazer = reverse(
            "mip_complementar_desfazer_soma_lado2", kwargs={"inep": self.escola.inep, "pk": self.complementar.pk},
        )

    def _complementar_com_produtos(self, produtos):
        self.complementar.itens = [
            {"descricao": d, "eh_kit": False, "quantidade": q, "valor_unitario": "1.00"} for d, q in produtos
        ]
        self.complementar.save()

    def test_tela_mostra_previa_que_bate_com_a_planilha_do_mip(self):
        self.client.force_login(self.analista)
        resp = self.client.get(self.url_detalhe)
        self.assertContains(resp, "Faturamento complementar")
        self.assertContains(resp, "28.661,45")
        self.assertContains(resp, "✔ bate")
        self.assertContains(resp, "Somar ao Lado 2")
        self.assertEqual(self.ri.itens_ixc.get(eh_kit=True).descricao_item, "Kit Cobertura Wi-Fi - 9 Access Points")

    def test_analista_soma_kit_troca_o_kit_e_registra_no_historico(self):
        self.client.force_login(self.analista)
        resp = self.client.post(self.url_somar)
        self.assertRedirects(resp, self.url_detalhe)
        self.kit.refresh_from_db()
        self.assertEqual(self.kit.descricao_item, "Kit Cobertura Wi-Fi - 14 Access Points")
        self.assertEqual(self.ri.itens_ixc.count(), 2)
        self.complementar.refresh_from_db()
        self.assertIsNotNone(self.complementar.somado_lado2_em)
        self.assertEqual(self.complementar.somado_lado2_por, self.analista)
        log = RiHistorico.objects.get(ri=self.ri, campo__startswith="KIT Instalado (Lado IXC, complementar C1")
        self.assertEqual(log.valor_anterior, "Kit Cobertura Wi-Fi - 9 Access Points")
        self.assertEqual(log.valor_novo, "Kit Cobertura Wi-Fi - 14 Access Points")
        self.assertContains(self.client.get(self.url_detalhe), "Somado ao Lado 2 em")

    def test_nao_soma_duas_vezes(self):
        self._complementar_com_produtos([("Nobreak", 1)])
        self.client.force_login(self.analista)
        self.client.post(self.url_somar)
        self.client.post(self.url_somar)
        self.nobreak.refresh_from_db()
        self.assertEqual(self.nobreak.quantidade, 2)

    def test_produto_soma_na_quantidade_ou_entra_como_item_novo(self):
        self._complementar_com_produtos([("Nobreak", 2), ("Rack 7U", 1)])
        self.client.force_login(self.analista)
        self.client.post(self.url_somar)
        self.nobreak.refresh_from_db()
        self.assertEqual(self.nobreak.quantidade, 3)
        rack = self.ri.itens_ixc.get(descricao_item="Rack 7U")
        self.assertEqual((rack.quantidade, rack.eh_kit), (1, False))

    def test_previa_avisa_produto_que_ja_esta_no_lado2(self):
        self._complementar_com_produtos([("Nobreak", 1)])
        self.client.force_login(self.analista)
        resp = self.client.get(self.url_detalhe)
        self.assertContains(resp, "Atenção: Nobreak já está no Lado 2 (1 un.) — vai para 2 un.")
        self.assertContains(resp, "não bate")

    def test_desfazer_volta_o_lado2_ao_que_era(self):
        self.complementar.itens = self.complementar.itens + [
            {"descricao": "Nobreak", "eh_kit": False, "quantidade": 1, "valor_unitario": "1.00"},
            {"descricao": "Rack 7U", "eh_kit": False, "quantidade": 1, "valor_unitario": "1.00"},
        ]
        self.complementar.save()
        self.client.force_login(self.analista)
        self.client.post(self.url_somar)
        self.client.post(self.url_desfazer)
        self.kit.refresh_from_db()
        self.nobreak.refresh_from_db()
        self.assertEqual(self.kit.descricao_item, "Kit Cobertura Wi-Fi - 9 Access Points")
        self.assertEqual(self.nobreak.quantidade, 1)
        self.assertFalse(self.ri.itens_ixc.filter(descricao_item="Rack 7U").exists())
        self.complementar.refresh_from_db()
        self.assertIsNone(self.complementar.somado_lado2_em)
        self.assertEqual(self.complementar.soma_lado2, {})

    def test_desfazer_recusa_se_o_kit_mudou_depois(self):
        self.client.force_login(self.analista)
        self.client.post(self.url_somar)
        RiItemIxc.objects.filter(pk=self.kit.pk).update(descricao_item="Kit Cobertura Wi-Fi - 9 Access Points")
        self.client.post(self.url_desfazer)
        self.complementar.refresh_from_db()
        self.assertIsNotNone(self.complementar.somado_lado2_em)

    def test_visualizador_nao_soma(self):
        self.client.force_login(self.visualizador)
        resp = self.client.post(self.url_somar)
        self.assertIn(resp.status_code, (302, 403))  # o middleware do Visualizador redireciona antes
        self.kit.refresh_from_db()
        self.assertEqual(self.kit.descricao_item, "Kit Cobertura Wi-Fi - 9 Access Points")
        self.assertNotContains(self.client.get(self.url_detalhe), "Somar ao Lado 2")

    def test_bloqueado_fora_de_aguardando_validacao_eace(self):
        self.escola.status_mip = Escola.EM_ANDAMENTO
        self.escola.save()
        self.client.force_login(self.analista)
        self.client.post(self.url_somar)
        self.kit.refresh_from_db()
        self.assertEqual(self.kit.descricao_item, "Kit Cobertura Wi-Fi - 9 Access Points")

    def test_rascunho_nao_soma(self):
        self.complementar.status = FaturamentoComplementar.RASCUNHO
        self.complementar.save()
        self.client.force_login(self.analista)
        self.client.post(self.url_somar)
        self.complementar.refresh_from_db()
        self.assertIsNone(self.complementar.somado_lado2_em)

    def test_ri_concluido_registra_a_entrada_no_mip_no_historico(self):
        escola = Escola.objects.create(inep="22223333", nome="Escola Entra no MIP", lote=9)
        ri = Ri.objects.create(escola=escola, status=Ri.AGUARDANDO_ANEXO_PORTAL_EACE)
        ri.status = Ri.FATURAMENTO_RI_CONCLUIDO
        ri.save()
        log = RiHistorico.objects.get(ri=ri, campo="Status (MIP)")
        self.assertEqual((log.valor_anterior, log.valor_novo), ("Sem status (MIP)", "Aguardando Validação EACE"))
        ri.save()  # salvar de novo não duplica
        self.assertEqual(RiHistorico.objects.filter(ri=ri, campo="Status (MIP)").count(), 1)

    def test_complementar_de_outro_inep_da_404(self):
        outra = Escola.objects.create(inep="11112222", nome="Outra", lote=9)
        self.client.force_login(self.analista)
        resp = self.client.post(reverse(
            "mip_complementar_somar_lado2", kwargs={"inep": outra.inep, "pk": self.complementar.pk},
        ))
        self.assertEqual(resp.status_code, 404)
