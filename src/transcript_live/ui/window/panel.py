"""A janela: estados, medidores e botões (T022–T027, T030, T035, T036, T043–T060).

Tk da biblioteca padrão, por medição e por princípio. Medido em J-01: 0,31% de um núcleo
atualizando a 4 Hz, contra os 8,3% da captura — o que torna FR-130 e SC-043 questões
encerradas por construção. E o Princípio V da constituição decide sozinho entre uma opção de
custo zero e qualquer outra: PySide6 são ~100 MB e um segundo laço de eventos nativo para
desenhar seis rótulos e duas barras.

**A janela não decide nada.** Todo callback aqui envia um comando pelo canal e retorna
(contracts/window-ipc.md, regra 1). Nenhum callback toca em `SessionRecord`, em disco, em
dispositivo de áudio ou no Notion — não por disciplina, mas porque este processo não tem
como: o pacote não importa `capture/`, `transcribe/`, `archive/` nem `session.py`, e
`tests/unit/test_window_isolation.py` confere isso.

**Nenhum trecho de transcrição aparece em estado nenhum** (FR-110). O retrato que chega aqui
não tem campo de texto transcrito — a garantia é estrutural, não uma regra a lembrar.

**A tela não muda de forma entre as fases.** As áreas são as mesmas em repouso, gravando,
transcrevendo e no resultado; o que muda é o que cada uma diz. Frames trocados fariam a
janela pular de tamanho a cada transição, e a janela fica por cima da chamada de vídeo.
"""

from __future__ import annotations

import tkinter as tk
from tkinter import ttk

from ...app.commands import Directive, WindowCommand
from ...app.presentation import (
    AppPhase,
    NoticeAction,
    NoticeSeverity,
    PresentationState,
    ResultOutcome,
)
from ...app.prefs import MIN_HEIGHT, MIN_WIDTH, WindowPrefs, default_position
from ...logging_setup import get_logger
from .channel import WindowChannel
from .win32 import apply_no_activate, scale_for, toplevel_hwnd, window_rect, work_areas

log = get_logger("ui.window.panel")

#: Cadência do laço da janela. Mais fino que os 250 ms do retrato de propósito: o custo é
#: irrisório (J-01) e a contagem regressiva da confirmação de encerramento fica suave.
POLL_MS = 100

#: Espera antes de persistir uma geometria nova. Arrastar a janela dispara `<Configure>`
#: dezenas de vezes por segundo; gravar `data/window.json` em cada uma seria absurdo.
GEOMETRY_DEBOUNCE_MS = 700

#: Faixa do medidor. −60 dBFS é o chão visual: abaixo disso não há o que mostrar, e o
#: número em dBFS ao lado continua dizendo a verdade exata (esclarecimento de 2026-08-18:
#: nível instantâneo com o valor numérico ao lado).
METER_FLOOR_DBFS = -60.0

_COR_FUNDO = "#f4f4f5"
_COR_TEXTO = "#18181b"
_COR_FRACO = "#52525b"
_COR_GRAVANDO = "#d63031"
_COR_PAUSADO = "#a16207"
_COR_OK = "#15803d"
_COR_NIVEL = "#2563eb"
_COR_MUDO = "#dc2626"
_COR_TRILHO = "#d4d4d8"
_COR_AVISO_FUNDO = "#fef3c7"
_COR_FALHA_FUNDO = "#fee2e2"
_COR_INFO_FUNDO = "#e0f2fe"


def _hms(segundos: float) -> str:
    """`HH:MM:SS`, o mesmo formato do texto de apoio do ícone e dos avisos."""
    total = max(0, int(segundos))
    return f"{total // 3600:02d}:{(total % 3600) // 60:02d}:{total % 60:02d}"


def _nivel_texto(dbfs: float, *, live: bool) -> str:
    if not live:
        return "—"
    if dbfs == float("-inf"):
        return "-inf dBFS"
    return f"{dbfs:.1f} dBFS"


def _fracao(dbfs: float) -> float:
    if dbfs == float("-inf") or dbfs <= METER_FLOOR_DBFS:
        return 0.0
    return min(1.0, (dbfs - METER_FLOOR_DBFS) / (0.0 - METER_FLOOR_DBFS))


class _Meter:
    """Um medidor: rótulo, barra e o valor numérico ao lado.

    A barra é um `Canvas` e não um `ttk.Progressbar` por dois motivos: a barra do tema
    anima e suaviza (o esclarecimento pediu **nível instantâneo**), e trocar a cor dela
    para o vermelho de trilha muda depende do tema em uso.
    """

    def __init__(self, parent: tk.Widget, rotulo: str, escala: float) -> None:
        self.frame = ttk.Frame(parent)
        self.frame.columnconfigure(0, weight=1)

        linha = ttk.Frame(self.frame)
        linha.grid(row=0, column=0, sticky="ew")
        linha.columnconfigure(1, weight=1)

        self._rotulo = ttk.Label(linha, text=rotulo, style="Corpo.TLabel")
        self._rotulo.grid(row=0, column=0, sticky="w")
        self._valor = ttk.Label(linha, text="—", style="Fraco.TLabel", anchor="e")
        self._valor.grid(row=0, column=2, sticky="e")
        self._marca = ttk.Label(linha, text="", style="Mudo.TLabel", anchor="e")
        self._marca.grid(row=0, column=1, sticky="e", padx=(0, 8))

        altura = max(10, int(12 * escala))
        self._canvas = tk.Canvas(
            self.frame,
            height=altura,
            highlightthickness=0,
            bd=0,
            bg=_COR_TRILHO,
        )
        self._canvas.grid(row=1, column=0, sticky="ew", pady=(3, 0))
        self._barra = self._canvas.create_rectangle(0, 0, 0, altura, fill=_COR_NIVEL, width=0)

    def update(self, dbfs: float, *, muted: bool, live: bool) -> None:
        self._valor.configure(text=_nivel_texto(dbfs, live=live))
        # FR-105: a trilha muda é identificada **por nome**, e as duas podem estar mudas ao
        # mesmo tempo — cada medidor carrega a própria marca, então não há como uma
        # encobrir a outra.
        self._marca.configure(text="SEM SINAL" if muted else "")
        largura = self._canvas.winfo_width() or 1
        preenchido = int(largura * (_fracao(dbfs) if live else 0.0))
        self._canvas.coords(self._barra, 0, 0, preenchido, self._canvas.winfo_height())
        self._canvas.itemconfigure(self._barra, fill=_COR_MUDO if muted else _COR_NIVEL)
        self._canvas.configure(bg=_COR_FALHA_FUNDO if muted else _COR_TRILHO)


class Panel:
    """A janela do painel. Um objeto, um `Tk()`, a thread principal deste processo."""

    def __init__(
        self,
        channel: WindowChannel,
        prefs: WindowPrefs,
        *,
        app_name: str = "Transcript.Live",
    ) -> None:
        self._channel = channel
        self._app_name = app_name
        self._state = PresentationState(app_name=app_name)
        self._geometry_job: str | None = None
        self._visibility_job: str | None = None
        self._ultima_geometria: tuple[int, int, int, int] | None = None
        self._aviso_corrente = None
        #: Último valor pintado em cada área que entra e sai do grid. Repintar o que não
        #: mudou custa recálculo de geometria e um par de eventos por tique.
        self._ultimo_botao: dict[int, tuple[str, bool]] = {}
        self._ultimo_layout: tuple | None = None
        self._ultimo_aviso: tuple | None = None
        self._ultimo_rodape: str | None = None
        self._ultimo_diagnostico: str | None = None
        #: Começa falso de propósito: quem informa o núcleo de que a janela está na tela é
        #: o próprio `<Map>`, e é dali que o monitoramento de repouso é ligado (FR-101).
        #: Assumir "visível" aqui faria a primeira transição real ser um no-op.
        self._visivel = False

        # Invariante E: a posição salva é validada contra a configuração de telas vigente
        # **antes** de a janela existir. Monitor desconectado, resolução alterada ou
        # `window.json` com (−9999, −9999) caem no canto inferior direito da área útil do
        # primário, sem erro e sem que o usuário perceba (FR-109).
        self._areas = work_areas()
        areas = self._areas
        self._prefs = prefs.with_validated_position(areas, work_area=areas[0] if areas else None)
        #: A posição veio do padrão (e não de `window.json`)? Só nesse caso ela é recalculada
        #: depois de a moldura existir — ver `_pousar_na_area_util`.
        self._posicao_e_padrao = prefs.rect is None or prefs.rect != self._prefs.rect

        self._root = tk.Tk()
        self._root.title(app_name)
        self._root.configure(bg=_COR_FUNDO)
        self._root.report_callback_exception = self._on_callback_exception

        self._root.update_idletasks()
        self._hwnd = toplevel_hwnd(self._root)
        escala = scale_for(self._hwnd)

        # FR-107: por cima é o padrão. Aplicado **antes** da geometria, e não depois, por
        # causa do que `_aplicar_topmost` documenta: cada troca deste atributo descarta a
        # posição explícita da janela.
        self._root.attributes("-topmost", bool(self._prefs.always_on_top))

        largura = max(int(MIN_WIDTH * escala), int(self._prefs.width))
        altura = max(int(MIN_HEIGHT * escala), int(self._prefs.height))
        self._root.minsize(int(MIN_WIDTH * escala), int(MIN_HEIGHT * escala))
        if self._prefs.x is None or self._prefs.y is None:
            self._root.geometry(f"{largura}x{altura}")
        else:
            self._root.geometry(f"{largura}x{altura}+{self._prefs.x}+{self._prefs.y}")
        log.info(
            "janela pedida em %dx%d+%s+%s (escala %.2f, %d monitor(es)); Tk reporta %s",
            largura,
            altura,
            self._prefs.x,
            self._prefs.y,
            escala,
            len(areas),
            self._root.geometry(),
        )

        self._estilos(escala)
        self._construir(escala)

        # FR-108: `-topmost` põe por cima, `WS_EX_NOACTIVATE` impede que qualquer mudança de
        # estado roube o foco do teclado da chamada em andamento. Medido em J-08: o estilo
        # estendido vai de 0x00000108 para 0x08000108.
        apply_no_activate(self._hwnd)

        # FR-095: o X **esconde**, não encerra. A gravação continua, o ícone segue
        # indicando o estado, e o painel volta pelo item "Abrir painel" do menu do ícone.
        self._root.protocol("WM_DELETE_WINDOW", self._on_close)
        self._root.bind("<Map>", self._on_visibility)
        self._root.bind("<Unmap>", self._on_visibility)
        self._root.bind("<Configure>", self._on_configure)

        self._pintar()
        self._pousar_na_area_util()
        # Rede de segurança para o caso de o `<Map>` inicial não chegar até nós: sem este
        # aviso o núcleo nunca ligaria o monitoramento de repouso da primeira abertura.
        self._root.after(50, self._on_visibility)
        self._root.after(POLL_MS, self._tick)

    def _pousar_na_area_util(self) -> None:
        """Recoloca a janela padrão contando a moldura, que só existe depois de realizada.

        `geometry("+x+y")` posiciona a **moldura**, mas o tamanho que o Tk conhece é o da
        área cliente. Medido nesta máquina: a moldura acrescenta 16 px de largura e 39 px de
        altura, e sem esta correção o painel aberto no canto inferior direito termina com a
        última linha de botões atrás da barra de tarefas — o retângulo externo ia até y=1047
        numa área útil que acaba em 1032.

        Só age quando a posição veio do padrão. Posição escolhida pelo usuário é dele, mesmo
        que ele a tenha encostado na barra de tarefas de propósito.
        """
        if not self._posicao_e_padrao or not self._areas:
            return
        self._root.update_idletasks()
        externo = window_rect(self._hwnd)
        if externo is None:
            return
        largura = externo[2] - externo[0]
        altura = externo[3] - externo[1]
        x, y = default_position(self._areas[0], largura, altura)
        if (x, y) != (externo[0], externo[1]):
            self._root.geometry(f"+{x}+{y}")
            log.info(
                "posição padrão corrigida para (%d, %d): a moldura tem %dx%d contra %dx%d "
                "de área cliente",
                x,
                y,
                largura,
                altura,
                self._root.winfo_width(),
                self._root.winfo_height(),
            )

    # --- construção ----------------------------------------------------------

    def _estilos(self, escala: float) -> None:
        estilo = ttk.Style(self._root)
        try:
            estilo.theme_use("clam")
        except tk.TclError:  # pragma: no cover — tema sempre presente no Windows
            pass
        base = max(9, int(9 * escala))
        estilo.configure(".", background=_COR_FUNDO, foreground=_COR_TEXTO)
        estilo.configure("TFrame", background=_COR_FUNDO)
        estilo.configure("Corpo.TLabel", background=_COR_FUNDO, foreground=_COR_TEXTO,
                         font=("Segoe UI", base))
        estilo.configure("Fraco.TLabel", background=_COR_FUNDO, foreground=_COR_FRACO,
                         font=("Segoe UI", base))
        estilo.configure("Estado.TLabel", background=_COR_FUNDO, foreground=_COR_TEXTO,
                         font=("Segoe UI", base + 4, "bold"))
        estilo.configure("Tempo.TLabel", background=_COR_FUNDO, foreground=_COR_TEXTO,
                         font=("Consolas", base + 6))
        estilo.configure("Mudo.TLabel", background=_COR_FUNDO, foreground=_COR_MUDO,
                         font=("Segoe UI", base, "bold"))
        estilo.configure("Detalhe.TLabel", background=_COR_FUNDO, foreground=_COR_FRACO,
                         font=("Segoe UI", base - 1))
        estilo.configure("TCheckbutton", background=_COR_FUNDO, foreground=_COR_FRACO,
                         font=("Segoe UI", base - 1))
        estilo.configure("TButton", font=("Segoe UI", base))
        estilo.configure("Principal.TButton", font=("Segoe UI", base + 1, "bold"))

    def _construir(self, escala: float) -> None:
        pad = max(8, int(10 * escala))
        raiz = ttk.Frame(self._root, padding=pad)
        raiz.pack(fill="both", expand=True)
        raiz.columnconfigure(0, weight=1)
        raiz.rowconfigure(3, weight=1)

        # --- linha 0: estado, tempo e o controle de fixar (FR-104, FR-107) ---
        cabecalho = ttk.Frame(raiz)
        cabecalho.grid(row=0, column=0, sticky="ew")
        cabecalho.columnconfigure(0, weight=1)

        self._lbl_estado = ttk.Label(cabecalho, text="", style="Estado.TLabel")
        self._lbl_estado.grid(row=0, column=0, sticky="w")

        self._var_topo = tk.BooleanVar(value=bool(self._prefs.always_on_top))
        self._chk_topo = ttk.Checkbutton(
            cabecalho,
            text="Por cima",
            variable=self._var_topo,
            command=self._on_toggle_topmost,
        )
        self._chk_topo.grid(row=0, column=1, sticky="e")

        self._lbl_tempo = ttk.Label(cabecalho, text="", style="Tempo.TLabel")
        self._lbl_tempo.grid(row=1, column=0, sticky="w", pady=(2, 0))
        self._lbl_detalhe = ttk.Label(
            cabecalho, text="", style="Detalhe.TLabel", wraplength=1, justify="left"
        )
        self._lbl_detalhe.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(2, 0))

        ttk.Separator(raiz, orient="horizontal").grid(row=1, column=0, sticky="ew", pady=pad // 2)

        # --- linha 2: os dois medidores (FR-100, FR-104, FR-105) ---
        medidores = ttk.Frame(raiz)
        medidores.grid(row=2, column=0, sticky="ew")
        medidores.columnconfigure(0, weight=1)
        self._medidor_mic = _Meter(medidores, "Você (microfone)", escala)
        self._medidor_mic.frame.grid(row=0, column=0, sticky="ew")
        self._medidor_sistema = _Meter(medidores, "Participantes (sistema)", escala)
        self._medidor_sistema.frame.grid(row=1, column=0, sticky="ew", pady=(pad // 2, 0))

        # --- linha 3: área contextual (progresso, resultado, diagnóstico) ---
        self._contexto = ttk.Frame(raiz)
        self._contexto.grid(row=3, column=0, sticky="nsew", pady=(pad // 2, 0))
        self._contexto.columnconfigure(0, weight=1)
        self._contexto.rowconfigure(2, weight=1)

        self._barra_progresso = ttk.Progressbar(self._contexto, mode="determinate", maximum=1000)
        self._lbl_contexto = ttk.Label(
            self._contexto, text="", style="Corpo.TLabel", wraplength=1, justify="left"
        )
        self._txt_diagnostico = tk.Text(
            self._contexto,
            height=6,
            wrap="word",
            font=("Consolas", max(8, int(8 * escala))),
            bg="#ffffff",
            fg=_COR_TEXTO,
            relief="flat",
            highlightthickness=1,
            highlightbackground=_COR_TRILHO,
        )
        self._txt_diagnostico.configure(state="disabled")

        # --- linha 4: ações ---
        acoes = ttk.Frame(raiz)
        acoes.grid(row=4, column=0, sticky="ew", pady=(pad // 2, 0))
        acoes.columnconfigure(0, weight=1)
        acoes.columnconfigure(1, weight=1)
        self._btn_principal = ttk.Button(
            acoes, text="", style="Principal.TButton", command=self._on_principal
        )
        self._btn_principal.grid(row=0, column=0, sticky="ew", padx=(0, 4))
        self._btn_secundario = ttk.Button(acoes, text="", command=self._on_secundario)
        self._btn_secundario.grid(row=0, column=1, sticky="ew", padx=(4, 0))
        self._btn_terciario = ttk.Button(acoes, text="", command=self._on_terciario)
        self._btn_terciario.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(4, 0))

        # --- linha 5: avisos persistentes (FR-122, FR-125) ---
        self._quadro_aviso = tk.Frame(raiz, bg=_COR_AVISO_FUNDO, bd=0)
        self._quadro_aviso.grid(row=5, column=0, sticky="ew", pady=(pad // 2, 0))
        self._quadro_aviso.columnconfigure(0, weight=1)
        self._lbl_aviso = tk.Label(
            self._quadro_aviso,
            text="",
            bg=_COR_AVISO_FUNDO,
            fg=_COR_TEXTO,
            justify="left",
            anchor="w",
            wraplength=1,
            font=("Segoe UI", max(8, int(8 * escala))),
        )
        self._lbl_aviso.grid(row=0, column=0, sticky="ew", padx=6, pady=4)
        self._btn_aviso = ttk.Button(self._quadro_aviso, text="", command=self._on_acao_aviso)
        self._btn_aviso.grid(row=0, column=1, sticky="e", padx=(0, 6), pady=4)
        self._quadro_aviso.grid_remove()

        # --- linha 6: rodapé (FR-098, FR-131) ---
        self._lbl_rodape = ttk.Label(
            raiz, text="", style="Detalhe.TLabel", wraplength=1, justify="left"
        )
        self._lbl_rodape.grid(row=6, column=0, sticky="ew", pady=(pad // 2, 0))

        self._raiz_conteudo = raiz

    # --- laço ----------------------------------------------------------------

    def run(self) -> None:
        self._root.mainloop()

    def _tick(self) -> None:
        """Uma volta: consome o canal e repinta. Nunca bloqueia (regra 5 do contrato)."""
        novo_estado = False
        for mensagem in self._channel.drain():
            if isinstance(mensagem, PresentationState):
                self._state = mensagem
                novo_estado = True
            elif mensagem is Directive.SHOW:
                self._mostrar()
            elif mensagem is Directive.SHUTDOWN:
                log.info("sentinela de encerramento recebida")
                self._root.destroy()
                return
            else:
                log.warning("mensagem inesperada do núcleo: %r", type(mensagem))

        if self._channel.closed:
            # O núcleo morreu ou fechou o canal. Sair é o comportamento correto: uma janela
            # órfã ficaria de pé mostrando estado congelado (RJ-02).
            log.info("canal fechado — encerrando a janela")
            self._root.destroy()
            return

        # Repinta só quando há estado novo. O laço gira a 10 Hz para consumir o canal com
        # folga, mas o retrato chega a 4 Hz e **tudo** o que a janela mostra vem dele —
        # inclusive a contagem regressiva da confirmação, que o núcleo calcula. Repintar as
        # voltas vazias seria trabalho sem nada de novo a mostrar (FR-130).
        if novo_estado:
            self._pintar()
        self._root.after(POLL_MS, self._tick)

    # --- pintura -------------------------------------------------------------

    def _pintar(self) -> None:
        estado = self._state
        self._ajustar_larguras()

        self._pintar_cabecalho(estado)
        self._pintar_medidores(estado)
        self._pintar_contexto(estado)
        self._pintar_acoes(estado)
        self._pintar_aviso(estado)
        self._pintar_rodape(estado)

        if self._var_topo.get() != bool(estado.always_on_top):
            self._var_topo.set(bool(estado.always_on_top))
            self._aplicar_topmost(bool(estado.always_on_top))

    def _ajustar_larguras(self) -> None:
        """`wraplength` em pixels precisa acompanhar a largura real da janela."""
        largura = max(120, self._root.winfo_width() - 40)
        for rotulo in (self._lbl_detalhe, self._lbl_contexto, self._lbl_rodape):
            if int(rotulo.cget("wraplength")) != largura:
                rotulo.configure(wraplength=largura)
        alvo_aviso = max(120, largura - 100)
        if int(self._lbl_aviso.cget("wraplength")) != alvo_aviso:
            self._lbl_aviso.configure(wraplength=alvo_aviso)

    def _pintar_cabecalho(self, estado: PresentationState) -> None:
        if estado.phase is AppPhase.GRAVANDO:
            if estado.paused:
                titulo, cor = "PAUSADO", _COR_PAUSADO
            else:
                titulo, cor = "GRAVANDO", _COR_GRAVANDO
            self._lbl_tempo.configure(text=_hms(estado.recorded_seconds))
        elif estado.phase is AppPhase.TRANSCREVENDO:
            titulo, cor = "Transcrevendo", _COR_NIVEL
            self._lbl_tempo.configure(text="")
        elif estado.phase is AppPhase.RESULTADO:
            titulo, cor = "Reunião encerrada", _COR_TEXTO
            self._lbl_tempo.configure(text="")
        else:
            # FR-099: em repouso a indicação precisa ser inequívoca. "Nada está sendo
            # gravado" é a frase, não a ausência de indicador.
            titulo, cor = "Nada sendo gravado", _COR_TEXTO
            self._lbl_tempo.configure(text="")
        self._lbl_estado.configure(text=titulo, foreground=cor)
        self._lbl_detalhe.configure(text=self._texto_detalhe(estado))

    def _texto_detalhe(self, estado: PresentationState) -> str:
        partes: list[str] = []
        if estado.phase is AppPhase.REPOUSO:
            partes.append(
                "Nenhum arquivo foi criado. Fale e toque um som para conferir as duas "
                "trilhas antes de gravar."
            )
        if estado.phase is AppPhase.GRAVANDO:
            # FR-125: o veredito da verificação inicial de sinal e a plataforma detectada
            # existem desde a feature 001 e só apareciam em notificação momentânea.
            if estado.signal_verdict:
                partes.append(estado.signal_verdict)
            if estado.platform:
                partes.append(f"Reunião detectada: {estado.platform}")
            if estado.session_id:
                partes.append(f"Sessão {estado.session_id}")
        return "  ·  ".join(partes)

    def _pintar_medidores(self, estado: PresentationState) -> None:
        self._medidor_mic.update(
            estado.mic_dbfs, muted=estado.mic_muted, live=estado.levels_live
        )
        self._medidor_sistema.update(
            estado.system_dbfs, muted=estado.system_muted, live=estado.levels_live
        )

    def _pintar_contexto(self, estado: PresentationState) -> None:
        """Decide **qual** área contextual está no grid, e só remonta quando ela muda."""
        if estado.diagnostics is not None:
            layout = "diagnostico"
        elif estado.phase is AppPhase.TRANSCREVENDO and estado.progress:
            layout = "progresso"
        elif estado.phase is AppPhase.RESULTADO and estado.result is not None:
            layout = "resultado"
        elif estado.pending_progress:
            layout = "pendente"
        else:
            layout = "vazio"

        if layout != self._ultimo_layout:
            self._ultimo_layout = layout
            # O diagnóstico ocupa a área contextual inteira enquanto existir (FR-123).
            self._txt_diagnostico.grid_remove()
            self._barra_progresso.grid_remove()
            self._lbl_contexto.grid_remove()
            if layout == "diagnostico":
                self._txt_diagnostico.grid(row=2, column=0, sticky="nsew")
            elif layout in ("progresso", "pendente"):
                self._barra_progresso.grid(row=0, column=0, sticky="ew", pady=(0, 4))
                self._lbl_contexto.grid(row=1, column=0, sticky="ew")
            elif layout == "resultado":
                self._lbl_contexto.grid(row=1, column=0, sticky="ew")

        if layout == "diagnostico":
            self._mostrar_diagnostico(estado)
        elif layout == "progresso":
            self._mostrar_progresso(estado.progress, "Transcrevendo")
        elif layout == "pendente":
            self._mostrar_progresso(estado.pending_progress, "Transcrição pendente")
        elif layout == "resultado":
            self._lbl_contexto.configure(text=self._texto_resultado(estado.result))

    def _mostrar_progresso(self, progresso: tuple[float, float], rotulo: str) -> None:
        """FR-116: andamento **em relação ao total**, nunca um indicador indefinido."""
        feito, total = progresso
        if total > 0:
            self._barra_progresso.configure(value=max(0.0, min(1000.0, 1000.0 * feito / total)))
            pct = int(100 * min(1.0, feito / total))
            self._lbl_contexto.configure(
                text=f"{rotulo}: {_hms(feito)} de {_hms(total)} ({pct}%)"
            )
        else:
            self._barra_progresso.configure(value=0)
            self._lbl_contexto.configure(text=f"{rotulo}: preparando…")

    def _texto_resultado(self, resultado) -> str:  # noqa: ANN001 — TranscriptionResult
        linhas: list[str] = []
        if resultado.outcome is ResultOutcome.PRONTA:
            linhas.append(f"Transcrição pronta: {resultado.word_count} palavras.")
            arquivo = {
                "arquivada": "Arquivada no Notion.",
                "falhou": "O envio ao Notion falhou; a transcrição local está intacta.",
                "nao_configurado": "Notion não configurado — a transcrição fica só em disco.",
                "nao_aplicavel": "",
            }[resultado.archive.value]
            if arquivo:
                linhas.append(arquivo)
            if resultado.rung_reason:
                linhas.append(f"Degrau reduzido: {resultado.rung_reason}")
        elif resultado.outcome is ResultOutcome.FALHOU:
            # FR-119: informar a falha **e** que o áudio foi preservado. Sem a segunda
            # metade, a primeira sugere que a reunião foi perdida — e não foi.
            linhas.append("A transcrição falhou.")
            if resultado.audio_preserved:
                linhas.append(
                    "O áudio está preservado em disco: dá para tentar de novo sem "
                    "regravar a reunião."
                )
        elif resultado.outcome is ResultOutcome.DESCARTADA:
            linhas.append("Sessão descartada.")
            if resultado.discard_reason:
                linhas.append(resultado.discard_reason)
        else:  # AUDIO_PRESERVADO
            linhas.append("Áudio salvo. A transcrição ficou pendente.")
        return "\n".join(linhas)

    def _mostrar_diagnostico(self, estado: PresentationState) -> None:
        visao = estado.diagnostics
        marcas = {"OK": "[ ok ]", "FALHOU": "[FALHA]", "AVISO": "[avis]", "PENDENTE": "[pend]"}
        linhas = []
        for passo in visao.steps:
            linhas.append(f"{marcas.get(passo.status, '[    ]')} {passo.step}. {passo.name}")
            if passo.detail:
                for linha in passo.detail.splitlines():
                    linhas.append(f"        {linha.strip()}")
        if visao.running:
            linhas.append("")
            linhas.append("verificando… a gravação fica bloqueada até terminar (FR-124)")
        texto = "\n".join(linhas)
        if texto == self._ultimo_diagnostico:
            return
        self._ultimo_diagnostico = texto
        self._txt_diagnostico.configure(state="normal")
        self._txt_diagnostico.delete("1.0", "end")
        self._txt_diagnostico.insert("1.0", texto)
        self._txt_diagnostico.see("end")
        self._txt_diagnostico.configure(state="disabled")

    def _pintar_acoes(self, estado: PresentationState) -> None:
        principal, secundario, terciario = self._rotulos_de_acao(estado)
        self._aplicar(self._btn_principal, principal, 0)
        self._aplicar(self._btn_secundario, secundario, 1)
        self._aplicar(self._btn_terciario, terciario, 2)

    def _rotulos_de_acao(
        self, estado: PresentationState
    ) -> tuple[tuple[str, bool], tuple[str, bool], tuple[str, bool]]:
        """`(rótulo, habilitado)` de cada botão, por fase. Rótulo vazio esconde o botão."""
        if estado.phase is AppPhase.GRAVANDO:
            pausa = "Retomar" if estado.paused else "Pausar"
            if estado.awaiting_stop_confirmation:
                # FR-112 e FR-113: a confirmação vive **no próprio botão**, com o tempo à
                # vista. Uma caixa de diálogo roubaria o foco da chamada em andamento.
                restante = estado.stop_confirmation_expires_in or 0.0
                encerrar = f"Confirmar encerramento ({max(0, int(restante + 0.99))} s)"
            else:
                encerrar = "Encerrar reunião"
            return (encerrar, True), (pausa, True), ("Abrir pasta da sessão", True)

        if estado.phase is AppPhase.TRANSCREVENDO:
            return ("", False), ("", False), ("Abrir pasta da sessão", True)

        if estado.phase is AppPhase.RESULTADO:
            resultado = estado.result
            tem_texto = resultado is not None and resultado.outcome is ResultOutcome.PRONTA
            # SC-047: **uma única ação** leva ao arquivo de transcrição.
            return (
                ("Abrir transcrição", tem_texto),
                ("Concluir", True),
                ("Abrir pasta da sessão", True),
            )

        # REPOUSO — FR-099: uma **única** ação principal para iniciar.
        return (
            ("Iniciar gravação", estado.can_start),
            ("Diagnóstico", estado.can_run_diagnostics),
            ("", False),
        )

    def _aplicar(self, botao: ttk.Button, rotulo_e_estado: tuple[str, bool], indice: int) -> None:
        """Só toca no widget quando algo mudou de fato.

        Regridar um botão a cada 100 ms funciona e é desperdício: cada `grid`/`grid_remove`
        gera `<Map>`/`<Unmap>`, que os bindtags entregam ao binding da raiz, e o Tk recalcula
        a geometria do quadro inteiro. É o mesmo cuidado que `TrayIcon.update` já toma com o
        ícone e o texto de apoio.
        """
        if self._ultimo_botao.get(indice) == rotulo_e_estado:
            return
        self._ultimo_botao[indice] = rotulo_e_estado
        rotulo, habilitado = rotulo_e_estado
        if not rotulo:
            botao.grid_remove()
            return
        botao.configure(text=rotulo, state="normal" if habilitado else "disabled")
        if indice == 2:
            botao.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(4, 0))
        else:
            botao.grid(row=0, column=indice, sticky="ew",
                       padx=(0, 4) if indice == 0 else (4, 0))

    def _pintar_aviso(self, estado: PresentationState) -> None:
        """Invariante C: o aviso persiste enquanto for verdade. Não expira por tempo."""
        if not estado.notices:
            self._aviso_corrente = None
            if self._ultimo_aviso is not None:
                self._ultimo_aviso = None
                self._quadro_aviso.grid_remove()
            return

        aviso = max(estado.notices, key=lambda a: _PESO_SEVERIDADE[a.severity])
        chave = (aviso.kind, aviso.severity, aviso.text, aviso.action, len(estado.notices))
        self._aviso_corrente = aviso
        if chave == self._ultimo_aviso:
            return
        self._ultimo_aviso = chave
        fundo = {
            NoticeSeverity.FALHA: _COR_FALHA_FUNDO,
            NoticeSeverity.AVISO: _COR_AVISO_FUNDO,
            NoticeSeverity.INFO: _COR_INFO_FUNDO,
        }[aviso.severity]
        texto = aviso.text
        if len(estado.notices) > 1:
            texto += f"  (+{len(estado.notices) - 1})"
        self._quadro_aviso.configure(bg=fundo)
        self._lbl_aviso.configure(text=texto, bg=fundo)

        rotulo = {
            NoticeAction.TRANSCREVER_SESSAO: "Transcrever",
            NoticeAction.ABRIR_PASTA: "Abrir pasta",
            NoticeAction.NENHUMA: "",
        }[aviso.action]
        if rotulo:
            self._btn_aviso.configure(text=rotulo)
            self._btn_aviso.grid()
        else:
            self._btn_aviso.grid_remove()
        self._quadro_aviso.grid()

    def _pintar_rodape(self, estado: PresentationState) -> None:
        partes: list[str] = []
        # FR-131: a transcrição pendente é **indicada**, sem ocupar o lugar do estado da
        # gravação em curso — por isso ela vive no rodapé e não no cabeçalho.
        if estado.pending_transcription:
            partes.append(f"Transcrição pendente: sessão {estado.pending_transcription}")
        if not estado.hotkeys_available:
            partes.append("Atalho de teclado indisponível — use esta janela ou o ícone")
        texto = "  ·  ".join(partes)
        if texto == self._ultimo_rodape:
            return
        self._ultimo_rodape = texto
        self._lbl_rodape.configure(text=texto)
        if partes:
            self._lbl_rodape.grid()
        else:
            self._lbl_rodape.grid_remove()

    # --- callbacks: cada um envia um comando e retorna ------------------------

    def _on_principal(self) -> None:
        fase = self._state.phase
        if fase is AppPhase.GRAVANDO:
            self._channel.send(WindowCommand.STOP_REQUEST)
        elif fase is AppPhase.RESULTADO:
            self._channel.send(WindowCommand.OPEN_TRANSCRIPT)
        elif fase is AppPhase.REPOUSO:
            self._channel.send(WindowCommand.START)

    def _on_secundario(self) -> None:
        fase = self._state.phase
        if fase is AppPhase.GRAVANDO:
            self._channel.send(WindowCommand.TOGGLE_PAUSE)
        elif fase is AppPhase.RESULTADO:
            self._channel.send(WindowCommand.DISMISS_RESULT)
        elif fase is AppPhase.REPOUSO:
            self._channel.send(WindowCommand.RUN_DIAGNOSTICS)

    def _on_terciario(self) -> None:
        self._channel.send(WindowCommand.OPEN_FOLDER)

    def _on_acao_aviso(self) -> None:
        aviso = getattr(self, "_aviso_corrente", None)
        if aviso is None:
            return
        if aviso.action is NoticeAction.TRANSCREVER_SESSAO:
            self._channel.send(WindowCommand.TRANSCRIBE_SESSION, aviso.session_id)
        elif aviso.action is NoticeAction.ABRIR_PASTA:
            self._channel.send(WindowCommand.OPEN_FOLDER, aviso.session_id)

    def _on_toggle_topmost(self) -> None:
        ligado = bool(self._var_topo.get())
        self._aplicar_topmost(ligado)
        self._channel.send(WindowCommand.SET_ALWAYS_ON_TOP, ligado)

    def _aplicar_topmost(self, ligado: bool) -> None:
        """Fixa ou desafixa **preservando a posição da janela** (FR-107 + FR-109).

        Medido nesta máquina: no Windows, cada mudança de `wm attributes -topmost` faz o Tk
        descartar a geometria explícita, e a janela reaparece na posição padrão em cascata do
        sistema (52,52 → 104,104 → …). Sem restaurar a geometria, **desafixar teleportaria o
        painel para o canto superior esquerdo** — e FR-109 promete que a posição é lembrada.

        O `HWND` sobrevive à troca (medido: o mesmo handle antes e depois), e o Tk só mexe no
        bit `WS_EX_TOPMOST`, então `WS_EX_NOACTIVATE` continua valendo. A reaplicação é
        idempotente e barata, e vale como cinto e suspensório de FR-108.
        """
        geometria = self._root.geometry()
        self._root.attributes("-topmost", bool(ligado))
        self._root.geometry(geometria)
        apply_no_activate(self._hwnd)

    def _on_close(self) -> None:
        """FR-095: esconder, nunca encerrar. Nada da sessão é afetado."""
        self._root.withdraw()
        self._notificar_visibilidade(False)

    def _on_visibility(self, evento=None) -> None:  # noqa: ANN001
        """FR-101, J-07: `normal` monitora; `withdrawn` e `iconic` não.

        Coberta por outra janela **continua** monitorando — não gera evento nenhum, e
        detectar oclusão de terceiros exigiria varrer a geometria de janelas alheias a cada
        tique. O esclarecimento de 2026-08-19 registrou a rejeição.

        **Só eventos da própria janela contam.** O mecanismo de `bindtags` do Tk põe o nome
        do toplevel nas etiquetas de **todos** os widgets dentro dele, então um `<Unmap>` de
        um botão que saiu do grid chega a este binding. Medido: um laço que faz
        `grid()`/`grid_remove()` a 10 Hz produziu 63 eventos em 3 s, todos de widgets filhos.
        Sem este filtro, cada repintura consulta o estado da janela e o núcleo recebe um
        par de mensagens por tique — e o monitoramento de repouso abre e fecha o
        dispositivo de áudio junto (J-06 mediu 257 ms por ciclo).
        """
        if evento is not None and getattr(evento, "widget", None) is not self._root:
            return
        if self._visibility_job is not None:
            try:
                self._root.after_cancel(self._visibility_job)
            except tk.TclError:  # pragma: no cover
                pass
        # Amortecimento curto: `withdraw()` seguido de `deiconify()` gera um par de eventos, e
        # consultar o estado só depois de o Tk assentar evita mandar ao núcleo uma transição
        # que já foi desfeita.
        self._visibility_job = self._root.after(150, self._checar_visibilidade)

    def _checar_visibilidade(self) -> None:
        self._visibility_job = None
        self._notificar_visibilidade(self._root.state() in ("normal", "zoomed"))

    def _notificar_visibilidade(self, visivel: bool) -> None:
        if visivel == self._visivel:
            return
        self._visivel = visivel
        log.info(
            "janela %s (wm state=%r)", "na tela" if visivel else "fora da tela", self._root.state()
        )
        self._channel.send(
            WindowCommand.WINDOW_SHOWN if visivel else WindowCommand.WINDOW_HIDDEN
        )

    def _on_configure(self, evento=None) -> None:  # noqa: ANN001
        # Mesmo filtro de `_on_visibility`, e pelo mesmo motivo: `<Configure>` de widget
        # filho chega aqui pelos bindtags, e a geometria que interessa é a da janela.
        if evento is not None and getattr(evento, "widget", None) is not self._root:
            return
        if self._geometry_job is not None:
            try:
                self._root.after_cancel(self._geometry_job)
            except tk.TclError:  # pragma: no cover
                pass
        self._geometry_job = self._root.after(GEOMETRY_DEBOUNCE_MS, self._enviar_geometria)

    def _enviar_geometria(self) -> None:
        self._geometry_job = None
        if self._root.state() not in ("normal", "zoomed"):
            return
        geometria = (
            int(self._root.winfo_x()),
            int(self._root.winfo_y()),
            int(self._root.winfo_width()),
            int(self._root.winfo_height()),
        )
        if geometria == self._ultima_geometria:
            return
        self._ultima_geometria = geometria
        self._channel.send(WindowCommand.SET_GEOMETRY, geometria)

    # --- reabertura ----------------------------------------------------------

    def _mostrar(self) -> None:
        """`deiconify()` no processo existente — instantâneo, e sem roubar o foco (FR-108).

        `WS_EX_NOACTIVATE` já está aplicado, então nem `deiconify` nem `lift` ativam a
        janela. `lift` sem `focus_force`: trazer para a frente é o pedido; roubar o teclado
        da chamada em andamento não é.
        """
        try:
            self._root.deiconify()
            self._root.lift()
        except tk.TclError as erro:  # pragma: no cover
            log.warning("não foi possível mostrar a janela: %s", erro)
            return
        self._notificar_visibilidade(True)

    # --- rede de segurança ---------------------------------------------------

    def _on_callback_exception(self, exc, val, tb) -> None:  # noqa: ANN001
        """RJ-03: sob `pythonw.exe` isto iria para um `stderr` inexistente e sumiria."""
        log.error("exceção num callback de widget", exc_info=(exc, val, tb))


_PESO_SEVERIDADE = {
    NoticeSeverity.INFO: 0,
    NoticeSeverity.AVISO: 1,
    NoticeSeverity.FALHA: 2,
}
