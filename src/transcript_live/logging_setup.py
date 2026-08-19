"""Log rotativo em arquivo — a única forma de diagnosticar sob `pythonw.exe`.

Este módulo é importado **antes de qualquer outro módulo do projeto** (FR-056,
D-17). Sob `pythonw.exe` não existe console: `sys.stdout` e `sys.stderr` são
`None`, não há `Ctrl+C`, e um traceback não impresso é um traceback perdido. Se o
log não estiver de pé antes da primeira falha possível, ela desaparece.

Duas proibições valem para tudo que passa por aqui (FR-057):

1. **O segredo do Notion nunca é registrado.** `config.py` chama
   `register_secret()` ao ler o token, e o filtro troca qualquer ocorrência dele
   por `***` — inclusive quando alguém o interpola numa mensagem por descuido.
2. **Texto de transcrição nunca é registrado.** Isso não tem como ser garantido
   mecanicamente: é regra de código. O log registra *quantos* trechos, *quantos*
   segundos, *qual* etapa — nunca o que foi dito. A auditoria de T084 varre
   `data/logs/` procurando violação.
"""

from __future__ import annotations

import logging
import logging.handlers
import os
import re
import sys
import threading
import warnings
from pathlib import Path
from types import TracebackType

# Raiz do projeto: este arquivo é `<raiz>/src/transcript_live/logging_setup.py`.
# Resolvido aqui, e não em `config.py`, porque o log sobe antes da configuração e
# não pode depender dela. `config.py` importa esta constante — a dependência corre
# num sentido só.
_ENV_HOME = "TRANSCRIPT_LIVE_HOME"
PROJECT_ROOT = Path(os.environ.get(_ENV_HOME) or Path(__file__).resolve().parents[2])

DATA_DIR = PROJECT_ROOT / "data"
LOG_DIR = DATA_DIR / "logs"
LOG_PATH = LOG_DIR / "transcript-live.log"

#: 2 MB por arquivo, 5 arquivos. Uma sessão de 3 h com log em INFO fica na casa
#: das centenas de KB — cabe o histórico de várias semanas.
MAX_BYTES = 2_000_000
BACKUP_COUNT = 5

_LOG_FORMAT = "%(asctime)s %(levelname)-7s [%(threadName)s] %(name)s: %(message)s"
_REDACTED = "***"

_lock = threading.Lock()
_configured = False
_destination: Path | None = None


class RedactingFilter(logging.Filter):
    """Troca segredos registrados por ``***`` antes de o registro chegar ao disco.

    Age sobre a mensagem já formatada, e não sobre os argumentos, porque o
    descuido típico é justamente a interpolação: ``log.error(f"falhou: {token}")``.
    Um filtro que só olhasse ``record.args`` não pegaria esse caso.
    """

    def __init__(self) -> None:
        super().__init__()
        self._secrets: set[str] = set()
        self._secrets_lock = threading.Lock()

    def register_secret(self, value: str | None) -> None:
        """Passa a redigir ``value``. Valores curtos demais são ignorados.

        O corte em 8 caracteres evita que um token vazio ou um placeholder de
        exemplo transforme o log inteiro em asteriscos.
        """
        if not value or len(value) < 8:
            return
        with self._secrets_lock:
            self._secrets.add(value)

    def filter(self, record: logging.LogRecord) -> bool:
        with self._secrets_lock:
            secrets = tuple(self._secrets)
        if not secrets:
            return True
        try:
            message = record.getMessage()
        except Exception:  # pragma: no cover — mensagem malformada não pode matar o log
            return True
        redacted = message
        for secret in secrets:
            if secret in redacted:
                redacted = redacted.replace(secret, _REDACTED)
        if redacted != message:
            record.msg = redacted
            record.args = ()
        return True


_redacting_filter = RedactingFilter()


def register_secret(value: str | None) -> None:
    """Registra um segredo para redação em todo o log (FR-051, FR-057)."""
    _redacting_filter.register_secret(value)


def default_log_path() -> Path:
    """`transcript-live.log` no processo principal, `transcript-live-<processo>.log` num filho.

    **Dois processos não podem compartilhar um `RotatingFileHandler`.** A rotação
    renomeia o arquivo base, e no Windows renomear um arquivo que outro processo
    mantém aberto falha com `PermissionError` — o log pararia de rotacionar em
    silêncio (o `handleError` do logging escreve em `sys.stderr`, que sob
    `pythonw.exe` é `None`) e cresceria sem limite. Como a transcrição roda em
    **processo separado** por exigência de D-17, cada um recebe seu arquivo.

    A detecção é pelo **nome do processo**, e não por `parent_process()`. Medido: com
    `spawn`, o filho importa o módulo principal dentro de `spawn.prepare()`, que
    ajusta `current_process().name` **antes** do import mas define
    `_parent_process` só depois, em `_bootstrap`. Como o log sobe no import — tem
    de subir antes de qualquer falha possível (FR-056) —, `parent_process()` ainda
    devolve `None` naquele instante e o filho acabaria no arquivo do pai.

    O `import multiprocessing` é local para não pesar no caminho crítico.
    """
    try:
        import multiprocessing

        processo = multiprocessing.current_process()
        if processo.name != "MainProcess" or multiprocessing.parent_process() is not None:
            nome = re.sub(r"[^A-Za-z0-9_.-]+", "-", processo.name)
            return LOG_DIR / f"transcript-live-{nome.lower()}.log"
    except Exception:  # pragma: no cover — sem multiprocessing, o padrão serve
        pass
    return LOG_PATH


def setup_logging(level: int = logging.INFO, *, log_path: Path | None = None) -> Path:
    """Põe o log de pé. Idempotente — chamar de novo não duplica handlers.

    Devolve o caminho do arquivo de log, que é o que se mostra ao usuário quando
    algo dá errado e não há console para contar a história.
    """
    global _configured, _destination
    with _lock:
        if _configured:
            # O destino real, não um recalculado: devolver algo diferente do arquivo
            # que os handlers estão usando mandaria o usuário procurar no lugar errado.
            return _destination or log_path or default_log_path()

        destination = log_path or default_log_path()
        _destination = destination
        destination.parent.mkdir(parents=True, exist_ok=True)

        handler = logging.handlers.RotatingFileHandler(
            destination,
            maxBytes=MAX_BYTES,
            backupCount=BACKUP_COUNT,
            encoding="utf-8",
        )
        handler.setFormatter(logging.Formatter(_LOG_FORMAT))
        handler.addFilter(_redacting_filter)

        root = logging.getLogger()
        root.setLevel(level)
        root.addHandler(handler)

        # Console só quando existe um. Sob `pythonw.exe`, `sys.stderr` é None e um
        # StreamHandler apontando para lá derruba o processo na primeira mensagem.
        if sys.stderr is not None:
            console = logging.StreamHandler(sys.stderr)
            console.setFormatter(logging.Formatter(_LOG_FORMAT))
            console.addFilter(_redacting_filter)
            root.addHandler(console)

        # Avisos do módulo `warnings` viram registros de log: sem console, é a única
        # forma de vê-los. `simplefilter("always")` é deliberado — o default agrupa
        # por (mensagem, módulo, linha) e mostraria **uma vez** o aviso de
        # descontinuidade da soundcard, que precisamos contar toda vez que ocorre
        # (D-02). Ruído extra aqui custa linhas num arquivo local; perder o sinal de
        # glitch de captura custa a atribuição de fala de uma reunião.
        warnings.simplefilter("always")
        logging.captureWarnings(True)

        _configured = True
        return destination


def install_excepthook(logger: logging.Logger | None = None) -> None:
    """Manda exceções não tratadas para o log, na thread principal e nas outras.

    Sob `pythonw.exe` o traceback padrão vai para um `sys.stderr` inexistente e
    some. Sem isto, uma falha na thread de captura seria indistinguível de uma
    gravação que simplesmente parou (D-23, FR-056).
    """
    log = logger or logging.getLogger("transcript_live")

    def _hook(
        exc_type: type[BaseException],
        exc: BaseException,
        tb: TracebackType | None,
    ) -> None:
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc, tb)
            return
        log.critical("exceção não tratada", exc_info=(exc_type, exc, tb))

    def _thread_hook(args: threading.ExceptHookArgs) -> None:
        if issubclass(args.exc_type, SystemExit):
            return
        log.critical(
            "exceção não tratada na thread %s",
            args.thread.name if args.thread else "?",
            exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
        )

    sys.excepthook = _hook
    threading.excepthook = _thread_hook


def get_logger(name: str) -> logging.Logger:
    """Logger do projeto. Use nomes hierárquicos: ``capture.recorder``, etc."""
    return logging.getLogger(f"transcript_live.{name}" if name else "transcript_live")
