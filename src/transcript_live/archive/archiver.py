"""Orquestração do arquivamento: idempotência → página → blocos (T061, T062, T063).

Vive fora do cliente da API de propósito. `notion_client.py` sabe falar HTTP e nada mais;
a sequência, a decisão de quando não fazer nada e o que acontece quando falha são regras
de domínio, e misturá-las com transporte é o que produz um cliente que ninguém consegue
testar.

**A idempotência é consulta, não esperança.** O Notion **não tem constraint de
unicidade** — duas execuções podem criar duas páginas para a mesma reunião, e nada no
servidor impede. O filtro usa **`equals`** e nunca `contains`: os identificadores de
sessão compartilham prefixo de data (`20260810T…`), e `contains` casaria a sessão errada
de forma perfeitamente silenciosa (D-21, FR-027).

**Retomada, não repetição.** O arquivamento são quatro requisições, e uma falha no meio
deixa a página criada e a transcrição faltando. Repetir do zero duplicaria a reunião; por
isso cada passo verifica o que **já** existe antes de agir, e o `may_have_applied()` do
cliente é o que decide reconsultar depois de um 5xx ou timeout num `POST` — a página pode
ter sido criada com a resposta perdida no caminho (D-21).

**Falhar aqui não é perder nada, e o estado registra isso.** A transcrição local é a fonte
da verdade (FR-022) e continua intacta. A sessão **permanece em `transcrita`** — não vai
para `falhou`: o contrato é explícito em que um envio ao Notion que nunca deu certo não
protege o áudio da retenção, porque a transcrição já está preservada (FR-047) e a
retentativa de arquivamento não precisa do áudio (SC-014,
contracts/transcript-format.md § Invariantes, item 4). O usuário recebe aviso discreto e
`arquivar <session_id>` funciona depois, sem retranscrever (FR-029).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from ..config import Settings, require_notion
from ..logging_setup import get_logger
from ..session import SessionRecord, SessionState
from . import schema, summary_region
from .notion_client import NotionClient, NotionError, may_have_applied
from .page_builder import build_page_properties, summary_block_property

log = get_logger("archive.archiver")

#: Linha de trecho da transcrição: `[HH:MM:SS] **Eu:** texto`.
_SEGMENT_LINE = re.compile(r"^\[\d{2}:\d{2}:\d{2}\]\s+\*\*(?:Eu|Outros):\*\*\s*(.*)$")


class NothingToArchive(Exception):
    """Não há transcrição em disco. Arquivar uma reunião sem texto não faz sentido."""


@dataclass(frozen=True)
class ArchiveResult:
    session_id: str
    page_id: str
    summary_block_id: str
    word_count: int
    paragraphs: int
    requests: int
    #: Falso quando a página já existia — o caminho de FR-027, que é sucesso e não erro.
    created: bool

    def describe(self) -> str:
        verbo = "criada" if self.created else "reaproveitada (já existia)"
        return (
            f"página {verbo}: {self.page_id} | {self.word_count} palavras em "
            f"{self.paragraphs} bloco(s) | {self.requests} requisição(ões)"
        )


# --- contagem de palavras ------------------------------------------------------


def count_transcript_words(text: str) -> int:
    """Palavras dos trechos, ignorando cabeçalho e marcações de pausa.

    Existe como caminho alternativo: normalmente o número vem de
    `session.transcription.word_count`, escrito pelo transcritor. Uma sessão vinda de
    outro caminho — recuperação manual, transcrição sintética de teste de volume — não
    tem esse campo, e `Palavras` no Notion não deveria ficar zerado por isso.
    """
    total = 0
    for linha in text.splitlines():
        casamento = _SEGMENT_LINE.match(linha)
        if casamento:
            total += len(casamento.group(1).split())
    return total


def _word_count(session: SessionRecord, texto: str) -> int:
    if session.transcription is not None and session.transcription.word_count:
        return session.transcription.word_count
    return count_transcript_words(texto)


# --- idempotência (T061, FR-027) ----------------------------------------------


def find_page(client: NotionClient, data_source_id: str, session_id: str) -> str | None:
    """Página já criada para esta sessão, se existir.

    **`equals`, nunca `contains`.** Os identificadores começam com a data
    (`20260810T143000-a1b2c3`), então `contains` casaria outra sessão do mesmo dia.
    """
    resposta = client.post(
        f"/v1/data_sources/{data_source_id}/query",
        {
            "filter": {"property": "ID da Sessão", "rich_text": {"equals": session_id}},
            "page_size": 1,
        },
    )
    resultados = resposta.get("results") or []
    if not resultados:
        return None
    page_id = resultados[0].get("id")
    log.info("sessão %s já tem página no Notion: %s", session_id, page_id)
    return page_id


def _status_for(session: SessionRecord) -> str:
    """Opção de `Situação` coerente com o estado da sessão.

    Existe por causa do rearquivamento: uma sessão já `resumida` que volte por aqui não
    pode ter a situação **rebaixada** para `Arquivada` no Notion — a máquina de estados
    recusa a transição correspondente, e deixar os dois discordando faria a seleção padrão
    da análise externa (FR-033) escolher de novo uma reunião já resumida.
    """
    return "Resumida" if session.state is SessionState.RESUMIDA else "Arquivada"


def _summary_block_of(page: dict[str, Any]) -> str:
    """Lê a propriedade `Bloco do Resumo` de uma página já existente.

    É o que distingue uma página **completa** de uma deixada pela metade por falha de
    rede: sem o id, a estrutura de FR-026 nunca chegou a ser anexada.
    """
    propriedade = (page.get("properties") or {}).get("Bloco do Resumo") or {}
    partes = propriedade.get("rich_text") or []
    return "".join(parte.get("plain_text", "") for parte in partes).strip()


# --- orquestração (T062) -------------------------------------------------------


def archive_session(
    session: SessionRecord,
    settings: Settings,
    *,
    client: NotionClient | None = None,
    data_source_id: str | None = None,
    persist_data_source: bool = True,
) -> ArchiveResult:
    """Espelha a sessão no Notion e transiciona para `arquivada`.

    Sequência: idempotência → criar página → anexar blocos → gravar `Bloco do Resumo`.
    Cada passo é condicionado ao que já existe, de modo que uma execução interrompida
    **retoma** em vez de duplicar.

    Raises:
        NothingToArchive: sem transcrição em disco.
        ConfigError: faltam token ou página-mãe.
        NotionError: falha de comunicação. A sessão fica intacta e retomável.
    """
    require_notion(settings)

    caminho = session.transcript_path
    if not caminho.exists():
        raise NothingToArchive(
            f"a sessão {session.session_id} não tem {caminho.name} em disco. "
            "Transcreva antes: `retranscrever "
            f"{session.session_id}`."
        )
    # `rstrip("\\n")` deliberado: o arquivo termina com quebra de linha, e uma quebra
    # final não é conteúdo. Sem isso, o último pedaço do fatiamento poderia ser uma linha
    # em branco — descartada por ser vazia, e aí a ida e volta deixaria de ser exata.
    texto = caminho.read_text(encoding="utf-8").rstrip("\n")
    palavras = _word_count(session, texto)

    proprio_cliente = client is None
    cliente = client or NotionClient(settings.notion_token())
    requisicoes = 0

    try:
        fonte = data_source_id or schema.ensure_database(
            cliente, settings, persist=persist_data_source
        )
        if data_source_id is None and not settings.notion_data_source_id:
            requisicoes += 1  # a criação da base

        page_id = find_page(cliente, fonte, session.session_id)
        requisicoes += 1
        criada = False

        if page_id is None:
            page_id = _create_page(cliente, fonte, session, palavras=palavras)
            requisicoes += 1
            criada = True
            summary_block_id = ""
        else:
            summary_block_id = session.summary_block_id or _summary_block_of(
                cliente.get(f"/v1/pages/{page_id}")
            )
            requisicoes += 1

        paragrafos = 0
        if not summary_block_id:
            # Ou a página acabou de nascer, ou uma execução anterior morreu antes de
            # anexar. Nos dois casos a estrutura ainda não existe.
            regiao = summary_region.attach(
                cliente, page_id, texto, signal_warning=session.signal_warning
            )
            requisicoes += regiao.requests
            summary_block_id = regiao.summary_block_id
            paragrafos = regiao.paragraphs

            # A propriedade só pode ser escrita agora: o id não existia antes do bloco.
            cliente.patch(
                f"/v1/pages/{page_id}",
                {"properties": summary_block_property(summary_block_id)},
            )
            requisicoes += 1
        else:
            log.info(
                "página %s já tem a estrutura de FR-026 (bloco de resumo %s) — "
                "nada é anexado de novo",
                page_id,
                summary_block_id,
            )
            # As propriedades **são** atualizadas, porém: uma sessão pode ter passado por
            # `falhou → transcrevendo → transcrita → arquivada` e chegar aqui com contagem
            # de palavras e duração diferentes. `Título` fica **de fora** — pode ter sido
            # escrito pela análise ou ajustado à mão, e sobrescrevê-lo violaria FR-058.
            propriedades = build_page_properties(
                session, word_count=palavras, status=_status_for(session)
            )
            propriedades.pop("Título", None)
            cliente.patch(f"/v1/pages/{page_id}", {"properties": propriedades})
            requisicoes += 1

        _mark_archived(session, page_id=page_id, summary_block_id=summary_block_id)

        resultado = ArchiveResult(
            session_id=session.session_id,
            page_id=page_id,
            summary_block_id=summary_block_id,
            word_count=palavras,
            paragraphs=paragrafos,
            requests=requisicoes,
            created=criada,
        )
        log.info("sessão %s arquivada — %s", session.session_id, resultado.describe())
        return resultado
    finally:
        if proprio_cliente:
            cliente.close()


def _create_page(
    client: NotionClient, data_source_id: str, session: SessionRecord, *, palavras: int
) -> str:
    """Cria a página. Depois de 5xx ou timeout, **reconsulta** antes de desistir.

    Esta é a metade prática de D-21: a política de retentativa recusa repetir o `POST`,
    e é aqui que se descobre se ele foi aplicado apesar do erro. Repetir às cegas
    duplicaria a reunião; desistir sem consultar perderia uma página que existe e ficaria
    órfã, sem `notion_page_id` em `session.json` e sem transcrição no corpo.
    """
    corpo = {
        "parent": {"type": "data_source_id", "data_source_id": data_source_id},
        "properties": build_page_properties(session, word_count=palavras),
    }
    try:
        pagina = client.post("/v1/pages", corpo)
    except NotionError as erro:
        if not may_have_applied(erro):
            raise
        log.warning(
            "criação da página falhou de forma ambígua (%s) — reconsultando antes de "
            "qualquer reenvio, porque a página pode ter sido criada (D-21)",
            erro,
        )
        existente = find_page(client, data_source_id, session.session_id)
        if existente is None:
            raise
        log.info("a página havia sido criada apesar do erro: %s", existente)
        return existente

    page_id = pagina.get("id") or ""
    if not page_id:
        raise NotionError("a resposta de POST /v1/pages não trouxe `id`")
    return page_id


def _mark_archived(session: SessionRecord, *, page_id: str, summary_block_id: str) -> None:
    """Grava os ids e transiciona para `arquivada`.

    Os ids **antes** da transição, e não depois: o invariante 4 exige `notion_page_id`
    não-nulo quando `summary_block_id` está preenchido, e `transition_to` valida os
    invariantes antes de persistir. Na outra ordem, uma sessão já arquivada ficaria sem
    os ids se o processo caísse no meio.

    `expires_at` **já foi definido** ao concluir a transcrição (T045) e o arquivamento
    não o altera — o gate da expiração é a transcrição, não o arquivamento (FR-055).
    """
    session.notion_page_id = page_id
    session.summary_block_id = summary_block_id or None
    session.save()

    if session.state is SessionState.ARQUIVADA:
        log.debug("sessão %s já estava em arquivada", session.session_id)
        return
    if not session.can_transition_to(SessionState.ARQUIVADA):
        # Acontece quando a sessão já está em `resumida`: rearquivar não deve
        # rebaixá-la, e a máquina de estados não tem essa transição.
        log.info(
            "sessão %s permanece em %s: a máquina não permite voltar para arquivada",
            session.session_id,
            session.state.value,
        )
        return
    session.transition_to(SessionState.ARQUIVADA)


# --- fachada para o controlador (T063) ----------------------------------------


class Archiver:
    """Arquivador injetável no controlador da sessão. **Nunca levanta.**

    Mesma disciplina do `Notifier`: uma falha de arquivamento é um espelho que não subiu;
    uma exceção subindo pelo laço de controle é uma reunião perdida. O controlador chama
    isto depois de a transcrição definitiva estar em disco, e o pior caso é o ícone da
    bandeja ficar parado pelos poucos segundos do envio — a captura já terminou e não há
    nada a perder ali.
    """

    def __init__(self, settings: Settings, notifier=None) -> None:  # noqa: ANN001
        self.settings = settings
        self.notifier = notifier

    @classmethod
    def if_configured(cls, settings: Settings, notifier=None) -> Archiver | None:  # noqa: ANN001
        """Devolve um arquivador, ou `None` quando o Notion não está configurado.

        `None` é caminho legítimo e não erro: FR-003 diz que iniciar uma gravação não pede
        nenhum dado, então gravar e transcrever têm de funcionar sem token. Sem
        arquivador, o toast de conclusão diz o que de fato aconteceu — transcrição em
        disco — em vez de prometer um arquivamento que não vai ocorrer.
        """
        if settings.has_notion_token() and settings.notion_parent_page_id:
            return cls(settings, notifier)
        log.info("Notion não configurado: o arquivamento automático fica desligado")
        return None

    def archive(self, session: SessionRecord) -> ArchiveResult | None:
        try:
            resultado = archive_session(session, self.settings)
        except NothingToArchive as erro:
            log.warning("nada a arquivar: %s", erro)
            return None
        except Exception as erro:  # noqa: BLE001 — ver o docstring da classe
            log.exception("arquivamento da sessão %s falhou: %s", session.session_id, erro)
            if self.notifier is not None:
                self.notifier.archive_failed()
            return None

        if self.notifier is not None:
            self.notifier.archived()
        return resultado
