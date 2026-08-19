"""O residente: dono do tempo de vida do **aplicativo** (T014–T018, T028–T060, J-05).

Antes desta feature não existia "aplicativo": `cmd_gravar` criava a sessão, rodava o
controlador até ela acabar e saía. A 003 exige repouso antes e depois da sessão, e FR-131
exige que uma transcrição pendente atravesse a fronteira entre duas sessões. Nada disso cabe
no `SessionController` sem desfigurá-lo — ele é dono do tempo de vida de **uma** sessão, e
continua sendo exatamente isso.

A divisão, em uma linha: **o supervisor decide quando existe sessão; o controlador decide o
que acontece dentro dela.**

## Um retrato, dois leitores

Todo tique de 4 Hz monta **um** `PresentationState` e o entrega ao ícone e à janela. É o que
faz SC-046 sair por construção: não existe caminho pelo qual os dois discordem, porque não
existem dois retratos. E é por isso que o controlador recebe `tray=None` — quem pinta o
ícone agora é este módulo, com o retrato, e não ele. Deixar a bandeja no controlador teria um
efeito colateral fatal aqui: `SessionController._shutdown()` chama `tray.stop()`, e o ícone
morreria no fim da **primeira** sessão, quando ele tem de sobreviver ao aplicativo inteiro.

## Duas leituras de atributo privado, e por quê

`_awaiting_stop_until` e `_progress` do controlador são lidos daqui. A alternativa seria
acrescentar duas propriedades públicas àquela classe, e a tarefa T005 é explícita: a **única**
alteração no `SessionController` em toda esta feature é a extração de `step()`. Um atributo
lido de dentro do mesmo pacote é preço mais baixo que abrir a porta para "só uma
propriedadezinha a mais" no módulo mais crítico do projeto. Ambas estão marcadas no código.

## Comandos: nenhum caminho privilegiado (FR-114)

Janela, item de menu do ícone e atalho global chamam todos `submit()` deste objeto com o
mesmo `WindowCommand`. Os que são de sessão viram `session.Command` e vão para a **mesma**
fila do **mesmo** controlador. Não há caminho privilegiado porque não há segundo caminho.
"""

from __future__ import annotations

import os
import queue
import re
import threading
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable

from ..logging_setup import get_logger
from ..session import (
    STOP_CONFIRMATION_SECONDS,
    TICK_SECONDS,
    WORKER_JOIN_SECONDS,
    Command,
    ControllerPhase,
    InstanceLock,
    SessionRecord,
    SessionState,
    SignalWarning,
    TrackSource,
    monotonic,
)
from .commands import SESSION_COMMANDS, Request, WindowCommand
from .prefs import WindowPrefs
from .presentation import (
    VALID_APP_TRANSITIONS,
    AppPhase,
    ArchiveOutcome,
    DiagnosticsView,
    DiagnosticStep,
    MuteTracker,
    Notice,
    NoticeAction,
    NoticeKind,
    NoticeSeverity,
    PresentationState,
    ResultOutcome,
    TranscriptionResult,
)

log = get_logger("app.supervisor")

APP_NAME = "Transcript.Live"

#: Texto do veredito de sinal em linguagem comum (FR-125). Os valores de `SignalWarning`
#: são os mesmos que `ui.notify` já traduz; aqui a frase é mais curta porque a janela tem
#: espaço para o resto do contexto ao lado.
_VEREDITO = {
    None: "Mic e áudio do sistema com sinal.",
    SignalWarning.MIC_MUDO: "O microfone começou sem sinal.",
    SignalWarning.SYSTEM_MUDO: "O áudio do sistema começou sem sinal.",
    SignalWarning.AMBOS_MUDOS: "Nenhuma das duas fontes tinha sinal no início.",
}

#: Padrões de segredo do Notion, para a varredura defensiva de FR-129 sobre os detalhes do
#: diagnóstico. Nenhum `CheckResult` de hoje inclui o token — o passo 2 diz "token aceito
#: pela integração 'X'" —, mas o texto vem de outro módulo, e a janela é uma superfície
#: nova. Uma peneira aqui custa uma expressão regular e fecha o caminho para sempre.
_PADROES_SEGREDO = re.compile(r"\b(?:ntn_|secret_)[A-Za-z0-9]{8,}", re.IGNORECASE)


class NoDeviceAvailable(RuntimeError):
    """Nenhum dispositivo de áudio utilizável. Em `janela` **não é erro** (FR-103)."""


@dataclass
class StartedSession:
    """O que `SessionStarter` devolve: sessão nascida e controlador de pé."""

    controller: Any  # SessionController
    session: SessionRecord
    recorder: Any


class Supervisor:
    """Laço do aplicativo a 4 Hz. Uma volta = um comando, um tique, um retrato.

    O construtor recebe colaboradores já construídos, no mesmo idioma do
    `SessionController`: assim este módulo não importa `capture/` nem `pystray`, e a
    máquina de estados de `AppPhase` fica testável sem áudio, sem placa e sem janela
    (`tests/unit/test_supervisor.py`).
    """

    def __init__(
        self,
        settings,  # transcript_live.config.Settings
        *,
        session_starter: Callable[[], StartedSession],
        notifier,
        tray=None,
        hotkeys=None,
        window=None,
        idle_monitor=None,
        prefs: WindowPrefs | None = None,
        prefs_path: Path | None = None,
        show_event=None,
        archiver=None,
        diagnostics_runner: Callable[[Callable[[Any], None]], None] | None = None,
        recovery_scan: Callable[[], list] | None = None,
        pending_transcriber: Callable[[SessionRecord], Any] | None = None,
        opener: Callable[[Path], None] | None = None,
        app_name: str = APP_NAME,
        no_device_exit_code: int | None = None,
        recording_lock_factory: Callable[[], Any] | None = None,
    ) -> None:
        self.settings = settings
        self._starter = session_starter
        self._notifier = notifier
        self._tray = tray
        self._hotkeys = hotkeys
        self._window = window
        self._idle = idle_monitor
        self._prefs = prefs if prefs is not None else WindowPrefs()
        self._prefs_path = prefs_path
        self._show_event = show_event
        self._archiver = archiver
        self._diagnostics_runner = diagnostics_runner
        self._recovery_scan = recovery_scan
        self._pending_transcriber = pending_transcriber
        self._opener = opener or _abrir_no_explorer
        self._app_name = app_name
        #: Código de saída quando não há dispositivo utilizável, ou `None` para "não é erro".
        #: É a distinção de contracts/cli.md entre `gravar` (código 2) e `janela` (0, FR-103).
        self._no_device_exit_code = no_device_exit_code
        #: Injetável para que a máquina de estados seja testável: um mutex nomeado do
        #: Windows é global ao processo, e um teste que terminasse com o lock tomado faria o
        #: seguinte se recusar a gravar.
        self._recording_lock_factory = recording_lock_factory or InstanceLock

        self._queue: queue.Queue[Request] = queue.Queue()
        self._done = False
        self._exit_code = 0

        self._phase = AppPhase.REPOUSO
        self._controller = None
        self._session: SessionRecord | None = None
        self._recorder = None
        self._recording_lock: InstanceLock | None = None

        self._result: TranscriptionResult | None = None
        self._diagnostics: DiagnosticsView | None = None
        self._diag_thread: threading.Thread | None = None
        self._diag_lock = threading.Lock()

        #: Id da sessão cuja transcrição foi suspensa por FR-131 e ainda não voltou.
        self._pending_id: str | None = None
        #: Runner da transcrição que roda fora de uma gravação (FR-131 retomada, FR-132).
        self._pending: _PendingTranscription | None = None

        self._recovered: list = []
        self._sticky: list[Notice] = []
        self._window_shown = False
        self._quit_armed_until: float | None = None
        self._mute_mic = MuteTracker()
        self._mute_system = MuteTracker()

    # --- entrada de comandos -------------------------------------------------

    def submit(self, command: WindowCommand, payload: object = None) -> None:
        """Enfileira um pedido. Seguro de qualquer thread — é o que a bandeja usa."""
        self._queue.put(Request(command=command, payload=payload))

    def attach_tray(self, tray) -> None:  # noqa: ANN001 — ui.tray.TrayIcon
        """Ligação tardia deliberada, o mesmo padrão que `cmd_gravar` já usava.

        O ícone precisa do supervisor para enfileirar comandos, e o supervisor precisa do
        ícone para pintar o retrato. Construir os dois e cruzar as referências é mais honesto
        que uma fábrica que esconderia exatamente o mesmo ciclo.
        """
        self._tray = tray

    def attach_hotkeys(self, hotkeys) -> None:  # noqa: ANN001 — ui.hotkeys.HotkeyManager
        self._hotkeys = hotkeys

    def submit_hotkey(self, nome: str) -> None:
        """Adapta o nome do atalho global registrado para um comando (FR-098).

        Os dois atalhos só têm sentido durante uma gravação. Fora dela são ignorados com
        registro no log, em vez de "quase" fazerem algo: um `Ctrl+Alt+Shift+Z` que
        encerrasse o aplicativo em repouso seria uma surpresa sem pedido nenhum.
        """
        mapa = {"pausar": WindowCommand.TOGGLE_PAUSE, "encerrar": WindowCommand.STOP_REQUEST}
        comando = mapa.get(nome)
        if comando is None:
            log.warning("atalho desconhecido acionado: %s", nome)
            return
        self.submit(comando)

    # --- laço ----------------------------------------------------------------

    def run(self) -> int:
        """Bloqueia até o aplicativo encerrar. Devolve o código de saída."""
        self._startup()
        try:
            while not self._done:
                self._step()
        finally:
            self._teardown()
        return self._exit_code

    def _startup(self) -> None:
        log.info("supervisor iniciado na fase %s", self._phase.value)
        self._rescan_interrupted()
        if self._tray is not None:
            self._tray.start()
        if self._hotkeys is not None and not self._hotkeys.start():
            log.warning(
                "atalho(s) indisponível(is): %s — o controle segue pela janela e pelo ícone",
                self._hotkeys.describe_failures(),
            )
        if self._window is not None:
            self._window.spawn(self._prefs)

    def _step(self) -> None:
        self._drain(block=True)
        self._poll_window()
        self._drain(block=False)
        self._poll_show_event()
        self._advance()
        self._publish()

    def _drain(self, *, block: bool) -> None:
        """Consome a fila. A espera de um tique acontece aqui — é o relógio do laço."""
        if block:
            try:
                self._handle(self._queue.get(timeout=TICK_SECONDS))
            except queue.Empty:
                pass
        while True:
            try:
                self._handle(self._queue.get_nowait())
            except queue.Empty:
                return

    def _poll_window(self) -> None:
        if self._window is None:
            return
        for pedido in self._window.poll():
            self._handle(pedido)

    def _poll_show_event(self) -> None:
        """FR-094: a segunda instância acionou o evento; traga a janela para a frente.

        Medido em J-11: 0,25 s do `SetEvent` até aqui — um tique. E **sem alterar o estado
        da sessão corrente**, que é a outra metade do requisito.
        """
        if self._show_event is None or not self._show_event.consume():
            return
        log.info("pedido de mostrar a janela recebido de uma segunda instância")
        self._mostrar_janela()

    # --- despacho de comandos ------------------------------------------------

    def _handle(self, pedido: Request) -> None:
        comando = pedido.command
        try:
            if comando in SESSION_COMMANDS:
                self._forward_to_controller(comando)
                return
            atendente = _DESPACHO.get(comando)
            if atendente is None:
                log.warning("comando sem tratamento: %s", comando.value)
                return
            atendente(self, pedido.payload)
        except Exception:
            # Um comando que levanta não pode derrubar o laço: o laço é o que mantém a
            # gravação viva. Mesmo raciocínio de `_drain_transcriber` no controlador.
            log.exception("comando %s falhou", comando.value)

    def _forward_to_controller(self, comando: WindowCommand) -> None:
        """A tradução de FR-114: um dicionário, e a **mesma** fila do mesmo controlador."""
        if self._controller is None:
            log.debug("comando %s ignorado: não há sessão", comando.value)
            return
        traducao = {
            WindowCommand.TOGGLE_PAUSE: Command.TOGGLE_PAUSE,
            WindowCommand.STOP_REQUEST: Command.STOP_REQUEST,
        }
        self._controller.submit(traducao[comando])

    # --- comandos de aplicativo ----------------------------------------------

    def _cmd_start(self, _payload: object = None) -> None:
        """FR-099 e FR-131. A ordem das quatro etapas abaixo é a parte que importa."""
        if self._diagnostics is not None and self._diagnostics.running:
            # Invariante D, primeiro sentido: o passo 7 carrega o modelo e ocupa VRAM.
            self._avisar_indisponivel(
                "O diagnóstico está em andamento e ocupa a placa. A gravação começa quando "
                "ele terminar."
            )
            return
        if self._phase is AppPhase.GRAVANDO:
            log.info("START ignorado: já existe gravação em curso")
            return

        # 1. FR-131: a transcrição em curso é suspensa **antes** de a captura começar.
        self._suspender_transcricao()
        # 2. T034: o monitor de repouso para **antes** de `DualRecorder.start()`. Não é boa
        #    intenção — J-06 mediu que o mesmo microfone aceita duas aberturas simultâneas,
        #    então a corrida não falha: ela dobra o custo em silêncio.
        self._parar_repouso("início de gravação")
        # 3. O mutex de gravação é tomado aqui, junto da captura, e liberado no fim **dela**
        #    (RJ-05). O mutex do aplicativo é outro e continua tomado o tempo todo.
        if not self._tomar_mutex_de_gravacao():
            return

        try:
            iniciada = self._starter()
        except NoDeviceAvailable as erro:
            self._sem_dispositivo(erro)
            return
        except Exception as erro:  # noqa: BLE001 — nascer sessão não pode derrubar o app
            log.exception("não foi possível iniciar a gravação")
            self._soltar_mutex_de_gravacao()
            self._avisar_indisponivel(f"Não foi possível iniciar a gravação: {erro}")
            return

        # 4. A sessão nasceu. Daqui em diante quem manda nela é o controlador.
        self._controller = iniciada.controller
        self._session = iniciada.session
        self._recorder = iniciada.recorder
        self._controller.start_transcriber()
        self._mute_mic.reset()
        self._mute_system.reset()
        self._limpar_sticky(NoticeKind.ACAO_INDISPONIVEL)
        self._limpar_sticky(NoticeKind.ARQUIVAMENTO_FALHOU)
        # Invariante B: um desfecho que ninguém viu não desaparece porque a reunião seguinte
        # começou. Ele desce para aviso, que persiste, em vez de sumir com a fase.
        if self._result is not None and not self._result.seen:
            self._pregar(
                Notice(
                    kind=NoticeKind.DESFECHO,
                    severity=NoticeSeverity.INFO,
                    text=self._resumo_curto(self._result),
                    session_id=self._result.session_id,
                    action=NoticeAction.ABRIR_PASTA,
                )
            )
        self._result = None
        self._diagnostics = None
        self._transicionar(AppPhase.GRAVANDO)
        log.info("gravação iniciada: sessão %s", iniciada.session.session_id)

    def _cmd_show_window(self, _payload: object = None) -> None:
        """FR-095: o menu do ícone é de onde a janela volta depois de fechada."""
        self._mostrar_janela()

    def _cmd_window_shown(self, _payload: object = None) -> None:
        if self._window_shown:
            return
        self._window_shown = True
        log.info("janela na tela")
        self._talvez_iniciar_repouso()

    def _cmd_window_hidden(self, _payload: object = None) -> None:
        if not self._window_shown:
            return
        self._window_shown = False
        log.info("janela escondida ou minimizada")
        # FR-101: fora de uma gravação, nenhum dispositivo de captura fica aberto.
        self._parar_repouso("janela escondida")

    def _cmd_set_always_on_top(self, payload: object = None) -> None:
        self._prefs = replace(self._prefs, always_on_top=bool(payload))
        self._prefs.save(self._prefs_path)

    def _cmd_set_geometry(self, payload: object = None) -> None:
        if not (isinstance(payload, (tuple, list)) and len(payload) == 4):
            log.warning("geometria inválida recebida da janela: %r", payload)
            return
        x, y, largura, altura = (int(v) for v in payload)
        self._prefs = replace(self._prefs, x=x, y=y, width=largura, height=altura)
        self._prefs.save(self._prefs_path)

    def _cmd_run_diagnostics(self, _payload: object = None) -> None:
        """FR-123 e FR-124. Roda numa thread do núcleo, não na thread de controle."""
        if self._phase is not AppPhase.REPOUSO:
            # Invariante D, segundo sentido. É a metade do requisito que é fácil esquecer:
            # bloquear gravar durante o diagnóstico é intuitivo; bloquear o diagnóstico
            # durante a reunião é o que protege a reunião.
            self._avisar_indisponivel(
                "O diagnóstico carrega o modelo de transcrição e ocuparia a placa de vídeo. "
                "Disponível só quando nada está sendo gravado ou transcrito."
            )
            return
        if self._diag_thread is not None and self._diag_thread.is_alive():
            return
        if self._diagnostics_runner is None:
            self._avisar_indisponivel("O diagnóstico não está disponível nesta instalação.")
            return

        self._diagnostics = DiagnosticsView(running=True, steps=[])
        self._limpar_sticky(NoticeKind.DIAGNOSTICO)
        self._limpar_sticky(NoticeKind.ACAO_INDISPONIVEL)
        self._diag_thread = threading.Thread(
            target=self._rodar_diagnostico, name="diagnostico", daemon=True
        )
        self._diag_thread.start()
        log.info("diagnóstico iniciado a pedido da janela")

    def _cmd_transcribe_session(self, payload: object = None) -> None:
        """FR-132: **um único acionamento** transcreve a mais recente aproveitável.

        Uma por vez e sem lista navegável — a janela de histórico continua fora de escopo.
        O `payload` vem do aviso e é conferido contra a varredura: um aviso velho apontando
        para uma sessão que já foi transcrita não deve disparar nada.
        """
        aproveitaveis = [r for r in self._recovered if r.usable]
        if not aproveitaveis:
            self._avisar_indisponivel("Não há sessão interrompida aproveitável em disco.")
            return
        alvo = aproveitaveis[0]
        if payload and str(payload) != alvo.session.session_id:
            log.info(
                "pedido de transcrever %s ignorado: a mais recente aproveitável é %s",
                payload,
                alvo.session.session_id,
            )
        if self._phase is not AppPhase.REPOUSO:
            self._avisar_indisponivel(
                "A transcrição da sessão interrompida começa quando a reunião em curso "
                "terminar."
            )
            return
        if self._pending_id is not None and self._pending_id != alvo.session.session_id:
            # FR-132: uma por vez. E a que já estava na fila é uma transcrição suspensa por
            # FR-131 — trocá-la por esta a abandonaria em silêncio.
            self._avisar_indisponivel(
                f"A transcrição da sessão {self._pending_id} está na frente. Esta começa "
                "quando aquela terminar."
            )
            return
        self._pending_id = alvo.session.session_id
        self._iniciar_pendente()

    def _cmd_open_transcript(self, _payload: object = None) -> None:
        """FR-118 e SC-047: **uma única ação** do resultado até o arquivo."""
        if self._result is None or not self._result.transcript_path:
            return
        self._opener(Path(self._result.transcript_path))

    def _cmd_open_folder(self, payload: object = None) -> None:
        raiz = self._raiz_para_abrir(payload)
        if raiz is None:
            return
        self._opener(raiz)

    def _cmd_dismiss_result(self, _payload: object = None) -> None:
        """FR-121: do resultado ao repouso, sem reiniciar o aplicativo."""
        if self._result is not None:
            self._result.seen = True
        self._result = None
        if self._phase is AppPhase.RESULTADO:
            self._transicionar(AppPhase.REPOUSO)
            self._talvez_iniciar_repouso()

    def _cmd_quit(self, _payload: object = None) -> None:
        """FR-096 e SC-042: encerrar o aplicativo tem a mesma assimetria de atrito.

        Sem gravação, encerra direto — não há reunião a perder. Com gravação em curso, o
        primeiro acionamento **arma** a confirmação por seis segundos e não encerra nada.
        Encerrar o aplicativo não pode custar uma reunião por um clique só.
        """
        if not self._gravando():
            log.info("encerramento do aplicativo pedido em repouso")
            self._done = True
            return

        agora = monotonic()
        if self._quit_armed_until is not None and agora <= self._quit_armed_until:
            self._quit_armed_until = None
            log.info("encerramento do aplicativo confirmado com gravação em curso")
            self._encerrar_sessao_para_sair()
            self._done = True
            return

        self._quit_armed_until = agora + STOP_CONFIRMATION_SECONDS
        self._notifier.quit_requested()
        self._marcar_quit_pendente(True)
        log.info(
            "encerramento do aplicativo pedido — aguardando confirmação por %.0f s",
            STOP_CONFIRMATION_SECONDS,
        )

    # --- avanço do estado ----------------------------------------------------

    def _advance(self) -> None:
        self._expirar_confirmacao_de_quit()
        self._avancar_controlador()
        self._avancar_pendente()
        self._avancar_diagnostico()

    def _avancar_controlador(self) -> None:
        controlador = self._controller
        if controlador is None:
            return

        controlador.step(0.0)
        fase = controlador.phase

        if fase is ControllerPhase.GRAVANDO:
            self._transicionar(AppPhase.GRAVANDO)
            return

        # A captura parou: o mutex de gravação é liberado aqui, no fim **dela**, e não no
        # fim do aplicativo (RJ-05). É o que permite duas sessões seguidas no mesmo
        # residente sem que a segunda se recuse a nascer.
        self._soltar_mutex_de_gravacao()

        if fase is ControllerPhase.TRANSCREVENDO:
            self._transicionar(AppPhase.TRANSCREVENDO)
            return

        # ENCERRADO: a sessão acabou de vez. Monta o desfecho e devolve o aplicativo ao
        # ciclo — sem reiniciar nada (FR-121).
        sessao = controlador.session
        self._controller = None
        self._recorder = None
        self._mute_mic.reset()
        self._mute_system.reset()
        self._concluir_sessao(sessao)

    def _concluir_sessao(self, sessao: SessionRecord) -> None:
        resultado = self._montar_resultado(sessao)
        self._registrar_desfecho(resultado)
        self._rescan_interrupted()
        # FR-131: a transcrição suspensa retoma agora, e não quando o usuário concluir a
        # etapa do resultado. Esperar por uma ação humana poderia deixá-la parada por horas
        # — e ela é uma reunião inteira à espera de virar texto.
        if self._pending_id is not None and self._pending is None:
            self._iniciar_pendente()

    def _avancar_pendente(self) -> None:
        """Drena o transcritor da sessão que não está sendo gravada (FR-131, FR-132)."""
        pendente = self._pending
        if pendente is None:
            return
        terminou = pendente.poll(self.settings, on_archive=self._arquivar)
        if not terminou:
            if self._phase is AppPhase.REPOUSO:
                self._transicionar(AppPhase.TRANSCREVENDO)
            return

        sessao = pendente.session
        pendente.join()
        self._pending = None
        if self._pending_id == sessao.session_id:
            self._pending_id = None
        self._rescan_interrupted()
        self._registrar_desfecho(self._montar_resultado(sessao))

    def _avancar_diagnostico(self) -> None:
        visao = self._diagnostics
        if visao is None or not visao.running:
            return
        if self._diag_thread is not None and self._diag_thread.is_alive():
            return
        with self._diag_lock:
            visao.running = False
            visao.finished_at = _agora_hms()
            passos = list(visao.steps)
        self._diag_thread = None

        falhas = [p for p in passos if p.status == "FALHOU"]
        avisos = [p for p in passos if p.status == "AVISO"]
        if falhas:
            severidade, texto = (
                NoticeSeverity.FALHA,
                f"Diagnóstico: {len(falhas)} falha(s). Veja os passos acima.",
            )
        elif avisos:
            severidade, texto = (
                NoticeSeverity.AVISO,
                f"Diagnóstico concluído com {len(avisos)} aviso(s).",
            )
        else:
            severidade, texto = (NoticeSeverity.INFO, "Diagnóstico concluído sem falhas.")
        self._pregar(Notice(kind=NoticeKind.DIAGNOSTICO, severity=severidade, text=texto))
        log.info("diagnóstico concluído: %d passo(s), %d falha(s)", len(passos), len(falhas))

    def _expirar_confirmacao_de_quit(self) -> None:
        if self._quit_armed_until is None:
            return
        if monotonic() <= self._quit_armed_until:
            return
        self._quit_armed_until = None
        self._marcar_quit_pendente(False)
        self._notifier.quit_cancelled()
        log.info("confirmação de encerramento do aplicativo expirou — nada foi interrompido")

    # --- o retrato -----------------------------------------------------------

    def _publish(self) -> None:
        """Monta o retrato **uma vez** e o entrega aos dois leitores (T014, SC-046)."""
        retrato = self._montar_retrato()

        if self._tray is not None:
            self._tray.update(
                retrato.tray_status(resume_hotkey=getattr(self.settings, "atalho_pausar", ""))
            )

        if self._window is not None:
            if not self._window.send_state(retrato):
                # Regra 3 do contrato: isto significa "não há janela", nunca "a sessão
                # acabou". Se a janela morreu, o monitoramento de repouso morre com ela.
                if self._window_shown:
                    self._cmd_window_hidden()
            elif self._window_shown and retrato.result is not None:
                # Invariante B: o desfecho só conta como visto quando o retrato foi
                # entregue a uma janela **na tela** (FR-133).
                retrato.result.seen = True

    def _montar_retrato(self) -> PresentationState:
        controlador = self._controller
        niveis = self._niveis()
        vivos = self._niveis_vivos()
        agora = monotonic()

        gravando = self._phase is AppPhase.GRAVANDO
        pausado = bool(gravando and self._recorder is not None and self._recorder.is_paused)

        mic_mudo, sistema_mudo = self._avaliar_mudez(niveis, vivos, agora)

        # Duas leituras de atributo privado do controlador. Ver o cabeçalho do módulo: a
        # alternativa era acrescentar propriedades ao `SessionController`, e T005 reserva
        # para ele uma única alteração em toda a feature.
        aguardando = getattr(controlador, "_awaiting_stop_until", None) if controlador else None
        progresso = getattr(controlador, "_progress", None) if controlador else None

        sessao = self._session if self._phase is not AppPhase.REPOUSO else None
        return PresentationState(
            phase=self._phase,
            recording=gravando,
            paused=pausado,
            recorded_seconds=self._recorder.recorded_seconds if self._recorder else 0.0,
            mic_dbfs=niveis.get(TrackSource.MIC, float("-inf")),
            system_dbfs=niveis.get(TrackSource.SYSTEM, float("-inf")),
            mic_muted=mic_mudo,
            system_muted=sistema_mudo,
            levels_live=vivos,
            progress=progresso if self._phase is AppPhase.TRANSCREVENDO else None,
            awaiting_stop_confirmation=aguardando is not None,
            stop_confirmation_expires_in=(aguardando - agora) if aguardando else None,
            signal_verdict=self._texto_do_veredito(),
            platform=sessao.platform if sessao else None,
            session_id=sessao.session_id if sessao else None,
            hotkeys_available=self._hotkeys.all_available if self._hotkeys else True,
            result=self._result,
            notices=self._compor_avisos(mic_mudo, sistema_mudo),
            pending_transcription=self._pending_id
            or (self._pending.session.session_id if self._pending else None),
            pending_progress=self._pending.progress if self._pending else None,
            diagnostics=self._retrato_do_diagnostico(),
            can_start=not (self._diagnostics is not None and self._diagnostics.running),
            can_run_diagnostics=(
                self._phase is AppPhase.REPOUSO
                and not (self._diagnostics is not None and self._diagnostics.running)
                and self._diagnostics_runner is not None
            ),
            always_on_top=bool(self._prefs.always_on_top),
            app_name=self._app_name,
        )

    def _retrato_do_diagnostico(self) -> DiagnosticsView | None:
        """Cópia sob lock: a thread do diagnóstico acrescenta passos enquanto o retrato é
        empacotado pelo `pickle`, e serializar uma lista que cresce é corrida de verdade."""
        if self._diagnostics is None:
            return None
        with self._diag_lock:
            return DiagnosticsView(
                running=self._diagnostics.running,
                steps=list(self._diagnostics.steps),
                finished_at=self._diagnostics.finished_at,
            )

    def _niveis(self) -> dict:
        if self._recorder is not None and self._phase is AppPhase.GRAVANDO:
            return self._recorder.levels()
        if self._idle is not None and self._idle.running:
            return self._idle.levels()
        return {s: float("-inf") for s in TrackSource}

    def _niveis_vivos(self) -> bool:
        """Os medidores estão medindo? Falso pinta "—" em vez de um medidor no chão.

        A distinção importa: um medidor no zero durante a transcrição pareceria trilha muda,
        e o painel existe justamente para essa informação não mentir.
        """
        if self._phase is AppPhase.GRAVANDO:
            return self._recorder is not None
        return bool(self._idle is not None and self._idle.running)

    def _avaliar_mudez(self, niveis: dict, vivos: bool, agora: float) -> tuple[bool, bool]:
        """FR-105 e SC-038: a trilha muda **agora**, não só nos primeiros 5 s.

        O veredito inicial de `session.signal_warning` continua valendo — ele é o que FR-125
        apresenta — e é combinado com a detecção ao vivo por `or`: uma trilha que nasceu
        muda segue marcada até voltar a ter sinal, e uma que emudeceu no meio da reunião é
        marcada em até dois segundos.

        **Só durante a gravação.** FR-105 está na seção "Painel durante a gravação" da spec, e
        é ali que a marca significa algo: uma trilha muda enquanto se grava é reunião sendo
        perdida. Em repouso, não. Observado na tela: um som de notificação do Windows dava
        sinal sustentado ao loopback e, ao terminar, o painel em repouso anunciava "SEM SINAL"
        sobre um áudio que ninguém está gravando. Em repouso a conferência é o medidor se
        mexendo — é o que FR-100 pede, e é o que a frase de apoio da janela instrui a fazer.
        """
        if not vivos or self._phase is not AppPhase.GRAVANDO:
            self._mute_mic.reset()
            self._mute_system.reset()
            return False, False

        mic = self._mute_mic.observe(niveis.get(TrackSource.MIC, float("-inf")), agora)
        sistema = self._mute_system.observe(niveis.get(TrackSource.SYSTEM, float("-inf")), agora)

        aviso = self._session.signal_warning if self._session is not None else None
        if aviso is not None:
            mic = mic or aviso in (SignalWarning.MIC_MUDO, SignalWarning.AMBOS_MUDOS)
            sistema = sistema or aviso in (
                SignalWarning.SYSTEM_MUDO,
                SignalWarning.AMBOS_MUDOS,
            )
        return mic, sistema

    def _texto_do_veredito(self) -> str | None:
        """FR-125. Nulo enquanto a janela de 5 s não fechou — não há veredito ainda."""
        if self._phase is not AppPhase.GRAVANDO or self._session is None:
            return None
        if self._session.signal_warning is None and not self._veredito_pronto():
            return None
        return _VEREDITO.get(self._session.signal_warning)

    def _veredito_pronto(self) -> bool:
        # `_signal_checked` do controlador diz se a janela de 5 s já produziu veredito. É a
        # terceira e última leitura privada, e pela mesma razão das outras duas.
        return bool(getattr(self._controller, "_signal_checked", False))

    def _compor_avisos(self, mic_mudo: bool, sistema_mudo: bool) -> list[Notice]:
        """Invariante C por construção: a lista é recomposta a cada tique.

        Um aviso existe enquanto a condição que o gerou for verdade e sai quando ela deixa
        de ser — não por tempo, não por outro aviso ter chegado. Os poucos que não são
        deriváveis do estado (desfecho do diagnóstico, falha de arquivamento, motivo de uma
        ação recusada) ficam em `_sticky` e são limpos explicitamente.
        """
        avisos: list[Notice] = []

        aproveitaveis = [r for r in self._recovered if r.usable]
        if aproveitaveis:
            mais_recente = aproveitaveis[0]
            minutos = mais_recente.seconds / 60.0
            texto = (
                f"Sessão interrompida {mais_recente.session.session_id} com "
                f"{minutos:.1f} min de áudio ainda não transcrito."
            )
            if len(aproveitaveis) > 1:
                texto += f" E mais {len(aproveitaveis) - 1}."
            avisos.append(
                Notice(
                    kind=NoticeKind.SESSAO_INTERROMPIDA,
                    severity=NoticeSeverity.AVISO,
                    text=texto,
                    session_id=mais_recente.session.session_id,
                    # FR-132: a ação aponta para a mais recente aproveitável, e só para ela.
                    # As demais contam para o texto e não viram itens acionáveis.
                    action=NoticeAction.TRANSCREVER_SESSAO,
                )
            )

        if self._phase is AppPhase.GRAVANDO and (mic_mudo or sistema_mudo):
            quais = {
                (True, True): "As duas trilhas estão sem sinal",
                (True, False): "O microfone está sem sinal",
                (False, True): "O áudio do sistema está sem sinal",
            }[(mic_mudo, sistema_mudo)]
            avisos.append(
                Notice(
                    kind=NoticeKind.TRILHA_MUDA,
                    severity=NoticeSeverity.FALHA,
                    text=f"{quais} — verifique o dispositivo agora, ainda dá tempo.",
                    session_id=self._session.session_id if self._session else None,
                )
            )

        if self._idle is not None and self._phase is AppPhase.REPOUSO and self._window_shown:
            erro = self._idle.error
            if erro and not self._idle.running:
                # Risco RJ-06: o medidor não decide FR-103 — `resolve_devices()` decide, na
                # hora de gravar. Mas se ele não conseguiu abrir nada, o usuário precisa
                # saber **antes** da reunião, que é o ponto inteiro da US2.
                avisos.append(
                    Notice(
                        kind=NoticeKind.VEREDITO_SINAL,
                        severity=NoticeSeverity.AVISO,
                        text=f"Não foi possível medir o áudio: {erro}",
                    )
                )

        avisos.extend(self._sticky)
        return avisos

    # --- resultado -----------------------------------------------------------

    def _montar_resultado(self, sessao: SessionRecord) -> TranscriptionResult:
        """Traduz o estado final da sessão no desfecho que a janela apresenta."""
        base = TranscriptionResult(
            session_id=sessao.session_id,
            outcome=ResultOutcome.AUDIO_PRESERVADO,
            transcript_path=str(sessao.transcript_path),
            session_root=str(sessao.root),
        )
        meta = sessao.transcription
        estado = sessao.state

        if estado is SessionState.DESCARTADA:
            minimo = int(getattr(self.settings, "minimo_sessao_segundos", 30))
            return replace(
                base,
                outcome=ResultOutcome.DESCARTADA,
                # FR-120: o descarte vem **com o motivo**. "Descartada" sozinho parece
                # defeito; com a duração e o mínimo, é uma regra compreensível.
                discard_reason=(
                    f"{int(sessao.recorded_seconds)} s de áudio, abaixo do mínimo de "
                    f"{minimo} s. Nada foi enviado ao Notion; o áudio segue em disco."
                ),
            )

        if estado in (SessionState.TRANSCRITA, SessionState.ARQUIVADA, SessionState.RESUMIDA):
            return replace(
                base,
                outcome=ResultOutcome.PRONTA,
                word_count=meta.word_count if meta else 0,
                rung_reason=meta.rung_reason if meta else None,
                archive=self._desfecho_do_arquivamento(sessao),
            )

        if estado is SessionState.FALHOU:
            # FR-119: falhou **e** o áudio está preservado. O invariante 3 da feature 001
            # garante a segunda metade: entrar em `falhou` zera `expires_at` nas duas
            # trilhas justamente para que retranscrever continue possível.
            return replace(base, outcome=ResultOutcome.FALHOU, audio_preserved=True)

        return base

    def _desfecho_do_arquivamento(self, sessao: SessionRecord) -> ArchiveOutcome:
        """FR-117 inclui explicitamente o caso "não configurado" — que não é falha."""
        if sessao.notion_page_id:
            return ArchiveOutcome.ARQUIVADA
        if self._archiver is None:
            return ArchiveOutcome.NAO_CONFIGURADO
        return ArchiveOutcome.FALHOU

    def _registrar_desfecho(self, resultado: TranscriptionResult) -> None:
        """Guarda o desfecho e decide a fase. FR-133 vive aqui.

        Se já existe um desfecho **não visto**, este não o substitui: perder o anterior
        violaria o invariante B, e o do resultado que a janela ainda não mostrou é sempre o
        mais antigo. O que chega depois vira aviso, e o toast de conclusão já foi emitido
        pelo caminho normal — o usuário não fica sem saber.
        """
        if resultado.archive is ArchiveOutcome.FALHOU:
            self._pregar(
                Notice(
                    kind=NoticeKind.ARQUIVAMENTO_FALHOU,
                    severity=NoticeSeverity.AVISO,
                    text=(
                        f"O envio da sessão {resultado.session_id} ao Notion falhou. A "
                        "transcrição local está intacta."
                    ),
                    session_id=resultado.session_id,
                    action=NoticeAction.ABRIR_PASTA,
                )
            )

        if self._result is not None and not self._result.seen:
            log.info(
                "desfecho de %s guardado como aviso: o desfecho de %s ainda não foi visto "
                "(invariante B)",
                resultado.session_id,
                self._result.session_id,
            )
            self._pregar(
                Notice(
                    kind=NoticeKind.DESFECHO,
                    severity=NoticeSeverity.INFO,
                    text=self._resumo_curto(resultado),
                    session_id=resultado.session_id,
                    action=NoticeAction.ABRIR_PASTA,
                )
            )
            return

        self._result = resultado
        # FR-133: a janela **não** se reabre sozinha. A fase muda de qualquer modo, porque
        # é ela que faz o desfecho ser apresentado na primeira reabertura.
        self._transicionar(AppPhase.RESULTADO)

    @staticmethod
    def _resumo_curto(resultado: TranscriptionResult) -> str:
        if resultado.outcome is ResultOutcome.PRONTA:
            return (
                f"Sessão {resultado.session_id}: transcrição pronta "
                f"({resultado.word_count} palavras)."
            )
        if resultado.outcome is ResultOutcome.FALHOU:
            return f"Sessão {resultado.session_id}: transcrição falhou, áudio preservado."
        if resultado.outcome is ResultOutcome.DESCARTADA:
            return f"Sessão {resultado.session_id}: descartada por duração mínima."
        return f"Sessão {resultado.session_id}: áudio salvo, transcrição pendente."

    # --- transcrição fora de uma gravação ------------------------------------

    def _suspender_transcricao(self) -> None:
        """FR-131: suspender = `abort()` + `join()`, **antes** de a captura começar (J-12).

        A sessão suspensa **permanece** em `transcrevendo`, estado que o invariante 3
        protege da retenção, e é retomada depois pelo mesmo caminho que `retranscrever` já
        usa. Não há estado novo em disco: para todo o resto do sistema ela é indistinguível
        de uma sessão interrompida por queda.

        Custo aceito, quantificado em J-12: o passe definitivo não tem ponto de retomada, e
        uma reunião de 1 h interrompida no pior instante custa até 6,3 min de GPU refeitos.
        Não custa áudio, não custa transcrição, não custa a reunião — e a captura tem
        prioridade sobre a transcrição em todo o desenho do projeto.
        """
        if self._pending is not None:
            sessao = self._pending.session
            self._pending.abort()
            self._pending = None
            self._pending_id = sessao.session_id
            log.info("transcrição de %s suspensa por gravação nova (FR-131)", sessao.session_id)

        controlador = self._controller
        if controlador is None or controlador.phase is not ControllerPhase.TRANSCREVENDO:
            return
        sessao = controlador.session
        if controlador.transcriber is not None:
            controlador.transcriber.abort()
            controlador.transcriber.join(WORKER_JOIN_SECONDS)
        self._controller = None
        self._recorder = None
        self._pending_id = sessao.session_id
        log.info(
            "transcrição de %s suspensa por gravação nova; a sessão segue em %s (FR-131, J-12)",
            sessao.session_id,
            sessao.state.value,
        )

    def _iniciar_pendente(self) -> None:
        """Sobe o transcritor da sessão pendente, em **processo separado** (D-17)."""
        if self._pending is not None or self._pending_id is None:
            return
        if self._pending_transcriber is None:
            log.info("transcrição pendente de %s sem transcritor disponível", self._pending_id)
            return
        sessao = self._carregar_sessao(self._pending_id)
        if sessao is None:
            self._pending_id = None
            return
        runner = _PendingTranscription(sessao, self._pending_transcriber, self._notifier)
        if not runner.start():
            log.error("não foi possível retomar a transcrição de %s", sessao.session_id)
            return
        self._pending = runner
        self._transicionar(AppPhase.TRANSCREVENDO)
        log.info("transcrição de %s retomada", sessao.session_id)

    def _carregar_sessao(self, session_id: str) -> SessionRecord | None:
        from ..session import iter_sessions

        for sessao in iter_sessions():
            if sessao.session_id == session_id:
                return sessao
        log.warning("sessão %s não encontrada em disco", session_id)
        return None

    def _arquivar(self, sessao: SessionRecord) -> None:
        """Arquivamento do caminho pendente. `Archiver.archive` não levanta (FR-029)."""
        if self._archiver is None:
            return
        self._archiver.archive(sessao)

    # --- repouso -------------------------------------------------------------

    def _talvez_iniciar_repouso(self) -> None:
        """FR-100 e FR-101: medidores vivos **só** em repouso e com a janela na tela."""
        if self._idle is None or not self._window_shown:
            return
        if self._phase is not AppPhase.REPOUSO:
            return
        self._idle.start()

    def _parar_repouso(self, motivo: str) -> None:
        if self._idle is None or not self._idle.running:
            return
        log.info("parando o monitoramento de repouso: %s", motivo)
        self._idle.stop()

    # --- mutex de gravação (RJ-05, T040) -------------------------------------

    def _tomar_mutex_de_gravacao(self) -> bool:
        if self._recording_lock is not None:
            return True
        lock = self._recording_lock_factory()
        if not lock.acquire():
            self._notifier.already_recording()
            self._avisar_indisponivel(
                "Já existe uma gravação em andamento em outra instância do aplicativo."
            )
            return False
        self._recording_lock = lock
        return True

    def _soltar_mutex_de_gravacao(self) -> None:
        if self._recording_lock is None:
            return
        try:
            self._recording_lock.release()
        except Exception:  # noqa: BLE001
            log.exception("falha ao liberar o mutex de gravação")
        self._recording_lock = None

    # --- avisos --------------------------------------------------------------

    def _pregar(self, aviso: Notice) -> None:
        """Guarda um aviso que não é derivável do estado, substituindo o do mesmo tipo."""
        self._limpar_sticky(aviso.kind)
        self._sticky.append(aviso)

    def _limpar_sticky(self, kind: NoticeKind) -> None:
        self._sticky = [a for a in self._sticky if a.kind is not kind]

    def _avisar_indisponivel(self, texto: str) -> None:
        """FR-103 e FR-124: a ação recusada **explica o motivo**, na janela."""
        log.info("ação indisponível: %s", texto)
        self._pregar(
            Notice(
                kind=NoticeKind.ACAO_INDISPONIVEL,
                severity=NoticeSeverity.AVISO,
                text=texto,
            )
        )

    def _sem_dispositivo(self, erro: NoDeviceAvailable) -> None:
        """FR-103: a janela explica o problema e **nenhuma sessão é criada**.

        O código de saída de `janela` continua `0` — não há erro a reportar: o aplicativo
        está de pé e informou o que impede de gravar (contracts/cli.md).
        """
        log.error("nenhum dispositivo utilizável: %s", erro)
        self._soltar_mutex_de_gravacao()
        self._notifier.device_problem(str(erro))
        self._avisar_indisponivel(f"Nenhum dispositivo de áudio utilizável: {erro}")
        self._transicionar(AppPhase.REPOUSO)
        if self._no_device_exit_code is not None:
            # Caminho de `gravar`: o contrato promete o código 2 e não um residente de pé
            # sem nada a gravar.
            self._exit_code = self._no_device_exit_code
            self._done = True

    def _rescan_interrupted(self) -> None:
        """FR-122: varredura de sessões interrompidas. **Nunca** impede o resto."""
        if self._recovery_scan is None:
            return
        try:
            self._recovered = list(self._recovery_scan())
        except Exception:  # noqa: BLE001 — recuperação não pode bloquear gravar
            log.exception("varredura de recuperação falhou")
            self._recovered = []

    # --- diagnóstico ---------------------------------------------------------

    def _rodar_diagnostico(self) -> None:
        """Thread do núcleo. Cada `CheckResult` entra no retrato assim que sai (FR-123)."""

        def registrar(resultado) -> None:  # noqa: ANN001 — diagnostics.CheckResult
            passo = DiagnosticStep(
                step=int(resultado.step),
                name=str(resultado.name),
                status=str(getattr(resultado.status, "value", resultado.status)),
                # FR-129: peneira defensiva. Nenhum detalhe de hoje carrega o segredo, mas
                # o texto vem de outro módulo e a janela é superfície nova.
                detail=_PADROES_SEGREDO.sub("***", str(resultado.detail or "")),
            )
            with self._diag_lock:
                if self._diagnostics is not None:
                    self._diagnostics.steps.append(passo)

        try:
            self._diagnostics_runner(registrar)
        except Exception:  # noqa: BLE001 — o diagnóstico falhar não pode derrubar o app
            log.exception("diagnóstico falhou")

    # --- transições ----------------------------------------------------------

    def _transicionar(self, nova: AppPhase) -> None:
        if nova is self._phase:
            return
        if nova not in VALID_APP_TRANSITIONS[self._phase]:
            # A tabela de data-model.md § 6 é a verdade; um caminho fora dela é defeito
            # nosso, não do usuário. Registrar e seguir é melhor que derrubar o laço que
            # mantém a gravação viva.
            log.error(
                "transição de aplicativo %s → %s não está na tabela — aplicada e registrada",
                self._phase.value,
                nova.value,
            )
        anterior = self._phase
        self._phase = nova
        log.info("aplicativo: %s → %s", anterior.value, nova.value)

        # Os medidores de repouso seguem a fase: ligam ao voltar ao repouso com a janela na
        # tela, desligam em qualquer outra (FR-101).
        if nova is AppPhase.REPOUSO:
            self._talvez_iniciar_repouso()
        elif anterior is AppPhase.REPOUSO:
            self._parar_repouso(f"fase {nova.value}")

    def _gravando(self) -> bool:
        return self._phase is AppPhase.GRAVANDO

    # --- janela --------------------------------------------------------------

    def _mostrar_janela(self) -> None:
        """FR-095: reabrir é `deiconify()` no processo existente — instantâneo.

        Quando não há processo (morto à mão, ou nunca subiu), sobe um novo já refletindo o
        estado corrente: o retrato é completo a cada envio, então a janela nova não passa
        por estado intermediário incorreto (FR-126, US1 cenário 6).
        """
        if self._window is None:
            return
        if self._window.present:
            self._window.show()
            return
        log.info("não há processo de janela — subindo um novo")
        if self._window.spawn(self._prefs):
            self._window.show()

    def _marcar_quit_pendente(self, pendente: bool) -> None:
        if self._tray is not None:
            self._tray.set_quit_pending(pendente)

    def _raiz_para_abrir(self, payload: object) -> Path | None:
        if payload:
            sessao = self._carregar_sessao(str(payload))
            return sessao.root if sessao else None
        if self._session is not None and self._phase is not AppPhase.REPOUSO:
            return self._session.root
        if self._result is not None and self._result.session_root:
            return Path(self._result.session_root)
        aproveitaveis = [r for r in self._recovered if r.usable]
        if aproveitaveis:
            return aproveitaveis[0].session.root
        return None

    # --- encerramento --------------------------------------------------------

    def _encerrar_sessao_para_sair(self) -> None:
        """Encerra a captura e **desiste** do passe definitivo, para poder sair de fato.

        Nada é perdido: a sessão fica em `transcrevendo`, estado que o invariante 3 protege
        da retenção, e volta como sessão interrompida aproveitável na próxima abertura —
        com a ação de FR-132 a um acionamento. A alternativa seria segurar o encerramento do
        aplicativo por até 6,3 min por hora de áudio, o que não é encerrar.
        """
        controlador = self._controller
        if controlador is None:
            return
        if controlador.phase is ControllerPhase.GRAVANDO:
            controlador.submit(Command.STOP_NOW)
            for _ in range(8):
                controlador.step(0.0)
                if controlador.phase is not ControllerPhase.GRAVANDO:
                    break
        self._soltar_mutex_de_gravacao()
        if controlador.transcriber is not None and controlador.transcriber.alive:
            log.info(
                "encerrando o aplicativo com transcrição em curso: a sessão %s fica "
                "retomável em disco",
                controlador.session.session_id,
            )
            controlador.transcriber.abort()
            controlador.transcriber.join(WORKER_JOIN_SECONDS)
            self._notifier.transcription_aborted()
        self._controller = None
        self._recorder = None

    def _teardown(self) -> None:
        """A ordem aqui é a de RJ-02: a janela é **aguardada** antes de o processo sair."""
        log.info("encerrando o supervisor")
        self._parar_repouso("encerramento do aplicativo")
        if self._pending is not None:
            self._pending.abort()
            self._pending = None
        if self._window is not None:
            # `hard_exit` usa `os._exit`, que não espera filho nenhum. Sem este `stop()`
            # aguardado, a janela ficaria órfã mostrando estado congelado (RJ-02).
            self._window.stop(reason="encerramento do aplicativo")
        if self._hotkeys is not None:
            self._hotkeys.stop()
        if self._tray is not None:
            self._tray.stop()
        if self._show_event is not None:
            self._show_event.close()
        self._soltar_mutex_de_gravacao()


# --- transcrição de uma sessão que não está sendo gravada ---------------------


class _PendingTranscription:
    """Transcreve uma sessão em disco, em processo separado, drenada pelo laço de 4 Hz.

    Atende FR-131 (retomada da suspensa) e FR-132 (sessão interrompida acionada pelo aviso)
    com **um** mecanismo. Em processo separado e não numa thread: D-17 pôs o Whisper fora do
    processo porque ele segura o GIL em rajadas, e uma thread aqui derrubaria frames se uma
    gravação começasse no meio. `transcricao_ao_vivo` é desligado nesta configuração — o
    áudio já está completo, e o passe ao vivo só existe para acompanhar uma gravação em
    curso.
    """

    def __init__(self, session: SessionRecord, factory: Callable[[SessionRecord], Any], notifier) -> None:
        self.session = session
        self.progress: tuple[float, float] | None = None
        self._factory = factory
        self._notifier = notifier
        self._worker = None
        self._terminal = False

    def start(self) -> bool:
        from dataclasses import replace as _replace

        from ..session import SessionState

        if self.session.state is not SessionState.TRANSCREVENDO:
            # Mesma transição que `cmd_retranscrever` executa. `_RETOMAVEIS` daquele
            # comando já aceita `gravando`, `transcrevendo` e `falhou`.
            try:
                self.session.transition_to(SessionState.TRANSCREVENDO)
            except Exception:  # noqa: BLE001
                log.exception("sessão %s não pôde entrar em transcrevendo", self.session.session_id)
                return False

        self._worker = self._factory(self.session)
        if self._worker is None:
            return False
        self._worker.config = _replace(self._worker.config, transcricao_ao_vivo=False)
        if not self._worker.start():
            self._worker = None
            return False
        # O áudio já está completo: o filho pode ir direto ao passe definitivo.
        self._worker.finalize()
        self.progress = (0.0, self.session.recorded_seconds)
        return True

    def poll(self, settings, *, on_archive: Callable[[SessionRecord], None]) -> bool:
        """Drena o filho. Devolve se a transcrição terminou (concluída ou falhada)."""
        if self._worker is None:
            return True
        from ..transcribe import worker as worker_mod

        for mensagem in self._worker.poll():
            try:
                self._aplicar(mensagem, worker_mod, settings, on_archive)
            except Exception:  # noqa: BLE001 — mesma defesa do controlador
                log.exception("mensagem de transcrição pendente não pôde ser aplicada: %s", mensagem)

        if self._terminal:
            return True
        if not self._worker.alive:
            log.warning("processo da transcrição pendente morreu sem concluir")
            self._terminal = True
            return True
        return False

    def _aplicar(self, mensagem, worker_mod, settings, on_archive) -> None:  # noqa: ANN001
        tipos = worker_mod.MessageKind
        if mensagem.kind is tipos.PROGRESS:
            self.progress = (mensagem.done_seconds, mensagem.total_seconds)
            return
        if mensagem.kind in (tipos.STARTED, tipos.LIVE_SKIPPED):
            return

        worker_mod.apply_message(
            self.session,
            mensagem,
            retention_days=getattr(settings, "retencao_audio_dias", None),
        )
        if mensagem.kind is tipos.DONE:
            self._terminal = True
            log.info(
                "transcrição pendente de %s concluída: %d palavras",
                self.session.session_id,
                mensagem.word_count,
            )
            self._notifier.transcript_ready_local(mensagem.word_count, mensagem.rung_reason)
            on_archive(self.session)
        elif mensagem.kind is tipos.FAILED:
            self._terminal = True
            log.error(
                "transcrição pendente de %s falhou: %s", self.session.session_id, mensagem.reason
            )
            self._notifier.transcription_failed(max(1, self.session.transcribe_attempts))

    def abort(self) -> None:
        if self._worker is None:
            return
        self._worker.abort()
        self._worker.join(WORKER_JOIN_SECONDS)
        self._worker = None

    def join(self) -> None:
        if self._worker is None:
            return
        self._worker.join(WORKER_JOIN_SECONDS)
        self._worker = None


# --- utilidades ---------------------------------------------------------------


def _abrir_no_explorer(caminho: Path) -> None:
    try:
        os.startfile(str(caminho))  # noqa: S606 — abre o Explorer ou o editor padrão
    except OSError as erro:
        log.warning("não foi possível abrir %s: %s", caminho, erro)


def _agora_hms() -> str:
    from datetime import datetime

    return datetime.now().strftime("%H:%M:%S")


#: Despacho dos comandos de aplicativo. Tabela em vez de cadeia de `if`: acrescentar um
#: comando ao contrato passa a ser acrescentar uma linha aqui e um método acima, e um
#: comando sem tratamento aparece no log em vez de sumir.
_DESPACHO: dict[WindowCommand, Callable[[Supervisor, object], None]] = {
    WindowCommand.START: Supervisor._cmd_start,
    WindowCommand.SHOW_WINDOW: Supervisor._cmd_show_window,
    WindowCommand.WINDOW_SHOWN: Supervisor._cmd_window_shown,
    WindowCommand.WINDOW_HIDDEN: Supervisor._cmd_window_hidden,
    WindowCommand.SET_ALWAYS_ON_TOP: Supervisor._cmd_set_always_on_top,
    WindowCommand.SET_GEOMETRY: Supervisor._cmd_set_geometry,
    WindowCommand.RUN_DIAGNOSTICS: Supervisor._cmd_run_diagnostics,
    WindowCommand.TRANSCRIBE_SESSION: Supervisor._cmd_transcribe_session,
    WindowCommand.OPEN_TRANSCRIPT: Supervisor._cmd_open_transcript,
    WindowCommand.OPEN_FOLDER: Supervisor._cmd_open_folder,
    WindowCommand.DISMISS_RESULT: Supervisor._cmd_dismiss_result,
    WindowCommand.QUIT: Supervisor._cmd_quit,
}
