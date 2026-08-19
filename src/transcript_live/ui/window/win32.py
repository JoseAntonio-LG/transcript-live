"""Win32 por `ctypes` para a janela: DPI, não-ativação e monitores (T010, J-08, J-09).

Quatro coisas que o Tk não faz, e que o `ctypes` da biblioteca padrão faz sem dependência
nova:

1. **`PER_MONITOR_AWARE_V2` antes de criar o `Tk()`.** Depois é tarde: a consciência de DPI
   do processo é fixada na primeira janela. Medido nesta máquina: `tk scaling = 1.333` a
   96 DPI, que é o valor correto (Tk normaliza por 72 dpi). Num monitor a 150% o tamanho
   precisa ser recalculado a partir de `GetDpiForWindow`, e é por isso que a janela pede o
   DPI na abertura em vez de fixar pixels.
2. **`WS_EX_NOACTIVATE`** como cinto e suspensório de FR-108. Medido: `-topmost` do Tk
   deixa o estilo estendido em `0x00000108` (`WS_EX_TOPMOST`) e `deiconify` **não** roubou
   foco; o estilo garante isso no nível do sistema para *toda* mudança de estado, em vez de
   por observação.
3. **Enumeração de monitores** com a área útil (`rcWork`, que já exclui a barra de
   tarefas). Nesta máquina: `[(0, 0, 1920, 1032, primário), (-1920, 0, 0, 1020)]` — o
   segundo monitor em coordenadas negativas é o que torna o caso de borda "posição salva
   inválida" real e não hipotético.
4. **`MonitorFromRect(MONITOR_DEFAULTTONULL)`**, o teste exato de FR-109: devolveu `0` para
   uma posição fora da área e um identificador para uma dentro.

**Nada aqui levanta.** Este módulo roda no processo da janela, sob `pythonw.exe`, e uma
falha de `ctypes` aqui não pode custar a janela: cada função devolve um valor de recuo
honesto (lista vazia, `False`, o DPI padrão) e registra o motivo no log.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass

from ...logging_setup import get_logger

log = get_logger("ui.window.win32")

# --- constantes ---------------------------------------------------------------

#: `DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2`. É um handle opaco cujo valor é `-4`.
_PER_MONITOR_AWARE_V2 = -4

_GWL_EXSTYLE = -20
_WS_EX_NOACTIVATE = 0x08000000
_WS_EX_TOPMOST = 0x00000008

_MONITOR_DEFAULTTONULL = 0x00000000
_MONITORINFOF_PRIMARY = 0x00000001

_DEFAULT_DPI = 96


class _RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


class _MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", _RECT),
        ("rcWork", _RECT),
        ("dwFlags", wintypes.DWORD),
    ]


_MONITORENUMPROC = ctypes.WINFUNCTYPE(
    wintypes.BOOL, wintypes.HMONITOR, wintypes.HDC, ctypes.POINTER(_RECT), wintypes.LPARAM
)


def _user32():  # noqa: ANN202 — WinDLL
    return ctypes.WinDLL("user32", use_last_error=True)


# --- 1. consciência de DPI ----------------------------------------------------


def set_dpi_awareness() -> bool:
    """`PER_MONITOR_AWARE_V2`. **Chamar antes de `Tk()`** — depois não tem efeito.

    Três recuos, do melhor para o pior, porque a API mais nova é a que dá o comportamento
    correto em monitores de densidades diferentes e as antigas ainda evitam o pior caso (a
    janela escalada por bitmap, ilegível).
    """
    try:
        user32 = _user32()
        if hasattr(user32, "SetProcessDpiAwarenessContext"):
            user32.SetProcessDpiAwarenessContext.argtypes = [wintypes.HANDLE]
            user32.SetProcessDpiAwarenessContext.restype = wintypes.BOOL
            if user32.SetProcessDpiAwarenessContext(wintypes.HANDLE(_PER_MONITOR_AWARE_V2)):
                log.info("DPI: PER_MONITOR_AWARE_V2")
                return True
        shcore = ctypes.WinDLL("shcore", use_last_error=True)
        if shcore.SetProcessDpiAwareness(2) == 0:  # PROCESS_PER_MONITOR_DPI_AWARE
            log.info("DPI: PROCESS_PER_MONITOR_DPI_AWARE (recuo)")
            return True
    except Exception as erro:  # noqa: BLE001 — ver o docstring do módulo
        log.warning("não foi possível declarar consciência de DPI: %s", erro)
    try:
        if _user32().SetProcessDPIAware():
            log.info("DPI: SetProcessDPIAware (recuo antigo)")
            return True
    except Exception as erro:  # noqa: BLE001
        log.warning("SetProcessDPIAware falhou: %s", erro)
    return False


def dpi_for(hwnd: int) -> int:
    """DPI efetivo desta janela, ou 96. É a partir daqui que o tamanho é recalculado."""
    try:
        user32 = _user32()
        if hasattr(user32, "GetDpiForWindow"):
            user32.GetDpiForWindow.argtypes = [wintypes.HWND]
            user32.GetDpiForWindow.restype = wintypes.UINT
            valor = int(user32.GetDpiForWindow(wintypes.HWND(hwnd)))
            if valor > 0:
                return valor
    except Exception as erro:  # noqa: BLE001
        log.warning("GetDpiForWindow falhou: %s", erro)
    return _DEFAULT_DPI


def scale_for(hwnd: int) -> float:
    """Fator de escala da janela: `1.0` a 96 DPI, `1.5` a 150%."""
    return dpi_for(hwnd) / _DEFAULT_DPI


# --- 2. por cima sem roubar o foco --------------------------------------------


def apply_no_activate(hwnd: int) -> bool:
    """Acrescenta `WS_EX_NOACTIVATE` ao estilo estendido, preservando o resto.

    O `-topmost` do Tk cuida de ficar por cima (FR-107); isto cuida de não roubar o foco do
    teclado (FR-108). São pedidos diferentes e não se substituem: a medição de J-08 mostrou
    a janela em primeiro plano **inalterada** antes e depois de `withdraw()`+`deiconify()`
    mesmo sem o estilo, mas FR-108 vale para *toda* mudança de estado, e um estilo é
    verificável enquanto uma observação não é.
    """
    try:
        user32 = _user32()
        user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.GetWindowLongW.restype = ctypes.c_long
        user32.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_long]
        user32.SetWindowLongW.restype = ctypes.c_long

        atual = user32.GetWindowLongW(wintypes.HWND(hwnd), _GWL_EXSTYLE)
        novo = atual | _WS_EX_NOACTIVATE
        if novo == atual:
            return True
        user32.SetWindowLongW(wintypes.HWND(hwnd), _GWL_EXSTYLE, novo)
        log.info("estilo estendido: 0x%08X → 0x%08X (WS_EX_NOACTIVATE)", atual, novo)
        return True
    except Exception as erro:  # noqa: BLE001
        log.warning("não foi possível aplicar WS_EX_NOACTIVATE: %s", erro)
        return False


def extended_style(hwnd: int) -> int:
    """Estilo estendido corrente. Existe para o roteiro de validação poder conferi-lo."""
    try:
        user32 = _user32()
        user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.GetWindowLongW.restype = ctypes.c_long
        return int(user32.GetWindowLongW(wintypes.HWND(hwnd), _GWL_EXSTYLE)) & 0xFFFFFFFF
    except Exception as erro:  # noqa: BLE001
        log.warning("GetWindowLongW falhou: %s", erro)
        return 0


def is_topmost(hwnd: int) -> bool:
    return bool(extended_style(hwnd) & _WS_EX_TOPMOST)


def foreground_window() -> int:
    """`GetForegroundWindow()` — a verificação objetiva de FR-108 no bloco C."""
    try:
        return int(_user32().GetForegroundWindow())
    except Exception as erro:  # noqa: BLE001
        log.warning("GetForegroundWindow falhou: %s", erro)
        return 0


# --- 3. monitores -------------------------------------------------------------


@dataclass(frozen=True)
class Monitor:
    """Um monitor. `work` já exclui a barra de tarefas — é onde a janela deve pousar."""

    full: tuple[int, int, int, int]
    work: tuple[int, int, int, int]
    primary: bool


def monitors() -> list[Monitor]:
    """Enumera os monitores, o primário primeiro. Lista vazia se a enumeração falhar.

    A ordem importa: `WindowPrefs.with_validated_position` usa o primeiro elemento como
    área de recuo, e o recuo tem de ser o monitor primário.
    """
    encontrados: list[Monitor] = []
    try:
        user32 = _user32()
        user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(_MONITORINFO)]
        user32.GetMonitorInfoW.restype = wintypes.BOOL

        def _callback(hmonitor, _hdc, _rect, _dados):  # noqa: ANN001,ANN202
            info = _MONITORINFO()
            info.cbSize = ctypes.sizeof(_MONITORINFO)
            if user32.GetMonitorInfoW(hmonitor, ctypes.byref(info)):
                encontrados.append(
                    Monitor(
                        full=(
                            info.rcMonitor.left,
                            info.rcMonitor.top,
                            info.rcMonitor.right,
                            info.rcMonitor.bottom,
                        ),
                        work=(
                            info.rcWork.left,
                            info.rcWork.top,
                            info.rcWork.right,
                            info.rcWork.bottom,
                        ),
                        primary=bool(info.dwFlags & _MONITORINFOF_PRIMARY),
                    )
                )
            return True

        user32.EnumDisplayMonitors(None, None, _MONITORENUMPROC(_callback), 0)
    except Exception as erro:  # noqa: BLE001
        log.warning("enumeração de monitores falhou: %s", erro)
        return []

    encontrados.sort(key=lambda m: not m.primary)
    return encontrados


def work_areas() -> list[tuple[int, int, int, int]]:
    """Só as áreas úteis, o primário primeiro — o formato que `app.prefs` consome."""
    return [m.work for m in monitors()]


# --- 4. a posição salva aparece em algum monitor? -----------------------------


def window_rect(hwnd: int) -> tuple[int, int, int, int] | None:
    """Retângulo **externo** da janela, moldura inclusa. Nulo quando não é medível.

    O Tk conhece só a área cliente. A moldura do Windows acrescenta a barra de título e as
    bordas — ~39 px de altura nesta máquina —, e é a diferença entre o painel pousar dentro
    da área útil ou com a base atrás da barra de tarefas.
    """
    try:
        user32 = _user32()
        user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(_RECT)]
        user32.GetWindowRect.restype = wintypes.BOOL
        alvo = _RECT()
        if not user32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(alvo)):
            return None
        return (alvo.left, alvo.top, alvo.right, alvo.bottom)
    except Exception as erro:  # noqa: BLE001
        log.warning("GetWindowRect falhou: %s", erro)
        return None


def rect_is_on_a_monitor(rect: tuple[int, int, int, int]) -> bool:
    """`MonitorFromRect(MONITOR_DEFAULTTONULL) != 0` — o teste exato de FR-109 (J-09).

    Quando a chamada não pode ser feita, devolve `True`: descartar a posição salva por
    causa de uma falha de `ctypes` moveria uma janela que estava perfeitamente bem. Quem
    tem a versão pura e testável desta pergunta é `app.prefs.rect_is_visible`.
    """
    try:
        user32 = _user32()
        user32.MonitorFromRect.argtypes = [ctypes.POINTER(_RECT), wintypes.DWORD]
        user32.MonitorFromRect.restype = wintypes.HMONITOR
        alvo = _RECT(int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3]))
        return bool(user32.MonitorFromRect(ctypes.byref(alvo), _MONITOR_DEFAULTTONULL))
    except Exception as erro:  # noqa: BLE001
        log.warning("MonitorFromRect falhou: %s", erro)
        return True


# --- o handle da janela do Tk -------------------------------------------------


def toplevel_hwnd(widget) -> int:  # noqa: ANN001 — tkinter.Misc
    """HWND do **quadro** da janela, que é onde o estilo estendido precisa ser aplicado.

    `winfo_id()` devolve o handle da área cliente; `wm_frame()` devolve o da janela de
    topo, em hexadecimal. Aplicar `WS_EX_NOACTIVATE` na área cliente não teria efeito
    nenhum sobre a ativação.
    """
    try:
        return int(widget.wm_frame(), 16)
    except Exception:  # noqa: BLE001 — fora do Windows `wm_frame` pode não existir
        try:
            return int(widget.winfo_id())
        except Exception as erro:  # noqa: BLE001
            log.warning("não foi possível obter o HWND da janela: %s", erro)
            return 0
