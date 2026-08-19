"""Transcrição em **processo separado**, com passe provisório e passe definitivo.

## Por que processo e não thread (D-17, FR-053, SC-005)

O Whisper segura o GIL em rajadas. Na mesma thread ele faz a bomba de mensagens da
bandeja engasgar e **derruba frames de áudio** — perder áudio para exibir texto mais
cedo seria trocar o irrecuperável pelo conveniente. E um estouro de VRAM ou um crash de
CUDA no Whisper **não pode matar o gravador**: é exatamente isso que FR-053 e SC-005
exigem, e num processo separado o pior caso é o filho morrer e a gravação continuar.

**O filho nunca escreve `session.json`.** Ele escreve `transcript.md` e reporta pela
fila; quem atualiza o estado da sessão é o processo pai, que é o dono dela. Dois
escritores no mesmo JSON não corromperiam o arquivo (a escrita é atômica), mas
perderiam atualizações um do outro em silêncio, que é pior.

## Os dois passes (D-10, FR-019, SC-002)

O passe **provisório** lê os WAVs em crescimento, corta em silêncio detectado por VAD,
transcreve tudo menos o último pedaço — a política do WhisperLive — e reescreve
`transcript.md` marcado como provisório. O passe **definitivo** roda uma vez sobre os
dois arquivos completos e sobrescreve o mesmo caminho, sem a marca.

Duas passagens porque as restrições são incompatíveis numa só: a ao vivo tem de bater
tempo real, e só a final consegue timestamps monotônicos e visão global. Artefato de
emenda é **irrecuperável a posteriori** — o passe final nunca vê aquela borda.

**Contexto entre pedaços**: ~200 caracteres da cauda do pedaço anterior como
`initial_prompt`. Nunca `initial_prompt=""`, que não é equivalente a `None`.

## Duas trilhas, um orçamento de dez minutos

Uma reunião de 1 h produz **2 h de áudio** — mic e sistema. A 6,3 min por hora medidos,
o passe definitivo custaria 12,6 min e estouraria os 10 min de SC-002. O que fecha a
conta é o VAD do passe definitivo: quando um fala o outro está calado, então pular o
silêncio de cada trilha traz o total de volta para perto da duração da reunião. Não é
otimização — é o que torna o prazo alcançável, e T089 mede.
"""

from __future__ import annotations

import gc
import multiprocessing
import queue
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable

from ..logging_setup import get_logger
from ..session import (
    SAMPLE_RATE,
    TRANSCRIPT_MD,
    SessionRecord,
    SessionState,
    TrackSource,
    TranscriptionKind,
    TranscriptionMeta,
)
from . import engine, render
from .merge import Segment, count_corrections, merge_tracks
from .vad_chunker import chunk_audio

log = get_logger("transcribe.worker")

#: Áudio novo mínimo para valer uma rodada do passe ao vivo. Abaixo disto não há como
#: formar dois pedaços, e sem dois pedaços não há o que comitar.
LIVE_MIN_WINDOW_SECONDS = 30.0

#: Janela acumulada acima da qual o último pedaço também é comitado. Sem este teto, uma
#: fala que nunca dá brecha de silêncio deixaria a latência crescer sem limite.
LIVE_FORCE_COMMIT_SECONDS = 75.0

#: Silêncio acumulado acima disto faz o cursor avançar, para não reprocessar os mesmos
#: minutos de nada a cada rodada.
LIVE_SILENCE_SKIP_SECONDS = 60.0

#: Margem preservada ao pular silêncio: uma fala pode estar começando na borda.
LIVE_SILENCE_KEEP_SECONDS = 2.0

#: Intervalo entre rodadas do passe ao vivo.
LIVE_POLL_SECONDS = 2.0

#: Cauda de contexto entre pedaços (D-10).
TAIL_CHARS = 200

#: Passo mínimo de áudio entre duas mensagens de progresso.
PROGRESS_STEP_SECONDS = 15.0

#: Nome do processo filho. Vira também o nome do arquivo de log dele.
WORKER_PROCESS_NAME = "transcritor"


class MessageKind(str, Enum):
    """O que o filho reporta. O pai traduz isto em estado, toast e tooltip."""

    STARTED = "started"
    PROGRESS = "progress"
    PROVISIONAL_READY = "provisional_ready"
    #: Passe ao vivo não vai acontecer: sem recursos (FR-020) ou desligado (FR-021).
    LIVE_SKIPPED = "live_skipped"
    ATTEMPT_FAILED = "attempt_failed"
    DONE = "done"
    FAILED = "failed"


class WorkerCommand(str, Enum):
    FINALIZE = "finalize"
    ABORT = "abort"


@dataclass(frozen=True)
class Message:
    """Mensagem do filho para o pai. Um tipo só, porque tudo aqui passa por `pickle`."""

    kind: MessageKind
    done_seconds: float = 0.0
    total_seconds: float = 0.0
    word_count: int = 0
    model_label: str = ""
    reason: str = ""
    attempt: int = 0
    #: Primeira ocorrência deste tipo. O pai usa para avisar o usuário **uma** vez: um
    #: toast por rodada de 20 s seria o alerta chamativo que o usuário pediu para não ter.
    first: bool = False
    #: Por que este degrau, em linguagem comum. Nulo quando foi o principal (FR-066).
    #: Vem daqui e não de uma segunda leitura do log porque é o filho que decide o
    #: degrau, e o pai é quem avisa o usuário.
    rung_reason: str | None = None
    #: Substituições de vocabulário aplicadas ao texto (FR-080d).
    corrections_applied: int = 0


@dataclass(frozen=True)
class WorkerConfig:
    """O que o filho precisa saber — e **só** isso.

    Não recebe `Settings`: aquele objeto carrega o token do Notion, e o filho não tem
    nada a fazer com ele. Manter o segredo fora de um segundo processo é gratuito aqui
    e é a fronteira que FR-051 pede.

    Os nomes de campo repetem os de `Settings` de propósito, para que
    `engine.build_ladder()` aceite os dois sem adaptador.
    """

    session_root: str
    modelo_principal: str
    modelo_degradado: str
    reserva_vram_mib: int
    transcricao_ao_vivo: bool
    retentativas_transcricao: int
    glossary_path: str | None = None
    #: Lista de correções e estado do vocabulário. `None` usa os caminhos padrão de
    #: `config/`; os campos existem para os testes e para instalações fora do padrão,
    #: pelo mesmo motivo de `glossary_path`.
    corrections_path: str | None = None
    state_path: str | None = None
    #: Destino alternativo da transcrição (FR-069a). `None` escreve no `transcript.md` da
    #: sessão, que é o comportamento de sempre. Com destino alternativo, nada da sessão é
    #: tocado — nem o arquivo, nem `session.json`, nem o Notion.
    output_path: str | None = None
    #: Falso transcreve **ignorando** glossário e lista de correções (FR-069b). Existe
    #: para que medir o efeito do vocabulário nunca exija esvaziar os arquivos do usuário
    #: à mão — operação destrutiva que se erra uma vez e custa o vocabulário inteiro.
    use_vocabulary: bool = True

    @classmethod
    def from_settings(
        cls,
        settings: Any,
        session: SessionRecord,
        *,
        output_path: str | Path | None = None,
        use_vocabulary: bool = True,
    ) -> WorkerConfig:
        caminho = getattr(settings, "glossary_path", None)
        correcoes = getattr(settings, "corrections_path", None)
        estado = getattr(settings, "vocabulary_state_path", None)
        return cls(
            session_root=str(session.root),
            modelo_principal=settings.modelo_principal,
            modelo_degradado=settings.modelo_degradado,
            reserva_vram_mib=int(settings.reserva_vram_mib),
            transcricao_ao_vivo=bool(settings.transcricao_ao_vivo),
            retentativas_transcricao=int(settings.retentativas_transcricao),
            glossary_path=str(caminho) if caminho else None,
            corrections_path=str(correcoes) if correcoes else None,
            state_path=str(estado) if estado else None,
            output_path=str(output_path) if output_path else None,
            use_vocabulary=bool(use_vocabulary),
        )


# --- Efeito das mensagens no estado da sessão ---------------------------------


def apply_message(
    session: SessionRecord, mensagem: Message, *, retention_days: int | None = None
) -> None:
    """Aplica em `session` o que a mensagem implica. **Só no processo pai.**

    Único lugar onde a contabilidade de estado da transcrição vive: o controlador da
    bandeja e o caminho de `retranscrever` chamam esta mesma função, então as regras de
    `transcribe_attempts`, de `expires_at` e da transição para `transcrita`/`falhou` não
    existem em duas versões que podem divergir.

    O processo filho **nunca** chama isto — ele não escreve `session.json`.
    """
    kind = mensagem.kind

    if kind is MessageKind.PROVISIONAL_READY:
        _set_transcription(session, mensagem, TranscriptionKind.PROVISORIA)
        return

    if kind is MessageKind.ATTEMPT_FAILED:
        _count_attempt(session, mensagem.attempt)
        return

    if kind is MessageKind.DONE:
        _count_attempt(session, mensagem.attempt)
        _set_transcription(session, mensagem, TranscriptionKind.DEFINITIVA)
        # A expiração do áudio é definida **aqui**, ao concluir a transcrição: o gate de
        # FR-055 é a transcrição, não o arquivamento.
        _transition(session, SessionState.TRANSCRITA, retention_days=retention_days)
        return

    if kind is MessageKind.FAILED:
        _count_attempt(session, mensagem.attempt)
        if session.state is not SessionState.FALHOU:
            # `transition_to(FALHOU)` zera `expires_at` nas duas trilhas: FR-054 permite
            # retranscrever a partir do áudio, e o invariante 3 proíbe expirar sessão em
            # falha (FR-052, FR-055).
            _transition(
                session,
                SessionState.FALHOU,
                failure_reason=mensagem.reason or "transcrição falhou",
            )


def _transition(session: SessionRecord, novo: SessionState, **kwargs: Any) -> None:
    """Transiciona **se a máquina permitir**, registrando quando não permitir.

    Estas mensagens chegam de **outro processo**, de forma assíncrona, e há corrida
    real: uma sessão abaixo do mínimo é abortada e vai para `descartada` no mesmo
    instante em que o filho pode estar terminando o passe definitivo. Deixar a
    `InvalidTransition` subir daqui derrubaria o laço de controle — ou seja, uma
    mensagem atrasada de um processo auxiliar mataria uma gravação. A máquina de estados
    continua rejeitando a transição; o que muda é quem paga por isso.
    """
    if not session.can_transition_to(novo):
        log.warning(
            "mensagem de transcrição pede %s → %s, que a máquina não permite; ignorada",
            session.state.value,
            novo.value,
        )
        return
    session.transition_to(novo, **kwargs)


def _count_attempt(session: SessionRecord, attempt: int) -> None:
    """`transcribe_attempts` conta **todas** as tentativas, inclusive a bem-sucedida.

    `max` em vez de incremento: a mensagem já traz o número da tentativa, e somar por
    conta própria duplicaria a contagem se a mesma mensagem fosse processada duas vezes.
    """
    novo = max(session.transcribe_attempts, int(attempt or 0))
    if novo != session.transcribe_attempts:
        session.transcribe_attempts = novo
        session.save()


def _set_transcription(
    session: SessionRecord, mensagem: Message, kind: TranscriptionKind
) -> None:
    session.transcription = TranscriptionMeta(
        kind=kind,
        md_path=TRANSCRIPT_MD,
        word_count=int(mensagem.word_count or 0),
        model=mensagem.model_label or "",
        rung_reason=mensagem.rung_reason,
        corrections_applied=int(mensagem.corrections_applied or 0),
    )
    session.save()


# --- Áudio da sessão ----------------------------------------------------------


def resolve_audio_path(session: SessionRecord, source: TrackSource) -> Path | None:
    """Caminho do áudio da trilha: WAV se existir, senão o Opus já comprimido.

    A ordem importa para `retranscrever`: uma sessão cujo áudio já passou pela
    compressão só tem `.opus`, e FR-054 promete reaproveitar **WAV ou Opus** sem
    regravar a reunião. O PyAV embutido no faster-whisper decodifica os dois, sem
    ffmpeg no sistema (D-13).
    """
    wav = session.wav_path(source)
    if wav.exists() and engine.wav_frame_count(wav) > 0:
        return wav
    meta = session.tracks.get(source)
    if meta and meta.opus_path:
        opus = session.root / meta.opus_path
        if opus.exists():
            return opus
    return None


# --- Passe ao vivo (T044) -----------------------------------------------------


@dataclass
class _TrackCursor:
    """Onde a leitura desta trilha parou, e o que já foi comitado dela."""

    frames: int = 0
    segments: list[Segment] = field(default_factory=list)
    tail: str = ""


class LivePass:
    """Passe provisório: lê os WAVs em crescimento e comita tudo menos a cauda.

    Reabre o WAV a cada rodada porque `wave.writeframes()` reescreve os tamanhos
    declarados a cada chamada (D-03) — um handle mantido aberto congelaria `nframes` no
    valor do momento da abertura, e nunca veria o áudio novo.
    """

    def __init__(
        self,
        *,
        session_root: Path,
        model: Any,
        model_label: str,
        hotwords: str | None,
        emit: Callable[[Message], None],
        rung_reason: str | None = None,
        corrections: Any | None = None,
    ) -> None:
        self.session_root = Path(session_root)
        self.model = model
        self.model_label = model_label
        self.hotwords = hotwords
        self.rung_reason = rung_reason
        self.corrections = corrections
        self._emit = emit
        self._cursores = {source: _TrackCursor() for source in TrackSource}
        self._session = SessionRecord.load(self.session_root)
        self._escreveu = False

    # --- estado da sessão ----------------------------------------------------

    def _reload_session(self) -> SessionRecord:
        """Relê `session.json` para ver pausas e carimbos novos.

        Falha de leitura mantém o instantâneo anterior: o pai reescreve esse arquivo
        com frequência, e desistir da rodada por causa de uma leitura infeliz seria
        trocar informação por nada.
        """
        try:
            self._session = SessionRecord.load(self.session_root)
        except (OSError, ValueError, KeyError) as erro:
            log.debug("session.json ilegível nesta rodada (%s) — usando o anterior", erro)
        return self._session

    # --- uma rodada ----------------------------------------------------------

    def round(self, *, final: bool = False) -> bool:
        """Processa o áudio novo das duas trilhas. Devolve se comitou algo."""
        sessao = self._reload_session()
        comitou = False
        for source in TrackSource:
            if self._process_track(sessao, source, final=final):
                comitou = True
        if comitou:
            self._write(sessao)
        return comitou

    def _process_track(self, sessao: SessionRecord, source: TrackSource, *, final: bool) -> bool:
        cursor = self._cursores[source]
        wav = sessao.wav_path(source)
        total = engine.wav_frame_count(wav)
        disponivel = total - cursor.frames
        if disponivel <= 0:
            return False

        janela_segundos = disponivel / SAMPLE_RATE
        if not final and janela_segundos < LIVE_MIN_WINDOW_SECONDS:
            return False

        audio = engine.read_wav_mono(wav, start_frame=cursor.frames)
        if audio.size == 0:
            return False

        pedacos = chunk_audio(audio)
        if not pedacos:
            # Só silêncio na janela. Avançar o cursor evita reprocessar os mesmos
            # minutos de nada a cada rodada; a margem preservada cobre uma fala que
            # esteja justamente começando na borda.
            if janela_segundos >= LIVE_SILENCE_SKIP_SECONDS:
                avanco = int((janela_segundos - LIVE_SILENCE_KEEP_SECONDS) * SAMPLE_RATE)
                cursor.frames += max(0, avanco)
                log.debug("trilha %s: %.0f s de silêncio pulados", source.value, janela_segundos)
            return False

        comitaveis = pedacos if final else pedacos[:-1]
        if not comitaveis and janela_segundos >= LIVE_FORCE_COMMIT_SECONDS:
            # Um pedaço só, e a janela já cresceu demais: comita mesmo a cauda. O passe
            # definitivo vai reescrever tudo de qualquer forma.
            comitaveis = pedacos
        if not comitaveis:
            return False

        base = cursor.frames / SAMPLE_RATE
        for pedaco in comitaveis:
            # `excerpt` apara o silêncio em volta da fala e devolve o instante em que o
            # recorte começa. As duas coisas juntas porque separá-las é como um recorte e
            # um offset deixam de corresponder — medido em 13 s de deslocamento.
            trecho, inicio_no_recorte = pedaco.excerpt(audio)
            if trecho.size == 0:
                continue
            resultado = engine.transcribe(
                self.model,
                trecho,
                hotwords=self.hotwords,
                # `or None`: string vazia **não** é equivalente a None aqui (D-10).
                initial_prompt=cursor.tail or None,
                time_offset=base + inicio_no_recorte,
            )
            cursor.segments.extend(resultado.segments)
            cauda = resultado.tail(TAIL_CHARS)
            if cauda:
                cursor.tail = cauda

        cursor.frames += int(round(comitaveis[-1].end * SAMPLE_RATE))
        return True

    # --- escrita -------------------------------------------------------------

    def _write(self, sessao: SessionRecord) -> None:
        linha = merge_tracks(
            mic=self._cursores[TrackSource.MIC].segments,
            system=self._cursores[TrackSource.SYSTEM].segments,
            offsets=sessao.offsets(),
            pauses=sessao.pauses,
            corrections=self.corrections,
        )
        corrigidas = count_corrections(linha)
        texto = render.render_transcript(
            sessao,
            linha,
            kind=TranscriptionKind.PROVISORIA,
            model_label=self.model_label,
            rung_reason=self.rung_reason,
            corrections=corrigidas,
        )
        render.write_transcript(sessao.transcript_path, texto)
        primeira = not self._escreveu
        self._escreveu = True
        self._emit(
            Message(
                kind=MessageKind.PROVISIONAL_READY,
                word_count=render.count_words(linha),
                model_label=self.model_label,
                done_seconds=max(
                    (c.frames / SAMPLE_RATE for c in self._cursores.values()), default=0.0
                ),
                total_seconds=sessao.recorded_seconds,
                first=primeira,
                rung_reason=self.rung_reason,
                corrections_applied=corrigidas,
            )
        )


# --- Passe definitivo (T045) --------------------------------------------------


def run_definitive(
    session: SessionRecord,
    *,
    model: Any,
    model_label: str,
    hotwords: str | None,
    emit: Callable[[Message], None] | None = None,
    rung_reason: str | None = None,
    output_path: Path | str | None = None,
    corrections: Any | None = None,
) -> tuple[int, list[Any]]:
    """Passe único sobre os dois arquivos completos. Devolve `(palavras, linha do tempo)`.

    `vad_filter=True` não é detalhe de qualidade: ver o cabeçalho do módulo sobre o
    orçamento de dez minutos com duas trilhas.

    `output_path` desvia a escrita para outro arquivo (FR-069a). É o caminho de código
    **mesmo**, e não uma cópia dele: o que muda é o destino, para que a comparação entre
    configurações meça a transcrição de verdade e não uma variante dela.
    """
    por_trilha: dict[TrackSource, list[Segment]] = {source: [] for source in TrackSource}
    caminhos = {source: resolve_audio_path(session, source) for source in TrackSource}

    # Total para a barra de progresso. Do WAV sai do cabeçalho, de graça; do Opus
    # exigiria decodificar o arquivo inteiro só para medir, então vale a duração
    # gravada da sessão como estimativa.
    duracoes = {
        source: (
            0.0
            if caminho is None
            else engine.wav_seconds(caminho)
            if caminho.suffix == ".wav"
            else session.recorded_seconds
        )
        for source, caminho in caminhos.items()
    }
    total = sum(duracoes.values())
    acumulado = 0.0
    ultimo_reporte = {"s": -PROGRESS_STEP_SECONDS}

    for source in TrackSource:
        caminho = caminhos[source]
        if caminho is None:
            log.warning("trilha %s sem áudio em disco — seguindo sem ela", source.value)
            continue

        base = acumulado

        def progresso(trecho: Segment, _base: float = base) -> None:
            if emit is None or total <= 0:
                return
            posicao = _base + trecho.end
            # Uma mensagem por trecho inundaria a fila: uma reunião de 1 h tem centenas
            # de trechos, e o tooltip que consome isso atualiza a 2–4 Hz. Reportar de
            # PROGRESS_STEP em PROGRESS_STEP dá a mesma informação.
            if posicao - ultimo_reporte["s"] < PROGRESS_STEP_SECONDS:
                return
            ultimo_reporte["s"] = posicao
            emit(
                Message(
                    kind=MessageKind.PROGRESS,
                    done_seconds=posicao,
                    total_seconds=total,
                    model_label=model_label,
                )
            )

        resultado = engine.transcribe(
            model,
            caminho,
            hotwords=hotwords,
            vad_filter=True,
            on_segment=progresso,
        )
        por_trilha[source] = resultado.segments
        acumulado += resultado.duration or duracoes[source]

    linha = merge_tracks(
        mic=por_trilha[TrackSource.MIC],
        system=por_trilha[TrackSource.SYSTEM],
        offsets=session.offsets(),
        pauses=session.pauses,
        corrections=corrections,
    )
    texto = render.render_transcript(
        session,
        linha,
        kind=TranscriptionKind.DEFINITIVA,
        model_label=model_label,
        rung_reason=rung_reason,
        corrections=count_corrections(linha),
    )
    destino = Path(output_path) if output_path else session.transcript_path
    render.write_transcript(destino, texto)
    return render.count_words(linha), linha


# --- Orquestração dentro do processo -------------------------------------------


def _is_memory_failure(erro: BaseException) -> bool:
    """A falha é de memória de GPU? Se for, a retentativa desce um degrau (T046, T041).

    Casada por texto porque é o que existe: o `ctranslate2` sobe `RuntimeError` com a
    mensagem do CUDA, sem tipo próprio para distinguir alocação de qualquer outra coisa.
    """
    texto = str(erro).lower()
    return any(
        marca in texto
        for marca in ("out of memory", "alloc", "cuda", "cublas", "cudnn", "oom")
    )


def _load_hotwords(config: WorkerConfig, *, live: bool) -> str | None:
    """Glossário no orçamento do passe (D-08).

    O orçamento reduzido vale **enquanto o passe ao vivo estiver ativo**, porque lá
    `hotwords` divide a região de prompt com o contexto de cauda e cada um é truncado
    sozinho e em silêncio.
    """
    from ..config import load_glossary

    if not config.use_vocabulary:
        log.info("vocabulário desligado nesta execução (FR-069b): sem hotwords")
        return None

    caminho = Path(config.glossary_path) if config.glossary_path else None
    glossario = load_glossary(caminho, live_pass_active=live)
    return glossario.hotwords()


def _load_corrections(config: WorkerConfig) -> Any | None:
    """Lista de correções em vigor, ou `None` quando não há vocabulário a aplicar.

    Lida **uma vez por passe**, e é isso que torna seguro colher enquanto uma transcrição
    roda: o efeito máximo de uma colheita concorrente é o passe em curso usar o vocabulário
    de antes dela. Nenhum arquivo é lido duas vezes no meio do trabalho, então não existe
    o caso de metade da transcrição sair com um vocabulário e a outra metade com outro.
    """
    if not config.use_vocabulary:
        log.info("vocabulário desligado nesta execução (FR-069b): sem correções")
        return None

    from ..config import load_corrections

    lista = load_corrections(
        Path(config.corrections_path) if config.corrections_path else None,
        state_path=Path(config.state_path) if config.state_path else None,
    )
    if not lista.active:
        return None
    return lista


def _free_vram() -> None:
    """Coleta o que ficou sem referência, devolvendo a VRAM do modelo anterior.

    Quem chama **precisa** soltar a referência antes (`modelo = None`), e isso não é
    detalhe de estilo: uma função que recebesse o modelo por parâmetro apagaria apenas o
    seu próprio nome local, e o objeto continuaria vivo pela variável de quem chamou. O
    efeito seria carregar o modelo do degrau de baixo **antes** de liberar o de cima —
    os dois na VRAM ao mesmo tempo, que é precisamente o estouro que a escada existe
    para evitar (D-11).
    """
    gc.collect()


def transcribe_session(
    config: WorkerConfig,
    *,
    emit: Callable[[Message], None],
    should_abort: Callable[[], bool] = lambda: False,
    wait_for_finalize: Callable[[], bool] | None = None,
) -> bool:
    """O trabalho inteiro: passe ao vivo (se cabível), passe definitivo, retentativas.

    Roda **no processo filho** durante uma gravação, e **em processo único** quando
    chamada por `retranscrever` — ali não existe gravador para proteger, e a separação
    de processos de D-17 deixaria de ter propósito (FR-054).

    Args:
        emit: publica uma `Message`. No filho, escreve na fila; no caminho de
            `retranscrever`, imprime progresso.
        should_abort: consultada entre etapas.
        wait_for_finalize: bloqueia até a gravação terminar, devolvendo falso se o
            pedido foi de abortar. `None` significa que o áudio já está completo — é o
            caso de `retranscrever`.

    Returns:
        Verdadeiro se o passe definitivo concluiu.
    """
    raiz = Path(config.session_root)
    session = SessionRecord.load(raiz)
    emit(Message(kind=MessageKind.STARTED))

    # --- passe ao vivo ---------------------------------------------------------
    live: LivePass | None = None
    if wait_for_finalize is not None:
        if not config.transcricao_ao_vivo:
            # FR-021: desligada, **não existe versão provisória**. É exatamente isso que
            # a condicional de SC-002 declara — só a definitiva vale, em ≤10 min (T048).
            emit(
                Message(
                    kind=MessageKind.LIVE_SKIPPED,
                    reason="transcricao_ao_vivo está desligada (FR-021)",
                )
            )
        else:
            # `start_at` deixa o degrau principal reservado ao passe definitivo (R-02,
            # FR-071). A escada em si não muda — só o degrau em que ela começa.
            decisao = engine.decide(config, live=True, start_at=engine.LIVE_START_RUNG)
            if decisao.postponed:
                # FR-020: sem folga de VRAM, o processamento vai para depois da reunião.
                emit(Message(kind=MessageKind.LIVE_SKIPPED, reason=decisao.reason))
            else:
                try:
                    # Nome próprio, e não o `modelo` do laço definitivo: eram a mesma
                    # variável, e a do passe ao vivo sobrevivia à liberação por isso
                    # (R-01). Reaproveitar o nome fazia o vazamento parecer impossível
                    # de olhar o bloco de encerramento sozinho.
                    modelo_ao_vivo = engine.load_model(decisao.rung)
                    live = LivePass(
                        session_root=raiz,
                        model=modelo_ao_vivo,
                        model_label=decisao.rung.label,
                        hotwords=_load_hotwords(config, live=True),
                        emit=emit,
                        rung_reason=decisao.plain_reason(),
                        corrections=_load_corrections(config),
                    )
                except Exception as erro:
                    log.exception("passe ao vivo não pôde começar")
                    # Mesmo cuidado de FR-063 no caminho de falha: se o modelo subiu e o
                    # `LivePass` não, a referência local seguraria a VRAM sem que exista
                    # passe ao vivo nenhum para encerrar mais adiante.
                    modelo_ao_vivo = None
                    _free_vram()
                    emit(
                        Message(
                            kind=MessageKind.LIVE_SKIPPED,
                            reason=f"falha ao carregar o modelo do passe ao vivo: {erro}",
                        )
                    )

        # Laço do passe ao vivo até a gravação encerrar. Sem passe ao vivo, apenas
        # espera — o processo fica de pé para não pagar a subida do modelo depois.
        while True:
            if should_abort():
                log.info("passe ao vivo interrompido a pedido")
                return False
            if wait_for_finalize():
                break
            if live is not None:
                try:
                    live.round()
                except Exception:
                    # Uma rodada que falha não pode derrubar o passe definitivo, que é
                    # o que o usuário realmente recebe.
                    log.exception("rodada do passe ao vivo falhou — seguindo")

        if live is not None:
            # O modelo do passe ao vivo sai da VRAM antes de o definitivo entrar, e
            # **antes** de a escada medir a placa (FR-063, FR-064).
            #
            # São **três** referências ao mesmo objeto, não duas: a do `LivePass`, a do
            # próprio `live`, e a variável local que recebeu o `load_model`. Soltar as
            # duas primeiras não libera nada — foi o que aconteceu na sessão de 18/08,
            # onde a escada do passe definitivo mediu 1503 MiB com o modelo ao vivo
            # ainda residente e escolheu o degrau reduzido numa placa que tinha folga
            # para o principal (R-01). `_free_vram` não pode fazer isso por nós: ela só
            # apagaria o próprio nome local dela.
            live.model = None
            live = None
            modelo_ao_vivo = None
            _free_vram()

    if should_abort():
        return False

    # --- passe definitivo, com retentativas (T046) -----------------------------
    tentativas = max(1, int(config.retentativas_transcricao))
    degrau_inicial = 0
    hotwords = _load_hotwords(config, live=False)
    # Uma leitura para todas as tentativas: uma retentativa não deve mudar de vocabulário
    # no meio do caminho, e o arquivo pode ter sido colhido entre uma e outra.
    correcoes = _load_corrections(config)

    for tentativa in range(1, tentativas + 1):
        if should_abort():
            return False

        decisao = engine.decide(config, live=False, start_at=degrau_inicial)
        if decisao.postponed:
            emit(
                Message(
                    kind=MessageKind.FAILED,
                    attempt=tentativa,
                    reason=f"nenhum degrau de transcrição viável: {decisao.reason}",
                )
            )
            return False

        modelo = None
        motivo_do_degrau = decisao.plain_reason()
        try:
            session = SessionRecord.load(raiz)
            modelo = engine.load_model(decisao.rung)
            palavras, linha = run_definitive(
                session,
                model=modelo,
                model_label=decisao.rung.label,
                hotwords=hotwords,
                emit=emit,
                rung_reason=motivo_do_degrau,
                output_path=config.output_path,
                corrections=correcoes,
            )
            emit(
                Message(
                    kind=MessageKind.DONE,
                    word_count=palavras,
                    model_label=decisao.rung.label,
                    attempt=tentativa,
                    total_seconds=session.recorded_seconds,
                    rung_reason=motivo_do_degrau,
                    corrections_applied=count_corrections(linha),
                )
            )
            return True
        except Exception as erro:
            log.exception("tentativa %d/%d do passe definitivo falhou", tentativa, tentativas)
            emit(
                Message(
                    kind=MessageKind.ATTEMPT_FAILED,
                    attempt=tentativa,
                    reason=str(erro),
                )
            )
            if _is_memory_failure(erro):
                degrau_inicial = min(degrau_inicial + 1, len(engine.build_ladder(config)) - 1)
                log.warning(
                    "falha de memória: próxima tentativa começa no degrau %d", degrau_inicial
                )
        finally:
            # A referência é solta **aqui**, não dentro de `_free_vram` — ver a docstring
            # dela. Sem isto, a tentativa seguinte carregaria o modelo do degrau de baixo
            # com o de cima ainda ocupando VRAM.
            modelo = None
            _free_vram()

    emit(
        Message(
            kind=MessageKind.FAILED,
            attempt=tentativas,
            reason=f"transcrição falhou após {tentativas} tentativa(s)",
        )
    )
    return False


# --- Processo filho -----------------------------------------------------------


def _worker_main(config: WorkerConfig, comandos: Any, saida: Any) -> None:
    """Ponto de entrada do processo separado. Precisa ser função de módulo (`spawn`).

    O log é reinicializado aqui porque este é outro processo — e ele vai para
    **arquivo próprio**, já que dois `RotatingFileHandler` no mesmo arquivo quebram a
    rotação no Windows (ver `logging_setup.default_log_path`).
    """
    from ..logging_setup import install_excepthook, setup_logging

    caminho_log = setup_logging()
    install_excepthook()
    log.info("processo de transcrição iniciado; log em %s", caminho_log)

    abortar = {"valor": False}
    finalizar = {"valor": False}

    def _drenar_comandos() -> None:
        while True:
            try:
                comando = comandos.get_nowait()
            except queue.Empty:
                return
            except (OSError, EOFError):  # pragma: no cover — pai encerrou
                abortar["valor"] = True
                return
            if comando is WorkerCommand.ABORT or comando == WorkerCommand.ABORT.value:
                abortar["valor"] = True
            elif comando is WorkerCommand.FINALIZE or comando == WorkerCommand.FINALIZE.value:
                finalizar["valor"] = True

    def should_abort() -> bool:
        _drenar_comandos()
        return abortar["valor"]

    def wait_for_finalize() -> bool:
        _drenar_comandos()
        if finalizar["valor"] or abortar["valor"]:
            return True
        time.sleep(LIVE_POLL_SECONDS)
        return False

    def emit(mensagem: Message) -> None:
        try:
            saida.put(mensagem)
        except Exception:  # pragma: no cover — fila fechada pelo pai
            log.warning("não foi possível reportar %s ao processo principal", mensagem.kind)

    try:
        transcribe_session(
            config,
            emit=emit,
            should_abort=should_abort,
            wait_for_finalize=wait_for_finalize,
        )
    except Exception as erro:  # pragma: no cover — rede de segurança do processo
        log.exception("processo de transcrição terminou por exceção")
        emit(Message(kind=MessageKind.FAILED, reason=str(erro)))
    finally:
        log.info("processo de transcrição encerrado")


class TranscriptionWorker:
    """Fachada do processo filho, usada pelo controlador na thread principal.

    Todos os métodos são não bloqueantes menos `join()`. É o que permite ao controlador
    consultar progresso no mesmo tique de 4 Hz que já atualiza o tooltip, sem nunca
    parar para esperar a transcrição.
    """

    def __init__(self, session: SessionRecord, settings: Any) -> None:
        self.config = WorkerConfig.from_settings(settings, session)
        self._ctx = multiprocessing.get_context("spawn")
        self._comandos: Any = None
        self._saida: Any = None
        self._processo: Any = None

    def start(self) -> bool:
        """Sobe o processo. Falso quando não foi possível — a gravação continua."""
        try:
            self._comandos = self._ctx.Queue()
            self._saida = self._ctx.Queue()
            self._processo = self._ctx.Process(
                target=_worker_main,
                args=(self.config, self._comandos, self._saida),
                name=WORKER_PROCESS_NAME,
                daemon=False,  # precisa sobreviver ao fim do laço de controle
            )
            self._processo.start()
            log.info("processo de transcrição iniciado (pid %s)", self._processo.pid)
            return True
        except Exception:
            log.exception("não foi possível iniciar o processo de transcrição")
            self._processo = None
            return False

    @property
    def alive(self) -> bool:
        return bool(self._processo is not None and self._processo.is_alive())

    def finalize(self) -> None:
        """Avisa que a gravação acabou: hora do passe definitivo."""
        self._send(WorkerCommand.FINALIZE)

    def abort(self) -> None:
        self._send(WorkerCommand.ABORT)

    def _send(self, comando: WorkerCommand) -> None:
        if self._comandos is None:
            return
        try:
            self._comandos.put(comando)
        except Exception:  # pragma: no cover
            log.warning("não foi possível enviar %s ao processo de transcrição", comando.value)

    def poll(self) -> list[Message]:
        """Mensagens acumuladas, sem bloquear."""
        if self._saida is None:
            return []
        mensagens: list[Message] = []
        while True:
            try:
                mensagens.append(self._saida.get_nowait())
            except queue.Empty:
                return mensagens
            except (OSError, EOFError):  # pragma: no cover — filho morreu
                return mensagens

    def join(self, timeout: float = 30.0) -> None:
        """Espera o filho terminar, matando-o se ele não terminar sozinho.

        Não é opcional: `hard_exit` usa `os._exit`, que não espera filho nenhum. Um
        transcritor órfão continuaria escrevendo num diretório de sessão que ninguém mais
        vigia, e no encerramento seguinte a sessão apareceria em estado inconsistente.
        """
        if self._processo is None:
            return
        self._processo.join(timeout)
        if self._processo.is_alive():
            log.warning("processo de transcrição não encerrou em %.0f s — terminando", timeout)
            self._processo.terminate()
            self._processo.join(5.0)
