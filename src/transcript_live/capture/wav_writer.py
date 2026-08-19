"""Escrita incremental de WAV à prova de crash, e a contagem de glitches (D-03, D-02).

**`wave.writeframes()`, sempre.** É contraintuitivo e foi verificado: `writeframes()`
chama `_patchheader()` a cada invocação, reescrevendo os tamanhos declarados de RIFF
e `data`. Matando o processo no meio da escrita de 3 s:

| Escritor | RIFF size | data size | `wave` lê? | `soundfile` lê? |
|---|---|---|---|---|
| `wave.writeframes` | OK | OK | 3,00 s ✔ | 3,00 s ✔ |
| `wave.writeframesraw` | errado | errado | só 1,00 s ✖ | só 1,00 s ✖ |
| `soundfile` + `flush()` | **errado (8)** | **errado (0)** | **falha** | 3,00 s |

A armadilha é do `soundfile`: seu `flush()` chama `sf_write_sync()`, que não atualiza
os tamanhos, e o arquivo fica ilegível para qualquer leitor estrito. Daí a regra:
`soundfile` só é usado na compressão para Opus, nunca na trilha em gravação.

**`fsync` a cada ~5 s** completa a proteção: o patch do cabeçalho sozinho pode estar
apenas no page cache, o que cobre kill de processo mas **não** queda de energia — e é
queda de energia que FR-008 e SC-005 nomeiam.

**Os avisos de descontinuidade da soundcard são contados, não silenciados.** Eles são
o sinal de glitch de captura (D-02); `discontinuity_count` em `session.json` é o que
permite, meses depois, saber que aquela reunião teve buraco no áudio.
"""

from __future__ import annotations

import errno
import logging
import os
import re
import threading
import wave
from pathlib import Path

import numpy as np

from ..logging_setup import get_logger
from ..session import CHANNELS, SAMPLE_RATE, monotonic

log = get_logger("capture.wav_writer")

#: Intervalo entre `fsync`. Cinco segundos é o compromisso: um `fsync` por bloco de
#: 100 ms castigaria o disco sem ganho, e a perda máxima aceita numa queda de energia
#: é medida em segundos.
FSYNC_INTERVAL_SECONDS = 5.0

#: Windows: `ERROR_DISK_FULL` e `ERROR_HANDLE_DISK_FULL`.
_WINERROR_DISK_FULL = (112, 39)

_ESCALA_INT16 = 32767.0


class WriteFailed(OSError):
    """Falha de escrita no WAV. A sessão termina limpa e preserva o que está em disco."""


class DiskFull(WriteFailed):
    """Disco cheio durante a gravação (spec.md § Edge Cases)."""


class DiscontinuityWatcher:
    """Conta avisos de descontinuidade da soundcard, atribuídos por thread.

    A `soundcard` emite `SoundcardRuntimeWarning: data discontinuity in recording` de
    dentro de `record()`, na thread da trilha. Contar por thread é o que permite
    atribuir o glitch à trilha certa — a mensagem em si não diz de qual dispositivo
    veio.

    Por que via log e não `warnings.catch_warnings`: este último manipula estado
    **global** do módulo `warnings` e não é seguro com duas threads capturando ao
    mesmo tempo. `logging.captureWarnings(True)` transforma cada aviso num registro no
    logger `py.warnings`, e um filtro ali é chamado uma vez por aviso, na thread que o
    emitiu.
    """

    _PADRAO = re.compile(r"discontinuit", re.IGNORECASE)

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._por_thread: dict[int, str] = {}
        self._contagem: dict[str, int] = {}
        self._instalado = False

    def install(self) -> None:
        """Liga a contagem. Idempotente."""
        with self._lock:
            if self._instalado:
                return
            logging.captureWarnings(True)
            logging.getLogger("py.warnings").addFilter(self._filtro)
            self._instalado = True

    def register_track(self, track: str) -> None:
        """Associa a thread **atual** a uma trilha. Chamar de dentro da thread."""
        with self._lock:
            self._por_thread[threading.get_ident()] = track
            self._contagem.setdefault(track, 0)

    def count(self, track: str) -> int:
        with self._lock:
            return self._contagem.get(track, 0)

    def _filtro(self, record: logging.LogRecord) -> bool:
        try:
            mensagem = record.getMessage()
        except Exception:  # pragma: no cover
            return True
        if self._PADRAO.search(mensagem):
            with self._lock:
                track = self._por_thread.get(threading.get_ident())
                if track is not None:
                    self._contagem[track] = self._contagem.get(track, 0) + 1
        return True  # nunca engolir o aviso: ele continua indo para o log


#: Único por processo — o filtro de log também é.
discontinuity_watcher = DiscontinuityWatcher()


def to_mono_int16(samples: np.ndarray) -> bytes:
    """Downmix para mono e conversão para PCM16.

    A captura acontece no número **nativo** de canais porque o README da soundcard
    avisa que gravação mono no WASAPI "records garbage" (D-02). O downmix é aqui, em
    NumPy, onde é verificável.
    """
    arr = np.asarray(samples, dtype=np.float32)
    mono = arr.mean(axis=1) if arr.ndim > 1 else arr
    np.clip(mono, -1.0, 1.0, out=mono)
    return (mono * _ESCALA_INT16).astype("<i2").tobytes()


class WavWriter:
    """Escritor de uma trilha. Não é thread-safe: um escritor por thread de captura."""

    def __init__(
        self,
        path: Path,
        *,
        sample_rate: int = SAMPLE_RATE,
        channels: int = CHANNELS,
        fsync_interval: float = FSYNC_INTERVAL_SECONDS,
        track: str | None = None,
    ) -> None:
        self.path = Path(path)
        self.sample_rate = sample_rate
        self.channels = channels
        self.fsync_interval = fsync_interval
        self.track = track or self.path.stem
        self.frames_written = 0
        self.first_frame_monotonic: float | None = None
        self._wave: wave.Wave_write | None = None
        self._raw = None
        self._ultimo_fsync = 0.0

    # --- ciclo de vida -------------------------------------------------------

    def open(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # O handle bruto é mantido para poder chamar `fsync` no descritor certo: o
        # objeto `Wave_write` não o expõe.
        self._raw = self.path.open("wb")
        self._wave = wave.open(self._raw, "wb")
        self._wave.setnchannels(self.channels)
        self._wave.setsampwidth(2)  # PCM16
        self._wave.setframerate(self.sample_rate)
        self._ultimo_fsync = monotonic()
        log.info("trilha %s aberta em %s", self.track, self.path)

    def write(self, samples: np.ndarray) -> None:
        """Escreve um bloco. Carimba `first_frame_monotonic` no primeiro deles.

        Raises:
            DiskFull: sem espaço em disco.
            WriteFailed: qualquer outra falha de escrita.
        """
        if self._wave is None:
            raise WriteFailed(f"trilha {self.track}: escrita antes de abrir o arquivo")

        dados = to_mono_int16(samples)
        if not dados:
            return

        primeiro = self.first_frame_monotonic is None
        if primeiro:
            # Carimbado **antes** da escrita: é o instante em que este áudio passou a
            # existir para nós, e é a base do offset entre as trilhas (R-04).
            self.first_frame_monotonic = monotonic()

        try:
            self._wave.writeframes(dados)  # NUNCA writeframesraw (D-03)
        except OSError as erro:
            raise self._classificar(erro) from erro

        self.frames_written += len(dados) // 2
        if primeiro:
            log.info(
                "trilha %s: primeiro frame em perf_counter=%.6f",
                self.track,
                self.first_frame_monotonic,
            )

        agora = monotonic()
        if agora - self._ultimo_fsync >= self.fsync_interval:
            self._ultimo_fsync = agora
            self.sync()

    def sync(self) -> None:
        """`flush` + `fsync`: cobre queda de energia, não só kill de processo."""
        if self._raw is None:
            return
        try:
            self._raw.flush()
            os.fsync(self._raw.fileno())
        except OSError as erro:
            raise self._classificar(erro) from erro

    def close(self) -> None:
        """Fecha o arquivo deixando o cabeçalho correto. Seguro chamar duas vezes."""
        if self._wave is not None:
            try:
                self._wave.close()  # reescreve os tamanhos uma última vez
            except OSError as erro:
                log.error("trilha %s: falha ao fechar o WAV: %s", self.track, erro)
            finally:
                self._wave = None
        if self._raw is not None:
            try:
                self._raw.flush()
                os.fsync(self._raw.fileno())
            except OSError as erro:
                log.error("trilha %s: falha no fsync final: %s", self.track, erro)
            finally:
                try:
                    self._raw.close()
                except OSError:
                    pass
                self._raw = None
        log.info(
            "trilha %s fechada: %d frames (%.2f s)",
            self.track,
            self.frames_written,
            self.seconds_written,
        )

    def __enter__(self) -> WavWriter:
        self.open()
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # --- estado --------------------------------------------------------------

    @property
    def seconds_written(self) -> float:
        return self.frames_written / self.sample_rate if self.sample_rate else 0.0

    @property
    def discontinuity_count(self) -> int:
        return discontinuity_watcher.count(self.track)

    # --- erros ---------------------------------------------------------------

    def _classificar(self, erro: OSError) -> WriteFailed:
        cheio = erro.errno == errno.ENOSPC or getattr(erro, "winerror", None) in _WINERROR_DISK_FULL
        if cheio:
            log.error("disco cheio ao gravar a trilha %s em %s", self.track, self.path)
            return DiskFull(
                f"sem espaço em disco para gravar {self.path.name}. "
                "A sessão foi encerrada e o áudio já capturado está preservado."
            )
        log.error("falha ao escrever a trilha %s: %s", self.track, erro)
        return WriteFailed(f"falha ao escrever {self.path.name}: {erro}")
