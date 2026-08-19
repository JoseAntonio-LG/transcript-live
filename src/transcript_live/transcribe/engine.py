"""Carga do modelo, parâmetros de transcrição e a escada de degradação (D-07, D-09, D-11).

**`large-v3-turbo` com `int8_float16`, não `large-v3`.** Medido nesta máquina, 12,63 min
de áudio pt-BR com jargão em inglês:

| Configuração | RTF | 1 h de áudio | Pico de VRAM |
|---|---|---|---|
| **turbo `int8_float16` GPU** | **9,56×** | **6,3 min** | **2290 MiB** |
| large-v3 `int8_float16` GPU | 2,63× | 22,8 min | 4047 MiB ⚠️ |
| turbo `int8` CPU 6 threads | 0,97× | 62 min | — |

O `large-v3` está fora por dois motivos independentes: **não cabe** (4047 de 4096 MiB,
e só rodou porque o desktop estava em 980 MiB) e **foi pior na prática** — 21 sequências
de 8 palavras duplicadas e +22% de texto espúrio, contra zero duplicações do turbo.

**`language="pt"` fixo, nunca detecção automática.** `language_detection_segments = 1`:
sem o parâmetro, a detecção roda **só nos primeiros 30 s** e fixa o idioma do arquivo
inteiro. Uma reunião que abre com silêncio, ruído ou um *"ok, so let's start"* travaria
em inglês do começo ao fim (D-09, FR-017).

**`condition_on_previous_text=False`**, contra o default. O whisperX mediu duplicações
de 5-gramas caindo de 131 para 75 no AMI — corpus de reuniões — ao custo de +0,4 WER. O
`prompt_reset_on_temperature` não substitui isso: é reativo, só limpa depois que um
segmento já degenerou, e desvio silencioso nunca dispara os thresholds.

**`cpu_threads=6`, não 12** [MEDIDO]: hyperthreads prejudicam o GEMM e 12 threads é mais
lento que 6. Usar os núcleos físicos.

## A escada de degradação (T041, FR-020, SC-009)

O risco é concreto e medido: com Teams, Chrome, VS Code e Notion abertos **sem chamada**,
entre 951 e 1708 MiB de VRAM já estão ocupados dos 4096 da placa; numa chamada com vídeo
o Teams pega 200–600 MB a mais. Estourar não dá "erro de alocação" e pronto — no WDDM o
SO despeja alocações para a RAM, e para o Teams isso vira **vídeo travando, frame preto
ou o processo de GPU do browser morrendo**. Ou seja: podemos derrubar o vídeo da chamada,
que é exatamente o que SC-009 proíbe.

Decidir pelo **total livre**, nunca por processo: no WDDM,
`nvmlDeviceGetComputeRunningProcesses` devolve os processos mas `usedGpuMemory` é `None`
para todos. Não existe contabilidade por processo aqui.

Degraus: **turbo GPU → `small` GPU → turbo CPU → postergar**. Duas assimetrias
deliberadas:

- **O degrau de CPU não serve ao passe ao vivo.** A 0,97× de tempo real ele não
  acompanha a gravação por definição, e queimar seis núcleos físicos durante a chamada é
  o mesmo tipo de dano que a escada existe para evitar. Ao vivo, o degrau abaixo do
  `small` é **postergar**; no passe definitivo, a reunião já acabou e a CPU é rede de
  segurança legítima.
- **Sem medição de VRAM não se usa GPU ao vivo.** Se o `pynvml` não responde, não há
  como garantir a folga que protege a chamada. Depois da reunião o risco é só nosso, e
  aí a GPU volta a ser a primeira opção.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Sequence

import numpy as np

from ..logging_setup import get_logger
from ..session import SAMPLE_RATE
from . import cuda_paths
from .merge import Segment

log = get_logger("transcribe.engine")

#: Pesos em int8, camadas não quantizadas em fp16. A GTX 1650 (CC 7.5) não tem tensor
#: cores, então `int8` **não acelera** — economiza memória, e o fp16 dá o caminho rápido.
#: `bfloat16` exigiria CC ≥ 8.0 e não está disponível aqui.
COMPUTE_GPU = "int8_float16"
COMPUTE_CPU = "int8"

#: Núcleos físicos desta máquina. 12 threads mede **mais lento** que 6 (D-07).
CPU_THREADS = 6

#: VRAM exigida pelo degrau degradado (`small`). Não é medição — é estimativa
#: conservadora a partir do pico de 2290 MiB do turbo e da razão de parâmetros
#: (809 M contra 244 M). Limitada pela reserva configurada para nunca exigir **mais**
#: que o degrau principal, o que inverteria a escada.
VRAM_DEGRADADO_MIB = 1200

#: Degrau em que o **passe ao vivo** começa a escada (R-02, FR-071).
#:
#: Não é economia de memória por si: o degrau principal ocupa 2290 MiB dos 4096 durante
#: a chamada inteira, e na reunião de 18/08 sobraram **76 MiB** de folga — SC-009 da
#: spec 001 proíbe justamente a transcrição derrubar o vídeo da chamada. Começando no
#: `small` (1200 MiB), cerca de 1 GB volta para o Teams e o navegador enquanto a reunião
#: acontece, e o degrau principal fica reservado ao passe definitivo, que roda quando a
#: chamada já terminou.
#:
#: O custo é uma versão provisória pior, e FR-071 aceita isso explicitamente: a
#: provisória é descartável por definição e é substituída no mesmo arquivo.
LIVE_START_RUNG = 1

#: Silêncio mínimo removido pelo VAD no passe definitivo. O default de 2000 ms
#: economizaria pouco tempo; 600 ms é o mesmo valor de D-10, pela mesma razão.
DEFINITIVE_MIN_SILENCE_MS = 600

#: Padding do VAD no passe definitivo. Aqui os 400 ms do default são **desejáveis**:
#: não estamos cortando pedaços nós mesmos, e o padding evita cortar borda de palavra
#: quando os trechos de fala são concatenados. É o oposto do caso de `vad_chunker`.
DEFINITIVE_SPEECH_PAD_MS = 400


def short_model_name(model_id: str) -> str:
    """`mobiuslabsgmbh/faster-whisper-large-v3-turbo` → `large-v3-turbo`.

    Só para leitura humana: o cabeçalho da transcrição e o log. O identificador
    completo continua sendo o que vai para o `WhisperModel`.
    """
    nome = model_id.rstrip("/").split("/")[-1]
    for prefixo in ("faster-whisper-", "whisper-"):
        if nome.startswith(prefixo):
            nome = nome[len(prefixo) :]
    return nome


@dataclass(frozen=True)
class Rung:
    """Um degrau da escada de degradação."""

    name: str
    model_id: str
    device: str
    compute_type: str
    #: VRAM livre exigida para escolher este degrau. Zero nos degraus de CPU.
    vram_required_mib: int = 0
    cpu_threads: int = 0
    #: Falso quando o degrau não pode ser usado durante a reunião (ver o topo).
    live_capable: bool = True

    @property
    def label(self) -> str:
        """`large-v3-turbo/int8_float16/cuda` — o valor de `transcription.model`."""
        return f"{short_model_name(self.model_id)}/{self.compute_type}/{self.device}"

    def describe(self) -> str:
        if self.device == "cuda":
            return f"{self.label} (exige {self.vram_required_mib} MiB livres)"
        return f"{self.label} ({self.cpu_threads} threads)"


def build_ladder(settings: Any) -> tuple[Rung, ...]:
    """Monta a escada a partir da configuração. Ordem = preferência."""
    reserva = int(getattr(settings, "reserva_vram_mib", 2600))
    principal = getattr(settings, "modelo_principal", "")
    degradado = getattr(settings, "modelo_degradado", "")
    return (
        Rung(
            name="turbo-gpu",
            model_id=principal,
            device="cuda",
            compute_type=COMPUTE_GPU,
            vram_required_mib=reserva,
        ),
        Rung(
            name="small-gpu",
            model_id=degradado,
            device="cuda",
            compute_type=COMPUTE_GPU,
            # `min` para que baixar a reserva não crie um degrau que exige mais que o
            # de cima — a escada tem de ser monótona para descer de fato.
            vram_required_mib=min(VRAM_DEGRADADO_MIB, reserva),
        ),
        Rung(
            name="turbo-cpu",
            model_id=principal,
            device="cpu",
            compute_type=COMPUTE_CPU,
            cpu_threads=CPU_THREADS,
            live_capable=False,
        ),
    )


def cuda_device_count() -> int:
    """Quantas GPUs o `ctranslate2` enxerga. **Não** prova que a transcrição funciona.

    `import ctranslate2` e `get_cuda_device_count()` funcionam **sem** cuBLAS: o erro
    só aparece no primeiro `transcribe()`. Um smoke test daqui não prova nada — daí o
    passo 7 de `verificar` transcrever 2 s de verdade (D-12).
    """
    try:
        import ctranslate2
    except ImportError as erro:  # pragma: no cover — dependência fixada
        log.error("ctranslate2 não importável: %s", erro)
        return 0
    try:
        return int(ctranslate2.get_cuda_device_count())
    except Exception as erro:  # pragma: no cover
        log.warning("get_cuda_device_count falhou: %s", erro)
        return 0


def free_vram_mib(index: int = 0) -> int | None:
    """VRAM livre em MiB, ou `None` quando não há como medir.

    `None` não é zero: zero seria "a placa está cheia", e `None` é "não sei". A escada
    trata os dois casos de forma diferente, porque durante a reunião não saber é motivo
    suficiente para não arriscar a GPU.
    """
    try:
        import pynvml
    except ImportError:
        log.warning("nvidia-ml-py ausente: sem medição de VRAM (D-11)")
        return None

    try:
        pynvml.nvmlInit()
    except Exception as erro:
        log.warning("nvmlInit falhou (%s): sem medição de VRAM", erro)
        return None

    try:
        handle = pynvml.nvmlDeviceGetHandleByIndex(index)
        info = pynvml.nvmlDeviceGetMemoryInfo(handle)
        return int(info.free // (1024 * 1024))
    except Exception as erro:
        log.warning("leitura de VRAM falhou: %s", erro)
        return None
    finally:
        try:
            pynvml.nvmlShutdown()
        except Exception:  # pragma: no cover
            pass


def _measurement(free_mib: int | None) -> str:
    """Como a medição de VRAM aparece no registro da decisão (FR-065).

    `None` vira texto próprio e não zero: "não sei" e "a placa está cheia" levam a
    decisões diferentes, e quem lê o log meses depois precisa saber qual dos dois foi.
    """
    return f"{free_mib} MiB livres" if free_mib is not None else "VRAM não medível"


def total_vram_mib(index: int = 0) -> int | None:
    """VRAM **total** da placa em MiB, ou `None` quando não há como medir.

    Serve à aritmética do passo 8 de `verificar` (FR-068), que responde uma pergunta de
    configuração e não de estado: *com a política vigente do passe ao vivo, o degrau
    principal caberia no passe definitivo?* Essa pergunta se responde com o total, porque
    o livre de agora não diz nada sobre o livre no fim de uma reunião — e foi justamente
    medir a placa ociosa que fez o passo 7 passar com zero falhas no mesmo dia em que uma
    reunião saiu no degrau reduzido.
    """
    try:
        import pynvml
    except ImportError:
        log.warning("nvidia-ml-py ausente: sem medição de VRAM total")
        return None

    try:
        pynvml.nvmlInit()
    except Exception as erro:
        log.warning("nvmlInit falhou (%s): sem medição de VRAM total", erro)
        return None

    try:
        handle = pynvml.nvmlDeviceGetHandleByIndex(index)
        info = pynvml.nvmlDeviceGetMemoryInfo(handle)
        return int(info.total // (1024 * 1024))
    except Exception as erro:
        log.warning("leitura de VRAM total falhou: %s", erro)
        return None
    finally:
        try:
            pynvml.nvmlShutdown()
        except Exception:  # pragma: no cover
            pass


def live_retained_mib(settings: Any) -> int:
    """Quanto o passe ao vivo retém da placa durante a chamada, pela política vigente.

    Zero quando a transcrição progressiva está desligada: aí não há modelo nenhum na
    placa enquanto a reunião acontece. Ligada, é a exigência do degrau em que o passe ao
    vivo começa a escada (`LIVE_START_RUNG`) — o que também significa que mudar a
    política em `LIVE_START_RUNG` muda esta conta sozinha, sem uma segunda constante
    para esquecer de atualizar.
    """
    if not bool(getattr(settings, "transcricao_ao_vivo", True)):
        return 0
    escada = build_ladder(settings)
    indice = min(LIVE_START_RUNG, len(escada) - 1)
    degrau = escada[indice]
    return int(degrau.vram_required_mib) if degrau.device == "cuda" else 0


@dataclass(frozen=True)
class Decision:
    """O degrau escolhido e por quê — vai para o log, para `verificar` e para o cabeçalho.

    `rung_index`, `start_at` e `primary` existem para responder uma pergunta que o
    `reason` responde só para quem sabe ler escada: **este é o melhor degrau possível?**
    É essa pergunta que FR-066 e FR-067 mandam responder ao usuário, na transcrição
    entregue e no aviso de conclusão, sem que ele abra log nenhum.
    """

    rung: Rung | None
    free_mib: int | None
    cuda_devices: int
    live: bool
    reason: str
    #: Posição do degrau escolhido na escada. `None` quando não houve escolha.
    rung_index: int | None = None
    #: Primeiro degrau considerado: a política do passe ao vivo ou uma retentativa.
    start_at: int = 0
    #: O degrau principal da escada, para comparar com o que foi escolhido.
    primary: Rung | None = None

    @property
    def postponed(self) -> bool:
        """Sem degrau: postergar para depois da reunião (FR-020)."""
        return self.rung is None

    @property
    def reduced(self) -> bool:
        """O degrau escolhido não é o principal da escada."""
        return self.rung_index is not None and self.rung_index > 0

    def plain_reason(self) -> str | None:
        """Por que não foi o degrau principal, em linguagem comum (FR-066, FR-067).

        `None` quando **foi** o principal: aí não há o que explicar, e uma explicação
        onde não há queda de degrau só ensinaria o usuário a ignorar a linha.
        """
        if self.rung is None:
            return "nenhum degrau de transcrição era viável"
        if not self.reduced:
            return None
        if self.live and self.start_at > 0 and self.rung_index == self.start_at:
            return (
                "o passe ao vivo roda num degrau reduzido de propósito, para deixar o "
                "degrau principal livre para o passe definitivo"
            )
        if self.cuda_devices <= 0:
            return "nenhuma placa de vídeo visível — a transcrição rodou na CPU"
        if self.start_at > 0 and self.rung_index == self.start_at:
            return "uma tentativa anterior falhou por falta de memória de vídeo"
        if self.free_mib is None:
            return "não foi possível medir a memória livre da placa de vídeo"
        exigido = self.primary.vram_required_mib if self.primary else 0
        return (
            f"a placa tinha {self.free_mib} MiB de memória livre e o degrau principal "
            f"exige {exigido} MiB"
        )


def choose_rung(
    ladder: Sequence[Rung],
    *,
    live: bool,
    free_mib: int | None,
    cuda_devices: int,
    start_at: int = 0,
) -> Decision:
    """Desce a escada até achar um degrau viável. `rung is None` = postergar.

    Args:
        ladder: degraus em ordem de preferência, de `build_ladder`.
        live: verdadeiro para o passe ao vivo, que roda **durante** a chamada.
        free_mib: VRAM livre, ou `None` quando não foi possível medir.
        cuda_devices: GPUs visíveis ao `ctranslate2`.
        start_at: primeiro degrau a considerar. É como uma retentativa desce um degrau
            depois de uma falha de memória (T046).
    """
    motivos: list[str] = []
    principal = ladder[0] if ladder else None
    for indice, degrau in enumerate(ladder):
        if indice < start_at:
            # Dois motivos distintos levam a pular um degrau de cima, e confundi-los no
            # log faria a política de R-02 parecer uma falha de memória que não houve.
            causa = (
                "reservado ao passe definitivo (R-02)"
                if live
                else "pulado por retentativa anterior"
            )
            motivos.append(f"{degrau.name}: {causa}")
            continue
        if live and not degrau.live_capable:
            motivos.append(f"{degrau.name}: não serve ao passe ao vivo")
            continue
        if degrau.device == "cuda":
            if cuda_devices <= 0:
                motivos.append(f"{degrau.name}: nenhuma GPU visível")
                continue
            if free_mib is None:
                if live:
                    motivos.append(f"{degrau.name}: VRAM não medível e a chamada está em curso")
                    continue
                motivos.append(f"{degrau.name}: VRAM não medível, mas a reunião já acabou")
            elif free_mib < degrau.vram_required_mib:
                motivos.append(
                    f"{degrau.name}: {free_mib} MiB livres < {degrau.vram_required_mib} exigidos"
                )
                continue
        return Decision(
            rung=degrau,
            free_mib=free_mib,
            cuda_devices=cuda_devices,
            live=live,
            # A medição vai no registro sempre, e não só quando serve de motivo para
            # rejeitar um degrau (FR-065). Sem ela, uma escolha do primeiro degrau não
            # deixa rastro do estado da placa naquele instante — e foi precisamente esse
            # rastro que faltou para diagnosticar a sessão de 18/08 sem reconstituição.
            reason="; ".join(
                [
                    *motivos,
                    f"escolhido {degrau.describe()}",
                    f"medição: {_measurement(free_mib)}",
                ]
            ),
            rung_index=indice,
            start_at=start_at,
            primary=principal,
        )

    return Decision(
        rung=None,
        free_mib=free_mib,
        cuda_devices=cuda_devices,
        live=live,
        reason="; ".join(
            [
                *motivos,
                "nenhum degrau viável — postergando (FR-020)",
                f"medição: {_measurement(free_mib)}",
            ]
        ),
        start_at=start_at,
        primary=principal,
    )


def decide(settings: Any, *, live: bool, start_at: int = 0) -> Decision:
    """`build_ladder` + medição + `choose_rung`, com a decisão registrada no log."""
    decisao = choose_rung(
        build_ladder(settings),
        live=live,
        free_mib=free_vram_mib(),
        cuda_devices=cuda_device_count(),
        start_at=start_at,
    )
    log.info(
        "escada de transcrição (%s): %s",
        "ao vivo" if live else "definitivo",
        decisao.reason,
    )
    return decisao


# --- Carga do modelo ----------------------------------------------------------


def load_model(rung: Rung, *, local_files_only: bool = True) -> Any:
    """Instancia o `WhisperModel` do degrau. Prepara o `PATH` do cuBLAS antes (D-12).

    `local_files_only=True` por padrão e de propósito: baixar 1,5 GB de modelo no meio
    de uma reunião é o pior momento possível para descobrir que o cache está incompleto,
    e é também tráfego de rede que ninguém pediu. O `small` fica no cache exatamente por
    ser o degrau da escada (R-06) — quem o apaga descobre aqui, não sob pressão.
    """
    if rung.device == "cuda":
        estado = cuda_paths.ensure_cuda_path()
        if not estado.ok:
            log.warning("degrau %s pedido sem cuBLAS pronto: %s", rung.name, estado.describe())

    from faster_whisper import WhisperModel

    log.info("carregando modelo %s", rung.describe())
    modelo = WhisperModel(
        rung.model_id,
        device=rung.device,
        compute_type=rung.compute_type,
        cpu_threads=rung.cpu_threads,
        local_files_only=local_files_only,
    )
    if rung.device == "cuda":
        log.info("modelo carregado; VRAM livre agora: %s MiB", free_vram_mib())
    return modelo


# --- Transcrição --------------------------------------------------------------


@dataclass(frozen=True)
class TranscribeResult:
    """Trechos já no vocabulário de `merge.py`, mais o que interessa para o log."""

    segments: list[Segment]
    duration: float
    duration_after_vad: float
    language: str

    def tail(self, limit: int = 200) -> str:
        """Últimos `limit` caracteres do texto, para servir de contexto ao pedaço
        seguinte no passe ao vivo (D-10). Vazio quando não há trecho nenhum — e quem
        chama precisa converter isso em `None`, porque `initial_prompt=""` **não** é
        equivalente a `initial_prompt=None`."""
        if not self.segments:
            return ""
        return " ".join(trecho.text for trecho in self.segments)[-limit:].strip()


def transcribe(
    model: Any,
    audio: np.ndarray | str | Path,
    *,
    hotwords: str | None = None,
    initial_prompt: str | None = None,
    vad_filter: bool = False,
    word_timestamps: bool = False,
    hallucination_silence_threshold: float | None = None,
    time_offset: float = 0.0,
    on_segment: Callable[[Segment], None] | None = None,
) -> TranscribeResult:
    """Transcreve um vetor ou um arquivo, sempre em português e sempre local (FR-013).

    Args:
        audio: vetor float32 a 16 kHz, ou caminho. O caminho é decodificado por PyAV,
            que vem embutido no faster-whisper — serve tanto para `.wav` quanto para
            `.opus`, e é o que permite a `retranscrever` reaproveitar áudio já
            comprimido sem ffmpeg no sistema (D-13, FR-054).
        hotwords: glossário do usuário, já ajustado ao orçamento vigente (D-08). É
            reinjetado em **todas** as janelas, ao contrário do `initial_prompt`.
        initial_prompt: contexto de cauda do pedaço anterior, no passe ao vivo. Passar
            `""` **não** é equivalente a `None` — quem chama deve passar `None` quando
            não houver cauda.
        vad_filter: verdadeiro no passe definitivo. Além de melhorar o WER, é o que
            torna o prazo de SC-002 alcançável: são **duas** trilhas, ou seja 2 h de
            áudio para uma reunião de 1 h, e só pular o silêncio de cada uma traz o
            total de volta para perto da duração da reunião. [MEDIDO] duas trilhas
            sintéticas de 96 s com seis turnos cada: 7,6 s com o filtro contra 17,9 s
            sem ele, 2,3× mais rápido.
        word_timestamps: **ligado à força quando `vad_filter` está ligado**, e não é
            preferência. [MEDIDO] na mesma amostra, com o filtro e sem palavras o erro
            máximo de marcação de tempo foi de **11,5 s** — o tamanho de um intervalo de
            silêncio; com palavras, **0,3 s**. A causa está em
            `restore_speech_timestamps`: sem palavras ele mapeia `start` e `end` de cada
            trecho **independentemente** pela lista de blocos de fala, e um `start` que
            caia poucos centésimos antes da fronteira recebe o deslocamento do bloco
            anterior, saltando o silêncio inteiro. Com palavras, cada uma é resolvida
            pelo **ponto médio**, e o salto deixa de ser possível. Um erro desse tamanho
            inverteria turnos na mescla das duas trilhas e quebraria FR-015. O custo
            medido é nulo: 7,6 s contra 7,8 s, dentro do ruído.
        hallucination_silence_threshold: desligado por padrão. Agora está **disponível**
            de graça, já que exige `word_timestamps` e o passe definitivo o liga de
            qualquer forma — mas continua desligado até T089 medir: a proteção contra
            alucinação em silêncio pode descartar fala real, e trocar um risco por outro
            sem medição não é decisão, é aposta.
        time_offset: somado a `start`/`end` de cada trecho. É como um pedaço lido a
            partir de um cursor no WAV volta para o eixo da trilha.
        on_segment: chamado a cada trecho, à medida que o gerador é consumido. É o que
            alimenta o `TRANSCREVENDO 00:03:10 de 01:02:44` do tooltip sem esperar o
            arquivo inteiro terminar.

    Returns:
        Trechos ordenados, no eixo da trilha.
    """
    if isinstance(audio, np.ndarray):
        vetor = np.asarray(audio, dtype=np.float32)
        if vetor.size == 0:
            return TranscribeResult(
                segments=[], duration=0.0, duration_after_vad=0.0, language="pt"
            )
        entrada: Any = vetor
    else:
        entrada = str(audio)

    # O acoplamento é obrigatório, não conveniência: `vad_filter` sem `word_timestamps`
    # produz marcação de tempo errada em até um intervalo de silêncio inteiro (medido em
    # 11,5 s), de graça. Ver o parâmetro `word_timestamps` na docstring.
    word_timestamps = word_timestamps or vad_filter

    parametros: dict[str, Any] = {
        "language": "pt",  # nunca detecção automática (D-09, FR-017)
        "condition_on_previous_text": False,  # duplicações no AMI: 131 → 75 (D-10)
        "beam_size": 5,
        "vad_filter": vad_filter,
        "word_timestamps": word_timestamps,
    }
    if hotwords:
        parametros["hotwords"] = hotwords
    if initial_prompt:
        parametros["initial_prompt"] = initial_prompt
    if hallucination_silence_threshold is not None:
        if not word_timestamps:
            raise ValueError(
                "hallucination_silence_threshold exige word_timestamps=True — sem isso o "
                "faster-whisper ignora o parâmetro em silêncio"
            )
        parametros["hallucination_silence_threshold"] = hallucination_silence_threshold
    if vad_filter:
        from faster_whisper.vad import VadOptions

        parametros["vad_parameters"] = VadOptions(
            min_silence_duration_ms=DEFINITIVE_MIN_SILENCE_MS,
            speech_pad_ms=DEFINITIVE_SPEECH_PAD_MS,
        )

    trechos, info = model.transcribe(entrada, **parametros)

    # `transcribe()` devolve um **gerador**: sem consumir, nada é computado e nenhum
    # erro de cuBLAS aparece. É precisamente a armadilha de D-12.
    segmentos: list[Segment] = []
    for bruto in trechos:
        trecho = Segment(
            start=float(bruto.start) + time_offset,
            end=float(bruto.end) + time_offset,
            text=bruto.text.strip(),
        )
        segmentos.append(trecho)
        if on_segment is not None:
            on_segment(trecho)

    duracao = float(getattr(info, "duration", 0.0) or 0.0)
    apos_vad = float(getattr(info, "duration_after_vad", duracao) or duracao)
    log.info(
        "transcritos %d trecho(s) de %.1f s de áudio (%.1f s após VAD)",
        len(segmentos),
        duracao,
        apos_vad,
    )
    return TranscribeResult(
        segments=segmentos,
        duration=duracao,
        duration_after_vad=apos_vad,
        language=str(getattr(info, "language", "pt") or "pt"),
    )


def read_wav_mono(path: Path, *, start_frame: int = 0, frames: int | None = None) -> np.ndarray:
    """Lê PCM16 mono de um WAV **em crescimento**, a partir de `start_frame`.

    Reabrir o arquivo a cada leitura é deliberado: `wave.writeframes()` reescreve os
    tamanhos declarados a cada chamada (D-03), então cada abertura vê o total atual. Um
    handle mantido aberto congelaria `nframes` no valor do momento da abertura, e o
    passe ao vivo nunca veria o áudio novo.
    """
    import wave

    with wave.open(str(path), "rb") as arquivo:
        if arquivo.getsampwidth() != 2:
            raise ValueError(f"{path.name}: esperado PCM16, veio {arquivo.getsampwidth() * 8} bits")
        canais = arquivo.getnchannels()
        total = arquivo.getnframes()
        inicio = max(0, min(start_frame, total))
        disponivel = total - inicio
        quantidade = disponivel if frames is None else min(frames, disponivel)
        if quantidade <= 0:
            return np.empty(0, dtype=np.float32)
        arquivo.setpos(inicio)
        bruto = arquivo.readframes(quantidade)

    amostras = np.frombuffer(bruto, dtype="<i2").astype(np.float32) / 32768.0
    if canais > 1:  # não deveria ocorrer: gravamos mono (D-02)
        amostras = amostras.reshape(-1, canais).mean(axis=1)
    return amostras


def wav_frame_count(path: Path) -> int:
    """Frames já gravados. Zero se o arquivo não existe ou está ilegível."""
    import wave

    try:
        with wave.open(str(path), "rb") as arquivo:
            return arquivo.getnframes()
    except (OSError, EOFError, wave.Error) as erro:
        log.debug("não foi possível ler o cabeçalho de %s: %s", path, erro)
        return 0


def wav_seconds(path: Path) -> float:
    """Duração em segundos a partir do cabeçalho, sem ler o áudio."""
    import wave

    try:
        with wave.open(str(path), "rb") as arquivo:
            taxa = arquivo.getframerate() or SAMPLE_RATE
            return arquivo.getnframes() / taxa
    except (OSError, EOFError, wave.Error):
        return 0.0
