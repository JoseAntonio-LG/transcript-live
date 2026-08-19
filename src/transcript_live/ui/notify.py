"""Notificações do Windows via `windows-toasts` 1.3.1 (D-16, FR-005).

**Não bloqueia**: medido em 0,024 s por toast nesta máquina. A alternativa popular
`win11toast.toast()` é síncrona e **bloqueia até o toast ser dispensado** — 15,45 s
medidos. Chamada da thread de controle, congelaria o app inteiro.

**O AUMID é passado, não registrado.** `create_toast_notifier()` falha num Python não
empacotado (`0x80070490`), mas `create_toast_notifier_with_id("<qualquer string>")`
funciona — é por isso que basta instanciar `WindowsToaster("Transcript.Live")`, sem
MSIX e sem atalho no menu Iniciar.

**A versão é fixada em 1.3.1 no requirements.** As classes `ToastTextN` foram
removidas no 1.x em favor de `Toast(text_fields=[...])`: um upgrade despercebido
quebraria todos os avisos de uma vez.

Nenhuma função aqui levanta exceção. Um toast que falha é um aviso perdido; uma
exceção subindo da thread de controle é uma reunião perdida.

O catálogo abaixo é a tabela de contracts/cli.md § Notificações, com os textos
literais. Os avisos de FR-005 são **posteriores** à ação; o único pedido **prévio** é
`stop_requested()`, que existe para FR-062.
"""

from __future__ import annotations

import threading

from ..logging_setup import get_logger

log = get_logger("ui.notify")

# Este pacote é folha de propósito: `ui/` não importa o modelo de domínio. É o que
# permite ao controlador em `session.py` receber estes objetos sem criar ciclo de
# import. Os avisos de sinal chegam como texto — os valores de `SignalWarning` já são
# strings, então passar o enum continua funcionando.

#: Texto de aplicação exibido no toast. Passado ao toaster, nunca registrado no SO.
APP_NAME = "Transcript.Live"


def format_hms(segundos: float) -> str:
    """`HH:MM:SS` — o formato que aparece nos toasts e no tooltip da bandeja."""
    total = max(0, int(segundos))
    return f"{total // 3600:02d}:{(total % 3600) // 60:02d}:{total % 60:02d}"


def _com_degrau(corpo: str, rung_reason: str | None) -> str:
    """Acrescenta a queda de degrau ao corpo do aviso de conclusão (FR-066, SC-019).

    O aviso de entrega é o único momento em que o usuário certamente está olhando: a
    transcrição ele lê depois, e o log não lê nunca. Quando o resultado saiu num degrau
    pior do que a máquina comporta, é aqui que ele precisa descobrir — junto do motivo,
    porque "degrau reduzido" sozinho não sugere o que fazer a respeito.

    Sem queda de degrau, o corpo fica exatamente como o contrato da spec 001 o define.
    """
    if not rung_reason:
        return corpo
    return f"{corpo} ⚠️ Degrau reduzido: {rung_reason}."


class Notifier:
    """Emissor de toasts. Silencioso em caso de falha, por desenho."""

    def __init__(self, app_name: str = APP_NAME, *, enabled: bool = True) -> None:
        self.app_name = app_name
        self.enabled = enabled
        self._toaster = None
        self._lock = threading.Lock()

    def _get_toaster(self):  # noqa: ANN202 — tipo da biblioteca
        if self._toaster is None:
            from windows_toasts import WindowsToaster

            self._toaster = WindowsToaster(self.app_name)
        return self._toaster

    def show(self, titulo: str, corpo: str | None = None) -> bool:
        """Mostra um toast. Devolve se conseguiu — nunca levanta."""
        if not self.enabled:
            log.debug("toast suprimido (desabilitado): %s | %s", titulo, corpo or "")
            return False
        try:
            from windows_toasts import Toast

            campos = [titulo] if corpo is None else [titulo, corpo]
            with self._lock:
                self._get_toaster().show_toast(Toast(text_fields=campos))
            log.info("toast: %s%s", titulo, f" — {corpo}" if corpo else "")
            return True
        except Exception as erro:
            log.warning("não foi possível exibir o toast (%s): %s", titulo, erro)
            return False

    # --- Catálogo: gravação (contracts/cli.md) -------------------------------

    def recording_started(self) -> None:
        """FR-006: as duas fontes com sinal."""
        self.show("Gravando", "Mic e áudio do sistema com sinal.")

    def signal_problem(self, aviso: str) -> None:
        """FR-006: canal mudo. Avisa sem interromper a gravação.

        `aviso` é um valor de `SignalWarning` (`mic_mudo`, `system_mudo`,
        `ambos_mudos`), aceito como texto para manter este pacote sem dependência do
        modelo de domínio.
        """
        textos = {
            "mic_mudo": "Gravando, mas o microfone está sem sinal. Verifique o dispositivo.",
            "system_mudo": "Gravando, mas o áudio do sistema está sem sinal. "
            "Verifique a saída de som.",
            "ambos_mudos": "Gravando, mas nenhuma das duas fontes tem sinal. "
            "Verifique os dispositivos.",
        }
        corpo = textos.get(str(aviso))
        if corpo is None:
            log.warning("aviso de sinal desconhecido: %r", aviso)
            return
        self.show("Atenção", corpo)

    def paused(self, recorded_seconds: float) -> None:
        self.show("Pausado", f"Pausado em {format_hms(recorded_seconds)}")

    def resumed(self) -> None:
        self.show("Retomado")

    def stop_requested(self) -> None:
        """FR-062 — o **único** pedido de confirmação prévia. Sem diálogo modal."""
        self.show("Encerrar a gravação?", "Acione de novo para confirmar.")

    def stop_cancelled(self) -> None:
        self.show("Encerramento cancelado", "A gravação continua.")

    def quit_requested(self) -> None:
        """FR-096: encerrar o **aplicativo** com gravação em curso pede confirmação.

        Mesma assimetria de `stop_requested`, e pelo mesmo motivo: encerrar o aplicativo
        durante uma reunião não pode custar a reunião por um clique só (SC-042).
        """
        self.show(
            "Encerrar o aplicativo?",
            "Há uma gravação em curso. Acione de novo para confirmar.",
        )

    def quit_cancelled(self) -> None:
        self.show("Encerramento cancelado", "O aplicativo continua e a gravação segue.")

    def stopped_transcribing(self) -> None:
        """Texto do contrato. Só usar quando existir transcrição para acontecer."""
        self.show("Encerrado", "Transcrevendo…")

    def stopped_audio_only(self, recorded_seconds: float) -> None:
        """Encerramento sem transcritor disponível nesta instalação.

        Existe porque prometer "Transcrevendo…" sem worker seria mentir para o
        usuário. O áudio está em disco e a sessão fica elegível a `retranscrever`.
        """
        self.show(
            "Encerrado",
            f"{format_hms(recorded_seconds)} de áudio salvos. Transcrição pendente.",
        )

    def auto_stopped(self, limite_horas: float) -> None:
        """FR-009."""
        horas = int(limite_horas) if float(limite_horas).is_integer() else limite_horas
        self.show("Limite atingido", f"Limite de {horas} h atingido. Encerrado e processando.")

    def pause_limit_reached(self, limite_minutos: float) -> None:
        """FR-010: sessão esquecida em pausa."""
        minutos = int(limite_minutos) if float(limite_minutos).is_integer() else limite_minutos
        self.show(
            "Sessão finalizada",
            f"Pausada por mais de {minutos} min. Finalizada e processando o que foi capturado.",
        )

    def discarded(self, recorded_seconds: float, minimo_segundos: float) -> None:
        """FR-012."""
        self.show(
            "Sessão descartada",
            f"Gravação de {int(recorded_seconds)} s descartada "
            f"(mínimo {int(minimo_segundos)} s).",
        )

    def already_recording(self) -> None:
        """FR-011."""
        self.show(
            "Gravação já em andamento",
            "Use o ícone da bandeja para pausar ou encerrar a sessão atual.",
        )

    def disk_full(self) -> None:
        """spec.md § Edge Cases: preserva o que já está em disco."""
        self.show(
            "Sem espaço em disco",
            "A gravação foi encerrada e o áudio já capturado está preservado.",
        )

    def device_problem(self, detalhe: str) -> None:
        self.show("Problema no dispositivo de áudio", detalhe)

    # --- Catálogo: transcrição e arquivamento (usados a partir de T043/T062) --

    def provisional_ready(self) -> None:
        """FR-019. **Não ocorre** com `transcricao_ao_vivo` desligada nem quando o
        processamento foi postergado — é a condicional de SC-002."""
        self.show("Transcrição provisória pronta", "Versão definitiva em andamento.")

    def transcript_ready(self, rung_reason: str | None = None) -> None:
        """Texto do contrato. Só usar quando o arquivamento existir de fato (T062)."""
        self.show("Transcrição pronta", _com_degrau("Arquivando no Notion…", rung_reason))

    def transcript_ready_local(self, palavras: int, rung_reason: str | None = None) -> None:
        """Transcrição pronta sem arquivamento disponível nesta instalação.

        Mesma razão de `stopped_audio_only`: o texto do contrato promete "Arquivando no
        Notion…", e prometer isso antes de T062 existir seria mentir para o usuário.
        Troca-se a promessa pelo fato — a transcrição está em disco, com quantas
        palavras.
        """
        self.show(
            "Transcrição pronta",
            _com_degrau(f"{palavras} palavras em transcript.md.", rung_reason),
        )

    def transcription_aborted(self) -> None:
        """Interrupção pedida pelo usuário durante o passe definitivo.

        Não está na tabela de contracts/cli.md porque a interrupção da transcrição não
        estava prevista ali. O aviso existe para que a ação não pareça ter falhado: o
        áudio continua em disco e `retranscrever` retoma de onde estava.
        """
        self.show(
            "Transcrição interrompida",
            "O áudio está preservado. Use `retranscrever` para tentar de novo.",
        )

    def interrupted_session_found(self, quantidade: int, session_id: str) -> None:
        """Sessão deixada por um crash, encontrada na inicialização (T049, SC-005).

        Sob `pythonw.exe` não existe console, então sem este aviso a única evidência de
        que uma reunião sobreviveu à queda estaria no arquivo de log — que ninguém abre
        quando tudo parece normal.
        """
        if quantidade == 1:
            corpo = f"Sessão {session_id} tem áudio não transcrito. Use `retranscrever`."
        else:
            corpo = (
                f"{quantidade} sessões com áudio não transcrito, a mais recente "
                f"{session_id}. Use `retranscrever`."
            )
        self.show("Gravação interrompida recuperada", corpo)

    def transcription_failed(self, tentativas: int) -> None:
        """FR-053."""
        self.show(
            "Transcrição falhou",
            f"Falhou após {tentativas} tentativas. Áudio preservado.",
        )

    def archived(self) -> None:
        """FR-028."""
        self.show("Reunião arquivada", "Pronta para /resumo-reuniao")

    def archive_failed(self) -> None:
        """FR-029."""
        self.show("Envio ao Notion falhou", "Transcrição salva localmente.")
