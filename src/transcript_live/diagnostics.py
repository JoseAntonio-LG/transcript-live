"""Comando `verificar`: uma verificação por causa possível, na ordem que importa.

A ordem de contracts/cli.md § Contrato de `verificar` não é estética — **cada passo
isola uma causa distinta**, e um passo que falha não deve contaminar o diagnóstico dos
outros. Por isso cada verificação reporta sozinha, com o código de saída que lhe
corresponde, e a lista inteira é executada mesmo quando uma falha.

Ordem:

1. Configuração carrega, chaves obrigatórias presentes, e `data/` resolve para
   diretório **fora** de pasta sincronizada com nuvem (FR-046).
2. `GET /v1/users/me` → **401 significa token ruim**.
3. `GET /v1/pages/{parent}` → **404 significa página não compartilhada**, não
   inexistente.
4. **403** em qualquer chamada → capability faltando, não compartilhamento.
5. Enumerar dispositivos: mic e loopback default resolvem?
6. VRAM livre ≥ reserva?
7. **Transcrever 2 s de áudio de verdade** — um smoke test de "GPU detectada"
   **não prova nada**: `import ctranslate2` e `get_cuda_device_count()` funcionam sem
   cuBLAS, e o erro só aparece no primeiro `transcribe()` (D-12).
8. A **configuração** vigente permite o degrau principal no passe definitivo?
   Aritmética pura, sem carregar modelo (FR-068).
9. Em que degrau as sessões recentes **de fato** saíram? Lido de `session.json`
   (FR-068a).
10. O atalho da área de trabalho existe e aponta para este ambiente? (FR-134) Ausência é
    **aviso**, nunca falha: o programa funciona sem atalho nenhum. A comparação é entre
    caminhos resolvidos, porque a leitura de um `.lnk` devolve formato curto 8.3 (J-13).

Os passos 8 e 9 foram acrescentados porque o passo 7 passou com zero falhas no mesmo dia
em que uma reunião de 50 min saiu no degrau reduzido: ele mede a placa **ociosa**. Eles
respondem perguntas diferentes de propósito — configuração e histórico — e FR-068b exige
que sejam distinguíveis: um `ok` no 8 não pode encobrir um `aviso` no 9.

Um passo que **não pôde** ser executado reporta `PENDENTE` com o motivo, nunca `OK`: um
`verificar` que dissesse "OK" sem ter testado nada seria pior que um que admite o que
ainda não sabe.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Callable

from .config import ConfigError, Settings, load_settings, require_notion
from .logging_setup import DATA_DIR, get_logger

log = get_logger("diagnostics")

EXIT_OK = 0
EXIT_CONFIG = 1
EXIT_NO_DEVICE = 2
EXIT_NOTION = 3
EXIT_ALREADY_RECORDING = 4
EXIT_TRANSCRIPTION = 5

#: Marcas de pasta sincronizada com nuvem no caminho (FR-046).
_MARCAS_NUVEM = (
    "onedrive",
    "google drive",
    "googledrive",
    "dropbox",
    "icloud",
    "creative cloud",
    "sharepoint",
)

#: Variáveis de ambiente que apontam raízes de sincronização.
_ENV_NUVEM = ("OneDrive", "OneDriveCommercial", "OneDriveConsumer")


class CheckStatus(str, Enum):
    OK = "OK"
    FALHOU = "FALHOU"
    PENDENTE = "PENDENTE"
    #: Funciona, mas não no melhor caminho. Existe porque "VRAM abaixo da reserva" não é
    #: falha — a escada de degradação foi feita exatamente para isso (D-11) — e também
    #: não é OK. Não altera o código de saída: o contrato reserva os códigos não-zero
    #: para o que impede o programa de funcionar.
    AVISO = "AVISO"


@dataclass(frozen=True)
class CheckResult:
    step: int
    name: str
    status: CheckStatus
    detail: str
    exit_code: int = EXIT_OK

    @property
    def failed(self) -> bool:
        return self.status is CheckStatus.FALHOU


def is_cloud_synced(path: Path) -> tuple[bool, str]:
    """`data/` está dentro de pasta sincronizada com nuvem? (FR-046)

    Duas evidências, porque cada uma pega um caso que a outra não pega: o caminho
    citar um serviço conhecido, e as variáveis de ambiente que o OneDrive define
    apontarem para um ancestral do diretório.
    """
    resolvido = path.resolve()
    texto = str(resolvido).lower()
    for marca in _MARCAS_NUVEM:
        if marca in texto:
            return True, f"o caminho contém {marca!r}"

    for variavel in _ENV_NUVEM:
        raiz = os.environ.get(variavel)
        if not raiz:
            continue
        try:
            raiz_resolvida = Path(raiz).resolve()
        except OSError:
            continue
        if resolvido == raiz_resolvida or raiz_resolvida in resolvido.parents:
            return True, f"está dentro de %{variavel}% ({raiz_resolvida})"

    return False, ""


def check_configuration(
    settings_path: Path | None = None,
) -> tuple[list[CheckResult], Settings | None]:
    """Passo 1: configuração + local de `data/`.

    Devolve também a configuração lida, porque os passos 6 e 7 dependem dela e carregar
    o arquivo duas vezes registraria a configuração duas vezes no log.
    """
    resultados: list[CheckResult] = []

    try:
        settings = load_settings(settings_path, strict=True)
    except ConfigError as erro:
        return (
            [
                CheckResult(
                    step=1,
                    name="Configuração carrega",
                    status=CheckStatus.FALHOU,
                    detail=str(erro),
                    exit_code=EXIT_CONFIG,
                )
            ],
            None,
        )

    resultados.append(
        CheckResult(
            step=1,
            name="Configuração carrega",
            status=CheckStatus.OK,
            detail=f"lida de {settings.source_path}",
        )
    )

    # As chaves do Notion não bloqueiam gravar nem transcrever — só arquivar. O
    # diagnóstico as reporta com o código 3 (Notion inacessível), não com o 1.
    try:
        require_notion(settings)
        resultados.append(
            CheckResult(
                step=1,
                name="Chaves obrigatórias do Notion presentes",
                status=CheckStatus.OK,
                detail="token e página-mãe configurados",
            )
        )
    except ConfigError as erro:
        resultados.append(
            CheckResult(
                step=1,
                name="Chaves obrigatórias do Notion presentes",
                status=CheckStatus.FALHOU,
                detail=str(erro),
                exit_code=EXIT_NOTION,
            )
        )

    resultados.append(_check_data_dir())
    return resultados, settings


def _check_data_dir() -> CheckResult:
    sincronizado, motivo = is_cloud_synced(DATA_DIR)
    if sincronizado:
        return CheckResult(
            step=1,
            name="data/ fora de pasta sincronizada com nuvem",
            status=CheckStatus.FALHOU,
            detail=(
                f"{DATA_DIR} é sincronizado: {motivo}. Áudio e transcrição de reunião "
                "não devem sair da máquina (FR-046, FR-048) — mova o projeto para um "
                "diretório local, fora de qualquer pasta sincronizada."
            ),
            exit_code=EXIT_CONFIG,
        )
    return CheckResult(
        step=1,
        name="data/ fora de pasta sincronizada com nuvem",
        status=CheckStatus.OK,
        detail=str(DATA_DIR.resolve()),
    )


def check_notion(settings: Settings | None) -> list[CheckResult]:
    """Passos 2–4: token, página-mãe e capabilities (T065, FR-061, D-18).

    Os três são passos separados porque mandam o usuário a **três lugares diferentes**:
    401 é o token, 404 é o `Add connections` da página, 403 é a lista de capabilities da
    integração. Um relatório que os misturasse mandaria ao lugar errado — e o 404 é o mais
    confuso de todos, porque a API não vaza a existência de um recurso que o token não
    alcança, então "não existe" e "não compartilhada" chegam idênticos.

    O passo 4 não é uma requisição própria: capability faltando aparece como 403 em
    **qualquer** chamada. O que ele reporta é a leitura dos dois passos anteriores.
    """
    if settings is None:
        return [
            CheckResult(
                step=passo,
                name=nome,
                status=CheckStatus.PENDENTE,
                detail="não executado: a configuração não carregou (passo 1)",
            )
            for passo, nome in (
                (2, "Token do Notion aceito (GET /v1/users/me)"),
                (3, "Página-mãe acessível (GET /v1/pages/{parent})"),
                (4, "Capabilities da integração"),
            )
        ]

    if not settings.has_notion_token():
        # O passo 1 já reportou a falta com o código 3. Repetir a falha aqui contaria a
        # mesma causa duas vezes; o que falta é dizer que o teste não foi feito.
        return [
            CheckResult(
                step=passo,
                name=nome,
                status=CheckStatus.PENDENTE,
                detail="não executado: notion_token não está configurado",
            )
            for passo, nome in (
                (2, "Token do Notion aceito (GET /v1/users/me)"),
                (3, "Página-mãe acessível (GET /v1/pages/{parent})"),
                (4, "Capabilities da integração"),
            )
        ]

    from .archive.notion_client import NotionClient
    from .archive.schema import EXCLUSIVITY_REMINDER, verify_access

    cliente = NotionClient(settings.notion_token())
    try:
        relatorio = verify_access(cliente, settings.notion_parent_page_id)
    finally:
        cliente.close()

    resultados = [
        CheckResult(
            step=2,
            name="Token do Notion aceito (GET /v1/users/me)",
            status=CheckStatus.OK if relatorio.token_ok else CheckStatus.FALHOU,
            detail=relatorio.token_detail,
            exit_code=EXIT_OK if relatorio.token_ok else EXIT_NOTION,
        ),
        CheckResult(
            step=3,
            name="Página-mãe acessível (GET /v1/pages/{parent})",
            status=CheckStatus.OK if relatorio.parent_ok else CheckStatus.FALHOU,
            detail=(
                f"{relatorio.parent_detail}. {EXCLUSIVITY_REMINDER}"
                if relatorio.parent_ok
                else relatorio.parent_detail
            ),
            exit_code=EXIT_OK if relatorio.parent_ok else EXIT_NOTION,
        ),
    ]

    # 403 em qualquer uma das duas chamadas é capability faltando, não compartilhamento.
    faltou_capability = any(
        "capability" in (r.detail or "") for r in resultados if r.status is CheckStatus.FALHOU
    )
    if faltou_capability:
        resultados.append(
            CheckResult(
                step=4,
                name="Capabilities da integração",
                status=CheckStatus.FALHOU,
                detail=(
                    "o Notion respondeu 403 em algum dos passos acima: falta capability. "
                    "Marque as três em notion.so/my-integrations — Read content, "
                    "Insert content e Update content."
                ),
                exit_code=EXIT_NOTION,
            )
        )
    elif relatorio.ok:
        resultados.append(
            CheckResult(
                step=4,
                name="Capabilities da integração",
                status=CheckStatus.OK,
                detail=(
                    "nenhum 403 nas chamadas de leitura. Insert e Update só se provam ao "
                    "escrever, no primeiro arquivamento — um 403 lá é capability, não "
                    "compartilhamento"
                ),
            )
        )
    else:
        resultados.append(
            CheckResult(
                step=4,
                name="Capabilities da integração",
                status=CheckStatus.PENDENTE,
                detail="não avaliável: um passo anterior falhou por outra causa",
            )
        )
    return resultados


# --- Passo 5: dispositivos (T050) ---------------------------------------------


def check_devices() -> CheckResult:
    """Mic default e loopback do alto-falante default resolvem?

    Isolado dos passos de GPU de propósito: um fone desconectado e um cuBLAS ausente são
    causas completamente diferentes, e um relatório que as misturasse mandaria o usuário
    procurar no lugar errado.
    """
    try:
        from .capture.devices import resolve_devices

        conjunto = resolve_devices()
    except Exception as erro:
        return CheckResult(
            step=5,
            name="Dispositivos de áudio resolvem",
            status=CheckStatus.FALHOU,
            detail=(
                f"{erro}. Sem microfone default ou sem loopback do alto-falante default "
                "não há as duas trilhas independentes que a captura exige (FR-001)."
            ),
            exit_code=EXIT_NO_DEVICE,
        )
    return CheckResult(
        step=5,
        name="Dispositivos de áudio resolvem",
        status=CheckStatus.OK,
        detail=conjunto.describe(),
    )


# --- Passo 6: VRAM e cuBLAS (T050) --------------------------------------------


def check_vram(settings: Settings) -> list[CheckResult]:
    """VRAM livre contra a reserva, presença do cuBLAS e o degrau que seria usado.

    Abaixo da reserva **não** é falha: a escada de degradação existe para isso (D-11).
    Vira `AVISO` com o degrau que seria escolhido, que é a informação de que o usuário
    precisa para decidir se fecha o Chrome antes da reunião.
    """
    from .transcribe import cuda_paths, engine

    resultados: list[CheckResult] = []

    estado_cublas = cuda_paths.ensure_cuda_path(force=True)
    resultados.append(
        CheckResult(
            step=6,
            name="cuBLAS presente e no PATH",
            status=CheckStatus.OK if estado_cublas.ok else CheckStatus.AVISO,
            detail=estado_cublas.describe(),
        )
    )

    gpus = engine.cuda_device_count()
    livre = engine.free_vram_mib()
    reserva = int(settings.reserva_vram_mib)

    if gpus <= 0:
        detalhe = (
            "nenhuma GPU visível ao ctranslate2 — a transcrição vai usar a CPU, "
            "a 0,97× de tempo real (62 min por hora de áudio)"
        )
        status = CheckStatus.AVISO
    elif livre is None:
        detalhe = (
            "GPU visível, mas a VRAM livre não é medível (nvidia-ml-py ausente ou NVML "
            "indisponível). Sem medição o passe ao vivo não usa GPU, para não arriscar o "
            "vídeo da chamada (SC-009)"
        )
        status = CheckStatus.AVISO
    elif livre >= reserva:
        detalhe = f"{livre} MiB livres ≥ reserva de {reserva} MiB"
        status = CheckStatus.OK
    else:
        detalhe = (
            f"{livre} MiB livres < reserva de {reserva} MiB. Não é falha: a escada "
            "desce um degrau. Fechar Chrome ou Teams libera VRAM"
        )
        status = CheckStatus.AVISO

    resultados.append(
        CheckResult(step=6, name="VRAM livre ≥ reserva", status=status, detail=detalhe)
    )

    # `start_at` é o que o passe ao vivo de fato usa (R-02, FR-071). Sem ele, este passo
    # anunciaria o degrau principal ao vivo numa máquina livre — descrevendo uma política
    # que o código não segue mais.
    ao_vivo = engine.choose_rung(
        engine.build_ladder(settings),
        live=True,
        free_mib=livre,
        cuda_devices=gpus,
        start_at=engine.LIVE_START_RUNG,
    )
    definitivo = engine.choose_rung(
        engine.build_ladder(settings), live=False, free_mib=livre, cuda_devices=gpus
    )
    detalhe_degrau = (
        "ao vivo: "
        + (
            "postergado para depois da reunião (FR-020)"
            if ao_vivo.postponed
            else ao_vivo.rung.describe()
        )
        + " | definitivo: "
        + ("nenhum degrau viável" if definitivo.postponed else definitivo.rung.describe())
    )
    if not estado_cublas.ok:
        # Sem esta ressalva o relatório se contradiz: a escada decide por **VRAM** (D-11) e
        # escolheria um degrau de GPU mesmo sem cuBLAS. Em execução o degrau falha e a
        # escada desce, mas gastando tentativas — e um relatório que não avisa faria o
        # usuário procurar a causa na placa em vez de na instalação.
        detalhe_degrau += (
            ". Atenção: a escada decide por VRAM e não vê o cuBLAS — com ele ausente, "
            "um degrau de GPU só falha na primeira inferência e a escada desce depois"
        )
    resultados.append(
        CheckResult(
            step=6,
            name="Degrau escolhido pela escada de degradação",
            status=CheckStatus.OK if estado_cublas.ok else CheckStatus.AVISO,
            detail=detalhe_degrau,
        )
    )
    return resultados


# --- Passo 7: transcrever de verdade (T050, D-12) -----------------------------

#: Duração da amostra. Dois segundos bastam: o que se prova aqui é que o cuBLAS carrega
#: e o GEMM roda, não a qualidade do modelo.
SMOKE_SECONDS = 2.0


def _amostra_de_audio(seconds: float = SMOKE_SECONDS, sample_rate: int = 16_000):  # noqa: ANN201
    """Sinal sintético com envelope, só para exercitar encoder e decoder.

    Não é fala e não precisa ser: o Silero recusaria um tom puro como fala e nenhum
    texto sairia daqui de qualquer forma. O que importa é que a inferência **execute** —
    é ali, e só ali, que a ausência de cuBLAS aparece.
    """
    import numpy as np

    t = np.arange(int(seconds * sample_rate), dtype=np.float32) / sample_rate
    envelope = 0.5 * (1.0 + np.sin(2.0 * np.pi * 3.0 * t))
    onda = 0.25 * np.sin(2.0 * np.pi * 180.0 * t) + 0.12 * np.sin(2.0 * np.pi * 420.0 * t)
    return (onda * envelope).astype(np.float32)


def check_transcription(settings: Settings) -> CheckResult:
    """**Transcreve 2 s de áudio de verdade.** É o único passo que prova a transcrição.

    Um smoke test de "GPU detectada" **não prova nada**: `import ctranslate2` e
    `get_cuda_device_count()` funcionam sem cuBLAS, e o erro só aparece no primeiro
    `transcribe()` — que, para piorar, devolve um **gerador**, então nem chamá-lo basta:
    é preciso consumir (D-12). `engine.transcribe` consome.
    """
    import gc
    from time import perf_counter

    from .transcribe import engine

    decisao = engine.decide(settings, live=False)
    if decisao.postponed:
        return CheckResult(
            step=7,
            name="Transcrever 2 s de áudio de verdade",
            status=CheckStatus.FALHOU,
            detail=f"nenhum degrau de transcrição viável: {decisao.reason}",
            exit_code=EXIT_TRANSCRIPTION,
        )

    modelo = None
    try:
        inicio = perf_counter()
        modelo = engine.load_model(decisao.rung)
        carga = perf_counter() - inicio
        inicio = perf_counter()
        resultado = engine.transcribe(modelo, _amostra_de_audio())
        decorrido = perf_counter() - inicio
    except Exception as erro:
        return CheckResult(
            step=7,
            name="Transcrever 2 s de áudio de verdade",
            status=CheckStatus.FALHOU,
            detail=(
                f"{type(erro).__name__}: {erro}. Com degrau de GPU, a causa mais comum é "
                "cuBLAS: as duas DLLs (cublas64_12.dll e cublasLt64_12.dll) precisam "
                "estar no PATH — os.add_dll_directory() não funciona aqui (D-12). "
                "Se o modelo não está no cache do Hugging Face, baixe antes: o download "
                "não acontece no meio de uma reunião por decisão de projeto."
            ),
            exit_code=EXIT_TRANSCRIPTION,
        )
    finally:
        if modelo is not None:
            del modelo
            gc.collect()

    return CheckResult(
        step=7,
        name="Transcrever 2 s de áudio de verdade",
        status=CheckStatus.OK,
        detail=(
            f"{decisao.rung.label}: modelo carregado em {carga:.1f} s, "
            f"{SMOKE_SECONDS:.0f} s de áudio processados em {decorrido:.2f} s, "
            f"{len(resultado.segments)} trecho(s)"
        ),
    )


# --- Passos 8 e 9: a escolha de degrau, por configuração e por histórico -------
#
# Existem porque o passo 7 passou com zero falhas no mesmo dia em que uma reunião de 50
# min saiu no degrau reduzido: ele transcreve 2 s **com a máquina ociosa**, e a decisão
# que importa acontece com uma chamada de vídeo aberta e um modelo saindo da placa. Os
# dois passos atacam metades diferentes disso — um olha a configuração, o outro olha o
# que de fato aconteceu — e é por isso que FR-068b exige que sejam distinguíveis: um
# `ok` na configuração não diz nada sobre o histórico, e vice-versa.


#: Quantas sessões o passo 9 examina. Suficiente para uma degradação recorrente ficar
#: visível, e curto o bastante para o relatório não crescer com o acervo.
RECENT_SESSIONS = 10


def check_rung_budget(settings: Settings) -> CheckResult:
    """Passo 8: a configuração vigente permite o degrau principal no definitivo? (FR-068)

    Aritmética pura, sem carregar modelo: total da placa menos o que o passe ao vivo
    retém, contra a reserva exigida pelo degrau principal. Cobre o caso que nenhuma
    medição instantânea cobre — uma configuração que **nunca** vai permitir o melhor
    resultado, mesmo com a máquina inteira livre.

    `AVISO`, nunca `FALHA`: uma configuração apertada entrega transcrição, só entrega
    pior. O contrato reserva os códigos não-zero para o que impede o programa de rodar.
    """
    from .transcribe import engine

    total = engine.total_vram_mib()
    if total is None:
        return CheckResult(
            step=8,
            name="Configuração permite o degrau principal no passe definitivo",
            status=CheckStatus.PENDENTE,
            detail=(
                "não executado: a VRAM total não é medível (nvidia-ml-py ausente ou NVML "
                "indisponível). Sem o total não há aritmética a fazer"
            ),
        )

    retido = engine.live_retained_mib(settings)
    exigido = int(engine.build_ladder(settings)[0].vram_required_mib)
    sobra = total - retido

    politica = (
        f"passe ao vivo retém {retido} MiB"
        if retido
        else "transcrição progressiva desligada: o passe ao vivo não retém nada"
    )
    if sobra >= exigido:
        return CheckResult(
            step=8,
            name="Configuração permite o degrau principal no passe definitivo",
            status=CheckStatus.OK,
            detail=f"{politica}; sobram {sobra} dos {total} ≥ {exigido} exigidos",
        )
    return CheckResult(
        step=8,
        name="Configuração permite o degrau principal no passe definitivo",
        status=CheckStatus.AVISO,
        detail=(
            f"{politica}; sobram {sobra} dos {total} < {exigido} exigidos — o passe "
            "definitivo tende a cair de degrau mesmo com a máquina livre. Baixar "
            "`reserva_vram_mib` ou desligar `transcricao_ao_vivo` resolve"
        ),
    )


def check_recent_rungs(settings: Settings, sessions_dir: Path | None = None) -> CheckResult:
    """Passo 9: em que degrau as sessões recentes saíram? (FR-068a, SC-032)

    Lido de `data/sessions/*/session.json`, campo `transcription.model`, que **já era
    gravado antes desta feature** — é o que faz o passo funcionar retroativamente sobre o
    acervo existente, e é o campo que permitiu diagnosticar a sessão de 18/08 depois do
    fato. `rung_reason` só existe nas sessões novas; quando falta, o degrau é relatado
    sem o motivo, em vez de o passo desistir da sessão (FR-088).
    """
    from .session import iter_sessions
    from .transcribe import engine

    principal = engine.build_ladder(settings)[0].label
    nome = "Degrau efetivo das sessões recentes"

    examinadas: list[tuple[str, str, str | None]] = []
    for registro in iter_sessions(sessions_dir):
        meta = registro.transcription
        if meta is None or not meta.model:
            continue
        examinadas.append((registro.session_id, meta.model, meta.rung_reason))
        if len(examinadas) >= RECENT_SESSIONS:
            break

    if not examinadas:
        return CheckResult(
            step=9,
            name=nome,
            status=CheckStatus.PENDENTE,
            detail="não executado: nenhuma sessão transcrita em disco ainda",
        )

    contagem: dict[str, int] = {}
    for _id, modelo, _motivo in examinadas:
        curto = modelo.split("/")[0]
        contagem[curto] = contagem.get(curto, 0) + 1
    resumo = f"{len(examinadas)} sessão(ões): " + ", ".join(
        f"{quantas}× {curto}" for curto, quantas in sorted(contagem.items())
    )

    reduzidas = [(sid, modelo, motivo) for sid, modelo, motivo in examinadas if modelo != principal]
    if not reduzidas:
        return CheckResult(
            step=9,
            name=nome,
            status=CheckStatus.OK,
            detail=f"{resumo} — todas no degrau principal",
        )

    linhas = [resumo]
    for sid, modelo, motivo in reduzidas:
        curto = modelo.split("/")[0]
        # O motivo é o de FR-066, gravado pela própria sessão. Sessões anteriores à
        # feature não o têm, e dizer "motivo não registrado" é mais honesto do que
        # inventar um a partir do degrau.
        explicacao = motivo or "motivo não registrado (sessão anterior a esta versão)"
        linhas.append(f"{sid} saiu em {curto} — {explicacao}")
    return CheckResult(
        step=9,
        name=nome,
        status=CheckStatus.AVISO,
        detail="\n        ".join(linhas),
    )


def check_shortcut() -> CheckResult:
    """Passo 10: o atalho da área de trabalho existe e aponta para este ambiente? (FR-134)

    **Ausência é `AVISO`, nunca `FALHOU`**: o programa funciona sem atalho nenhum, e o
    contrato reserva os códigos não-zero para o que impede o programa de rodar.

    A comparação é entre **caminhos resolvidos**, nunca entre strings. Medido em J-13: a
    leitura de um `.lnk` devolve o caminho em formato curto 8.3
    (`C:\\dev\\PROJET~1\\VENV~1\\Scripts\\pythonw.exe`), e comparar texto acusaria um atalho
    perfeitamente correto. Quem faz a comparação é `app.shortcut.points_to_this_environment`.
    """
    nome = "Atalho da área de trabalho"
    try:
        from .app import shortcut as atalho_mod
    except Exception as erro:  # noqa: BLE001 — comtypes ausente é caso legítimo
        return CheckResult(
            step=10,
            name=nome,
            status=CheckStatus.PENDENTE,
            detail=f"não executado: {erro}",
        )

    try:
        atalho = atalho_mod.read_shortcut()
    except atalho_mod.ShortcutError as erro:
        return CheckResult(step=10, name=nome, status=CheckStatus.AVISO, detail=str(erro))

    if atalho is None:
        return CheckResult(
            step=10,
            name=nome,
            status=CheckStatus.AVISO,
            detail=(
                f"{atalho_mod.SHORTCUT_NAME} não existe na área de trabalho. Rode "
                "`python -m transcript_live atalho` para criá-lo. Não é falha: o programa "
                "funciona sem atalho"
            ),
        )

    if atalho_mod.points_to_this_environment(atalho):
        return CheckResult(
            step=10,
            name=nome,
            status=CheckStatus.OK,
            detail=(
                f"{atalho_mod.SHORTCUT_NAME} aponta para o pythonw.exe deste ambiente "
                f"(comparação por caminho resolvido; o .lnk devolveu '{atalho.path}')"
            ),
        )

    return CheckResult(
        step=10,
        name=nome,
        status=CheckStatus.AVISO,
        detail=(
            f"{atalho_mod.SHORTCUT_NAME} aponta para '{atalho.path}' "
            f"{atalho.arguments}, que não é este ambiente. Se o projeto foi movido, rode "
            "`python -m transcript_live atalho` para reapontá-lo"
        ),
    )


def run_checks(
    settings_path: Path | None = None,
    *,
    on_result: Callable[[CheckResult], None] | None = None,
) -> list[CheckResult]:
    """Executa todas as verificações disponíveis, em ordem.

    A lista inteira roda mesmo quando um passo falha: cada um isola uma causa, e parar
    no primeiro esconderia as outras.

    Args:
        on_result: chamado com cada `CheckResult` **assim que ele sai**. Existe para a
            janela: FR-123 pede o resultado de cada verificação, e o contrato do canal diz
            "o resultado volta pelo retrato, um passo por vez". Sem este gancho, quem
            quisesse relatar progresso teria de recompor a lista de verificações por fora, e
            aí passariam a existir duas versões da ordem dos passos — exatamente o que o
            docstring deste módulo diz que a ordem não pode ter.
    """
    resultados: list[CheckResult] = []

    def registrar(*novos: CheckResult) -> None:
        for resultado in novos:
            resultados.append(resultado)
            if on_result is not None:
                try:
                    on_result(resultado)
                except Exception:  # noqa: BLE001 — um leitor não derruba o diagnóstico
                    log.exception("consumidor de resultado do diagnóstico levantou exceção")

    iniciais, settings = check_configuration(settings_path)
    registrar(*iniciais)
    registrar(*check_notion(settings))
    registrar(check_devices())

    if settings is None:
        # Sem configuração não há reserva de VRAM nem nome de modelo para testar. O
        # passo 1 já reportou a causa; repetir aqui só confundiria.
        registrar(
            *[
                CheckResult(
                    step=passo,
                    name=nome,
                    status=CheckStatus.PENDENTE,
                    detail="não executado: a configuração não carregou (passo 1)",
                )
                for passo, nome in (
                    (6, "VRAM livre ≥ reserva"),
                    (7, "Transcrever 2 s de áudio de verdade"),
                    (8, "Configuração permite o degrau principal no passe definitivo"),
                    (9, "Degrau efetivo das sessões recentes"),
                )
            ]
        )
        registrar(check_shortcut())
        return resultados

    registrar(*check_vram(settings))
    registrar(check_transcription(settings))
    registrar(check_rung_budget(settings))
    registrar(check_recent_rungs(settings))
    registrar(check_shortcut())
    return resultados


def format_report(resultados: list[CheckResult]) -> str:
    linhas = ["Diagnóstico do Transcript.Live", "=" * 34, ""]
    for resultado in resultados:
        marca = {
            CheckStatus.OK: "[ ok ]",
            CheckStatus.FALHOU: "[FALHA]",
            CheckStatus.PENDENTE: "[pend]",
            CheckStatus.AVISO: "[avis]",
        }[resultado.status]
        linhas.append(f"{marca} {resultado.step}. {resultado.name}")
        if resultado.detail:
            linhas.append(f"        {resultado.detail}")
    falhas = [r for r in resultados if r.failed]
    linhas.append("")
    linhas.append(
        f"{len(falhas)} falha(s), "
        f"{sum(1 for r in resultados if r.status is CheckStatus.AVISO)} aviso(s), "
        f"{sum(1 for r in resultados if r.status is CheckStatus.PENDENTE)} pendente(s)."
    )
    return "\n".join(linhas)


def exit_code_for(resultados: list[CheckResult]) -> int:
    """Primeiro código de falha na ordem das verificações — a causa mais a montante."""
    for resultado in resultados:
        if resultado.failed:
            return resultado.exit_code
    return EXIT_OK


def verificar(settings_path: Path | None = None) -> tuple[int, str]:
    """Roda o diagnóstico e devolve `(código de saída, relatório)`."""
    resultados = run_checks(settings_path)
    relatorio = format_report(resultados)
    for linha in relatorio.splitlines():
        log.info("verificar | %s", linha)
    return exit_code_for(resultados), relatorio


def settings_or_defaults() -> Settings:
    """Configuração para o caminho de gravação: nunca bloqueia por arquivo ausente.

    FR-003 diz que iniciar uma gravação não pede nenhum dado. Exigir `settings.toml`
    aqui contradiria isso; quem cobra o arquivo é `verificar`.
    """
    return load_settings()
