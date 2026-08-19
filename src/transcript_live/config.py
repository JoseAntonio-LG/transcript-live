"""Carga e validação da configuração, e o carregador do glossário.

Dois pontos deste módulo são requisito, não conveniência:

**O segredo do Notion mora aqui e não sai.** `Settings` guarda o token num campo
privado que não entra em `__repr__`, em `to_public_dict()` nem em nenhum log; quem
precisa dele chama `settings.notion_token()` explicitamente, e a leitura fica
visível na revisão de código (FR-051). Ao carregar, o token é registrado no filtro
de redação do log — se alguém o interpolar numa mensagem por descuido, o filtro
troca por `***` antes de chegar ao disco (FR-057).

**O glossário tem orçamento, e estourá-lo é silencioso.** O faster-whisper trunca
`hotwords` em 223 tokens sem avisar ninguém, e no passe ao vivo esse orçamento
ainda é dividido com o contexto de cauda do pedaço anterior. O carregador aqui
corta em termo inteiro e **registra o que descartou** (FR-018, D-08).

Decisão de projeto sobre o arquivo ausente: `load_settings()` sem `settings.toml`
aplica todos os padrões e apenas avisa, porque FR-003 proíbe formulário para
começar a gravar — o usuário que ainda não copiou o modelo deve conseguir gravar.
A ausência do arquivo é erro apenas em modo estrito, que é como `verificar` o
chama, devolvendo o código de saída 1 previsto em contracts/cli.md.
"""

from __future__ import annotations

import math
import os
import re
import tempfile
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .logging_setup import PROJECT_ROOT, get_logger, register_secret

log = get_logger("config")

CONFIG_DIR = PROJECT_ROOT / "config"
DEFAULT_SETTINGS_PATH = CONFIG_DIR / "settings.toml"
EXAMPLE_SETTINGS_PATH = CONFIG_DIR / "settings.example.toml"
DEFAULT_GLOSSARY_PATH = CONFIG_DIR / "glossario.txt"

#: Orçamento real de prompt do faster-whisper: ``448 // 2 - 1``. Medido com o
#: tokenizer de verdade, e truncado **em silêncio** quando estourado (D-08).
GLOSSARY_TOKEN_BUDGET = 223

#: Enquanto o passe ao vivo está ativo, `hotwords` e o contexto de cauda ocupam a
#: mesma região `sot_prev` e são truncados **independentemente** — juntos podem
#: chegar a ~446 tokens e espremer a geração dentro dos 448. Daí o teto menor.
GLOSSARY_TOKEN_BUDGET_LIVE = 150

#: Glossário pt-BR com jargão custa ~3,5 caracteres por token (medido).
CHARS_PER_TOKEN = 3.5

GLOSSARY_BUDGET_CHARS = 800  # ≈223 tokens, 30–60 termos recomendados
GLOSSARY_BUDGET_CHARS_LIVE = 500  # ≈150 tokens, 30–45 termos

#: Chaves sem as quais arquivar é impossível. Não bloqueiam gravar nem transcrever.
REQUIRED_FOR_NOTION = ("notion_token", "notion_parent_page_id")


class ConfigError(Exception):
    """Configuração inutilizável. Mapeia para o código de saída 1 (contracts/cli.md)."""


@dataclass(frozen=True)
class Settings:
    """Configuração efetiva da execução: arquivo + padrões.

    O token do Notion **não** é um atributo público. Ele vive em `_token` com
    ``repr=False`` e só sai por `notion_token()`.
    """

    limite_duracao_horas: float = 3.0
    limite_pausa_minutos: float = 30.0
    minimo_sessao_segundos: float = 30.0
    retencao_audio_dias: int = 30
    retentativas_transcricao: int = 3
    modelo_principal: str = "mobiuslabsgmbh/faster-whisper-large-v3-turbo"
    modelo_degradado: str = "Systran/faster-whisper-small"
    reserva_vram_mib: int = 2600
    transcricao_ao_vivo: bool = True
    atalho_pausar: str = "Ctrl+Alt+Shift+X"
    atalho_encerrar: str = "Ctrl+Alt+Shift+Z"
    notion_parent_page_id: str = ""
    notion_data_source_id: str = ""
    source_path: Path | None = None
    _token: str = field(default="", repr=False, compare=False)

    # --- acesso ao segredo (FR-051) ------------------------------------------

    def notion_token(self) -> str:
        """Devolve o token. Único caminho de leitura — e é deliberadamente explícito."""
        return self._token

    def has_notion_token(self) -> bool:
        """Diz se existe token, sem entregá-lo. É o que o diagnóstico precisa saber."""
        return bool(self._token)

    def __repr__(self) -> str:  # noqa: D105 — o próprio corpo é a explicação
        campos = ", ".join(
            f"{k}={v!r}" for k, v in self.to_public_dict().items() if k != "notion_token_configurado"
        )
        return f"Settings({campos}, notion_token=<oculto>)"

    __str__ = __repr__

    def to_public_dict(self) -> dict[str, Any]:
        """Versão segura para log e para o relatório de `verificar`.

        Não contém a chave `notion_token` — só a informação de que ela está (ou
        não) preenchida.
        """
        return {
            "limite_duracao_horas": self.limite_duracao_horas,
            "limite_pausa_minutos": self.limite_pausa_minutos,
            "minimo_sessao_segundos": self.minimo_sessao_segundos,
            "retencao_audio_dias": self.retencao_audio_dias,
            "retentativas_transcricao": self.retentativas_transcricao,
            "modelo_principal": self.modelo_principal,
            "modelo_degradado": self.modelo_degradado,
            "reserva_vram_mib": self.reserva_vram_mib,
            "transcricao_ao_vivo": self.transcricao_ao_vivo,
            "atalho_pausar": self.atalho_pausar,
            "atalho_encerrar": self.atalho_encerrar,
            "notion_parent_page_id": self.notion_parent_page_id,
            "notion_data_source_id": self.notion_data_source_id,
            "source_path": str(self.source_path) if self.source_path else None,
            "notion_token_configurado": self.has_notion_token(),
        }

    # --- valores derivados ---------------------------------------------------

    @property
    def limite_duracao_segundos(self) -> float:
        return self.limite_duracao_horas * 3600.0

    @property
    def limite_pausa_segundos(self) -> float:
        return self.limite_pausa_minutos * 60.0


# --- Especificação de tipos e faixas ------------------------------------------
# (chave, tipo, mínimo inclusivo ou None)
_NUMERIC_SPEC: tuple[tuple[str, type, float | None], ...] = (
    ("limite_duracao_horas", float, 0.0),
    ("limite_pausa_minutos", float, 0.0),
    ("minimo_sessao_segundos", float, 0.0),
    ("retencao_audio_dias", int, 1),
    ("retentativas_transcricao", int, 1),
    ("reserva_vram_mib", int, 0),
)
_TEXT_KEYS = (
    "modelo_principal",
    "modelo_degradado",
    "atalho_pausar",
    "atalho_encerrar",
    "notion_parent_page_id",
    "notion_data_source_id",
)
_BOOL_KEYS = ("transcricao_ao_vivo",)
_SECRET_KEYS = ("notion_token",)
_KNOWN_KEYS = frozenset(
    [k for k, _, _ in _NUMERIC_SPEC] + list(_TEXT_KEYS) + list(_BOOL_KEYS) + list(_SECRET_KEYS)
)

_EXCLUSIVE_MINIMUM = {"limite_duracao_horas", "limite_pausa_minutos", "retencao_audio_dias"}


def load_settings(path: Path | None = None, *, strict: bool = False) -> Settings:
    """Lê `config/settings.toml`, aplica os padrões e valida.

    Args:
        path: arquivo alternativo. Usado pelos testes e por instalações fora do padrão.
        strict: quando verdadeiro, a ausência do arquivo é `ConfigError`. É assim
            que `verificar` o chama, para poder devolver o código de saída 1.

    Raises:
        ConfigError: arquivo ausente em modo estrito, TOML malformado, tipo
            incompatível ou valor fora de faixa. A mensagem sempre nomeia a chave.
    """
    caminho = Path(path) if path is not None else DEFAULT_SETTINGS_PATH

    if not caminho.exists():
        mensagem = (
            f"configuração não encontrada em {caminho}. "
            f"Copie {EXAMPLE_SETTINGS_PATH.name} para {caminho.name} "
            f"(em {caminho.parent}) e preencha as chaves do Notion."
        )
        if strict:
            raise ConfigError(mensagem)
        log.warning("%s Seguindo com os padrões.", mensagem)
        return _build(dados={}, caminho=None)

    try:
        # `utf-8-sig` e `loads()` em vez de `load()` binário, de propósito: este arquivo
        # é editado à mão no Windows, e Notepad e `Out-File -Encoding utf8` gravam BOM.
        # `tomllib.load` recusaria o BOM com "Invalid statement (at line 1, column 1)" —
        # uma mensagem que não ajuda em nada quem olha um arquivo aparentemente correto.
        dados = tomllib.loads(caminho.read_text(encoding="utf-8-sig"))
    except tomllib.TOMLDecodeError as erro:
        raise ConfigError(f"{caminho.name} não é um TOML válido: {erro}") from erro
    except (OSError, UnicodeDecodeError) as erro:
        raise ConfigError(f"não foi possível ler {caminho}: {erro}") from erro

    desconhecidas = sorted(set(dados) - _KNOWN_KEYS)
    if desconhecidas:
        log.warning(
            "chave(s) desconhecida(s) em %s, ignoradas: %s",
            caminho.name,
            ", ".join(desconhecidas),
        )

    return _build(dados=dados, caminho=caminho)


def _build(*, dados: dict[str, Any], caminho: Path | None) -> Settings:
    valores: dict[str, Any] = {}

    for chave, tipo, minimo in _NUMERIC_SPEC:
        if chave not in dados:
            continue
        bruto = dados[chave]
        # `bool` é subclasse de `int` em Python: sem esta guarda, `true` passaria
        # como 1 num campo numérico.
        if isinstance(bruto, bool) or not isinstance(bruto, (int, float)):
            raise ConfigError(
                f"{chave}: esperado número, recebido {type(bruto).__name__} ({bruto!r})"
            )
        if tipo is int and not float(bruto).is_integer():
            raise ConfigError(f"{chave}: esperado número inteiro, recebido {bruto!r}")
        valor = tipo(bruto)
        if minimo is not None:
            estourou = valor <= minimo if chave in _EXCLUSIVE_MINIMUM else valor < minimo
            if estourou:
                comparador = "maior que" if chave in _EXCLUSIVE_MINIMUM else "maior ou igual a"
                raise ConfigError(f"{chave}: precisa ser {comparador} {minimo}, recebido {valor!r}")
        valores[chave] = valor

    for chave in _BOOL_KEYS:
        if chave not in dados:
            continue
        bruto = dados[chave]
        if not isinstance(bruto, bool):
            raise ConfigError(
                f"{chave}: esperado true ou false, recebido {type(bruto).__name__} ({bruto!r})"
            )
        valores[chave] = bruto

    for chave in _TEXT_KEYS:
        if chave not in dados:
            continue
        bruto = dados[chave]
        if not isinstance(bruto, str):
            raise ConfigError(
                f"{chave}: esperado texto, recebido {type(bruto).__name__} ({bruto!r})"
            )
        valores[chave] = bruto.strip()

    token = dados.get("notion_token", "")
    if not isinstance(token, str):
        raise ConfigError(f"notion_token: esperado texto, recebido {type(token).__name__}")
    token = token.strip()

    # A partir daqui o token está redigido em qualquer mensagem de log do processo.
    register_secret(token)

    settings = Settings(source_path=caminho, _token=token, **valores)
    log.info("configuração carregada: %s", settings.to_public_dict())
    return settings


def persist_setting(key: str, value: str, *, path: Path | None = None) -> Path:
    """Grava **uma** chave de texto em `settings.toml`, preservando o resto do arquivo.

    Existe para FR-060: o `data_source_id` é descoberto na primeira execução do
    arquivamento e precisa sobreviver a ela. Quem chama é `archive/schema.py`, mas o
    primitivo mora aqui porque é este módulo que conhece o formato e a armadilha do BOM.

    **Substituição por linha, nunca reescrita a partir dos valores lidos.** Regenerar o
    arquivo a partir de `Settings` apagaria todos os comentários — que neste arquivo são
    metade do conteúdo útil — e faria o token do Notion passar por um caminho de escrita
    sem nenhuma necessidade. Trocar uma linha não toca no segredo (FR-051).

    Escreve UTF-8 **sem BOM** e com `os.replace`, pelas mesmas razões de `session.json`:
    um arquivo de configuração truncado por queda de energia é uma configuração perdida,
    e um BOM introduzido aqui seria recusado por `tomllib` na próxima leitura (A-05).
    """
    destino = Path(path) if path is not None else DEFAULT_SETTINGS_PATH
    linha_nova = f'{key} = "{_toml_escape(value)}"'

    texto = destino.read_text(encoding="utf-8-sig") if destino.exists() else ""
    padrao = re.compile(rf"^[ \t]*{re.escape(key)}[ \t]*=.*$", re.MULTILINE)

    if padrao.search(texto):
        atualizado = padrao.sub(linha_nova.replace("\\", "\\\\"), texto, count=1)
    else:
        separador = "" if texto.endswith("\n") or not texto else "\n"
        atualizado = f"{texto}{separador}{linha_nova}\n"

    destino.parent.mkdir(parents=True, exist_ok=True)
    fd, temporario = tempfile.mkstemp(dir=destino.parent, prefix=".settings-", suffix=".tmp")
    tmp = Path(temporario)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as arquivo:
            arquivo.write(atualizado)
            arquivo.flush()
            os.fsync(arquivo.fileno())
        os.replace(tmp, destino)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise

    log.info("configuração atualizada em %s: %s", destino, key)
    return destino


def _toml_escape(value: str) -> str:
    """Escapa o mínimo para uma string TOML entre aspas simples duplas."""
    return value.replace("\\", "\\\\").replace('"', '\\"')


def require_notion(settings: Settings) -> None:
    """Exige as chaves sem as quais arquivar é impossível (FR-061).

    Raises:
        ConfigError: com a lista do que falta e o que fazer a respeito.
    """
    faltando: list[str] = []
    if not settings.has_notion_token():
        faltando.append("notion_token")
    if not settings.notion_parent_page_id:
        faltando.append("notion_parent_page_id")

    if not faltando:
        return

    destino = settings.source_path or DEFAULT_SETTINGS_PATH
    raise ConfigError(
        f"arquivar no Notion exige configuração que está incompleta em {destino}. "
        f"Faltando: {', '.join(faltando)}. "
        "O token é de uma integração interna com as três capabilities "
        "(Read + Insert + Update content); a página-mãe precisa estar numa área de "
        "acesso exclusivo seu e compartilhada com a integração pelo menu ··· → "
        "Add connections."
    )


# --- Glossário (FR-018, D-08) -------------------------------------------------


def estimate_tokens(text: str | None) -> int:
    """Estima tokens a ~3,5 caracteres por token (medido em glossário pt-BR + jargão).

    É estimativa por escolha: carregar o tokenizer do Whisper só para contar
    termos custaria segundos e uma dependência pesada num caminho que roda antes
    de qualquer decisão sobre GPU. A margem é conservadora — a estimativa
    superestima para texto acentuado, que é o caso que importa aqui.
    """
    if not text:
        return 0
    return math.ceil(len(text) / CHARS_PER_TOKEN)


@dataclass(frozen=True)
class Glossary:
    """Termos do usuário já ajustados ao orçamento vigente."""

    terms: tuple[str, ...] = ()
    dropped: tuple[str, ...] = ()
    budget_chars: int = GLOSSARY_BUDGET_CHARS
    budget_tokens: int = GLOSSARY_TOKEN_BUDGET
    source_path: Path | None = None

    def hotwords(self) -> str | None:
        """String para o parâmetro `hotwords`, ou `None` se não houver termos.

        **Nunca** devolve string vazia: `""` e `None` não são equivalentes nos
        parâmetros de prompt do faster-whisper (D-10).
        """
        if not self.terms:
            return None
        return ", ".join(self.terms)


def load_glossary(path: Path | None = None, *, live_pass_active: bool) -> Glossary:
    """Lê `config/glossario.txt` e devolve os termos que cabem no orçamento.

    Args:
        path: arquivo alternativo.
        live_pass_active: quando verdadeiro, aplica o orçamento reduzido — ali
            `hotwords` divide os 223 tokens com o contexto de cauda do pedaço
            anterior, e **cada um é truncado sozinho** (D-08).

    O corte é sempre em termo inteiro, e o que sobrou de fora vai para o log. Um
    arquivo ausente não é erro: glossário é opcional.
    """
    caminho = Path(path) if path is not None else DEFAULT_GLOSSARY_PATH
    budget_chars = GLOSSARY_BUDGET_CHARS_LIVE if live_pass_active else GLOSSARY_BUDGET_CHARS
    budget_tokens = GLOSSARY_TOKEN_BUDGET_LIVE if live_pass_active else GLOSSARY_TOKEN_BUDGET

    if not caminho.exists():
        log.debug("glossário ausente em %s — seguindo sem hotwords", caminho)
        return Glossary(budget_chars=budget_chars, budget_tokens=budget_tokens, source_path=None)

    try:
        # `utf-8-sig` pela mesma razão do settings.toml: sem isto, um BOM viraria parte
        # do primeiro termo do glossário e ele nunca casaria.
        linhas = caminho.read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeDecodeError) as erro:
        log.warning("não foi possível ler o glossário %s: %s", caminho, erro)
        return Glossary(budget_chars=budget_chars, budget_tokens=budget_tokens, source_path=caminho)

    termos: list[str] = []
    vistos: set[str] = set()
    for linha in linhas:
        termo = linha.strip()
        if not termo or termo.startswith("#"):
            continue
        chave = termo.casefold()
        if chave in vistos:
            continue
        vistos.add(chave)
        termos.append(termo)

    aceitos, descartados = _fit_budget(termos, budget_chars, budget_tokens)

    if descartados:
        texto_bruto = ", ".join(termos)
        log.warning(
            "glossário acima do orçamento vigente de %d caracteres (~%d tokens): "
            "%d caracteres em %d termos. %d termo(s) descartado(s), a partir de %r. "
            "O faster-whisper truncaria isso em silêncio — reduza a lista para "
            "30–60 termos e prefira os que a transcrição erra de fato.",
            budget_chars,
            budget_tokens,
            len(texto_bruto),
            len(termos),
            len(descartados),
            descartados[0],
        )
    else:
        log.debug("glossário carregado: %d termo(s)", len(aceitos))

    return Glossary(
        terms=tuple(aceitos),
        dropped=tuple(descartados),
        budget_chars=budget_chars,
        budget_tokens=budget_tokens,
        source_path=caminho,
    )


def _fit_budget(
    termos: list[str], budget_chars: int, budget_tokens: int
) -> tuple[list[str], list[str]]:
    """Acumula termos inteiros enquanto couberem nos dois orçamentos."""
    aceitos: list[str] = []
    for indice, termo in enumerate(termos):
        candidato = ", ".join([*aceitos, termo])
        if len(candidato) > budget_chars or estimate_tokens(candidato) > budget_tokens:
            return aceitos, termos[indice:]
        aceitos.append(termo)
    return aceitos, []


# --- Vocabulário assistido (feature 002) --------------------------------------
#
# Os três artefatos vivem juntos em `config/`, e os carregadores ficam aqui ao lado de
# `load_glossary` por um motivo prático: é onde alguém procura. O que **não** acontece
# aqui é mudar `load_glossary` — o orçamento de tokens, o corte em termo inteiro e o
# aviso no log são comportamento medido, com testes próprios, e FR-079a exige que o
# glossário de reconhecimento continue exatamente a lista simples que já era.

DEFAULT_CORRECTIONS_PATH = CONFIG_DIR / "correcoes.txt"
DEFAULT_STATE_PATH = CONFIG_DIR / "vocabulario-estado.toml"


def load_vocabulary_state(path: Path | None = None):  # noqa: ANN201 — evita ciclo de import
    """Estado do vocabulário, ou estado vazio quando o arquivo não existe (FR-079b).

    Import tardio de propósito: `vocabulary` não pode ser importado no topo deste módulo
    porque ele importa `logging_setup`, que este arquivo também importa, e a ordem de
    subida do log é fixada em `__main__` (FR-056).
    """
    from .vocabulary.state import load_state

    return load_state(path if path is not None else DEFAULT_STATE_PATH)


def load_corrections(path: Path | None = None, *, state_path: Path | None = None):  # noqa: ANN201
    """Lista de correções já resolvida contra o estado — o que sai daqui está **em vigor**.

    Passar o estado é o que decide as entradas de homógrafo (FR-080e): sem ele, uma
    correção cuja forma errada é palavra comum permanece inerte, que é o lado seguro do
    erro. Quem chama não precisa saber dessa regra; recebe a lista que vale.
    """
    from .vocabulary.corrections import load_corrections as _load

    estado = load_vocabulary_state(state_path)
    return _load(path if path is not None else DEFAULT_CORRECTIONS_PATH, state=estado)
