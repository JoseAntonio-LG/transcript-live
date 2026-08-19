"""Sessão de reunião: máquina de estados, metadados em disco e limites de segurança.

`session.json` é o que permite retomar depois de uma queda de energia e o que a
retenção consulta para decidir o que pode apagar. Por isso ele é escrito
**atomicamente** (`.tmp` + `os.replace`) e reescrito a **cada** transição de estado
e a cada pausa/retomada — não só no fim. Um JSON truncado por crash perderia o
estado inteiro da sessão (contracts/transcript-format.md § Invariantes).

Os cinco invariantes de data-model.md valem aqui. O terceiro é o que protege áudio:
sessão em `gravando`, `transcrevendo` ou `falhou` tem `expires_at` nulo nas duas
trilhas e **não pode** ser expirada pela retenção, independentemente da data. Entrar
em `falhou` **zera** um `expires_at` já definido, porque FR-054 permite retranscrever
a partir do áudio e apagá-lo tornaria essa retentativa impossível.

O controlador da thread principal — dono do estado, consumidor da fila alimentada por
bandeja, atalhos e captura — está no fim deste arquivo. Ele recebe gravador, bandeja e
notificador **já construídos**: assim este módulo não importa `capture/` nem `ui/`, e
o núcleo de domínio continua importável sem arrastar áudio, COM nem Pillow.
"""

from __future__ import annotations

import ctypes
import json
import os
import queue
import secrets
import tempfile
import threading
import time
from ctypes import wintypes
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Iterable, Protocol

from .logging_setup import DATA_DIR, get_logger

log = get_logger("session")

SESSIONS_DIR = DATA_DIR / "sessions"
SESSION_JSON = "session.json"
TRANSCRIPT_MD = "transcript.md"

#: Taxa e formato de gravação. 16 kHz mono é o formato nativo do Whisper e está na
#: lista curta que o Opus aceita (8/12/16/24/48 kHz), então nada precisa ser
#: reamostrado no caminho todo (D-02, D-13).
SAMPLE_RATE = 16_000
CHANNELS = 1


class SessionState(str, Enum):
    """Estados persistidos. `pausado` **não** é estado — é flag dentro de `gravando`."""

    GRAVANDO = "gravando"
    DESCARTADA = "descartada"
    TRANSCREVENDO = "transcrevendo"
    TRANSCRITA = "transcrita"
    ARQUIVADA = "arquivada"
    RESUMIDA = "resumida"
    FALHOU = "falhou"


#: Transições válidas, exatamente como a tabela de data-model.md § Máquina de estados.
VALID_TRANSITIONS: dict[SessionState, frozenset[SessionState]] = {
    SessionState.GRAVANDO: frozenset({SessionState.TRANSCREVENDO, SessionState.DESCARTADA}),
    SessionState.DESCARTADA: frozenset(),
    SessionState.TRANSCREVENDO: frozenset({SessionState.TRANSCRITA, SessionState.FALHOU}),
    SessionState.TRANSCRITA: frozenset({SessionState.ARQUIVADA, SessionState.FALHOU}),
    SessionState.ARQUIVADA: frozenset({SessionState.RESUMIDA, SessionState.FALHOU}),
    SessionState.RESUMIDA: frozenset({SessionState.RESUMIDA}),
    SessionState.FALHOU: frozenset({SessionState.TRANSCREVENDO}),
}

#: Estados em que o áudio é intocável pela retenção (invariante 3, FR-055).
AUDIO_PROTECTED_STATES = frozenset(
    {SessionState.GRAVANDO, SessionState.TRANSCREVENDO, SessionState.FALHOU}
)


class TrackSource(str, Enum):
    """As duas fontes. Não é lista variável — é um par nomeado (data-model.md)."""

    MIC = "mic"
    SYSTEM = "system"


class SignalWarning(str, Enum):
    """Resultado da verificação de sinal dos primeiros 5 s (FR-006, D-05)."""

    MIC_MUDO = "mic_mudo"
    SYSTEM_MUDO = "system_mudo"
    AMBOS_MUDOS = "ambos_mudos"


class TranscriptionKind(str, Enum):
    PROVISORIA = "provisoria"
    DEFINITIVA = "definitiva"


class SessionError(Exception):
    """Erro de sessão."""


class InvalidTransition(SessionError):
    """Transição de estado que a máquina não permite."""


class InvariantError(SessionError):
    """Um dos invariantes de data-model.md foi violado."""


class RecordingAlreadyActive(SessionError):
    """Já existe uma gravação em andamento (FR-011). Código de saída 4."""


# --- Metadados ----------------------------------------------------------------


@dataclass
class TrackMeta:
    """Uma trilha de áudio.

    `first_frame_monotonic` é **obrigatório**: a diferença entre as duas trilhas é o
    offset de alinhamento, e sem ele a sessão não é confiável para atribuição de
    fala. Medido: duas threads independentes produzem trilhas de durações
    diferentes (5,60 s vs 5,70 s numa janela de 6,0 s) — **nunca** assumir que a
    amostra N de uma corresponde à N da outra (R-04).
    """

    wav_path: str
    opus_path: str | None = None
    first_frame_monotonic: float | None = None
    sample_rate: int = SAMPLE_RATE
    channels: int = CHANNELS
    expires_at: datetime | None = None
    #: Avisos de descontinuidade emitidos pela soundcard. **É o sinal de glitch de
    #: captura** — não silenciar (D-02).
    discontinuity_count: int = 0

    def to_json(self) -> dict[str, Any]:
        return {
            "wav_path": self.wav_path,
            "opus_path": self.opus_path,
            "first_frame_monotonic": self.first_frame_monotonic,
            "sample_rate": self.sample_rate,
            "channels": self.channels,
            "expires_at": self.expires_at.isoformat() if self.expires_at else None,
            "discontinuity_count": self.discontinuity_count,
        }

    @classmethod
    def from_json(cls, data: dict[str, Any], *, default_name: str) -> TrackMeta:
        return cls(
            wav_path=data.get("wav_path") or default_name,
            opus_path=data.get("opus_path"),
            first_frame_monotonic=data.get("first_frame_monotonic"),
            sample_rate=int(data.get("sample_rate", SAMPLE_RATE)),
            channels=int(data.get("channels", CHANNELS)),
            expires_at=_parse_dt(data.get("expires_at")),
            discontinuity_count=int(data.get("discontinuity_count", 0)),
        )


@dataclass
class Pause:
    """Intervalo de pausa.

    A posição é em **segundos de áudio gravado**, não de tempo de parede, porque a
    semântica escolhida é cortar: o áudio não contém o período pausado. É essa
    marcação que permite a FR-016 pôr o aviso no lugar certo da transcrição (D-04).
    """

    paused_at_recorded: float
    wall_duration: float = 0.0

    def to_json(self) -> dict[str, Any]:
        return {
            "paused_at_recorded": round(self.paused_at_recorded, 3),
            "wall_duration": round(self.wall_duration, 3),
        }

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> Pause:
        return cls(
            paused_at_recorded=float(data.get("paused_at_recorded", 0.0)),
            wall_duration=float(data.get("wall_duration", 0.0)),
        )


@dataclass
class TranscriptionMeta:
    kind: TranscriptionKind
    md_path: str = TRANSCRIPT_MD
    word_count: int = 0
    model: str = ""
    #: Por que este degrau, em linguagem comum. Nulo quando foi o degrau principal —
    #: aí não há queda a explicar (FR-066, e alimenta o passo 9 de `verificar`).
    rung_reason: str | None = None
    #: Quantas substituições de vocabulário o texto sofreu (FR-080d).
    corrections_applied: int = 0

    def to_json(self) -> dict[str, Any]:
        return {
            "kind": self.kind.value,
            "md_path": self.md_path,
            "word_count": self.word_count,
            "model": self.model,
            "rung_reason": self.rung_reason,
            "corrections_applied": self.corrections_applied,
        }

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> TranscriptionMeta:
        """Lê o bloco `transcription`, tolerando sessões anteriores à feature 002.

        As quatro sessões gravadas antes dela não têm `rung_reason` nem
        `corrections_applied`. `None` e `0` são os valores certos para "não registrado" e
        são também os valores certos para "degrau principal, nenhuma correção" — a
        coincidência é feliz e é o que dispensa migração (FR-088).
        """
        return cls(
            kind=TranscriptionKind(data.get("kind", TranscriptionKind.PROVISORIA.value)),
            md_path=data.get("md_path", TRANSCRIPT_MD),
            word_count=int(data.get("word_count", 0)),
            model=data.get("model", ""),
            rung_reason=data.get("rung_reason") or None,
            corrections_applied=int(data.get("corrections_applied", 0) or 0),
        )


def new_session_id(now: datetime | None = None) -> str:
    """`AAAAMMDDTHHMMSS-<6 hex>`, gerado **localmente** — nunca pelo Notion (D-19).

    O sufixo aleatório existe porque o carimbo de segundo não é único por
    construção: duas sessões criadas no mesmo segundo colidiriam de diretório.
    """
    momento = now or datetime.now()
    return f"{momento:%Y%m%dT%H%M%S}-{secrets.token_hex(3)}"


@dataclass
class SessionRecord:
    """O estado operacional de uma sessão, espelhado em `session.json`."""

    session_id: str
    started_at: datetime
    root: Path
    recorded_seconds: float = 0.0
    wall_seconds: float = 0.0
    state: SessionState = SessionState.GRAVANDO
    language: str = "pt"
    platform: str | None = None
    signal_warning: SignalWarning | None = None
    failure_reason: str | None = None
    transcribe_attempts: int = 0
    notion_page_id: str | None = None
    summary_block_id: str | None = None
    tracks: dict[TrackSource, TrackMeta] = field(default_factory=dict)
    pauses: list[Pause] = field(default_factory=list)
    transcription: TranscriptionMeta | None = None

    # --- criação e caminhos --------------------------------------------------

    @classmethod
    def create(cls, *, sessions_dir: Path | None = None, now: datetime | None = None) -> SessionRecord:
        """Cria o diretório da sessão e o registro inicial em `gravando`."""
        base = sessions_dir or SESSIONS_DIR
        momento = now or datetime.now().astimezone()
        session_id = new_session_id(momento)
        root = base / session_id
        root.mkdir(parents=True, exist_ok=False)
        registro = cls(
            session_id=session_id,
            started_at=momento,
            root=root,
            tracks={
                TrackSource.MIC: TrackMeta(wav_path="mic.wav"),
                TrackSource.SYSTEM: TrackMeta(wav_path="system.wav"),
            },
        )
        registro.save()
        log.info("sessão criada: %s em %s", session_id, root)
        return registro

    @property
    def json_path(self) -> Path:
        return self.root / SESSION_JSON

    @property
    def transcript_path(self) -> Path:
        return self.root / TRANSCRIPT_MD

    def wav_path(self, source: TrackSource) -> Path:
        return self.root / self.tracks[source].wav_path

    # --- persistência atômica (invariante 1 do contrato) ---------------------

    def to_json(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "started_at": self.started_at.isoformat(),
            "recorded_seconds": round(self.recorded_seconds, 3),
            "wall_seconds": round(self.wall_seconds, 3),
            "state": self.state.value,
            "language": self.language,
            "platform": self.platform,
            "signal_warning": self.signal_warning.value if self.signal_warning else None,
            "failure_reason": self.failure_reason,
            "transcribe_attempts": self.transcribe_attempts,
            "notion_page_id": self.notion_page_id,
            "summary_block_id": self.summary_block_id,
            "tracks": {source.value: meta.to_json() for source, meta in self.tracks.items()},
            "pauses": [p.to_json() for p in self.pauses],
            "transcription": self.transcription.to_json() if self.transcription else None,
        }

    def save(self) -> None:
        """Escreve `session.json` de forma atômica.

        `.tmp` no **mesmo diretório** (`os.replace` só é atômico dentro do mesmo
        volume), `fsync` antes de renomear — o rename atômico não serve de nada se o
        conteúdo ainda estiver no page cache quando a energia cair.
        """
        payload = json.dumps(self.to_json(), ensure_ascii=False, indent=2)
        self.root.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=self.root, prefix=".session-", suffix=".tmp")
        tmp = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, self.json_path)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise

    @classmethod
    def load(cls, root: Path) -> SessionRecord:
        """Lê `session.json`. Tolerante por desenho: recuperação não pode abortar.

        Campos ausentes ou incoerentes viram aviso no log, não exceção — este é o
        caminho que T049 usa para varrer sessões deixadas por um crash, e ali
        desistir de uma sessão é perder a reunião.
        """
        root = Path(root)
        dados = json.loads((root / SESSION_JSON).read_text(encoding="utf-8"))
        tracks: dict[TrackSource, TrackMeta] = {}
        brutos = dados.get("tracks") or {}
        for source in TrackSource:
            tracks[source] = TrackMeta.from_json(
                brutos.get(source.value) or {}, default_name=f"{source.value}.wav"
            )
        registro = cls(
            session_id=dados.get("session_id", root.name),
            started_at=_parse_dt(dados.get("started_at")) or datetime.now().astimezone(),
            root=root,
            recorded_seconds=float(dados.get("recorded_seconds", 0.0)),
            wall_seconds=float(dados.get("wall_seconds", 0.0)),
            state=SessionState(dados.get("state", SessionState.GRAVANDO.value)),
            language=dados.get("language", "pt"),
            platform=dados.get("platform"),
            signal_warning=(
                SignalWarning(dados["signal_warning"]) if dados.get("signal_warning") else None
            ),
            failure_reason=dados.get("failure_reason"),
            transcribe_attempts=int(dados.get("transcribe_attempts", 0)),
            notion_page_id=dados.get("notion_page_id"),
            summary_block_id=dados.get("summary_block_id"),
            tracks=tracks,
            pauses=[Pause.from_json(p) for p in dados.get("pauses") or []],
            transcription=(
                TranscriptionMeta.from_json(dados["transcription"])
                if dados.get("transcription")
                else None
            ),
        )
        for problema in registro.invariant_violations():
            log.warning("sessão %s carregada com invariante violado: %s", registro.session_id, problema)
        return registro

    # --- invariantes (data-model.md) -----------------------------------------

    def invariant_violations(self, *, duration_limit_seconds: float | None = None) -> list[str]:
        """Lista o que está violado, em vez de levantar no primeiro problema.

        Devolver a lista inteira importa no diagnóstico: uma sessão com dois
        invariantes rotos conta uma história diferente de uma com um só.
        """
        problemas: list[str] = []

        if duration_limit_seconds is not None and self.recorded_seconds > duration_limit_seconds:
            problemas.append(
                f"invariante 1: recorded_seconds={self.recorded_seconds:.1f} "
                f"acima do limite de {duration_limit_seconds:.0f} s"
            )

        if self.state is SessionState.DESCARTADA and self.notion_page_id:
            problemas.append("invariante 2: sessão descartada não pode ter notion_page_id")

        if self.state in AUDIO_PROTECTED_STATES:
            for source, meta in self.tracks.items():
                if meta.expires_at is not None:
                    problemas.append(
                        f"invariante 3: trilha {source.value} tem expires_at em estado "
                        f"{self.state.value}, onde o áudio é protegido"
                    )

        if self.summary_block_id and not self.notion_page_id:
            problemas.append("invariante 4: summary_block_id exige notion_page_id")

        return problemas

    def check_invariants(self, *, duration_limit_seconds: float | None = None) -> None:
        problemas = self.invariant_violations(duration_limit_seconds=duration_limit_seconds)
        if problemas:
            raise InvariantError("; ".join(problemas))

    # --- transições ----------------------------------------------------------

    def can_transition_to(self, novo: SessionState) -> bool:
        return novo in VALID_TRANSITIONS[self.state]

    def transition_to(
        self,
        novo: SessionState,
        *,
        failure_reason: str | None = None,
        retention_days: int | None = None,
    ) -> None:
        """Muda de estado, normaliza `expires_at` e persiste. Rejeita o inválido.

        A normalização de `expires_at` acontece **aqui** e em nenhum outro lugar, de
        modo que os invariantes valem por construção:

        - entrar em `transcrita` define a data nas duas trilhas — o gate da
          expiração é a transcrição, não o arquivamento (FR-055);
        - entrar em `falhou` **zera** a data, venha a falha da transcrição ou do
          arquivamento, porque retranscrever exige o áudio (FR-054, invariante 3).
        """
        if novo is self.state and novo is not SessionState.RESUMIDA:
            log.debug("sessão %s já está em %s", self.session_id, novo.value)
            return
        if not self.can_transition_to(novo):
            raise InvalidTransition(
                f"sessão {self.session_id}: transição {self.state.value} → {novo.value} "
                "não é permitida pela máquina de estados"
            )

        anterior = self.state
        self.state = novo

        if novo is SessionState.FALHOU:
            self.failure_reason = failure_reason
            for meta in self.tracks.values():
                meta.expires_at = None
        elif novo is SessionState.TRANSCRITA:
            self.failure_reason = None
            if retention_days is not None:
                self.set_audio_expiry(retention_days)
        elif novo is SessionState.TRANSCREVENDO:
            # Retentativa manual a partir de `falhou`: a razão da falha anterior
            # deixa de valer, e o áudio segue protegido (estado protegido).
            self.failure_reason = None
            for meta in self.tracks.values():
                meta.expires_at = None

        self.check_invariants()
        self.save()
        log.info(
            "sessão %s: %s → %s%s",
            self.session_id,
            anterior.value,
            novo.value,
            f" ({failure_reason})" if failure_reason else "",
        )

    def set_audio_expiry(self, retention_days: int) -> None:
        """Define `expires_at` nas duas trilhas a partir de `started_at` (FR-045)."""
        if self.state in AUDIO_PROTECTED_STATES:
            log.debug(
                "expiração não definida: estado %s protege o áudio (FR-055)", self.state.value
            )
            return
        prazo = self.started_at + timedelta(days=retention_days)
        for meta in self.tracks.values():
            meta.expires_at = prazo

    def mark_failed(self, reason: str) -> None:
        """Atalho para `transition_to(FALHOU)` com a razão registrada (FR-053)."""
        self.transition_to(SessionState.FALHOU, failure_reason=reason)

    # --- pausas --------------------------------------------------------------

    def begin_pause(self, at_recorded_seconds: float) -> Pause:
        pausa = Pause(paused_at_recorded=at_recorded_seconds)
        self.pauses.append(pausa)
        self.save()
        return pausa

    def end_pause(self, wall_duration: float) -> None:
        if not self.pauses:
            log.warning("retomada sem pausa registrada na sessão %s", self.session_id)
            return
        self.pauses[-1].wall_duration = wall_duration
        self.save()

    # --- limites de segurança (T028) -----------------------------------------

    def duration_limit_reached(self, limite_segundos: float) -> bool:
        """Limite de FR-009, medido em **áudio gravado** — não em tempo de parede.

        A distinção é o ponto: uma sessão pausada por duas horas não atingiu limite
        de duração nenhum; quem trata dela é `pause_limit_reached`.
        """
        return self.recorded_seconds >= limite_segundos

    def below_minimum(self, minimo_segundos: float) -> bool:
        """FR-012: abaixo do mínimo a sessão é descartada e não gera página."""
        return self.recorded_seconds < minimo_segundos

    def offsets(self) -> dict[TrackSource, float]:
        """Offset de alinhamento por trilha, em segundos (R-04).

        `offset = first_frame_monotonic[trilha] − min(todos)`. Devolve zeros quando
        alguma trilha não tem o carimbo — e nesse caso a sessão **não** é confiável
        para atribuição de fala, o que quem chama precisa registrar.
        """
        marcas = {
            source: meta.first_frame_monotonic
            for source, meta in self.tracks.items()
            if meta.first_frame_monotonic is not None
        }
        if len(marcas) < len(self.tracks):
            log.warning(
                "sessão %s sem first_frame_monotonic em todas as trilhas: "
                "alinhamento não confiável (R-04)",
                self.session_id,
            )
            return {source: 0.0 for source in self.tracks}
        base = min(marcas.values())
        return {source: marca - base for source, marca in marcas.items()}


def iter_sessions(sessions_dir: Path | None = None) -> Iterable[SessionRecord]:
    """Percorre as sessões em disco, da mais nova para a mais antiga.

    Um diretório ilegível é registrado e pulado: a varredura de recuperação não
    pode parar na primeira sessão corrompida.
    """
    base = sessions_dir or SESSIONS_DIR
    if not base.exists():
        return
    for caminho in sorted(base.iterdir(), reverse=True):
        if not (caminho / SESSION_JSON).exists():
            continue
        try:
            yield SessionRecord.load(caminho)
        except (OSError, ValueError, KeyError) as erro:
            log.warning("sessão ilegível em %s: %s", caminho, erro)


# --- Recuperação pós-crash (T049, FR-008, SC-004, SC-005) ---------------------


@dataclass(frozen=True)
class RecoveredSession:
    """Sessão encontrada em `gravando` na inicialização: sobrou de uma falha.

    Uma sessão em `gravando` sem processo gravando significa que `stop()` nunca rodou —
    queda de energia, kill, crash. O áudio até o instante da falha está em disco e
    íntegro, porque `wave.writeframes()` reescreve os tamanhos declarados a cada
    chamada e o `fsync` periódico cobre a queda de energia (D-03). O que falta é
    transcrever, e é isso que `retranscrever` faz.
    """

    session: SessionRecord
    seconds: float
    tracks_with_audio: tuple[TrackSource, ...]

    @property
    def usable(self) -> bool:
        """Tem áudio para transcrever. Uma trilha basta — a outra pode estar muda."""
        return bool(self.tracks_with_audio) and self.seconds > 0.0


def recover_interrupted_sessions(sessions_dir: Path | None = None) -> list[RecoveredSession]:
    """Varre `data/sessions/` por sessões deixadas em `gravando` e as deixa elegíveis.

    Chamada na inicialização, **depois** de tomar o lock de instância única: sem o
    lock, uma sessão em andamento apareceria aqui como interrompida.

    O que esta função conserta é `recorded_seconds`. Num encerramento normal quem a
    escreve é `DualRecorder.stop()`; num crash ela ficou no último valor persistido —
    tipicamente zero, ou a posição da última pausa. Sem correção, a duração no cabeçalho
    da transcrição mentiria e a checagem de duração mínima de FR-012 poderia descartar
    uma reunião de uma hora. A duração real vem do cabeçalho do próprio WAV.

    Não muda o estado: `gravando` já protege o áudio da retenção (invariante 3) e
    `gravando → transcrevendo` é a transição que `retranscrever` executa (FR-054).
    """
    from .transcribe.engine import wav_seconds  # import tardio: evita ciclo com merge.py

    recuperadas: list[RecoveredSession] = []
    for sessao in iter_sessions(sessions_dir):
        if sessao.state is not SessionState.GRAVANDO:
            continue

        duracoes: dict[TrackSource, float] = {}
        for source in sessao.tracks:
            caminho = sessao.wav_path(source)
            duracoes[source] = wav_seconds(caminho) if caminho.exists() else 0.0

        com_audio = tuple(source for source, duracao in duracoes.items() if duracao > 0.0)
        maior = max(duracoes.values(), default=0.0)

        if maior > sessao.recorded_seconds:
            log.info(
                "sessão %s interrompida: recorded_seconds %.1f → %.1f s, corrigido pelo "
                "cabeçalho do WAV",
                sessao.session_id,
                sessao.recorded_seconds,
                maior,
            )
            sessao.recorded_seconds = maior
            try:
                sessao.save()
            except OSError as erro:
                log.error("não foi possível corrigir %s: %s", sessao.json_path, erro)
        elif sessao.recorded_seconds > maior + 1.0:
            log.warning(
                "sessão %s registra %.1f s mas o áudio em disco tem %.1f s",
                sessao.session_id,
                sessao.recorded_seconds,
                maior,
            )

        recuperada = RecoveredSession(
            session=sessao, seconds=maior, tracks_with_audio=com_audio
        )
        if recuperada.usable:
            log.warning(
                "sessão %s deixada em gravando com %.1f s de áudio em %s — elegível a "
                "`retranscrever %s` (FR-054)",
                sessao.session_id,
                maior,
                ", ".join(source.value for source in com_audio),
                sessao.session_id,
            )
        else:
            log.info(
                "sessão %s deixada em gravando sem áudio utilizável", sessao.session_id
            )
        recuperadas.append(recuperada)

    return recuperadas


def _parse_dt(value: Any) -> datetime | None:
    if not value:
        return None
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        log.warning("data inválida em session.json: %r", value)
        return None


# --- Instância única (T029, FR-011) -------------------------------------------

_ERROR_ALREADY_EXISTS = 183


class InstanceLock:
    """Mutex nomeado do Windows — impede duas gravações simultâneas (FR-011).

    Mutex nomeado e não arquivo de lock: o SO libera o handle quando o processo
    morre, de qualquer forma que morra. Um arquivo de PID sobreviveria a um crash e
    passaria a mentir que existe gravação ativa, exigindo limpeza manual justamente
    depois de uma falha — o pior momento.

    O escopo `Local\\` basta: o uso é de um usuário numa máquina.
    """

    NAME = "Local\\TranscriptLive.Recording"

    def __init__(self, name: str | None = None) -> None:
        self._name = name or self.NAME
        self._handle: int | None = None

    def acquire(self) -> bool:
        """Tenta tomar o lock. Falso significa que já existe gravação ativa."""
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
        kernel32.CreateMutexW.restype = wintypes.HANDLE

        handle = kernel32.CreateMutexW(None, True, self._name)
        erro = ctypes.get_last_error()
        if not handle:
            log.error("não foi possível criar o mutex de instância única (erro %d)", erro)
            return False
        if erro == _ERROR_ALREADY_EXISTS:
            kernel32.CloseHandle(handle)
            log.warning("gravação já em andamento — segunda instância recusada (FR-011)")
            return False
        self._handle = handle
        return True

    def release(self) -> None:
        if self._handle is None:
            return
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.ReleaseMutex(wintypes.HANDLE(self._handle))
        kernel32.CloseHandle(wintypes.HANDLE(self._handle))
        self._handle = None

    def __enter__(self) -> InstanceLock:
        if not self.acquire():
            raise RecordingAlreadyActive(
                "já existe uma gravação em andamento. Use o ícone da bandeja para "
                "pausar ou encerrar a sessão atual."
            )
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()


def monotonic() -> float:
    """`perf_counter` — o relógio usado em `first_frame_monotonic` (R-04).

    Centralizado num único lugar para que as duas trilhas nunca sejam carimbadas
    com relógios diferentes, que é como um offset vira lixo silenciosamente.
    """
    return time.perf_counter()


# --- Controlador da thread principal (T035, T036) ------------------------------


class Command(str, Enum):
    """Comandos que chegam pela fila. Bandeja e atalhos **só** enfileiram (D-17)."""

    TOGGLE_PAUSE = "toggle_pause"
    PAUSE = "pause"
    RESUME = "resume"
    #: Pedido de encerramento por qualquer das duas vias — exige confirmação (FR-062).
    STOP_REQUEST = "stop_request"
    #: Encerramento sem confirmação: limite atingido, disco cheio, falha fatal.
    STOP_NOW = "stop_now"
    OPEN_FOLDER = "open_folder"


@dataclass(frozen=True)
class SignalVerdict:
    """Resultado da verificação de sinal. `None` como retorno significa "ainda não"."""

    warning: SignalWarning | None


class RecorderLike(Protocol):
    """O que o controlador exige de um gravador. Implementado por `capture.recorder`."""

    fatal_error: Exception | None

    def start(self) -> None: ...
    def stop(self) -> None: ...
    def pause(self) -> bool: ...
    def resume(self) -> bool: ...
    @property
    def is_paused(self) -> bool: ...
    @property
    def recorded_seconds(self) -> float: ...
    @property
    def paused_seconds(self) -> float: ...
    def levels(self) -> dict[TrackSource, float]: ...


#: Janela para a segunda confirmação de encerramento. Alguns segundos: o suficiente
#: para um acionamento deliberado, curto o bastante para não ficar armado por engano.
STOP_CONFIRMATION_SECONDS = 6.0

#: Tique do laço de controle: 4 Hz, a taxa de atualização do tooltip (D-15).
TICK_SECONDS = 0.25

#: Carência entre observar o processo de transcrição morto e declarar falha. A fila do
#: `multiprocessing` entrega por uma thread alimentadora, então a última mensagem pode
#: chegar alguns milissegundos **depois** de o processo sair. Declarar falha antes de
#: drenar isso transformaria uma transcrição bem-sucedida em `falhou`.
WORKER_DEATH_GRACE_SECONDS = 3.0

#: Espera máxima pelo processo de transcrição no encerramento. Ele precisa ser
#: aguardado: `hard_exit` usa `os._exit`, que não espera filho nenhum, e um transcritor
#: órfão continuaria escrevendo num diretório de sessão que ninguém mais vigia.
WORKER_JOIN_SECONDS = 20.0


class ControllerPhase(str, Enum):
    """Fase do controlador. Não é o estado da sessão — é o que o laço está vigiando.

    A gravação e a transcrição convivem: o passe ao vivo roda **durante** a fase
    `GRAVANDO`, e a fase `TRANSCREVENDO` é só o intervalo entre o fim da captura e o
    fim do passe definitivo, em que a bandeja mostra progresso e nada mais acontece.
    """

    GRAVANDO = "gravando"
    TRANSCREVENDO = "transcrevendo"
    ENCERRADO = "encerrado"


class SessionController:
    """Dono do estado da sessão. Roda na thread principal e consome uma `queue.Queue`.

    Todo o resto é periférico: a bandeja tem a bomba de mensagens dela, os atalhos têm
    a deles, a captura tem duas threads, e a transcrição vai num **processo** separado
    (D-17). Nenhum deles decide nada — todos enfileiram comandos aqui.

    O caminho de encerramento é explícito: `Event` setado, gravador parado, ícone
    removido, atalhos liberados. Não depende de `KeyboardInterrupt`, que não existe sob
    `pythonw.exe` e não interrompe uma thread parada em `GetMessageW`.

    **A assimetria de atrito de FR-062 vive aqui**: pausar e retomar executam direto e
    só avisam depois; encerrar exige um segundo acionamento dentro de
    `STOP_CONFIRMATION_SECONDS`. Um pausar acidental não custa nada; um encerrar
    acidental perde a reunião (R-03).
    """

    def __init__(
        self,
        *,
        session: SessionRecord,
        settings,  # transcript_live.config.Settings — anotação evitada para não acoplar
        recorder: RecorderLike,
        notifier,
        tray=None,
        hotkeys=None,
        signal_probe: Callable[[], SignalVerdict | None] | None = None,
        platform_probe: Callable[[], str | None] | None = None,
        transcriber=None,  # transcribe.worker.TranscriptionWorker — tipo evitado de propósito
        archiver=None,  # archive.archiver.Archiver — idem; `None` desliga o envio ao Notion
    ) -> None:
        self.session = session
        self.settings = settings
        self.recorder = recorder
        self.notifier = notifier
        self.tray = tray
        self.hotkeys = hotkeys
        self._signal_probe = signal_probe
        self._platform_probe = platform_probe
        self.transcriber = transcriber
        self.archiver = archiver

        self.queue: queue.Queue[Command] = queue.Queue()
        self._stop_event = threading.Event()
        self._awaiting_stop_until: float | None = None
        self._signal_checked = False
        self._finalized = False

        self.phase = ControllerPhase.GRAVANDO
        self._progress: tuple[float, float] | None = None
        self._provisional_seen = False
        self._terminal_seen = False
        self._worker_dead_since: float | None = None
        self._worker_mod = None

        # Import tardio e deliberado: mantém os imports de módulo deste arquivo
        # restritos ao domínio, sem arrastar Pillow e pystray para quem só quer a
        # máquina de estados (por exemplo, os testes de `merge.py`).
        from .ui.tray import TrayState, TrayStatus

        self._TrayState = TrayState
        self._TrayStatus = TrayStatus

    # --- entrada de comandos -------------------------------------------------

    def submit(self, command: Command) -> None:
        """Enfileira um comando. Seguro de qualquer thread — é o que a bandeja usa."""
        self.queue.put(command)

    def submit_hotkey(self, nome: str) -> None:
        """Adapta o nome do atalho registrado para um comando."""
        mapa = {
            "pausar": Command.TOGGLE_PAUSE,
            "encerrar": Command.STOP_REQUEST,
        }
        comando = mapa.get(nome)
        if comando is None:
            log.warning("atalho desconhecido acionado: %s", nome)
            return
        self.submit(comando)

    # --- laço principal ------------------------------------------------------

    def step(self, timeout: float = TICK_SECONDS) -> None:
        """Uma volta do laço: consome no máximo um comando e vigia a sessão.

        Extraído de `run()` para que o supervisor do aplicativo possa dar as voltas no
        próprio laço, sem que este controlador deixe de ser dono da thread principal nem
        precise de uma thread só dele (research.md § J-05 da feature 003). `run()`
        continua existindo, com o mesmo contrato, para quem já o usa.

        `timeout=0.0` torna a chamada não bloqueante, que é como o supervisor a usa: ele
        já paga a espera de um tique na fila **dele**.
        """
        try:
            comando = self.queue.get(timeout=timeout)
        except queue.Empty:
            comando = None
        if comando is not None:
            self._handle(comando)
        self._tick()

    def start_transcriber(self) -> None:
        """Sobe o processo de transcrição, ou o desliga desta sessão se não subir.

        Extraído de `run()` junto com `step()`, e pelo mesmo motivo: o supervisor precisa
        do efeito sem precisar do laço bloqueante. Idempotente do ponto de vista de quem
        chama — `run()` continua chamando exatamente uma vez.
        """
        # O passe ao vivo começa junto com a gravação: ele lê os WAVs em crescimento e
        # não espera o fim da reunião (T044). Se o processo não subir, a gravação segue —
        # o áudio é o insubstituível, a transcrição é retomável depois (FR-054).
        if self.transcriber is not None and not self.transcriber.start():
            log.error("transcrição indisponível nesta sessão; a gravação continua")
            self.transcriber = None

    def run(self) -> SessionState:
        """Bloqueia até a sessão terminar. Devolve o estado final."""
        log.info("controlador iniciado para a sessão %s", self.session.session_id)

        self.start_transcriber()

        while not self._stop_event.is_set():
            self.step()
        return self.session.state

    def _handle(self, comando: Command) -> None:
        if comando is Command.OPEN_FOLDER:
            self._open_folder()
            return
        if comando is Command.STOP_REQUEST:
            self._stop_request()
            return
        if comando is Command.STOP_NOW:
            if self.phase is ControllerPhase.GRAVANDO:
                self._finalize(auto=True)
            return

        if self.phase is not ControllerPhase.GRAVANDO:
            # Pausar não significa nada depois que a captura parou. Ignorar é melhor
            # que fingir: o rótulo do menu já mostra "Transcrevendo…" (D-15).
            log.debug("comando %s ignorado na fase %s", comando.value, self.phase.value)
            return

        if comando is Command.TOGGLE_PAUSE:
            self._toggle_pause()
        elif comando is Command.PAUSE:
            self._pause()
        elif comando is Command.RESUME:
            self._resume()

    def _tick(self) -> None:
        if self.phase is ControllerPhase.GRAVANDO:
            self._tick_recording()
        elif self.phase is ControllerPhase.TRANSCREVENDO:
            self._tick_transcribing()

    def _tick_recording(self) -> None:
        # 1. Falha fatal na captura (disco cheio, dispositivo perdido): encerra
        #    preservando o que já está em disco (T030).
        erro = getattr(self.recorder, "fatal_error", None)
        if erro is not None:
            log.error("encerrando por falha de captura: %s", erro)
            self._notificar_falha_de_captura(erro)
            self._finalize(auto=True, failure=str(erro))
            return

        # 2. Verificação de sinal dos primeiros 5 s (FR-006).
        self._check_signal()

        # 3. O passe ao vivo reporta **durante** a gravação: é daqui que sai o aviso de
        #    transcrição provisória pronta (FR-019).
        self._drain_transcriber()

        # 4. Limite de duração, medido em áudio gravado — não em tempo de parede (FR-009).
        if self.recorder.recorded_seconds >= self.settings.limite_duracao_segundos:
            log.info("limite de duração atingido: %.0f s", self.recorder.recorded_seconds)
            self.notifier.auto_stopped(self.settings.limite_duracao_horas)
            self._finalize(auto=True)
            return

        # 5. Sessão esquecida em pausa (FR-010).
        if (
            self.recorder.is_paused
            and self.recorder.paused_seconds >= self.settings.limite_pausa_segundos
        ):
            log.info("limite de pausa atingido: %.0f s", self.recorder.paused_seconds)
            self.notifier.pause_limit_reached(self.settings.limite_pausa_minutos)
            self._finalize(auto=True)
            return

        # 6. Expiração da janela de confirmação de encerramento (FR-062).
        self._expire_stop_confirmation()

        self._refresh_tray()

    def _tick_transcribing(self) -> None:
        """Só vigia a transcrição. A captura já parou e nada mais é gravado."""
        # Drenar **antes** de olhar se o processo está vivo: a fila entrega por uma
        # thread alimentadora, e a mensagem de conclusão pode chegar depois da morte.
        self._drain_transcriber()
        if self._terminal_seen:
            return

        if self.transcriber is None or not self.transcriber.alive:
            agora = monotonic()
            if self._worker_dead_since is None:
                self._worker_dead_since = agora
                log.warning("processo de transcrição não está mais vivo — drenando a fila")
            elif agora - self._worker_dead_since >= WORKER_DEATH_GRACE_SECONDS:
                self._fail_transcription(
                    "o processo de transcrição terminou sem concluir "
                    "(estouro de memória ou crash de CUDA)",
                    attempts=max(1, self.session.transcribe_attempts),
                )
                return

        self._expire_stop_confirmation()
        self._refresh_tray()

    def _expire_stop_confirmation(self) -> None:
        if self._awaiting_stop_until is not None and monotonic() > self._awaiting_stop_until:
            self._awaiting_stop_until = None
            log.info("confirmação de encerramento expirou — nada foi interrompido")
            self.notifier.stop_cancelled()

    # --- ações ---------------------------------------------------------------

    def _toggle_pause(self) -> None:
        if self.recorder.is_paused:
            self._resume()
        else:
            self._pause()

    def _pause(self) -> None:
        # Sem confirmação prévia, por decisão: o custo de um pausar acidental é zero
        # (FR-062). O aviso vem depois de efetivado (FR-005).
        if self.recorder.pause():
            self.notifier.paused(self.session.recorded_seconds)
        self._refresh_tray(force=True)

    def _resume(self) -> None:
        if self.recorder.resume():
            self.notifier.resumed()
        self._refresh_tray(force=True)

    def _stop_request(self) -> None:
        """Primeiro acionamento pede confirmação; o segundo encerra (FR-062).

        Na fase de transcrição o mesmo pedido interrompe o passe definitivo. A
        confirmação continua sendo exigida: interromper ali não perde a reunião — o
        áudio está em disco e a sessão fica elegível a `retranscrever` —, mas joga fora
        os minutos de processamento já gastos.
        """
        if self.phase is ControllerPhase.ENCERRADO:
            return

        agora = monotonic()
        if self._awaiting_stop_until is not None and agora <= self._awaiting_stop_until:
            self._awaiting_stop_until = None
            if self.phase is ControllerPhase.TRANSCREVENDO:
                log.info("interrupção da transcrição confirmada pelo usuário")
                self._abort_transcription()
            else:
                log.info("encerramento confirmado pelo usuário")
                self._finalize(auto=False)
            return

        self._awaiting_stop_until = agora + STOP_CONFIRMATION_SECONDS
        self.notifier.stop_requested()
        self._refresh_tray(force=True)
        log.info(
            "encerramento pedido — aguardando confirmação por %.0f s",
            STOP_CONFIRMATION_SECONDS,
        )

    def _open_folder(self) -> None:
        try:
            os.startfile(str(self.session.root))  # noqa: S606 — abre o Explorer na pasta
        except OSError as erro:
            log.warning("não foi possível abrir %s: %s", self.session.root, erro)

    # --- verificação de sinal ------------------------------------------------

    def _check_signal(self) -> None:
        if self._signal_checked or self._signal_probe is None:
            return
        veredito = self._signal_probe()
        if veredito is None:
            return  # a janela de 5 s ainda não completou
        self._signal_checked = True

        if self._platform_probe is not None:
            self.session.platform = self._platform_probe()

        self.session.signal_warning = veredito.warning
        self.session.save()

        if veredito.warning is None:
            self.notifier.recording_started()
        else:
            # Persistido antes do toast: o aviso precisa sobreviver a ele e marcar o
            # registro como suspeito para atribuição de fala, na transcrição e no
            # Notion (FR-006, spec.md § Edge Cases).
            self.notifier.signal_problem(veredito.warning.value)

    # --- bandeja -------------------------------------------------------------

    def _tray_state(self):  # noqa: ANN202 — enum de ui.tray, importado tardiamente
        if self.phase is ControllerPhase.TRANSCREVENDO:
            return self._TrayState.TRANSCREVENDO
        if self.recorder.is_paused:
            return self._TrayState.PAUSADO
        return self._TrayState.GRAVANDO

    def _refresh_tray(self, *, force: bool = False) -> None:
        if self.tray is None:
            return
        niveis = self.recorder.levels()
        aviso = self.session.signal_warning
        status = self._TrayStatus(
            state=self._tray_state(),
            progress=self._progress,
            recorded_seconds=self.recorder.recorded_seconds,
            mic_dbfs=niveis.get(TrackSource.MIC, float("-inf")),
            system_dbfs=niveis.get(TrackSource.SYSTEM, float("-inf")),
            mic_muted=aviso in (SignalWarning.MIC_MUDO, SignalWarning.AMBOS_MUDOS),
            system_muted=aviso in (SignalWarning.SYSTEM_MUDO, SignalWarning.AMBOS_MUDOS),
            hotkeys_available=self.hotkeys.all_available if self.hotkeys else True,
            resume_hotkey=getattr(self.settings, "atalho_pausar", ""),
            awaiting_stop_confirmation=self._awaiting_stop_until is not None,
        )
        self.tray.update(status)
        if force:
            self.tray.notify_stop_confirmation()

    def _notificar_falha_de_captura(self, erro: Exception) -> None:
        nome = type(erro).__name__
        if nome == "DiskFull":
            self.notifier.disk_full()
        else:
            self.notifier.device_problem(str(erro))

    # --- encerramento --------------------------------------------------------

    def _finalize(self, *, auto: bool, failure: str | None = None) -> None:
        """Para a captura e resolve o destino da sessão. Idempotente.

        **Não encerra o laço quando há transcrição em andamento.** O controlador passa
        para a fase `TRANSCREVENDO` e continua rodando: é o que mantém a bandeja viva
        mostrando progresso, e é o que garante que o processo filho seja aguardado em
        vez de ficar órfão quando `hard_exit` chamar `os._exit`.
        """
        if self._finalized:
            return
        self._finalized = True
        self._awaiting_stop_until = None

        try:
            self.recorder.stop()
        except Exception:  # pragma: no cover
            log.exception("falha ao parar a captura")

        gravado = self.session.recorded_seconds
        minimo = self.settings.minimo_sessao_segundos

        if self.session.below_minimum(minimo):
            # FR-012: abaixo do mínimo não gera página no Notion nem consome
            # processamento. O áudio fica em disco — nada aqui apaga arquivo.
            if self.transcriber is not None:
                self.transcriber.abort()
            self.session.transition_to(SessionState.DESCARTADA)
            self.notifier.discarded(gravado, minimo)
            log.info(
                "sessão %s descartada: %.1f s < %.0f s",
                self.session.session_id,
                gravado,
                minimo,
            )
            self._shutdown()
            return

        self.session.transition_to(SessionState.TRANSCREVENDO)
        if failure:
            log.warning("sessão %s encerrada por falha: %s", self.session.session_id, failure)
        log.info(
            "sessão %s encerrada%s: %.1f s de áudio",
            self.session.session_id,
            " automaticamente" if auto else "",
            gravado,
        )

        if self.transcriber is not None and self.transcriber.alive:
            self.transcriber.finalize()
            self.phase = ControllerPhase.TRANSCREVENDO
            self._progress = (0.0, gravado)
            self.notifier.stopped_transcribing()
            self._refresh_tray(force=True)
            return

        # Sem transcritor: não prometemos "Transcrevendo…". A sessão fica em
        # `transcrevendo` — estado que protege o áudio da retenção (invariante 3) — e
        # elegível a `retranscrever`.
        self.notifier.stopped_audio_only(gravado)
        self._shutdown()

    # --- transcrição: mensagens do processo filho (T043, T046, T051) ----------

    def _worker(self):  # noqa: ANN202 — módulo transcribe.worker
        """Importa `transcribe.worker` só quando há transcritor.

        Tardio por dois motivos: aquele módulo importa `merge`, que importa este — um
        import no topo daqui fecharia o ciclo —, e quem só quer a máquina de estados não
        deve pagar por NumPy nem por `multiprocessing`.
        """
        if self._worker_mod is None:
            from . import transcribe  # noqa: F401 — garante o pacote antes do submódulo
            from .transcribe import worker as worker_mod

            self._worker_mod = worker_mod
        return self._worker_mod

    def _drain_transcriber(self) -> None:
        if self.transcriber is None:
            return
        for mensagem in self.transcriber.poll():
            try:
                self._handle_worker_message(mensagem)
            except Exception:
                # Defesa em profundidade: `apply_message` já trata a corrida conhecida
                # (transição inválida por mensagem atrasada), mas este laço é o mesmo que
                # mantém a gravação viva. Nenhuma mensagem de um processo auxiliar pode
                # derrubar uma reunião em curso — o áudio é o insubstituível.
                log.exception("mensagem de transcrição %s não pôde ser aplicada", mensagem)

    def _handle_worker_message(self, mensagem) -> None:  # noqa: ANN001
        modulo = self._worker()
        tipos = modulo.MessageKind
        kind = mensagem.kind

        if kind is tipos.STARTED:
            log.info("transcrição iniciada para a sessão %s", self.session.session_id)
            return

        if kind is tipos.PROGRESS:
            self._progress = (mensagem.done_seconds, mensagem.total_seconds)
            return

        if kind is tipos.LIVE_SKIPPED:
            # FR-020/FR-021: **não existe versão provisória** neste caso, e é exatamente
            # isso que a condicional de SC-002 declara. Nenhum toast — o usuário não
            # recebeu promessa nenhuma que tenha deixado de ser cumprida.
            log.info("passe ao vivo não vai ocorrer: %s", mensagem.reason)
            return

        # Tudo que muda estado passa por um lugar só, compartilhado com `retranscrever`.
        modulo.apply_message(
            self.session, mensagem, retention_days=self.settings.retencao_audio_dias
        )

        if kind is tipos.PROVISIONAL_READY:
            if mensagem.first and not self._provisional_seen:
                self._provisional_seen = True
                self.notifier.provisional_ready()  # FR-019
            if mensagem.total_seconds:
                self._progress = (mensagem.done_seconds, mensagem.total_seconds)
            return

        if kind is tipos.ATTEMPT_FAILED:
            log.warning(
                "tentativa %d de transcrição falhou: %s", mensagem.attempt, mensagem.reason
            )
            return

        if kind is tipos.DONE:
            self._terminal_seen = True
            log.info(
                "sessão %s transcrita: %d palavras com %s",
                self.session.session_id,
                mensagem.word_count,
                mensagem.model_label,
            )
            self._archive_or_report(mensagem.word_count, mensagem.rung_reason)
            self._end_transcription()
            return

        if kind is tipos.FAILED:
            self._terminal_seen = True
            log.error(
                "transcrição da sessão %s falhou: %s",
                self.session.session_id,
                mensagem.reason,
            )
            self.notifier.transcription_failed(max(1, self.session.transcribe_attempts))
            self._end_transcription()

    def _archive_or_report(self, word_count: int, rung_reason: str | None = None) -> None:
        """Toast de conclusão e, quando há Notion configurado, o arquivamento (T062).

        **O texto do toast depende de existir arquivador.** O contrato promete
        `Transcrição pronta. Arquivando no Notion…`, e dizer isso sem arquivador seria
        prometer o que não vai acontecer — o mesmo raciocínio de `stopped_audio_only`.
        Sem Notion configurado, o aviso diz o que de fato existe: a transcrição em disco.

        O envio roda **na thread de controle**, de propósito. A captura já terminou e não
        há frame a perder; o único custo é o ícone da bandeja ficar parado pelos poucos
        segundos das três a cinco requisições. `Archiver.archive` não levanta, então uma
        falha de rede aqui não impede o encerramento limpo da sessão (FR-029, T063).
        """
        if self.archiver is None:
            self.notifier.transcript_ready_local(word_count, rung_reason)
            return
        self.notifier.transcript_ready(rung_reason)
        self.archiver.archive(self.session)

    def _fail_transcription(self, reason: str, *, attempts: int) -> None:
        """Falha observada pelo pai, não reportada pelo filho: o processo morreu.

        Reaproveita o mesmo caminho de uma falha reportada, sintetizando a mensagem que
        o filho não conseguiu enviar. Assim a proteção do áudio de FR-055 vale igual —
        `transition_to(FALHOU)` zera `expires_at` nas duas trilhas.
        """
        if self._terminal_seen:
            return
        modulo = self._worker()
        self._handle_worker_message(
            modulo.Message(kind=modulo.MessageKind.FAILED, reason=reason, attempt=attempts)
        )

    def _end_transcription(self) -> None:
        """Aguarda o processo filho e encerra o laço."""
        self.phase = ControllerPhase.ENCERRADO
        if self.transcriber is not None:
            self.transcriber.join(WORKER_JOIN_SECONDS)
        self._shutdown()

    def _abort_transcription(self) -> None:
        """Interrompe o passe definitivo preservando tudo o que está em disco."""
        self._terminal_seen = True
        if self.transcriber is not None:
            self.transcriber.abort()
            self.transcriber.join(WORKER_JOIN_SECONDS)
        # A sessão fica em `transcrevendo`: estado que protege o áudio da retenção
        # (invariante 3) e do qual `retranscrever` continua (FR-054).
        log.info(
            "transcrição interrompida; sessão %s segue elegível a retranscrever",
            self.session.session_id,
        )
        self.notifier.transcription_aborted()
        self.phase = ControllerPhase.ENCERRADO
        self._shutdown()

    def _shutdown(self) -> None:
        """Solta bandeja e atalhos e libera o laço. Idempotente."""
        self.phase = ControllerPhase.ENCERRADO
        self._stop_event.set()
        if self.tray is not None:
            self.tray.stop()
        if self.hotkeys is not None:
            self.hotkeys.stop()
