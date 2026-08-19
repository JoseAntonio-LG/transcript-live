"""O que atravessa o canal para cima, e as duas ordens que descem (contracts/window-ipc.md).

**Um enum só para tudo que a janela pode pedir**, e não `session.Command` direto. A razão
é a fronteira de processos: `session.Command` vive em `session.py`, e desempacotar um valor
dele no processo da janela importaria `session.py` lá dentro — exatamente o que a restrição
de import de `ui/window/` existe para impedir (FR-114, FR-128, T068). O contrato diz que a
janela enfileira "o mesmo comando" que o menu do ícone; quem garante isso é o supervisor,
que traduz os membros de sessão abaixo para os valores de `session.Command` e os põe na
**mesma fila do mesmo controlador** que a bandeja e os atalhos alimentam. A tradução é uma
linha e um dicionário; o caminho privilegiado que FR-114 proíbe continua não existindo,
porque continua não existindo um segundo caminho.

O sentido descendente carrega, além do retrato de apresentação, apenas as duas ordens de
`Directive`. Nenhuma mensagem, em nenhum sentido, carrega texto de transcrição ou segredo
(regra 4 do contrato).
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class WindowCommand(str, Enum):
    """Pedidos da janela ao núcleo. Um callback de widget envia um destes e retorna."""

    # --- comandos de sessão: traduzidos para `session.Command` pelo supervisor ---
    TOGGLE_PAUSE = "toggle_pause"
    STOP_REQUEST = "stop_request"

    # --- comandos de aplicativo: atendidos pelo próprio supervisor ---
    START = "start"
    #: Traga o painel para a frente. Vem do item "Abrir painel" do ícone (FR-095) e do
    #: evento nomeado que a segunda instância aciona (FR-094). Não vem da janela — ela já
    #: está na frente quando pode pedir qualquer coisa.
    SHOW_WINDOW = "show_window"
    #: Abre a pasta de uma sessão. Deixou de ser comando de sessão porque agora existem
    #: pastas a abrir quando não há sessão em curso — a do resultado e a de uma sessão
    #: interrompida —, e o `SessionController` só conhece a própria. Atendido pelo
    #: supervisor, para o qual o item do ícone também passa a apontar (FR-114).
    OPEN_FOLDER = "open_folder"
    WINDOW_SHOWN = "window_shown"
    WINDOW_HIDDEN = "window_hidden"
    SET_ALWAYS_ON_TOP = "set_always_on_top"
    SET_GEOMETRY = "set_geometry"
    RUN_DIAGNOSTICS = "run_diagnostics"
    TRANSCRIBE_SESSION = "transcribe_session"
    OPEN_TRANSCRIPT = "open_transcript"
    DISMISS_RESULT = "dismiss_result"
    QUIT = "quit"


#: Membros que o supervisor repassa ao `SessionController`, e que por isso precisam existir
#: nos dois vocabulários com o mesmo significado. O mapeamento para `session.Command` está
#: no supervisor, que é quem pode importar `session.py`.
SESSION_COMMANDS = frozenset({WindowCommand.TOGGLE_PAUSE, WindowCommand.STOP_REQUEST})


class Directive(str, Enum):
    """As duas ordens que descem pelo canal, fora do retrato."""

    #: Traga a janela para a frente: item "Abrir painel" do ícone, ou segunda instância
    #: acionando o evento nomeado (FR-094, FR-095).
    SHOW = "show"
    #: Sentinela de encerramento. O filho sai do `mainloop` e termina; o pai o aguarda
    #: antes de `hard_exit`, porque `os._exit` não espera filho (RJ-02).
    SHUTDOWN = "shutdown"


@dataclass(frozen=True)
class Request:
    """Um comando com carga. `payload` é `None` para os que não levam argumento.

    Tipo único em vez de um por comando porque tudo aqui passa por `pickle` — o mesmo
    raciocínio de `transcribe.worker.Message`.
    """

    command: WindowCommand
    payload: object = None
