"""Estado do vocabulário: `config/vocabulario-estado.toml`.

**Este arquivo não é o vocabulário.** Quem vale para a transcrição são `glossario.txt` e
`correcoes.txt`; aqui fica o histórico que orienta a triagem — em quantas reuniões cada termo
apareceu, de onde veio, se já ocupa vaga no glossário, se um homógrafo foi confirmado, e o
que o usuário recusou. Perder este arquivo não custa o vocabulário (FR-079b): perde-se a
memória das recusas e o dado que sustenta o corte por orçamento.

Três consequências desse recorte, todas visíveis na API abaixo:

- **Um termo no glossário sem entrada aqui é aceito** (FR-079c). É o caso de quem escreve à
  mão, que é o caminho principal do usuário.
- **Apagar a tabela de um termo recusado devolve elegibilidade** (FR-077a). É o caminho de
  desfazer, e é por isso que o formato é TOML legível e não um banco.
- **Um termo pode estar recusado e no glossário ao mesmo tempo.** O glossário vence: o termo
  vale, e apenas não volta a ser proposto.

## Sobre reescrever o arquivo

TOML é lido pelo `tomllib` da biblioteca padrão, mas não escrito por ele — o serializador
daqui é próprio, e por isso é deliberadamente pequeno: só inteiro, booleano, texto, data e
lista de texto, que é tudo que o contrato define.

**O preâmbulo de comentários é preservado.** As linhas iniciadas por `#` antes da primeira
tabela voltam intactas a cada escrita, porque é ali que estão as instruções de como desfazer
uma recusa e confirmar um homógrafo — reescrever o arquivo e apagar o manual de instruções
dele seria uma armadilha. Comentários **dentro** das tabelas não sobrevivem a uma reescrita;
está dito no cabeçalho do próprio arquivo.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from ..logging_setup import get_logger
from .candidates import normalize_term

log = get_logger("vocabulary.state")

#: Nome do arquivo em `config/`.
STATE_FILENAME = "vocabulario-estado.toml"

#: Tabela raiz. Uma só, para o arquivo continuar legível de cima a baixo.
ROOT_TABLE = "termos"

_PREAMBULO_PADRAO = (
    "# Estado do vocabulário — histórico que orienta a triagem. NÃO é o vocabulário.\n"
    "# Quem vale para a transcrição são glossario.txt e correcoes.txt; perder este\n"
    "# arquivo não custa nenhum dos dois (FR-079b).\n"
    "#\n"
    "# Para desfazer uma recusa, apague a tabela do termo (a que tem `recusado_em`).\n"
    "# Para liberar uma correção de palavra comum, troque `homografo_confirmado` por true.\n"
    "#\n"
    "# Comentários escritos DENTRO de uma tabela não sobrevivem a uma colheita, que\n"
    "# reescreve o arquivo. Este cabeçalho sobrevive.\n"
)


@dataclass
class TermState:
    """O que se sabe sobre um termo. Todos os campos são opcionais no arquivo."""

    term: str
    ocorrencias: int = 0
    reunioes: tuple[str, ...] = ()
    promovido: bool = False
    #: `None` = o termo não é homógrafo (ou nunca foi avaliado); `False` = é palavra comum
    #: e **aguarda** confirmação; `True` = o usuário confirmou. A distinção entre `None` e
    #: `False` importa: ausência de marca não é permissão.
    homografo_confirmado: bool | None = None
    recusado_em: date | None = None

    @property
    def refused(self) -> bool:
        return self.recusado_em is not None


@dataclass
class VocabularyState:
    """As tabelas do arquivo, indexadas pela forma normalizada do termo.

    A indexação normalizada é o que faz FR-074a valer aqui: "Maurício" recusado impede
    "Mauricio" de ser reproposto. Se a chave fosse a grafia literal, a diferença de acento
    reabriria a proposta e o usuário recusaria o mesmo nome para sempre.
    """

    terms: dict[str, TermState] = field(default_factory=dict)
    source_path: Path | None = None
    preamble: str = ""

    @classmethod
    def empty(cls) -> VocabularyState:
        return cls(terms={}, source_path=None, preamble=_PREAMBULO_PADRAO)

    # --- leitura -------------------------------------------------------------

    def get(self, termo: str) -> TermState | None:
        return self.terms.get(normalize_term(termo))

    def is_refused(self, termo: str) -> bool:
        entrada = self.get(termo)
        return entrada is not None and entrada.refused

    def is_confirmed_homograph(self, termo: str) -> bool:
        """Só `True` explícito libera. Ausência de marca **não** é confirmação."""
        entrada = self.get(termo)
        return entrada is not None and entrada.homografo_confirmado is True

    def needs_confirmation(self, termo: str) -> bool:
        entrada = self.get(termo)
        return entrada is not None and entrada.homografo_confirmado is False

    def by_frequency(self) -> list[TermState]:
        """Termos não recusados, do mais frequente ao menos — a ordem de FR-081.

        Empate resolvido pela grafia, para a listagem não mudar de ordem entre execuções
        com os mesmos dados.
        """
        vivos = [entrada for entrada in self.terms.values() if not entrada.refused]
        return sorted(vivos, key=lambda e: (-e.ocorrencias, normalize_term(e.term)))

    # --- escrita -------------------------------------------------------------

    def _entrada(self, termo: str) -> TermState:
        chave = normalize_term(termo)
        entrada = self.terms.get(chave)
        if entrada is None:
            entrada = TermState(term=termo.strip())
            self.terms[chave] = entrada
        return entrada

    def register_occurrence(self, termo: str, session_id: str) -> TermState:
        """Conta uma reunião a mais para o termo. **Idempotente por sessão.**

        A mesma reunião contada duas vezes promoveria ao glossário um termo de uma única
        ocorrência — e a promoção é o que gasta a vaga do orçamento. É esta guarda que faz
        SC-030 valer para a contagem de frequência, e não só para a lista de termos.
        """
        entrada = self._entrada(termo)
        if session_id and session_id not in entrada.reunioes:
            entrada.reunioes = (*entrada.reunioes, session_id)
        entrada.ocorrencias = len(entrada.reunioes) or max(entrada.ocorrencias, 1)
        # Aprovar um termo desfaz uma recusa anterior: a decisão nova é a que vale.
        entrada.recusado_em = None
        return entrada

    def refuse(self, termo: str, *, quando: date) -> TermState:
        entrada = self._entrada(termo)
        entrada.recusado_em = quando
        return entrada

    def clear_refusal(self, termo: str) -> None:
        entrada = self.get(termo)
        if entrada is not None:
            entrada.recusado_em = None

    def mark_promoted(self, termo: str) -> None:
        self._entrada(termo).promovido = True

    def mark_needs_confirmation(self, termo: str) -> None:
        """Marca que a correção deste termo espera confirmação (FR-080e).

        Não sobrescreve um `True` já dado: reconfirmar a cada colheita transformaria a
        proteção em incômodo, e o usuário aprenderia a ignorá-la.
        """
        entrada = self._entrada(termo)
        if entrada.homografo_confirmado is not True:
            entrada.homografo_confirmado = False

    def confirm_homograph(self, termo: str) -> None:
        self._entrada(termo).homografo_confirmado = True

    # --- serialização --------------------------------------------------------

    def dumps(self) -> str:
        linhas = [self.preamble or _PREAMBULO_PADRAO]
        if not linhas[0].endswith("\n"):
            linhas[0] += "\n"
        linhas.append(f"\n[{ROOT_TABLE}]\n")
        for chave in sorted(self.terms):
            entrada = self.terms[chave]
            linhas.append(f"\n[{ROOT_TABLE}.{_quote(entrada.term)}]\n")
            if entrada.recusado_em is not None:
                linhas.append(f"recusado_em = {entrada.recusado_em.isoformat()}\n")
                # Um termo recusado não carrega frequência: ele não disputa vaga nenhuma,
                # e registrar contagem dele só encheria o arquivo.
                continue
            linhas.append(f"ocorrencias = {int(entrada.ocorrencias)}\n")
            if entrada.reunioes:
                itens = ", ".join(_quote(r) for r in entrada.reunioes)
                linhas.append(f"reunioes = [{itens}]\n")
            linhas.append(f"promovido = {'true' if entrada.promovido else 'false'}\n")
            if entrada.homografo_confirmado is not None:
                marca = "true" if entrada.homografo_confirmado else "false"
                linhas.append(f"homografo_confirmado = {marca}\n")
        return "".join(linhas)

    def save(self, path: Path | None = None) -> Path:
        """Grava o arquivo **atomicamente**: `.tmp` no mesmo diretório e `os.replace`.

        Esta é a única escrita da feature que **reescreve** um arquivo inteiro, e é por isso
        que precisa ser atômica. O caso não é hipotético: a colheita é acionada pelo usuário
        e uma transcrição pode estar rodando em outro processo naquele instante. Uma escrita
        direta deixaria uma janela em que o arquivo existe truncado, e o passe em curso leria
        um TOML incompleto — degradando para "sem estado", o que bloquearia correções de
        homógrafo que já estavam confirmadas.

        Mesmo raciocínio de `session.json` e de `transcript.md`: `fsync` antes de renomear,
        porque o rename atômico não protege conteúdo que ainda está no page cache.
        """
        import os
        import tempfile

        destino = Path(path or self.source_path or (Path("config") / STATE_FILENAME))
        destino.parent.mkdir(parents=True, exist_ok=True)
        descritor, temporario = tempfile.mkstemp(
            dir=destino.parent, prefix=".vocabulario-estado-", suffix=".tmp"
        )
        tmp = Path(temporario)
        try:
            with os.fdopen(descritor, "w", encoding="utf-8", newline="\n") as arquivo:
                arquivo.write(self.dumps())
                arquivo.flush()
                os.fsync(arquivo.fileno())
            os.replace(tmp, destino)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        self.source_path = destino
        log.info("estado do vocabulário gravado em %s (%d termo(s))", destino, len(self.terms))
        return destino


def _quote(texto: str) -> str:
    """Chave/valor TOML entre aspas duplas, com escape do mínimo necessário."""
    return '"' + texto.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _read_preamble(texto: str) -> str:
    """As linhas de comentário antes da primeira tabela.

    Preservá-las é o que impede uma colheita de apagar as instruções de reversão que o
    próprio arquivo carrega.
    """
    linhas: list[str] = []
    for linha in texto.splitlines():
        despido = linha.strip()
        if despido.startswith("["):
            break
        if despido and not despido.startswith("#"):
            break
        linhas.append(linha)
    return "\n".join(linhas).rstrip("\n") + "\n" if linhas else ""


def load_state(path: Path | None = None) -> VocabularyState:
    """Lê o estado. **Arquivo ausente ou ilegível não é erro** (FR-079b).

    Um TOML corrompido devolve estado vazio com aviso no log, e não exceção: o vocabulário
    continua valendo, e derrubar a colheita por causa do registro auxiliar inverteria a
    ordem de precedência que o contrato define.
    """
    caminho = Path(path) if path is not None else Path("config") / STATE_FILENAME
    if not caminho.exists():
        log.debug("estado do vocabulário ausente em %s — seguindo sem histórico", caminho)
        return VocabularyState(terms={}, source_path=caminho, preamble=_PREAMBULO_PADRAO)

    try:
        texto = caminho.read_text(encoding="utf-8-sig")
        dados = tomllib.loads(texto)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as erro:
        log.warning(
            "estado do vocabulário ilegível em %s (%s) — o glossário e as correções "
            "continuam valendo (FR-079b)",
            caminho,
            erro,
        )
        return VocabularyState(terms={}, source_path=caminho, preamble=_PREAMBULO_PADRAO)

    termos: dict[str, TermState] = {}
    for termo, bruto in (dados.get(ROOT_TABLE) or {}).items():
        if not isinstance(bruto, dict):
            log.warning("entrada %r do estado não é uma tabela — ignorada", termo)
            continue
        reunioes = tuple(str(r) for r in (bruto.get("reunioes") or []))
        termos[normalize_term(termo)] = TermState(
            term=str(termo),
            ocorrencias=int(bruto.get("ocorrencias", len(reunioes)) or 0),
            reunioes=reunioes,
            promovido=bool(bruto.get("promovido", False)),
            homografo_confirmado=_tri(bruto.get("homografo_confirmado")),
            recusado_em=_as_date(bruto.get("recusado_em")),
        )
    return VocabularyState(
        terms=termos,
        source_path=caminho,
        preamble=_read_preamble(texto) or _PREAMBULO_PADRAO,
    )


def _tri(valor: object) -> bool | None:
    return None if valor is None else bool(valor)


def _as_date(valor: object) -> date | None:
    """`recusado_em` aceita data nativa do TOML ou texto ISO escrito à mão."""
    if valor is None:
        return None
    if isinstance(valor, date):
        return valor
    try:
        return date.fromisoformat(str(valor))
    except ValueError:
        log.warning("recusado_em ilegível (%r) — tratado como recusa sem data", valor)
        return date.min
