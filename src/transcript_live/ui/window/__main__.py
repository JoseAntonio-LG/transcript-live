"""Ponto de entrada do processo da janela (T012, RJ-03).

**O log em arquivo é a primeira instrução do processo**, antes do Tk e antes de qualquer
outro módulo do projeto. A razão é a mesma de `__main__.py` do pacote (FR-056): sob
`pythonw.exe` não existe console, `sys.stderr` é `None`, e uma exceção aqui desapareceria
sem deixar rastro — o usuário veria apenas uma janela que não abriu. Como este é outro
processo, ele recebe **arquivo próprio** (`transcript-live-janela.log`): dois
`RotatingFileHandler` no mesmo arquivo quebram a rotação no Windows (ver
`logging_setup.default_log_path`).

`report_callback_exception` do Tk é instalado apontando para o mesmo log. Sem ele, uma
exceção dentro de um callback de widget seria impressa num `stderr` que não existe, e a
janela continuaria de pé sem que ninguém soubesse por que parou de responder.

`PER_MONITOR_AWARE_V2` é declarado **antes** do `Tk()`: depois é tarde, porque a
consciência de DPI do processo é fixada na criação da primeira janela (J-09).
"""

from __future__ import annotations

#: Sai com este código quando o Tk não sobe — tipicamente Tcl/Tk ausente. O contrato
#: prevê "processo sai com código próprio"; o núcleo segue por ícone e atalhos (FR-127).
EXIT_NO_TK = 70

#: Sai com este código quando o canal com o núcleo já estava quebrado na partida.
EXIT_NO_CORE = 71


def window_main(conn, prefs, app_name: str = "Transcript.Live") -> int:  # noqa: ANN001
    """Alvo do `spawn`. Precisa ser função de módulo para o `pickle` encontrá-la.

    Args:
        conn: a ponta do filho do `Pipe` duplex. O pai já fechou a **dele** (J-03).
        prefs: `app.prefs.WindowPrefs` lido pelo núcleo. A janela nunca lê nem escreve
            disco — ela recebe as preferências e devolve as mudanças por comando.
        app_name: título da janela. É por ele que o bloco H do quickstart localiza o
            processo para matá-lo à força.
    """
    from ...logging_setup import get_logger, install_excepthook, setup_logging

    caminho_log = setup_logging()
    install_excepthook()
    log = get_logger("ui.window")
    log.info("processo da janela iniciado; log em %s", caminho_log)

    from .channel import WindowChannel

    canal = WindowChannel(conn)

    try:
        from .win32 import set_dpi_awareness

        # Antes do `Tk()`. Não reordene (J-09).
        set_dpi_awareness()

        from .panel import Panel

        painel = Panel(canal, prefs, app_name=app_name)
    except ImportError:
        log.exception(
            "a janela não pôde subir (Tcl/Tk indisponível?). O aplicativo segue "
            "funcionando pelo ícone e pelos atalhos (FR-127)"
        )
        canal.close()
        return EXIT_NO_TK
    except Exception:
        log.exception("a janela não pôde ser construída")
        canal.close()
        return EXIT_NO_TK

    try:
        painel.run()
    except Exception:
        log.exception("o laço da janela terminou por exceção")
        return EXIT_NO_TK
    finally:
        canal.close()
        log.info("processo da janela encerrado")
    return 0
