"""Markdown da transcrição, conforme contracts/transcript-format.md (T042).

Existe separado de `merge.py` para que a mescla continue pura e testável, como a
constituição exige: aqui há formatação e escrita em disco, lá não há nem uma nem outra.

Este arquivo é a **fonte da verdade** (FR-022). O Notion é espelho; se divergirem, o
local vence. Daí três cuidados que parecem detalhe e não são:

- **UTF-8 sem BOM.** Um BOM viraria `ï»¿` no cabeçalho ao ser lido por qualquer coisa
  que não espere por ele, e a acentuação é requisito, não preferência.
- **Escrita atômica.** O passe ao vivo reescreve este arquivo a cada rodada; sem
  `.tmp` + `os.replace`, o usuário que abrisse o arquivo no instante errado leria um
  texto cortado no meio de uma frase.
- **Fim de linha `\\n`.** No Windows o default de texto é `\\r\\n`; o arquivo vai para
  o Notion e para ferramentas de análise de texto, onde CRLF só polui o diff.

Os dois avisos de cabeçalho existem por razões diferentes e ambas de honestidade:
`⚠️ PROVISÓRIA` diz que este texto **vai mudar** (FR-019), e `⚠️ ATRIBUIÇÃO SUSPEITA`
diz que a divisão entre `Eu` e `Outros` pode estar errada porque uma das fontes estava
muda na verificação inicial (FR-006). Sem o segundo, uma reunião gravada com o
microfone desligado produziria uma transcrição inteira atribuída a "Outros" com
aparência perfeitamente confiável.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Iterable, Mapping, Sequence

from ..logging_setup import get_logger
from ..session import (
    SessionRecord,
    SignalWarning,
    TrackSource,
    TranscriptionKind,
)
from .merge import MergedSegment, PauseMark, TimelineEntry

log = get_logger("transcribe.render")

#: Rótulos legíveis das trilhas. A diferença em relação aos valores de enum de
#: `session.json` (`mic`/`system`) é deliberada: um é para humano, o outro para
#: máquina (contracts/transcript-format.md § Regras de formato).
TRACK_LABEL: dict[TrackSource, str] = {
    TrackSource.MIC: "mic",
    TrackSource.SYSTEM: "sistema",
}

#: Fonte nomeada no aviso de atribuição suspeita, por tipo de aviso.
_SIGNAL_SOURCE: dict[SignalWarning, str] = {
    SignalWarning.MIC_MUDO: "mic",
    SignalWarning.SYSTEM_MUDO: "sistema",
    SignalWarning.AMBOS_MUDOS: "mic e sistema",
}

PROVISIONAL_NOTICE = "- ⚠️ PROVISÓRIA — passe definitivo em andamento"

#: Aviso de queda de degrau (FR-066, FR-067, SC-018, SC-019). A linha `- Modelo:` já
#: nomeia o degrau, mas nomear não é explicar: `small` só significa "pior resultado
#: possível" para quem conhece a escada. Esta linha diz que houve queda **e** por quê,
#: em linguagem comum, para que a pergunta "estou lendo o melhor resultado?" se responda
#: lendo o arquivo — nunca abrindo log.
REDUCED_RUNG_PREFIX = "- ⚠️ DEGRAU REDUZIDO — "


def format_hms(segundos: float) -> str:
    """`HH:MM:SS` para a marcação de tempo de cada linha.

    Duplica deliberadamente o helper de `ui/notify.py`: são três linhas, e importar
    `ui` daqui inverteria a direção da dependência só para reaproveitá-las.
    """
    total = max(0, int(segundos))
    return f"{total // 3600:02d}:{(total % 3600) // 60:02d}:{total % 60:02d}"


def format_duration(segundos: float) -> str:
    """`1 h 47 min 12 s`, omitindo as unidades que não se aplicam.

    Formato de `- Duração gravada:` e da marcação de pausa. Zero vira `0 s` em vez de
    string vazia — uma pausa registrada com duração desconhecida é informação, e
    esconder a linha inteira seria pior.
    """
    total = max(0, int(round(segundos)))
    horas, resto = divmod(total, 3600)
    minutos, segundos_restantes = divmod(resto, 60)
    partes: list[str] = []
    if horas:
        partes.append(f"{horas} h")
    if minutos:
        partes.append(f"{minutos} min")
    if segundos_restantes or not partes:
        partes.append(f"{segundos_restantes} s")
    return " ".join(partes)


def format_offset(segundos: float) -> str:
    """`0,000 s` ou `+0,043 s` — vírgula decimal, e sinal só quando há deslocamento.

    Os offsets das duas trilhas são **obrigatórios** no cabeçalho: são o registro do
    alinhamento, e é por eles que se descobre, meses depois, que uma transcrição com
    atribuição estranha tinha uma trilha 43 ms adiantada (R-04).
    """
    texto = f"{abs(segundos):.3f}".replace(".", ",")
    if abs(segundos) < 0.0005:
        return f"{texto} s"
    sinal = "-" if segundos < 0 else "+"
    return f"{sinal}{texto} s"


def _tracks_line(offsets: Mapping[TrackSource, float]) -> str:
    partes = [
        f"{TRACK_LABEL[source]} (offset {format_offset(float(offsets.get(source, 0.0)))})"
        for source in (TrackSource.MIC, TrackSource.SYSTEM)
    ]
    return "- Trilhas: " + " · ".join(partes)


def _model_line(model_label: str) -> str:
    """`large-v3-turbo/int8_float16/cuda` → `large-v3-turbo / int8_float16 / cuda`.

    O JSON guarda a forma compacta e o markdown a espaçada, exatamente como os dois
    exemplos do contrato mostram.
    """
    if not model_label:
        return "- Modelo: (não registrado)"
    return "- Modelo: " + " / ".join(parte.strip() for parte in model_label.split("/"))


def _corrections_line(quantidade: int) -> str:
    """`- Correções de vocabulário: 4 substituições` (FR-080d, SC-036).

    Declarar a contagem, e não apenas que houve correção, é o que torna a linha
    auditável: quem lê o arquivo meses depois sabe quanto do texto não é literal.
    """
    plural = "substituição" if quantidade == 1 else "substituições"
    return f"- Correções de vocabulário: {quantidade} {plural}"


def build_header(
    session: SessionRecord,
    *,
    kind: TranscriptionKind,
    model_label: str,
    offsets: Mapping[TrackSource, float] | None = None,
    recorded_seconds: float | None = None,
    rung_reason: str | None = None,
    corrections: int = 0,
) -> list[str]:
    """Linhas do cabeçalho, na ordem do contrato.

    Args:
        rung_reason: por que o degrau não foi o principal, em linguagem comum. `None`
            quando **foi** o principal — e aí a linha de aviso não aparece, porque um
            aviso em toda transcrição é um aviso que ninguém lê (FR-066, FR-067).
        corrections: substituições de vocabulário aplicadas ao texto. Declaradas no
            cabeçalho sempre que houver alguma, para que o arquivo nunca se apresente
            como saída crua do modelo quando não é (FR-080d, SC-036).
    """
    deslocamentos = offsets if offsets is not None else session.offsets()
    gravado = session.recorded_seconds if recorded_seconds is None else recorded_seconds

    linhas = [
        f"# Reunião {session.started_at:%Y-%m-%d %H:%M}",
        "",
        f"- Sessão: {session.session_id}",
        f"- Início: {session.started_at.isoformat()}",
        f"- Duração gravada: {format_duration(gravado)}",
        f"- Idioma: {session.language}",
        f"- Plataforma: {session.platform or 'não identificada'}",
        _model_line(model_label),
        _tracks_line(deslocamentos),
    ]

    if corrections > 0:
        linhas.append(_corrections_line(corrections))

    if kind is TranscriptionKind.PROVISORIA:
        linhas.append(PROVISIONAL_NOTICE)

    # Depois da marca de provisória, de propósito: nesta ordem, a versão provisória se lê
    # como "vai mudar, e saiu em degrau reduzido" — que é exatamente o que FR-071a pede
    # para o usuário não concluir que a qualidade final será aquela.
    if rung_reason:
        linhas.append(REDUCED_RUNG_PREFIX + rung_reason)

    if session.signal_warning is not None:
        fonte = _SIGNAL_SOURCE.get(session.signal_warning, session.signal_warning.value)
        linhas.append(
            f"- ⚠️ ATRIBUIÇÃO SUSPEITA — {fonte} sem sinal na verificação inicial"
        )

    return linhas


def render_body(timeline: Sequence[TimelineEntry]) -> list[str]:
    """Corpo da transcrição: uma linha por trecho, mais as marcações de pausa."""
    linhas: list[str] = []
    for entrada in timeline:
        if isinstance(entrada, PauseMark):
            # Linha isolada por brancos: o aviso de pausa é uma quebra na conversa, e
            # colado nas falas ele se lê como se alguém tivesse dito aquilo.
            linhas.extend(["", f"⏸ *Pausado por {format_duration(entrada.duration)}*", ""])
            continue
        linhas.append(f"[{format_hms(entrada.start)}] **{entrada.speaker}:** {entrada.text}")
    return linhas


def render_transcript(
    session: SessionRecord,
    timeline: Sequence[TimelineEntry],
    *,
    kind: TranscriptionKind,
    model_label: str,
    offsets: Mapping[TrackSource, float] | None = None,
    recorded_seconds: float | None = None,
    rung_reason: str | None = None,
    corrections: int = 0,
) -> str:
    """Markdown completo. Função pura — nada aqui toca em disco."""
    partes = [
        *build_header(
            session,
            kind=kind,
            model_label=model_label,
            offsets=offsets,
            recorded_seconds=recorded_seconds,
            rung_reason=rung_reason,
            corrections=corrections,
        ),
        "",
        "---",
        "",
        *render_body(timeline),
    ]
    texto = "\n".join(partes).rstrip("\n")
    return texto + "\n"


def count_words(timeline: Iterable[TimelineEntry]) -> int:
    """Palavras dos trechos, ignorando pausas e cabeçalho. Alimenta o Notion (FR-024)."""
    return sum(
        len(entrada.text.split()) for entrada in timeline if isinstance(entrada, MergedSegment)
    )


def write_transcript(path: Path, texto: str) -> None:
    """Escreve o markdown atomicamente, em UTF-8 **sem BOM** e com fim de linha `\\n`.

    `.tmp` no mesmo diretório porque `os.replace` só é atômico dentro do mesmo volume;
    `fsync` antes de renomear porque o rename atômico não protege conteúdo que ainda
    está no page cache — o mesmo raciocínio de `session.json`.
    """
    destino = Path(path)
    destino.parent.mkdir(parents=True, exist_ok=True)
    fd, temporario = tempfile.mkstemp(dir=destino.parent, prefix=".transcript-", suffix=".tmp")
    tmp = Path(temporario)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as arquivo:
            arquivo.write(texto)
            arquivo.flush()
            os.fsync(arquivo.fileno())
        os.replace(tmp, destino)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    log.info("transcrição escrita em %s (%d caracteres)", destino, len(texto))
