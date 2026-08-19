"""Atalhos globais com `RegisterHotKey` puro via `ctypes` (D-14, FR-005).

**Escolha de segurança, não de conveniência.** `keyboard` e `pynput` instalam
`SetWindowsHookEx(WH_KEYBOARD_LL)`, que entrega **toda** tecla digitada no sistema ao
nosso processo — a primitiva de um keylogger. Antivírus e EDR marcam o padrão, não a
intenção, e o próprio README da `keyboard` admite: *"This program makes no attempt to
hide itself, so don't use it for keyloggers."* `RegisterHotKey` declara **uma**
combinação ao SO e recebe só ela.

A `keyboard` também está descartada por medição: neste teclado ABNT2 ela reporta
`scan_code = -66` (lixo, bug conhecido em layouts não-US) e `keyboard.send('a')` não
gerou evento nenhum.

Três regras que vieram de medição:

1. **`MOD_NOREPEAT` sempre.** Sem ele, segurar a tecla dispara pausar/retomar dezenas
   de vezes.
2. **Registrar e bombear mensagens na MESMA thread.** `RegisterHotKey` amarra o atalho
   à thread que o registrou; `GetMessageW` em outra thread nunca receberia
   `WM_HOTKEY`. O encerramento é por `PostThreadMessageW(tid, WM_QUIT)` — `Ctrl+C` não
   interrompe uma thread parada em `GetMessageW`, e sob `pythonw.exe` não existe
   `Ctrl+C` nenhum.
3. **Conferir o retorno booleano.** É a **única** forma de detectar colisão em runtime:
   não existe API para enumerar quem detém um atalho. Sucesso no registro também não
   prova ausência de conflito — quem rouba com hook é invisível a qualquer sondagem
   (nesta máquina o NVIDIA detém `Alt+Z`, `Alt+F9`, `Alt+F1`, e há serviço da Logitech
   com bindings de firmware abaixo de qualquer hook Win32).

O callback roda **na thread do atalho**. Ele só enfileira e retorna (D-17).
"""

from __future__ import annotations

import ctypes
import threading
from ctypes import wintypes
from typing import Callable, Mapping

from ..logging_setup import get_logger

log = get_logger("ui.hotkeys")

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
#: Sem isto, manter a tecla pressionada dispara a ação dezenas de vezes (D-14).
MOD_NOREPEAT = 0x4000

WM_HOTKEY = 0x0312
WM_QUIT = 0x0012

_MODIFICADORES = {
    "ctrl": MOD_CONTROL,
    "control": MOD_CONTROL,
    "alt": MOD_ALT,
    "shift": MOD_SHIFT,
    "win": MOD_WIN,
    "super": MOD_WIN,
}

#: Teclas nomeadas. Letras e dígitos usam o próprio código ASCII maiúsculo.
_TECLAS = {
    "space": 0x20,
    "enter": 0x0D,
    "return": 0x0D,
    "esc": 0x1B,
    "escape": 0x1B,
    "tab": 0x09,
    "backspace": 0x08,
    "insert": 0x2D,
    "delete": 0x2E,
    "del": 0x2E,
    "home": 0x24,
    "end": 0x23,
    "pageup": 0x21,
    "pagedown": 0x22,
    "left": 0x25,
    "up": 0x26,
    "right": 0x27,
    "down": 0x28,
    "pause": 0x13,
    "print": 0x2C,
    **{f"f{n}": 0x6F + n for n in range(1, 25)},
}

_ERROR_HOTKEY_ALREADY_REGISTERED = 1409


class HotkeyError(ValueError):
    """Especificação de atalho inválida no arquivo de configuração."""


def parse_hotkey(spec: str) -> tuple[int, int]:
    """`"Ctrl+Alt+Shift+X"` → `(modificadores, virtual-key)`.

    `MOD_NOREPEAT` é somado aqui, e não no chamador: esquecê-lo é o erro que a
    medição pegou, então ele não é opcional em nenhum caminho.
    """
    partes = [p.strip() for p in str(spec).split("+") if p.strip()]
    if not partes:
        raise HotkeyError(f"atalho vazio: {spec!r}")

    modificadores = MOD_NOREPEAT
    tecla: int | None = None

    for parte in partes:
        chave = parte.lower()
        if chave in _MODIFICADORES:
            modificadores |= _MODIFICADORES[chave]
            continue
        if tecla is not None:
            raise HotkeyError(f"atalho {spec!r} tem mais de uma tecla principal")
        if chave in _TECLAS:
            tecla = _TECLAS[chave]
        elif len(parte) == 1 and (parte.isalpha() or parte.isdigit()):
            tecla = ord(parte.upper())
        else:
            raise HotkeyError(f"tecla desconhecida em {spec!r}: {parte!r}")

    if tecla is None:
        raise HotkeyError(f"atalho {spec!r} não tem tecla principal, só modificadores")
    if modificadores == MOD_NOREPEAT:
        raise HotkeyError(
            f"atalho {spec!r} não tem modificador — um atalho global sem Ctrl/Alt/Shift/Win "
            "capturaria a tecla no sistema inteiro"
        )
    return modificadores, tecla


class HotkeyManager:
    """Registra os atalhos e bombeia mensagens numa thread dedicada.

    `on_hotkey(nome)` roda **na thread do atalho** — a implementação deve apenas
    enfileirar. `failed` lista os nomes que não registraram, para o tooltip e o menu
    poderem mostrar "atalho indisponível" e o usuário saber que precisa da bandeja.
    """

    def __init__(
        self,
        bindings: Mapping[str, str],
        on_hotkey: Callable[[str], None],
    ) -> None:
        self.bindings = dict(bindings)
        self.on_hotkey = on_hotkey
        self.registered: dict[str, str] = {}
        self.failed: dict[str, str] = {}
        self._thread: threading.Thread | None = None
        self._thread_id: int | None = None
        self._ready = threading.Event()
        self._stop = threading.Event()

    # --- ciclo de vida -------------------------------------------------------

    def start(self, timeout: float = 5.0) -> bool:
        """Sobe a thread e espera o resultado do registro.

        Devolve se **todos** os atalhos registraram. Falso não é fatal: a bandeja
        continua sendo via equivalente (FR-005), e é isso que o contrato manda expor.
        """
        if self._thread is not None:
            raise RuntimeError("HotkeyManager já iniciado")
        self._thread = threading.Thread(target=self._run, name="atalhos", daemon=True)
        self._thread.start()
        self._ready.wait(timeout)
        return not self.failed

    def stop(self) -> None:
        """Encerra a bomba de mensagens da thread do atalho."""
        self._stop.set()
        if self._thread_id is not None:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            user32.PostThreadMessageW(
                wintypes.DWORD(self._thread_id), wintypes.UINT(WM_QUIT), 0, 0
            )
        if self._thread is not None:
            self._thread.join(timeout=3.0)
            if self._thread.is_alive():
                log.warning("thread de atalhos não encerrou em 3 s")
            self._thread = None

    @property
    def all_available(self) -> bool:
        return not self.failed

    def describe_failures(self) -> str:
        return ", ".join(f"{nome} ({spec})" for nome, spec in self.failed.items())

    # --- thread do atalho ----------------------------------------------------

    def _run(self) -> None:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        self._thread_id = ctypes.windll.kernel32.GetCurrentThreadId()

        identificadores: dict[int, str] = {}
        try:
            for indice, (nome, spec) in enumerate(self.bindings.items(), start=1):
                try:
                    modificadores, tecla = parse_hotkey(spec)
                except HotkeyError as erro:
                    log.error("atalho %s inválido: %s", nome, erro)
                    self.failed[nome] = str(spec)
                    continue

                # hWnd=NULL amarra o atalho a esta thread, que é a que bombeia.
                if user32.RegisterHotKey(None, indice, modificadores, tecla):
                    identificadores[indice] = nome
                    self.registered[nome] = str(spec)
                    log.info("atalho registrado: %s = %s", nome, spec)
                else:
                    erro = ctypes.get_last_error()
                    self.failed[nome] = str(spec)
                    if erro == _ERROR_HOTKEY_ALREADY_REGISTERED:
                        log.warning(
                            "atalho %s (%s) já está tomado por outro programa. Não existe "
                            "API para saber por quem — troque a combinação em "
                            "config/settings.toml. A bandeja continua funcionando.",
                            nome,
                            spec,
                        )
                    else:
                        log.warning(
                            "falha ao registrar o atalho %s (%s): erro %d", nome, spec, erro
                        )
        finally:
            self._ready.set()

        if not identificadores:
            log.warning("nenhum atalho registrado — o controle fica só pela bandeja")
            return

        self._pump(user32, identificadores)

        for indice in identificadores:
            user32.UnregisterHotKey(None, indice)
        log.info("atalhos liberados")

    def _pump(self, user32, identificadores: dict[int, str]) -> None:  # noqa: ANN001
        mensagem = wintypes.MSG()
        while not self._stop.is_set():
            resultado = user32.GetMessageW(ctypes.byref(mensagem), None, 0, 0)
            if resultado in (0, -1):  # WM_QUIT ou erro
                break
            if mensagem.message == WM_HOTKEY:
                nome = identificadores.get(int(mensagem.wParam))
                if nome is None:
                    continue
                try:
                    # Só enfileirar. Trabalho aqui atrasaria o próximo atalho.
                    self.on_hotkey(nome)
                except Exception:  # pragma: no cover
                    log.exception("callback do atalho %s levantou exceção", nome)
