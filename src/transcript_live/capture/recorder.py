"""Gravação das duas trilhas: laço de leitura sempre ativo, pausa só na escrita.

**A leitura nunca para.** Medido: deixar de chamar `record()` por 3 s recupera só
1636 frames (0,034 s) e emite `data discontinuity in recording` — o WASAPI descartou
o resto. Drenar backlog não resolve, porque `record()` devolve um pacote por chamada.
Por isso a pausa condiciona **apenas a escrita no WAV**, sob **um único lock
compartilhado pelas duas trilhas** (D-04). Pausas dessincronizadas divergiriam as
trilhas e quebrariam a atribuição de fala.

Semântica da pausa: **cortar**. O áudio não contém o período pausado, e os intervalos
ficam registrados em `session.json` — é essa marcação que permite a FR-016 pôr o
aviso no lugar certo da transcrição. Silenciar em vez de cortar preservaria a linha do
tempo, mas gastaria processamento do Whisper em zeros.

**Captura no número nativo de canais**, com downmix em NumPy: o README da soundcard
avisa que gravação mono no WASAPI "records garbage" (D-02). O aviso não foi retirado
mesmo depois de o mono do mic medir valor plausível, então não apostamos nele.

Três camadas contra troca de dispositivo, porque cada uma falha diferente (D-06):
`MMNotificationClient` em `devices.py`, o watchdog de frames aqui, e o
`try/except RuntimeError` em volta do `record()` — a `soundcard` não trata
`AUDCLNT_E_DEVICE_INVALIDATED` e o HRESULT sobe como `RuntimeError`.
"""

from __future__ import annotations

import threading
import time
from typing import Callable

import numpy as np

from ..logging_setup import get_logger
from ..session import SAMPLE_RATE, SessionRecord, TrackSource, monotonic
from . import signal_check
from .devices import DeviceSet, DeviceWatcher, ensure_com_initialized, resolve_devices
from .wav_writer import DiskFull, WavWriter, WriteFailed, discontinuity_watcher

log = get_logger("capture.recorder")

#: 100 ms por leitura: granularidade suficiente para o corte da pausa e para o nível
#: do tooltip, sem transformar o laço em consumo de CPU.
FRAMES_POR_LEITURA = SAMPLE_RATE // 10

#: Sem frames por mais que isto numa trilha ativa = tratar como evento de dispositivo.
WATCHDOG_TIMEOUT = 1.0

_BACKOFF_INICIAL = 0.1
_BACKOFF_MAXIMO = 2.0


class DualRecorder:
    """Grava `mic` e `system` em arquivos separados, que **nunca** são mesclados.

    Uso: `start()`, `pause()`/`resume()` à vontade, `stop()` no fim. Todos os métodos
    públicos são chamados pela thread de controle — os callbacks de bandeja e de
    atalho apenas enfileiram comandos e não tocam nesta classe direto (D-17).
    """

    def __init__(
        self,
        session: SessionRecord,
        *,
        devices: DeviceSet | None = None,
        on_fatal: Callable[[TrackSource, Exception], None] | None = None,
        frames_per_read: int = FRAMES_POR_LEITURA,
        watch_devices: bool = True,
    ) -> None:
        self.session = session
        self.frames_per_read = frames_per_read
        self._devices = devices
        #: Público por necessidade: quem trata a falha é o controlador, que só existe
        #: depois deste objeto. Pode ser atribuído após a construção.
        self.on_fatal = on_fatal
        self._watch_devices = watch_devices

        # Um único lock para as duas trilhas: é o que mantém o corte sincronizado.
        self._lock = threading.Lock()
        self._save_lock = threading.Lock()
        self._stop = threading.Event()
        self._paused = False
        self._threads: list[threading.Thread] = []

        # O relógio do áudio gravado começa no **primeiro frame escrito**, não em
        # `start()`. Medido: o WASAPI leva ~0,45 s para entregar o primeiro pacote, e
        # contar a partir de `start()` adiantaria `recorded_seconds` em relação ao
        # áudio. Como `paused_at_recorded` e os tempos dos trechos transcritos precisam
        # viver no **mesmo eixo** (min(first_frame_monotonic), o mesmo que `merge.py`
        # usa), essa meia dúzia de décimos deslocaria toda marcação de pausa (FR-016).
        self._audio_origin: float | None = None
        self._segment_started: float | None = None
        self._accumulated_recorded = 0.0
        self._paused_wall_started = 0.0
        self._paused_wall_total = 0.0
        self._started_wall = 0.0

        self._levels: dict[TrackSource, float] = {s: float("-inf") for s in TrackSource}
        self._last_frame_at: dict[TrackSource, float] = {}
        self._probe: dict[TrackSource, list[np.ndarray]] = {s: [] for s in TrackSource}
        self._probe_frames: dict[TrackSource, int] = {s: 0 for s in TrackSource}
        self._reopen_requested: dict[TrackSource, bool] = {s: False for s in TrackSource}

        self.device_watcher = DeviceWatcher()
        self.fatal_error: Exception | None = None

    # --- ciclo de vida -------------------------------------------------------

    def start(self) -> None:
        """Resolve os dispositivos e sobe uma thread de captura por trilha."""
        if self._threads:
            raise RuntimeError("gravação já iniciada neste recorder")

        discontinuity_watcher.install()
        if self._devices is None:
            self._devices = resolve_devices()

        self._started_wall = monotonic()
        self._audio_origin = None
        self._segment_started = None
        self._accumulated_recorded = 0.0

        if self._watch_devices:
            self.device_watcher.start()

        alvos = {
            TrackSource.MIC: self._devices.mic,
            TrackSource.SYSTEM: self._devices.system,
        }
        for source, device in alvos.items():
            thread = threading.Thread(
                target=self._run_track,
                args=(source, device),
                name=f"captura-{source.value}",
                daemon=True,
            )
            thread.start()
            self._threads.append(thread)

        self._watchdog = threading.Thread(
            target=self._run_watchdog, name="captura-watchdog", daemon=True
        )
        self._watchdog.start()
        log.info("captura iniciada: %s", self._devices.describe())

    def stop(self) -> None:
        """Encerra as threads, fecha os WAVs e persiste os metadados das trilhas."""
        if self._stop.is_set() and not self._threads:
            return
        self._stop.set()
        for thread in self._threads:
            thread.join(timeout=5.0)
            if thread.is_alive():
                log.warning("thread %s não encerrou em 5 s", thread.name)
        self._threads.clear()
        self.device_watcher.stop()

        with self._lock:
            if not self._paused and self._segment_started is not None:
                agora = monotonic()
                self._accumulated_recorded += agora - self._segment_started
                self._segment_started = agora
            recorded = self._accumulated_recorded
            wall = monotonic() - self._started_wall if self._started_wall else 0.0

        self.session.recorded_seconds = recorded
        self.session.wall_seconds = wall
        self.session.save()
        log.info("captura encerrada: %.2f s gravados em %.2f s de parede", recorded, wall)

    # --- pausa e retomada (T027) ---------------------------------------------

    def pause(self) -> bool:
        """Fecha a torneira da escrita nas duas trilhas. Falso se já estava pausado."""
        with self._lock:
            if self._paused:
                return False
            agora = monotonic()
            if self._segment_started is not None:
                self._accumulated_recorded += agora - self._segment_started
            self._paused = True
            self._paused_wall_started = agora
            posicao = self._accumulated_recorded

        self.session.recorded_seconds = posicao
        self.session.begin_pause(posicao)
        log.info("pausado em %.2f s de áudio gravado", posicao)
        return True

    def resume(self) -> bool:
        """Reabre a escrita. Falso se não estava pausado."""
        with self._lock:
            if not self._paused:
                return False
            agora = monotonic()
            duracao = agora - self._paused_wall_started
            self._paused_wall_total += duracao
            self._paused = False
            # Se a pausa aconteceu antes do primeiro frame, o relógio do áudio ainda
            # não começou — quem o inicia é `_note_first_frame`.
            self._segment_started = agora if self._audio_origin is not None else None

        self.session.wall_seconds = monotonic() - self._started_wall
        self.session.end_pause(duracao)
        log.info("retomado após %.2f s de pausa", duracao)
        return True

    @property
    def is_paused(self) -> bool:
        with self._lock:
            return self._paused

    # --- estado observável ---------------------------------------------------

    @property
    def recorded_seconds(self) -> float:
        """Segundos de áudio **efetivamente gravado** — exclui as pausas (FR-009).

        Zero até o primeiro frame chegar: antes disso não existe áudio, e contar o
        tempo de inicialização do WASAPI como gravação desalinharia as pausas.
        """
        with self._lock:
            total = self._accumulated_recorded
            if not self._paused and self._segment_started is not None:
                total += monotonic() - self._segment_started
            return total

    @property
    def wall_seconds(self) -> float:
        return monotonic() - self._started_wall if self._started_wall else 0.0

    @property
    def paused_seconds(self) -> float:
        with self._lock:
            total = self._paused_wall_total
            if self._paused and self._paused_wall_started:
                total += monotonic() - self._paused_wall_started
            return total

    def levels(self) -> dict[TrackSource, float]:
        """Nível em dBFS por trilha, para o tooltip da bandeja (FR-007)."""
        with self._lock:
            return dict(self._levels)

    def stalled_tracks(self, timeout: float = WATCHDOG_TIMEOUT) -> list[TrackSource]:
        """Trilhas sem frames novos há mais que `timeout`."""
        agora = monotonic()
        with self._lock:
            return [
                source
                for source, quando in self._last_frame_at.items()
                if agora - quando > timeout
            ]

    def signal_windows(self) -> dict[TrackSource, np.ndarray] | None:
        """Janelas dos primeiros 5 s por trilha, ou `None` enquanto não completarem.

        Coletadas do que foi **lido**, não do que foi escrito: a pergunta de FR-006 é
        se o dispositivo está entregando som, e a pausa não muda a resposta.
        """
        necessario = int(signal_check.WINDOW_SECONDS * SAMPLE_RATE)
        with self._lock:
            if any(self._probe_frames[s] < necessario for s in TrackSource):
                return None
            return {
                source: np.concatenate(self._probe[source])[:necessario] for source in TrackSource
            }

    # --- laço de captura -----------------------------------------------------

    def _run_track(self, source: TrackSource, device) -> None:  # noqa: ANN001 — tipo da soundcard
        ensure_com_initialized()
        discontinuity_watcher.register_track(source.value)
        with self._lock:
            self._last_frame_at[source] = monotonic()

        caminho = self.session.wav_path(source)
        writer = WavWriter(caminho, track=source.value)
        backoff = _BACKOFF_INICIAL
        primeiro_frame_registrado = False

        try:
            writer.open()
            while not self._stop.is_set():
                try:
                    with device.recorder(
                        samplerate=SAMPLE_RATE, channels=device.channels
                    ) as gravador:
                        backoff = _BACKOFF_INICIAL
                        while not self._stop.is_set():
                            dados = gravador.record(numframes=self.frames_per_read)
                            mono = signal_check.to_mono(dados)

                            with self._lock:
                                self._last_frame_at[source] = monotonic()
                                self._levels[source] = signal_check.dbfs(mono)
                                self._coletar_janela(source, mono)
                                escrever = not self._paused
                                reabrir = self._reopen_requested[source]

                            if escrever:
                                writer.write(dados)
                                if not primeiro_frame_registrado and writer.first_frame_monotonic:
                                    primeiro_frame_registrado = True
                                    self._note_first_frame(writer.first_frame_monotonic)
                                    # Persistido **agora**, não no fim: um crash no meio
                                    # da reunião tem de deixar o carimbo em disco, senão
                                    # o áudio recuperado não é alinhável (R-04, FR-008).
                                    self._persistir_trilha(source, writer)

                            if reabrir:
                                with self._lock:
                                    self._reopen_requested[source] = False
                                log.warning(
                                    "trilha %s: reabrindo o endpoint por pedido do watchdog",
                                    source.value,
                                )
                                break
                except RuntimeError as erro:
                    # É aqui que chega AUDCLNT_E_DEVICE_INVALIDATED: a soundcard não
                    # trata, o HRESULT sobe como RuntimeError de dentro de record().
                    if self._stop.is_set():
                        break
                    log.warning(
                        "trilha %s: falha do dispositivo (%s). Reabrindo em %.1f s.",
                        source.value,
                        erro,
                        backoff,
                    )
                    time.sleep(backoff)
                    backoff = min(backoff * 2, _BACKOFF_MAXIMO)
                    device = self._reresolver(source) or device
        except (DiskFull, WriteFailed) as erro:
            self._fatal(source, erro)
        except Exception as erro:  # pragma: no cover — rede de segurança do thread
            log.exception("trilha %s: falha inesperada", source.value)
            self._fatal(source, erro)
        finally:
            writer.close()
            self._persistir_trilha(source, writer)

    def _note_first_frame(self, first_frame_monotonic: float) -> None:
        """Fixa a origem do relógio de áudio no primeiro frame escrito da sessão.

        A origem é `min(first_frame_monotonic)` das duas trilhas — exatamente a base
        que `merge.py` usa para calcular offsets. Assim `paused_at_recorded` e os
        tempos dos trechos transcritos ficam no mesmo eixo, sem correção posterior.

        A segunda trilha carimba alguns milissegundos depois da primeira; se ela vier
        **antes**, a origem é corrigida — e só enquanto nada foi contado ainda, para
        que uma correção jamais reescreva uma posição de pausa já registrada.
        """
        with self._lock:
            if self._audio_origin is None:
                self._audio_origin = first_frame_monotonic
                self._segment_started = first_frame_monotonic
                return
            if (
                first_frame_monotonic < self._audio_origin
                and self._accumulated_recorded == 0.0
                and not self._paused
            ):
                self._audio_origin = first_frame_monotonic
                self._segment_started = first_frame_monotonic

    def _coletar_janela(self, source: TrackSource, mono: np.ndarray) -> None:
        """Acumula a janela de verificação de sinal. Chamado já sob `self._lock`."""
        necessario = int(signal_check.WINDOW_SECONDS * SAMPLE_RATE)
        if self._probe_frames[source] >= necessario:
            return
        self._probe[source].append(np.array(mono, dtype=np.float32, copy=True))
        self._probe_frames[source] += mono.size

    def _persistir_trilha(self, source: TrackSource, writer: WavWriter) -> None:
        meta = self.session.tracks[source]
        meta.first_frame_monotonic = writer.first_frame_monotonic
        meta.sample_rate = writer.sample_rate
        meta.channels = writer.channels
        meta.discontinuity_count = writer.discontinuity_count
        with self._save_lock:
            try:
                self.session.save()
            except OSError as erro:
                log.error("não foi possível persistir session.json: %s", erro)

    def _reresolver(self, source: TrackSource):  # noqa: ANN201 — devolve dispositivo da soundcard
        """Reresolve o endpoint após troca de default.

        Necessário porque o endpoint de loopback é resolvido em `get_microphone()` e
        **não acompanha** a mudança de default: sem isto a gravação continuaria
        apontada para o dispositivo antigo, sem erro nenhum (D-06).
        """
        try:
            conjunto = resolve_devices()
        except Exception as erro:
            log.error("reresolução de dispositivos falhou: %s", erro)
            return None
        self._devices = conjunto
        return conjunto.mic if source is TrackSource.MIC else conjunto.system

    def _run_watchdog(self) -> None:
        """Vigia frames e mudanças de default; pede reabertura, não força nada.

        Honestamente: se a thread da trilha está **bloqueada** dentro de `record()`,
        ninguém aqui consegue desbloqueá-la — quem resolve esse caso é o
        `try/except RuntimeError`. O valor deste laço é (a) registrar a parada no log,
        onde o diagnóstico posterior vai encontrá-la, e (b) pedir reabertura para a
        trilha honrar assim que voltar a receber um pacote.
        """
        while not self._stop.wait(0.5):
            motivo = self.device_watcher.consume_change()
            if motivo:
                log.info("evento de dispositivo: %s — pedindo reabertura das trilhas", motivo)
                with self._lock:
                    for source in TrackSource:
                        self._reopen_requested[source] = True
                continue

            for source in self.stalled_tracks():
                log.warning(
                    "trilha %s sem frames por mais de %.1f s — tratando como evento de "
                    "dispositivo (D-06)",
                    source.value,
                    WATCHDOG_TIMEOUT,
                )
                with self._lock:
                    self._reopen_requested[source] = True
                    self._last_frame_at[source] = monotonic()  # não realarmar a cada 0,5 s

    def _fatal(self, source: TrackSource, erro: Exception) -> None:
        """Falha que encerra a sessão preservando o que já está em disco (T030)."""
        if self.fatal_error is None:
            self.fatal_error = erro
        log.error("trilha %s: falha fatal de gravação: %s", source.value, erro)
        self._stop.set()
        if self.on_fatal is not None:
            try:
                self.on_fatal(source, erro)
            except Exception:  # pragma: no cover
                log.exception("callback de falha fatal levantou exceção")
