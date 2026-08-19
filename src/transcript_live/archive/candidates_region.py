"""Área "Glossário — candidatos" na página da reunião: onde o usuário decide.

```text
## Resumo IA                     ← heading_2 recolhível, já existe
## Glossário — candidatos        ← heading_2 recolhível, NOVO
    [ ] FINEP  ⟵  FNEP  ·  agência de fomento, citada 6×
    [x] ✅ Cortaço  ⟵  Cortassu  ·  nome de produto, citado 3×
▸ Transcrição completa           ← toggle, já existe
```

## Por que fora do bloco do resumo

O passo externo de análise **substitui os filhos** de "Resumo IA" a cada reanálise. Um
candidato guardado ali dentro perderia a marcação e a edição do usuário na segunda vez que
ele pedisse um resumo — silenciosamente, e justamente o trabalho que a feature existe para
capturar. Sendo irmã, a área só é **acrescida**: `append_items` nunca apaga nem reordena
(FR-083c, SC-028).

## A ordem grava-depois-marca

A colheita grava no vocabulário local **antes** de prefixar `✅` na página. Uma queda entre
as duas deixa o item por aplicar, e a próxima colheita o reprocessa — o vocabulário absorve
a repetição por ser acréscimo idempotente. A ordem inversa perderia o termo em silêncio: a
página diria "aplicado" sobre algo que nunca chegou ao arquivo.

## Peculiaridades do round-trip, medidas em T066

- **Colchetes voltam escapados** (`\\[00:00:04\\]`). Foi um dos motivos para escolher `⟵` e
  `·` como separadores: eles não passam por escape.
- **Filhos de bloco recolhível voltam indentados com tabulação.** Daí o `.strip()` na
  leitura do texto de cada item: comparar sem isso faria todo item parecer não interpretado
  depois de o conector reescrever a página.
- **Pela API crua, descer um nível exige chamada extra.** Conectores de alto nível
  descem sozinhos; a API não. Quem escreve contra a API direta não pode contar com isso
  (D-22).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Sequence

from ..logging_setup import get_logger
from .notion_client import NotionClient
from .page_builder import CHILDREN_PER_REQUEST, batches, todo_block

log = get_logger("archive.candidates_region")

CANDIDATES_HEADING = "Glossário — candidatos"

#: Prefixo do item já colhido (FR-083e). A marca fica **na página**, que é onde o usuário
#: está olhando, e não depende de nenhum registro externo estar em dia.
APPLIED_PREFIX = "✅ "


@dataclass(frozen=True)
class CandidateItem:
    """Um `to_do` da área, como veio da página."""

    block_id: str
    text: str
    checked: bool

    @property
    def applied(self) -> bool:
        return self.text.strip().startswith(APPLIED_PREFIX.strip())


def heading_block() -> dict[str, Any]:
    """`heading_2` recolhível, irmão do bloco do resumo. O `is_toggleable` o torna
    container — e recolhido é o que impede a página de crescer visualmente sem fim."""
    return {
        "object": "block",
        "type": "heading_2",
        "heading_2": {
            "rich_text": [{"type": "text", "text": {"content": CANDIDATES_HEADING}}],
            "is_toggleable": True,
        },
    }


def find_region(client: NotionClient, page_id: str) -> str | None:
    """Id do cabeçalho da área, ou `None` quando a página ainda não a tem.

    A busca é pelo **texto** do cabeçalho, e não por um id guardado numa propriedade como o
    resumo faz. A diferença é deliberada: quem cria esta área é a análise externa, do lado do
    conector, que não escreve propriedades da base. Renomear o cabeçalho à mão desconecta a
    área — e é por isso que a colheita relata "sem área de candidatos" em vez de criar uma
    segunda.
    """
    for bloco in _children(client, page_id):
        if bloco.get("type") != "heading_2":
            continue
        if _plain_text(bloco["heading_2"].get("rich_text")).strip() == CANDIDATES_HEADING:
            return str(bloco.get("id") or "")
    return None


def ensure_region(client: NotionClient, page_id: str) -> str:
    """Devolve o id da área, criando-a **depois do bloco do resumo** se não existir.

    O `after` do `PATCH .../children` é o que cumpre a posição que o contrato define —
    irmã de "Resumo IA" e antes do bloco da transcrição. Sem ele, a API anexa ao **fim** da
    página e a área nasceria depois da transcrição, que é onde ninguém a veria: a
    transcrição de uma reunião de uma hora tem dezenas de blocos.

    Sem o cabeçalho do resumo na página (reunião arquivada por uma versão anterior à
    estrutura de FR-026), cai no comportamento padrão de anexar ao fim — é melhor a área
    existir no lugar errado que não existir.

    Criar é operação de escrita e por isso só acontece quando há item a acrescentar: uma
    área vazia numa reunião sem candidatos seria ruído na página.

    **No fluxo normal esta função não é chamada.** Quem cria a área é a análise externa
    `/resumo-reuniao`, do lado do conector, no mesmo passe que grava o resumo — e a colheita
    apenas encontra a área com `find_region`, relatando "sem área de candidatos" quando não
    há. Estas funções são a implementação do mesmo protocolo pelo caminho da API direta, e
    existem testadas para que os dois lados não divirjam.
    """
    existente = find_region(client, page_id)
    if existente:
        return existente

    corpo: dict[str, Any] = {"children": [heading_block()]}
    resumo = _summary_heading_id(client, page_id)
    if resumo:
        corpo["after"] = resumo

    resposta = client.patch(f"/v1/blocks/{page_id}/children", corpo)
    criados = resposta.get("results") or []
    if not criados:
        raise ValueError(
            "a API não devolveu o bloco do cabeçalho de candidatos; sem o id não há onde "
            "anexar os itens"
        )
    novo = str(criados[0].get("id") or "")
    log.info("área de candidatos criada na página %s: %s", page_id, novo)
    return novo


def _summary_heading_id(client: NotionClient, page_id: str) -> str | None:
    """Id do cabeçalho "Resumo IA", para posicionar a área de candidatos depois dele."""
    from .summary_region import SUMMARY_HEADING

    for bloco in _children(client, page_id):
        if bloco.get("type") != "heading_2":
            continue
        if _plain_text(bloco["heading_2"].get("rich_text")).strip() == SUMMARY_HEADING:
            return str(bloco.get("id") or "")
    return None


def read_items(client: NotionClient, heading_id: str) -> list[CandidateItem]:
    """Os `to_do` da área, na ordem da página.

    Blocos de outro tipo são ignorados sem aviso: o usuário pode ter escrito um parágrafo
    de anotação ali dentro, e isso é uso legítimo da página dele.
    """
    itens: list[CandidateItem] = []
    for bloco in _children(client, heading_id):
        if bloco.get("type") != "to_do":
            continue
        corpo = bloco["to_do"]
        itens.append(
            CandidateItem(
                block_id=str(bloco.get("id") or ""),
                # `.strip()` por causa da tabulação que o round-trip do conector
                # acrescenta aos filhos de bloco recolhível (T066).
                text=_plain_text(corpo.get("rich_text")).strip(),
                checked=bool(corpo.get("checked")),
            )
        )
    return itens


def append_items(client: NotionClient, heading_id: str, linhas: Sequence[str]) -> int:
    """Anexa itens novos. **Nunca substitui** os que já estão lá (FR-083c, SC-028).

    Devolve quantos entraram. Os lotes de 100 existem pelo limite de filhos por
    requisição; uma reunião com mais de 100 candidatos novos é improvável, e a alternativa
    de truncar em silêncio é o tipo de perda que esta área existe para evitar.
    """
    novos = [linha for linha in linhas if linha.strip()]
    if not novos:
        return 0
    total = 0
    for lote in batches(novos, CHILDREN_PER_REQUEST):
        client.patch(
            f"/v1/blocks/{heading_id}/children",
            {"children": [todo_block(linha) for linha in lote]},
        )
        total += len(lote)
    log.info("%d candidato(s) acrescentado(s) à área %s", total, heading_id)
    return total


def new_lines_only(existing: Iterable[CandidateItem], linhas: Sequence[str]) -> list[str]:
    """Filtra as linhas cujo termo já está na área — a garantia de SC-028.

    A comparação é pela **grafia proposta**, com a regra de igualdade de termo (FR-074), e
    não pelo texto inteiro do item: se fosse pelo texto, um item cuja grafia o usuário
    editou voltaria como candidato novo, ao lado do editado, e a edição pareceria ignorada.
    """
    from ..vocabulary.candidates import normalize_term, parse_candidate_text

    presentes: set[str] = set()
    for item in existing:
        lido = parse_candidate_text(item.text)
        if lido is not None:
            presentes.add(normalize_term(lido.proposed))

    saida: list[str] = []
    for linha in linhas:
        lido = parse_candidate_text(linha)
        if lido is None:
            continue
        chave = normalize_term(lido.proposed)
        if chave in presentes:
            continue
        presentes.add(chave)
        saida.append(linha)
    return saida


def mark_applied(client: NotionClient, item: CandidateItem) -> None:
    """Prefixa `✅` no item e o deixa marcado (FR-083e).

    Chamado **depois** de o termo estar no arquivo local. O texto é reescrito inteiro
    porque a API não tem operação de prefixo; o conteúdo preservado é o que veio da página,
    inclusive uma edição do usuário — reescrever com a linha original desfaria a correção
    de grafia que ele acabou de fazer.
    """
    if item.applied:
        return
    novo = APPLIED_PREFIX + item.text
    client.patch(
        f"/v1/blocks/{item.block_id}",
        {"to_do": {"rich_text": [{"type": "text", "text": {"content": novo}}], "checked": True}},
    )


def _children(client: NotionClient, block_id: str) -> list[dict[str, Any]]:
    """Filhos de um bloco, seguindo a paginação de 100 em 100."""
    resultados: list[dict[str, Any]] = []
    cursor: str | None = None
    while True:
        consulta: dict[str, Any] = {"page_size": CHILDREN_PER_REQUEST}
        if cursor:
            consulta["start_cursor"] = cursor
        resposta = client.get(f"/v1/blocks/{block_id}/children", query=consulta)
        resultados.extend(resposta.get("results") or [])
        if not resposta.get("has_more"):
            return resultados
        cursor = resposta.get("next_cursor")


def _plain_text(rich_text: list[dict[str, Any]] | None) -> str:
    return "".join(parte.get("plain_text", "") for parte in (rich_text or []))
