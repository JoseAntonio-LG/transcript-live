"""Ponto de entrada do atalho `.lnk` sob `pythonw.exe` (T017, D-23, FR-056).

Um `.lnk` fixado na barra de tarefas apontando para
`.venv\\Scripts\\pythonw.exe run.py`, com "Executar: Minimizada". Zero build, zero
packaging, um clique — e o ícone de bandeja **é** a interface (SC-001).

Por que este arquivo existe em vez de o atalho chamar `python -m transcript_live`:
sob `pythonw.exe` não há console, então **não há stderr para onde um traceback possa
ir**. Um erro de import, um `settings.toml` corrompido ou uma exceção antes de o log
subir desapareceriam sem deixar rastro, e o usuário veria apenas um clique que não fez
nada. Aqui tudo é embrulhado num `try/except` que grava em arquivo — inclusive as
falhas anteriores ao próprio log, com o `traceback` cru como último recurso.

Rejeitado: Tarefa Agendada (a opção "executar estando o usuário conectado ou não" roda
na sessão 0 e **quebra o ícone de bandeja**), `shell:startup` (residente sempre, com
handle de microfone aberto), e PyInstaller (30–60 s de build e falsos positivos de
antivírus em exe não assinado).

Procedimento completo do atalho: `docs/atalho.md`.
"""

from __future__ import annotations

import sys
from pathlib import Path

# Layout src/ sem instalação editável: o atalho aponta para este arquivo, e é aqui que
# `src/` entra no caminho de import.
_RAIZ = Path(__file__).resolve().parent
_SRC = _RAIZ / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))


def _registrar_falha_de_emergencia(erro: BaseException) -> None:
    """Último recurso: escreve o traceback num arquivo sem depender do log do projeto.

    Chamado quando a falha aconteceu **antes** de `logging_setup` funcionar — por
    exemplo, um erro de import. Sem isto, esse caso específico seria invisível.
    """
    import datetime
    import traceback

    destino = _RAIZ / "data" / "logs" / "crash.log"
    try:
        destino.parent.mkdir(parents=True, exist_ok=True)
        with destino.open("a", encoding="utf-8") as handle:
            handle.write(f"\n===== {datetime.datetime.now().isoformat()} =====\n")
            traceback.print_exception(type(erro), erro, erro.__traceback__, file=handle)
    except Exception:
        pass  # não há mais nada a fazer: sem console e sem disco


def main() -> int:
    try:
        from transcript_live.__main__ import main as despachar
    except BaseException as erro:  # noqa: BLE001 — inclui SyntaxError e ImportError
        _registrar_falha_de_emergencia(erro)
        return 1

    try:
        return despachar()
    except SystemExit as saida:  # argparse chama sys.exit em --help e em erro de uso
        return int(saida.code or 0)
    except BaseException as erro:  # noqa: BLE001
        try:
            from transcript_live.logging_setup import get_logger

            get_logger("run").critical("falha não tratada em run.py", exc_info=erro)
        except Exception:
            pass
        _registrar_falha_de_emergencia(erro)
        return 1


if __name__ == "__main__":
    codigo = main()
    try:
        from transcript_live.__main__ import hard_exit

        hard_exit(codigo)
    except Exception:
        # Se nem o `hard_exit` está disponível, sair pelo caminho normal ainda é melhor
        # que ficar pendurado.
        sys.exit(codigo)
