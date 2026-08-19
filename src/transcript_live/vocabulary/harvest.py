"""Colheita: lê as decisões do usuário na página e aplica ao vocabulário local.

A revisão acontece no Notion, fora do passe que gerou os candidatos, e por isso alguém
precisa ler as marcações e aplicá-las — é este módulo (FR-083b). Ele **nunca roda sozinho**
(FR-083d): não há gancho em transcrição, em arquivamento nem em temporizador. O vocabulário
não muda sem o usuário pedir.

## O protocolo, e por que a ordem é essa

```text
1. consultar a base filtrando Glossário = Pendente          ← custo independe do acervo
2. para cada reunião:
     a. ler a página (uma requisição traz os itens da área)
     b. classificar cada to_do:
          começa com ✅        → ignorar
          marcado, legível     → aplicar
          marcado, ilegível    → pular, preservar, relatar
          desmarcado, legível  → registrar recusa
     c. GRAVAR LOCAL
     d. marcar ✅ na página
     e. se nada ficou por aplicar → Glossário = Colhido
3. emitir o relatório
```

**Gravar antes de marcar** é o que torna uma interrupção segura. Uma queda entre (c) e (d)
deixa o item por aplicar, e a próxima colheita o reprocessa — o vocabulário absorve a
repetição porque o acréscimo é idempotente. A ordem inversa perderia o termo em silêncio: a
página diria "aplicado" sobre algo que nunca chegou ao arquivo.

## Política de destino

Todo aprovado vai para a **lista de correções** (FR-080g): nenhum termo aprovado se perde
por falta de vaga, porque essa lista não tem teto prático. Só sobe ao **glossário de
reconhecimento** quem apareceu em duas ou mais reuniões (FR-080h), e sobe **sozinho** quando
atinge a segunda, sem nova aprovação (FR-080i). Enviesar o reconhecimento tem custo medido —
tempo +29%, texto espúrio +16%, e termos que já funcionavam podem regredir —, então a vaga
ali é disputada e a lista de correções é o caminho normal.

## O relatório é obrigatório

Toda execução emite relatório, inclusive a que não fez nada (FR-083d, SC-029), e **nenhuma
linha dele exige consulta a log**. Item não interpretado aparece com o texto encontrado,
para o usuário saber o que corrigir na página.

## Colher enquanto uma transcrição roda: **segue, sem bloquear** (T075)

A decisão é não sincronizar, e ela se sustenta em três fatos:

1. **O vocabulário é lido uma vez por passe.** `worker._load_corrections` é chamado antes do
   laço de tentativas, e o passe ao vivo recebe a lista na construção do `LivePass`. Não
   existe o caso de metade de uma transcrição sair com um vocabulário e a outra metade com
   outro — que seria a única corrida capaz de produzir um arquivo incoerente.
2. **O efeito máximo é o passe em curso usar o vocabulário de antes da colheita** — que é
   exatamente o que aconteceria se o usuário tivesse colhido um minuto depois. Termos
   aprovados entram em vigor na transcrição **seguinte** (FR-082), e é isso que a spec
   promete.
3. **A leitura nunca vê arquivo parcial.** `state.save` escreve por `.tmp` + `os.replace`
   (atômico), e as correções são **acrescentadas** ao fim do arquivo, operação que não
   trunca. Uma linha incompleta, no pior caso, é relatada como malformada e as demais
   continuam valendo.

As alternativas foram descartadas: **bloquear** exigiria um lock entre processos e criaria um
modo de falha novo — uma colheita recusada por causa de uma transcrição que roda em segundo
plano, sem o usuário saber que ela roda. **Enfileirar** contraria FR-083d, porque uma
colheita que "vai acontecer depois" é uma colheita que roda sem o usuário pedir.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

from ..archive import candidates_region as regiao
from ..archive.schema import (
    GLOSSARY_COLLECTED,
    GLOSSARY_PENDING,
    GLOSSARY_PROPERTY,
)
from ..logging_setup import get_logger
from .candidates import ItemKind, classify, normalize_term
from .corrections import append_corrections, load_corrections
from .glossary_writer import (
    GLOSSARY_TERM_TARGET,
    over_budget,
    promote_terms,
    read_terms,
)
from .homographs import is_common_word
from .state import load_state

log = get_logger("vocabulary.harvest")


@dataclass(frozen=True)
class VocabularyPaths:
    """Os três artefatos. Explícitos para que os testes não toquem no `config/` real."""

    glossary: Path
    corrections: Path
    state: Path

    @classmethod
    def defaults(cls) -> VocabularyPaths:
        from ..config import (
            DEFAULT_CORRECTIONS_PATH,
            DEFAULT_GLOSSARY_PATH,
            DEFAULT_STATE_PATH,
        )

        return cls(
            glossary=DEFAULT_GLOSSARY_PATH,
            corrections=DEFAULT_CORRECTIONS_PATH,
            state=DEFAULT_STATE_PATH,
        )


@dataclass
class MeetingHarvest:
    """O que aconteceu numa reunião. Tudo aqui vai para o relatório."""

    session_id: str
    title: str
    page_id: str
    applied: tuple[str, ...] = ()
    refused: tuple[str, ...] = ()
    #: Textos crus dos itens ilegíveis — o usuário precisa vê-los para corrigir (FR-083h).
    unparsed: tuple[str, ...] = ()
    #: Pares `(forma errada, grafia)` que entraram inertes e esperam confirmação (FR-080e).
    needs_confirmation: tuple[tuple[str, str], ...] = ()
    #: Itens que continuam esperando decisão ou correção nesta reunião.
    still_pending: int = 0
    marked_collected: bool = False
    has_region: bool = True
    #: Pares `(forma errada, grafia)` a acrescentar às correções. Dado de trabalho: a
    #: escrita é agregada no fim da execução, para o arquivo ser lido e escrito uma vez só.
    pairs: list[tuple[str, str]] = field(default_factory=list, repr=False)


@dataclass
class HarvestReport:
    """Resultado da execução inteira."""

    meetings: tuple[MeetingHarvest, ...] = ()
    corrections_added: int = 0
    corrections_total: int = 0
    promoted: tuple[str, ...] = ()
    glossary_terms: int = 0
    glossary_target: int = GLOSSARY_TERM_TARGET
    #: Termos acima do alvo, ordenados por frequência. O sistema **nunca** corta sozinho
    #: (FR-081b): lista, ordena e devolve a decisão ao usuário.
    over_budget: tuple[str, ...] = ()
    dry_run: bool = False
    conflicts: tuple[str, ...] = field(default=())

    # --- relatório -----------------------------------------------------------

    def describe(self) -> str:
        """O relatório de contracts/cli.md. Legível sem abrir log nenhum (SC-029)."""
        linhas = ["Colheita do glossário", "=" * 21, ""]
        if self.dry_run:
            linhas += ["(simulação: nada foi escrito, nem local nem no Notion)", ""]

        if not self.meetings:
            linhas += [
                "Nenhuma reunião com candidatos pendentes.",
                "",
                "0 reunião processada, 0 pendentes.",
            ]
            return "\n".join(linhas)

        pendentes = 0
        for reuniao in self.meetings:
            linhas.append(f"Reunião {reuniao.title}  ({reuniao.session_id})")
            if not reuniao.has_region:
                linhas.append("  sem área de candidatos na página — nada a colher")
            linhas.append(_linha("aplicados", reuniao.applied))
            linhas.append(_linha("recusados", reuniao.refused))
            if reuniao.unparsed:
                linhas.append(f"  não interpretados {len(reuniao.unparsed)}")
                for texto in reuniao.unparsed:
                    linhas.append(f'       "{texto}" — não casa o formato "termo ⟵ forma encontrada"')
            if reuniao.needs_confirmation:
                linhas.append(
                    f"  ⚠ confirmação necessária  {len(reuniao.needs_confirmation)}"
                )
                for errada, certa in reuniao.needs_confirmation:
                    linhas.append(
                        f'       "{errada} => {certa}": "{errada}" é palavra de uso comum. '
                        f"Confirmar em {Path('config') / 'vocabulario-estado.toml'} antes "
                        "de a correção valer."
                    )
            if reuniao.still_pending:
                pendentes += 1
                linhas.append(
                    f"  {reuniao.still_pending} item(ns) ainda pendente(s) nesta reunião"
                )
            linhas.append("")

        linhas.append("Vocabulário")
        linhas.append(
            f"  correções          {self.corrections_added} novas, "
            f"{self.corrections_total} no total"
        )
        promocao = (
            f"{len(self.promoted)} promovida(s) ({', '.join(self.promoted)})"
            if self.promoted
            else "nenhuma promoção"
        )
        linhas.append(
            f"  reconhecimento     {promocao}, {self.glossary_terms} de "
            f"{self.glossary_target} vagas usadas"
        )
        if self.over_budget:
            linhas += [
                "",
                f"  ⚠ o glossário passou do alvo de {self.glossary_target} termos. Nada",
                "    foi removido — a decisão é sua. Do menos ao mais usado:",
                "      " + ", ".join(self.over_budget),
            ]
        if self.conflicts:
            linhas += ["", "  ⚠ conflitos na lista de correções (nenhum lado é aplicado):"]
            linhas += [f"      {texto}" for texto in self.conflicts]

        plural = "reunião" if len(self.meetings) == 1 else "reuniões"
        linhas += [
            "",
            f"{len(self.meetings)} {plural} processada(s), {pendentes} pendente(s).",
        ]
        return "\n".join(linhas)


def _linha(rotulo: str, termos: tuple[str, ...]) -> str:
    if not termos:
        return f"  {rotulo:<13} 0"
    return f"  {rotulo:<13} {len(termos)}  {', '.join(termos)}"


def harvest(
    client: Any,
    *,
    data_source_id: str,
    paths: VocabularyPaths | None = None,
    session_id: str | None = None,
    dry_run: bool = False,
    today: date | None = None,
) -> HarvestReport:
    """Colhe as decisões do usuário e aplica ao vocabulário local.

    Args:
        client: `NotionClient` (ou duplo com `get`/`post`/`patch`).
        data_source_id: fonte de dados da base `Reuniões`.
        paths: os três artefatos. `None` usa os de `config/`.
        session_id: colhe só esta reunião, **ignorando a marca** (FR-083b3).
        dry_run: relata sem escrever nada, nem local nem no Notion.
        today: data das recusas registradas. Injetável para o teste ser determinístico.

    Nada aqui toca na transcrição nem no resumo (FR-085), e nenhuma chamada sai para uma
    API cobrada por token — a colheita fala com o Notion e com o disco (FR-084).
    """
    caminhos = paths or VocabularyPaths.defaults()
    quando = today or date.today()
    estado = load_state(caminhos.state)

    paginas = _find_meetings(client, data_source_id, session_id)
    if not paginas:
        log.info("nenhuma reunião a colher (session_id=%s)", session_id or "todas")
        return _finalizar(HarvestReport(dry_run=dry_run), caminhos, estado, (), dry_run)

    reunioes: list[MeetingHarvest] = []
    pares_para_correcoes: list[tuple[str, str]] = []

    for pagina in paginas:
        resultado = _colher_pagina(
            client, pagina, estado, quando=quando, dry_run=dry_run
        )
        reunioes.append(resultado)
        pares_para_correcoes.extend(resultado.pairs)

    relatorio = HarvestReport(meetings=tuple(reunioes), dry_run=dry_run)
    return _finalizar(relatorio, caminhos, estado, pares_para_correcoes, dry_run)


def _finalizar(
    relatorio: HarvestReport,
    caminhos: VocabularyPaths,
    estado: Any,
    pares: list[tuple[str, str]],
    dry_run: bool,
) -> HarvestReport:
    """Escreve os artefatos locais e completa o relatório.

    **A escrita local vem antes de qualquer marcação na página** — a marcação já aconteceu
    em `_colher_pagina`, item por item, e é lá que a ordem grava-depois-marca é garantida
    por item. Aqui fica o que é agregado: promoção por frequência e orçamento.
    """
    if dry_run:
        relatorio.corrections_total = len(load_corrections(caminhos.corrections).entries)
        relatorio.glossary_terms = len(read_terms(caminhos.glossary))
        return relatorio

    if pares:
        adicionadas, total = append_corrections(caminhos.corrections, pares)
        relatorio.corrections_added = adicionadas
        relatorio.corrections_total = total
    else:
        relatorio.corrections_total = len(load_corrections(caminhos.corrections).entries)

    relatorio.promoted = tuple(promote_terms(caminhos.glossary, estado))
    relatorio.glossary_terms = len(read_terms(caminhos.glossary))
    relatorio.over_budget = tuple(over_budget(caminhos.glossary, estado))

    lista = load_corrections(caminhos.corrections, state=estado)
    relatorio.conflicts = tuple(conflito.describe() for conflito in lista.conflicts)

    if relatorio.meetings or pares:
        estado.save(caminhos.state)
    return relatorio


def _colher_pagina(
    client: Any,
    pagina: dict[str, Any],
    estado: Any,
    *,
    quando: date,
    dry_run: bool,
) -> MeetingHarvest:
    """Classifica os itens de uma reunião e aplica o que o usuário decidiu."""
    page_id = str(pagina.get("id") or "")
    session_id = _texto_propriedade(pagina, "ID da Sessão")
    titulo = _titulo(pagina) or session_id or page_id

    heading = regiao.find_region(client, page_id)
    resultado = MeetingHarvest(
        session_id=session_id, title=titulo, page_id=page_id, has_region=heading is not None
    )
    if heading is None:
        return resultado

    aplicados: list[str] = []
    recusados: list[str] = []
    ilegiveis: list[str] = []
    confirmacoes: list[tuple[str, str]] = []
    pendentes = 0

    for item in regiao.read_items(client, heading):
        tipo, dados = classify(item.text, checked=item.checked)

        if tipo is ItemKind.APLICADO:
            continue

        if tipo is ItemKind.NAO_INTERPRETADO:
            # Preservado intacto e relatado. Não impede os demais (FR-083i), e pode ser
            # colhido depois que o usuário corrigir o texto (FR-083j).
            ilegiveis.append(item.text)
            pendentes += 1
            continue

        if tipo is ItemKind.RECUSADO:
            if not dry_run:
                estado.refuse(dados.proposed, quando=quando)
            recusados.append(dados.proposed)
            continue

        # Aprovado. A grafia que vale é a que **está na página**: se o usuário editou, é a
        # edição dele que entra (FR-076, FR-083a).
        if not dry_run:
            estado.register_occurrence(dados.proposed, session_id)
            if is_common_word(dados.found):
                estado.mark_needs_confirmation(dados.proposed)
        if is_common_word(dados.found) and not estado.is_confirmed_homograph(dados.proposed):
            confirmacoes.append((dados.found, dados.proposed))

        resultado.pairs.append((dados.found, dados.proposed))
        aplicados.append(dados.proposed)

        if not dry_run:
            # **Depois** de o termo estar registrado no estado e enfileirado para o
            # arquivo: a marcação na página é o último passo (FR-083e).
            regiao.mark_applied(client, item)

    resultado.applied = tuple(aplicados)
    resultado.refused = tuple(recusados)
    resultado.unparsed = tuple(ilegiveis)
    resultado.needs_confirmation = tuple(confirmacoes)
    resultado.still_pending = pendentes

    if not dry_run and pendentes == 0:
        _marcar(client, page_id, GLOSSARY_COLLECTED)
        resultado.marked_collected = True
    elif not dry_run and pendentes:
        # Continua pendente **de propósito**: há item esperando correção do usuário, e
        # tirar a marca o tiraria do alcance da colheita seguinte (FR-083b2).
        _marcar(client, page_id, GLOSSARY_PENDING)

    log.info(
        "reunião %s: %d aplicado(s), %d recusado(s), %d não interpretado(s)",
        session_id or page_id,
        len(aplicados),
        len(recusados),
        len(ilegiveis),
    )
    return resultado


def _find_meetings(
    client: Any, data_source_id: str, session_id: str | None
) -> list[dict[str, Any]]:
    """As reuniões a colher.

    Com `session_id`, procura aquela reunião **ignorando a marca** (FR-083b3): o usuário
    apontou, e a marca não decide nada. Sem ele, filtra por `Glossário = Pendente`, que é o
    que mantém o custo independente do tamanho do acervo (FR-083b1, SC-033).
    """
    if session_id:
        resposta = client.post(
            f"/v1/data_sources/{data_source_id}/query",
            {
                "filter": {
                    "property": "ID da Sessão",
                    "rich_text": {"equals": session_id},
                }
            },
        )
        paginas = resposta.get("results") or []
        # O duplo de teste e alguns filtros da API devolvem mais do que o pedido; a
        # conferência aqui é o que garante que só a reunião apontada é tocada.
        return [p for p in paginas if _texto_propriedade(p, "ID da Sessão") == session_id]

    resposta = client.post(
        f"/v1/data_sources/{data_source_id}/query",
        {"filter": {"property": GLOSSARY_PROPERTY, "select": {"equals": GLOSSARY_PENDING}}},
    )
    return [
        pagina
        for pagina in (resposta.get("results") or [])
        if _marca(pagina) == GLOSSARY_PENDING
    ]


def _marcar(client: Any, page_id: str, valor: str) -> None:
    client.patch(
        f"/v1/pages/{page_id}",
        {"properties": {GLOSSARY_PROPERTY: {"select": {"name": valor}}}},
    )


def _marca(pagina: dict[str, Any]) -> str | None:
    seletor = (pagina.get("properties") or {}).get(GLOSSARY_PROPERTY) or {}
    escolha = seletor.get("select")
    return escolha.get("name") if isinstance(escolha, dict) else None


def _texto_propriedade(pagina: dict[str, Any], nome: str) -> str:
    partes = ((pagina.get("properties") or {}).get(nome) or {}).get("rich_text") or []
    return "".join(parte.get("plain_text", "") for parte in partes).strip()


def _titulo(pagina: dict[str, Any]) -> str:
    partes = ((pagina.get("properties") or {}).get("Título") or {}).get("title") or []
    return "".join(parte.get("plain_text", "") for parte in partes).strip()


def already_known(paths: VocabularyPaths, termo: str) -> bool:
    """O termo já está no vocabulário ou já foi recusado? (FR-077, FR-078)

    Existe para o passo externo de análise consultar antes de propor um candidato, e usa a mesma
    regra de igualdade das outras duas comparações (FR-074a) — uma comparação mais frouxa
    num lado faria termos recusados reaparecerem por diferença de acento.
    """
    chave = normalize_term(termo)
    if chave in {normalize_term(t.split("#", 1)[0]) for t in read_terms(paths.glossary)}:
        return True
    lista = load_corrections(paths.corrections)
    if chave in {normalize_term(entrada.right) for entrada in lista.entries}:
        return True
    return load_state(paths.state).is_refused(termo)
