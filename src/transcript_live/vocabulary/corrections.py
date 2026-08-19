"""Lista de correções: `config/correcoes.txt` e a aplicação ao texto.

Este é o único módulo da feature que **altera o texto entregue ao usuário**, e por isso o
único capaz de destruir informação. O caso que dita o desenho é real: a transcrição de 18/08
pode escrever "ciclo" no lugar de uma sigla como "SICRO" — e "ciclo" é palavra corrente
em português.

Três decisões seguem daí, todas restritivas:

1. **Casamento literal**, sensível a acento e a caixa, delimitado por fronteira de palavra
   (FR-080c). Sem semelhança aproximada, sem normalização, sem stemming. A regra frouxa de
   igualdade entre termos (FR-074) vive em `candidates.py` e **não** entra aqui.
2. **Confirmação obrigatória** quando a forma errada é palavra de uso comum (FR-080e). A
   entrada fica no arquivo, inerte, até `homografo_confirmado = true` no estado.
3. **Conflito não é resolvido por conta própria.** Duas entradas com a mesma forma errada e
   destinos diferentes desativam as duas: escolher por ordem de linha seria decidir sem base
   num arquivo que o usuário edita à mão.

## Fronteira de palavra: `(?<!\\w)` e `(?!\\w)`, não `\\b`

`\\b` depende do que está de cada lado ser caractere de palavra, e formas com pontuação
quebram: em `Sra. Cava`, um `\\b` depois do `.` exigiria um `\\w` seguinte. Os *lookarounds*
negativos dizem exatamente o que se quer — "não emendado em outra palavra" — para qualquer
forma. É o que faz `SINAP => SINAPI` deixar "SINAPI" em paz em vez de produzir "SINAPII".

## Uma varredura, não uma por entrada

Todas as formas entram numa alternação única, ordenada por comprimento decrescente para que
a mais específica vença (`Sra. Cava` antes de `Cava`). O custo de aplicar 300 entradas fica
próximo do de aplicar uma — que é o que torna SC-034 alcançável — e a substituição **não
reentra** no texto já substituído, o que aplicação em sequência permitiria.

A capitalização de início de frase é uma segunda varredura, e só existe para formas erradas
que começam em minúscula: sem ela, "Fnep" no início da frase e "fnep" no meio exigiriam duas
entradas para o mesmo erro (R-04).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Sequence

from ..logging_setup import get_logger

log = get_logger("vocabulary.corrections")

#: Nome do arquivo em `config/`.
CORRECTIONS_FILENAME = "correcoes.txt"

#: Separador dos dois lados. Escolhido por não ocorrer em termo natural — `:` e `=`
#: apareceriam em jargão e em nome de arquivo.
SEPARATOR = "=>"

#: Pontuação que fecha uma frase, para a variante capitalizada. Inclui `:` e `;` porque
#: numa transcrição a fala costuma vir depois de dois-pontos.
_SENTENCE_END = r"[.!?…:;]"


@dataclass(frozen=True)
class Correction:
    """Uma entrada da lista, com o que decide se ela está em vigor."""

    wrong: str
    right: str
    #: Linha no arquivo, 1-based. Zero quando a entrada não veio de arquivo.
    line: int = 0
    #: A forma errada é palavra de uso comum? (FR-080e)
    requires_confirmation: bool = False
    #: O usuário confirmou no estado?
    confirmed: bool = False
    #: Desativada por conflito com outra entrada de mesma forma errada.
    conflicted: bool = False

    @property
    def active(self) -> bool:
        """Vale para a transcrição?"""
        if self.conflicted:
            return False
        return self.confirmed or not self.requires_confirmation


@dataclass(frozen=True)
class Conflict:
    """Mesma forma errada com destinos diferentes."""

    wrong: str
    rights: tuple[str, ...]
    lines: tuple[int, ...]

    def describe(self) -> str:
        destinos = " / ".join(self.rights)
        onde = ", ".join(str(n) for n in self.lines if n)
        sufixo = f" (linhas {onde})" if onde else ""
        return f'"{self.wrong}" aponta para {destinos}{sufixo}'


@dataclass
class CorrectionList:
    """As entradas do arquivo, mais o que a leitura descobriu sobre elas."""

    entries: tuple[Correction, ...] = ()
    conflicts: tuple[Conflict, ...] = ()
    #: Linhas que não casam o formato, com o número da linha. Relatadas, nunca silenciadas.
    malformed: tuple[tuple[str, int], ...] = ()
    source_path: Path | None = None
    _compiled: tuple[tuple[re.Pattern[str], dict[str, str], bool], ...] | None = field(
        default=None, repr=False, compare=False
    )

    # --- construção ----------------------------------------------------------

    @classmethod
    def from_pairs(
        cls,
        pares: Iterable[tuple[str, str]],
        *,
        state: object | None = None,
    ) -> CorrectionList:
        """Monta a lista a partir de pares já lidos. Usado pelos testes e pela colheita."""
        return _build([(errada, certa, 0) for errada, certa in pares], state=state, path=None)

    @property
    def active(self) -> tuple[Correction, ...]:
        return tuple(entrada for entrada in self.entries if entrada.active)

    @property
    def pending_confirmation(self) -> tuple[Correction, ...]:
        """Entradas que estão no arquivo e **não** valem, à espera de confirmação."""
        return tuple(
            entrada
            for entrada in self.entries
            if entrada.requires_confirmation and not entrada.confirmed
        )

    @property
    def pattern_count(self) -> int:
        """Quantas varreduras o texto sofre — **uma ou duas**, nunca uma por entrada.

        É a propriedade que torna SC-034 alcançável: 300 entradas custam praticamente o
        mesmo que uma, porque todas dividem a mesma alternação.
        """
        return len(self._patterns())

    # --- aplicação -----------------------------------------------------------

    def apply(self, texto: str) -> tuple[str, int]:
        """Aplica as correções em vigor. Devolve `(texto, quantas substituições)`.

        Texto que não casa nada volta idêntico, e o objeto original é devolvido quando não
        há nada a fazer — o passe definitivo chama isto uma vez por trecho, e uma reunião de
        uma hora tem centenas.
        """
        if not texto:
            return texto, 0
        total = 0
        resultado = texto
        for padrao, mapa, com_prefixo in self._patterns():
            # `_mapa` como argumento com valor padrão, e não por closure: a variável do laço
            # é reatribuída na iteração seguinte, e uma closure sobre ela é a armadilha
            # clássica de função definida dentro de laço.
            if com_prefixo:
                resultado, quantas = padrao.subn(
                    lambda casado, _mapa=mapa: casado.group(1) + _mapa[casado.group(2)],
                    resultado,
                )
            else:
                resultado, quantas = padrao.subn(
                    lambda casado, _mapa=mapa: _mapa[casado.group(0)], resultado
                )
            total += quantas
        return resultado, total

    # --- interno -------------------------------------------------------------

    def _patterns(self) -> tuple[tuple[re.Pattern[str], dict[str, str], bool], ...]:
        if self._compiled is None:
            object.__setattr__(self, "_compiled", _compile(self.active))
        return self._compiled  # type: ignore[return-value]


def _compile(
    ativas: Sequence[Correction],
) -> tuple[tuple[re.Pattern[str], dict[str, str], bool], ...]:
    """Compila as duas varreduras: casamento exato e variante de início de frase."""
    if not ativas:
        return ()

    exato: dict[str, str] = {}
    inicio: dict[str, str] = {}
    for entrada in ativas:
        exato.setdefault(entrada.wrong, entrada.right)
        primeira = entrada.wrong[:1]
        if primeira.islower():
            capitalizada = primeira.upper() + entrada.wrong[1:]
            if capitalizada != entrada.wrong:
                inicio.setdefault(
                    capitalizada, entrada.right[:1].upper() + entrada.right[1:]
                )

    padroes: list[tuple[re.Pattern[str], dict[str, str], bool]] = []

    # A mais longa primeiro: sem isso `Cava` decidiria antes de `Sra. Cava` e a entrada
    # mais específica nunca teria efeito.
    alternacao = "|".join(re.escape(forma) for forma in sorted(exato, key=len, reverse=True))
    padroes.append((re.compile(rf"(?<!\w)(?:{alternacao})(?!\w)"), exato, False))

    if inicio:
        alternacao_inicio = "|".join(
            re.escape(forma) for forma in sorted(inicio, key=len, reverse=True)
        )
        # Grupo 1 é o que precede o início de frase, e volta intacto na substituição.
        # `re.MULTILINE` faz `^` valer por linha: uma fala por linha é o formato do texto.
        padroes.append(
            (
                re.compile(
                    rf"(^|{_SENTENCE_END}[\"')\]]?\s+)({alternacao_inicio})(?!\w)",
                    re.MULTILINE,
                ),
                inicio,
                True,
            )
        )
    return tuple(padroes)


def parse_correction_line(linha: str) -> tuple[str, str] | None:
    """`FNEP => FINEP` → `("FNEP", "FINEP")`. `None` quando a linha não casa o formato.

    Lado vazio é recusado: uma forma errada vazia casaria a string vazia em toda posição do
    texto, e uma forma correta vazia apagaria o termo em vez de corrigi-lo.
    """
    if SEPARATOR not in linha:
        return None
    errada, _, certa = linha.partition(SEPARATOR)
    errada, certa = errada.strip(), certa.strip()
    if not errada or not certa:
        return None
    return errada, certa


def _build(
    brutas: Sequence[tuple[str, str, int]],
    *,
    state: object | None,
    path: Path | None,
    malformed: Sequence[tuple[str, int]] = (),
) -> CorrectionList:
    """Aplica as regras de conflito e de confirmação sobre os pares já lidos."""
    from .homographs import is_common_word

    por_forma: dict[str, list[tuple[str, int]]] = {}
    for errada, certa, linha in brutas:
        por_forma.setdefault(errada, []).append((certa, linha))

    conflitos: list[Conflict] = []
    entradas: list[Correction] = []
    for errada, destinos in por_forma.items():
        unicos = list(dict.fromkeys(certa for certa, _ in destinos))
        em_conflito = len(unicos) > 1
        if em_conflito:
            conflitos.append(
                Conflict(
                    wrong=errada,
                    rights=tuple(unicos),
                    lines=tuple(linha for _, linha in destinos),
                )
            )
            log.warning(
                "conflito na lista de correções: %s — nenhuma das duas é aplicada",
                conflitos[-1].describe(),
            )
        certa, linha = destinos[0]
        exige = is_common_word(errada)
        confirmado = bool(
            exige and state is not None and getattr(state, "is_confirmed_homograph", None)
            and state.is_confirmed_homograph(certa)  # type: ignore[union-attr]
        )
        entradas.append(
            Correction(
                wrong=errada,
                right=certa,
                line=linha,
                requires_confirmation=exige,
                confirmed=confirmado,
                conflicted=em_conflito,
            )
        )

    pendentes = [e for e in entradas if e.requires_confirmation and not e.confirmed]
    if pendentes:
        log.info(
            "%d correção(ões) aguardando confirmação de homógrafo e sem efeito: %s",
            len(pendentes),
            ", ".join(f"{e.wrong} => {e.right}" for e in pendentes),
        )

    return CorrectionList(
        entries=tuple(entradas),
        conflicts=tuple(conflitos),
        malformed=tuple(malformed),
        source_path=path,
    )


def load_corrections(path: Path | None = None, *, state: object | None = None) -> CorrectionList:
    """Lê `correcoes.txt`. **Arquivo ausente não é erro**: vocabulário é opcional.

    `state` é o `VocabularyState` que libera as entradas de homógrafo. Sem ele, uma entrada
    que exige confirmação continua bloqueada — perder o estado não pode custar o vocabulário
    (FR-079b), mas também não pode **liberar** o que dependia de confirmação registrada nele.
    """
    caminho = Path(path) if path is not None else Path("config") / CORRECTIONS_FILENAME
    if not caminho.exists():
        log.debug("lista de correções ausente em %s — seguindo sem correções", caminho)
        return CorrectionList(source_path=caminho)

    try:
        # `utf-8-sig` pela mesma razão do glossário: um BOM entraria na primeira forma
        # errada e ela nunca casaria.
        linhas = caminho.read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeDecodeError) as erro:
        log.warning("não foi possível ler a lista de correções %s: %s", caminho, erro)
        return CorrectionList(source_path=caminho)

    brutas: list[tuple[str, str, int]] = []
    tortas: list[tuple[str, int]] = []
    for numero, linha in enumerate(linhas, start=1):
        limpa = linha.strip()
        if not limpa or limpa.startswith("#"):
            continue
        par = parse_correction_line(limpa)
        if par is None:
            # A linha torta é relatada e as boas continuam valendo: derrubar o arquivo
            # inteiro por um erro de digitação custaria o vocabulário da próxima
            # transcrição.
            log.warning("linha %d de %s não casa `errada => correta`: %r", numero, caminho, limpa)
            tortas.append((limpa, numero))
            continue
        brutas.append((par[0], par[1], numero))

    lista = _build(brutas, state=state, path=caminho, malformed=tortas)
    log.info(
        "lista de correções: %d entrada(s), %d em vigor, %d conflito(s), %d linha(s) torta(s)",
        len(lista.entries),
        len(lista.active),
        len(lista.conflicts),
        len(lista.malformed),
    )
    return lista


def append_corrections(
    path: Path,
    pares: Iterable[tuple[str, str]],
) -> tuple[int, int]:
    """Acrescenta pares ao arquivo. Devolve `(quantos entraram, total no arquivo)`.

    **Acréscimo, nunca reescrita** (FR-080f): comentários, ordem e espaçamento do usuário
    ficam como ele deixou. Um par cuja forma errada já existe apontando para o **mesmo**
    destino é ignorado, o que torna a colheita idempotente por construção; apontando para
    destino diferente, entra e vira conflito — que é o que o usuário precisa ver para
    decidir, em vez de uma das duas ser escolhida por nós.
    """
    caminho = Path(path)
    existentes: dict[str, str] = {}
    if caminho.exists():
        for entrada in load_corrections(caminho).entries:
            existentes.setdefault(entrada.wrong, entrada.right)

    novos: list[tuple[str, str]] = []
    for errada, certa in pares:
        errada, certa = errada.strip(), certa.strip()
        if not errada or not certa:
            continue
        if existentes.get(errada) == certa:
            continue
        if any(errada == e and certa == c for e, c in novos):
            continue
        novos.append((errada, certa))

    if novos:
        caminho.parent.mkdir(parents=True, exist_ok=True)
        prefixo = ""
        if caminho.exists():
            texto = caminho.read_text(encoding="utf-8-sig")
            if texto and not texto.endswith("\n"):
                prefixo = "\n"
        with caminho.open("a", encoding="utf-8", newline="\n") as arquivo:
            arquivo.write(prefixo + "".join(f"{e} {SEPARATOR} {c}\n" for e, c in novos))
        log.info("%d correção(ões) acrescentada(s) a %s", len(novos), caminho)

    total = len(load_corrections(caminho).entries) if caminho.exists() else 0
    return len(novos), total
