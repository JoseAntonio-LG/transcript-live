"""O retrato de apresentação: um estado, dois leitores (T008, data-model.md § 1–4).

A spec é explícita: *"É o mesmo retrato que hoje alimenta o texto de apoio do ícone; a
janela é outro leitor dele, não uma segunda fonte da verdade."* Este módulo é essa frase em
código. O supervisor monta um `PresentationState` **uma vez por tique** e o entrega ao
ícone (por `tray_status()`) e à janela (pelo canal). É o que faz SC-046 — janela e ícone
coincidindo em 100% das verificações — sair por construção em vez de por revisão.

> **Invariante A — leitor, nunca autoridade.** Nada além do supervisor escreve este
> retrato, e ele nunca é lido de volta como fonte de verdade. A janela pode ficar sem ele
> (pipe quebrado) sem que a sessão mude de comportamento.

**Campos deliberadamente ausentes**: qualquer trecho de texto transcrito (FR-110, SC-050) e
qualquer credencial (FR-129, SC-050). A ausência é estrutural — o campo não existe, então
não há caminho pelo qual ele vaze para a tela ou para o canal. `tests/unit/test_presentation.py`
verifica isso sobre a lista de campos, para que acrescentar um campo proibido no futuro
quebre um teste em vez de vazar em silêncio.

**Este módulo atravessa o canal**: o `pickle` o importa no processo da janela para
reconstruir o retrato. Por isso ele não importa `session.py`, `capture/`, `transcribe/` nem
`archive/` — só `logging_setup`, que é folha. A derivação de `TrayStatus` importa `ui.tray`
**dentro da função**, e não no topo: aquele módulo arrasta Pillow, o filho nunca chama esta
função, e um import no topo puxaria a fronteira inteira para dentro dele.
"""

from __future__ import annotations

from dataclasses import dataclass, field, fields
from enum import Enum

from ..logging_setup import get_logger

log = get_logger("app.presentation")

MENOS_INFINITO = float("-inf")


# --- Máquina de estados do aplicativo (data-model.md § 6) ----------------------


class AppPhase(str, Enum):
    """O que o **aplicativo** está fazendo entre sessões.

    Distinta das duas que já existem: `SessionState` é o que está persistido em
    `session.json`, e `ControllerPhase` é o que o laço de **uma** sessão está vigiando.
    Esta descreve o intervalo entre sessões, que antes desta feature não existia — o
    programa nascia gravando e morria no fim da sessão.

    **Pausado não é fase**, é uma flag dentro de `GRAVANDO`, exatamente como `SessionState`
    já trata.
    """

    REPOUSO = "repouso"
    GRAVANDO = "gravando"
    TRANSCREVENDO = "transcrevendo"
    RESULTADO = "resultado"


#: Transições válidas de `AppPhase`, na ordem da tabela de data-model.md § 6.
#: `REPOUSO → REPOUSO` está aqui de propósito: é o caso de FR-103, em que o dispositivo
#: não está utilizável e a sessão **não** nasce.
VALID_APP_TRANSITIONS: dict[AppPhase, frozenset[AppPhase]] = {
    AppPhase.REPOUSO: frozenset({AppPhase.REPOUSO, AppPhase.GRAVANDO, AppPhase.TRANSCREVENDO}),
    AppPhase.GRAVANDO: frozenset({AppPhase.TRANSCREVENDO, AppPhase.RESULTADO, AppPhase.REPOUSO}),
    AppPhase.TRANSCREVENDO: frozenset(
        {AppPhase.RESULTADO, AppPhase.GRAVANDO, AppPhase.REPOUSO}
    ),
    AppPhase.RESULTADO: frozenset({AppPhase.REPOUSO, AppPhase.GRAVANDO, AppPhase.TRANSCREVENDO}),
}


# --- Avisos pendentes (data-model.md § 3) --------------------------------------


class NoticeKind(str, Enum):
    SESSAO_INTERROMPIDA = "sessao_interrompida"
    TRILHA_MUDA = "trilha_muda"
    ARQUIVAMENTO_FALHOU = "arquivamento_falhou"
    DIAGNOSTICO = "diagnostico"
    #: O veredito da verificação inicial de sinal (FR-125) vive no cabeçalho da janela, não
    #: num aviso: ele é contexto permanente da sessão em curso, e a condição *corrente* de
    #: cada trilha — que é o que precisa de destaque — já vem por `TRILHA_MUDA`. O membro
    #: fica aqui porque é o vocabulário de data-model.md § 3.
    VEREDITO_SINAL = "veredito_sinal"
    #: Desfecho de sessão que não pôde ocupar o estado de resultado porque outro desfecho
    #: ainda não foi visto (invariante B). A spec o lista em Key Entities: "desfecho de
    #: transcrição ainda não visto".
    DESFECHO = "desfecho"
    #: Motivo pelo qual uma ação pedida foi recusada (FR-103, FR-124). Não está na tabela
    #: de data-model.md porque ali o aviso é sobre estado do mundo; este é sobre um pedido
    #: que não pôde ser atendido, e FR-103/FR-124 exigem que o motivo fique à vista.
    ACAO_INDISPONIVEL = "acao_indisponivel"


class NoticeSeverity(str, Enum):
    INFO = "info"
    AVISO = "aviso"
    FALHA = "falha"


class NoticeAction(str, Enum):
    NENHUMA = "nenhuma"
    TRANSCREVER_SESSAO = "transcrever_sessao"
    ABRIR_PASTA = "abrir_pasta"


@dataclass(frozen=True)
class Notice:
    """Informação que precisa ser vista e não pode depender de notificação momentânea.

    > **Invariante C — um aviso persiste até deixar de ser verdade.** Não é descartado
    > pelo tempo nem por outro aviso ter chegado; sai quando a condição que o gerou some
    > (a sessão interrompida foi transcrita, a trilha voltou a ter sinal).
    """

    kind: NoticeKind
    severity: NoticeSeverity
    text: str
    session_id: str | None = None
    action: NoticeAction = NoticeAction.NENHUMA


# --- Resultado da transcrição (data-model.md § 2) ------------------------------


class ResultOutcome(str, Enum):
    PRONTA = "pronta"
    FALHOU = "falhou"
    DESCARTADA = "descartada"
    #: Encerrada sem transcritor disponível: o áudio está em disco e a sessão é retomável.
    #: Distinto de `FALHOU` porque nada falhou — a transcrição não foi tentada.
    AUDIO_PRESERVADO = "audio_preservado"


class ArchiveOutcome(str, Enum):
    ARQUIVADA = "arquivada"
    FALHOU = "falhou"
    NAO_CONFIGURADO = "nao_configurado"
    #: Não se aplica: a sessão não chegou a ter transcrição para arquivar.
    NAO_APLICAVEL = "nao_aplicavel"


@dataclass
class TranscriptionResult:
    """O desfecho de uma sessão, apresentado uma vez (FR-117..FR-120, FR-133).

    > **Invariante B — o desfecho é visto uma vez.** `seen` só passa a verdadeiro quando o
    > retrato foi entregue a uma janela **na tela**. Enquanto for falso, o resultado é
    > reapresentado na próxima abertura, mesmo depois de horas — e a janela **não** se
    > reabre sozinha para mostrá-lo (FR-133).
    """

    session_id: str
    outcome: ResultOutcome
    word_count: int = 0
    rung_reason: str | None = None
    archive: ArchiveOutcome = ArchiveOutcome.NAO_APLICAVEL
    transcript_path: str = ""
    session_root: str = ""
    discard_reason: str | None = None
    #: FR-119: uma falha de transcrição **não** perde a reunião. Falso só existiria se o
    #: áudio tivesse sido apagado, o que o invariante 3 da feature 001 impede.
    audio_preserved: bool = True
    seen: bool = False


# --- Visão do diagnóstico (data-model.md § 4) ---------------------------------


@dataclass(frozen=True)
class DiagnosticStep:
    """Projeção de `diagnostics.CheckResult`. Os valores de `status` são os de
    `CheckStatus` (`OK`, `FALHOU`, `AVISO`, `PENDENTE`), transportados como texto para não
    arrastar `diagnostics.py` — e com ele `config.py` — para dentro do processo da janela.
    """

    step: int
    name: str
    status: str
    detail: str = ""


@dataclass
class DiagnosticsView:
    """> **Invariante D — diagnóstico e gravação nunca coexistem.** Vale nos dois
    > sentidos: enquanto `running`, `START` está bloqueado; e fora da fase `REPOUSO`,
    > `RUN_DIAGNOSTICS` está bloqueado. O passo 7 carrega o modelo e ocupa VRAM, e
    > disputá-la com a reserva de D-11 durante uma reunião é o risco que SC-043 nomeia.
    """

    running: bool = False
    steps: list[DiagnosticStep] = field(default_factory=list)
    finished_at: str | None = None


# --- Detecção de trilha muda ao vivo (FR-105, SC-038) -------------------------

#: Por quanto tempo o nível precisa ficar no chão para a trilha ser declarada muda. Dois
#: segundos cabem folgado nos 5 s de SC-038 e são longos o bastante para não alarmar num
#: respiro entre frases.
LIVE_MUTE_SECONDS = 2.0

#: Limiar da detecção ao vivo, **muito mais baixo** que o dos 5 s iniciais (−75 dBFS em
#: `capture.signal_check`). A razão é que os dois testes respondem perguntas diferentes: o
#: inicial pergunta "este dispositivo está entregando som?" sobre uma janela de 5 s inteira
#: e pode se dar ao luxo da regra dos 95% dos blocos; este roda a cada tique, sobre o
#: último bloco lido, e um falso positivo aqui pinta a tela de vermelho no meio da reunião.
#: O piso de ruído medido do mic desta máquina é −78,4 dBFS no **mínimo** por bloco
#: (`signal_check`, § Recalibração); −90 dBFS fica abaixo dele com folga larga. Um
#: dispositivo mudo entrega zeros exatos → `-inf`, que satisfaz qualquer limiar.
LIVE_MUTE_DBFS = -90.0

#: Por quanto tempo o sinal precisa **se sustentar** para a trilha contar como viva.
#: Observado ao abrir o loopback numa máquina em silêncio: o WASAPI entrega um estouro
#: isolado de amostras não nulas antes de assentar em silêncio digital. Um único estouro
#: armava o rastreador, e dois segundos depois o painel dizia "SEM SINAL" nos primeiros
#: segundos da reunião — exatamente o alarme falso que `had_signal` existe para evitar.
#: Três quartos de segundo é mais longo que qualquer estouro de abertura e mais curto que
#: qualquer frase falada.
LIVE_SIGNAL_SECONDS = 0.75


class MuteTracker:
    """Diz se uma trilha está muda **agora**, não só nos primeiros 5 s.

    Existe porque FR-105 e SC-038 pedem coisa diferente do que a verificação inicial de
    sinal entrega. `session.signal_warning` é calculado uma vez, na janela de 5 s do começo
    da sessão, e é o veredito que FR-125 apresenta. Mas o cenário que originou a feature —
    *"microfone desligado por engano, fone trocado, dispositivo tomado por outro
    programa"* — acontece **no meio** da reunião, e um campo calculado no minuto zero não
    tem como reportá-lo.

    Por isso o retrato leva os dois: `signal_verdict`, que é o veredito inicial, e
    `mic_muted`/`system_muted`, que são a condição corrente. E como o ícone deriva do mesmo
    retrato, ele passa a mostrar a trilha muda no mesmo instante que a janela — sem o que
    SC-046 seria impossível de cumprir.

    **Exige sinal anterior**, e essa é a parte que evita alarme falso. O cenário 2 da US1 é
    literal: *"Given uma gravação em curso **com as duas trilhas recebendo som**, When uma
    das trilhas para de receber sinal, Then ... identifica qual trilha emudeceu"*. Uma
    trilha que ainda não recebeu som nenhum não emudeceu — ela está esperando. Sem essa
    condição, os dois casos mais comuns do dia a dia virariam alarme:

    - **Os primeiros segundos de qualquer reunião**: o loopback entrega silêncio digital
      (`-inf`, medido em J-06) até alguém falar, e o painel gritaria "SEM SINAL" no momento
      em que o usuário mais olha para ele.
    - **O repouso**: sem nada tocando, o áudio do sistema é legitimamente silêncio. É a
      mesma assimetria que `capture.signal_check` documenta e que faz `evaluate()` exigir
      `meeting_active` antes de alarmar sobre o loopback.

    Quem cobre "nasceu muda" é a verificação de 5 s que já existe — `session.signal_warning`,
    o veredito de FR-125 —, combinada com esta por `or` no supervisor. As duas juntas cobrem
    os dois casos sem que nenhuma precise adivinhar o da outra.

    Puro por desenho: recebe o instante e o nível, não consulta relógio nem dispositivo.
    """

    def __init__(
        self,
        *,
        window_seconds: float = LIVE_MUTE_SECONDS,
        threshold_dbfs: float = LIVE_MUTE_DBFS,
        signal_seconds: float = LIVE_SIGNAL_SECONDS,
    ) -> None:
        self._window = window_seconds
        self._threshold = threshold_dbfs
        self._signal_window = signal_seconds
        #: Instante em que o nível caiu ao chão e não voltou. Nulo = há sinal.
        self._silent_since: float | None = None
        #: Instante em que o sinal apareceu e não caiu desde então.
        self._signal_since: float | None = None
        #: Esta trilha já entregou som **sustentado**? Antes disso ela não pode "emudecer".
        self._had_signal = False

    def reset(self) -> None:
        """Esquece o histórico. Chamado quando a trilha deixa de ser observável."""
        self._silent_since = None
        self._signal_since = None
        self._had_signal = False

    @property
    def had_signal(self) -> bool:
        return self._had_signal

    def observe(self, dbfs: float, now: float) -> bool:
        """Registra o nível e devolve se a trilha está muda."""
        if dbfs > self._threshold:
            self._silent_since = None
            if self._signal_since is None:
                self._signal_since = now
            elif (now - self._signal_since) >= self._signal_window:
                self._had_signal = True
            return False

        self._signal_since = None
        if not self._had_signal:
            return False
        if self._silent_since is None:
            self._silent_since = now
            return False
        return (now - self._silent_since) >= self._window


# --- O retrato (data-model.md § 1) --------------------------------------------

#: Nomes que **não podem** existir neste retrato, em nenhuma variação. Não é uma lista de
#: boas intenções: `tests/unit/test_presentation.py` a confronta com os campos reais, então
#: acrescentar `transcript_text` ou `notion_token` aqui quebra um teste (FR-110, FR-129,
#: SC-050).
FORBIDDEN_FIELD_MARKERS = (
    "transcript_text",
    "transcricao",
    "texto",
    "segment",
    "trecho",
    "token",
    "secret",
    "segredo",
    "credential",
    "credencial",
    "password",
    "senha",
    "api_key",
)


@dataclass
class PresentationState:
    """Tudo que a janela e o ícone precisam saber, montado uma vez por tique.

    Completo a cada envio, **não incremental**: uma janela que acabou de subir pinta o
    estado certo com a primeira mensagem que receber, sem passar por estado intermediário
    incorreto (US1, cenário 6; contracts/window-ipc.md § Sentido descendente).
    """

    phase: AppPhase = AppPhase.REPOUSO
    recording: bool = False
    paused: bool = False
    recorded_seconds: float = 0.0
    mic_dbfs: float = MENOS_INFINITO
    system_dbfs: float = MENOS_INFINITO
    mic_muted: bool = False
    system_muted: bool = False
    #: Os medidores estão vivos? Falso em transcrição e com a janela escondida em repouso —
    #: e aí a janela mostra "—" em vez de um medidor no chão, que pareceria trilha muda.
    levels_live: bool = False
    #: Progresso da transcrição, `(feito, total)` em segundos (FR-116).
    progress: tuple[float, float] | None = None
    awaiting_stop_confirmation: bool = False
    stop_confirmation_expires_in: float | None = None
    #: Veredito da verificação inicial de sinal, em linguagem comum (FR-125).
    signal_verdict: str | None = None
    platform: str | None = None
    session_id: str | None = None
    hotkeys_available: bool = True
    result: TranscriptionResult | None = None
    notices: list[Notice] = field(default_factory=list)
    #: Id da sessão cuja transcrição está suspensa ou rodando em segundo plano (FR-131).
    pending_transcription: str | None = None
    #: Progresso da transcrição pendente, quando ela está rodando em segundo plano.
    pending_progress: tuple[float, float] | None = None
    diagnostics: DiagnosticsView | None = None
    #: A janela pode pedir uma gravação agora? Falso durante o diagnóstico (FR-124).
    can_start: bool = True
    #: A janela pode pedir o diagnóstico agora? Só em `REPOUSO` (FR-124, invariante D).
    can_run_diagnostics: bool = True
    always_on_top: bool = True
    app_name: str = "Transcript.Live"

    # --- derivação do ícone (FR-097, SC-046) ---------------------------------

    def tray_status(self, *, resume_hotkey: str = ""):  # noqa: ANN201 — ui.tray.TrayStatus
        """Deriva o `TrayStatus` deste retrato, preservando a forma de hoje (FR-097).

        O ícone não precisa saber de resultado, de avisos nem de diagnóstico — ele tem os
        estados dele e um texto de apoio de 128 caracteres, e é isso que continua tendo. O
        ícone, o formato do texto de apoio e o comportamento do menu para `gravando`,
        `pausado` e `transcrevendo` são **exatamente** os de hoje (FR-097). O que existe de
        novo é um quarto estado, `REPOUSO`, porque a fase é nova: reaproveitar o ícone de
        pausado para "nada sendo gravado" faria o texto de apoio dizer
        `PAUSADO em 00:00:00`, que é uma afirmação falsa sobre uma reunião que não existe.
        `RESULTADO` cai no mesmo estado — em nenhum dos dois há captura acontecendo.
        """
        # Import tardio e deliberado: `ui.tray` arrasta Pillow e pystray, e este módulo é
        # importado pelo processo da janela para desempacotar o retrato. Um import no topo
        # levaria a fronteira inteira para dentro do filho.
        from ..ui.tray import TrayState, TrayStatus

        if self.phase is AppPhase.TRANSCREVENDO:
            estado = TrayState.TRANSCREVENDO
        elif self.phase is AppPhase.GRAVANDO:
            estado = TrayState.PAUSADO if self.paused else TrayState.GRAVANDO
        else:
            estado = TrayState.REPOUSO

        return TrayStatus(
            state=estado,
            recorded_seconds=self.recorded_seconds,
            mic_dbfs=self.mic_dbfs,
            system_dbfs=self.system_dbfs,
            mic_muted=self.mic_muted,
            system_muted=self.system_muted,
            hotkeys_available=self.hotkeys_available,
            resume_hotkey=resume_hotkey,
            progress=self.progress or self.pending_progress,
            awaiting_stop_confirmation=self.awaiting_stop_confirmation,
        )

    # --- consultas de conveniência para a janela -----------------------------

    def notice_with_action(self, action: NoticeAction) -> Notice | None:
        """Primeiro aviso que oferece esta ação, ou nulo. FR-132: uma por vez."""
        for aviso in self.notices:
            if aviso.action is action:
                return aviso
        return None


def forbidden_fields() -> tuple[str, ...]:
    """Campos do retrato que casam com um marcador proibido. Deve ser sempre vazio.

    Usado pelo teste de FR-110/FR-129: a garantia de que transcrição e segredo não chegam à
    tela é **estrutural** (o campo não existe), e esta função é como isso se verifica.
    """
    encontrados: list[str] = []
    for campo in fields(PresentationState):
        nome = campo.name.lower()
        if any(marcador in nome for marcador in FORBIDDEN_FIELD_MARKERS):
            encontrados.append(campo.name)
    return tuple(encontrados)
