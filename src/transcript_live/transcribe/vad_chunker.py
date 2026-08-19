"""Corte do áudio em pedaços com as bordas encaixadas em silêncio (D-10).

**Onde você corta domina tudo.** Ablação do whisperX sobre TED-LIUM com `large-v2`:

| Estratégia | WER |
|---|---|
| Arquivo inteiro | 10,52 |
| Corte por VAD, 30 s | **9,70** |
| Corte fixo sem VAD | **78,78** 💥 |

Oito vezes pior. Um pedaço que começa no meio de uma palavra faz o decoder inventar
o começo dela, e o erro contamina o resto da janela.

Três parâmetros aqui não são gosto, são consequência de código lido:

- **`min_silence_duration_ms=600`**, não os 2000 do default. Dois segundos de silêncio
  é conservador ao ponto de **não achar brecha nenhuma** em cinco minutos de fala
  corrida — e sem brecha não há borda para encaixar.
- **`speech_pad_ms=150`**, não os 400 do default. Verificado no `faster_whisper/vad.py`
  instalado: quando o silêncio entre dois trechos é menor que `2 × speech_pad`, a
  função **consome o intervalo inteiro** dividindo-o entre os vizinhos e os trechos
  ficam colados. Com 400 ms de padding, todo silêncio de até 800 ms desaparece — ou
  seja, justamente os que `min_silence_duration_ms=600` acabou de encontrar. Com 150 ms
  sobram ~300 ms de silêncio real, e o corte cai no meio deles.
- **`max_speech_duration_s` = o teto do pedaço**, para o próprio Silero quebrar as
  corridas longas no melhor ponto que ele viu, em vez de deixar o corte cego para nós.

**Reduzir o tamanho do pedaço não economiza nada** e piora: a janela do encoder é
sempre 3000 frames mel = 30 s (`pad_or_trim(array, length=3000)`). Um pedaço de 10 s
faz o encoder processar 20 s de zeros — berço de alucinação. Daí 20–28 s: perto do
teto, sem passar dele.

Os pedaços **pavimentam** o trecho sem buraco: o corte fica no meio do silêncio, e
o fim de um pedaço é o começo do seguinte. Deixar folga entre eles perderia palavras
justamente na borda, que é o lugar onde o alinhamento importa mais.

Módulo sem I/O e sem estado: recebe um vetor, devolve intervalos.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

import numpy as np

from ..logging_setup import get_logger
from ..session import SAMPLE_RATE

log = get_logger("transcribe.vad_chunker")

#: Alvo de fala por pedaço. Fecha assim que passa disto, se houver silêncio à mão.
TARGET_SECONDS = 24.0

#: Teto absoluto. A janela do encoder é 30 s; 28 deixa margem para o padding.
MAX_SECONDS = 28.0

#: Abaixo disto um pedaço só é comitado no passe definitivo ou no fim do áudio — não
#: vale pagar uma janela de encoder de 30 s por 5 s de fala no passe ao vivo.
MIN_SECONDS = 20.0

#: Silêncio mínimo para valer como brecha de corte (D-10).
MIN_SILENCE_MS = 600

#: Padding em torno da fala. Ver a explicação no topo — 400 apagaria as brechas.
SPEECH_PAD_MS = 150

#: Probabilidade mínima de fala. O default do Silero, mantido: baixar aumenta falso
#: positivo em sala com ruído de ar-condicionado, subir corta início de frase.
SPEECH_THRESHOLD = 0.5

#: Intervalo menor que isto entre dois trechos não é silêncio de verdade — é o
#: Silero tendo quebrado uma corrida longa por `max_speech_duration_s`.
SILENCE_EPSILON = 0.15

#: Margem de silêncio preservada em volta da fala ao recortar o áudio do pedaço.
#: Suficiente para não cortar ataque de consoante, curta o bastante para não trazer de
#: volta o silêncio que causa deriva de marcação de tempo.
TRIM_MARGIN_SECONDS = 0.3


@dataclass(frozen=True)
class Chunk:
    """Um pedaço de áudio para uma chamada de `transcribe()`.

    Dois pares de fronteiras, e a distinção é o que evita um erro de segundos:

    - `start`/`end` são as fronteiras de **pavimentação**: pedaços consecutivos se
      encostam, e é `end` que define até onde o cursor de leitura avançou. Nenhum áudio
      fica órfão entre dois pedaços.
    - `speech_start`/`speech_end` delimitam a **fala** dentro dessas fronteiras. O que
      vai para o Whisper é esta região, com uma margem — porque
      [MEDIDO] um pedaço que começa com dez segundos de silêncio faz o modelo reportar a
      fala em 0,00 s em vez de 10,0 s: ele não conta o silêncio inicial. Numa reunião de
      duas trilhas isso é a regra, não a exceção — quando um fala, o outro está calado —,
      e o erro chegou a 13 s, o suficiente para inverter turnos na mescla.

    Tudo em segundos **no eixo do vetor recebido**. Quem lê um WAV a partir de um cursor
    soma o deslocamento do cursor; `excerpt()` devolve o recorte já com o instante em que
    ele começa, para que essa aritmética viva num lugar só.
    """

    start: float
    end: float
    speech_start: float
    speech_end: float
    #: Falso quando o corte **não** caiu em silêncio: fala corrida longa demais. O
    #: pedaço continua válido, mas a borda vai ter artefato e isso fica registrado.
    boundary_in_silence: bool = True

    @property
    def duration(self) -> float:
        return self.end - self.start

    @property
    def speech_duration(self) -> float:
        return self.speech_end - self.speech_start

    def excerpt(
        self,
        audio: np.ndarray,
        *,
        sampling_rate: int = SAMPLE_RATE,
        margin: float = TRIM_MARGIN_SECONDS,
    ) -> tuple[np.ndarray, float]:
        """Recorta a fala do pedaço e devolve `(áudio, instante em que começa)`.

        O instante devolvido é o que quem chama soma ao `time_offset` da transcrição.
        Devolver os dois juntos é deliberado: separá-los é como um recorte e um offset
        deixam de corresponder, e o resultado é uma transcrição inteira deslocada.
        """
        inicio_s = max(self.start, self.speech_start - margin)
        fim_s = min(self.end, self.speech_end + margin)
        inicio = max(0, int(round(inicio_s * sampling_rate)))
        fim = min(len(audio), int(round(fim_s * sampling_rate)))
        if fim <= inicio:
            return audio[inicio:inicio], inicio_s
        return audio[inicio:fim], inicio / sampling_rate

    def shifted(self, offset: float) -> Chunk:
        return Chunk(
            start=self.start + offset,
            end=self.end + offset,
            speech_start=self.speech_start + offset,
            speech_end=self.speech_end + offset,
            boundary_in_silence=self.boundary_in_silence,
        )


def speech_spans(
    audio: np.ndarray,
    *,
    sampling_rate: int = SAMPLE_RATE,
    min_silence_ms: int = MIN_SILENCE_MS,
    speech_pad_ms: int = SPEECH_PAD_MS,
    threshold: float = SPEECH_THRESHOLD,
    max_speech_seconds: float = MAX_SECONDS,
) -> list[tuple[float, float]]:
    """Intervalos de fala em **segundos**, via Silero VAD sobre `onnxruntime`.

    `get_speech_timestamps` devolve **amostras**, não segundos — verificado, e é o
    tipo de detalhe que erra por um fator de 16.000 sem levantar exceção nenhuma. A
    conversão acontece aqui, num lugar só.

    O `onnxruntime` é dependência **obrigatória** do VAD, não opcional (D-10). Se ele
    faltar, o erro sobe: cair para corte cego levaria o WER de 9,7 para 78,8, e um
    fallback silencioso desses é pior que uma falha.
    """
    from faster_whisper.vad import VadOptions, get_speech_timestamps

    vetor = np.asarray(audio, dtype=np.float32)
    if vetor.size == 0:
        return []

    opcoes = VadOptions(
        threshold=threshold,
        min_silence_duration_ms=min_silence_ms,
        speech_pad_ms=speech_pad_ms,
        max_speech_duration_s=max_speech_seconds,
    )
    brutos = get_speech_timestamps(vetor, opcoes, sampling_rate=sampling_rate)
    return [
        (trecho["start"] / sampling_rate, trecho["end"] / sampling_rate) for trecho in brutos
    ]


def build_chunks(
    spans: Sequence[tuple[float, float]],
    *,
    total_duration: float,
    target_seconds: float = TARGET_SECONDS,
    max_seconds: float = MAX_SECONDS,
) -> list[Chunk]:
    """Agrupa os intervalos de fala em pedaços contíguos, cortando em silêncio.

    Args:
        spans: intervalos de fala em segundos, ordenados e sem sobreposição.
        total_duration: duração do vetor, para não estourar na cauda.
        target_seconds: fecha o pedaço assim que a fala acumulada passar disto.
        max_seconds: teto absoluto.

    Returns:
        Pedaços em ordem, pavimentando de 0 até o fim da última fala. Vazio quando
        não houve fala nenhuma — silêncio não gera pedaço, e mandar silêncio para o
        Whisper é a receita clássica de alucinação.
    """
    if not spans:
        return []

    pedacos: list[Chunk] = []
    inicio = 0.0
    indice = 0

    while indice < len(spans):
        # Estende enquanto o próximo trecho ainda couber no teto e o alvo não tiver
        # sido atingido. A ordem das duas condições importa: parar no alvo mantém os
        # pedaços perto de 24 s em vez de sempre raspar o teto de 28.
        ultimo = indice
        while ultimo + 1 < len(spans):
            if spans[ultimo][1] - inicio >= target_seconds:
                break
            if spans[ultimo + 1][1] - inicio > max_seconds:
                break
            ultimo += 1

        inicio_fala = max(spans[indice][0], inicio)
        fim_fala = spans[ultimo][1]

        if fim_fala - inicio > max_seconds:
            # Uma corrida de fala mais longa que o teto, mesmo com o Silero tendo
            # recebido `max_speech_duration_s`. Corta cego e **registra**: a borda vai
            # ter artefato, e artefato de emenda é irrecuperável depois (D-10).
            fim = inicio + max_seconds
            log.warning(
                "corte sem brecha de silêncio em %.1f–%.1f s: fala contínua acima de "
                "%.0f s. A borda deste pedaço terá artefato (D-10)",
                inicio,
                fim,
                max_seconds,
            )
            pedacos.append(
                Chunk(
                    start=inicio,
                    end=fim,
                    speech_start=inicio_fala,
                    speech_end=fim,
                    boundary_in_silence=False,
                )
            )
            inicio = fim
            continue  # o resto da corrida continua no pedaço seguinte

        if ultimo + 1 < len(spans):
            intervalo = spans[ultimo + 1][0] - fim_fala
            fim = fim_fala + intervalo / 2.0
            em_silencio = intervalo >= SILENCE_EPSILON
        else:
            fim = min(total_duration, fim_fala)
            em_silencio = True

        if fim <= inicio:  # degenerado: trechos colados no limite do vetor
            fim = min(total_duration, max(fim_fala, inicio + 0.01))

        pedacos.append(
            Chunk(
                start=inicio,
                end=fim,
                speech_start=inicio_fala,
                speech_end=min(fim_fala, fim),
                boundary_in_silence=em_silencio,
            )
        )
        inicio = fim
        indice = ultimo + 1

    return pedacos


def chunk_audio(
    audio: np.ndarray,
    *,
    sampling_rate: int = SAMPLE_RATE,
    target_seconds: float = TARGET_SECONDS,
    max_seconds: float = MAX_SECONDS,
    min_silence_ms: int = MIN_SILENCE_MS,
) -> list[Chunk]:
    """`speech_spans` + `build_chunks` num passo. É o que o passe ao vivo usa."""
    vetor = np.asarray(audio, dtype=np.float32)
    spans = speech_spans(
        vetor,
        sampling_rate=sampling_rate,
        min_silence_ms=min_silence_ms,
        max_speech_seconds=max_seconds,
    )
    return build_chunks(
        spans,
        total_duration=vetor.size / sampling_rate,
        target_seconds=target_seconds,
        max_seconds=max_seconds,
    )
