"""Plataforma da reunião por quem está renderizando áudio (FR-030, D-06).

Melhor esforço, e as ressalvas são medidas:

- **Nome do processo, não `DisplayName`.** O `DisplayName` da sessão de áudio vem
  frequentemente vazio ou como string de recurso (`@%SystemRoot%\\...`).
- **Teams e Chrome são multiprocesso**: a sessão de áudio pertence a um processo
  filho, então é preciso subir a árvore com `psutil` para achar o nome que interessa.
- **`GetPeakValue()` só reporta o período anterior.** Uma leitura isolada vale pouco;
  a leitura útil é o **máximo** numa janela de 1–2 s, amostrada a ~10 Hz.
- **`CoInitialize()` é obrigatório** na thread que faz as chamadas.

O Meet roda dentro do navegador, então o nome do processo é `chrome.exe` — que é
igualmente o nome de quem está tocando música. Para não chamar YouTube de reunião, o
navegador só é classificado como `Meet` quando um título de janela **daquele processo**
casa com a marca do Meet. É heurística, e está isolada numa função só para que fique
óbvio que é ela quem pode errar.

O segundo produto deste módulo é `meeting_active`, a **evidência independente** que
`signal_check` exige antes de alarmar sobre silêncio no loopback (D-05): se algum
processo renderizou áudio na janela e a nossa trilha de loopback gravou zeros exatos,
o problema é de captura, não de ninguém ter falado ainda.

Capturar *apenas* o áudio do Teams está fora de escopo confirmado: exigiria a Process
Loopback API do Windows, que nenhuma biblioteca Python expõe.
"""

from __future__ import annotations

import ctypes
import re
import time
from ctypes import wintypes
from dataclasses import dataclass, field

from ..logging_setup import get_logger
from .devices import ensure_com_initialized

log = get_logger("capture.platform_detect")

PLATAFORMA_OUTRO = "Outro"

#: Nome de processo → plataforma. Minúsculas.
_PROCESSOS_CONHECIDOS: dict[str, str] = {
    "ms-teams.exe": "Teams",
    "teams.exe": "Teams",
    "msteams.exe": "Teams",
    "zoom.exe": "Zoom",
    "cpthost.exe": "Zoom",  # processo auxiliar do Zoom
    "meet.exe": "Meet",
}

#: Navegadores: só viram `Meet` com evidência no título da janela.
_NAVEGADORES = frozenset(
    {"chrome.exe", "msedge.exe", "firefox.exe", "brave.exe", "opera.exe", "vivaldi.exe"}
)

#: `\bmeet\b` para não casar "Meetup". O título do Chrome numa chamada é algo como
#: "Meet – abc-defg-hij - Google Chrome".
_MARCA_MEET = re.compile(r"\bmeet\b|meet\.google\.com", re.IGNORECASE)

#: Processos do próprio SO que renderizam áudio e não são reunião.
_IGNORADOS = frozenset({"audiodg.exe", "svchost.exe", "python.exe", "pythonw.exe"})

POLL_HZ = 10.0
WINDOW_SECONDS = 1.5


@dataclass
class PlatformProbe:
    """Resultado da sondagem."""

    platform: str | None = None
    meeting_active: bool = False
    peaks: dict[str, float] = field(default_factory=dict)

    def describe(self) -> str:
        topo = sorted(self.peaks.items(), key=lambda kv: kv[1], reverse=True)[:3]
        detalhe = ", ".join(f"{nome}={pico:.3f}" for nome, pico in topo) or "nenhum áudio"
        return f"plataforma={self.platform or '—'} reunião_ativa={self.meeting_active} ({detalhe})"


def probe(
    *, window_seconds: float = WINDOW_SECONDS, poll_hz: float = POLL_HZ
) -> PlatformProbe:
    """Amostra as sessões de áudio e devolve plataforma + evidência de reunião ativa.

    Nunca levanta: qualquer falha de COM ou do `pycaw` vira `PlatformProbe()` vazio e
    um aviso no log. Isto é melhor esforço (FR-030) — deixar a gravação cair porque a
    detecção de plataforma falhou seria inverter a prioridade.
    """
    try:
        return _probe(window_seconds=window_seconds, poll_hz=poll_hz)
    except Exception as erro:
        log.warning("sondagem de plataforma falhou (segue sem plataforma): %s", erro)
        return PlatformProbe()


def _probe(*, window_seconds: float, poll_hz: float) -> PlatformProbe:
    ensure_com_initialized()
    from pycaw.api.endpointvolume import IAudioMeterInformation
    from pycaw.pycaw import AudioUtilities

    picos: dict[str, float] = {}
    pids: dict[str, int] = {}
    intervalo = 1.0 / poll_hz if poll_hz > 0 else 0.1
    fim = time.perf_counter() + window_seconds

    while True:
        for sessao in AudioUtilities.GetAllSessions():
            nome = _nome_do_processo(sessao)
            if nome is None or nome in _IGNORADOS:
                continue
            try:
                medidor = sessao._ctl.QueryInterface(IAudioMeterInformation)
                pico = float(medidor.GetPeakValue())
            except Exception:
                continue
            if pico > picos.get(nome, -1.0):
                picos[nome] = pico
                if sessao.ProcessId:
                    pids[nome] = int(sessao.ProcessId)
        if time.perf_counter() >= fim:
            break
        time.sleep(intervalo)

    resultado = PlatformProbe(peaks=picos)
    # Qualquer processo audível na janela conta como evidência de que **algo** está
    # renderizando áudio — que é exatamente o que D-05 pede antes de alarmar sobre
    # silêncio no loopback.
    resultado.meeting_active = any(pico > 0.0 for pico in picos.values())
    resultado.platform = _classificar(picos, pids)
    log.info("sondagem de plataforma: %s", resultado.describe())
    return resultado


def _nome_do_processo(sessao) -> str | None:  # noqa: ANN001 — tipo do pycaw
    """Nome do processo da sessão, subindo a árvore quando for processo filho."""
    processo = getattr(sessao, "Process", None)
    if processo is None:
        return None
    try:
        nome = processo.name()
    except Exception:
        return None

    minusculo = nome.lower()
    if minusculo in _PROCESSOS_CONHECIDOS or minusculo in _NAVEGADORES:
        return minusculo

    # Teams e Chrome renderizam áudio de um processo filho: o nome útil está acima.
    try:
        for ancestral in processo.parents():
            candidato = ancestral.name().lower()
            if candidato in _PROCESSOS_CONHECIDOS or candidato in _NAVEGADORES:
                return candidato
    except Exception:
        pass
    return minusculo


def _classificar(picos: dict[str, float], pids: dict[str, int]) -> str | None:
    audiveis = {nome: pico for nome, pico in picos.items() if pico > 0.0}
    if not audiveis:
        return None

    # App nativo de reunião tem precedência sobre navegador: se o Teams está audível,
    # o navegador tocando outra coisa não muda o veredito.
    for nome in sorted(audiveis, key=lambda n: audiveis[n], reverse=True):
        if nome in _PROCESSOS_CONHECIDOS:
            return _PROCESSOS_CONHECIDOS[nome]

    for nome in sorted(audiveis, key=lambda n: audiveis[n], reverse=True):
        if nome in _NAVEGADORES and _navegador_esta_no_meet(pids.get(nome)):
            return "Meet"

    return PLATAFORMA_OUTRO


def _navegador_esta_no_meet(pid: int | None) -> bool:
    """Heurística isolada: algum título de janela do navegador cita o Meet?

    O processo que renderiza o áudio no Chrome é um filho sem janela, então a busca
    sobe até o processo com janelas. Erra para páginas com "meet" no título — daí
    estar sozinha numa função, para que a origem de um falso positivo seja óbvia.
    """
    if not pid:
        return False
    try:
        import psutil

        alvos = {pid}
        try:
            processo = psutil.Process(pid)
            alvos.update(p.pid for p in processo.parents())
            alvos.update(c.pid for c in processo.children(recursive=True))
        except Exception:
            pass
        return any(_MARCA_MEET.search(titulo) for titulo in _titulos_das_janelas(alvos))
    except Exception as erro:
        log.debug("verificação de título de janela falhou: %s", erro)
        return False


def _titulos_das_janelas(pids: set[int]) -> list[str]:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    titulos: list[str] = []

    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def _callback(hwnd, _lparam):  # noqa: ANN001
        dono = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(dono))
        if dono.value not in pids:
            return True
        tamanho = user32.GetWindowTextLengthW(hwnd)
        if tamanho <= 0:
            return True
        buffer = ctypes.create_unicode_buffer(tamanho + 1)
        user32.GetWindowTextW(hwnd, buffer, tamanho + 1)
        titulos.append(buffer.value)
        return True

    user32.EnumWindows(WNDENUMPROC(_callback), 0)
    return titulos
