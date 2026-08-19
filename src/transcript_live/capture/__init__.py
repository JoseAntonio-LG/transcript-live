"""Captura de áudio: resolução de dispositivos, gravação e verificação de sinal.

As duas trilhas (`mic` e `system`) são gravadas em arquivos separados e **nunca**
mescladas (FR-001). O loopback é tap no pipeline do SO, então funciona com fone de
ouvido (FR-002).

**Este módulo estabelece o apartamento COM do processo, e a ordem é medida.**
`soundcard` e `pycaw` só coexistem em duas ordens; as outras duas falham no import:

| Ordem | Resultado medido nesta máquina |
|---|---|
| `sys.coinit_flags = 0` → `soundcard` → `pycaw` | **funciona** ← esta |
| `pycaw` → `soundcard`, sem a flag | funciona |
| `soundcard` → `pycaw`, sem a flag | `OSError -2147417850` (não é possível alterar o modo de thread) |
| `sys.coinit_flags = 0` → `pycaw` → `soundcard` | `RuntimeError: Error 0x100000001` na soundcard |

A causa é conhecida: a `soundcard` põe o processo em MTA (issue #182, citada em
D-02) e o `comtypes` inicializa COM em STA por padrão. Deixar o processo **inteiro**
em MTA é o que impede que a ordem de import de um módulo novo volte a quebrar isto —
e é por isso que a flag e o import da `soundcard` moram no `__init__` do pacote, e
não em cada submódulo: importar qualquer coisa daqui já garante a ordem.
"""

from __future__ import annotations

import sys

_COINIT_MULTITHREADED = 0

if not hasattr(sys, "coinit_flags"):
    sys.coinit_flags = _COINIT_MULTITHREADED  # type: ignore[attr-defined]
elif sys.coinit_flags != _COINIT_MULTITHREADED:  # type: ignore[attr-defined]
    # Alguém já fixou outro apartamento. Não sobrescrevemos — mudar isto depois de
    # `comtypes` carregado não tem efeito e mascararia a causa real da falha.
    import warnings

    warnings.warn(
        f"sys.coinit_flags já valia {sys.coinit_flags!r}; "  # type: ignore[attr-defined]
        "a captura espera COINIT_MULTITHREADED (0). Se pycaw ou soundcard falharem "
        "no import, é aqui que a investigação começa.",
        RuntimeWarning,
        stacklevel=2,
    )

# Import deliberadamente eager e deliberadamente antes de qualquer `comtypes`.
# Não remova: a ausência dele reintroduz a falha da terceira linha da tabela.
import soundcard as _soundcard  # noqa: E402,F401
