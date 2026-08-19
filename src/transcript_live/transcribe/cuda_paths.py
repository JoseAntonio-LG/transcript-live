"""Localiza o cuBLAS e o põe no `PATH` **antes** de qualquer transcrição (D-12).

Três armadilhas medidas na pesquisa, cada uma capaz de custar horas:

1. **`os.add_dll_directory()` não funciona aqui.** Contraria o conselho padrão da
   internet, e a razão é concreta: o `cublas_stub.cc` do `ctranslate2` chama
   `LoadLibraryA` puro, cuja ordem de busca inclui o `PATH` do processo mas **não**
   os diretórios registrados por `AddDllDirectory`. O que funciona é `PATH`,
   `CUDA_PATH` ou `ctypes.CDLL` com caminho absoluto.
2. **`cublas64_12.dll` sozinho não basta** — `cublasLt64_12.dll` também é
   necessária. Uma verificação que só procurasse a primeira daria falso positivo.
3. **`import ctranslate2` e `get_cuda_device_count()` funcionam sem cuBLAS.** Nada
   aqui prova que a transcrição vai rodar; a prova é transcrever de verdade, que é
   o passo 7 de `verificar` (`diagnostics.py`).

As DLLs ficam em `site-packages\\nvidia\\cublas\\bin` — **não** em `lib`, que é onde
o snippet Linux do README do faster-whisper manda olhar.

Nada aqui levanta exceção: um ambiente sem cuBLAS é um ambiente que transcreve na
CPU (a escada de degradação de `engine.py` trata disso), não um ambiente quebrado.
"""

from __future__ import annotations

import importlib.util
import os
import sysconfig
import threading
from dataclasses import dataclass
from pathlib import Path

from ..logging_setup import get_logger

log = get_logger("transcribe.cuda_paths")

#: As duas — e só as duas — DLLs NVIDIA que o `ctranslate2` 4.8.1 referencia, além
#: do próprio driver (`nvcuda.dll`). Compilado com `-DWITH_CUDNN=OFF` desde a 4.6.3,
#: então cuDNN, cudart, nvrtc e cufft não entram na conta (D-12).
REQUIRED_DLLS = ("cublas64_12.dll", "cublasLt64_12.dll")

#: Subcaminho a partir da raiz do pacote `nvidia.cublas`. No Windows é `bin`.
_BIN_SUBDIR = "bin"

_lock = threading.Lock()
_cache: CudaPaths | None = None


@dataclass(frozen=True)
class CudaPaths:
    """Resultado da preparação do ambiente CUDA. `ok` não promete que a GPU funciona."""

    bin_dir: Path | None
    found: tuple[str, ...] = ()
    missing: tuple[str, ...] = ()
    path_prepended: bool = False

    @property
    def ok(self) -> bool:
        """As duas DLLs existem e o diretório está no `PATH`.

        Deliberadamente **não** significa "a GPU vai funcionar": o driver pode ser
        antigo, a VRAM pode estar cheia, e o erro de cuBLAS só aparece no primeiro
        `transcribe()` de verdade (D-12).
        """
        return self.bin_dir is not None and not self.missing

    def describe(self) -> str:
        if self.bin_dir is None:
            return (
                "cuBLAS não encontrado: o pacote nvidia-cublas-cu12 não está instalado. "
                "Instale com `pip install --no-deps nvidia-cublas-cu12` — o --no-deps "
                "evita ~186 MB de nvrtc que não é usado (D-12). Sem ele a transcrição "
                "roda só na CPU."
            )
        if self.missing:
            return (
                f"cuBLAS incompleto em {self.bin_dir}: falta {', '.join(self.missing)}. "
                "As duas DLLs são necessárias — cublas64_12.dll sozinha não basta (D-12)."
            )
        return f"cuBLAS pronto em {self.bin_dir} ({', '.join(self.found)})"


def cublas_bin_dir() -> Path | None:
    """Descobre `.../nvidia/cublas/bin`, ou `None` se o pacote não estiver instalado.

    `find_spec` primeiro porque é o caminho que respeita venv, `--target` e
    instalação por usuário sem precisar adivinhar nada. `nvidia` é um pacote de
    namespace, então o spec traz `submodule_search_locations` em vez de `origin`.
    A varredura de `purelib`/`platlib` é a rede de segurança para o caso de o
    namespace não resolver.
    """
    try:
        spec = importlib.util.find_spec("nvidia.cublas")
    except (ImportError, ValueError):  # namespace parcial ou sys.path esquisito
        spec = None

    candidatos: list[Path] = []
    if spec is not None and spec.submodule_search_locations:
        candidatos.extend(Path(local) / _BIN_SUBDIR for local in spec.submodule_search_locations)

    for chave in ("purelib", "platlib"):
        raiz = sysconfig.get_paths().get(chave)
        if raiz:
            candidatos.append(Path(raiz) / "nvidia" / "cublas" / _BIN_SUBDIR)

    for candidato in candidatos:
        if candidato.is_dir():
            return candidato
    return None


def _prepend_path(bin_dir: Path) -> bool:
    """Prefixa `bin_dir` no `PATH` do processo. Falso se já estava lá.

    Prefixar, e não anexar: se houver outra `cublas64_12.dll` no `PATH` (uma
    instalação de CUDA Toolkit antiga, por exemplo), queremos a nossa, cuja versão
    casa com este `ctranslate2`.
    """
    alvo = str(bin_dir)
    atual = os.environ.get("PATH", "")
    partes = [p for p in atual.split(os.pathsep) if p]
    if partes and os.path.normcase(partes[0]) == os.path.normcase(alvo):
        return False
    restantes = [p for p in partes if os.path.normcase(p) != os.path.normcase(alvo)]
    os.environ["PATH"] = os.pathsep.join([alvo, *restantes])
    return True


def ensure_cuda_path(*, force: bool = False) -> CudaPaths:
    """Prepara o ambiente para o cuBLAS. Idempotente, e chamável de qualquer thread.

    Precisa rodar **antes** de instanciar o `WhisperModel` — o `LoadLibraryA`
    acontece na primeira operação de GPU, e mudar o `PATH` depois não tem efeito
    sobre uma DLL que já falhou em carregar.

    Args:
        force: refaz a descoberta ignorando o cache. Usado por `verificar`, que
            precisa relatar o estado atual mesmo já tendo sido chamado antes.
    """
    global _cache
    with _lock:
        if _cache is not None and not force:
            return _cache

        bin_dir = cublas_bin_dir()
        if bin_dir is None:
            resultado = CudaPaths(bin_dir=None)
            log.warning("%s", resultado.describe())
            _cache = resultado
            return resultado

        presentes = tuple(nome for nome in REQUIRED_DLLS if (bin_dir / nome).is_file())
        ausentes = tuple(nome for nome in REQUIRED_DLLS if nome not in presentes)
        prefixado = _prepend_path(bin_dir)

        resultado = CudaPaths(
            bin_dir=bin_dir,
            found=presentes,
            missing=ausentes,
            path_prepended=prefixado,
        )
        if resultado.ok:
            log.info("%s%s", resultado.describe(), " (PATH prefixado)" if prefixado else "")
        else:
            log.warning("%s", resultado.describe())
        _cache = resultado
        return resultado
