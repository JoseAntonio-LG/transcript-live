"""Retenção: compressão em Opus e expiração do áudio (T079, T080, T081).

**A ordem das operações da compressão é o requisito, não o formato.** Escrever o `.opus`
→ **ler de volta e conferir a duração** → só então apagar o `.wav`. Sem a leitura de
verificação, um Opus corrompido apaga a única cópia do áudio de uma reunião, e ninguém
descobre até tentar ouvi-lo (D-13, contracts/transcript-format.md § Arquivos de áudio).

**Nunca Ogg/Vorbis a 16 kHz.** Medido: derruba o interpretador com estouro de pilha no
libsndfile 1.2.2 — não é exceção Python, é o processo morrendo. Só Opus, que aceita
8/12/16/24/48 kHz e tem os nossos 16 kHz na lista (D-13).

**A expiração tem dupla checagem, e a redundância é deliberada.** O invariante 3 de
data-model.md é sobre o **estado** — `gravando`, `transcrevendo` e `falhou` protegem o
áudio —, e `expires_at` é só o cache dele. Se um bug deixar a data preenchida numa sessão
em falha, a checagem de estado ainda segura o áudio; se um bug zerar a data numa sessão
transcrita, nada é apagado antes da hora. As duas condições precisam valer.

**A transcrição local sobrevive à expiração do áudio, sempre.** Nada aqui apaga
`transcript.md` nem `session.json`: é o áudio que cresce sem limite, não o texto (FR-047).
"""

from __future__ import annotations

import contextlib
import wave
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from ..config import Settings
from ..logging_setup import get_logger
from ..session import (
    AUDIO_PROTECTED_STATES,
    SessionRecord,
    SessionState,
    TrackSource,
    iter_sessions,
)

log = get_logger("retention.cleanup")

#: Bitrate **medido** do padrão do libsndfile para 16 kHz mono: 24,1 kbps ≈ 10,8 MB/h por
#: trilha, dentro da faixa de FR-044. Constante para documentação e teste — não é um knob:
#: o encoder chega aqui sozinho, e mexer nele piora (ver `compress_track`).
OPUS_BITRATE_MEASURED = 24_100

#: Tolerância na conferência de duração entre WAV e Opus, em segundos.
#: O Opus trabalha em quadros de 20 ms e o encoder acrescenta pré-enchimento; exigir
#: igualdade exata reprovaria arquivos perfeitos.
DURATION_TOLERANCE_SECONDS = 0.25

#: Estados em que o áudio é intocável, independentemente da data (invariante 3, FR-055).
PROTECTED_STATES = AUDIO_PROTECTED_STATES


class CompressionError(Exception):
    """A compressão não produziu um arquivo verificável. O WAV **não** é apagado."""


@dataclass
class RetentionReport:
    """O que a passada fez. Devolvido para o `limpar` imprimir e para o log."""

    compressed: list[str] = field(default_factory=list)
    expired: list[str] = field(default_factory=list)
    protected: list[str] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)
    bytes_freed: int = 0

    def describe(self) -> str:
        linhas = [
            "Política de retenção aplicada",
            "=" * 29,
            f"Comprimidas em Opus: {len(self.compressed)} trilha(s)",
            f"Áudio expirado e apagado: {len(self.expired)} trilha(s)",
            f"Espaço liberado: {self.bytes_freed / 1_048_576:.1f} MiB",
            f"Sessões protegidas da expiração: {len(self.protected)}",
        ]
        if self.protected:
            linhas.append(
                "  (estado em gravando/transcrevendo/falhou, ou sem expires_at — "
                "o áudio fica, FR-055)"
            )
        for detalhe in self.failures:
            linhas.append(f"FALHA: {detalhe}")
        linhas.append("")
        linhas.append("A transcrição local nunca é apagada por esta política (FR-047).")
        return "\n".join(linhas)


# --- duração ------------------------------------------------------------------


def wav_duration(path: Path) -> float | None:
    """Duração de um WAV pelo cabeçalho. `None` quando ilegível.

    Usa `wave` da stdlib, o mesmo módulo que escreveu o arquivo (D-03) — ler com a
    biblioteca que escreveu é o que garante que a conferência é sobre o arquivo e não
    sobre a interpretação de outra biblioteca.
    """
    try:
        with contextlib.closing(wave.open(str(path), "rb")) as arquivo:
            quadros = arquivo.getnframes()
            taxa = arquivo.getframerate() or 1
            return quadros / float(taxa)
    except (OSError, wave.Error) as erro:
        log.warning("WAV ilegível em %s: %s", path, erro)
        return None


def opus_duration(path: Path) -> float | None:
    """Duração de um Ogg/Opus lendo o arquivo de volta. `None` quando ilegível."""
    import soundfile

    try:
        with soundfile.SoundFile(str(path)) as arquivo:
            return len(arquivo) / float(arquivo.samplerate or 1)
    except Exception as erro:  # noqa: BLE001 — libsndfile levanta tipos variados
        log.warning("Opus ilegível em %s: %s", path, erro)
        return None


# --- compressão (T079, FR-044) -------------------------------------------------


def compress_track(wav_path: Path, opus_path: Path | None = None) -> Path:
    """Comprime um WAV em Ogg/Opus e **confere antes** de devolver o caminho.

    Não apaga nada. Quem apaga é `compress_session`, e só depois desta função ter voltado
    sem erro — a separação é o que garante a ordem de D-13.

    Raises:
        CompressionError: o arquivo não foi produzido, não é legível, ou a duração
            divergiu. Nesses casos o WAV continua sendo a única cópia, e continua lá.
    """
    import numpy as np
    import soundfile

    destino = opus_path or wav_path.with_suffix(".opus")
    esperada = wav_duration(wav_path)
    if esperada is None:
        raise CompressionError(f"{wav_path.name} não é um WAV legível — nada a comprimir")

    dados, taxa = soundfile.read(str(wav_path), dtype="float32", always_2d=False)
    if isinstance(dados, np.ndarray) and dados.ndim > 1:
        dados = dados.mean(axis=1)

    temporario = destino.with_suffix(destino.suffix + ".tmp")
    try:
        with soundfile.SoundFile(
            str(temporario),
            mode="w",
            samplerate=int(taxa),
            channels=1,
            # `OGG`/`OPUS` e **nunca** `VORBIS`: a 16 kHz o Vorbis derruba o
            # interpretador com estouro de pilha no libsndfile 1.2.2 (D-13).
            #
            # **Sem `compression_level` e sem `bitrate_mode`, e isso é medido.** O padrão
            # do libsndfile para 16 kHz mono já entrega 24,1 kbps ≈ 10,8 MB/h — dentro
            # dos 7–11 MB/h de FR-044. Os dois parâmetros só pioram: `bitrate_mode`
            # falha nesta build ("Error set bitrate mode"), e `compression_level` é
            # invertido em relação ao que o nome sugere — 0,0 dá 209 kbps (94 MB/h) e
            # 1,0 dá 6,1 kbps, inutilizável para voz. Ver validation-log.md § C-01.
            format="OGG",
            subtype="OPUS",
        ) as arquivo:
            arquivo.write(dados)
        temporario.replace(destino)
    except BaseException:
        temporario.unlink(missing_ok=True)
        raise

    # A conferência é o ponto todo desta função.
    obtida = opus_duration(destino)
    if obtida is None:
        destino.unlink(missing_ok=True)
        raise CompressionError(
            f"{destino.name} foi escrito mas não pôde ser lido de volta. O WAV está "
            "preservado — um Opus corrompido não pode apagar a única cópia do áudio (D-13)"
        )
    if abs(obtida - esperada) > DURATION_TOLERANCE_SECONDS:
        destino.unlink(missing_ok=True)
        raise CompressionError(
            f"{destino.name} tem {obtida:.2f} s contra {esperada:.2f} s do WAV — "
            f"divergência acima da tolerância de {DURATION_TOLERANCE_SECONDS} s. "
            "O WAV está preservado"
        )

    log.info(
        "%s → %s: %.1f s, %.1f MiB → %.1f MiB",
        wav_path.name,
        destino.name,
        obtida,
        wav_path.stat().st_size / 1_048_576,
        destino.stat().st_size / 1_048_576,
    )
    return destino


def compress_session(session: SessionRecord, report: RetentionReport) -> None:
    """Comprime as trilhas de uma sessão já transcrita e apaga os WAVs verificados.

    Sessão em estado protegido não é comprimida: `transcrevendo` pode ter um transcritor
    lendo o WAV neste instante, e `falhou` é candidata a `retranscrever` — em ambos, mexer
    no arquivo é arriscar o insubstituível por alguns megabytes.
    """
    if session.state in PROTECTED_STATES:
        log.debug(
            "sessão %s em %s: compressão adiada (o áudio pode estar em uso)",
            session.session_id,
            session.state.value,
        )
        return

    for source in TrackSource:
        meta = session.tracks.get(source)
        if meta is None:
            continue
        wav = session.root / meta.wav_path
        if not wav.exists():
            continue
        if meta.opus_path and (session.root / meta.opus_path).exists():
            # Já comprimida numa passada anterior que morreu antes de apagar o WAV.
            tamanho = wav.stat().st_size
            wav.unlink()
            report.bytes_freed += tamanho
            log.info("WAV pendente de %s apagado: o Opus já estava verificado", wav.name)
            continue

        try:
            opus = compress_track(wav)
        except CompressionError as erro:
            report.failures.append(f"{session.session_id}/{source.value}: {erro}")
            log.error("compressão de %s falhou: %s", wav, erro)
            continue
        except Exception as erro:  # noqa: BLE001 — libsndfile levanta tipos variados
            report.failures.append(f"{session.session_id}/{source.value}: {erro}")
            log.exception("compressão de %s falhou", wav)
            continue

        # Só agora, e nesta ordem: registrar o Opus, persistir, apagar o WAV. Se a queda
        # acontecer entre a persistência e o unlink, a passada seguinte apaga o WAV pelo
        # ramo acima em vez de comprimir duas vezes.
        meta.opus_path = opus.name
        session.save()
        tamanho = wav.stat().st_size
        wav.unlink()
        report.bytes_freed += tamanho
        report.compressed.append(f"{session.session_id}/{source.value}")


# --- expiração (T080, FR-045, FR-047, FR-055) ---------------------------------


def expire_session(session: SessionRecord, report: RetentionReport, *, now: datetime) -> None:
    """Apaga o áudio de uma sessão vencida. **Dupla checagem** — ver o cabeçalho.

    A transcrição local não é tocada em nenhum caminho: é o áudio que cresce sem limite
    (FR-047).
    """
    if session.state in PROTECTED_STATES:
        report.protected.append(f"{session.session_id} ({session.state.value})")
        return

    apagou = False
    for source in TrackSource:
        meta = session.tracks.get(source)
        if meta is None:
            continue
        if meta.expires_at is None:
            report.protected.append(f"{session.session_id}/{source.value} (sem expires_at)")
            continue
        if _aware(meta.expires_at) > _aware(now):
            continue

        for nome in (meta.opus_path, meta.wav_path):
            if not nome:
                continue
            caminho = session.root / nome
            if not caminho.exists():
                continue
            tamanho = caminho.stat().st_size
            caminho.unlink()
            report.bytes_freed += tamanho
            apagou = True
            log.info(
                "áudio expirado apagado: %s (vencido em %s)",
                caminho,
                meta.expires_at.isoformat(),
            )
        meta.opus_path = None
        report.expired.append(f"{session.session_id}/{source.value}")

    if apagou:
        session.save()


def _aware(momento: datetime) -> datetime:
    """Normaliza para comparação. Um `datetime` ingênuo vira local.

    `session.json` grava com fuso, mas uma sessão editada à mão — o que o Cenário 9 pede
    explicitamente — pode voltar sem ele, e comparar ingênuo com ciente levanta
    `TypeError`. Perder a comparação por isso apagaria a passada inteira.
    """
    return momento if momento.tzinfo is not None else momento.astimezone()


# --- passada completa (T081) ---------------------------------------------------


def apply_retention(
    settings: Settings,
    *,
    now: datetime | None = None,
    sessions_dir: Path | None = None,
) -> RetentionReport:
    """Aplica a política a todas as sessões em disco: comprime, depois expira.

    Nesta ordem, de propósito: comprimir primeiro deixa o disco menor mesmo quando nada
    venceu, e uma sessão que vence hoje é apagada de qualquer forma — comprimi-la antes
    custa alguns segundos e nenhum risco, porque a compressão só apaga o WAV depois de
    conferir o Opus.
    """
    agora = now or datetime.now().astimezone()
    relatorio = RetentionReport()

    for sessao in iter_sessions(sessions_dir):
        try:
            compress_session(sessao, relatorio)
            expire_session(sessao, relatorio, now=agora)
        except Exception as erro:  # noqa: BLE001 — uma sessão ruim não para a passada
            relatorio.failures.append(f"{sessao.session_id}: {erro}")
            log.exception("retenção falhou na sessão %s", sessao.session_id)

    log.info(
        "retenção: %d comprimida(s), %d expirada(s), %d protegida(s), %.1f MiB liberados",
        len(relatorio.compressed),
        len(relatorio.expired),
        len(relatorio.protected),
        relatorio.bytes_freed / 1_048_576,
    )
    return relatorio


__all__ = [
    "CompressionError",
    "OPUS_BITRATE_MEASURED",
    "RetentionReport",
    "SessionState",
    "apply_retention",
    "compress_session",
    "compress_track",
    "expire_session",
    "opus_duration",
    "wav_duration",
]
