"""Cliente do Notion: versão de API fixada e a política de retentativa do contrato.

Duas coisas aqui não são conveniência.

**A versão da API é passada explicitamente.** O `notion-client` 3.1.0 envia
`2025-09-03` por padrão, e nessa versão o schema de uma base vai na raiz de
`POST /v1/databases` em vez de dentro de `initial_data_source.properties`, e páginas
são criadas com `parent.database_id` em vez de `parent.data_source_id`. Herdar o padrão
da biblioteca quebraria a criação da base com um `validation_error` que não menciona
versão nenhuma (D-18).

**A retentativa embutida da biblioteca é desligada, e isso é medido, não suposto.** A
3.1.0 tem `RetryOptions` e `_can_retry`, e a política dela difere da documentada em
quatro pontos: 2 tentativas em vez de 6, teto de 60 s em vez de 30 s, jitter total em
vez de ≤250 ms, e — o mais grave — **529 não é repetido**. A razão é estrutural: o corpo
de um 529 traz `service_overload`, que não está no `_api_error_codes` da biblioteca,
então o erro sobe como `UnknownHTTPResponseError` e o `_can_retry` dela devolve falso
para qualquer coisa que não seja `APIResponseError`. Ou seja: exatamente a sobrecarga
que o contrato manda repetir é a que passaria direto. Com `retry=False` a política fica
inteira aqui, num lugar, testável.

**A regra que mais se erra (D-21)**: um `POST /v1/pages` que respondeu 5xx **não** pode
ser repetido — a página pode ter sido criada, e a repetição duplica a reunião. O
`Notion` não tem constraint de unicidade para impedir isso. Aqui a regra é estrutural:
5xx e timeout só são repetidos em método idempotente (`GET`, `DELETE`). Para os outros,
`may_have_applied()` diz a quem chamou que o efeito **pode** ter acontecido — e o
`archiver` refaz a query de idempotência antes de qualquer reenvio.

Nenhuma mensagem de erro daqui contém o token. Ele é passado ao construtor e não é
guardado em atributo público nem interpolado em texto (FR-051).
"""

from __future__ import annotations

import random
import time
from typing import Any, Callable

import httpx
from notion_client import APIErrorCode, Client
from notion_client.errors import (
    APIResponseError,
    HTTPResponseError,
    RequestTimeoutError,
)

from ..logging_setup import get_logger

log = get_logger("archive.notion")

#: Obrigatória e explícita. O padrão da biblioteca é `2025-09-03` (D-18).
NOTION_VERSION = "2026-03-11"

#: Máximo de tentativas, contando a primeira. Item 4 da política documentada.
MAX_ATTEMPTS = 6

#: Primeiro atraso do backoff exponencial, em segundos.
INITIAL_BACKOFF_SECONDS = 1.0

#: Teto do backoff. Item 2 da política documentada.
BACKOFF_CAP_SECONDS = 30.0

#: Jitter máximo. Item 3 — ≤250 ms, não jitter total.
JITTER_MAX_SECONDS = 0.250

#: Sempre repetíveis: o servidor pediu para tentar de novo. 529 é `service_overload`.
ALWAYS_RETRYABLE = frozenset({429, 529})

#: Repetíveis **só** em método idempotente. Item 5 da política — é aqui que vive a
#: proteção contra duplicar uma reunião no Notion (D-21).
SERVER_ERRORS = frozenset({500, 502, 503, 504})

#: Métodos cuja repetição não cria efeito novo.
IDEMPOTENT_METHODS = frozenset({"GET", "DELETE", "HEAD"})

#: Timeout da requisição. O padrão da biblioteca (60 s) é o máximo que o Notion aceita.
TIMEOUT_MS = 60_000


class NotionError(Exception):
    """Falha de comunicação com o Notion, com mensagem acionável.

    `status` é `None` quando o erro é de transporte — ali não houve resposta HTTP.
    """

    def __init__(self, message: str, *, status: int | None = None, code: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


class NotionUnauthorized(NotionError):
    """401. Token inválido. Código de saída 3 (contracts/cli.md)."""


class NotionNotShared(NotionError):
    """404. **A causa quase sempre é falta de compartilhamento**, não inexistência.

    O Notion não vaza a existência de um recurso que o token não alcança, então "não
    encontrado" e "não compartilhado com a integração" chegam com o mesmo código. É o
    erro mais confuso da API (D-18), e por isso a mensagem diz literalmente o que fazer.
    """


class NotionForbidden(NotionError):
    """403 `restricted_resource`. Capability faltando — não é compartilhamento."""


class NotionValidation(NotionError):
    """400. Corpo malformado. Erro nosso, não do usuário."""


class NotionTransient(NotionError):
    """429/529/5xx que sobreviveu às retentativas, ou 5xx em método não idempotente."""


class NotionUnreachable(NotionError):
    """Sem resposta: rede fora, DNS, timeout. É o caso do teste de Cenário 6."""


def may_have_applied(erro: BaseException) -> bool:
    """O efeito pedido **pode** ter acontecido apesar do erro?

    Verdadeiro para timeout e 5xx: a requisição chegou ao servidor e a resposta se
    perdeu. Quem chamou precisa **reconsultar** antes de reenviar, nunca repetir às
    cegas — é o que impede uma reunião duplicada (D-21).
    """
    if isinstance(erro, NotionUnreachable):
        return True
    if isinstance(erro, NotionTransient):
        return erro.status is None or erro.status in SERVER_ERRORS
    return False


class NotionClient:
    """Cliente HTTP com a política de retentativa do contrato.

    A retentativa da biblioteca fica desligada de propósito — ver o cabeçalho do módulo.
    """

    def __init__(
        self,
        token: str,
        *,
        notion_version: str = NOTION_VERSION,
        raw: Any = None,
        sleep: Callable[[float], None] = time.sleep,
        jitter: Callable[[], float] | None = None,
        max_attempts: int = MAX_ATTEMPTS,
    ) -> None:
        self.notion_version = notion_version
        self.max_attempts = max(1, int(max_attempts))
        self._sleep = sleep
        self._jitter = jitter or (lambda: random.uniform(0.0, JITTER_MAX_SECONDS))
        self._raw = raw
        # O token só existe aqui. Não vai para `__repr__`, log nem mensagem de erro.
        self._token = token

    def __repr__(self) -> str:  # noqa: D105 — o corpo é a explicação
        return f"NotionClient(notion_version={self.notion_version!r}, token=<oculto>)"

    # --- transporte ----------------------------------------------------------

    def _client(self) -> Any:
        if self._raw is None:
            self._raw = Client(
                auth=self._token,
                notion_version=self.notion_version,
                timeout_ms=TIMEOUT_MS,
                # Ver o cabeçalho do módulo: a política inteira fica neste arquivo.
                retry=False,
            )
        return self._raw

    def close(self) -> None:
        fechar = getattr(self._raw, "close", None)
        if callable(fechar):
            try:
                fechar()
            except Exception:  # pragma: no cover — fechar conexão não pode falhar aqui
                log.debug("falha ao fechar o cliente do Notion", exc_info=True)

    # --- requisição -----------------------------------------------------------

    def request(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        query: dict[str, Any] | None = None,
    ) -> Any:
        """Uma requisição, com retentativa conforme a política documentada.

        Raises:
            NotionError: subclasse conforme o status. Nenhuma mensagem contém o token.
        """
        metodo = method.upper()
        caminho = _normalize_path(path)
        for tentativa in range(1, self.max_attempts + 1):
            try:
                return self._client().request(
                    path=caminho, method=metodo, body=body, query=query
                )
            except Exception as erro:  # noqa: BLE001 — reclassificado logo abaixo
                status = _status_of(erro)
                if status is None and not _is_transport_error(erro):
                    raise  # erro que não é da API nem de rede: bug nosso, não engolir

                if not _retryable(status, metodo) or tentativa >= self.max_attempts:
                    raise _translate(erro, status=status, method=metodo, attempts=tentativa) from erro

                espera = self._delay(erro, tentativa)
                log.warning(
                    "Notion %s %s falhou (%s) — tentativa %d de %d, aguardando %.2f s",
                    metodo,
                    path,
                    status if status is not None else type(erro).__name__,
                    tentativa,
                    self.max_attempts,
                    espera,
                )
                self._sleep(espera)
        raise AssertionError("laço de retentativa terminou sem retorno")  # pragma: no cover

    def get(self, path: str, *, query: dict[str, Any] | None = None) -> Any:
        return self.request("GET", path, query=query)

    def post(self, path: str, body: dict[str, Any] | None = None) -> Any:
        return self.request("POST", path, body=body)

    def patch(self, path: str, body: dict[str, Any] | None = None) -> Any:
        return self.request("PATCH", path, body=body)

    def delete(self, path: str) -> Any:
        return self.request("DELETE", path)

    # --- atraso ---------------------------------------------------------------

    def _delay(self, erro: BaseException, tentativa: int) -> float:
        """`Retry-After` quando existe; senão backoff exponencial. Sempre com jitter.

        A ordem é a da documentação: o cabeçalho do servidor vence o nosso cálculo,
        porque ele sabe quando a janela de limite reabre e nós não.
        """
        cabecalho = _retry_after_seconds(erro)
        if cabecalho is not None:
            base = min(cabecalho, BACKOFF_CAP_SECONDS)
        else:
            base = min(INITIAL_BACKOFF_SECONDS * (2 ** (tentativa - 1)), BACKOFF_CAP_SECONDS)
        return base + self._jitter()


def _normalize_path(path: str) -> str:
    """Tira o `/v1` do caminho, porque a biblioteca já o tem no `base_url`.

    **Isto foi encontrado em execução, não previsto.** O `notion-client` monta o cliente
    httpx com `base_url = "https://api.notion.com/v1/"`, então passar `/v1/users/me` — que
    é como todos os contratos deste projeto nomeiam os endpoints — produz
    `https://api.notion.com/v1/v1/users/me` e um `400 invalid_request_url` cuja mensagem
    não menciona a duplicação.

    A normalização fica aqui, e não nos pontos de chamada, de propósito: os contratos em
    `specs/` falam em `/v1/...`, e é assim que o código deve se ler para que a comparação
    com o contrato seja direta. Traduzir num lugar só é mais barato que lembrar da
    peculiaridade em cada chamada.
    """
    limpo = path.strip()
    if limpo.startswith("/v1/"):
        limpo = limpo[len("/v1/") :]
    elif limpo.startswith("v1/"):
        limpo = limpo[len("v1/") :]
    return limpo.lstrip("/")


# --- classificação de erros ----------------------------------------------------


def _status_of(erro: BaseException) -> int | None:
    status = getattr(erro, "status", None)
    return int(status) if isinstance(status, int) else None


def _is_transport_error(erro: BaseException) -> bool:
    """Sem resposta HTTP: rede fora, DNS, timeout.

    `RequestTimeoutError` é da biblioteca; `httpx.TransportError` cobre o que ela
    **não** embrulha — `ConnectError` sobe cru, e é justamente o caso do teste de rede
    desconectada do Cenário 6.
    """
    return isinstance(erro, (RequestTimeoutError, httpx.TransportError))


def _retryable(status: int | None, method: str) -> bool:
    if status in ALWAYS_RETRYABLE:
        return True
    idempotente = method in IDEMPOTENT_METHODS
    if status in SERVER_ERRORS:
        return idempotente
    if status is None:
        # Transporte. Mesma regra: repetir um POST cujo destino talvez o tenha recebido
        # é como duplicar a reunião.
        return idempotente
    return False


def _retry_after_seconds(erro: BaseException) -> float | None:
    cabecalhos = getattr(erro, "headers", None)
    if cabecalhos is None:
        return None
    try:
        bruto = cabecalhos.get("retry-after")
    except Exception:  # pragma: no cover
        return None
    if not bruto:
        return None
    try:
        segundos = float(bruto)
    except (TypeError, ValueError):
        # A especificação também permite HTTP-date. Não vale reimplementar o parser:
        # cair no backoff exponencial é seguro e a data é raríssima na prática.
        log.debug("Retry-After não numérico (%r) — usando backoff exponencial", bruto)
        return None
    return max(0.0, segundos)


def _translate(erro: BaseException, *, status: int | None, method: str, attempts: int) -> NotionError:
    """Converte o erro da biblioteca num erro nosso, com a mensagem acionável."""
    codigo = getattr(erro, "code", None)
    codigo = codigo.value if hasattr(codigo, "value") else codigo
    detalhe = _safe_message(erro)

    if status == 401:
        return NotionUnauthorized(
            "o Notion recusou o token (401). Gere um novo token de integração interna em "
            "notion.so/my-integrations e atualize `notion_token` em config/settings.toml.",
            status=status,
            code=codigo,
        )
    if status == 404:
        return NotionNotShared(
            "o Notion respondeu 404. Quase sempre isso significa que a página existe mas "
            "não foi compartilhada com a integração — abra a página no Notion, menu ···, "
            "Add connections, e selecione a integração. A API não vaza a existência de um "
            "recurso que o token não alcança, então 'não encontrado' e 'não compartilhado' "
            "chegam com o mesmo código.",
            status=status,
            code=codigo,
        )
    if status == 403:
        return NotionForbidden(
            "o Notion respondeu 403 (restricted_resource): falta capability na integração, "
            "não é compartilhamento. Confira em notion.so/my-integrations que as três estão "
            "marcadas: Read content, Insert content e Update content.",
            status=status,
            code=codigo,
        )
    if status == 400:
        return NotionValidation(
            f"o Notion recusou o corpo da requisição (400 {codigo or 'validation_error'}): "
            f"{detalhe}. Isto é erro de montagem do payload, não de configuração.",
            status=status,
            code=codigo,
        )
    if _is_transport_error(erro):
        return NotionUnreachable(
            f"não foi possível falar com api.notion.com ({type(erro).__name__}). "
            "A transcrição local está intacta e é a fonte da verdade (FR-022); "
            "use `arquivar <session_id>` quando a rede voltar.",
            status=None,
            code=codigo,
        )
    if status in ALWAYS_RETRYABLE:
        return NotionTransient(
            f"o Notion segue indisponível depois de {attempts} tentativa(s) ({status}). "
            "A transcrição local está intacta; tente `arquivar <session_id>` mais tarde.",
            status=status,
            code=codigo,
        )
    if status in SERVER_ERRORS:
        repetivel = method in IDEMPOTENT_METHODS
        sufixo = (
            f"depois de {attempts} tentativa(s)"
            if repetivel
            else (
                f"e {method} não é idempotente — a operação **pode** ter sido aplicada, "
                "então repetir às cegas duplicaria o registro (D-21)"
            )
        )
        return NotionTransient(
            f"o Notion respondeu {status} {sufixo}. {detalhe}",
            status=status,
            code=codigo,
        )
    return NotionError(
        f"o Notion respondeu {status} ({codigo or 'sem código'}): {detalhe}",
        status=status,
        code=codigo,
    )


def _safe_message(erro: BaseException) -> str:
    """Mensagem do erro sem o corpo bruto da resposta.

    O corpo pode ser grande e pode ecoar o payload enviado. Nada aqui carrega o token,
    porque ele vai no cabeçalho `Authorization` e a biblioteca não o repete na mensagem —
    mas o filtro de redação do log é a segunda linha de defesa (FR-057).
    """
    texto = str(erro).strip()
    return texto[:400] if texto else type(erro).__name__


__all__ = [
    "APIErrorCode",
    "APIResponseError",
    "HTTPResponseError",
    "NOTION_VERSION",
    "NotionClient",
    "NotionError",
    "NotionForbidden",
    "NotionNotShared",
    "NotionTransient",
    "NotionUnauthorized",
    "NotionUnreachable",
    "NotionValidation",
    "may_have_applied",
]
