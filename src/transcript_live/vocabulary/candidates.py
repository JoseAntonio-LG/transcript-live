"""Leitura do item de candidato e a regra de igualdade **entre termos**.

Há duas regras de igualdade nesta feature, e confundi-las é o erro que destruiria dados:

| Regra | Onde se aplica | Sensibilidade |
|---|---|---|
| **Igualdade de termo** (FR-074) | agrupar candidatos, ver se já está no vocabulário, ver se já foi recusado | ignora acento, caixa e espaços nas bordas |
| **Casamento de correção** (FR-080c) | substituir texto na transcrição | literal, com fronteira de palavra |

A primeira é frouxa de propósito: "Mauricio" e "Maurício" são a mesma pessoa, e tratá-los
como dois termos gastaria duas vagas do orçamento e reproporia um recusado por diferença de
acento. A segunda é rígida de propósito: se fosse frouxa, "ciclo" casaria com "SICRO" e
toda ocorrência legítima da palavra seria destruída. Esta regra vive aqui; a outra vive em
`corrections.py`, e elas nunca se encontram.

**Abreviações não são agrupadas por nenhuma das duas.** "Maur." e "Maurício" exigiriam
adivinhar identidade — às vezes é a mesma pessoa e às vezes não, e quem sabe é o usuário.
Ele recusa o que não quiser.

## Formato do item, e por que ele não tem sintaxe

```text
<grafia proposta>  ⟵  <forma encontrada>  ·  <justificativa>
```

O usuário edita o texto livremente na página (FR-083a). Para trocar "Vandelei" por
"Wanderlei" basta reescrever a palavra: não há chave, aspas nem colchete a decorar. Os
separadores `⟵` e `·` foram escolhidos por não ocorrerem em texto natural e por **não
passarem por escape** no round-trip do conector, que devolve colchetes escapados
(`\\[00:04\\]`, medido em T066).

**Um item que não casa o formato é pulado, nunca interpretado por aproximação** (FR-083h).
"marcar depois" é o caso real: um recado que o usuário escreveu para si e marcou. Deduzir
"marcar" como termo poria uma palavra comum na lista de correções.
"""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass
from enum import Enum
from typing import Iterable

#: Separa a grafia proposta da forma encontrada.
ARROW = "⟵"

#: Separa a forma encontrada da justificativa.
DOT = "·"

#: Prefixo que a colheita põe no item aplicado (FR-083e).
APPLIED_MARK = "✅"


def normalize_term(texto: str) -> str:
    """Forma canônica para **comparar** termos: sem acento, sem caixa, sem bordas.

    É chave de comparação e nunca texto para o usuário. Se vazasse para o glossário,
    "Maurício" entraria como "mauricio" e o reconhecimento aprenderia a grafia errada —
    pelo próprio mecanismo que existe para corrigir grafias.

    Espaços internos são colapsados: "term  sheet" e "term sheet" são o mesmo termo, porque
    a diferença é de digitação e não de identidade.
    """
    sem_acento = "".join(
        caractere
        for caractere in unicodedata.normalize("NFD", texto.strip())
        if unicodedata.category(caractere) != "Mn"
    )
    return " ".join(sem_acento.casefold().split())


def same_term(a: str, b: str) -> bool:
    """Os dois são o mesmo termo pela regra de FR-074?"""
    return normalize_term(a) == normalize_term(b)


def group_terms(termos: Iterable[str]) -> dict[str, list[str]]:
    """Agrupa variações do mesmo termo, preservando a ordem de entrada.

    A chave é a forma normalizada; o valor é a lista de grafias como apareceram, e a
    **primeira** é a canônica. A primeira vence porque é a que a análise propôs, e
    reescrevê-la por conta própria seria decidir grafia pelo usuário.
    """
    grupos: dict[str, list[str]] = {}
    for termo in termos:
        grupos.setdefault(normalize_term(termo), []).append(termo)
    return grupos


@dataclass(frozen=True)
class ParsedCandidate:
    """As três partes de um item legível."""

    proposed: str
    found: str
    justification: str


class ItemKind(str, Enum):
    """O que fazer com um item da área de candidatos."""

    #: Já colhido numa execução anterior: carrega o prefixo `✅` e é ignorado.
    APLICADO = "aplicado"
    #: Marcado e legível: entra no vocabulário.
    APROVADO = "aprovado"
    #: Desmarcado e legível: a recusa é registrada para não ser reproposto.
    RECUSADO = "recusado"
    #: Texto que não casa o formato. Pulado, preservado e relatado.
    NAO_INTERPRETADO = "nao_interpretado"


def candidate_line(proposed: str, found: str, justification: str = "") -> str:
    """Monta o texto do item, no formato que a colheita lê de volta."""
    partes = f"{proposed.strip()}  {ARROW}  {found.strip()}"
    if justification.strip():
        partes += f"  {DOT}  {justification.strip()}"
    return partes


def parse_candidate_text(texto: str) -> ParsedCandidate | None:
    """Lê o item, ou devolve `None` quando não casa o formato.

    `None` significa "não sei", e quem chama **precisa** tratar isso como não-interpretado
    em vez de tentar salvar o item: adivinhar aqui é exatamente o que FR-083h proíbe.
    """
    limpo = (texto or "").strip()
    if limpo.startswith(APPLIED_MARK):
        limpo = limpo[len(APPLIED_MARK) :].strip()
    if ARROW not in limpo:
        return None

    esquerda, _, resto = limpo.partition(ARROW)
    proposta = esquerda.strip()
    direita, _, justificativa = resto.partition(DOT)
    encontrada = direita.strip()

    if not proposta or not encontrada:
        return None
    return ParsedCandidate(
        proposed=proposta,
        found=encontrada,
        justification=justificativa.strip(),
    )


def classify(texto: str, *, checked: bool) -> tuple[ItemKind, ParsedCandidate | None]:
    """Decide o destino do item a partir do texto e do estado da caixa.

    A marca `✅` vence a caixa: um item já aplicado que o usuário desmarcou por acidente
    não pode virar recusa, porque o termo já está no vocabulário e registrar recusa dele
    contradiria o arquivo. Só o **prefixo** conta — um `✅` digitado na justificativa não
    silencia um candidato que nunca foi colhido.
    """
    limpo = (texto or "").strip()
    if limpo.startswith(APPLIED_MARK):
        return ItemKind.APLICADO, parse_candidate_text(limpo)

    dados = parse_candidate_text(limpo)
    if dados is None:
        # Vale para marcado e desmarcado: sem termo legível não há o que aprovar nem o que
        # recusar, e inventar um poluiria o estado com uma recusa que o usuário nunca fez.
        return ItemKind.NAO_INTERPRETADO, None
    return (ItemKind.APROVADO if checked else ItemKind.RECUSADO), dados
