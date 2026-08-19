"""Ponto de entrada e despacho de subcomandos (T016, contracts/cli.md).

**A primeira instrução do processo é levantar o log em arquivo.** Sob `pythonw.exe`
não existe console: sem isso, qualquer falha antes da bandeja aparecer seria
invisível (FR-056, D-17).

**Iniciar gravação não pede nenhum dado** — sem título, sem participantes, sem
formulário (FR-003). Um argumento vazio já é o comando completo.

**A saída é explícita, e isso é medido.** Com a pilha completa carregada (soundcard em
MTA + pycaw + MMNotificationClient + pystray + windows-toasts + gravador), a
finalização do CPython estoura `0xC0000005` de forma determinística — 4 execuções em 4.
Com `logging.shutdown()` + flush + `os._exit(code)`, 4 em 4 saem com o código certo.
Como os códigos 0–5 de contracts/cli.md são a interface do programa, ele **precisa**
sair por `hard_exit`.
"""

from __future__ import annotations

# Antes de tudo. Não reordene: os imports do projeto vêm depois do log de pé.
from .logging_setup import get_logger, install_excepthook, setup_logging

LOG_PATH = setup_logging()
install_excepthook()

import argparse  # noqa: E402
import logging  # noqa: E402
import os  # noqa: E402
import sys  # noqa: E402
import threading  # noqa: E402
from pathlib import Path  # noqa: E402

from .config import ConfigError, Settings, load_settings  # noqa: E402
from .diagnostics import (  # noqa: E402
    EXIT_ALREADY_RECORDING,
    EXIT_CONFIG,
    EXIT_NO_DEVICE,
    EXIT_NOTION,
    EXIT_OK,
    EXIT_TRANSCRIPTION,
    run_checks,
    verificar,
)
from .session import (  # noqa: E402
    Command,
    InstanceLock,
    RecordingAlreadyActive,
    SessionController,
    SessionRecord,
    SessionState,
    SignalVerdict,
    TrackSource,
    iter_sessions,
    recover_interrupted_sessions,
)

log = get_logger("main")

PROGRAMA = "transcript_live"


# --- saída --------------------------------------------------------------------


def hard_exit(code: int) -> None:
    """Encerra o processo com o código pedido, sem passar pela finalização do CPython.

    Não é atalho por preguiça: a finalização normal com a pilha de áudio/COM carregada
    estoura access violation de forma reprodutível nesta máquina, e um `0xC0000005`
    apagaria o código de saída que o contrato promete. Tudo que precisa ser gravado já
    foi: `session.json` é escrito com `fsync` + rename atômico, e os WAVs também.
    """
    try:
        sys.stdout.flush()
    except Exception:  # pragma: no cover
        pass
    try:
        sys.stderr.flush()
    except Exception:  # pragma: no cover
        pass
    logging.shutdown()
    os._exit(code)


def configure_console() -> None:
    """Força UTF-8 na saída, com substituição em vez de exceção.

    Sem isto, no Windows a saída redirecionada assume cp1252 e **qualquer** caractere
    fora dela levanta `UnicodeEncodeError`. Medido: o relatório de `verificar` sumia
    inteiro por causa de um `≥` — a exceção caía no fallback de `_print` e o texto ia só
    para o log, então o comando parecia não imprimir nada. `errors="replace"` garante que
    um console legado mostre um caractere trocado em vez de perder o relatório.
    """
    for fluxo in (sys.stdout, sys.stderr):
        if fluxo is None:
            continue
        try:
            fluxo.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError, ValueError):  # pragma: no cover
            pass


def _print(texto: str) -> None:
    """Escreve no console quando existe um. Sob `pythonw.exe` só o log recebe."""
    if sys.stdout is not None:
        try:
            print(texto)
            return
        except Exception:  # pragma: no cover — rede de segurança de configure_console
            pass
    log.info(texto)


# --- o residente: `janela` (padrão) e `gravar` ---------------------------------


def _nascer_sessao(settings: Settings, notifier):  # noqa: ANN201 — app.supervisor.StartedSession
    """Faz nascer uma sessão e o controlador dela. É o corpo do antigo `cmd_gravar`.

    Vive numa função própria porque agora existem **dois** momentos em que uma sessão pode
    nascer — o botão da janela e o subcomando `gravar` —, e os dois passam por aqui. O
    supervisor recebe isto como colaborador injetado, o que também é o que torna a máquina de
    estados dele testável sem áudio, sem placa e sem janela.

    Raises:
        NoDeviceAvailable: nenhum dispositivo utilizável. Em `janela` **não é erro**
            (FR-103); em `gravar` vira código de saída 2 (contracts/cli.md).
    """
    from .app.supervisor import NoDeviceAvailable, StartedSession
    from .capture import platform_detect, signal_check
    from .capture.devices import NoUsableDevice, resolve_devices
    from .capture.recorder import DualRecorder

    try:
        dispositivos = resolve_devices()
    except NoUsableDevice as erro:
        raise NoDeviceAvailable(str(erro)) from erro

    sessao = SessionRecord.create()
    gravador = DualRecorder(sessao, devices=dispositivos)

    # A sonda de plataforma custa ~1,5 s de janela e roda numa thread própria, para
    # não travar o laço de controle. Ela termina bem antes dos 5 s da verificação
    # de sinal, que é quem consome o resultado (D-05, D-06).
    plataforma: dict[str, object] = {}

    def _sondar_plataforma() -> None:
        plataforma["probe"] = platform_detect.probe()

    threading.Thread(target=_sondar_plataforma, name="plataforma", daemon=True).start()

    def signal_probe() -> SignalVerdict | None:
        janelas = gravador.signal_windows()
        if janelas is None:
            return None
        sonda = plataforma.get("probe")
        if sonda is None:
            return None  # a sonda de plataforma ainda não terminou; tenta no próximo tique
        aviso = signal_check.evaluate(
            mic=janelas[TrackSource.MIC],
            system=janelas[TrackSource.SYSTEM],
            meeting_active=bool(getattr(sonda, "meeting_active", False)),
        )
        return SignalVerdict(warning=aviso)

    # A transcrição roda em **processo separado**: o Whisper segura o GIL em rajadas
    # e derrubaria frames de áudio numa thread, e um estouro de VRAM não pode matar o
    # gravador (D-17, FR-053, SC-005).
    from .archive.archiver import Archiver
    from .transcribe.worker import TranscriptionWorker

    controlador = SessionController(
        session=sessao,
        settings=settings,
        recorder=gravador,
        notifier=notifier,
        signal_probe=signal_probe,
        platform_probe=lambda: getattr(plataforma.get("probe"), "platform", None),
        transcriber=TranscriptionWorker(sessao, settings),
        # `None` quando o Notion não está configurado, e isso é caminho legítimo:
        # FR-003 proíbe exigir dado nenhum para começar a gravar (FR-029, T062).
        archiver=Archiver.if_configured(settings, notifier),
        # **Bandeja e atalhos ficam de fora, e isso é decisão da feature 003.** Quem pinta o
        # ícone agora é o supervisor, com o retrato de apresentação — é assim que janela e
        # ícone não podem discordar (SC-046). E há um efeito colateral que decide sozinho:
        # `SessionController._shutdown()` chama `tray.stop()`, e o ícone morreria no fim da
        # **primeira** sessão, quando ele tem de sobreviver ao aplicativo inteiro.
        tray=None,
        hotkeys=None,
    )
    gravador.on_fatal = lambda source, erro: controlador.submit(Command.STOP_NOW)
    gravador.start()
    return StartedSession(controller=controlador, session=sessao, recorder=gravador)


def cmd_residente(settings: Settings, *, gravar_ja: bool) -> int:
    """Sobe o aplicativo residente. Bloqueia até ele encerrar (contracts/cli.md).

    `gravar_ja=False` é `janela`, a invocação padrão: abre o painel em repouso, sem criar
    artefato de sessão nenhum (FR-092, FR-093). `gravar_ja=True` é `gravar`, que enfileira o
    **mesmo** `START` que o botão da janela — não é caminho privilegiado (FR-114, FR-127).
    """
    from .app.commands import WindowCommand
    from .app.idle_monitor import IdleMonitor
    from .app.prefs import WindowPrefs
    from .app.single_instance import AppInstanceLock, ShowWindowEvent
    from .app.supervisor import APP_NAME, Supervisor
    from .app.window_process import WindowProcess
    from .archive.archiver import Archiver
    from .ui.hotkeys import HotkeyManager
    from .ui.notify import Notifier
    from .ui.tray import TrayIcon

    notifier = Notifier()

    # FR-094: instância única do **aplicativo**. A segunda instância aciona o evento
    # nomeado, sai com 0 e a primeira traz a janela para a frente em um tique (J-11).
    app_lock = AppInstanceLock()
    if not app_lock.acquire():
        if ShowWindowEvent().signal():
            _print("O aplicativo já está em execução — a janela foi trazida para a frente.")
            return EXIT_OK
        _print(
            "O aplicativo parece estar em execução mas não respondeu ao pedido de mostrar "
            "a janela. Encerre-o pelo ícone da área de notificação e tente de novo."
        )
        return EXIT_ALREADY_RECORDING

    evento = ShowWindowEvent()
    evento.open_for_listening()

    try:
        supervisor = Supervisor(
            settings,
            session_starter=lambda: _nascer_sessao(settings, notifier),
            notifier=notifier,
            prefs=WindowPrefs.load(),
            show_event=evento,
            archiver=Archiver.if_configured(settings, notifier),
            diagnostics_runner=lambda on_result: run_checks(on_result=on_result),
            recovery_scan=lambda: [
                r for r in recover_interrupted_sessions() if r.usable
            ],
            pending_transcriber=lambda sessao: _transcritor_de(sessao, settings),
            idle_monitor=IdleMonitor(),
            window=WindowProcess(app_name=APP_NAME),
            # A distinção do contrato: `janela` sem dispositivo utilizável **não é erro** —
            # a janela abre, explica o problema e a saída continua sendo 0 (FR-103).
            # `gravar` sem dispositivo continua sendo o código 2 da tabela da feature 001,
            # e portanto encerra em vez de ficar residente.
            no_device_exit_code=EXIT_NO_DEVICE if gravar_ja else None,
        )
        # Todos os callbacks do ícone enfileiram no **mesmo** supervisor com o **mesmo**
        # comando que a janela envia. É assim que FR-114 fica satisfeito por construção:
        # não existe caminho privilegiado porque não existe segundo caminho.
        supervisor.attach_tray(
            TrayIcon(
                on_toggle_pause=lambda: supervisor.submit(WindowCommand.TOGGLE_PAUSE),
                on_stop=lambda: supervisor.submit(WindowCommand.STOP_REQUEST),
                on_open_folder=lambda: supervisor.submit(WindowCommand.OPEN_FOLDER),
                on_show_window=lambda: supervisor.submit(WindowCommand.SHOW_WINDOW),
                on_quit=lambda: supervisor.submit(WindowCommand.QUIT),
            )
        )
        supervisor.attach_hotkeys(
            HotkeyManager(
                {"pausar": settings.atalho_pausar, "encerrar": settings.atalho_encerrar},
                on_hotkey=supervisor.submit_hotkey,
            )
        )

        if gravar_ja:
            supervisor.submit(WindowCommand.START)
            _print(f"Gravando. Log em {LOG_PATH}.")
        else:
            _print(f"Painel aberto em repouso. Log em {LOG_PATH}.")
        return supervisor.run()
    finally:
        try:
            app_lock.release()
        except Exception:  # pragma: no cover
            pass


def _transcritor_de(sessao: SessionRecord, settings: Settings):  # noqa: ANN201
    """`TranscriptionWorker` para uma sessão que não está sendo gravada (FR-131, FR-132)."""
    from .transcribe.worker import TranscriptionWorker

    return TranscriptionWorker(sessao, settings)


# --- atalho da área de trabalho (T062, FR-134) --------------------------------


def cmd_atalho() -> int:
    """Cria o atalho da área de trabalho apontando para a abertura da janela (FR-134).

    **Só quando o usuário pede.** Nem na primeira execução, nem em instalação: o comando
    existe porque não há instalador, e criar atalho sem pedido é o tipo de iniciativa que o
    projeto não toma.
    """
    from .app.shortcut import ShortcutError, create_shortcut

    try:
        atalho = create_shortcut()
    except ShortcutError as erro:
        log.error("criação do atalho falhou: %s", erro)
        _print(f"Não foi possível criar o atalho: {erro}")
        return EXIT_CONFIG

    _print(atalho.describe())
    return EXIT_OK


def _reportar_recuperadas(notifier) -> None:  # noqa: ANN001
    """Avisa sobre sessões deixadas por um crash. Nunca impede a gravação nova."""
    try:
        recuperadas = [r for r in recover_interrupted_sessions() if r.usable]
    except Exception:  # pragma: no cover — recuperação não pode bloquear gravar
        log.exception("varredura de recuperação falhou")
        return
    if not recuperadas:
        return
    # `iter_sessions` percorre da mais nova para a mais antiga.
    mais_recente = recuperadas[0].session.session_id
    notifier.interrupted_session_found(len(recuperadas), mais_recente)
    for recuperada in recuperadas:
        _print(
            f"Sessão interrompida: {recuperada.session.session_id} com "
            f"{recuperada.seconds / 60:.1f} min de áudio. "
            f"Transcreva com: python -m {PROGRAMA} retranscrever "
            f"{recuperada.session.session_id}"
        )


# --- retranscrever (T047, FR-054) ---------------------------------------------

#: Estados a partir dos quais retranscrever tem sentido: falha e interrupção. Uma sessão
#: já transcrita não entra — sobrescrever a transcrição de uma reunião arquivada seria
#: destrutivo, e a máquina de estados não tem essa transição.
_RETOMAVEIS = frozenset(
    {SessionState.FALHOU, SessionState.GRAVANDO, SessionState.TRANSCREVENDO}
)


def cmd_retranscrever(
    session_id: str,
    settings: Settings,
    *,
    saida: str | None = None,
    sem_vocabulario: bool = False,
) -> int:
    """Nova tentativa a partir do áudio já gravado, sem regravar a reunião (FR-054).

    Roda **em processo único**, ao contrário do caminho de gravação: a separação de
    processos de D-17 existe para proteger o gravador do Whisper, e aqui não há gravador
    nenhum em curso. Aceita WAV ou Opus — quem decide é `resolve_audio_path`.

    Args:
        saida: caminho alternativo para a transcrição (FR-069a). Com ele, **nada** da
            sessão é alterado: nem `transcript.md`, nem `session.json`, nem o estado, nem
            a página no Notion. É o que torna a comparação entre configurações possível
            sobre uma reunião já arquivada, cujo registro a spec declarou fora de escopo
            reprocessar — e é por isso que a restrição de estado abaixo não se aplica
            neste modo: não há o que sobrescrever.
        sem_vocabulario: transcreve ignorando glossário e correções (FR-069b), sem tocar
            nos arquivos de vocabulário. A alternativa seria esvaziá-los à mão no meio de
            uma aferição — o tipo de operação que se erra uma vez e custa o vocabulário
            que o sistema levou semanas para construir.
    """
    from .transcribe.worker import (
        MessageKind,
        WorkerConfig,
        apply_message,
        resolve_audio_path,
        transcribe_session,
    )

    somente_leitura = saida is not None

    # Uma sessão deixada em `gravando` por um crash tem `recorded_seconds` desatualizado,
    # e a duração entra no cabeçalho da transcrição. Corrige antes de qualquer decisão.
    # Em modo somente-leitura não roda: a varredura **escreve** nas sessões que corrige.
    if not somente_leitura:
        recover_interrupted_sessions()

    sessao = next((s for s in iter_sessions() if s.session_id == session_id), None)
    if sessao is None:
        _print(f"Sessão {session_id} não encontrada em data/sessions/.")
        return EXIT_CONFIG

    encontrados = {source: resolve_audio_path(sessao, source) for source in TrackSource}
    disponiveis = {source: p for source, p in encontrados.items() if p is not None}
    if not disponiveis:
        _print(
            f"Sessão {session_id} não tem áudio em disco ({sessao.root}). "
            "Sem WAV nem Opus não há o que retranscrever."
        )
        return EXIT_CONFIG

    destino = Path(saida).expanduser().resolve() if saida else sessao.transcript_path
    if somente_leitura and destino == sessao.transcript_path.resolve():
        # Sem esta guarda, `--saida` apontado para o próprio arquivo da sessão faria o
        # comando prometer "nada foi alterado" enquanto sobrescrevia exatamente o que a
        # opção existe para preservar.
        _print(
            f"--saida aponta para o próprio {sessao.transcript_path.name} da sessão. "
            "Escolha outro caminho: esta opção existe para não sobrescrevê-lo (FR-069a)."
        )
        return EXIT_CONFIG

    if not somente_leitura and sessao.state not in _RETOMAVEIS:
        _print(
            f"Sessão {session_id} está em '{sessao.state.value}'. `retranscrever` atende "
            "sessão em falha ou interrompida (FR-054); uma já transcrita não é "
            "sobrescrita por este comando. Para transcrever de novo sem sobrescrever, "
            "use --saida <caminho.md> (FR-069a)."
        )
        return EXIT_CONFIG

    if not somente_leitura and sessao.state is not SessionState.TRANSCREVENDO:
        sessao.transition_to(SessionState.TRANSCREVENDO)

    _print(
        f"Retranscrevendo {session_id}: "
        + ", ".join(f"{s.value} → {p.name}" for s, p in disponiveis.items())
    )
    if somente_leitura:
        _print(
            f"  destino: {destino}"
            + ("  ·  sem vocabulário" if sem_vocabulario else "")
            + "\n  a sessão não é alterada: transcript.md, session.json, estado e "
            "Notion permanecem como estão."
        )

    ultimo_relato = {"pct": -10}

    def emit(mensagem) -> None:  # noqa: ANN001
        # Em modo somente-leitura as mensagens **não** viram estado: `apply_message`
        # grava `session.json`, e é justamente isso que FR-069a proíbe aqui.
        if not somente_leitura:
            apply_message(sessao, mensagem, retention_days=settings.retencao_audio_dias)
        if mensagem.kind is MessageKind.PROGRESS and mensagem.total_seconds:
            pct = int(100 * mensagem.done_seconds / mensagem.total_seconds)
            # Uma mensagem por trecho encheria o console; de 10 em 10% dá o suficiente.
            if pct >= ultimo_relato["pct"] + 10:
                ultimo_relato["pct"] = pct
                _print(f"  {min(pct, 100):3d}%")
        elif mensagem.kind is MessageKind.ATTEMPT_FAILED:
            _print(f"  tentativa {mensagem.attempt} falhou: {mensagem.reason}")
        elif mensagem.kind is MessageKind.DONE:
            _print(
                f"Pronto: {mensagem.word_count} palavras em {destino} "
                f"({mensagem.model_label})"
            )
            if mensagem.rung_reason:
                _print(f"  ⚠️ degrau reduzido: {mensagem.rung_reason}")
        elif mensagem.kind is MessageKind.FAILED:
            _print(f"Falhou: {mensagem.reason}. O áudio está preservado (FR-055).")

    configuracao = WorkerConfig.from_settings(
        settings,
        sessao,
        output_path=destino if somente_leitura else None,
        use_vocabulary=not sem_vocabulario,
    )
    concluiu = transcribe_session(configuracao, emit=emit)
    return EXIT_OK if concluiu else EXIT_TRANSCRIPTION


# --- arquivar (T064, FR-029) --------------------------------------------------


def cmd_arquivar(session_id: str, settings: Settings) -> int:
    """Nova tentativa de envio ao Notion, sem retranscrever (FR-029, SC-014).

    Idempotente por construção: a consulta por `ID da Sessão` vem antes de qualquer
    criação, e uma página deixada pela metade por falha de rede é **completada** em vez de
    recriada (FR-027).
    """
    # Import tardio: `notion-client` arrasta httpx, e o caminho de gravação não deve
    # pagar por isso na partida (SC-001 mede o tempo até o ícone aparecer).
    from .archive.archiver import NothingToArchive, archive_session
    from .archive.notion_client import NotionError

    sessao = next((s for s in iter_sessions() if s.session_id == session_id), None)
    if sessao is None:
        _print(f"Sessão {session_id} não encontrada em data/sessions/.")
        return EXIT_CONFIG

    try:
        resultado = archive_session(sessao, settings)
    except NothingToArchive as erro:
        _print(str(erro))
        return EXIT_CONFIG
    except ConfigError as erro:
        _print(f"Configuração incompleta: {erro}")
        return EXIT_CONFIG
    except NotionError as erro:
        # A transcrição local permanece intacta e é a fonte da verdade (FR-022). O estado
        # segue em `transcrita`, então este mesmo comando funciona depois (FR-029).
        log.error("arquivamento de %s falhou: %s", session_id, erro)
        _print(f"Envio ao Notion falhou: {erro}")
        _print(f"A transcrição local segue intacta em {sessao.transcript_path}.")
        return EXIT_NOTION

    _print(f"Sessão {session_id} arquivada. {resultado.describe()}")
    _print(f"Situação: {sessao.state.value}. Pronta para /resumo-reuniao.")
    return EXIT_OK


# --- colher (FR-083b) ---------------------------------------------------------


def cmd_colher(
    settings: Settings,
    *,
    session_id: str | None = None,
    dry_run: bool = False,
) -> int:
    """Lê as decisões do usuário na página e aplica ao vocabulário local (FR-083b).

    **Só roda quando o usuário aciona** (FR-083d). Não existe gancho em transcrição, em
    arquivamento nem em temporizador: o vocabulário não muda sem ele pedir.

    O relatório sai em toda execução, inclusive quando não há nada a fazer (SC-029), e
    uma colheita que aplicou zero termos porque nada estava marcado é **sucesso** — não
    erro. Daí não haver código de saída novo: os da spec 001 bastam.
    """
    from .archive import schema
    from .archive.notion_client import NotionError
    from .config import require_notion
    from .vocabulary.harvest import VocabularyPaths, harvest

    try:
        require_notion(settings)
    except ConfigError as erro:
        _print(f"Configuração incompleta para falar com o Notion: {erro}")
        return EXIT_CONFIG

    from .archive.notion_client import NotionClient

    cliente = NotionClient(settings.notion_token())
    try:
        fonte = settings.notion_data_source_id or schema.ensure_database(cliente, settings)
        # Uma base criada antes da feature 002 não tem a propriedade que a colheita filtra.
        # Garantir aqui é o que cumpre FR-088 sem pedir ao usuário que crie um campo na
        # interface do Notion — mas em simulação nada é criado, porque `--dry-run` promete
        # não escrever nada, e uma propriedade nova é escrita.
        if dry_run:
            if not schema.has_glossary_property(cliente, fonte):
                _print(
                    f"A base Reuniões ainda não tem a propriedade "
                    f"`{schema.GLOSSARY_PROPERTY}`. Ela será criada na primeira colheita "
                    "de verdade; nesta simulação nada é escrito, e por isso nenhuma "
                    "reunião aparece como pendente."
                )
        elif schema.ensure_glossary_property(cliente, fonte):
            _print(f"Propriedade `{schema.GLOSSARY_PROPERTY}` criada na base Reuniões.")
        relatorio = harvest(
            cliente,
            data_source_id=fonte,
            paths=VocabularyPaths.defaults(),
            session_id=session_id,
            dry_run=dry_run,
        )
    except NotionError as erro:
        # O vocabulário local fica intacto: a colheita grava só depois de ler a página, e
        # a próxima execução reprocessa o que não chegou a ser aplicado.
        log.error("colheita falhou ao falar com o Notion: %s", erro)
        _print(f"Notion inacessível: {erro}")
        _print("Nenhuma alteração no vocabulário local. Tente de novo quando voltar.")
        return EXIT_NOTION
    finally:
        try:
            cliente.close()
        except Exception:  # pragma: no cover
            pass

    _print(relatorio.describe())
    return EXIT_OK


# --- limpar (T081, FR-045) ----------------------------------------------------


def cmd_limpar(settings: Settings) -> int:
    """Aplica a política de retenção agora: comprime e expira o áudio (FR-044, FR-045)."""
    from .retention.cleanup import apply_retention

    relatorio = apply_retention(settings)
    _print(relatorio.describe())
    return EXIT_OK


def cmd_sessoes() -> int:
    """Lista as sessões em disco. Não está no contrato: é diagnóstico de conveniência."""
    linhas = []
    for sessao in iter_sessions():
        linhas.append(
            f"{sessao.session_id}  {sessao.state.value:<13} "
            f"{sessao.recorded_seconds / 60:6.1f} min  {sessao.started_at:%Y-%m-%d %H:%M}"
        )
    if not linhas:
        _print("Nenhuma sessão em data/sessions/.")
    else:
        _print("\n".join(linhas))
    return EXIT_OK


# --- despacho -----------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=PROGRAMA,
        description=(
            "Captura, transcrição e inteligência de reuniões. Sem argumento, abre o painel "
            "em repouso — gravar passa a exigir uma ação explícita na janela (FR-092)."
        ),
    )
    sub = parser.add_subparsers(dest="comando")
    sub.add_parser(
        "janela",
        help="abre o painel em repouso, sem gravar nada (é o que o atalho executa)",
    )
    sub.add_parser("gravar", help="sobe o residente e já inicia a gravação")
    sub.add_parser("atalho", help="cria o atalho da área de trabalho apontando para o painel")
    sub.add_parser("verificar", help="diagnóstico: configuração, Notion, áudio, GPU, atalho")
    p_retranscrever = sub.add_parser("retranscrever", help="nova tentativa de transcrição")
    p_retranscrever.add_argument("session_id")
    p_retranscrever.add_argument(
        "--saida",
        metavar="CAMINHO.md",
        help=(
            "escreve a transcrição neste caminho e não altera a sessão: nem "
            "transcript.md, nem session.json, nem o estado, nem o Notion (FR-069a)"
        ),
    )
    p_retranscrever.add_argument(
        "--sem-vocabulario",
        dest="sem_vocabulario",
        action="store_true",
        help=(
            "transcreve ignorando o glossário e a lista de correções, sem alterar os "
            "arquivos de vocabulário (FR-069b)"
        ),
    )
    p_arquivar = sub.add_parser("arquivar", help="nova tentativa de envio ao Notion")
    p_arquivar.add_argument("session_id")
    p_colher = sub.add_parser(
        "colher", help="aplica ao vocabulário os candidatos que você marcou no Notion"
    )
    p_colher.add_argument(
        "session_id",
        nargs="?",
        help=(
            "colhe só esta reunião, ignorando a marca `Glossário` (FR-083b3). Sem "
            "argumento, varre as reuniões com candidatos pendentes"
        ),
    )
    p_colher.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        help="relata o que faria sem escrever nada, nem local nem no Notion",
    )
    sub.add_parser("limpar", help="aplica a política de retenção agora")
    sub.add_parser("sessoes", help="lista as sessões em disco")
    return parser


def main(argv: list[str] | None = None) -> int:
    """Despacha o subcomando e devolve o código de saída da tabela de contracts/cli.md."""
    configure_console()
    argumentos = build_parser().parse_args(argv if argv is not None else sys.argv[1:])
    comando = argumentos.comando
    log.info("comando: %s", comando or "(gravar)")

    if comando == "verificar":
        codigo, relatorio = verificar()
        _print(relatorio)
        return codigo
    if comando == "sessoes":
        return cmd_sessoes()
    if comando == "atalho":
        # Não carrega configuração de propósito: criar o atalho não depende de
        # `settings.toml` estar válido — e o atalho é justamente o que o usuário clica
        # quando algo está errado.
        return cmd_atalho()

    try:
        settings = load_settings()
    except ConfigError as erro:
        log.error("configuração inválida: %s", erro)
        _print(f"Configuração inválida: {erro}")
        return EXIT_CONFIG

    if comando == "retranscrever":
        return cmd_retranscrever(
            argumentos.session_id,
            settings,
            saida=argumentos.saida,
            sem_vocabulario=argumentos.sem_vocabulario,
        )
    if comando == "arquivar":
        return cmd_arquivar(argumentos.session_id, settings)
    if comando == "colher":
        return cmd_colher(
            settings, session_id=argumentos.session_id, dry_run=argumentos.dry_run
        )
    if comando == "limpar":
        return cmd_limpar(settings)

    # **A mudança de fluxo da feature 003 (T037, FR-092).** A invocação sem subcomando
    # deixa de gravar: ela abre o painel em repouso, e gravar passa a exigir uma ação
    # explícita. `gravar` preserva o caminho de terminal que a feature 001 documenta e
    # enfileira o mesmo `START` que o botão da janela — não é caminho privilegiado (FR-114).
    try:
        return cmd_residente(settings, gravar_ja=comando == "gravar")
    except RecordingAlreadyActive as erro:
        log.warning("%s", erro)
        _print(str(erro))
        return EXIT_ALREADY_RECORDING


if __name__ == "__main__":
    hard_exit(main())
