"""Mescla das duas trilhas num eixo de tempo comum. **Núcleo testado** (R-04).

Função pura, sem I/O: recebe listas de trechos e devolve uma linha do tempo. É a
constituição que exige cobertura automatizada aqui — desalinhamento silencioso é
fácil de introduzir e difícil de notar a olho, porque o resultado errado continua
parecendo uma transcrição.

Quatro passos, na ordem de contracts/transcript-format.md:

1. `offset = first_frame_monotonic[trilha] − min(first_frame_monotonic)`
2. somar o offset a `start` e `end` de cada trecho daquela trilha
3. mesclar as duas listas ordenando por `start`
4. inserir as marcações de pausa nas posições correspondentes

Três decisões que os testes fixam:

- **`speaker` vem da trilha, nunca do conteúdo** (FR-014). Nenhuma heurística sobre
  o texto entra aqui; identificar pessoas pelo nome é trabalho da análise (FR-036).
- **Sobreposição é preservada.** Você e o outro falando ao mesmo tempo é o caso
  normal de duas fontes separadas — a mescla ordena, não desempata destrutivamente.
- **Empates são resolvidos de forma estável e documentada**: `mic` antes de
  `system`, e ordem de entrada preservada dentro de cada trilha. Depender da ordem de
  iteração de um dicionário produziria uma transcrição que muda de execução para
  execução com o mesmo áudio.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Sequence

from ..session import Pause, TrackSource

#: `Eu` é a trilha do microfone; `Outros`, a do loopback. Derivado da fonte (FR-014).
SPEAKER_BY_SOURCE: dict[TrackSource, str] = {
    TrackSource.MIC: "Eu",
    TrackSource.SYSTEM: "Outros",
}

#: Desempate determinístico entre trilhas com `start` idêntico.
_SOURCE_RANK: dict[TrackSource, int] = {TrackSource.MIC: 0, TrackSource.SYSTEM: 1}

#: Pausas ordenam **antes** de qualquer trecho na mesma posição: a pausa aconteceu
#: antes daquele áudio existir.
_PAUSE_RANK = -1


@dataclass(frozen=True)
class Segment:
    """Trecho como o motor de transcrição entrega: tempos relativos à própria trilha."""

    start: float
    end: float
    text: str


@dataclass(frozen=True)
class MergedSegment:
    """Trecho já no eixo comum, com a fala atribuída à fonte."""

    speaker: str
    source: TrackSource
    start: float
    end: float
    text: str
    #: Substituições de vocabulário aplicadas a **este** trecho (FR-080d).
    #:
    #: Contar por trecho e somar, em vez de recontar no texto final, é o que mantém a
    #: contagem correta quando a mesma forma errada aparece em falas diferentes — e deixa
    #: o número onde a substituição aconteceu, o que torna a auditoria possível.
    corrections: int = 0


@dataclass(frozen=True)
class PauseMark:
    """Marcação de pausa na linha do tempo (FR-016)."""

    at: float
    duration: float


TimelineEntry = MergedSegment | PauseMark


def merge_tracks(
    *,
    mic: Sequence[Segment],
    system: Sequence[Segment],
    offsets: Mapping[TrackSource, float],
    pauses: Sequence[Pause] = (),
    corrections: Any | None = None,
) -> list[TimelineEntry]:
    """Mescla as duas trilhas, aplica as correções de vocabulário e insere as pausas.

    Args:
        mic: trechos da trilha do microfone, tempos relativos ao próprio arquivo.
        system: idem, trilha do loopback.
        offsets: deslocamento por trilha, em segundos. Use `SessionRecord.offsets()`.
        pauses: pausas da sessão. Suas posições **já estão** no eixo comum — as duas
            trilhas param sob o mesmo lock (D-04), então não recebem offset.
        corrections: `CorrectionList` do vocabulário, ou `None` para não corrigir nada.

    Returns:
        Linha do tempo ordenada, misturando `MergedSegment` e `PauseMark`.

    Raises:
        ValueError: `end <= start`, `start` negativo, ou trilha com trechos e sem
            offset informado. Dado corrompido é rejeitado com a trilha e o índice
            nomeados — silenciar aqui produziria uma transcrição plausível e errada.

    **Por que a correção acontece aqui** (FR-080b, R-03): este é o ponto em que os trechos
    das duas trilhas já foram normalizados e ordenados, e daqui para frente o texto é só
    formatado. Corrigir depois de `write_transcript` seria reescrever um arquivo já
    entregue — o que FR-080b proíbe — e criaria uma janela em que ele existe em dois
    estados. Corrigir dentro do `engine` misturaria vocabulário com inferência.

    A correção **não** altera tempo, ordem, atribuição nem a posição das pausas: ela
    troca texto dentro de cada trecho, depois de a ordem estar decidida. É isso que os
    testes de `test_merge.py` fixam, porque um desalinhamento introduzido aqui produziria
    uma transcrição plausível e errada — e o texto corrigido é justamente o que se lê sem
    desconfiar.
    """
    entradas: list[tuple[float, int, int, TimelineEntry]] = []

    for source, trechos in ((TrackSource.MIC, mic), (TrackSource.SYSTEM, system)):
        if not trechos:
            continue
        if source not in offsets:
            raise ValueError(
                f"trilha {source.value} tem {len(trechos)} trecho(s) mas nenhum offset "
                "informado — sem o offset não há alinhamento, e assumir zero seria um "
                "erro silencioso (R-04)"
            )
        offset = float(offsets[source])
        rank = _SOURCE_RANK[source]
        speaker = SPEAKER_BY_SOURCE[source]

        for indice, trecho in enumerate(trechos):
            _validate(source, indice, trecho)
            texto = trecho.text.strip()
            if not texto:
                # Trecho sem texto renderizaria uma linha `[00:00:04] **Eu:**` vazia.
                continue
            corrigidas = 0
            if corrections is not None:
                texto, corrigidas = corrections.apply(texto)
            entradas.append(
                (
                    trecho.start + offset,
                    rank,
                    indice,
                    MergedSegment(
                        speaker=speaker,
                        source=source,
                        start=trecho.start + offset,
                        end=trecho.end + offset,
                        text=texto,
                        corrections=corrigidas,
                    ),
                )
            )

    for indice, pausa in enumerate(pauses):
        entradas.append(
            (
                float(pausa.paused_at_recorded),
                _PAUSE_RANK,
                indice,
                PauseMark(at=float(pausa.paused_at_recorded), duration=float(pausa.wall_duration)),
            )
        )

    # `sorted` é estável, e a chave já é totalmente ordenada: mesmo áudio, mesma
    # saída, sempre.
    entradas.sort(key=lambda item: (item[0], item[1], item[2]))
    return [entrada[3] for entrada in entradas]


def count_corrections(timeline: Iterable[TimelineEntry]) -> int:
    """Total de substituições de vocabulário na linha do tempo.

    É o número que vai para o cabeçalho da transcrição (FR-080d, SC-036) e para
    `TranscriptionMeta.corrections_applied`.
    """
    return sum(
        entrada.corrections for entrada in timeline if isinstance(entrada, MergedSegment)
    )


def _validate(source: TrackSource, indice: int, trecho: Segment) -> None:
    if trecho.start < 0:
        raise ValueError(
            f"trilha {source.value}, trecho {indice}: start negativo ({trecho.start}) — "
            "os tempos são relativos ao início do áudio gravado"
        )
    if trecho.end <= trecho.start:
        raise ValueError(
            f"trilha {source.value}, trecho {indice}: end ({trecho.end}) não é maior que "
            f"start ({trecho.start}) — data-model.md exige end > start sempre"
        )
