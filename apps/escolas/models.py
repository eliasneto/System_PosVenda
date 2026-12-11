from decimal import Decimal

from django.conf import settings
from django.core.files.base import ContentFile
from django.db import models
from django.utils import timezone


class Escola(models.Model):
    """Reaproveitado de apps.escolas.Escola do modulo-posVenda (RF-01) -
    somente os campos ligados ao Gerenciador Pos-Venda, mais os campos
    novos definidos em requisitos.md ITEM 11 e RN-007 (business_rules.md).
    """

    DESCONECTADO = "desconectado"
    PARCIALMENTE_CONECTADO = "parcialmente_conectado"
    CONECTADO = "conectado"
    STATUS_CONEXAO_CHOICES = [
        (DESCONECTADO, "Desconectado"),
        (PARCIALMENTE_CONECTADO, "Parcialmente conectado"),
        (CONECTADO, "Conectado"),
    ]

    # Pedido do usuário (2026-09-10): status próprio do MIP, independente
    # de `Ri.status` — a partir do momento em que o RI de um INEP chega em
    # "Aguardando validação EACE" (RN-001) pela 1ª vez, o INEP "sai" do
    # grid de Equipamentos (Projeto > Equipamentos, FEAT-007) e passa a
    # ser controlado só por aqui, no MIP (`apps.ri.services.
    # trocar_status_com_log` grava `AGUARDANDO_VALIDACAO_EACE` nesse
    # momento — ver RN-092). Enquanto `None`, o INEP nunca esteve no MIP
    # (nenhum RI dele chegou lá ainda) — não aparece no grid do MIP, mas
    # continua no grid de Equipamentos normalmente.
    EM_ANDAMENTO = "em_andamento"
    AGUARDANDO_VALIDACAO_EACE = "aguardando_validacao_eace"
    # FEAT-044/RN-098 (a formalizar pelo Orquestrador em business_rules.md;
    # pedido do usuário, 2026-09-14): status próprio do MIP (LOTE) — gravado
    # automaticamente em todo INEP incluído num `Lote` (`escolas/views.
    # mip_lote_criar_view`), nunca escolhido manualmente pelo `<select>` de
    # Status (MIP) da tela de detalhe (só o resultado da criação de um
    # LOTE) — ver `status_mip_opcoes_editavel` em `mip_detail_view`.
    AGUARDANDO_ENCERRAMENTO_LOTE = "aguardando_encerramento_lote"
    # FEAT-046 (a formalizar pelo Orquestrador em business_rules.md; pedido
    # do usuário, 2026-09-14): gravado automaticamente em todo INEP do LOTE
    # quando o e-mail do LOTE é enviado (`apps.escolas.services.
    # enviar_email_lote`) — também nunca escolhido manualmente (mesmo
    # critério do valor acima).
    # Pedido do usuário (2026-09-15): envio de e-mail do LOTE foi comentado
    # (não será usado por enquanto, ver `Lote` abaixo) — este status deixou
    # de ser alcançável, mas a constante e o valor ficam mantidos (dado
    # histórico e reativação futura).
    EMAIL_LOTE_ENVIADO = "email_lote_enviado"
    # Pedido do usuário (2026-09-15): novo status intermediário do fluxo do
    # LOTE, escolhido manualmente no lugar do antigo envio de e-mail — ver
    # `Lote.EM_FATURAMENTO`.
    EM_FATURAMENTO_LOTE = "em_faturamento_lote"
    FATURAMENTO_CONCLUIDO = "faturamento_concluido"
    # Pedido do usuário (2026-10-15): LOTE em "Processo Concluído" que o
    # cliente reprovou (`Lote.REPROVADO`) - o INEP sai de todo relatório de
    # faturamento e pode entrar num LOTE novo para refaturar. Só gravado por
    # `reprovar_lote_mip`, nunca escolhido à mão.
    REPROVADO_MIP = "reprovado"
    STATUS_MIP_CHOICES = [
        # Pedido do usuário (2026-09-25): rótulo "Em Andamento MIP" para não
        # confundir com o "Em Andamento" do RI (Equipamentos); valor gravado
        # continua "em_andamento".
        (EM_ANDAMENTO, "Em Andamento MIP"),
        (AGUARDANDO_VALIDACAO_EACE, "Aguardando Validação EACE"),
        # Pedido do usuário (2026-09-26): "Aguardando Encerramento LOTE" saiu
        # — o INEP entra no LOTE já "Em Andamento MIP" (constante mantida
        # só para valor antigo).
        # (EMAIL_LOTE_ENVIADO, "Email em LOTE enviado"),  # e-mail do LOTE comentado (pedido do usuário, 2026-09-15)
        (EM_FATURAMENTO_LOTE, "Em Faturamento"),
        (FATURAMENTO_CONCLUIDO, "Processo Concluído"),
        (REPROVADO_MIP, "Reprovado"),
    ]

    inep = models.CharField("INEP", max_length=8, unique=True)
    nome = models.CharField("Nome da escola", max_length=255)
    endereco = models.CharField("Endereço", max_length=255, blank=True)
    lote = models.PositiveIntegerField("Lote", null=True, blank=True)
    estado = models.CharField("UF", max_length=2, blank=True)
    municipio = models.CharField("Município", max_length=150, blank=True)
    kit_inicial = models.CharField("Kit declarado (EACE)", max_length=100, blank=True)
    nobreak_inicial = models.CharField(
        "Nobreak declarado (EACE)",
        max_length=100,
        blank=True,
        default="Nobreak",
        help_text=(
            "RN-017: item padrão, igual para todas as escolas (sem "
            "quantidade/valor, não entra no cálculo financeiro)."
        ),
    )
    velocidade_dl_minima = models.CharField("Velocidade mínima", max_length=50, blank=True)
    # Pedido do usuário (2026-10-14): assinatura mensal do RE da escola, só
    # para conferência no grid do BDO. Varia por escola (não só por Lote e
    # velocidade), por isso fica aqui e não no `KitPadrao` - a manutenção
    # mensal do RI vem do `KitPadrao` (LPU). Gravado pelo comando
    # `importar_assinatura_re` (aba FATURAMENTO BDO do CONSOLIDADO EACE).
    valor_assinatura_re = models.DecimalField(
        "Assinatura mensal RE", max_digits=14, decimal_places=2, null=True, blank=True,
    )
    status_conexao = models.CharField(
        "Status de conexão",
        max_length=25,
        choices=STATUS_CONEXAO_CHOICES,
        default=DESCONECTADO,
    )
    data_instalacao_re = models.DateField("Data de instalação RE", null=True, blank=True)
    data_instalacao_ri = models.DateField("Data de instalação RI", null=True, blank=True)
    # RN-081 (a criar): bolinha verde/vermelha do grid do MIP — atualizado
    # só quando "Sincronizar todos os INEPs" roda (`sincronizar_relatorio_
    # eace_mip_de_todas_as_escolas`), não a cada carregamento da tela.
    # `True` = INEP apareceu na planilha ativa na última sincronização;
    # `False` = não apareceu; `None` = nenhuma sincronização rodou ainda
    # (sem cor no grid até lá — nunca assume um resultado que não existe).
    encontrado_relatorio_eace_mip = models.BooleanField(
        "Encontrado na última sincronização do Relatório EACE (MIP)",
        null=True,
        blank=True,
        default=None,
    )
    # Pedido do usuário (2026-10-13): "Retirar da lista" (X) tira o INEP do
    # grid do MIP até ele vir numa nova sincronização do Relatório EACE (MIP);
    # "Pausar" deixa o INEP no grid, mas fora da criação de LOTE, até
    # retomarem.
    retirado_grid_mip = models.BooleanField("Retirado do grid do MIP", default=False)
    pausado_mip = models.BooleanField("Pausado no MIP", default=False)
    status_mip = models.CharField(
        "Status (MIP)",
        max_length=30,
        choices=STATUS_MIP_CHOICES,
        null=True,
        blank=True,
        default=None,
        help_text=(
            "Gravado automaticamente quando o RI chega em 'Aguardando "
            "validação EACE' pela 1ª vez (RN-092); editável manualmente "
            "só na tela do MIP a partir daí."
        ),
    )
    cod_fornecedor = models.CharField(
        "Cód. Fornecedor (Relatório EACE MIP)",
        max_length=20,
        blank=True,
        help_text=(
            "Coluna 'Cod Fornecedor' da planilha do MIP (RN-069) — igual "
            "para toda linha do mesmo INEP; usado junto com o INEP para "
            "gerar o arquivo Excel pedido pelo usuário. Gravado pelo "
            "Sincronizador do Lado 3, preservado quando o INEP some de uma "
            "rodada (mesma regra do `encontrado_relatorio_eace_mip`)."
        ),
    )
    # Pedido do usuário (2026-09-10): marca um INEP cujo RI nasceu a partir
    # do histórico legado do pós-venda (planilha "CONSOLIDADO EACE
    # Atualizado.xlsx", comando `importar_ri_legado_eace`) — atendimento já
    # realizado antes deste sistema existir, sem lançamento manual pela
    # tela. Exibido em negrito/amarelo (cor de destaque do sistema) no Grid
    # de INEPs e no MIP, para diferenciar de um INEP cadastrado/trabalhado
    # pelo fluxo normal do sistema.
    legado = models.BooleanField(
        "Dado legado (histórico anterior ao sistema)",
        default=False,
        help_text=(
            "Marcado automaticamente pela importação do histórico do "
            "pós-venda — nunca marcado manualmente pela tela."
        ),
    )
    criado_em = models.DateTimeField("Criado em", auto_now_add=True)
    atualizado_em = models.DateTimeField("Atualizado em", auto_now=True)

    class Meta:
        verbose_name = "Escola"
        verbose_name_plural = "Escolas"
        ordering = ["nome"]

    def __str__(self):
        return f"{self.inep} - {self.nome}"

    @property
    def status_mip_refletido_no_ri(self):
        """Pedido do usuário (2026-09-25; a formalizar pelo Orquestrador em
        business_rules.md): rótulo do Status (MIP) mostrado junto do status
        do RI (tela do RI e grid de Equipamentos) — só para INEP dentro de
        um LOTE ou em "Processo Concluído"; `None` nos demais. Usa
        `self.lotes.all()` para aproveitar `prefetch_related("lotes")`
        quando quem chama já fez (grid)."""
        if not self.status_mip:
            return None
        if self.status_mip == self.FATURAMENTO_CONCLUIDO or list(self.lotes.all()):
            return self.get_status_mip_display()
        return None

    @property
    def em_lote_importado_em_massa(self):
        """Pedido do usuário (2026-09-30): INEP que entrou em LOTE pela
        importação em massa (`importar_lotes_mip_em_massa`) ganha o selo
        "Importação em massa" também em Equipamentos. Usa `self.lotes.all()`
        para aproveitar `prefetch_related("lotes")` do grid."""
        return any(lote.importado_em_massa for lote in self.lotes.all())

    def recalcular_status_conexao(self):
        """RN-007: desconectado -> parcialmente conectado -> conectado,
        conforme o preenchimento das datas de instalação de RE e RI."""
        preenchidos = sum([bool(self.data_instalacao_re), bool(self.data_instalacao_ri)])
        if preenchidos == 0:
            self.status_conexao = self.DESCONECTADO
        elif preenchidos == 1:
            self.status_conexao = self.PARCIALMENTE_CONECTADO
        else:
            self.status_conexao = self.CONECTADO
        return self.status_conexao

    def save(self, *args, **kwargs):
        self.recalcular_status_conexao()
        super().save(*args, **kwargs)

    def adicionar_ou_substituir_nota_fiscal_mip(self, conteudo_pdf, nome_arquivo):
        """Grava 1 Nota Fiscal (MIP) deste INEP em `NotaFiscalMip`
        (abaixo) — pedido do usuário (2026-09-24): "vai ter INEPS que vai
        receber mais de uma [Nota Fiscal], conforme esse caso de rateio"
        (`escola_rateada_relatorio_eace_mip`, `apps.escolas.services`), 1
        NF por fração/Cidade. Identificada pelo nome original do PDF
        dentro do .zip/.rar: já existe uma NF desta Escola com esse mesmo
        nome (mesma Nota, re-sincronizada) → SUBSTITUI (apaga o arquivo
        anterior do disco antes de gravar o novo, mesmo padrão de sempre,
        `Lote.substituir_notas_fiscais_zip`/`PlanilhaRelatorioEaceMip.
        substituir`); nome nunca visto antes → ADICIONA como uma nova NF,
        sem mexer nas já existentes desta Escola — nunca apaga uma NF só
        porque uma rodada nova trouxe uma Nota diferente. Chamado por
        `apps.escolas.services.sincronizar_notas_fiscais_mip_lote_em_
        andamento`, nunca por upload manual (não existe tela para isso,
        RN-XXX)."""
        agora = timezone.now()
        # NF de LOTE reprovado é histórico: nunca substituída por uma nova.
        existente = self.notas_fiscais_mip.filter(nome_original=nome_arquivo, lote_reprovado__isnull=True).first()
        if existente is not None:
            existente.arquivo.delete(save=False)
            existente.arquivo.save(nome_arquivo, ContentFile(conteudo_pdf), save=False)
            existente.sincronizada_em = agora
            existente.save(update_fields=["arquivo", "sincronizada_em"])
            return existente
        nova = NotaFiscalMip(escola=self, nome_original=nome_arquivo, sincronizada_em=agora)
        nova.arquivo.save(nome_arquivo, ContentFile(conteudo_pdf), save=False)
        nova.save()
        return nova


class NotaFiscalMip(models.Model):
    """RN a formalizar pelo Orquestrador em business_rules.md (pedido do
    usuário, 2026-09-24): 1 ou mais PDFs de Nota Fiscal deste INEP,
    recortados do .zip/.rar de Notas Fiscais ativo (`NotasFiscaisMip`,
    tela "Administrador > Relatório EACE (MIP)") pelo botão "Sincronizar
    Notas Fiscais dos INEPs" — só sincroniza INEPs de um `Lote` "Em
    Andamento" no momento do clique (`apps.escolas.services.
    sincronizar_notas_fiscais_mip_lote_em_andamento`), casando pelo
    "CÓDIGO INEPS" de dentro do PDF (uma Nota pode ter vários INEPs — o
    mesmo PDF é gravado em cada Escola que ela referencia).

    Substitui o antigo campo único `Escola.nota_fiscal_mip` (bug real
    reportado pelo usuário: um INEP rateado — `escola_rateada_relatorio_
    eace_mip`, mesmo INEP com mais de 1 Cidade na planilha da EACE —
    recebe mais de 1 Nota Fiscal do financeiro, 1 por fração/Cidade; o
    campo único perdia silenciosamente toda NF exceto a última
    sincronizada) — uma Escola agora pode ter várias, nunca mais só 1.
    Pedido explícito do usuário: continuam disponíveis para download em
    QUALQUER Status (MIP), não só em "Em Andamento" — por isso vive presa
    à Escola, não ao Lote/status atual."""

    escola = models.ForeignKey(Escola, on_delete=models.CASCADE, related_name="notas_fiscais_mip")
    # Pedido do usuário (2026-10-15): NF do INEP quando o LOTE foi reprovado
    # pelo cliente - fica guardada no LOTE reprovado (histórico) e deixa de
    # valer para o INEP, que começa sem NF no LOTE novo. Vazio = NF atual.
    lote_reprovado = models.ForeignKey(
        "Lote", on_delete=models.SET_NULL, null=True, blank=True, related_name="notas_fiscais_reprovadas",
        verbose_name="LOTE reprovado",
    )
    arquivo = models.FileField(
        "Arquivo", upload_to="notas_fiscais_mip/escolas/%Y/%m/", max_length=255
    )
    nome_original = models.CharField(
        "Nome do arquivo",
        max_length=255,
        help_text="Nome do PDF dentro do .zip/.rar sincronizado — usado para reconhecer a mesma Nota numa rodada nova.",
    )
    sincronizada_em = models.DateTimeField("Sincronizada em")

    class Meta:
        verbose_name = "Nota Fiscal (MIP)"
        verbose_name_plural = "Notas Fiscais (MIP)"
        ordering = ["sincronizada_em"]

    def __str__(self):
        return f"{self.escola.inep} — {self.nome_original}"


class PlanilhaRelatorioEaceMip(models.Model):
    """FEAT-034/FEAT-035 (Lado 3/Relatório EACE do MIP): arquivo ativo da
    planilha de origem, enviado pela tela "Administrador > Relatório EACE
    (MIP)". Fonte real informada pelo usuário: "Base MIP.xlsx", aba
    "_Base contrato_taxa_instalação" — mesmo padrão de singleton do
    `PlanilhaEace` (`apps.ri`, RN-021), um novo upload substitui o arquivo
    anterior.

    Período (Data inicial/Data final, usado pelo card "No período" do
    grid do MIP, RN-073): RN-090 (2026-09-09) tirou a edição do período
    da tela "Administrador > Relatório EACE (MIP)" de vez — usuário
    pediu para tirar essas datas de lá; os dois campos continuam no
    modelo só porque o card do Grid ainda os lê (mantido como está por
    pedido do usuário), mas nenhuma tela os preenche mais.
    `definir_periodo()` sobrevive para quem já usa o dado diretamente
    (testes, Django admin/shell); `substituir()` continua preservando o
    período do arquivo anterior a cada novo upload, sem mudança."""

    # Colunas exigidas pelo usuário na aba de dados (comparadas
    # normalizadas — maiúsculas, sem quebra de linha/espaço duplicado,
    # mesmo padrão de `importar_nova_base_eace`): "Projeto" é o INEP;
    # "Cod Fornecedor" é gravado em `Escola.cod_fornecedor`, junto com o
    # INEP, para o arquivo Excel pedido pelo usuário; "Data Emissão ACS" é
    # a data por linha (não confundir com o período Data inicial/Data
    # final do upload, que é um dado próprio do envio).
    COLUNAS_OBRIGATORIAS = (
        "PROJETO",
        "COD FORNECEDOR",
        "DESCRIÇÃO DO ITEM",
        "QTDE PRODUTO",
        "VALOR UNIT UR",
        "DATA EMISSÃO ACS",
        "UF",
        "CIDADE",
    )

    arquivo = models.FileField("Arquivo", upload_to="relatorio_eace_mip/")
    nome_original = models.CharField("Nome do arquivo", max_length=255)
    data_inicial = models.DateField("Data inicial", null=True, blank=True)
    data_final = models.DateField("Data final", null=True, blank=True)
    enviado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        verbose_name="Enviado por",
    )
    enviado_em = models.DateTimeField("Enviado em", auto_now_add=True)
    sincronizacao_confirmada = models.BooleanField(
        "Sincronização já confirmada",
        default=False,
        help_text=(
            "Marca se o usuário já escolheu sobrepor ou não os INEPs "
            "deste arquivo com Lado 3 já preenchido — depois de "
            "marcado, a tela para de perguntar de novo até um novo "
            "arquivo ser importado."
        ),
    )

    class Meta:
        verbose_name = "Relatório EACE (MIP)"
        verbose_name_plural = "Relatório EACE (MIP)"

    def __str__(self):
        if self.data_inicial and self.data_final:
            periodo = f"({self.data_inicial:%d/%m/%Y} a {self.data_final:%d/%m/%Y})"
        else:
            periodo = "(sem período definido)"
        return f"{self.nome_original} {periodo}"

    @classmethod
    def substituir(cls, arquivo, usuario):
        """Novo upload substitui o arquivo ativo anterior — remove o
        arquivo antigo do disco antes de gravar o novo (no máximo 1
        registro ativo por vez, mesma regra do `PlanilhaEace`). O
        período (Data inicial/Data final) do arquivo substituído é
        preservado no novo registro — nenhuma tela informa/edita esse
        período (RN-090); sem arquivo anterior, fica em aberto."""
        anteriores = list(cls.objects.all())
        data_inicial = anteriores[0].data_inicial if anteriores else None
        data_final = anteriores[0].data_final if anteriores else None
        for antiga in anteriores:
            antiga.arquivo.delete(save=False)
            antiga.delete()
        return cls.objects.create(
            arquivo=arquivo,
            nome_original=arquivo.name,
            data_inicial=data_inicial,
            data_final=data_final,
            enviado_por=usuario,
        )

    def definir_periodo(self, data_inicial, data_final):
        """Alimenta o card "No período" do grid do MIP (RN-073). RN-090
        (2026-09-09) tirou a tela que chamava este método (usuário pediu
        para tirar as datas da tela de importar/sincronizar) — sobrevive
        para quem ainda usa o dado diretamente (testes, Django admin/
        shell)."""
        self.data_inicial = data_inicial
        self.data_final = data_final
        self.save(update_fields=["data_inicial", "data_final"])

    @classmethod
    def ativa(cls):
        """Único registro ativo, se houver — `None` quando nenhuma
        planilha foi enviada ainda."""
        return cls.objects.first()


class EscolaItemRelatorioEaceMip(models.Model):
    """Lado 3 (Relatório EACE) do MIP — usuário pediu "as mesmas regras
    de sincronização do RI": casamento de Descrição×catálogo idêntico ao
    Sincronizador do RI (`apps.ri.services.
    sincronizar_relatorio_eace_da_planilha`, RN-022), reaproveitando as
    mesmas funções (`casar_planilha_eace_com_catalogo`,
    `quantidade_planilha_eace`) — mas a partir da planilha do MIP
    (`PlanilhaRelatorioEaceMip`, RN-069) e por Escola/INEP, não por RI.
    Tabela própria, independente de `RiItemRelatorioEace` (RI): as duas
    fontes de planilha são diferentes por decisão já registrada
    (RN-067) e nunca deveriam se misturar — sincronizar o MIP nunca
    altera o Lado 3 do RI, e vice-versa. Mostra o **Valor de serviço**
    (`KitPadrao.valor_servico`), não o Valor de equipamento usado no RI
    (mesma diferença já aplicada aos lados 1/2 do MIP, RN-067).

    Sem formulário de lançamento manual (MIP é só leitura, RN-067) — todo
    item aqui vem do Sincronizador; por isso, ao contrário de
    `RiItemRelatorioEace`, não precisa de um campo "origem_sincronizador"
    para decidir o que pode ser removido: a última planilha ativa é
    sempre a fonte de verdade, sem exceção de fase/status (RI tem essa
    exceção, RN-062, porque tem um formulário manual a proteger; o MIP
    não)."""

    escola = models.ForeignKey(
        Escola, on_delete=models.CASCADE, related_name="itens_relatorio_eace_mip"
    )
    descricao_item = models.CharField("Descrição do item", max_length=255)
    quantidade = models.PositiveIntegerField("Quantidade")
    valor_servico = models.DecimalField(
        "Valor de serviço", max_digits=10, decimal_places=2, null=True, blank=True
    )
    eh_kit = models.BooleanField("É o KIT Instalado (não produto avulso)", default=False)
    # Colunas extras da planilha do MIP (RN-069), sem regra própria ainda
    # além de guardar/exibir — só leitura, lidas direto da linha que
    # originou o item.
    uf = models.CharField("UF", max_length=2, blank=True)
    cidade = models.CharField("Cidade", max_length=150, blank=True)
    data_emissao_acs = models.DateField("Data Emissão ACS", null=True, blank=True)
    atualizado_em = models.DateTimeField("Atualizado em", auto_now=True)

    class Meta:
        verbose_name = "Item do Relatório EACE (MIP, 3º lado)"
        verbose_name_plural = "Itens do Relatório EACE (MIP, 3º lado)"

    def __str__(self):
        return f"{self.escola.inep} — {self.descricao_item}"


class Lote(models.Model):
    """FEAT-044/RN-098 (a formalizar pelo Orquestrador em business_rules.md;
    pedido do usuário, 2026-09-14): agrupa, num "LOTE", os INEPs do MIP que
    estavam em "Aguardando Validação EACE" e com Valor Total (IXC) == Valor
    Total (EACE) (RN-076/RN-077) — criado a partir do filtro Estado +
    Município + Data inicial/final já existente no grid "Projeto > MIP"
    (RN-079/RN-075), pelo botão "Criar LOTE" ao lado do Total geral
    (RN-080, `apps.escolas.views.mip_lote_criar_view`/
    `apps.escolas.services.escolas_elegiveis_lote_mip`).

    Não confundir com `Escola.lote` (acima) — campo antigo e sem relação
    com este, é só o número do "Lote" do catálogo EACE (`KitPadrao.lote`)
    usado para casar cada Escola com a faixa de preço certa do catálogo
    (RN-010); nomes iguais por coincidência de vocabulário do negócio.

    Estado/Município/Data início/Data fim gravados aqui são só o "rótulo"
    do lote (o filtro usado na hora da criação, exibido na tela "Projeto >
    MIP (LOTE)") — quem de fato compõe o lote são os INEPs em `escolas`.
    Ao entrar aqui, cada INEP ganha `Escola.status_mip = "em_andamento"`
    (pedido do usuário, 2026-09-26) e um novo `RiHistorico` (campo "Status
    (MIP)" + campo "LOTE", pedido explícito do usuário) — nenhum outro dado
    do INEP é alterado.

    RN-098 (correção, 2026-09-14 — bug real reportado pelo usuário: filtrou
    só Estado/Município para um LOTE de 1 INEP e o botão "Criar LOTE" não
    apareceu): Data início/Data fim passam a ser OPCIONAIS — Estado e
    Município continuam obrigatórios (são eles que dizem "qual grupo"),
    mas a Data deixou de ser um requisito pra sequer aparecer o botão;
    quando informada, continua restringindo pela Data de Ativação do RI
    (RN-075), igual a antes."""

    estado = models.CharField("UF", max_length=2)
    municipio = models.CharField("Município", max_length=150)
    data_inicio = models.DateField("Data início", null=True, blank=True)
    data_fim = models.DateField("Data fim", null=True, blank=True)
    escolas = models.ManyToManyField(Escola, related_name="lotes", verbose_name="INEPs")
    criado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        verbose_name="Criado por",
    )
    criado_em = models.DateTimeField("Criado em", auto_now_add=True)
    # FEAT-045 (a formalizar pelo Orquestrador em business_rules.md; pedido
    # do usuário, 2026-09-14): e-mail do LOTE (`apps.escolas.services.
    # enviar_email_lote`) — registro de "quando" (e "por quem") foi
    # disparado pela última vez; reenvio permitido enquanto `status` ainda
    # estiver em `AGUARDANDO_ENCERRAMENTO`/`EMAIL_ENVIADO` (bloqueado depois
    # que o LOTE avança para "Em Andamento"/"Faturamento Concluído" —
    # RN a formalizar, pedido do usuário 2026-09-14, ver `enviar_email_lote`).
    #
    # Pedido do usuário (2026-09-15): o envio de e-mail do LOTE foi
    # comentado em todo o código (`apps.escolas.services.enviar_email_lote`,
    # a view, o form, o botão e o modal) — não será usado por enquanto. Os
    # 2 campos abaixo ficam mantidos (sem migration de remoção) só para não
    # perder o dado de quem já tinha e-mail enviado antes dessa mudança e
    # para permitir reativar a função no futuro sem recriar coluna.
    email_enviado_em = models.DateTimeField("E-mail enviado em", null=True, blank=True)
    email_enviado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        verbose_name="E-mail enviado por",
    )
    # FEAT-046 (a formalizar pelo Orquestrador em business_rules.md; pedido
    # do usuário, 2026-09-14): ciclo de vida próprio do LOTE — nasce em
    # AGUARDANDO_ENCERRAMENTO (mesmo instante da criação, espelha o
    # `Escola.status_mip = "aguardando_encerramento_lote"` que cada INEP já
    # ganha).
    #
    # Pedido do usuário (2026-09-15): o envio de e-mail (`EMAIL_ENVIADO`,
    # que antes liberava a troca manual) foi comentado — no lugar dele, a
    # tela "Projeto > MIP (LOTE)" mostra direto, a partir de
    # AGUARDANDO_ENCERRAMENTO, o campo de troca manual de status com as 3
    # opções abaixo: EM_ANDAMENTO ("vai para o RI como é hoje", pedido do
    # usuário), EM_FATURAMENTO (novo status intermediário) e
    # FATURAMENTO_CONCLUIDO (rótulo "Processo Concluído" — fim do
    # processo). Cada transição muda também o `Escola.status_mip` de todos
    # os INEPs do LOTE e grava no histórico de cada um (pedido explícito do
    # usuário) — `apps.escolas.views.mip_lote_status_update_view`.
    AGUARDANDO_ENCERRAMENTO = "aguardando_encerramento"
    # EMAIL_ENVIADO — e-mail do LOTE comentado (pedido do usuário,
    # 2026-09-15); constante mantida para não quebrar LOTE antigo que já
    # tenha esse valor gravado.
    EMAIL_ENVIADO = "email_enviado"
    EM_ANDAMENTO = "em_andamento"
    EM_FATURAMENTO = "em_faturamento"
    FATURAMENTO_CONCLUIDO = "faturamento_concluido"
    # Pedido do usuário (2026-10-15): o cliente reprovou o LOTE já em
    # "Processo Concluído" - só pelo Administrador, com motivo
    # (`reprovar_lote_mip`), e só ele desfaz (`desfazer_reprovacao_lote_mip`).
    # Os valores saem de todo relatório de faturamento e só aparecem no
    # filtro "Reprovado" da tela MIP (LOTE).
    REPROVADO = "reprovado"
    STATUS_CHOICES = [
        # Pedido do usuário (2026-09-26): "Aguardando Encerramento LOTE" saiu
        # — o LOTE nasce "Em Andamento MIP" (constante mantida só para valor
        # antigo).
        # (EMAIL_ENVIADO, "Email em LOTE enviado"),  # e-mail do LOTE comentado (pedido do usuário, 2026-09-15)
        # Mesmo rótulo do `Escola.status_mip` (pedido do usuário, 2026-09-25).
        (EM_ANDAMENTO, "Em Andamento MIP"),
        (EM_FATURAMENTO, "Em Faturamento"),
        (FATURAMENTO_CONCLUIDO, "Processo Concluído"),
        (REPROVADO, "Reprovado"),
    ]
    status = models.CharField(
        "Status", max_length=30, choices=STATUS_CHOICES, default=EM_ANDAMENTO
    )
    # Pedido do usuário (2026-09-17): depois que o financeiro gera as Notas
    # Fiscais de todo o LOTE, ele devolve tudo junto num único .zip — este
    # campo deixa esse arquivo disponível para download na tela "Projeto >
    # MIP (LOTE)". No máximo 1 arquivo por LOTE — um novo upload substitui
    # o anterior (`substituir_notas_fiscais_zip`), mesmo padrão de arquivo
    # único já usado em `PlanilhaEace`/`PlanilhaRelatorioEaceMip` (RN-021).
    arquivo_notas_fiscais_zip = models.FileField(
        "Notas Fiscais (.zip)", upload_to="lotes_notas_fiscais/%Y/%m/", max_length=255, blank=True
    )
    nome_original_notas_fiscais_zip = models.CharField(
        "Nome original do arquivo de Notas Fiscais", max_length=255, blank=True
    )
    notas_fiscais_zip_enviado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        verbose_name="Notas Fiscais (.zip) enviado por",
    )
    notas_fiscais_zip_enviado_em = models.DateTimeField(
        "Notas Fiscais (.zip) enviado em", null=True, blank=True
    )
    # Pedido do usuário (2026-11-07): o Módulo Financeiro envia a NFS-e de cada município assim que ela fica pronta
    # (API `POST /api/financeiro/mip/lotes/<id>/notas-fiscais/`, botão "Enviar NFS-e ao pós-venda"), sem esperar o
    # atendimento ser finalizado no IXC. Card "NF do financeiro" da tela "Projeto > MIP (LOTE)".
    nf_financeiro_recebida_em = models.DateTimeField("NF do financeiro recebida em", null=True, blank=True)
    nf_financeiro_numeros = models.CharField("NFS-e recebidas do financeiro", max_length=200, blank=True)
    # Pedido do usuário (2026-09-29): LOTE criado pelo comando
    # `importar_lotes_mip_em_massa` (planilha "BASE CONSOLIDADA MIP"), não
    # pelo botão "Criar LOTE" — sinalizado na tela "Projeto > MIP (LOTE)".
    importado_em_massa = models.BooleanField("Criado por importação em massa", default=False)
    arquivo_importacao = models.CharField("Arquivo da importação em massa", max_length=255, blank=True)
    # Pedido do usuário (2026-10-07): no LOTE importado em massa, o valor de
    # cada INEP é o valor faturado na planilha ("Valor Liberado ACS"), não o
    # Valor Total (IXC) — o total de "Processo Concluído" tem que bater com
    # a planilha mesmo quando o IXC lançado diverge. {INEP: "valor"}.
    valores_faturados_planilha = models.JSONField(
        "Valor faturado por INEP (planilha da importação em massa)", default=dict, blank=True
    )
    # Pedido do usuário (2026-10-13): rateio manual feito no modal "Revisar
    # INEPs do LOTE" — o valor total do INEP dividido em N partes (Cidade +
    # valor); as partes de mesma Cidade de todos os INEPs somam numa
    # planilha de faturamento só (`planilhas_faturamento_implantacao_lote`,
    # 2026-10-23). Só para INEP sem rateio
    # automático por Cidade. {INEP: [{"cidade": "...", "valor": "..."}]}.
    rateio_manual = models.JSONField("Rateio manual por INEP", default=dict, blank=True)
    motivo_reprovacao = models.TextField("Motivo da reprovação", blank=True)
    reprovado_em = models.DateTimeField("Reprovado em", null=True, blank=True)
    reprovado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        verbose_name="Reprovado por",
    )

    class Meta:
        verbose_name = "Lote"
        verbose_name_plural = "Lotes"
        ordering = ["-criado_em"]

    def __str__(self):
        return f"LOTE-{self.pk:04d}"

    def notas_fiscais_da_escola(self, escola):
        """NFs do INEP neste LOTE: no LOTE reprovado, as que ficaram
        guardadas nele; nos demais, as atuais do INEP (sem LOTE reprovado)
        sincronizadas depois da criação do LOTE - NF de um LOTE anterior do
        mesmo INEP (apagado e refeito) não vale para este (decisão do
        usuário, 2026-10-15). Usa `escola.notas_fiscais_mip.all()` para
        aproveitar o prefetch."""
        if self.status == self.REPROVADO:
            return [nota for nota in escola.notas_fiscais_mip.all() if nota.lote_reprovado_id == self.pk]
        return [
            nota for nota in escola.notas_fiscais_mip.all()
            if nota.lote_reprovado_id is None and nota.sincronizada_em >= self.criado_em
        ]

    def valor_faturado_planilha(self, escola):
        """Valor faturado do INEP na planilha da importação em massa
        (`Decimal`), ou `None` quando o LOTE não é importado em massa ou o
        INEP não tem valor guardado — aí vale o Valor Total (IXC)."""
        valor = self.valores_faturados_planilha.get(escola.inep) if self.importado_em_massa else None
        return Decimal(valor) if valor is not None else None

    def substituir_notas_fiscais_zip(self, arquivo, usuario):
        """Substitui o .zip de Notas Fiscais deste LOTE (pedido do usuário,
        2026-09-17) — no máximo 1 arquivo por vez; apaga o anterior do
        disco antes de gravar o novo (mesmo padrão de `PlanilhaEace.
        substituir`, RN-021)."""
        if self.arquivo_notas_fiscais_zip:
            self.arquivo_notas_fiscais_zip.delete(save=False)
        self.arquivo_notas_fiscais_zip = arquivo
        self.nome_original_notas_fiscais_zip = arquivo.name
        self.notas_fiscais_zip_enviado_por = usuario
        self.notas_fiscais_zip_enviado_em = timezone.now()
        self.save(update_fields=[
            "arquivo_notas_fiscais_zip", "nome_original_notas_fiscais_zip",
            "notas_fiscais_zip_enviado_por", "notas_fiscais_zip_enviado_em",
        ])


class NotasFiscaisMip(models.Model):
    """RN-XXX (a formalizar pelo Orquestrador em business_rules.md; pedido
    do usuário, 2026-09-24): tela "Administrador > Relatório EACE (MIP)"
    ganha um upload próprio para o .zip de Notas Fiscais que o financeiro
    devolve do processo de faturamento do MIP — mesmo padrão de arquivo
    único (singleton) já usado por `PlanilhaRelatorioEaceMip` (RN-069): um
    novo envio substitui o anterior (`substituir`), sem histórico dos
    arquivos anteriores.

    Sem relação com o .zip de Notas Fiscais por LOTE já existente
    (`Lote.arquivo_notas_fiscais_zip`, 2026-09-17) — aquele continua
    servindo só para anexar/baixar o retorno de UM LOTE específico, na
    tela "Projeto > MIP (LOTE)"; este é um upload avulso, só para guardar
    o arquivo e informar a quantidade de Notas Fiscais (.pdf) lidas dele
    (`apps.escolas.services.contar_notas_fiscais_zip`) — nenhuma tela lê o
    conteúdo dos PDFs em si (cada um pode referenciar vários INEPs, sem
    relação de 1 para 1 com `Escola`)."""

    arquivo = models.FileField("Arquivo", upload_to="notas_fiscais_mip/")
    nome_original = models.CharField("Nome do arquivo", max_length=255)
    quantidade_notas_fiscais = models.PositiveIntegerField("Quantidade de Notas Fiscais")
    enviado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        verbose_name="Enviado por",
    )
    enviado_em = models.DateTimeField("Enviado em", auto_now_add=True)

    class Meta:
        verbose_name = "Notas Fiscais (MIP)"
        verbose_name_plural = "Notas Fiscais (MIP)"

    def __str__(self):
        return f"{self.nome_original} ({self.quantidade_notas_fiscais} nota(s) fiscal(is))"

    @classmethod
    def substituir(cls, arquivo, quantidade_notas_fiscais, usuario):
        """Novo upload substitui o arquivo ativo anterior — no máximo 1
        registro por vez, mesmo padrão de `PlanilhaRelatorioEaceMip.
        substituir` (RN-021)."""
        for antiga in cls.objects.all():
            antiga.arquivo.delete(save=False)
            antiga.delete()
        return cls.objects.create(
            arquivo=arquivo,
            nome_original=arquivo.name,
            quantidade_notas_fiscais=quantidade_notas_fiscais,
            enviado_por=usuario,
        )

    @classmethod
    def ativa(cls):
        """Único registro ativo, se houver — `None` quando nenhum arquivo
        foi enviado ainda."""
        return cls.objects.first()


class ValidacaoNfMip(models.Model):
    """RN-XXX (a formalizar pelo Orquestrador em business_rules.md; pedido
    do usuário, 2026-09-28): tela "Projeto > Validação MIP (NF)" — 1
    execução da rotina que lê, no portal EACE, os cards de município do
    pedido de MAIOR número do MIP (`apps.integracoes.eace.rpa_mip`, em
    modo somente leitura: nunca anexa nada) e guarda município, valor e
    status de cada card (`CardValidacaoNfMip`).

    Roda sozinha de hora em hora, das 08:00 às 19:00
    (`origem=agendada`), e também sob demanda pelo botão "Rodar agora"
    (`origem=manual`). Nos 2 casos só entra na fila — quem executa de
    verdade é o worker do MIP (`processar_validacao_nf_mip`), 1 por vez,
    mesmo padrão da fila do RPA EACE (ADR-005)."""

    NA_FILA = "na_fila"
    PROCESSANDO = "processando"
    SUCESSO = "sucesso"
    ERRO = "erro"
    STATUS_CHOICES = [
        (NA_FILA, "Na fila"),
        (PROCESSANDO, "Processando"),
        (SUCESSO, "Sucesso"),
        (ERRO, "Erro"),
    ]

    AGENDADA = "agendada"
    MANUAL = "manual"
    ORIGEM_CHOICES = [
        (AGENDADA, "Agendada"),
        (MANUAL, "Manual"),
    ]

    status = models.CharField("Status", max_length=20, choices=STATUS_CHOICES, default=NA_FILA)
    origem = models.CharField("Origem", max_length=20, choices=ORIGEM_CHOICES)
    solicitado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        verbose_name="Solicitado por",
    )
    criado_em = models.DateTimeField("Criado em", auto_now_add=True)
    iniciado_em = models.DateTimeField("Iniciado em", null=True, blank=True)
    finalizado_em = models.DateTimeField("Finalizado em", null=True, blank=True)
    # Vazio = pedido de maior numero no grid de MIPs (sempre assim na
    # agendada); preenchido pelo campo "Nº do pedido" do botão "Rodar agora".
    pedido_solicitado = models.CharField("Pedido solicitado", max_length=20, blank=True)
    pedido = models.CharField("Pedido", max_length=20, blank=True)
    motivo_erro = models.CharField("Motivo do erro", max_length=255, blank=True)
    etapa_atual = models.CharField("Etapa atual", max_length=100, blank=True)
    progresso_pct = models.PositiveSmallIntegerField("Progresso (%)", default=0)

    class Meta:
        verbose_name = "Validação MIP (NF)"
        verbose_name_plural = "Validações MIP (NF)"
        ordering = ["-criado_em"]

    def __str__(self):
        return f"Validação MIP (NF) #{self.pk} - {self.get_status_display()}"

    @property
    def em_andamento(self):
        return self.status in (self.NA_FILA, self.PROCESSANDO)


class CardValidacaoNfMip(models.Model):
    """1 card de município lido do portal EACE numa `ValidacaoNfMip`
    (Município, Cod. IBGE, Status e "Valor total a ser emitido")."""

    validacao = models.ForeignKey(
        ValidacaoNfMip, on_delete=models.CASCADE, related_name="cards", verbose_name="Validação"
    )
    ordem = models.PositiveIntegerField("Ordem no portal")
    municipio = models.CharField("Município", max_length=150)
    uf = models.CharField("UF", max_length=10, blank=True)
    codigo_ibge = models.CharField("Cod. IBGE", max_length=10, blank=True)
    status_portal = models.CharField("Status no portal", max_length=60)
    valor = models.DecimalField("Valor total a ser emitido", max_digits=14, decimal_places=2, null=True, blank=True)

    class Meta:
        verbose_name = "Card da Validação MIP (NF)"
        verbose_name_plural = "Cards da Validação MIP (NF)"
        ordering = ["ordem"]

    def __str__(self):
        return f"{self.municipio} - {self.status_portal}"


class LogRpaEaceMip(models.Model):
    """RN-XXX (a formalizar pelo Orquestrador em business_rules.md; pedido
    do usuário, 2026-09-29): 1 envio da Nota Fiscal de um LOTE (MIP) para o
    portal EACE pelo RPA do MIP (`apps.integracoes.eace.rpa_mip`) - botão
    "Enviar ao portal EACE" em "Projeto > MIP (LOTE)".

    A NF é a comum a todos os INEPs do LOTE (a NF do município,
    `apps.escolas.rpa_mip_lote.nota_fiscal_comum_do_lote`). Entra na MESMA
    fila do RPA EACE do RI (mesmo worker, `processar_fila_rpa_eace`, 1
    execução por vez em todo o sistema - RN-058), mas com log próprio: o
    log do RI (`apps.ri.models.LogRpaEace`) não muda. Mesmas regras de
    reprocessamento da RN-058 (`MOTIVOS_REGRA_DE_NEGOCIO_MIP`).

    Botão do LOTE segue o último log: Na fila/Processando -> inacessível;
    Sucesso -> desabilitado de vez; Erro (ou nenhum log) -> habilitado."""

    NA_FILA = "na_fila"
    PROCESSANDO = "processando"
    SUCESSO = "sucesso"
    ERRO = "erro"
    # Pedido do usuário (2026-11-11): NF que já estava no portal (card do
    # município fora de "Pendente") é "Atenção", não erro.
    ATENCAO = "atencao"
    RESULTADO_CHOICES = [
        (NA_FILA, "Na fila"),
        (PROCESSANDO, "Processando"),
        (SUCESSO, "Sucesso"),
        (ATENCAO, "Atenção"),
        (ERRO, "Erro"),
    ]

    lote = models.ForeignKey(Lote, on_delete=models.CASCADE, related_name="logs_rpa_mip", verbose_name="LOTE")
    nota_fiscal = models.ForeignKey(
        NotaFiscalMip, on_delete=models.SET_NULL, null=True, blank=True, related_name="+", verbose_name="Nota Fiscal"
    )
    nome_nota_fiscal = models.CharField("Nome da Nota Fiscal", max_length=255)
    municipio = models.CharField("Município", max_length=150)
    resultado = models.CharField("Resultado", max_length=11, choices=RESULTADO_CHOICES, default=NA_FILA)
    motivo_erro = models.CharField("Motivo do erro", max_length=50, blank=True)
    valor_pdf = models.CharField("Valor extraído do PDF", max_length=20, blank=True)
    valor_portal = models.CharField("Valor exibido no portal EACE", max_length=20, blank=True)
    status_portal = models.CharField("Status do card no portal EACE", max_length=60, blank=True)
    pedido = models.CharField("Pedido", max_length=20, blank=True)
    tentativas = models.PositiveIntegerField("Tentativas", default=0)
    enfileirado_em = models.DateTimeField("Enfileirado em")
    executado_em = models.DateTimeField("Executado em", null=True, blank=True)
    etapa_atual = models.CharField("Etapa atual da RPA", max_length=100, blank=True)
    progresso_pct = models.PositiveSmallIntegerField("Progresso da RPA (%)", default=0)
    solicitado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        verbose_name="Solicitado por",
    )
    # ADR-009: robô que pegou o envio da fila (vazio = robô padrão do .env).
    robo = models.ForeignKey(
        # PROTECT: robô que já trabalhou é desativado, não excluído - um log
        # "Processando" sem robô seria tomado como órfão por engano.
        "core.RoboRpaEace", on_delete=models.PROTECT, null=True, blank=True,
        related_name="+", verbose_name="Robô",
    )
    # FEAT-061: prioridade individual (mesma regra do `LogRpaEace`).
    prioritario = models.BooleanField("Prioritário", default=False)
    priorizado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="+", verbose_name="Priorizado por",
    )
    priorizado_em = models.DateTimeField("Priorizado em", null=True, blank=True)
    criado_em = models.DateTimeField("Criado em", auto_now_add=True)

    class Meta:
        verbose_name = "Log da RPA EACE (MIP)"
        verbose_name_plural = "Logs da RPA EACE (MIP)"
        ordering = ["-criado_em"]

    def __str__(self):
        return f"{self.lote} - {self.get_resultado_display()}"

    @property
    def em_andamento(self):
        return self.resultado in (self.NA_FILA, self.PROCESSANDO)

    @property
    def ja_estava_no_portal(self):
        """Pedido do usuário (2026-09-29): "documento já enviado" (card do
        município não está mais Pendente) conta como enviado - o ícone
        fica desabilitado como no Sucesso, tentar de novo nunca daria certo.
        Só com o status do card lido: vazio foi o RPA que não leu o status
        (pedido 533, 2026-10-14, portal sem a linha "Status:") - pode
        tentar de novo."""
        return (
            self.resultado in (self.ERRO, self.ATENCAO)
            and self.motivo_erro == "documento_ja_enviado"
            and bool(self.status_portal)
        )

    @property
    def motivo_erro_legivel(self):
        from .validacao_nf_mip import mensagem_motivo

        if self.motivo_erro == "documento_ja_enviado" and self.status_portal:
            return f"O card do município no portal está \"{self.status_portal}\" (NF já enviada)."
        return mensagem_motivo(self.motivo_erro) if self.motivo_erro else ""


class BoletimBdo(models.Model):
    """Projeto > BDO (pedido do usuário, 2026-10-14): um Boletim de
    desempenho importado da planilha FR_XXXX que o cliente envia todo mês
    (faturamento das manutenções de RI e RE). Cada Boletim é independente
    e um número já importado é recusado (`apps.escolas.bdo.importar_planilha_bdo`)."""

    TIPO_RE = "RE"
    TIPO_RI = "RI"
    TIPO_CHOICES = [(TIPO_RE, "RE"), (TIPO_RI, "RI")]

    numero = models.CharField("Boletim de desempenho", max_length=30, unique=True)
    # Escolhido na importação (pedido do usuário, 2026-10-14); vazio só no
    # Boletim importado antes do campo existir.
    tipo = models.CharField("Tipo", max_length=2, choices=TIPO_CHOICES, blank=True)
    # Mês a que a planilha se refere, gravado no dia 1 (pedido do usuário,
    # 2026-10-14): obrigatório na importação, vazio só no Boletim importado
    # antes do campo existir - editável em "Administrador > Relatório BDO".
    mes_referencia = models.DateField("Mês de referência", null=True, blank=True)
    arquivo_nome = models.CharField("Arquivo", max_length=255, blank=True)
    # Planilha Pro rata do cliente enviada para o Boletim (pedido do usuário,
    # 2026-10-15) - vazio enquanto não foi enviada.
    pro_rata_arquivo = models.CharField("Arquivo Pro rata", max_length=255, blank=True)
    importado_em = models.DateTimeField("Importado em", auto_now=True)
    importado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+",
    )

    class Meta:
        ordering = ["-importado_em"]
        verbose_name = "Boletim BDO"
        verbose_name_plural = "Boletins BDO"

    def __str__(self):
        return self.numero


class MunicipioBdo(models.Model):
    """Uma linha da planilha FR_XXXX: os valores são do município inteiro
    naquele Boletim, não de cada INEP. Os 4 valores de composição aceitam
    vazio só por causa do Boletim importado antes deles existirem."""

    boletim = models.ForeignKey(BoletimBdo, on_delete=models.CASCADE, related_name="municipios")
    municipio = models.CharField("Município", max_length=120)
    uf = models.CharField("UF", max_length=2)
    valor_servicos = models.DecimalField("Valor serviços", max_digits=14, decimal_places=2, null=True, blank=True)
    valor_creditos = models.DecimalField("Valor créditos", max_digits=14, decimal_places=2, null=True, blank=True)
    valor_descontos = models.DecimalField("Valor descontos", max_digits=14, decimal_places=2, null=True, blank=True)
    valor_descontos_proporcionais = models.DecimalField(
        "Valor descontos proporcionais", max_digits=14, decimal_places=2, null=True, blank=True,
    )
    valor_total = models.DecimalField("Valor total", max_digits=14, decimal_places=2)
    # Card do município na seção "Notas Fiscais" do Boletim no portal EACE
    # (pedido do usuário, 2026-10-16), lido pela `LeituraEaceBdo` - vazio
    # antes da 1ª leitura ou quando o portal não tem card do município.
    status_eace = models.CharField("Status EACE", max_length=60, blank=True)
    valor_eace = models.DecimalField(
        "Valor total a ser emitido (EACE)", max_digits=14, decimal_places=2, null=True, blank=True,
    )
    arquivo_nf_eace = models.CharField("Arquivo da Nota Fiscal (EACE)", max_length=255, blank=True)
    eace_lido_em = models.DateTimeField("Lido do EACE em", null=True, blank=True)

    CAMPOS_VALORES = (
        "valor_servicos", "valor_creditos", "valor_descontos", "valor_descontos_proporcionais", "valor_total",
    )

    class Meta:
        ordering = ["uf", "municipio"]

    def __str__(self):
        return f"{self.municipio}/{self.uf}"

    @property
    def valores_em_ordem(self):
        """Os 5 valores na ordem das colunas do grid do BDO."""
        return [getattr(self, campo) for campo in self.CAMPOS_VALORES]


class InepBdo(models.Model):
    municipio_bdo = models.ForeignKey(MunicipioBdo, on_delete=models.CASCADE, related_name="ineps")
    inep = models.CharField("INEP", max_length=20, db_index=True)
    # "Ativado em" da planilha Pro rata do cliente para este Boletim
    # (pedido do usuário, 2026-10-15): só conferência com a Data de
    # Ativação do sistema. Vazio sem Pro rata ou INEP fora dela.
    ativado_em_cliente = models.DateField("Ativado em (cliente)", null=True, blank=True)
    # "Dias Descontados" e "Valor" (o desconto) da mesma Pro rata (pedido do
    # usuário, 2026-10-15), para conferir com o desconto do sistema.
    dias_descontados_cliente = models.PositiveSmallIntegerField("Dias descontados (cliente)", null=True, blank=True)
    valor_desconto_cliente = models.DecimalField(
        "Desconto (cliente)", max_digits=14, decimal_places=2, null=True, blank=True,
    )
    # Status da divergência de data ou valor do INEP no Boletim (pedido do
    # usuário, 2026-10-15): Aprovado ou Contestado; vazio = pendente, só
    # até o primeiro status ou quando o reenvio da Pro rata muda o dado do
    # cliente. Histórico em `LogStatusDivergenciaBdo`.
    STATUS_APROVADO = "APROVADO"
    STATUS_CONTESTADO = "CONTESTADO"
    STATUS_DIVERGENCIA_CHOICES = [
        (STATUS_APROVADO, "Aprovado"),
        (STATUS_CONTESTADO, "Contestado"),
    ]
    status_divergencia = models.CharField(
        "Status da divergência", max_length=12, choices=STATUS_DIVERGENCIA_CHOICES, blank=True,
    )
    status_divergencia_em = models.DateTimeField("Status da divergência em", null=True, blank=True)
    status_divergencia_por = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+",
    )

    class Meta:
        ordering = ["inep"]

    def __str__(self):
        return self.inep


class LeituraEaceBdo(models.Model):
    """Pedido do usuário (2026-10-16): 1 leitura, no portal EACE, dos cards
    de município da seção "Notas Fiscais" do Boletim (pedido = número do
    Boletim, `apps.integracoes.eace.rpa_bdo`, só leitura - nunca anexa
    nada). Grava Status, Valor e Arquivo da NF em cada `MunicipioBdo`.
    Botão "Atualizar do portal EACE" da tela BDO só enfileira - quem executa
    é o worker da fila do RPA EACE (`processar_fila_rpa_eace`), 1 por vez,
    quando não há envio de NF (RI/MIP) esperando."""

    NA_FILA = "na_fila"
    PROCESSANDO = "processando"
    SUCESSO = "sucesso"
    ERRO = "erro"
    STATUS_CHOICES = [
        (NA_FILA, "Na fila"),
        (PROCESSANDO, "Processando"),
        (SUCESSO, "Sucesso"),
        (ERRO, "Erro"),
    ]

    boletim = models.ForeignKey(BoletimBdo, on_delete=models.CASCADE, related_name="leituras_eace")
    status = models.CharField("Status", max_length=20, choices=STATUS_CHOICES, default=NA_FILA)
    solicitado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+",
    )
    criado_em = models.DateTimeField("Criado em", auto_now_add=True)
    iniciado_em = models.DateTimeField("Iniciado em", null=True, blank=True)
    finalizado_em = models.DateTimeField("Finalizado em", null=True, blank=True)
    motivo_erro = models.CharField("Motivo do erro", max_length=255, blank=True)
    etapa_atual = models.CharField("Etapa atual", max_length=100, blank=True)
    progresso_pct = models.PositiveSmallIntegerField("Progresso (%)", default=0)
    cards_lidos = models.PositiveIntegerField("Cards lidos", default=0)
    municipios_atualizados = models.PositiveIntegerField("Municípios atualizados", default=0)
    # Cards do portal sem município correspondente no Boletim importado
    # ("Município/UF", separados por vírgula) - para conferência.
    cards_sem_municipio = models.TextField("Cards sem município no Boletim", blank=True)

    class Meta:
        verbose_name = "Leitura EACE do BDO"
        verbose_name_plural = "Leituras EACE do BDO"
        ordering = ["-criado_em"]

    def __str__(self):
        return f"Leitura EACE do Boletim {self.boletim_id} - {self.get_status_display()}"

    @property
    def em_andamento(self):
        return self.status in (self.NA_FILA, self.PROCESSANDO)


class LogStatusDivergenciaBdo(models.Model):
    """Log do status da divergência de um INEP no BDO (pedido do usuário,
    2026-10-15): cada troca de status (um a um ou em massa) e o status
    retirado pelo reenvio da Pro rata, com as datas e valores comparados
    naquele momento. Guarda Boletim e INEP em texto para o log ficar mesmo
    sem o `InepBdo`."""

    ACAO_ALTERADO = "ALTERADO"
    ACAO_RETIRADO_PRO_RATA = "RETIRADO_PRO_RATA"
    ACAO_CHOICES = [
        (ACAO_ALTERADO, "Status alterado"),
        (ACAO_RETIRADO_PRO_RATA, "Status retirado pelo reenvio da Pro rata"),
    ]

    inep_bdo = models.ForeignKey(
        InepBdo, on_delete=models.SET_NULL, null=True, blank=True, related_name="logs_status_divergencia",
    )
    boletim = models.CharField("Boletim de desempenho", max_length=30)
    inep = models.CharField("INEP", max_length=20, db_index=True)
    acao = models.CharField("Ação", max_length=20, choices=ACAO_CHOICES)
    status_anterior = models.CharField(
        "Status anterior", max_length=12, choices=InepBdo.STATUS_DIVERGENCIA_CHOICES, blank=True,
    )
    status = models.CharField("Status", max_length=12, choices=InepBdo.STATUS_DIVERGENCIA_CHOICES, blank=True)
    em_massa = models.BooleanField("Em massa", default=False)
    data_ativacao = models.DateField("Data de ativação", null=True, blank=True)
    ativado_em_cliente = models.DateField("Ativado em (cliente)", null=True, blank=True)
    valor_desconto_sistema = models.DecimalField(
        "Desconto (sistema)", max_digits=14, decimal_places=2, null=True, blank=True,
    )
    valor_desconto_cliente = models.DecimalField(
        "Desconto (cliente)", max_digits=14, decimal_places=2, null=True, blank=True,
    )
    usuario = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    criado_em = models.DateTimeField("Em", auto_now_add=True)

    class Meta:
        ordering = ["-criado_em", "-pk"]
        verbose_name = "Log de status de divergência BDO"
        verbose_name_plural = "Logs de status de divergência BDO"

    def __str__(self):
        return f"{self.boletim}/{self.inep} {self.status_anterior or '-'} -> {self.status or '-'}"


class PrimeiroFaturamentoInep(models.Model):
    """Data do 1º faturamento da manutenção recorrente de um INEP em cada
    tipo de Boletim (pedido do usuário, 2026-10-15), coluna da planilha de
    Medição. Fica por INEP porque o cliente separa o município em linhas
    por data. Os INEPs da MEDIÇÃO 05 (Boletim 3657) vêm dela; INEP novo
    recebe a data em que a Medição é gerada e a mantém nos meses seguintes."""

    tipo = models.CharField("Tipo", max_length=2, choices=BoletimBdo.TIPO_CHOICES)
    inep = models.CharField("INEP", max_length=20)
    data = models.DateField("1º faturamento")
    criado_em = models.DateTimeField("Criado em", auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["tipo", "inep"], name="primeiro_faturamento_inep_unico")]
        verbose_name = "1º faturamento de INEP"
        verbose_name_plural = "1º faturamento de INEPs"

    def __str__(self):
        return f"{self.tipo} {self.inep}: {self.data:%d/%m/%Y}"


class MedicaoBdo(models.Model):
    """Planilha de Medição de um Boletim, gerada pelo modal Recebíveis
    (pedido do usuário, 2026-10-15). O número é sequencial por tipo e
    criado pelo sistema; gerar de novo o mesmo Boletim mantém o número."""

    boletim = models.OneToOneField(BoletimBdo, on_delete=models.CASCADE, related_name="medicao")
    tipo = models.CharField("Tipo", max_length=2, choices=BoletimBdo.TIPO_CHOICES)
    numero = models.PositiveIntegerField("Nº da medição")
    gerada_em = models.DateTimeField("Gerada em", auto_now=True)
    gerada_por = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+",
    )
    # O que entrou na última geração (melhoria do BDO, 2026-11-13): a tela
    # mostra a Medição já gerada e o Recebíveis avisa antes de gerar de novo.
    valor_total = models.DecimalField("Valor total", max_digits=14, decimal_places=2, null=True, blank=True)
    quantidade_municipios = models.PositiveIntegerField("Municípios", default=0)
    quantidade_ineps = models.PositiveIntegerField("INEPs", default=0)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["tipo", "numero"], name="medicao_bdo_numero_unico")]
        verbose_name = "Medição BDO"
        verbose_name_plural = "Medições BDO"

    def __str__(self):
        return f"MEDIÇÃO {self.numero:02d} - {self.boletim}"


def _caminho_remessa_nf_bdo(instancia, nome):
    return f"bdo/remessas/{timezone.localdate():%Y/%m}/{nome}"


def _caminho_nf_bdo(instancia, nome):
    return f"bdo/notas/{timezone.localdate():%Y/%m}/{nome}"


class RemessaNfBdo(models.Model):
    """Pedido do usuário (2026-11-13): o .zip/.rar de Notas Fiscais do BDO
    que o financeiro devolve (uma NFCom por município, de RE e de RI). Cada
    PDF de dentro vira 1 `NotaFiscalBdo`, ligada ao Boletim pelo "CODIGO
    DE LIBERACAO" e ao município pelo "UF <MUNICIPIO>/<UF>" + o valor do
    card no portal EACE (`apps.escolas.nf_bdo`)."""

    arquivo = models.FileField("Arquivo", upload_to=_caminho_remessa_nf_bdo, max_length=500)
    nome_original = models.CharField("Nome do arquivo", max_length=255)
    enviado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+",
    )
    enviado_em = models.DateTimeField("Enviado em", auto_now_add=True)
    resumo = models.JSONField("Resumo da leitura", default=dict, blank=True)
    # Leitura em segundo plano (2026-11-16): ler as ~285 NFs na hora do envio passava de 60 s e o servidor
    # respondia 504. O envio só guarda o arquivo; a leitura roda depois e a tela acompanha.
    LENDO = "lendo"
    CONCLUIDA = "concluida"
    ERRO = "erro"
    SITUACAO_CHOICES = [(LENDO, "Lendo as NFs"), (CONCLUIDA, "Lida"), (ERRO, "Erro")]
    situacao = models.CharField("Situação", max_length=10, choices=SITUACAO_CHOICES, default=CONCLUIDA)
    erro = models.CharField("Erro da leitura", max_length=500, blank=True)
    concluida_em = models.DateTimeField("Leitura terminada em", null=True, blank=True)

    class Meta:
        ordering = ["-enviado_em"]
        verbose_name = "Remessa de NFs do BDO"
        verbose_name_plural = "Remessas de NFs do BDO"

    def __str__(self):
        return self.nome_original


class NotaFiscalBdo(models.Model):
    """Uma NF (PDF) de uma `RemessaNfBdo`: o que foi lido dela, o município
    do Boletim a que pertence e o envio ao portal EACE pelo robô
    (`rpa_bdo.anexar_pdf_bdo`, na fila do RPA EACE). Só fica "Pronta" quando
    o município da NF e o valor do card concordam; senão espera a decisão
    do usuário (`DIVERGENTE`/`SEM_MUNICIPIO`)."""

    PRONTA = "pronta"
    DIVERGENTE = "divergente"
    SEM_MUNICIPIO = "sem_municipio"
    FORA_DO_BOLETIM = "fora_do_boletim"
    JA_NO_PORTAL = "ja_no_portal"
    NA_FILA = "na_fila"
    PROCESSANDO = "processando"
    ANEXADA = "anexada"
    ERRO = "erro"
    DESCARTADA = "descartada"
    SITUACAO_CHOICES = [
        (PRONTA, "Pronta para enviar"),
        (DIVERGENTE, "Divergente: decidir"),
        (SEM_MUNICIPIO, "Sem município: decidir"),
        (FORA_DO_BOLETIM, "Boletim não importado"),
        (JA_NO_PORTAL, "Card já com NF no portal"),
        (NA_FILA, "Na fila do robô"),
        (PROCESSANDO, "Anexando no portal"),
        (ANEXADA, "Anexada no portal"),
        (ERRO, "Erro no envio"),
        (DESCARTADA, "Descartada"),
    ]
    # Ainda não foi para o portal: a mesma NF numa remessa nova substitui.
    SITUACOES_ABERTAS = (PRONTA, DIVERGENTE, SEM_MUNICIPIO, FORA_DO_BOLETIM, JA_NO_PORTAL, ERRO)

    remessa = models.ForeignKey(RemessaNfBdo, on_delete=models.CASCADE, related_name="notas")
    boletim = models.ForeignKey(
        BoletimBdo, on_delete=models.CASCADE, null=True, blank=True, related_name="notas_fiscais",
    )
    municipio_bdo = models.ForeignKey(
        MunicipioBdo, on_delete=models.SET_NULL, null=True, blank=True, related_name="notas_fiscais",
    )
    arquivo = models.FileField("PDF", upload_to=_caminho_nf_bdo, max_length=500)
    nome_arquivo = models.CharField("Nome do PDF", max_length=255)
    numero_nf = models.CharField("Nº da NF", max_length=20, blank=True, db_index=True)
    valor = models.DecimalField("Valor da NF", max_digits=14, decimal_places=2, null=True, blank=True)
    # Como veio escrito na NF ("CODIGO DE LIBERACAO 3657 UF ITOBI/SP").
    boletim_lido = models.CharField("Boletim na NF", max_length=30, blank=True)
    municipio_lido = models.CharField("Município na NF", max_length=120, blank=True)
    uf_lida = models.CharField("UF na NF", max_length=2, blank=True)
    situacao = models.CharField("Situação", max_length=20, choices=SITUACAO_CHOICES, default=SEM_MUNICIPIO)
    motivo = models.CharField("Motivo", max_length=500, blank=True)
    # "texto" (município e valor concordam), "manual" (escolhido na tela)
    ligada_por = models.CharField("Ligada por", max_length=10, blank=True)
    decidido_por = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+",
    )
    decidido_em = models.DateTimeField("Decidido em", null=True, blank=True)
    enfileirado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+",
    )
    enfileirado_em = models.DateTimeField("Enfileirado em", null=True, blank=True)
    iniciado_em = models.DateTimeField("Iniciado em", null=True, blank=True)
    finalizado_em = models.DateTimeField("Finalizado em", null=True, blank=True)
    etapa_atual = models.CharField("Etapa atual", max_length=100, blank=True)
    progresso_pct = models.PositiveSmallIntegerField("Progresso (%)", default=0)
    # Robô que anexou (ADR-009, robôs em paralelo) - o painel da TV mostra quem está trabalhando.
    robo = models.ForeignKey("core.RoboRpaEace", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    motivo_erro = models.CharField("Motivo do erro", max_length=60, blank=True)
    status_portal = models.CharField("Status do card no portal", max_length=60, blank=True)
    # FEAT-061 (ampliação, pedido do usuário, 2026-12-11): prioridade individual, como no RI e no MIP.
    prioritario = models.BooleanField("Prioritário", default=False)
    priorizado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="+", verbose_name="Priorizado por",
    )
    priorizado_em = models.DateTimeField("Priorizado em", null=True, blank=True)
    criado_em = models.DateTimeField("Criado em", auto_now_add=True)

    class Meta:
        ordering = ["boletim_id", "municipio_bdo__uf", "municipio_bdo__municipio", "numero_nf"]
        verbose_name = "NF do BDO"
        verbose_name_plural = "NFs do BDO"

    def __str__(self):
        return f"NF {self.numero_nf or self.nome_arquivo} - {self.municipio_bdo or self.municipio_lido}"

    @property
    def valor_card(self):
        """Valor do card do município no portal (ou o da planilha, se ainda não lido)."""
        if not self.municipio_bdo:
            return None
        municipio = self.municipio_bdo
        return municipio.valor_eace if municipio.valor_eace is not None else municipio.valor_total

    @property
    def valor_confere(self):
        return self.valor is not None and self.valor_card is not None and self.valor == self.valor_card
