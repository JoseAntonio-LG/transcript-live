"""Verificação de acesso e criação da base de reuniões (T056, T057).

Duas responsabilidades que precisam vir nesta ordem, porque a segunda cria coisa no
workspace do usuário e a primeira é a única que impede criá-la no lugar errado.

**A verificação de acesso existe por causa do erro mais confuso da API.** `404` não
significa "não existe" — significa "o token não alcança", e a causa quase sempre é ter
esquecido o `Add connections` na página-mãe. O Notion não vaza a existência de um recurso
que o token não alcança, então esquecer de compartilhar e apontar para uma página
inexistente produzem exatamente o mesmo código (D-18). Sem uma mensagem que diga
literalmente o que fazer, o usuário procura no lugar errado.

**A criação da base tem três armadilhas de versão de API**, todas de `2026-03-11` contra
`2025-09-03` (D-18, D-19):

1. O schema vai dentro de **`initial_data_source.properties`**, não na raiz.
2. O que se guarda é o **`data_source_id`** da resposta, não o `database_id` — é ele que
   cria páginas (`parent.data_source_id`) e consulta (`POST /v1/data_sources/{id}/query`).
3. Três tipos são escolhidos **contra** o que parece natural: `Situação` é `select` e não
   `status` (o tipo `status` obriga os grupos To-do/In progress/Complete e reconfigurá-los
   exige a UI); `Participantes` é `multi_select` e não `people` (`people` exige usuários
   reais do Notion, e aqui são nomes inferidos de texto); `ID da Sessão` é `rich_text` e
   não `unique_id` (aquele é auto-incremental e **read-only pela API**).

**A exclusividade de acesso é passo humano, e é obrigação nomeada.** A API não expõe
permissões de forma confiável, então nada aqui pode verificar que ninguém mais lê a
página-mãe. O que este módulo faz é **lembrar** disso sempre que a base é criada — que é
exatamente o instante em que o destino mudou (constituição § III, 1.1.0).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ..config import Settings, persist_setting
from ..logging_setup import get_logger
from .notion_client import (
    NotionClient,
    NotionError,
    NotionForbidden,
    NotionNotShared,
    NotionUnauthorized,
)

log = get_logger("archive.schema")

DATABASE_TITLE = "Reuniões"

#: As 11 propriedades da tabela de contracts/notion-schema.md § Propriedades.
PROPERTIES: dict[str, dict[str, Any]] = {
    "Título": {"title": {}},
    "Data": {"date": {}},
    "Duração (min)": {"number": {"format": "number"}},
    # `select`, não `status`: o tipo `status` obriga os grupos To-do/In progress/Complete
    # e reconfigurá-los exige a interface, não a API.
    "Situação": {
        "select": {
            "options": [
                {"name": "Transcrita", "color": "gray"},
                {"name": "Arquivada", "color": "blue"},
                {"name": "Resumida", "color": "green"},
                {"name": "Falhou", "color": "red"},
            ]
        }
    },
    # `multi_select`, não `people`: `people` exige usuários reais do Notion, e estes
    # nomes são inferidos de texto pela análise (FR-036).
    "Participantes": {"multi_select": {"options": []}},
    "Idioma": {"select": {"options": [{"name": "pt-BR", "color": "default"}]}},
    "Palavras": {"number": {"format": "number"}},
    # `rich_text`, não `url`: `url` valida formato e `C:\\dev\\...` falharia.
    "Áudio local": {"rich_text": {}},
    # `rich_text`, não `unique_id`: aquele é auto-incremental e read-only pela API,
    # então não é possível escrever o nosso identificador nele (D-19).
    "ID da Sessão": {"rich_text": {}},
    "Plataforma": {
        "select": {
            "options": [
                {"name": "Teams", "color": "purple"},
                {"name": "Meet", "color": "green"},
                {"name": "Zoom", "color": "blue"},
                {"name": "Outro", "color": "default"},
            ]
        }
    },
    # ID do cabeçalho recolhível do resumo. É o que torna FR-039 determinístico em vez
    # de heurística de busca por texto (D-20).
    "Bloco do Resumo": {"rich_text": {}},
    # `select` e não `checkbox` porque um terceiro estado aparece naturalmente: a reunião
    # sem candidatos nunca propostos fica **vazia**, a que tem pendência fica `Pendente`, e
    # a colhida sem sobras fica `Colhido` — e volta a `Pendente` se o usuário marcar itens
    # novos (FR-083b1, FR-083b2). Um checkbox representaria três estados com dois valores.
    #
    # É por esta propriedade que a colheita encontra trabalho, filtrando em vez de abrir o
    # acervo: é o que mantém o custo independente do tamanho da base (SC-033). Reuniões
    # arquivadas antes desta feature ficam com o campo vazio e são ignoradas — sem
    # migração (FR-088).
    "Glossário": {
        "select": {
            "options": [
                {"name": "Pendente", "color": "yellow"},
                {"name": "Colhido", "color": "green"},
            ]
        }
    },
}

#: Nome da propriedade que a colheita filtra, e os dois valores dela.
GLOSSARY_PROPERTY = "Glossário"
GLOSSARY_PENDING = "Pendente"
GLOSSARY_COLLECTED = "Colhido"

#: Texto do lembrete de exclusividade. Constante para que o `verificar` e o arquivamento
#: digam exatamente a mesma coisa.
EXCLUSIVITY_REMINDER = (
    "Confirme que a página-mãe está numa área de acesso exclusivo seu — ninguém mais "
    "lendo nem escrevendo ali. A API do Notion não expõe permissões de forma confiável, "
    "então esta verificação é humana; e ela é obrigatória sempre que o destino muda "
    "(constituição § III)."
)


@dataclass(frozen=True)
class AccessReport:
    """Resultado da verificação de acesso, um campo por causa distinta.

    Separados de propósito: token ruim, página não compartilhada e capability faltando
    mandam o usuário a três lugares diferentes, e um relatório que os misturasse
    mandaria ao lugar errado.
    """

    token_ok: bool
    parent_ok: bool
    bot_name: str | None = None
    token_detail: str = ""
    parent_detail: str = ""
    parent_title: str | None = None

    @property
    def ok(self) -> bool:
        return self.token_ok and self.parent_ok


def check_token(client: NotionClient) -> tuple[bool, str, str | None]:
    """`GET /v1/users/me`. **401 significa token ruim** e nada mais."""
    try:
        eu = client.get("/v1/users/me")
    except NotionUnauthorized as erro:
        return False, str(erro), None
    except NotionForbidden as erro:
        # Improvável neste endpoint, mas não vale confundir com token inválido.
        return False, str(erro), None
    except NotionError as erro:
        return False, f"não foi possível confirmar o token: {erro}", None

    nome = eu.get("name") or (eu.get("bot") or {}).get("owner", {}).get("type") or "integração"
    return True, f"token aceito pela integração {nome!r}", nome


def check_parent_page(client: NotionClient, parent_page_id: str) -> tuple[bool, str, str | None]:
    """`GET /v1/pages/{parent}`. **404 significa não compartilhada**, não inexistente."""
    if not parent_page_id:
        return False, "notion_parent_page_id não está configurado", None
    try:
        pagina = client.get(f"/v1/pages/{parent_page_id}")
    except NotionNotShared as erro:
        return False, str(erro), None
    except NotionForbidden as erro:
        return False, str(erro), None
    except NotionError as erro:
        return False, f"não foi possível ler a página-mãe: {erro}", None

    return True, f"página-mãe acessível ({_page_title(pagina) or 'sem título'})", _page_title(pagina)


def verify_access(client: NotionClient, parent_page_id: str) -> AccessReport:
    """Os dois passos, na ordem, cada um reportando sozinho (T056, FR-061).

    A ordem importa: um token inválido faz a leitura da página falhar também, e reportar
    as duas falhas juntas esconderia qual é a causa. A página só é consultada quando o
    token já foi aceito.
    """
    token_ok, token_detail, bot = check_token(client)
    if not token_ok:
        return AccessReport(
            token_ok=False,
            parent_ok=False,
            token_detail=token_detail,
            parent_detail="não verificada: o token não foi aceito",
        )

    parent_ok, parent_detail, titulo = check_parent_page(client, parent_page_id)
    return AccessReport(
        token_ok=True,
        parent_ok=parent_ok,
        bot_name=bot,
        token_detail=token_detail,
        parent_detail=parent_detail,
        parent_title=titulo,
    )


def _page_title(pagina: dict[str, Any]) -> str | None:
    """Título de uma página, que na API vive dentro da propriedade de tipo `title`."""
    for propriedade in (pagina.get("properties") or {}).values():
        if propriedade.get("type") != "title":
            continue
        partes = propriedade.get("title") or []
        texto = "".join(parte.get("plain_text", "") for parte in partes).strip()
        return texto or None
    return None


# --- criação da base (T057, FR-059, FR-060) -----------------------------------


def create_database(client: NotionClient, parent_page_id: str) -> tuple[str, str]:
    """Cria a base e devolve `(data_source_id, database_id)`.

    O schema vai dentro de **`initial_data_source.properties`**: na raiz é a forma da
    versão `2025-09-03` e responde `validation_error` em `2026-03-11` (D-18).
    """
    log.info("criando a base %r na página %s", DATABASE_TITLE, parent_page_id)
    resposta = client.post(
        "/v1/databases",
        {
            "parent": {"type": "page_id", "page_id": parent_page_id},
            "title": [{"type": "text", "text": {"content": DATABASE_TITLE}}],
            "initial_data_source": {"properties": PROPERTIES},
        },
    )

    database_id = resposta.get("id") or ""
    fontes = resposta.get("data_sources") or []
    if not fontes or not fontes[0].get("id"):
        raise NotionError(
            "a base foi criada mas a resposta não trouxe `data_sources[].id`. É esse "
            "identificador, e não o `database_id`, que cria páginas e faz queries desde "
            f"a versão 2025-09-03 da API (D-18). Resposta: {sorted(resposta)}"
        )
    data_source_id = fontes[0]["id"]
    log.info("base criada: database_id=%s data_source_id=%s", database_id, data_source_id)
    return data_source_id, database_id


def has_glossary_property(client: NotionClient, data_source_id: str) -> bool:
    """A base já tem a propriedade que a colheita filtra?

    Existe separada de `ensure_glossary_property` por causa do `--dry-run`, que promete não
    escrever **nada** — nem local nem no Notion. Criar uma propriedade durante uma simulação
    seria quebrar essa promessa no primeiro uso do comando.
    """
    fonte = client.get(f"/v1/data_sources/{data_source_id}")
    return GLOSSARY_PROPERTY in (fonte.get("properties") or {})


def ensure_glossary_property(client: NotionClient, data_source_id: str) -> bool:
    """Garante a propriedade `Glossário` numa base já existente. Devolve se criou.

    Necessária porque `PROPERTIES` só vale na **criação** da base, e a base desta instalação
    foi criada antes da feature 002. FR-088 promete que nada exige migração manual, e
    "abra o Notion e crie uma propriedade select com duas opções" é exatamente migração
    manual — além de um passo que, esquecido, faz a colheita falhar com um
    `validation_error` que não explica nada ao usuário.

    Idempotente por leitura: consulta o schema e só escreve quando a propriedade falta.
    Uma base que já a tem não paga nenhuma escrita, e o `PATCH` do Notion sobre schema
    **acrescenta** a propriedade sem tocar nas outras nem nos dados das páginas.
    """
    if has_glossary_property(client, data_source_id):
        return False

    log.info(
        "base sem a propriedade %r — criando (FR-088: nenhuma migração manual)",
        GLOSSARY_PROPERTY,
    )
    client.patch(
        f"/v1/data_sources/{data_source_id}",
        {"properties": {GLOSSARY_PROPERTY: PROPERTIES[GLOSSARY_PROPERTY]}},
    )
    return True


def ensure_database(
    client: NotionClient,
    settings: Settings,
    *,
    persist: bool = True,
) -> str:
    """Devolve o `data_source_id`, criando a base **só** na primeira vez (FR-059, FR-060).

    Reaproveitar o identificador guardado é o que torna o arquivamento repetível: sem
    isso, cada reunião criaria uma base nova e o histórico ficaria espalhado por dezenas
    delas — sem nenhum erro aparecer.

    `persist=False` existe para o teste de integração, que não deve escrever no
    `settings.toml` do usuário.
    """
    if settings.notion_data_source_id:
        log.debug("base já conhecida: data_source_id=%s", settings.notion_data_source_id)
        return settings.notion_data_source_id

    data_source_id, _ = create_database(client, settings.notion_parent_page_id)

    if persist:
        # Sem isto, FR-060 não existe: a chave é o único registro de que a base já foi
        # criada, e uma execução seguinte criaria outra.
        persist_setting(
            "notion_data_source_id",
            data_source_id,
            path=settings.source_path,
        )
    log.warning("base de reuniões criada agora. %s", EXCLUSIVITY_REMINDER)
    return data_source_id
