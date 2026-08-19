"""Resolução dos dois endpoints e vigilância de troca de dispositivo (D-06, FR-001).

São **duas fontes independentes**: o microfone default e o loopback do alto-falante
default. O loopback é tap no pipeline do SO, e é por isso que funciona com fone de
ouvido — o som não precisa sair em nenhum alto-falante físico (FR-002).

**O loopback é resolvido pelo `id` do endpoint, não pelo nome.** Medido numa máquina com
**dois** dispositivos de saída — o alto-falante embutido e a saída de áudio do monitor pela
placa de vídeo, cenário comum em qualquer estação com monitor externo. `get_microphone()`
faz casamento aproximado de string: passar nome é apostar em qual dos dois ele escolhe.

**Troca de dispositivo é defesa em profundidade tripla**, porque cada camada falha de
um jeito diferente:

1. `MMNotificationClient` do `pycaw` avisa que o default mudou. O callback **tem** de
   ser não-bloqueante: ele roda numa thread do WASAPI, e trabalho ali trava o
   subsistema de áudio do processo. Aqui ele só seta um `Event` e sai.
2. Watchdog de frames no `recorder`: nenhum frame por >1 s numa trilha que deveria
   estar ativa também é evento de dispositivo.
3. `try/except RuntimeError` em volta do `record()`, com reabertura e backoff — a
   `soundcard` **não trata** `AUDCLNT_E_DEVICE_INVALIDATED`, o HRESULT sobe como
   `RuntimeError` de dentro de `record()`.

O agravante que justifica as três: o endpoint de loopback é resolvido em
`get_microphone()` e **não acompanha** a mudança de default. Sem reresolver, a
gravação continua "funcionando" apontada para o dispositivo antigo.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Any

# `soundcard` já foi importada por `capture/__init__.py`, que também fixou o
# apartamento COM em MTA. A ordem é medida e está documentada lá — não reordene.
import soundcard

from ..logging_setup import get_logger

log = get_logger("capture.devices")


class NoUsableDevice(RuntimeError):
    """Nenhum dispositivo de áudio utilizável. Código de saída 2 (contracts/cli.md)."""


@dataclass(frozen=True)
class DeviceSet:
    """Os dois endpoints resolvidos, com o número **nativo** de canais de cada um."""

    mic: Any
    system: Any

    @property
    def mic_name(self) -> str:
        return str(self.mic.name)

    @property
    def system_name(self) -> str:
        return str(self.system.name)

    @property
    def mic_channels(self) -> int:
        return int(self.mic.channels)

    @property
    def system_channels(self) -> int:
        return int(self.system.channels)

    def describe(self) -> str:
        return (
            f"mic='{self.mic_name}' ({self.mic_channels} canal/canais) · "
            f"loopback='{self.system_name}' ({self.system_channels} canal/canais)"
        )


def resolve_devices() -> DeviceSet:
    """Resolve microfone default e loopback do alto-falante default.

    Raises:
        NoUsableDevice: quando falta o microfone ou o loopback. A mensagem distingue
            os dois casos, porque a correção é diferente em cada um.
    """
    try:
        mic = soundcard.default_microphone()
    except Exception as erro:  # a soundcard levanta RuntimeError genérico
        raise NoUsableDevice(
            "nenhum microfone default encontrado. Verifique em Configurações → "
            "Sistema → Som se há um dispositivo de entrada ativo."
        ) from erro

    try:
        speaker = soundcard.default_speaker()
    except Exception as erro:
        raise NoUsableDevice(
            "nenhum dispositivo de saída default encontrado — sem ele não existe "
            "loopback para capturar o áudio dos participantes."
        ) from erro

    try:
        system = soundcard.get_microphone(str(speaker.id), include_loopback=True)
    except Exception as erro:
        raise NoUsableDevice(
            f"o alto-falante default ('{speaker.name}') não expôs endpoint de "
            "loopback. Sem ele, só a sua voz seria gravada."
        ) from erro

    conjunto = DeviceSet(mic=mic, system=system)
    log.info("dispositivos resolvidos: %s", conjunto.describe())
    return conjunto


def ensure_com_initialized() -> None:
    """`CoInitializeEx` na thread atual, no apartamento do processo.

    Obrigatório antes de qualquer chamada COM numa thread nova (D-06). `comtypes`
    inicializa COM sozinho apenas na thread que o importou; as threads de captura e a
    de vigilância precisam fazê-lo explicitamente.
    """
    import comtypes

    try:
        comtypes.CoInitializeEx()
    except OSError as erro:
        # RPC_E_CHANGED_MODE aqui significaria apartamento divergente — vale registrar
        # em vez de estourar, porque a thread ainda pode ser utilizável.
        log.warning("CoInitializeEx falhou na thread %s: %s", threading.current_thread().name, erro)


class DeviceWatcher:
    """Avisa que o dispositivo default mudou, sem bloquear a thread do WASAPI.

    Uso: `start()`, e depois `consume_change()` no laço de controle. O consumidor é
    quem decide reresolver os endpoints — este objeto não toca em captura.
    """

    def __init__(self) -> None:
        self.changed = threading.Event()
        self._enumerator: Any = None
        self._client: Any = None
        self._lock = threading.Lock()
        self._ultima_mudanca: str | None = None

    def start(self) -> bool:
        """Registra o callback. Falso significa "siga sem esta camada" (há duas outras)."""
        with self._lock:
            if self._client is not None:
                return True
            try:
                ensure_com_initialized()
                from pycaw.callbacks import MMNotificationClient
                from pycaw.pycaw import AudioUtilities

                watcher = self

                class _Client(MMNotificationClient):
                    """Callback do WASAPI. **Só seta flag e sai** — nada de trabalho aqui."""

                    def on_default_device_changed(
                        self, flow, flow_id, role, role_id, default_device_id
                    ):  # noqa: ANN001 — assinatura ditada pelo pycaw
                        try:
                            watcher._sinalizar(f"default {flow}/{role} → {default_device_id}")
                        except Exception:  # pragma: no cover — nunca deixar subir para o COM
                            pass

                    def on_device_state_changed(self, device_id, new_state, new_state_id):  # noqa: ANN001
                        try:
                            watcher._sinalizar(f"estado de {device_id} → {new_state}")
                        except Exception:  # pragma: no cover
                            pass

                self._enumerator = AudioUtilities.GetDeviceEnumerator()
                self._client = _Client()
                self._enumerator.RegisterEndpointNotificationCallback(self._client)
                log.info("MMNotificationClient registrado")
                return True
            except Exception as erro:
                log.warning(
                    "não foi possível registrar o MMNotificationClient (%s). O watchdog "
                    "de frames e o tratamento de RuntimeError seguem cobrindo troca de "
                    "dispositivo.",
                    erro,
                )
                self._enumerator = None
                self._client = None
                return False

    def stop(self) -> None:
        with self._lock:
            if self._enumerator is not None and self._client is not None:
                try:
                    self._enumerator.UnregisterEndpointNotificationCallback(self._client)
                    log.info("MMNotificationClient desregistrado")
                except Exception as erro:
                    log.warning("falha ao desregistrar o MMNotificationClient: %s", erro)
            self._enumerator = None
            self._client = None

    def consume_change(self) -> str | None:
        """Devolve a descrição da última mudança e limpa a flag, ou `None`."""
        if not self.changed.is_set():
            return None
        self.changed.clear()
        with self._lock:
            motivo, self._ultima_mudanca = self._ultima_mudanca, None
        return motivo or "dispositivo default alterado"

    def _sinalizar(self, motivo: str) -> None:
        # Uma atribuição e um `set()`. É todo o trabalho que pode acontecer aqui.
        self._ultima_mudanca = motivo
        self.changed.set()
