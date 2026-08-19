"""Estrutura da página: área do resumo **antes** da transcrição (T060, FR-026, D-20).

```
[página da reunião]
│
├── heading_2  "Resumo IA"  (is_toggleable: true)   ← block_id → "Bloco do Resumo"
│   └── (vazio até a primeira execução da análise externa)
│
└── toggle  "Transcrição completa"
    ├── paragraph  (≤1.800 caracteres)
    └── ...
```

**A ordem é requisito, não estética.** FR-026 pede o resumo antes da transcrição porque é
o resumo que se lê ao abrir a reunião meses depois; a transcrição é a prova, não a
leitura. Como a API anexa na ordem do array, a ordem do array **é** a ordem da página.

**O cabeçalho nasce sem filhos, e isso é correto.** Uma reunião arquivada e nunca
resumida legitimamente mostra a área vazia — a análise é ação deliberada do usuário
(FR-043), não consequência do arquivamento. O que importa é que o `block_id` exista desde
já: é ele que vai para a propriedade `Bloco do Resumo` e transforma "substituir só o
resumo" numa operação determinística em vez de busca pelo texto do rótulo, que quebraria
se o usuário renomeasse o cabeçalho (D-20).

**O aviso de atribuição suspeita é o primeiro parágrafo dentro do toggle.** Sem ele, uma
reunião gravada com o microfone desligado produziria no Notion um registro inteiro
atribuído a "Outros" com aparência perfeitamente confiável — e o Notion é justamente onde
esse registro será lido daqui a meses, longe do toast que avisou na hora
(spec.md § Edge Cases).

**`PATCH .../children` não é idempotente.** Repetir anexa de novo. Por isso a política de
retentativa recusa repetir `PATCH` em 5xx (D-21) e por isso quem retoma um arquivamento
interrompido é o `archiver`, consultando o que já existe antes de anexar qualquer coisa.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ..logging_setup import get_logger
from .notion_client import NotionClient
from .page_builder import CHILDREN_PER_REQUEST, batches, paragraph_block, transcript_blocks

log = get_logger("archive.summary_region")

SUMMARY_HEADING = "Resumo IA"
TRANSCRIPT_TOGGLE = "Transcrição completa"

#: Fonte nomeada no aviso de atribuição suspeita. Duplica deliberadamente o mapa de
#: `transcribe/render.py`: são três linhas, e importar `transcribe` daqui arrastaria a
#: pilha de transcrição para dentro do caminho de arquivamento só para reaproveitá-las.
#: A **redação** é a mesma de propósito — o mesmo aviso, no arquivo e na página.
_SIGNAL_SOURCE: dict[str, str] = {
    "mic_mudo": "mic",
    "system_mudo": "sistema",
    "ambos_mudos": "mic e sistema",
}


@dataclass(frozen=True)
class SummaryRegion:
    """O que ficou na página depois de anexar a estrutura."""

    summary_block_id: str
    toggle_block_id: str
    paragraphs: int
    requests: int


def attribution_notice(signal_warning: Any | None) -> str | None:
    """Texto do aviso de atribuição suspeita, ou `None` quando não há aviso.

    Aceita o enum `SignalWarning` ou o texto dele — os valores do enum já são strings, e
    receber texto é o que mantém este pacote sem dependência do modelo de domínio.
    """
    if signal_warning is None:
        return None
    chave = getattr(signal_warning, "value", signal_warning)
    fonte = _SIGNAL_SOURCE.get(str(chave), str(chave))
    return f"⚠️ ATRIBUIÇÃO SUSPEITA — {fonte} sem sinal na verificação inicial"


def summary_heading_block() -> dict[str, Any]:
    """`heading_2` recolhível, sem filhos. O `is_toggleable` é o que o torna container."""
    return {
        "object": "block",
        "type": "heading_2",
        "heading_2": {
            "rich_text": [{"type": "text", "text": {"content": SUMMARY_HEADING}}],
            "is_toggleable": True,
        },
    }


def transcript_toggle_block(children: list[dict[str, Any]]) -> dict[str, Any]:
    """`toggle` com os parágrafos da transcrição. `toggle → paragraph` = 2 níveis."""
    return {
        "object": "block",
        "type": "toggle",
        "toggle": {
            "rich_text": [{"type": "text", "text": {"content": TRANSCRIPT_TOGGLE}}],
            "children": children,
        },
    }


def build_children(
    transcript_text: str,
    *,
    signal_warning: Any | None = None,
) -> tuple[list[dict[str, Any]], list[list[dict[str, Any]]]]:
    """Monta a estrutura e devolve `(filhos da primeira requisição, lotes extras)`.

    Os lotes extras existem porque o array de filhos aceita no máximo 100 elementos.
    Cem parágrafos de 1.800 caracteres são ~180.000 caracteres ≈ 28.000 palavras: uma
    reunião de 3 h muito falada. O caso normal — 10.000 palavras ≈ 37 blocos — cabe
    inteiro na primeira requisição, que é o que a conta de D-21 promete.
    """
    paragrafos: list[dict[str, Any]] = []

    aviso = attribution_notice(signal_warning)
    if aviso is not None:
        paragrafos.append(paragraph_block(aviso))

    paragrafos.extend(transcript_blocks(transcript_text))

    lotes = list(batches(paragrafos, CHILDREN_PER_REQUEST))
    primeiro = lotes[0] if lotes else []
    extras = lotes[1:]

    # A ordem deste array é a ordem da página: resumo antes da transcrição (FR-026).
    filhos = [summary_heading_block(), transcript_toggle_block(primeiro)]
    return filhos, extras


def attach(
    client: NotionClient,
    page_id: str,
    transcript_text: str,
    *,
    signal_warning: Any | None = None,
) -> SummaryRegion:
    """Anexa a estrutura à página e devolve os ids dos dois containers.

    O `summary_block_id` do retorno é o que o `archiver` grava na propriedade
    `Bloco do Resumo` — sem ele a fronteira de escrita de FR-039 voltaria a ser
    heurística.
    """
    filhos, extras = build_children(transcript_text, signal_warning=signal_warning)

    resposta = client.patch(f"/v1/blocks/{page_id}/children", {"children": filhos})
    criados = resposta.get("results") or []
    if len(criados) < 2:
        raise ValueError(
            "a API anexou menos blocos do que os dois containers pedidos "
            f"({len(criados)}). Sem o id do cabeçalho, FR-039 perderia a âncora "
            "determinística (D-20)."
        )

    heading_id = criados[0].get("id") or ""
    toggle_id = criados[1].get("id") or ""
    total = len(filhos[1]["toggle"]["children"])
    requisicoes = 1

    for lote in extras:
        client.patch(f"/v1/blocks/{toggle_id}/children", {"children": lote})
        total += len(lote)
        requisicoes += 1

    log.info(
        "estrutura anexada à página %s: resumo=%s toggle=%s, %d parágrafo(s) em %d requisição(ões)",
        page_id,
        heading_id,
        toggle_id,
        total,
        requisicoes,
    )
    return SummaryRegion(
        summary_block_id=heading_id,
        toggle_block_id=toggle_id,
        paragraphs=total,
        requests=requisicoes,
    )


def read_transcript(client: NotionClient, page_id: str) -> str:
    """Lê de volta a transcrição da página, descendo no bloco recolhível.

    Existe para o teste de integração (T053), e a descida explícita é o ponto: pela API
    crua a leitura devolve **só o primeiro nível** — o toggle vem com `has_children:
    true` e exige chamada adicional. Isso **diverge** de conectores de alto nível, que
    descem sozinhos (medido em T066); quem escreve contra a API direta não pode contar com isso
    (D-22, validation-log.md § T066).

    **Lê qualquer tipo de bloco, e isso é a correção de um bug real.** A primeira versão só
    aceitava `paragraph` — e depois de a análise gravar um resumo, o bloco que começa com
    `# Reunião …` **deixa de ser** `paragraph`: o conector re-serializa a página inteira a
    partir do markdown e reinterpreta aquele bloco como `heading_1`. O leitor estreito
    devolvia string vazia e a verificação de integridade acusava perda de transcrição que
    nunca aconteceu (validation-log.md § D-01).
    """
    for bloco in _children(client, page_id):
        if bloco.get("type") != "toggle":
            continue
        rotulo = _plain_text(bloco["toggle"].get("rich_text"))
        if rotulo != TRANSCRIPT_TOGGLE:
            continue
        partes = [_block_text(filho) for filho in _children(client, bloco["id"])]
        return "\n".join(parte for parte in partes if parte)
    return ""


def _block_text(bloco: dict[str, Any]) -> str:
    """Texto de um bloco, qualquer que seja o tipo."""
    tipo = bloco.get("type")
    corpo = bloco.get(tipo) if tipo else None
    if not isinstance(corpo, dict):
        return ""
    return _plain_text(corpo.get("rich_text"))


#: Marcadores de bloco do markdown que o conector **consome** ao re-serializar a página.
#: A lista é o que foi medido, não o que a especificação do markdown permitiria.
_BLOCK_MARKERS = ("###### ", "##### ", "#### ", "### ", "## ", "# ", "- ", "* ", "> ")


def normalize_for_comparison(texto: str) -> str:
    """Tira os marcadores de bloco que o conector consome, para comparar **conteúdo**.

    Necessária porque o Notion é **espelho**, não fonte da verdade (FR-022), e o conector
    normaliza a tipagem dos blocos na primeira vez que a análise grava um resumo: um bloco
    cujo texto começa com `# ` passa a ser `heading_1` e perde os dois caracteres do
    marcador. Medido: a transformação é **idempotente** — a segunda análise não morde mais
    nada — e atinge só os marcadores, nunca o conteúdo das falas.

    Comparar com esta normalização é o que permite afirmar "a transcrição está íntegra" sem
    afirmar de menos (ignorando a divergência) nem de mais (chamando de perda o que é
    reformatação de marcador).
    """
    linhas = []
    for linha in texto.split("\n"):
        for marcador in _BLOCK_MARKERS:
            if linha.startswith(marcador):
                linha = linha[len(marcador) :]
                break
        linhas.append(linha.strip())
    return "\n".join(linha for linha in linhas if linha).strip()


def _children(client: NotionClient, block_id: str) -> list[dict[str, Any]]:
    """Todos os filhos de um bloco, seguindo a paginação de 100 em 100."""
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
