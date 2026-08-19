"""Atalho da área de trabalho: `IShellLinkW` via `comtypes` (T061, FR-134, J-13).

`comtypes>=1.4.16` **já é dependência** do projeto (o `pycaw` a usa), então isto não custa
nada em superfície. Medido em J-13: atalho criado com 1154 bytes apontando para o
`pythonw.exe`, com argumentos, e lido de volta com sucesso.

Quatro decisões deste módulo, cada uma com um motivo que não é estético:

1. **O alvo é `run.py`, não `-m transcript_live`.** Aquele arquivo existe exatamente para o
   caso do `pythonw.exe`, onde não há stderr: ele embrulha o despacho inteiro e grava até uma
   falha de import em `data/logs/crash.log` (D-23, FR-056). Apontar o atalho direto para o
   módulo perderia essa rede de segurança — justamente no clique que o usuário dá quando algo
   está errado.
2. **"Iniciar em" é obrigatório** e vale a raiz do projeto: `run.py` resolve `data/` e
   `config/` a partir dela, e um diretório de trabalho diferente muda onde o log é escrito.
3. **`SetShowCmd(SW_SHOWNORMAL)`, não minimizada.** O atalho de hoje usa "Minimizada",
   porque a interface era só o ícone. Com a janela, minimizada significaria abrir sem nada à
   vista **e sem monitoramento de repouso** (FR-101) — o oposto do que a US2 pede.
4. **A pasta vem de `SHGetFolderPathW(CSIDL_DESKTOPDIRECTORY)`**, nunca de `~/Desktop`
   montado à mão: o Windows em português e as pastas redirecionadas usam outro caminho.

**A armadilha medida, e a razão de a verificação existir**: a leitura de um `.lnk` devolve o
caminho em formato curto 8.3 —

    path = 'C:\\dev\\PROJET~1\\VENV~1\\Scripts\\pythonw.exe'

Um diagnóstico que comparasse strings diria "aponta para o lugar errado" com o atalho
perfeitamente correto. `same_target()` compara **caminhos resolvidos**, nunca texto.
"""

from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path

from ..logging_setup import PROJECT_ROOT, get_logger

log = get_logger("app.shortcut")

#: Nome do arquivo. O atalho antigo, `Gravar reunião`, passa a mentir — a invocação sem
#: subcomando abre a janela em vez de gravar —, então o nome novo é o do produto (FR-092).
SHORTCUT_NAME = "Transcript.Live.lnk"

#: Argumento do atalho. Explícito e não vazio de propósito: se o padrão da linha de comando
#: mudar de novo, um atalho criado hoje continua abrindo a janela.
SHORTCUT_ARGS = "janela"

_CSIDL_DESKTOPDIRECTORY = 0x0010
_SW_SHOWNORMAL = 1
_MAX_PATH = 260

_CLSID_ShellLink = "{00021401-0000-0000-C000-000000000046}"
_IID_IShellLinkW = "{000214F9-0000-0000-C000-000000000046}"


class ShortcutError(RuntimeError):
    """Não foi possível criar ou ler o atalho. Código de saída 1 (contracts/cli.md)."""


@dataclass(frozen=True)
class Shortcut:
    """O que um `.lnk` diz. `path` pode vir em formato curto 8.3 — ver `same_target`."""

    lnk: Path
    path: str
    arguments: str
    working_directory: str
    show_cmd: int

    def describe(self) -> str:
        return (
            f"Atalho criado: {self.lnk}\n"
            f"  destino:    {self.path}\n"
            f"  argumentos: {self.arguments}\n"
            f"  pasta:      {self.working_directory}\n"
            f"  janela:     {'Normal' if self.show_cmd == _SW_SHOWNORMAL else self.show_cmd}"
        )


# --- interface COM ------------------------------------------------------------


def _ishelllink():  # noqa: ANN202 — tipo gerado por comtypes
    """Declara `IShellLinkW`. **A ordem dos métodos é a do vtable** e não é negociável.

    Declarada aqui e não importada de lugar nenhum porque `comtypes` não traz `IShellLinkW`
    pronto. Duas decisões de declaração, ambas por erro medido:

    - **Os buffers de texto entram como `in`, não como `out`.** `IShellLinkW` recebe buffer
      alocado por quem chama (`LPWSTR` mais `cch`), e não devolve string alocada por ele.
      Declará-los `out` faz o `comtypes` recusar a chamada com
      `c_wchar_p 'out' parameter must be passed as default value` — o atalho é **escrito**
      com sucesso e a leitura de volta falha, que é o pior modo de falhar possível.
      Os chamadores passam `create_unicode_buffer`.
    - **`ITEMIDLIST` entra como ponteiro opaco.** Não é usado, e declarar o tipo real
      arrastaria a árvore de estruturas do shell sem ganho nenhum.
    """
    from comtypes import COMMETHOD, GUID, HRESULT, IUnknown

    LPWCHAR = ctypes.POINTER(ctypes.c_wchar)
    LPINT = ctypes.POINTER(ctypes.c_int)

    class IShellLinkW(IUnknown):
        _iid_ = GUID(_IID_IShellLinkW)
        _methods_ = [
            COMMETHOD(
                [],
                HRESULT,
                "GetPath",
                (["in"], LPWCHAR, "pszFile"),
                (["in"], ctypes.c_int, "cch"),
                (["in"], ctypes.c_void_p, "pfd"),
                (["in"], wintypes.DWORD, "fFlags"),
            ),
            COMMETHOD([], HRESULT, "GetIDList", (["in"], ctypes.c_void_p, "ppidl")),
            COMMETHOD([], HRESULT, "SetIDList", (["in"], ctypes.c_void_p, "pidl")),
            COMMETHOD(
                [],
                HRESULT,
                "GetDescription",
                (["in"], LPWCHAR, "pszName"),
                (["in"], ctypes.c_int, "cch"),
            ),
            COMMETHOD([], HRESULT, "SetDescription", (["in"], wintypes.LPCWSTR, "pszName")),
            COMMETHOD(
                [],
                HRESULT,
                "GetWorkingDirectory",
                (["in"], LPWCHAR, "pszDir"),
                (["in"], ctypes.c_int, "cch"),
            ),
            COMMETHOD(
                [], HRESULT, "SetWorkingDirectory", (["in"], wintypes.LPCWSTR, "pszDir")
            ),
            COMMETHOD(
                [],
                HRESULT,
                "GetArguments",
                (["in"], LPWCHAR, "pszArgs"),
                (["in"], ctypes.c_int, "cch"),
            ),
            COMMETHOD([], HRESULT, "SetArguments", (["in"], wintypes.LPCWSTR, "pszArgs")),
            COMMETHOD(
                [], HRESULT, "GetHotkey", (["in"], ctypes.POINTER(wintypes.WORD), "pwHotkey")
            ),
            COMMETHOD([], HRESULT, "SetHotkey", (["in"], wintypes.WORD, "wHotkey")),
            COMMETHOD([], HRESULT, "GetShowCmd", (["in"], LPINT, "piShowCmd")),
            COMMETHOD([], HRESULT, "SetShowCmd", (["in"], ctypes.c_int, "iShowCmd")),
            COMMETHOD(
                [],
                HRESULT,
                "GetIconLocation",
                (["in"], LPWCHAR, "pszIconPath"),
                (["in"], ctypes.c_int, "cch"),
                (["in"], LPINT, "piIcon"),
            ),
            COMMETHOD(
                [],
                HRESULT,
                "SetIconLocation",
                (["in"], wintypes.LPCWSTR, "pszIconPath"),
                (["in"], ctypes.c_int, "iIcon"),
            ),
            COMMETHOD(
                [],
                HRESULT,
                "SetRelativePath",
                (["in"], wintypes.LPCWSTR, "pszPathRel"),
                (["in"], wintypes.DWORD, "dwReserved"),
            ),
            COMMETHOD(
                [],
                HRESULT,
                "Resolve",
                (["in"], wintypes.HWND, "hwnd"),
                (["in"], wintypes.DWORD, "fFlags"),
            ),
            COMMETHOD([], HRESULT, "SetPath", (["in"], wintypes.LPCWSTR, "pszFile")),
        ]

    return IShellLinkW


# --- caminhos -----------------------------------------------------------------


def desktop_directory() -> Path:
    """A área de trabalho pelo SO, nunca por `~/Desktop`.

    Em Windows em português, e com a pasta redirecionada para OneDrive ou para um perfil de
    domínio, o caminho literal simplesmente não é esse.
    """
    buffer = ctypes.create_unicode_buffer(_MAX_PATH)
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    resultado = shell32.SHGetFolderPathW(None, _CSIDL_DESKTOPDIRECTORY, None, 0, buffer)
    if resultado != 0:
        raise ShortcutError(
            f"não foi possível localizar a área de trabalho (SHGetFolderPathW = {resultado})"
        )
    return Path(buffer.value)


def pythonw_executable() -> Path:
    """O `pythonw.exe` **deste** ambiente — sem console, que é a diferença toda.

    `sys.executable` sob `python.exe` aponta para o console; o irmão `pythonw.exe` fica no
    mesmo diretório. Quando ele não existe (instalação sem o executável sem janela), o
    atalho ainda é criado com o que há, e o usuário verá um console — melhor que não ter
    atalho.
    """
    atual = Path(sys.executable)
    candidato = atual.with_name("pythonw.exe")
    if candidato.exists():
        return candidato
    log.warning("pythonw.exe não encontrado ao lado de %s — usando o próprio", atual)
    return atual


def run_py() -> Path:
    return PROJECT_ROOT / "run.py"


def shortcut_path() -> Path:
    return desktop_directory() / SHORTCUT_NAME


# --- criação e leitura --------------------------------------------------------


def create_shortcut(destino: Path | None = None) -> Shortcut:
    """Cria (ou **sobrescreve**) o atalho da área de trabalho.

    Sobrescrever é deliberado: é a forma de consertar um atalho quebrado depois de mover o
    projeto, e é o que faz SC-053 ser um comando só.
    """
    import comtypes
    import comtypes.client
    from comtypes.persist import IPersistFile

    alvo = destino or shortcut_path()
    executavel = pythonw_executable()
    script = run_py()
    raiz = PROJECT_ROOT

    if not script.exists():
        raise ShortcutError(f"{script} não existe — o atalho apontaria para o vazio")

    try:
        link = comtypes.client.CreateObject(
            _CLSID_ShellLink, interface=_ishelllink(), clsctx=comtypes.CLSCTX_INPROC_SERVER
        )
        link.SetPath(str(executavel))
        link.SetArguments(f'"{script}" {SHORTCUT_ARGS}')
        link.SetWorkingDirectory(str(raiz))
        link.SetDescription("Abre o painel do Transcript.Live")
        # FR-101: minimizada abriria sem nada à vista e sem monitoramento de repouso.
        link.SetShowCmd(_SW_SHOWNORMAL)
        alvo.parent.mkdir(parents=True, exist_ok=True)
        link.QueryInterface(IPersistFile).Save(str(alvo), True)
    except OSError as erro:
        raise ShortcutError(f"não foi possível escrever {alvo}: {erro}") from erro
    except Exception as erro:  # noqa: BLE001 — comtypes levanta COMError, não OSError
        raise ShortcutError(f"falha ao criar o atalho em {alvo}: {erro}") from erro

    lido = read_shortcut(alvo)
    if lido is None:  # pragma: no cover — acabou de ser escrito
        raise ShortcutError(f"o atalho {alvo} foi escrito mas não pôde ser lido de volta")
    log.info("atalho criado: %s → %s %s", alvo, lido.path, lido.arguments)
    return lido


def read_shortcut(origem: Path | None = None) -> Shortcut | None:
    """Lê um `.lnk`. `None` quando não existe. **Nunca levanta por conteúdo**.

    O `path` devolvido pode vir em formato curto 8.3 — ver o docstring do módulo. Quem
    compara usa `same_target`.
    """
    import comtypes
    import comtypes.client
    from comtypes.persist import IPersistFile

    alvo = origem or shortcut_path()
    if not alvo.exists():
        return None

    try:
        link = comtypes.client.CreateObject(
            _CLSID_ShellLink, interface=_ishelllink(), clsctx=comtypes.CLSCTX_INPROC_SERVER
        )
        link.QueryInterface(IPersistFile).Load(str(alvo), 0)

        # Buffers alocados por quem chama — ver a declaração da interface.
        destino = ctypes.create_unicode_buffer(_MAX_PATH)
        argumentos = ctypes.create_unicode_buffer(_MAX_PATH)
        pasta = ctypes.create_unicode_buffer(_MAX_PATH)
        show = ctypes.c_int(0)

        link.GetPath(destino, _MAX_PATH, None, 0)
        link.GetArguments(argumentos, _MAX_PATH)
        link.GetWorkingDirectory(pasta, _MAX_PATH)
        link.GetShowCmd(ctypes.byref(show))

        return Shortcut(
            lnk=alvo,
            path=destino.value or "",
            arguments=argumentos.value or "",
            working_directory=pasta.value or "",
            show_cmd=int(show.value),
        )
    except Exception as erro:  # noqa: BLE001
        log.warning("não foi possível ler %s: %s", alvo, erro)
        return None


def same_target(caminho: str, esperado: Path) -> bool:
    """Os dois apontam para o mesmo arquivo? **Compara caminhos resolvidos, não texto.**

    É a linha que J-13 comprou: a leitura de um `.lnk` devolve
    `C:\\dev\\PROJET~1\\VENV~1\\Scripts\\pythonw.exe`, e comparar strings acusaria um atalho
    perfeitamente correto de apontar para o lugar errado. `Path.resolve()` no Windows expande
    o formato curto 8.3 para o nome longo canônico.
    """
    if not caminho:
        return False
    try:
        return Path(caminho).resolve() == Path(esperado).resolve()
    except OSError:  # pragma: no cover — caminho inválido
        return False


def script_from_arguments(arguments: str) -> str:
    """O caminho do script dentro dos argumentos do atalho, sem as aspas.

    `SetArguments` recebe `"<...>\\run.py" janela`; as aspas existem porque a raiz pode ter
    espaço no caminho. Aqui a primeira parte é extraída de volta para poder ser **resolvida**
    e comparada como caminho — e não como texto, pela mesma razão de `same_target`.
    """
    texto = (arguments or "").strip()
    if texto.startswith('"'):
        fim = texto.find('"', 1)
        if fim > 0:
            return texto[1:fim]
    return texto.split(" ", 1)[0]


def points_to_this_environment(atalho: Shortcut) -> bool:
    """O atalho aponta para o `pythonw.exe` **deste** ambiente e para este `run.py`?

    As duas metades são comparadas por caminho resolvido: tanto o destino quanto o argumento
    podem vir em formato curto 8.3 (J-13).
    """
    return same_target(atalho.path, pythonw_executable()) and same_target(
        script_from_arguments(atalho.arguments), run_py()
    )
