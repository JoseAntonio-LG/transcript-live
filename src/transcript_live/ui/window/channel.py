"""O canal, do lado do filho: recebe retrato, envia comando, sai se o pipe quebrar (T011).

Três regras do contrato vivem aqui (contracts/window-ipc.md):

- **Regra 5 — o canal nunca bloqueia.** O consumo é `conn.poll(0)` dentro do `after()` do
  Tk. Um `recv()` sem checar `poll()` bloquearia o `mainloop`, e uma janela travada é pior
  que uma janela ausente.
- **Regra 1 — a janela não decide nada.** Este objeto só transporta; o `Request` que sobe é
  um pedido, nunca uma decisão já tomada.
- **Ciclo de vida** — pipe quebrado significa que o núcleo morreu ou fechou. O filho
  **sai**, e é isso que impede uma janela órfã de ficar de pé mostrando estado congelado
  quando o pai sai por `os._exit` (RJ-02).

Só o retrato mais recente importa: `drain()` devolve tudo o que chegou e quem chama pinta o
último. O retrato é completo a cada envio (não incremental), então descartar os
intermediários não perde nada — e evita que uma janela que ficou 200 ms sem CPU pinte uma
fila de estados velhos um por um.
"""

from __future__ import annotations

from ...logging_setup import get_logger
from ...app.commands import Request, WindowCommand

log = get_logger("ui.window.channel")


class WindowChannel:
    """Ponta do filho. `closed` é a única coisa que o `mainloop` precisa vigiar."""

    def __init__(self, conn) -> None:  # noqa: ANN001 — multiprocessing.connection.Connection
        self._conn = conn
        self._closed = False

    @property
    def closed(self) -> bool:
        return self._closed

    def drain(self) -> list[object]:
        """Tudo o que chegou, sem bloquear. Lista vazia é o caso normal entre tiques."""
        recebidos: list[object] = []
        if self._closed:
            return recebidos
        try:
            while self._conn.poll(0):
                recebidos.append(self._conn.recv())
        except (EOFError, BrokenPipeError, OSError) as erro:
            self._mark_closed("recebendo", erro)
        return recebidos

    def send(self, command: WindowCommand, payload: object = None) -> bool:
        """Envia um pedido ao núcleo. Falso significa "não há mais núcleo"."""
        if self._closed:
            return False
        try:
            self._conn.send(Request(command=command, payload=payload))
            return True
        except (EOFError, BrokenPipeError, OSError) as erro:
            self._mark_closed("enviando", erro)
            return False

    def close(self) -> None:
        self._closed = True
        try:
            self._conn.close()
        except Exception:  # noqa: BLE001 — encerrando de qualquer forma
            pass

    def _mark_closed(self, momento: str, erro: BaseException) -> None:
        if self._closed:
            return
        self._closed = True
        log.warning("canal com o núcleo quebrou %s (%s) — a janela vai encerrar", momento, erro)
