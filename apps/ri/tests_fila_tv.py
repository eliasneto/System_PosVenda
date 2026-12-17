"""Painel da fila do RPA EACE para TV (`apps.ri.views_fila_tv`) e
atualização automática da tela "Projeto > Fila"."""

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.core.models import RoboRpaEace, User
from apps.escolas.models import Escola
from apps.ri.models import LogRpaEace, Ri

TOKEN = "codigo-de-teste-da-tv"


@override_settings(FILA_TV_TOKEN=TOKEN)
class FilaTvTests(TestCase):

    def setUp(self):
        self.robo = RoboRpaEace.objects.create(nome="Robô 1", usuario="r@t", senha="x")
        escola = Escola.objects.create(inep="11000001", nome="ESCOLA PROCESSANDO")
        ri = Ri.objects.create(escola=escola)
        LogRpaEace.objects.create(ri=ri, resultado=LogRpaEace.PROCESSANDO, robo=self.robo,
                                  etapa_atual="Anexando o PDF e o XML", progresso_pct=81)
        LogRpaEace.objects.create(ri=ri, resultado=LogRpaEace.NA_FILA, enfileirado_em=timezone.now())
        LogRpaEace.objects.create(ri=ri, resultado=LogRpaEace.SUCESSO, executado_em=timezone.now())

    def test_abre_sem_login_e_mostra_o_que_esta_rodando(self):
        resp = self.client.get(reverse("fila_tv", args=[TOKEN]))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "11000001")
        self.assertContains(resp, "Robô 1")
        self.assertContains(resp, "81% — Anexando o PDF e o XML")
        self.assertContains(resp, "trabalhando")
        self.assertEqual(resp.context["total_na_fila"], 1)
        self.assertEqual(resp.context["sucesso_hoje"], 1)

    def test_conteudo_parcial_para_a_atualizacao_de_10_s(self):
        resp = self.client.get(reverse("fila_tv_conteudo", args=[TOKEN]))
        self.assertEqual(resp.status_code, 200)
        self.assertNotContains(resp, "<html")
        self.assertContains(resp, "hora-servidor")
        self.assertIn("no-cache", resp["Cache-Control"])

    def test_ultimas_execucoes_mostram_data_e_hora(self):
        """Pedido do usuário (2026-12-16): data + hora (d/m H:i), igual à TV do financeiro."""
        from django.utils.formats import date_format

        log = LogRpaEace.objects.filter(resultado=LogRpaEace.SUCESSO).get()
        esperado = date_format(timezone.localtime(log.executado_em), "d/m H:i")
        resp = self.client.get(reverse("fila_tv_conteudo", args=[TOKEN]))
        self.assertContains(resp, f"<td>{esperado}</td>")

    def test_codigo_errado_404(self):
        self.assertEqual(self.client.get(reverse("fila_tv", args=["errado"])).status_code, 404)
        self.assertEqual(self.client.get(reverse("fila_tv_conteudo", args=["errado"])).status_code, 404)

    @override_settings(FILA_TV_TOKEN="")
    def test_sem_codigo_configurado_painel_desligado(self):
        self.assertEqual(self.client.get(reverse("fila_tv", args=[TOKEN])).status_code, 404)

    def test_usuario_visualizador_logado_tambem_abre(self):
        user = User.objects.create_user(username="tv", password="senha-teste-123")
        user.acesso_liberado = False
        user.save()
        self.client.force_login(user)
        self.assertEqual(self.client.get(reverse("fila_tv", args=[TOKEN])).status_code, 200)

    def _estado(self):
        from apps.core.models import EstadoRobosRpaEace

        return EstadoRobosRpaEace.objects.create(
            pk=1, capacidade_maquina=3, limite_atual=5, robos_rodando=1, recursos="6 núcleos · 12 GB de memória",
            freio_motivo="memória disponível baixa (1947 MB)", atualizado_em=timezone.now(),
            freio_aviso_ate=timezone.now() + timezone.timedelta(seconds=60),
            robos_uso={str(self.robo.pk): {"memoria_pct": 8.5, "cpu_pct": 15.2, "memoria_mb": 1044}},
        )

    def test_link_do_usuario_sem_informacao_tecnica(self):
        # Pedido do usuário (2026-11-16): só o que o usuário precisa ver
        self._estado()
        pagina = self.client.get(reverse("fila_tv", args=[TOKEN])).content.decode()
        for tecnico in ("Servidor:", "Memória", "Processador", "a máquina aguenta", "A máquina aguenta",
                        "Freio de segurança", "mem 8"):
            self.assertNotIn(tecnico, pagina)
        self.assertNotIn("Servidor:", self.client.get(reverse("fila_tv_conteudo", args=[TOKEN])).content.decode())

    def test_painel_tecnico_no_admin_com_uso_de_cada_robo(self):
        self._estado()
        url = reverse("admin:core_roborpaeace_painel_tecnico")
        self.assertEqual(self.client.get(url).status_code, 302)  # sem login: tela de login do admin
        comum = User.objects.create_user(username="comum", password="senha-teste-123", acesso_liberado=True)
        self.client.force_login(comum)
        self.assertEqual(self.client.get(url).status_code, 302)  # não é da equipe do admin
        admin = User.objects.create_superuser(username="adm", password="senha-teste-123", email="adm@t.local")
        self.client.force_login(admin)
        pagina = self.client.get(url).content.decode()
        self.assertIn("técnico", pagina)
        self.assertIn("A máquina aguenta <b>3</b>", pagina)
        self.assertIn("Robô 1 · trabalhando", pagina)
        self.assertRegex(pagina, r"mem 8[.,]5% · cpu 15[.,]2%")
        self.assertIn('style="width: 8.5%"', pagina)
        self.assertIn("Freio de segurança", pagina)
        self.assertIn(reverse("admin:core_roborpaeace_painel_tecnico_conteudo").replace("-", "\\u002D"), pagina)
        conteudo = self.client.get(reverse("admin:core_roborpaeace_painel_tecnico_conteudo"))
        self.assertContains(conteudo, "Em execução agora")
        self.assertNotContains(conteudo, "<html")
        planilha = self.client.get(reverse("admin:core_roborpaeace_painel_tecnico_planilha"), {"tipo": "RI"})
        self.assertIn("attachment", planilha["Content-Disposition"])
        lista = self.client.get(reverse("admin:core_roborpaeace_changelist"))
        self.assertContains(lista, "abrir o painel técnico")

    def test_processador_do_painel_vem_do_supervisor(self):
        # Correção 2026-11-17: mesma janela do uso dos robôs; supervisor parado -> a tela mede por conta própria
        from unittest.mock import patch

        from apps.ri.views_fila_tv import contexto_fila_tv

        estado = self._estado()
        estado.cpu_servidor_pct = 42
        estado.save()
        with patch("apps.ri.views_fila_tv.uso_cpu_pct", return_value=7) as medir_aqui, \
                patch("apps.ri.views_fila_tv._ler_meminfo", return_value={"MemTotal": 8 << 20, "MemAvailable": 4 << 20}):
            self.assertEqual(contexto_fila_tv(tecnico=True)["servidor"]["cpu_pct"], 42)
            medir_aqui.assert_not_called()
            estado.atualizado_em = timezone.now() - timezone.timedelta(minutes=2)
            estado.save()
            self.assertEqual(contexto_fila_tv(tecnico=True)["servidor"]["cpu_pct"], 7)

    def test_link_do_painel_tecnico_criado_no_admin_para_entregar(self):
        from apps.core.models import LinkPainelTecnico

        self._estado()
        admin = User.objects.create_superuser(username="adm2", password="senha-teste-123", email="adm2@t.local")
        self.client.force_login(admin)
        self.client.post(reverse("admin:core_linkpaineltecnico_add"), {"nome": "Equipe de infra", "ativo": "on"})
        link = LinkPainelTecnico.objects.get()
        self.assertGreaterEqual(len(link.codigo), 30)
        url = reverse("painel_tecnico_link", args=[link.codigo])
        lista = self.client.get(reverse("admin:core_linkpaineltecnico_changelist"))
        # href relativo: o navegador completa com o endereço e a porta certos (o servidor não sabe a porta :8000)
        self.assertContains(lista, f'class="link-painel-tecnico" href="{url}"')
        self.assertContains(lista, "Copiar link")
        self.assertContains(lista, "core/link_painel_tecnico.js")
        self.assertNotContains(lista, "http://testserver/painel-tecnico/")
        self.client.logout()
        # quem recebe abre sem login
        pagina = self.client.get(url)
        self.assertContains(pagina, "Memória em uso")
        self.assertRegex(pagina.content.decode(), r"mem 8[.,]5% · cpu 15[.,]2%")
        self.assertContains(self.client.get(reverse("painel_tecnico_link_conteudo", args=[link.codigo])), "Servidor:")
        planilha = self.client.get(reverse("painel_tecnico_link_planilha", args=[link.codigo]))
        self.assertIn("attachment", planilha["Content-Disposition"])
        # desativado ou código errado: 404
        self.assertEqual(self.client.get(reverse("painel_tecnico_link", args=["errado"])).status_code, 404)
        link.ativo = False
        link.save()
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.get(reverse("painel_tecnico_link_conteudo", args=[link.codigo])).status_code, 404)

    def test_tela_fila_atualiza_sozinha_e_mostra_o_botao_da_tv(self):
        user = User.objects.create_user(username="analista", password="senha-teste-123", acesso_liberado=True)
        self.client.force_login(user)
        resp = self.client.get(reverse("fila_rpa_eace"), {"status": "andamento"})
        self.assertContains(resp, 'id="fila-conteudo"')
        self.assertContains(resp, 'hx-trigger="every 10s"')
        self.assertContains(resp, 'hx-select-oob="#fila-totais"')
        self.assertContains(resp, reverse("fila_tv", args=[TOKEN]))


@override_settings(FILA_TV_TOKEN=TOKEN)
class FilaTvContagemTests(TestCase):

    def test_reprocessando_agora_nao_conta_como_falha_e_atencao_nao_e_erro(self):
        from apps.ri.views_fila_tv import contexto_fila_tv

        ri = Ri.objects.create(escola=Escola.objects.create(inep="11000002", nome="E"))
        agora = timezone.now()
        LogRpaEace.objects.create(ri=ri, resultado=LogRpaEace.SUCESSO, executado_em=agora)
        LogRpaEace.objects.create(ri=ri, resultado=LogRpaEace.PROCESSANDO, executado_em=agora, motivo_erro="enviar_notas")
        LogRpaEace.objects.create(ri=ri, resultado=LogRpaEace.ATENCAO, executado_em=agora,
                                  motivo_erro="documento_ja_enviado")
        ctx = contexto_fila_tv()
        self.assertEqual(ctx["falha_hora"], 0)
        self.assertEqual(ctx["sucesso_hora"], 2)
        self.assertEqual(ctx["erro_hoje"], 0)
        self.assertEqual(ctx["atencao_hoje"], 1)

    def test_erro_do_mip_reenviado_sai_do_com_erro_hoje(self):
        # 2026-12-11: o reenvio do LOTE cria outro envio; o erro antigo (LOTE-0560/0561) ficava contado até meia-noite
        from apps.escolas.models import LogRpaEaceMip, Lote
        from apps.ri.views_fila_tv import contexto_fila_tv

        agora = timezone.now()
        lote = Lote.objects.create(estado="MT", municipio="Rondonópolis")
        outro = Lote.objects.create(estado="MT", municipio="Várzea Grande")

        def envio(lote, nome, resultado):
            return LogRpaEaceMip.objects.create(lote=lote, nome_nota_fiscal=nome, municipio=lote.municipio,
                                                resultado=resultado, executado_em=agora, enfileirado_em=agora)

        envio(lote, "nf1.pdf", LogRpaEaceMip.ERRO)
        envio(lote, "nf2.pdf", LogRpaEaceMip.ERRO)  # outra NF do mesmo LOTE: não é reenvio da nf1
        envio(outro, "nf1.pdf", LogRpaEaceMip.ERRO)
        self.assertEqual(contexto_fila_tv()["erro_hoje"], 3)
        envio(lote, "nf1.pdf", LogRpaEaceMip.NA_FILA)  # reenviada: sai já na fila, como no RI e no BDO
        self.assertEqual(contexto_fila_tv()["erro_hoje"], 2)
        envio(lote, "nf2.pdf", LogRpaEaceMip.SUCESSO)
        self.assertEqual(contexto_fila_tv()["erro_hoje"], 1)


class PrevisaoFilaZerarTests(TestCase):

    def test_formatos(self):
        from datetime import datetime

        from apps.ri.views_fila_tv import _previsao_fila_zerar

        agora = timezone.make_aware(datetime(2026, 11, 11, 10, 0))
        self.assertIsNone(_previsao_fila_zerar(0, 10, agora))
        self.assertEqual(_previsao_fila_zerar(5, 0, agora), {"texto": None, "as": None})
        self.assertEqual(_previsao_fila_zerar(10, 60, agora), {"texto": "~10 min", "as": "10:10"})
        self.assertEqual(_previsao_fila_zerar(150, 60, agora), {"texto": "~2 h 30 min", "as": "12:30"})
        self.assertEqual(_previsao_fila_zerar(385, 40, agora)["texto"], "~9 h 38 min")
        self.assertEqual(_previsao_fila_zerar(2000, 40, agora)["texto"], "~2,1 dia(s)")

    def test_so_conta_o_que_saiu_da_fila(self):
        from apps.ri.views_fila_tv import contexto_fila_tv

        ri = Ri.objects.create(escola=Escola.objects.create(inep="11000003", nome="E"))
        agora = timezone.now()
        LogRpaEace.objects.create(ri=ri, resultado=LogRpaEace.SUCESSO, executado_em=agora)
        LogRpaEace.objects.create(ri=ri, resultado=LogRpaEace.NA_FILA, executado_em=agora,
                                  enfileirado_em=agora, motivo_erro="enviar_notas")
        ctx = contexto_fila_tv()
        self.assertEqual(ctx["saida_hora"], 4)
        self.assertEqual(ctx["previsao"]["texto"], "~15 min")


class SaudeServidorTests(TestCase):

    def setUp(self):
        from apps.ri import views_fila_tv

        views_fila_tv._ULTIMA_AMOSTRA_CPU.clear()

    def _arquivos(self, livre_kb, ocupado_pct):
        import tempfile
        from pathlib import Path

        pasta = Path(tempfile.mkdtemp())
        (pasta / "meminfo").write_text(
            f"MemTotal: 12205056 kB\nMemAvailable: {livre_kb} kB\nSwapTotal: 0 kB\nSwapFree: 0 kB\n", encoding="ascii")
        stat = pasta / "stat"
        stat.write_text("cpu  0 0 0 0 0 0 0 0 0 0\n", encoding="ascii")
        return str(pasta / "meminfo"), str(stat), ocupado_pct

    def _medir(self, meminfo, stat, ocupado_pct):
        """1ª leitura zerada; durante a pausa, o arquivo passa a ter 1000
        ticks, `ocupado_pct`% deles ocupados."""
        from unittest.mock import patch

        from apps.ri.views_fila_tv import saude_servidor

        def pausa(_):
            ocioso = 1000 - ocupado_pct * 10
            open(stat, "w", encoding="ascii").write(f"cpu  {ocupado_pct * 10} 0 0 {ocioso} 0 0 0 0 0 0\n")

        with patch("apps.ri.views_fila_tv.time.sleep", side_effect=pausa):
            return saude_servidor(meminfo, stat)

    def test_niveis_e_alertas(self):
        ok = self._medir(*self._arquivos(5 * 1024 * 1024, 40))
        self.assertEqual((ok["nivel_memoria"], ok["nivel_cpu"], ok["alertas"]), ("ok", "ok", []))
        self.assertEqual((ok["livre_gb"], ok["total_gb"], ok["cpu_pct"]), ("5,0", "12", 40))

        atencao = self._medir(*self._arquivos(int(1.7 * 1024 * 1024), 95))
        self.assertEqual((atencao["nivel_memoria"], atencao["nivel_cpu"], atencao["alertas"]), ("atencao", "atencao", []))

        critico = self._medir(*self._arquivos(800 * 1024, 99))
        self.assertEqual((critico["nivel_memoria"], critico["nivel_cpu"]), ("critico", "critico"))
        self.assertEqual(len(critico["alertas"]), 2)
        self.assertIn("Desative um robô", critico["alertas"][0])

    def test_uso_nunca_passa_de_100(self):
        self.assertLessEqual(self._medir(*self._arquivos(5 * 1024 * 1024, 100))["cpu_pct"], 100)

    def test_fora_do_linux_nao_mostra(self):
        from apps.ri.views_fila_tv import saude_servidor

        self.assertIsNone(saude_servidor("/nao/existe/meminfo", "/nao/existe/stat"))


@override_settings(FILA_TV_TOKEN=TOKEN)
class PlanilhaFilaTvTests(TestCase):

    def setUp(self):
        robo = RoboRpaEace.objects.create(nome="Robô 2", usuario="r@t", senha="x")
        ri = Ri.objects.create(escola=Escola.objects.create(inep="11000004", nome="ESCOLA PLANILHA"))
        agora = timezone.now()
        LogRpaEace.objects.create(ri=ri, resultado=LogRpaEace.SUCESSO, executado_em=agora, robo=robo, valor_pdf="1,00")
        LogRpaEace.objects.create(ri=ri, resultado=LogRpaEace.ATENCAO, executado_em=agora,
                                  motivo_erro="documento_ja_enviado")
        LogRpaEace.objects.create(ri=ri, resultado=LogRpaEace.SUCESSO,
                                  executado_em=agora - timezone.timedelta(days=10))
        LogRpaEace.objects.create(ri=ri, resultado=LogRpaEace.NA_FILA, enfileirado_em=agora)  # não processado

    def _abrir(self, **params):
        from io import BytesIO

        import openpyxl

        resp = self.client.get(reverse("fila_tv_planilha", args=[TOKEN]), params)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("attachment", resp["Content-Disposition"])
        return openpyxl.load_workbook(BytesIO(resp.content))

    def test_abas_e_conteudo_sem_login(self):
        livro = self._abrir()
        self.assertEqual(livro.sheetnames, ["Resumo", "Robôs", "Notas RI", "Envios MIP", "NFs BDO"])
        notas = list(livro["Notas RI"].iter_rows(values_only=True))
        self.assertEqual(len(notas), 1 + 3)  # cabeçalho + 3 processados (o "Na fila" não entra)
        self.assertIn("11000004", [linha[1] for linha in notas])
        robos = {linha[0]: linha for linha in livro["Robôs"].iter_rows(min_row=2, values_only=True)}
        self.assertEqual(robos["Robô 2"][1], 1)
        self.assertEqual(robos["Robô padrão (.env)"][1], 2)

    def test_filtro_por_periodo(self):
        hoje = timezone.localdate().isoformat()
        notas = list(self._abrir(de=hoje, ate=hoje)["Notas RI"].iter_rows(min_row=2, values_only=True))
        self.assertEqual(len(notas), 2)

    def test_codigo_errado_404(self):
        self.assertEqual(self.client.get(reverse("fila_tv_planilha", args=["errado"])).status_code, 404)

    def test_botao_no_painel(self):
        resp = self.client.get(reverse("fila_tv", args=[TOKEN]))
        self.assertContains(resp, reverse("fila_tv_planilha", args=[TOKEN]))
        self.assertContains(resp, "Baixar planilha")


@override_settings(FILA_TV_TOKEN=TOKEN)
class ZoomFilaTvTests(TestCase):

    def test_botoes_de_zoom_no_painel(self):
        resp = self.client.get(reverse("fila_tv", args=[TOKEN]))
        for item in ('id="zoom-menos"', 'id="zoom-mais"', 'id="zoom-valor"', "fila-tv-zoom"):
            self.assertContains(resp, item)
