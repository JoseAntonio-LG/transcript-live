"""Verificação de sinal dos primeiros 5 s: dois testes diferentes (FR-006, D-05).

Por que dois testes e não um limiar só, medido nesta máquina:

| Canal | Teste | Razão |
|---|---|---|
| Loopback | `np.max(np.abs(x)) == 0` | Silêncio digital é **exatamente** 0,0. Zero falso positivo, nenhum limiar necessário |
| Microfone | RMS → dBFS, limiar **−75 dBFS** | Ver a recalibração abaixo: −60 dBFS cai **dentro** do piso de ruído desta máquina |

### Recalibração do limiar do microfone — medido em 2026-08-10

D-05 fixou −60 dBFS a partir de uma leitura de −54 dBFS para "mic vivo em sala
silenciosa". Remedido nesta máquina, com o mic funcionando e ninguém falando, o piso é
**muito mais baixo**:

| Medida | Valor |
|---|---|
| Janela de 5 s inteira | **−67,2 dBFS** |
| Blocos de 100 ms: mediana | **−74,3 dBFS** |
| Blocos: p05 / p95 | −77,9 / −60,6 dBFS |
| Blocos: mínimo / máximo | −78,4 / −55,0 dBFS |

Com o limiar em −60 dBFS, **94,0% dos blocos** ficam abaixo — contra os 95% que
disparam o alarme. O teste ficava *em cima* do gatilho: numa execução acusou
`mic_mudo` e na seguinte não. E o custo do falso positivo não é só um toast errado —
`signal_warning` é persistido e faz a transcrição nascer com a linha
`⚠️ ATRIBUIÇÃO SUSPEITA` (FR-006), o que desqualificaria reuniões perfeitamente boas.

**−75 dBFS** mantém a máquina de blocos e a regra dos 95% exatamente como D-05 pede, e
recoloca o limiar **abaixo** do piso: 30% dos blocos ficam abaixo dele, longe dos 95%.
Um dispositivo mudo continua sendo pego, porque entrega zeros exatos (`-inf`), e um
dispositivo praticamente morto (piso sustentado em −85 dBFS) também.

**Janela de 5 s, não 1–2 s**: há latência de inicialização do WASAPI e o app da
reunião pode ainda não ter entrado no áudio. A avaliação é em blocos de 100 ms, e o
microfone só alarma se ≥95% dos blocos ficarem abaixo do limiar — é o que evita
disparar num respiro.

**A regra dos 95% não se aplica ao loopback**, de propósito. Com silêncio digital não
existe "respiro" a proteger: qualquer amostra não nula é prova positiva de que alguma
aplicação renderizou áudio, e relaxar para 95% transformaria 4,9% de áudio real num
falso alarme. Aqui a igualdade exata é mais forte que qualquer proporção.

**A assimetria que fecha o desenho**: silêncio no loopback **antes de alguém falar é
legítimo**. Só se alarma sobre ele havendo evidência independente de reunião ativa,
que é o que `platform_detect` fornece — por isso `evaluate()` exige `meeting_active`.

Módulo puro: só NumPy, nada de I/O nem de dispositivo. Todo o resto é testável.
"""

from __future__ import annotations

import numpy as np

from ..session import SignalWarning

#: Tamanho do bloco de avaliação. 100 ms é curto o suficiente para que um respiro
#: caia em poucos blocos e longo o suficiente para o RMS significar algo.
BLOCK_MS = 100

#: Janela avaliada, em segundos.
WINDOW_SECONDS = 5.0

#: Abaixo do piso de ruído medido do mic desta máquina (mediana por bloco −74,3 dBFS,
#: mínimo −78,4). D-05 dizia −60 dBFS; remedido, −60 fica **dentro** do piso e alarma
#: em 94% dos blocos, alternando de execução para execução. Ver a recalibração no
#: docstring do módulo antes de mexer neste número.
MIC_THRESHOLD_DBFS = -75.0

#: Proporção de blocos silenciosos necessária para declarar o microfone mudo.
SILENT_BLOCK_RATIO = 0.95


def to_mono(samples: np.ndarray) -> np.ndarray:
    """Reduz para mono por média, se vier multicanal.

    A captura acontece no número **nativo** de canais porque o README da soundcard
    avisa que gravação mono no WASAPI "records garbage" (D-02) — o downmix é aqui e
    em `wav_writer`, nunca no dispositivo.
    """
    arr = np.asarray(samples, dtype=np.float32)
    if arr.ndim > 1:
        return arr.mean(axis=1)
    return arr


def dbfs(samples: np.ndarray) -> float:
    """RMS em dBFS. Silêncio absoluto devolve `-inf`, não uma exceção.

    `audioop` foi removido no Python 3.13 (PEP 594), então o cálculo é em NumPy.
    """
    mono = to_mono(samples)
    if mono.size == 0:
        return float("-inf")
    rms = float(np.sqrt(np.mean(np.square(mono, dtype=np.float64))))
    if rms <= 0.0:
        return float("-inf")
    return 20.0 * float(np.log10(rms))


def split_blocks(samples: np.ndarray, sample_rate: int) -> list[np.ndarray]:
    """Divide em blocos completos de `BLOCK_MS`. Sobra parcial é descartada."""
    mono = to_mono(samples)
    tamanho = int(sample_rate * BLOCK_MS / 1000)
    if tamanho <= 0:
        return []
    completos = mono.size // tamanho
    return [mono[i * tamanho : (i + 1) * tamanho] for i in range(completos)]


def _window_complete(samples: np.ndarray, sample_rate: int) -> bool:
    return to_mono(samples).size >= int(WINDOW_SECONDS * sample_rate)


def is_mic_silent(samples: np.ndarray, sample_rate: int = 16_000) -> bool | None:
    """O microfone está mudo? `None` enquanto a janela de 5 s não completou.

    `None` não é "não sei por preguiça": antes de 5 s não existe veredito honesto, e
    devolver `False` ali equivaleria a afirmar que há sinal.
    """
    if not _window_complete(samples, sample_rate):
        return None
    blocos = split_blocks(samples, sample_rate)
    if not blocos:
        return None
    silenciosos = sum(1 for bloco in blocos if dbfs(bloco) < MIC_THRESHOLD_DBFS)
    return (silenciosos / len(blocos)) >= SILENT_BLOCK_RATIO


def is_loopback_silent(samples: np.ndarray, sample_rate: int = 16_000) -> bool | None:
    """O loopback está mudo? Igualdade exata a zero na janela inteira.

    Uma única amostra não nula em 5 s significa que alguma aplicação renderizou
    áudio — e isso basta para não alarmar.
    """
    if not _window_complete(samples, sample_rate):
        return None
    mono = to_mono(samples)
    return bool(np.max(np.abs(mono)) == 0)


def evaluate(
    *,
    mic: np.ndarray,
    system: np.ndarray,
    sample_rate: int = 16_000,
    meeting_active: bool,
) -> SignalWarning | None:
    """Veredito combinado, no formato que vai para `signal_warning` em `session.json`.

    Args:
        mic: janela da trilha do microfone.
        system: janela da trilha de loopback.
        sample_rate: taxa das duas janelas.
        meeting_active: evidência **independente** de reunião ativa, vinda de
            `platform_detect`. Sem ela, silêncio no loopback não gera aviso.

    Returns:
        `MIC_MUDO`, `SYSTEM_MUDO`, `AMBOS_MUDOS` ou `None`. O valor é persistido
        porque o aviso precisa sobreviver ao toast: ele marca o registro como
        suspeito para atribuição de fala, tanto na transcrição (FR-006) quanto na
        página do Notion.
    """
    mic_mudo = is_mic_silent(mic, sample_rate)
    system_mudo = is_loopback_silent(system, sample_rate)

    if mic_mudo is None and system_mudo is None:
        return None

    alarma_sistema = bool(system_mudo) and meeting_active

    if mic_mudo and alarma_sistema:
        return SignalWarning.AMBOS_MUDOS
    if mic_mudo:
        return SignalWarning.MIC_MUDO
    if alarma_sistema:
        return SignalWarning.SYSTEM_MUDO
    return None
