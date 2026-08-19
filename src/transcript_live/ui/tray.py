"""Ícone de bandeja: estado visível, menu e tooltip com nível por trilha (D-15, FR-007).

`pystray` 0.19.5, backend `_win32`. Verificado que `icon.icon`, `icon.title` e
`icon.update_menu()` funcionam **de qualquer thread**, e que o backend trata
`WM_TASKBARCREATED` — o ícone **reaparece se o `explorer.exe` reiniciar**, coisa que
implementações caseiras erram.

**O limite de 128 caracteres do tooltip não é documentado e é real**: estourar levanta
`ValueError('string too long (200, maximum length 128)')` — limite do `NOTIFYICONDATAW`
do Windows. Uma exceção ali mataria a thread **em silêncio**, então o truncamento em
120 caracteres é defensivo de propósito, com folga para o caractere de aviso.

**Atualização a 2–4 Hz.** O Windows só renderiza o tooltip com o mouse sobre o ícone;
mais que isso é CPU desperdiçada.

**Callbacks de menu rodam na thread da bomba de mensagens do `pystray`.** Eles apenas
enfileiram e retornam — um `sleep` ali congela o menu (D-15, D-17). O rótulo dinâmico
"Pausar"/"Retomar" sai de um callable, o que mantém uma entrada só no menu.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from enum import Enum
from typing import Callable

from PIL import Image, ImageDraw

from ..logging_setup import get_logger
from .notify import APP_NAME, format_hms

log = get_logger("ui.tray")

#: Truncamento defensivo. O limite do Windows é 128; 120 deixa margem.
TOOLTIP_MAX = 120

#: Intervalo de atualização do tooltip (4 Hz).
REFRESH_SECONDS = 0.25

_TAMANHO = 64


class TrayState(str, Enum):
    GRAVANDO = "gravando"
    PAUSADO = "pausado"
    TRANSCREVENDO = "transcrevendo"
    #: Nada sendo gravado. Estado novo na feature 003, porque a fase é nova: antes dela o
    #: programa nascia gravando e morria no fim da sessão, e "em repouso" não existia.
    #: Reaproveitar `PAUSADO` faria o texto de apoio dizer `PAUSADO em 00:00:00` sobre uma
    #: reunião que não existe. Os três estados que já existiam não mudam em nada (FR-097).
    REPOUSO = "repouso"


@dataclass
class TrayStatus:
    """Tudo que o ícone precisa saber. Montado pelo controlador a cada tique."""

    state: TrayState = TrayState.GRAVANDO
    recorded_seconds: float = 0.0
    mic_dbfs: float = float("-inf")
    system_dbfs: float = float("-inf")
    mic_muted: bool = False
    system_muted: bool = False
    hotkeys_available: bool = True
    resume_hotkey: str = ""
    #: Progresso da transcrição, `(feito, total)` em segundos.
    progress: tuple[float, float] | None = None
    #: Aguardando a segunda confirmação de encerramento (FR-062).
    awaiting_stop_confirmation: bool = False


def _nivel(dbfs: float) -> str:
    if dbfs == float("-inf"):
        return "—"
    return f"{dbfs:.1f} dBFS"


def format_tooltip(status: TrayStatus) -> str:
    """Monta o tooltip conforme contracts/cli.md, truncando em `TOOLTIP_MAX`.

    Função pura: é a parte do ícone que dá para verificar sem bandeja nenhuma.
    """
    if status.state is TrayState.REPOUSO:
        # Estado novo (feature 003). Os níveis entram aqui pelo mesmo motivo que entram em
        # GRAVANDO: em repouso com a janela na tela os medidores estão vivos, e o texto de
        # apoio precisa coincidir com o que a janela mostra (SC-046). Sem medidor vivo os
        # dois valores são `-inf`, que `_nivel` já apresenta como "—".
        mic = "⚠ MIC MUDO" if status.mic_muted else f"mic {_nivel(status.mic_dbfs)}"
        sistema = "⚠ SIST MUDO" if status.system_muted else f"sist {_nivel(status.system_dbfs)}"
        texto = f"EM REPOUSO | {mic} | {sistema}"
    elif status.state is TrayState.TRANSCREVENDO:
        if status.progress:
            feito, total = status.progress
            texto = f"TRANSCREVENDO {format_hms(feito)} de {format_hms(total)}"
        else:
            texto = "TRANSCREVENDO"
    elif status.state is TrayState.PAUSADO:
        texto = f"PAUSADO em {format_hms(status.recorded_seconds)}"
        if status.hotkeys_available and status.resume_hotkey:
            texto += f" | {status.resume_hotkey} retoma"
        elif not status.hotkeys_available:
            texto += " | ATALHO INDISPONÍVEL — use o menu"
    elif not status.hotkeys_available:
        # O contrato prioriza o aviso: sem atalho, o usuário precisa saber que só a
        # bandeja funciona, mais do que precisa do nível em dBFS.
        texto = "GRAVANDO | ATALHO INDISPONÍVEL — use o menu"
    else:
        mic = "⚠ MIC MUDO" if status.mic_muted else f"mic {_nivel(status.mic_dbfs)}"
        sistema = "⚠ SIST MUDO" if status.system_muted else f"sist {_nivel(status.system_dbfs)}"
        texto = f"GRAVANDO {format_hms(status.recorded_seconds)} | {mic} | {sistema}"

    if len(texto) > TOOLTIP_MAX:
        texto = texto[: TOOLTIP_MAX - 1] + "…"
    return texto


# --- Ícones -------------------------------------------------------------------


def _base() -> tuple[Image.Image, ImageDraw.ImageDraw]:
    imagem = Image.new("RGBA", (_TAMANHO, _TAMANHO), (0, 0, 0, 0))
    return imagem, ImageDraw.Draw(imagem)


def _marca_de_aviso(desenho: ImageDraw.ImageDraw) -> None:
    """Triângulo amarelo no canto: canal mudo ou atalho indisponível."""
    desenho.polygon([(40, 8), (60, 8), (50, 26)], fill=(250, 200, 40, 255))
    desenho.line([(50, 13), (50, 19)], fill=(40, 30, 0, 255), width=3)


def make_icon(state: TrayState, *, warning: bool = False) -> Image.Image:
    """Ícone distinto por estado, mais a marca de aviso (FR-007)."""
    imagem, desenho = _base()
    if state is TrayState.REPOUSO:
        # Círculo vazado, cinza: a mesma silhueta do estado de gravação, sem o preenchimento
        # que afirma "gravando". Um símbolo distinto do zero faria o usuário reaprender o
        # ícone que ele já conhece.
        desenho.ellipse((10, 10, 54, 54), outline=(120, 120, 128, 255), width=5)
    elif state is TrayState.GRAVANDO:
        desenho.ellipse((10, 10, 54, 54), fill=(214, 48, 49, 255))
    elif state is TrayState.PAUSADO:
        desenho.rectangle((16, 12, 27, 52), fill=(150, 150, 150, 255))
        desenho.rectangle((37, 12, 48, 52), fill=(150, 150, 150, 255))
    else:  # TRANSCREVENDO
        desenho.ellipse((10, 10, 54, 54), outline=(40, 120, 220, 255), width=6)
        desenho.pieslice((10, 10, 54, 54), start=-90, end=90, fill=(40, 120, 220, 255))
    if warning:
        _marca_de_aviso(desenho)
    return imagem


class TrayIcon:
    """Ícone residente. Todos os callbacks apenas enfileiram (D-15, D-17)."""

    def __init__(
        self,
        *,
        on_toggle_pause: Callable[[], None],
        on_stop: Callable[[], None],
        on_open_folder: Callable[[], None] | None = None,
        on_show_window: Callable[[], None] | None = None,
        on_quit: Callable[[], None] | None = None,
        status: TrayStatus | None = None,
    ) -> None:
        self._on_toggle_pause = on_toggle_pause
        self._on_stop = on_stop
        self._on_open_folder = on_open_folder
        #: FR-095: o menu do ícone é de onde a janela é reaberta depois de fechada.
        self._on_show_window = on_show_window
        #: FR-096: ação explícita de encerrar o aplicativo.
        self._on_quit = on_quit
        self._status = status or TrayStatus()
        self._lock = threading.Lock()
        self._icon = None
        self._icones: dict[tuple[TrayState, bool], Image.Image] = {}
        self._ultimo_tooltip = ""
        self._ultima_chave: tuple[TrayState, bool] | None = None
        #: A confirmação de encerramento do **aplicativo** é estado próprio, e não um campo
        #: novo em `TrayStatus`: o retrato de apresentação descreve a sessão, e "o usuário
        #: clicou uma vez em Encerrar aplicativo" é estado do menu. O supervisor o liga e
        #: desliga por `set_quit_pending` (FR-096, T017).
        self._quit_pendente = False

    # --- ciclo de vida -------------------------------------------------------

    def start(self) -> None:
        """Sobe o ícone numa thread própria. `pystray` fora da main thread é seguro
        no Windows — a documentação diz explicitamente, e foi verificado."""
        import pystray

        chave = self._chave()
        self._icon = pystray.Icon(
            APP_NAME,
            self._imagem(chave),
            format_tooltip(self._status),
            menu=self._menu(),
        )
        self._ultima_chave = chave
        self._icon.run_detached()
        log.info("ícone de bandeja iniciado")

    def stop(self) -> None:
        if self._icon is None:
            return
        try:
            self._icon.stop()
        except Exception as erro:  # pragma: no cover
            log.warning("falha ao encerrar o ícone de bandeja: %s", erro)
        finally:
            self._icon = None
            log.info("ícone de bandeja encerrado")

    # --- atualização ---------------------------------------------------------

    def update(self, status: TrayStatus) -> None:
        """Aplica o estado novo. Só toca no ícone quando algo mudou de fato."""
        with self._lock:
            self._status = status
        if self._icon is None:
            return

        chave = self._chave()
        if chave != self._ultima_chave:
            try:
                self._icon.icon = self._imagem(chave)
                self._ultima_chave = chave
                self._icon.update_menu()  # rótulos dinâmicos acompanham o estado
            except Exception as erro:  # pragma: no cover
                log.warning("falha ao trocar o ícone: %s", erro)

        tooltip = format_tooltip(status)
        if tooltip != self._ultimo_tooltip:
            try:
                self._icon.title = tooltip
                self._ultimo_tooltip = tooltip
            except ValueError as erro:
                # Não deveria acontecer com o truncamento em 120, mas se acontecer é
                # aqui que a thread morreria em silêncio (D-15).
                log.error("tooltip recusado pelo Windows (%d chars): %s", len(tooltip), erro)
            except Exception as erro:  # pragma: no cover
                log.warning("falha ao atualizar o tooltip: %s", erro)

    def notify_stop_confirmation(self) -> None:
        """Reflete no menu que o encerramento espera confirmação (FR-062)."""
        if self._icon is not None:
            try:
                self._icon.update_menu()
            except Exception:  # pragma: no cover
                pass

    def set_quit_pending(self, pendente: bool) -> None:
        """Liga e desliga o pedido de confirmação de "Encerrar aplicativo" (FR-096)."""
        with self._lock:
            if self._quit_pendente == bool(pendente):
                return
            self._quit_pendente = bool(pendente)
        self.notify_stop_confirmation()

    # --- menu ----------------------------------------------------------------

    def _menu(self):  # noqa: ANN202 — tipo do pystray
        import pystray

        itens = []
        if self._on_show_window is not None:
            # Primeiro item de propósito: é o clique que o usuário procura depois de fechar
            # a janela, e é o que FR-095 exige que exista.
            itens.append(pystray.MenuItem("Abrir painel", self._acao_abrir_painel))
            itens.append(pystray.Menu.SEPARATOR)
        itens.append(pystray.MenuItem(self._rotulo_pausa, self._acao_pausa))
        itens.append(pystray.MenuItem(self._rotulo_encerrar, self._acao_encerrar))
        if self._on_open_folder is not None:
            itens.append(pystray.Menu.SEPARATOR)
            itens.append(pystray.MenuItem("Abrir pasta da sessão", self._acao_abrir))
        if self._on_quit is not None:
            itens.append(pystray.Menu.SEPARATOR)
            itens.append(pystray.MenuItem(self._rotulo_encerrar_app, self._acao_encerrar_app))
        return pystray.Menu(*itens)

    def _rotulo_pausa(self, _item=None) -> str:  # noqa: ANN001
        with self._lock:
            estado = self._status.state
        if estado is TrayState.TRANSCREVENDO:
            return "Transcrevendo…"
        if estado is TrayState.REPOUSO:
            return "Nada sendo gravado"
        return "Retomar" if estado is TrayState.PAUSADO else "Pausar"

    def _rotulo_encerrar(self, _item=None) -> str:  # noqa: ANN001
        with self._lock:
            aguardando = self._status.awaiting_stop_confirmation
            estado = self._status.state
        if estado is TrayState.REPOUSO:
            return "Encerrar reunião"
        # A segunda via de confirmação de FR-062: o menu vira o próprio aceite, sem
        # diálogo modal que roube foco da reunião.
        return "Confirmar encerramento" if aguardando else "Encerrar"

    def _rotulo_encerrar_app(self, _item=None) -> str:  # noqa: ANN001
        """FR-096: o mesmo padrão de `_rotulo_encerrar`, aplicado ao aplicativo.

        Sem gravação em curso não há confirmação a pedir — encerrar não custa reunião
        nenhuma. Com gravação em curso, o rótulo **vira** o pedido de confirmação, e é o
        segundo acionamento dentro de seis segundos que encerra (SC-042).
        """
        with self._lock:
            if self._quit_pendente:
                return "Confirmar: encerrar o aplicativo e a gravação"
        return "Encerrar aplicativo"

    def _acao_pausa(self, _icon=None, _item=None) -> None:  # noqa: ANN001
        with self._lock:
            if self._status.state in (TrayState.TRANSCREVENDO, TrayState.REPOUSO):
                return
        self._enfileirar(self._on_toggle_pause, "pausar/retomar")

    def _acao_encerrar(self, _icon=None, _item=None) -> None:  # noqa: ANN001
        with self._lock:
            if self._status.state is TrayState.REPOUSO:
                return
        self._enfileirar(self._on_stop, "encerrar")

    def _acao_abrir(self, _icon=None, _item=None) -> None:  # noqa: ANN001
        if self._on_open_folder is not None:
            self._enfileirar(self._on_open_folder, "abrir pasta")

    def _acao_abrir_painel(self, _icon=None, _item=None) -> None:  # noqa: ANN001
        if self._on_show_window is not None:
            self._enfileirar(self._on_show_window, "abrir painel")

    def _acao_encerrar_app(self, _icon=None, _item=None) -> None:  # noqa: ANN001
        if self._on_quit is not None:
            self._enfileirar(self._on_quit, "encerrar aplicativo")

    @staticmethod
    def _enfileirar(callback: Callable[[], None], nome: str) -> None:
        try:
            callback()
        except Exception:  # pragma: no cover — nunca deixar subir para a bomba do pystray
            log.exception("callback de menu %r levantou exceção", nome)

    # --- interno -------------------------------------------------------------

    def _chave(self) -> tuple[TrayState, bool]:
        with self._lock:
            aviso = (
                self._status.mic_muted
                or self._status.system_muted
                or not self._status.hotkeys_available
            )
            return self._status.state, aviso

    def _imagem(self, chave: tuple[TrayState, bool]) -> Image.Image:
        if chave not in self._icones:
            self._icones[chave] = make_icon(chave[0], warning=chave[1])
        return self._icones[chave]
