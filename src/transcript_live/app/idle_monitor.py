"""Medidores de repouso: nível das duas trilhas antes de gravar (T033, FR-100, FR-102).

É o principal ganho da US2 — conferir o microfone **antes** da reunião, e não depois dela.
E é também a decisão mais cara desta feature, por um número medido em J-06:

| Medida | Valor |
|---|---|
| monitoramento das duas trilhas, 8,1 s | 0,781 s de CPU = **9,68% de um núcleo** |
| abrir + ler + fechar uma trilha | **257 ms** por ciclo |
| o mesmo microfone aberto duas vezes ao mesmo tempo | **funciona** (WASAPI compartilhado) |

Três consequências, e nenhuma é preferência:

1. **Monitorar custa o mesmo que gravar** (9,68% contra 8,3%). Deixar isso ligado com o
   aplicativo residente por 8 horas queimaria ~10% de um núcleo permanentemente sem gravar
   nada — exatamente a objeção que fez o projeto rejeitar residência antes. FR-101 e SC-044
   deixam de ser preferência e viram consequência de uma medição. Por isso o supervisor
   liga e desliga isto conforme a janela aparece e desaparece.
2. **257 ms por ciclo** torna barato ligar e desligar a cada mostrar/esconder. Não há
   motivo para manter o dispositivo aberto "por precaução".
3. O mic aceitar duas aberturas simultâneas significa que uma corrida entre este monitor e o
   início da gravação **não falha com erro** — ela passa despercebida e dobra o custo. Por
   isso o supervisor para este monitor **antes** de `DualRecorder.start()`, e isso é
   invariante, não boa intenção (T034).

**FR-102 é a razão de este módulo ser tão curto**: o áudio lido aqui não é gravado, escrito
em disco, transcrito nem transmitido. Ele existe apenas para produzir o número exibido, e
some do processo no instante seguinte. Não há `WavWriter`, não há `SessionRecord`, não há
caminho para disco — a garantia é a ausência de código, não uma promessa.
"""

from __future__ import annotations

import threading
import time

from ..logging_setup import get_logger
from ..session import SAMPLE_RATE, TrackSource, monotonic

log = get_logger("app.idle_monitor")

#: 100 ms por leitura, o mesmo de `capture.recorder`: granularidade suficiente para o
#: medidor e longe de transformar o laço em consumo de CPU.
FRAMES_POR_LEITURA = SAMPLE_RATE // 10

_BACKOFF_INICIAL = 0.25
_BACKOFF_MAXIMO = 2.0

#: Sem frame novo por mais que isto, o nível volta a `-inf` em vez de congelar no último
#: valor lido. Um medidor congelado num nível saudável é pior que um medidor no chão: ele
#: afirma que há sinal onde não há mais.
FRESHNESS_SECONDS = 1.0


class IdleMonitor:
    """Abre mic e loopback **apenas para nível**, e nada mais. Uma thread por trilha.

    Uso: `start()` quando a janela aparece, `stop()` quando ela desaparece, `levels()` a
    cada tique. `stop()` é idempotente e aguarda as threads: sem esperar, um `start()`
    imediatamente depois de um `stop()` deixaria a trilha antiga viva e o custo dobrado.
    """

    def __init__(self, *, frames_per_read: int = FRAMES_POR_LEITURA) -> None:
        self._frames_per_read = frames_per_read
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._levels: dict[TrackSource, float] = {s: float("-inf") for s in TrackSource}
        self._last_frame_at: dict[TrackSource, float] = {}
        self._error: str | None = None

    # --- ciclo de vida -------------------------------------------------------

    @property
    def running(self) -> bool:
        return bool(self._threads)

    @property
    def error(self) -> str | None:
        """Último problema de dispositivo observado, para a janela poder explicá-lo."""
        with self._lock:
            return self._error

    def start(self) -> bool:
        """Sobe as duas threads. Falso quando não há dispositivo utilizável.

        Falso **não** é erro fatal: FR-103 decide a disponibilidade por `resolve_devices()`
        no momento de gravar, não pelo medidor. Aqui a ausência de dispositivo só significa
        que os medidores ficam em `-inf` e a janela explica o motivo (risco RJ-06).
        """
        if self._threads:
            return True

        # Import tardio: `capture/` arrasta soundcard e fixa o apartamento COM do processo.
        # Quem só quer subir a janela não deve pagar por isso.
        from ..capture.devices import NoUsableDevice, resolve_devices

        try:
            dispositivos = resolve_devices()
        except NoUsableDevice as erro:
            with self._lock:
                self._error = str(erro)
                self._levels = {s: float("-inf") for s in TrackSource}
            log.info("monitoramento de repouso indisponível: %s", erro)
            return False

        with self._lock:
            self._error = None
        self._stop = threading.Event()
        alvos = {TrackSource.MIC: dispositivos.mic, TrackSource.SYSTEM: dispositivos.system}
        for source, device in alvos.items():
            thread = threading.Thread(
                target=self._run_track,
                args=(source, device),
                name=f"repouso-{source.value}",
                daemon=True,
            )
            thread.start()
            self._threads.append(thread)
        log.info("monitoramento de repouso iniciado: %s", dispositivos.describe())
        return True

    def stop(self) -> None:
        """Fecha os dispositivos e **aguarda** as threads. Idempotente."""
        if not self._threads:
            return
        self._stop.set()
        for thread in self._threads:
            thread.join(timeout=2.0)
            if thread.is_alive():
                log.warning("thread %s do monitoramento de repouso não encerrou", thread.name)
        self._threads.clear()
        with self._lock:
            self._levels = {s: float("-inf") for s in TrackSource}
            self._last_frame_at.clear()
        log.info("monitoramento de repouso encerrado; nenhum dispositivo aberto (FR-101)")

    # --- leitura -------------------------------------------------------------

    def levels(self) -> dict[TrackSource, float]:
        """Nível em dBFS por trilha. `-inf` quando a trilha não entrega frame há 1 s."""
        agora = monotonic()
        with self._lock:
            resultado: dict[TrackSource, float] = {}
            for source in TrackSource:
                quando = self._last_frame_at.get(source)
                if quando is None or agora - quando > FRESHNESS_SECONDS:
                    resultado[source] = float("-inf")
                else:
                    resultado[source] = self._levels[source]
            return resultado

    # --- thread por trilha ---------------------------------------------------

    def _run_track(self, source: TrackSource, device) -> None:  # noqa: ANN001 — soundcard
        from ..capture import signal_check
        from ..capture.devices import ensure_com_initialized

        ensure_com_initialized()
        backoff = _BACKOFF_INICIAL
        while not self._stop.is_set():
            try:
                with device.recorder(
                    samplerate=SAMPLE_RATE, channels=device.channels
                ) as gravador:
                    backoff = _BACKOFF_INICIAL
                    while not self._stop.is_set():
                        dados = gravador.record(numframes=self._frames_per_read)
                        nivel = signal_check.dbfs(signal_check.to_mono(dados))
                        with self._lock:
                            self._levels[source] = nivel
                            self._last_frame_at[source] = monotonic()
                        # `dados` sai de escopo aqui e nunca chega a disco (FR-102).
            except RuntimeError as erro:
                # Mesmo caminho de `capture.recorder`: a soundcard não trata
                # AUDCLNT_E_DEVICE_INVALIDATED e o HRESULT sobe como RuntimeError.
                if self._stop.is_set():
                    break
                log.info(
                    "trilha %s de repouso: %s — reabrindo em %.2f s", source.value, erro, backoff
                )
                with self._lock:
                    self._error = str(erro)
                time.sleep(backoff)
                backoff = min(backoff * 2, _BACKOFF_MAXIMO)
            except Exception as erro:  # noqa: BLE001 — rede de segurança da thread
                log.warning("trilha %s de repouso falhou: %s", source.value, erro)
                with self._lock:
                    self._error = str(erro)
                break
