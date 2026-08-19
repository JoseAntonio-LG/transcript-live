"""Instância única do **aplicativo** e o pedido "traga a janela para a frente" (T009, J-11).

Dois objetos nomeados do Windows, no mesmo idioma de `ctypes` que `session.InstanceLock` já
usa — nenhuma dependência nova:

- **`Local\\TranscriptLive.App`**, mutex do aplicativo. O mutex que já existia,
  `Local\\TranscriptLive.Recording`, **não muda de papel**: ele guarda a gravação. Este
  guarda o aplicativo, que a partir desta feature pode estar de pé sem gravar nada — e a
  distinção importa, porque duas sessões seguidas no mesmo residente tomam e soltam o
  primeiro enquanto o segundo permanece tomado (risco RJ-05).
- **`Local\\TranscriptLive.ShowWindow`**, evento nomeado de reinício automático. A segunda
  instância aciona o evento e **sai imediatamente**; a primeira o consulta no tique de 4 Hz
  que já existe e mostra a janela em no máximo um tique — 0,25 s medidos em J-11 (FR-094).

Rejeitados em J-11: soquete em `127.0.0.1` (abre porta e pode provocar aviso de firewall),
pipe nomeado (muito código para transportar zero bytes — a única mensagem é "mostre a
janela") e arquivo-sinalizador com varredura (frágil a queda).

O escopo `Local\\` basta: o uso é de um usuário numa máquina.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes

from ..logging_setup import get_logger

log = get_logger("app.single_instance")

_ERROR_ALREADY_EXISTS = 183
_WAIT_OBJECT_0 = 0x00000000
_EVENT_MODIFY_STATE = 0x0002
_SYNCHRONIZE = 0x00100000

APP_MUTEX_NAME = "Local\\TranscriptLive.App"
SHOW_WINDOW_EVENT_NAME = "Local\\TranscriptLive.ShowWindow"


def _kernel32():  # noqa: ANN202 — WinDLL
    return ctypes.WinDLL("kernel32", use_last_error=True)


class AppInstanceLock:
    """Mutex do aplicativo. Falso em `acquire()` significa "já existe um residente".

    Mutex nomeado e não arquivo de PID pela mesma razão de `session.InstanceLock`: o SO
    libera o handle quando o processo morre, de qualquer forma que morra. Um arquivo
    sobreviveria a um crash e passaria a mentir que o aplicativo está de pé, exigindo
    limpeza manual justamente depois de uma falha.
    """

    def __init__(self, name: str = APP_MUTEX_NAME) -> None:
        self._name = name
        self._handle: int | None = None

    def acquire(self) -> bool:
        kernel32 = _kernel32()
        kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
        kernel32.CreateMutexW.restype = wintypes.HANDLE

        handle = kernel32.CreateMutexW(None, True, self._name)
        erro = ctypes.get_last_error()
        if not handle:
            log.error("não foi possível criar o mutex do aplicativo (erro %d)", erro)
            return False
        if erro == _ERROR_ALREADY_EXISTS:
            kernel32.CloseHandle(handle)
            log.info("o aplicativo já está em execução — esta instância vai apenas pedir a janela")
            return False
        self._handle = handle
        return True

    def release(self) -> None:
        if self._handle is None:
            return
        kernel32 = _kernel32()
        kernel32.ReleaseMutex(wintypes.HANDLE(self._handle))
        kernel32.CloseHandle(wintypes.HANDLE(self._handle))
        self._handle = None


class ShowWindowEvent:
    """Evento nomeado de **reinício automático**: um `signal()` = um `consume()`.

    Reinício automático (`bManualReset=False`) e não manual, de propósito: a espera com
    tempo zero que `consume()` faz já rearma o evento, então não existe estado a limpar e
    dois pedidos em sequência não colapsam num só por esquecimento de reset.
    """

    def __init__(self, name: str = SHOW_WINDOW_EVENT_NAME) -> None:
        self._name = name
        self._handle: int | None = None

    # --- lado de quem escuta (a primeira instância) --------------------------

    def open_for_listening(self) -> bool:
        """Cria (ou abre) o evento. Falso significa "siga sem esta camada"."""
        kernel32 = _kernel32()
        kernel32.CreateEventW.argtypes = [
            wintypes.LPVOID,
            wintypes.BOOL,
            wintypes.BOOL,
            wintypes.LPCWSTR,
        ]
        kernel32.CreateEventW.restype = wintypes.HANDLE
        handle = kernel32.CreateEventW(None, False, False, self._name)
        if not handle:
            log.warning(
                "não foi possível criar o evento %s (erro %d) — o atalho acionado duas "
                "vezes simplesmente não trará a janela para a frente",
                self._name,
                ctypes.get_last_error(),
            )
            return False
        self._handle = handle
        return True

    def consume(self) -> bool:
        """Houve pedido desde a última consulta? Não bloqueia (espera de 0 ms)."""
        if self._handle is None:
            return False
        kernel32 = _kernel32()
        kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.WaitForSingleObject.restype = wintypes.DWORD
        return (
            kernel32.WaitForSingleObject(wintypes.HANDLE(self._handle), 0) == _WAIT_OBJECT_0
        )

    def close(self) -> None:
        if self._handle is None:
            return
        _kernel32().CloseHandle(wintypes.HANDLE(self._handle))
        self._handle = None

    # --- lado de quem pede (a segunda instância) -----------------------------

    def signal(self) -> bool:
        """Pede que a instância de pé mostre a janela, e devolve se conseguiu.

        Abre o evento existente em vez de criá-lo: se ele não existe, não há primeira
        instância escutando, e criar um evento para acioná-lo em seguida não avisaria
        ninguém — devolver falso é o que permite ao chamador tratar a corrida (o residente
        morreu entre a checagem do mutex e este pedido).
        """
        kernel32 = _kernel32()
        kernel32.OpenEventW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
        kernel32.OpenEventW.restype = wintypes.HANDLE
        handle = kernel32.OpenEventW(_EVENT_MODIFY_STATE | _SYNCHRONIZE, False, self._name)
        if not handle:
            log.warning(
                "evento %s não existe (erro %d): não há instância escutando",
                self._name,
                ctypes.get_last_error(),
            )
            return False
        try:
            kernel32.SetEvent.argtypes = [wintypes.HANDLE]
            kernel32.SetEvent.restype = wintypes.BOOL
            return bool(kernel32.SetEvent(wintypes.HANDLE(handle)))
        finally:
            kernel32.CloseHandle(wintypes.HANDLE(handle))
