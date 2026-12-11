"""FEAT-061: prioridade na fila do RPA EACE - fila inteira (RI ou MIP) e
processo individual (vale mais que a fila). O portal nunca é chamado."""

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from apps.core.models import TravaFilaRpaEace
from apps.escolas.models import LogRpaEaceMip
from apps.ri.fila_rpa_eace import MIP, RI, posicoes_na_fila, reservar_proximo_envio
from apps.ri.models import LogRpaEace, RiHistorico
from apps.ri.tests_robos_rpa_eace import BaseRobos

User = get_user_model()


def _fila(valor):
    configuracao = TravaFilaRpaEace.configuracao()
    configuracao.fila_prioritaria = valor
    configuracao.save()


class OrdemDaFilaTests(BaseRobos):
    """Cenário do pedido: 4 RIs na fila, chega o MIP."""

    def setUp(self):
        super().setUp()
        self.ris = [self._log_ri(f"2200000{i}") for i in range(1, 5)]
        self.mip = self._log_mip(["22000009"])

    def test_sem_prioridade_segue_a_ordem_de_chegada(self):
        self.assertEqual(reservar_proximo_envio(None), (RI, self.ris[0].pk))

    def test_fila_mip_prioritaria_passa_na_frente_dos_ris(self):
        _fila(TravaFilaRpaEace.FILA_MIP)
        self.assertEqual(reservar_proximo_envio(None), (MIP, self.mip.pk))
        # sem MIP na fila, os RIs seguem na ordem de chegada
        self.assertEqual(reservar_proximo_envio(None), (RI, self.ris[0].pk))

    def test_processo_prioritario_vale_mais_que_a_fila_prioritaria(self):
        _fila(TravaFilaRpaEace.FILA_MIP)
        LogRpaEace.objects.filter(pk=self.ris[3].pk).update(prioritario=True)
        self.assertEqual(reservar_proximo_envio(None), (RI, self.ris[3].pk))
        # terminado o urgente, o MIP assume de novo
        self.assertEqual(reservar_proximo_envio(None), (MIP, self.mip.pk))
        self.assertEqual(reservar_proximo_envio(None), (RI, self.ris[0].pk))

    def test_varios_prioritarios_seguem_a_ordem_de_chegada_entre_si(self):
        LogRpaEace.objects.filter(pk__in=[self.ris[2].pk, self.ris[3].pk]).update(prioritario=True)
        self.assertEqual(reservar_proximo_envio(None), (RI, self.ris[2].pk))
        self.assertEqual(reservar_proximo_envio(None), (RI, self.ris[3].pk))

    def test_prioritario_com_inep_ocupado_espera_e_o_robo_pega_o_proximo(self):
        outro = self._log_ri("22000001")  # 2ª NF do INEP do ris[0]
        LogRpaEace.objects.filter(pk=outro.pk).update(prioritario=True)
        LogRpaEace.objects.filter(pk=self.ris[0].pk).update(resultado=LogRpaEace.PROCESSANDO)
        self.assertEqual(reservar_proximo_envio(None), (RI, self.ris[1].pk))

    def test_posicoes_seguem_a_ordem_dos_robos(self):
        _fila(TravaFilaRpaEace.FILA_MIP)
        LogRpaEace.objects.filter(pk=self.ris[3].pk).update(prioritario=True)
        posicoes = posicoes_na_fila()
        self.assertEqual(posicoes[(RI, self.ris[3].pk)], 1)
        self.assertEqual(posicoes[(MIP, self.mip.pk)], 2)
        self.assertEqual(posicoes[(RI, self.ris[0].pk)], 3)


class TelaPrioridadeTests(BaseRobos):

    def setUp(self):
        super().setUp()
        self.admin = User.objects.create_user(username="adm-fila", password="x", perfil=User.PERFIL_ADMINISTRADOR)
        self.analista = User.objects.create_user(username="ana-fila", password="x", perfil=User.PERFIL_ANALISTA)
        self.log = self._log_ri("33000001")
        self.mip = self._log_mip(["33000002"])

    def test_administrador_define_a_fila_prioritaria(self):
        self.client.force_login(self.admin)
        self.client.post(reverse("fila_rpa_eace_prioridade"), {"fila_prioritaria": "MIP"})
        configuracao = TravaFilaRpaEace.configuracao()
        self.assertEqual((configuracao.fila_prioritaria, configuracao.fila_prioritaria_por), ("MIP", self.admin))
        self.client.post(reverse("fila_rpa_eace_prioridade"), {"fila_prioritaria": ""})
        self.assertEqual(TravaFilaRpaEace.configuracao().fila_prioritaria, "")

    def test_fila_invalida_nao_muda_nada(self):
        self.client.force_login(self.admin)
        self.client.post(reverse("fila_rpa_eace_prioridade"), {"fila_prioritaria": "BDO"})
        self.assertEqual(TravaFilaRpaEace.configuracao().fila_prioritaria, "")

    def test_administrador_prioriza_e_tira_prioridade_do_ri_com_historico(self):
        self.client.force_login(self.admin)
        url = reverse("fila_rpa_eace_priorizar", kwargs={"tipo": RI, "pk": self.log.pk})
        self.client.post(url, {"prioritario": "1"})
        self.log.refresh_from_db()
        self.assertTrue(self.log.prioritario)
        self.assertEqual(self.log.priorizado_por, self.admin)
        self.assertTrue(RiHistorico.objects.filter(ri=self.log.ri, valor_novo="Prioridade na fila").exists())
        self.client.post(url, {"prioritario": "0"})
        self.log.refresh_from_db()
        self.assertFalse(self.log.prioritario)

    def test_administrador_prioriza_mip(self):
        self.client.force_login(self.admin)
        self.client.post(reverse("fila_rpa_eace_priorizar", kwargs={"tipo": MIP, "pk": self.mip.pk}), {"prioritario": "1"})
        self.mip.refresh_from_db()
        self.assertTrue(self.mip.prioritario)

    def test_so_processo_na_fila_pode_ser_priorizado(self):
        LogRpaEace.objects.filter(pk=self.log.pk).update(resultado=LogRpaEace.PROCESSANDO)
        self.client.force_login(self.admin)
        self.client.post(reverse("fila_rpa_eace_priorizar", kwargs={"tipo": RI, "pk": self.log.pk}), {"prioritario": "1"})
        self.log.refresh_from_db()
        self.assertFalse(self.log.prioritario)

    def test_analista_nao_altera_prioridade(self):
        self.client.force_login(self.analista)
        resp = self.client.post(reverse("fila_rpa_eace_prioridade"), {"fila_prioritaria": "MIP"})
        self.assertEqual(resp.status_code, 403)
        resp = self.client.post(
            reverse("fila_rpa_eace_priorizar", kwargs={"tipo": RI, "pk": self.log.pk}), {"prioritario": "1"},
        )
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(TravaFilaRpaEace.configuracao().fila_prioritaria, "")
        self.assertFalse(LogRpaEaceMip.objects.filter(prioritario=True).exists())

    def test_tipo_invalido_da_404(self):
        self.client.force_login(self.admin)
        resp = self.client.post(reverse("fila_rpa_eace_priorizar", kwargs={"tipo": "BDO", "pk": 1}))
        self.assertEqual(resp.status_code, 404)

    def test_tela_mostra_prioridade_e_botoes_so_para_administrador(self):
        LogRpaEace.objects.filter(pk=self.log.pk).update(prioritario=True)
        self.client.force_login(self.admin)
        resp = self.client.get(reverse("fila_rpa_eace"))
        self.assertContains(resp, "Prioridade da fila")
        self.assertContains(resp, "★ Prioritário")
        self.assertContains(resp, "Tirar prioridade")
        self.assertContains(resp, "★ Priorizar")  # o MIP ainda sem prioridade
        self.assertContains(resp, "Próxima a ser processada")
        self.client.force_login(self.analista)
        resp = self.client.get(reverse("fila_rpa_eace"))
        self.assertNotContains(resp, "★ Priorizar")
        self.assertNotContains(resp, 'name="fila_prioritaria"')
