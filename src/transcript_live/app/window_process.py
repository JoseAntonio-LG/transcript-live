"""O processo da janela, do lado do núcleo: spawn, envio e morte percebida (T013, J-03).

**O achado que este módulo existe para honrar**: sem `filho.close()` no pai, a morte da
janela é *invisível*. Medido em J-03, matando o processo com `TerminateProcess` e
continuando a enviar estado:

| Configuração | Resultado após matar a janela |
|---|---|
| sem `filho.close()` no pai | **12 envios bem-sucedidos, 0 erros** — o núcleo nunca percebe |
| com `filho.close()` no pai | `BrokenPipeError: [WinError 232]` no **primeiro** envio |

O pai continuaria segurando um handle da ponta de leitura, então o pipe nunca quebraria e o
núcleo pintaria estado para um processo morto indefinidamente. Nos dois casos a captura
**sobrevive** — SC-045 vale de qualquer modo —, mas só com o fechamento ele consegue
*perceber* e reagir.

**Consequência de desenho, e é a regra 3 do contrato**: `BrokenPipeError`/`OSError` no envio
significa "não há janela", **nunca** "a sessão acabou". O núcleo registra, marca a janela
como ausente e segue gravando (FR-126). Reabrir sobe um processo novo.
"""

from __future__ import annotations

import multiprocessing
from pathlib import Path

from ..logging_setup import get_logger
from .commands import Directive, Request
from .prefs import WindowPrefs

log = get_logger("app.window_process")

#: Nome do processo filho. Vira também o nome do arquivo de log dele
#: (`transcript-live-janela.log`, ver `logging_setup.default_log_path`).
WINDOW_PROCESS_NAME = "janela"

#: Espera máxima pelo filho no encerramento, o mesmo valor de `WORKER_JOIN_SECONDS` na
#: ordem de grandeza mas bem menor: a janela não tem trabalho a terminar, só um `mainloop` a
#: deixar. Passado isto, ela é terminada — uma janela pendurada não pode segurar a saída do
#: aplicativo (RJ-02).
WINDOW_JOIN_SECONDS = 5.0


class WindowProcess:
    """Fachada do processo da janela. Todos os métodos são não bloqueantes menos `stop()`.

    `present` responde "existe janela para pintar?". Falso não é erro em nenhum caminho: a
    janela pode nunca ter subido (sem Tcl/Tk), pode ter sido fechada pelo usuário, pode ter
    sido morta à mão. O supervisor segue igual (FR-127).
    """

    def __init__(self, *, app_name: str = "Transcript.Live") -> None:
        self._app_name = app_name
        self._ctx = multiprocessing.get_context("spawn")
        self._conn = None
        self._processo = None

    # --- ciclo de vida -------------------------------------------------------

    @property
    def present(self) -> bool:
        return bool(
            self._processo is not None and self._processo.is_alive() and self._conn is not None
        )

    def spawn(self, prefs: WindowPrefs, *, log_path: Path | None = None) -> bool:
        """Sobe o processo. Falso quando não foi possível — e a gravação segue sem janela.

        Medido em J-02: 177 ms do `spawn` até a janela desenhada, o que cabe folgado nos
        2 s de SC-040.
        """
        if self.present:
            return True
        self.stop(reason="substituindo um processo de janela morto")

        # Import tardio: `spawn` precisa que o alvo seja uma função de módulo, e importar
        # `ui.window.__main__` aqui é o que faz o `pickle` encontrá-la no filho. O módulo
        # em si não arrasta nada de pesado — ele levanta o Tk dentro da função.
        from ..ui.window.__main__ import window_main

        try:
            pai, filho = self._ctx.Pipe(duplex=True)
            self._processo = self._ctx.Process(
                target=window_main,
                args=(filho, prefs, self._app_name),
                name=WINDOW_PROCESS_NAME,
                daemon=False,  # é aguardado explicitamente; `os._exit` não espera filho
            )
            self._processo.start()
            # **A linha de J-03.** Sem ela o pai segura a ponta de leitura do filho, o pipe
            # nunca quebra e a morte da janela fica invisível.
            filho.close()
            self._conn = pai
            log.info("processo da janela iniciado (pid %s)", self._processo.pid)
            return True
        except Exception:
            log.exception("não foi possível iniciar o processo da janela")
            self._processo = None
            self._conn = None
            return False

    def stop(self, *, timeout: float = WINDOW_JOIN_SECONDS, reason: str = "") -> None:
        """Envia a sentinela, **aguarda** o filho e só então desiste dele (RJ-02).

        Aguardar não é opcional: o aplicativo sai por `hard_exit`/`os._exit`, que não espera
        filho nenhum, e uma janela órfã ficaria de pé mostrando estado congelado.
        """
        if self._processo is None:
            self._close_conn()
            return
        if reason:
            log.info("encerrando o processo da janela: %s", reason)
        if self._conn is not None and self._processo.is_alive():
            try:
                self._conn.send(Directive.SHUTDOWN)
            except (EOFError, BrokenPipeError, OSError):
                pass  # já não há janela; o `join` abaixo confirma
        self._close_conn()
        self._processo.join(timeout)
        if self._processo.is_alive():
            log.warning("a janela não encerrou em %.0f s — terminando", timeout)
            self._processo.terminate()
            self._processo.join(2.0)
        self._processo = None

    # --- tráfego -------------------------------------------------------------

    def send_state(self, state) -> bool:  # noqa: ANN001 — app.presentation.PresentationState
        """Entrega o retrato. Falso = não há janela; **nunca** = a sessão acabou (regra 3).

        Custo medido de um envio: 96 µs, ou 0,04% de um núcleo a 4 Hz (J-02).
        """
        return self._send(state)

    def show(self) -> bool:
        """Traz a janela existente para a frente — `deiconify()` no processo que já roda."""
        return self._send(Directive.SHOW)

    def poll(self) -> list[Request]:
        """Pedidos acumulados da janela, sem bloquear."""
        if self._conn is None:
            return []
        pedidos: list[Request] = []
        try:
            while self._conn.poll(0):
                mensagem = self._conn.recv()
                if isinstance(mensagem, Request):
                    pedidos.append(mensagem)
                else:
                    log.warning("mensagem inesperada da janela: %r", type(mensagem))
        except (EOFError, BrokenPipeError, OSError) as erro:
            self._note_absent("recebendo", erro)
        return pedidos

    # --- interno -------------------------------------------------------------

    def _send(self, mensagem: object) -> bool:
        if self._conn is None:
            return False
        try:
            self._conn.send(mensagem)
            return True
        except (EOFError, BrokenPipeError, OSError) as erro:
            self._note_absent("enviando", erro)
            return False

    def _note_absent(self, momento: str, erro: BaseException) -> None:
        log.warning(
            "canal com a janela quebrou %s (%s) — janela marcada como ausente; a sessão "
            "segue (FR-126)",
            momento,
            erro,
        )
        self._close_conn()
        if self._processo is not None and not self._processo.is_alive():
            self._processo = None

    def _close_conn(self) -> None:
        if self._conn is None:
            return
        try:
            self._conn.close()
        except Exception:  # noqa: BLE001
            pass
        self._conn = None
