"""Escrita em `config/glossario.txt`: acréscimo, e promoção pela segunda ocorrência.

A leitura do glossário para o reconhecimento continua em `config.load_glossary`, que aplica
o orçamento de tokens e não muda nesta feature (FR-079a). Aqui fica só a **escrita**, que é
matéria própria porque é onde SC-023 vive: *"nenhuma aprovação faz o glossário perder termos
aprovados antes nem edições manuais do usuário — zero perdas"*.

Três invariantes governam cada função deste módulo:

- **Acréscimo, nunca reescrita** (FR-079). O arquivo é aberto em modo de anexação e as
  linhas existentes — inclusive comentários e anotações do usuário no fim da linha — voltam
  byte a byte. Nada é reordenado.
- **Promoção só com duas ocorrências** (FR-080h), e ela acontece **sozinha** quando o termo
  atinge a segunda, sem pedir aprovação de novo (FR-080i). O usuário já aprovou na primeira
  vez; pedir outra transformaria o critério de frequência em burocracia.
- **Edição manual vence a promoção** (FR-080j). Um termo que o usuário removeu à mão não
  volta: `promovido = true` no estado é a memória de que ele já subiu uma vez, e é o que
  impede a colheita de recolocá-lo a cada execução.

Por que enviesar é caro, e por que o alvo de termos é baixo: a spec 001 mediu, nesta
máquina, tempo +29% e texto espúrio +16% com o glossário cheio — e `term sheet`, um termo
que já funcionava, **regrediu** de 8 acertos para 6. Mais termos não é melhor, e é por isso
que a lista de correções existe como caminho separado para o vocabulário grande.
"""

from __future__ import annotations

from pathlib import Path
from typing import Iterable

from ..logging_setup import get_logger
from .candidates import normalize_term
from .state import VocabularyState

log = get_logger("vocabulary.glossary")

#: Nome do arquivo em `config/`.
GLOSSARY_FILENAME = "glossario.txt"

#: Faixa de termos em que a eficácia não degrada, medida na spec 001. **Não** é o teto
#: técnico: aquele é do modelo (223 tokens ≈ 800 caracteres) e é aplicado por
#: `config.load_glossary`, que corta em termo inteiro e registra o descarte no log.
GLOSSARY_TERM_TARGET = 60

#: Ocorrências em reuniões distintas para um termo subir ao reconhecimento (FR-080h).
PROMOTION_THRESHOLD = 2


def read_terms(path: Path) -> list[str]:
    """As linhas de termo do arquivo, na ordem em que estão, sem comentários nem brancos.

    Devolve a linha **como o usuário a escreveu**, inclusive uma anotação depois do termo:
    quem lê para comparar usa `normalize_term`, e quem reescreve não reescreve nada.
    """
    caminho = Path(path)
    if not caminho.exists():
        return []
    try:
        linhas = caminho.read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeDecodeError) as erro:
        log.warning("não foi possível ler o glossário %s: %s", caminho, erro)
        return []
    return [linha.strip() for linha in linhas if linha.strip() and not linha.strip().startswith("#")]


def _chaves(termos: Iterable[str]) -> set[str]:
    """Formas normalizadas presentes, para a comparação de FR-074a.

    Uma linha com anotação (`term sheet   # meu`) é comparada pelo termo, não pela linha
    inteira: senão o mesmo termo entraria de novo por causa do comentário.
    """
    chaves: set[str] = set()
    for linha in termos:
        termo = linha.split("#", 1)[0].strip()
        if termo:
            chaves.add(normalize_term(termo))
    return chaves


def append_terms(path: Path, termos: Iterable[str]) -> list[str]:
    """Acrescenta ao glossário os termos que ainda não estão lá. Devolve os que entraram.

    A comparação usa a regra de igualdade de termo (FR-074a): "CORTAÇO" não entra ao lado de
    "Cortaço", porque seriam duas vagas do orçamento gastas com o mesmo termo.
    """
    caminho = Path(path)
    existentes = read_terms(caminho)
    presentes = _chaves(existentes)

    novos: list[str] = []
    for termo in termos:
        limpo = termo.strip()
        if not limpo:
            continue
        chave = normalize_term(limpo)
        if chave in presentes:
            continue
        presentes.add(chave)
        novos.append(limpo)

    if not novos:
        return []

    caminho.parent.mkdir(parents=True, exist_ok=True)
    prefixo = ""
    if caminho.exists():
        texto = caminho.read_text(encoding="utf-8-sig")
        if texto and not texto.endswith("\n"):
            prefixo = "\n"
    with caminho.open("a", encoding="utf-8", newline="\n") as arquivo:
        arquivo.write(prefixo + "".join(f"{termo}\n" for termo in novos))

    log.info("%d termo(s) acrescentado(s) ao glossário %s: %s", len(novos), caminho, ", ".join(novos))
    return novos


def promote_terms(path: Path, state: VocabularyState) -> list[str]:
    """Sobe ao glossário os termos com ocorrências bastantes. Devolve os promovidos.

    Ordenados por frequência (FR-081): o mais recorrente entra primeiro, de modo que se o
    orçamento apertar, o que ficou de fora é o menos usado — e o relatório mostra a lista
    com a contagem à vista para o usuário decidir (FR-081b).

    Um termo já marcado como `promovido` no estado **não** é reposto: se ele não está no
    arquivo, é porque o usuário o removeu, e recolocá-lo faria a remoção nunca durar
    (FR-080j).
    """
    presentes = _chaves(read_terms(path))

    elegiveis = [
        entrada
        for entrada in state.by_frequency()
        if entrada.ocorrencias >= PROMOTION_THRESHOLD
        and not entrada.promovido
        and normalize_term(entrada.term) not in presentes
    ]
    if not elegiveis:
        return []

    promovidos = append_terms(path, [entrada.term for entrada in elegiveis])
    for termo in promovidos:
        state.mark_promoted(termo)
    return promovidos


def over_budget(path: Path, state: VocabularyState | None = None) -> list[str]:
    """O glossário passou do alvo? Devolve os termos com a frequência à vista, ou vazio.

    FR-081 pede os termos **ordenados pela frequência de uso — em quantas reuniões cada um
    apareceu — para que o usuário decida o que fica com esse dado à vista**. Então a lista
    sai do **menos** para o mais frequente: o começo dela é a resposta à pergunta "o que
    posso tirar", que é a pergunta que o usuário tem quando lê isto.

    Termo sem entrada no estado aparece com `?` em vez de zero. É o caso de quem escreveu à
    mão (FR-079c), e chamá-lo de "0 reuniões" seria afirmar o que não se sabe — e sugerir
    que ele é o primeiro a sair.

    Quem corta é **sempre** o usuário (FR-081b). Esta função ordena e informa; nada aqui
    remove termo nenhum.
    """
    termos = read_terms(path)
    if len(termos) <= GLOSSARY_TERM_TARGET:
        return []

    def contagem(linha: str) -> tuple[int, str]:
        termo = linha.split("#", 1)[0].strip()
        entrada = state.get(termo) if state is not None else None
        # Sem estado, todos empatam e a ordem do arquivo prevalece — estável e previsível.
        return (entrada.ocorrencias if entrada else 10**6), termo

    ordenados = sorted(termos, key=contagem)
    saida: list[str] = []
    for linha in ordenados:
        termo = linha.split("#", 1)[0].strip()
        entrada = state.get(termo) if state is not None else None
        quantas = f"{entrada.ocorrencias} reuniões" if entrada else "? reuniões"
        saida.append(f"{termo} ({quantas})")
    return saida
