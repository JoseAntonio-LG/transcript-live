"""Fatiamento da transcrição e montagem das propriedades da página (T058, T059).

Três limites da API do Notion moldam este arquivo, e todos são duros (D-21):

- **2.000 caracteres por `rich_text.content`.** Usamos **1.800**. A margem de 10% não é
  superstição: o limite é contado pelo servidor, não por nós, e um bloco recusado
  derruba a requisição inteira — 37 blocos perdidos por causa de um. Contamos
  **caracteres**, nunca bytes: `ação` tem 4 caracteres e 6 bytes, e contar bytes
  cortaria uma transcrição em português quase um terço antes do necessário.
- **100 filhos por requisição.** 10.000 palavras ≈ 37 blocos, então o caso normal é uma
  requisição só. `batches()` existe para o caso anormal.
- **2 níveis de aninhamento por requisição.** `toggle → paragraph` é exatamente 2.
  Acrescentar um terceiro nível **falha**, e `block_depth()` está aqui para que isso
  seja verificável em teste em vez de descoberto em produção.

**Onde o corte cai importa mais que o tamanho do pedaço.** A preferência é linha inteira
— cada linha da transcrição é uma fala, e partir falas é perder legibilidade sem ganhar
nada. Só quando uma única linha estoura o limite é que se procura fronteira de frase,
depois de palavra, e por último se corta a seco. O corte a seco existe para o caso da
URL de 4.000 caracteres, que não tem fronteira nenhuma; estourar o limite ali seria
perder o bloco.

Sobre as propriedades: `Participantes` e `Bloco do Resumo` **não** saem daqui.
`Participantes` é preenchido pela análise (FR-058) e `Bloco do Resumo` só existe depois
de o bloco ser criado — antes disso não há id para escrever.
"""

from __future__ import annotations

import re
from typing import Any, Iterator, Sequence, TypeVar

from ..logging_setup import get_logger
from ..session import SessionRecord

log = get_logger("archive.page_builder")

T = TypeVar("T")

#: Limite real da API por `rich_text.content`.
NOTION_HARD_LIMIT = 2000

#: O que usamos. Margem de 10% sobre o limite da API (D-21).
BLOCK_CHAR_LIMIT = 1800

#: Filhos por requisição. Também é o limite de elementos por array de blocos.
CHILDREN_PER_REQUEST = 100

#: Níveis de aninhamento aceitos numa requisição. `toggle → paragraph` = 2.
MAX_NESTING = 2

#: Conjunto fechado da propriedade `Plataforma` (contracts/notion-schema.md).
PLATFORM_OPTIONS = ("Teams", "Meet", "Zoom", "Outro")

#: Conjunto fechado da propriedade `Situação`.
STATUS_OPTIONS = ("Transcrita", "Arquivada", "Resumida", "Falhou")

#: Opção única de `Idioma`. `session.language` é `pt`; a opção do Notion é `pt-BR`.
LANGUAGE_OPTION = "pt-BR"

#: Fim de frase seguido de espaço. O `…` entra porque o Whisper o usa em fala cortada.
_SENTENCE_END = re.compile(r"[.!?…][\"')\]]?\s")


# --- fatiamento ----------------------------------------------------------------


def slice_paragraph(text: str, limit: int = BLOCK_CHAR_LIMIT) -> list[str]:
    """Parte **um** texto contínuo em pedaços de até `limit` caracteres.

    A junção dos pedaços devolve o texto original exatamente — o corte não descarta
    caractere nenhum, nem o espaço da fronteira. Ordem de preferência do ponto de corte:
    fim de frase, espaço, e por último corte a seco.
    """
    if len(text) <= limit:
        return [text] if text else []

    pedacos: list[str] = []
    restante = text
    while len(restante) > limit:
        corte = _cut_point(restante, limit)
        pedacos.append(restante[:corte])
        restante = restante[corte:]
    if restante:
        pedacos.append(restante)
    return pedacos


def _cut_point(text: str, limit: int) -> int:
    """Índice do corte dentro de `text[:limit]`, na melhor fronteira disponível."""
    janela = text[: limit + 1]

    # Fronteira de frase: o último fim de frase que caiba. `end()` inclui o espaço
    # seguinte, de modo que o pedaço seguinte não comece com ele.
    ultimo = None
    for casamento in _SENTENCE_END.finditer(janela):
        if casamento.end() <= limit:
            ultimo = casamento.end()
    if ultimo:
        return ultimo

    # Fronteira de palavra.
    espaco = janela.rfind(" ", 0, limit + 1)
    if espaco > 0:
        return espaco + 1

    # Nenhuma fronteira: uma "palavra" maior que o limite (URL, hash, base64). Cortar a
    # seco é a única saída que não perde o bloco na validação do servidor.
    log.debug("corte a seco em %d caracteres: nenhuma fronteira na janela", limit)
    return limit


def chunk_transcript(text: str, limit: int = BLOCK_CHAR_LIMIT) -> list[str]:
    """Agrupa as linhas da transcrição em pedaços de até `limit` caracteres.

    Junta linhas consecutivas enquanto couberem, de modo que `"\\n".join(pedaços)`
    devolve o texto original — a garantia forte quando nenhuma linha estoura o limite,
    que é o caso normal (uma fala transcrita tem centenas de caracteres, não milhares).

    Quando uma linha **sozinha** passa do limite, ela é partida por `slice_paragraph`
    e ganha uma quebra de linha na fronteira de frase. Nenhum caractere é perdido, mas
    ali a igualdade acima deixa de valer — a linha virou duas.
    """
    linhas = [linha for linha in text.split("\n")]
    pedacos: list[str] = []
    atual: list[str] = []
    tamanho = 0

    def fechar() -> None:
        nonlocal atual, tamanho
        if atual:
            pedacos.append("\n".join(atual))
            atual = []
            tamanho = 0

    for linha in linhas:
        if len(linha) > limit:
            fechar()
            pedacos.extend(slice_paragraph(linha, limit))
            continue
        # +1 pela quebra que vai reunir esta linha à anterior.
        custo = len(linha) + (1 if atual else 0)
        if tamanho + custo > limit:
            fechar()
            custo = len(linha)
        atual.append(linha)
        tamanho += custo

    fechar()
    return [p for p in pedacos if p.strip()]


def paragraph_block(text: str) -> dict[str, Any]:
    """Um `paragraph` na forma que a API espera."""
    return {
        "object": "block",
        "type": "paragraph",
        "paragraph": {"rich_text": [{"type": "text", "text": {"content": text}}]},
    }


def todo_block(text: str, *, checked: bool = False) -> dict[str, Any]:
    """Um `to_do` — o bloco com caixa marcável que a área de candidatos usa (FR-083).

    É o único tipo de bloco do Notion que dá ao usuário a ação de aprovar sem exigir que
    ele escreva nada, e cujo texto continua editável livremente (FR-083a). A alternativa
    — pedir que ele digite uma marca no texto — transformaria a revisão de três minutos
    (SC-020) num exercício de sintaxe.
    """
    return {
        "object": "block",
        "type": "to_do",
        "to_do": {
            "rich_text": [{"type": "text", "text": {"content": text}}],
            "checked": bool(checked),
        },
    }


def transcript_blocks(text: str, limit: int = BLOCK_CHAR_LIMIT) -> list[dict[str, Any]]:
    """Transcrição inteira como lista de `paragraph`, na ordem original."""
    blocos = [paragraph_block(pedaco) for pedaco in chunk_transcript(text, limit)]
    log.info("transcrição fatiada em %d bloco(s) de até %d caracteres", len(blocos), limit)
    return blocos


def batches(items: Sequence[T], size: int = CHILDREN_PER_REQUEST) -> Iterator[list[T]]:
    """Lotes de no máximo `size` elementos, preservando a ordem."""
    for inicio in range(0, len(items), size):
        yield list(items[inicio : inicio + size])


def block_depth(block: Any) -> int:
    """Profundidade de aninhamento de um bloco, contando ele mesmo como 1.

    Existe para que o limite de 2 níveis seja verificável antes de a requisição sair:
    a API responde `validation_error` para 3 níveis, e descobrir isso com uma
    transcrição de 1 h pronta é o pior momento possível.
    """
    if not isinstance(block, dict):
        return 0
    tipo = block.get("type")
    corpo = block.get(tipo) if tipo else None
    filhos = corpo.get("children") if isinstance(corpo, dict) else None
    if not filhos:
        return 1
    return 1 + max(block_depth(filho) for filho in filhos)


# --- propriedades da página (T059) ---------------------------------------------


def _rich_text(content: str) -> list[dict[str, Any]]:
    return [{"type": "text", "text": {"content": content}}]


def provisional_title(session: SessionRecord) -> str:
    """Título derivado da data, substituído pela análise na primeira execução (FR-058)."""
    return f"Reunião {session.started_at:%Y-%m-%d %H:%M}"


def _platform_option(platform: str | None) -> str:
    """Mapeia para o conjunto fechado. Fora dele, `Outro`.

    A API **aceita** uma opção de `select` que não existe no schema e a cria na hora.
    Sem esta normalização, um `platform` inesperado poluiria o schema para sempre — e
    opções de `select` não se apagam pela API.
    """
    if platform in PLATFORM_OPTIONS:
        return platform
    if platform:
        log.info("plataforma %r fora do conjunto fechado — registrada como 'Outro'", platform)
    return "Outro"


def build_page_properties(
    session: SessionRecord,
    *,
    word_count: int,
    status: str = "Arquivada",
    title: str | None = None,
) -> dict[str, Any]:
    """Propriedades escritas pelo sistema, conforme contracts/notion-schema.md.

    Args:
        word_count: alimenta `Palavras` (FR-024).
        status: opção de `Situação`. `Arquivada` no fluxo normal.
        title: título explícito. Passado numa **reanálise** para preservar um ajuste
            manual do usuário (FR-058); omitido, usa o provisório derivado da data.

    `Participantes` e `Bloco do Resumo` não saem daqui — o primeiro é da análise, o
    segundo só existe depois de o bloco de resumo ser criado.
    """
    if status not in STATUS_OPTIONS:
        raise ValueError(f"Situação {status!r} fora do conjunto fechado {STATUS_OPTIONS}")

    return {
        "Título": {"title": _rich_text(title or provisional_title(session))},
        # Só `start`, sem `time_zone`: a API recusa as duas informações juntas, e o
        # offset que `started_at` já carrega é a mesma informação de fuso. Enviar os
        # dois é `validation_error`.
        "Data": {"date": {"start": session.started_at.isoformat()}},
        "Duração (min)": {"number": round(session.recorded_seconds / 60.0, 1)},
        "Situação": {"select": {"name": status}},
        "Idioma": {"select": {"name": LANGUAGE_OPTION}},
        "Palavras": {"number": int(word_count)},
        # `rich_text` e não `url`: `url` valida formato e `C:\\...` falharia.
        "Áudio local": {"rich_text": _rich_text(str(session.root))},
        # `rich_text` e não `unique_id`: aquele é auto-incremental e read-only pela API,
        # então não é possível escrever o nosso identificador nele (D-19).
        "ID da Sessão": {"rich_text": _rich_text(session.session_id)},
        "Plataforma": {"select": {"name": _platform_option(session.platform)}},
    }


def summary_block_property(block_id: str) -> dict[str, Any]:
    """Propriedade `Bloco do Resumo`, escrita depois de o cabeçalho existir (D-20)."""
    return {"Bloco do Resumo": {"rich_text": _rich_text(block_id)}}
