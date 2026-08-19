"""Preferências de exibição da janela — `data/window.json` (T007, FR-109, J-10).

**A única entidade nova persistida por esta feature.** Fica fora de
`config/settings.toml` de propósito: aquele arquivo é editado à mão pelo usuário e tem
ciclo de vida de configuração, enquanto posição de janela muda a cada vez que ela é
arrastada. Misturar os dois faria a janela reescrever um arquivo que ela não deve tocar
(J-10).

Dois invariantes de data-model.md valem aqui, e os dois existem pela mesma razão — perder
a posição de uma janela não pode impedir ninguém de gravar:

- **Invariante E — a janela acaba sempre visível.** Posição salva que não intersecta
  monitor nenhum é descartada sem erro e substituída pelo padrão.
- **Invariante F — preferência ilegível não impede gravar.** Arquivo corrompido, ausente
  ou com tipos errados = padrões, registrado em log, **nunca** exceção.

**Quem escreve é o processo núcleo**; a janela nunca escreve em disco. A escrita é atômica
(`.tmp` + `os.replace` + `fsync`), o mesmo padrão de `session.json`.

Este módulo atravessa o canal — o `pickle` o importa no processo da janela para
reconstruir o objeto —, então ele não importa nada de `capture/`, `transcribe/`,
`archive/` nem `session.py`. A validação de posição é **pura**: recebe a lista de
monitores em vez de enumerá-los, o que a torna testável sem Win32 e utilizável dos dois
lados da fronteira (a enumeração real vive em `ui/window/win32.py`).
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Iterable, Sequence

from ..logging_setup import DATA_DIR, get_logger

log = get_logger("app.prefs")

WINDOW_JSON = DATA_DIR / "window.json"

#: Tamanho mínimo legível a 96 DPI. Recalculado pela escala vigente na abertura
#: (`ui/window/win32.py`), porque num monitor a 150% um tamanho fixo em pixels corta
#: controle (J-09).
#: Medido na tela: com 300 px de altura o desfecho de duas linhas ("Transcrição pronta" mais
#: "Notion não configurado…") era comprimido pela fileira de botões e a última linha ficava
#: cortada. 360 px acomoda o estado mais alto — o resultado com arquivamento — sem folga
#: gratuita nos outros.
DEFAULT_WIDTH = 340
DEFAULT_HEIGHT = 360
MIN_WIDTH = 300
MIN_HEIGHT = 300

#: Folga entre a janela e a borda da área útil, no canto inferior direito.
DEFAULT_MARGIN = 24

#: Um retângulo `(esquerda, topo, direita, base)` em coordenadas virtuais da área de
#: trabalho. Coordenadas negativas são normais: nesta máquina o monitor secundário vive em
#: `(-1920, 0, 0, 1020)` (J-09).
Rect = tuple[int, int, int, int]


def rect_intersects(a: Rect, b: Rect) -> bool:
    """Os dois retângulos têm área em comum? Bordas que só se tocam não contam.

    É a mesma pergunta que `MonitorFromRect(MONITOR_DEFAULTTONULL)` responde no Windows, e
    a resposta precisa coincidir com ela: J-09 mediu `0` para uma posição fora da área e um
    identificador de monitor para uma dentro. Aqui a conta é pura, para que o invariante E
    possa ser testado sem placa de vídeo nenhuma.
    """
    esquerda = max(a[0], b[0])
    topo = max(a[1], b[1])
    direita = min(a[2], b[2])
    base = min(a[3], b[3])
    return esquerda < direita and topo < base


def rect_is_visible(rect: Rect, monitors: Iterable[Rect]) -> bool:
    """A janela nesta posição aparece em algum monitor da configuração vigente?"""
    return any(rect_intersects(rect, monitor) for monitor in monitors)


def default_position(rect_work: Rect, width: int, height: int, margin: int = DEFAULT_MARGIN) -> tuple[int, int]:
    """Canto inferior direito da **área útil** — que já exclui a barra de tarefas (J-09).

    Nunca devolve posição fora do próprio monitor: numa tela menor que a janela, o canto
    superior esquerdo da área útil é o melhor que existe, e cortar em baixo é preferível a
    abrir invisível.
    """
    esquerda, topo, direita, base = rect_work
    x = max(esquerda, direita - width - margin)
    y = max(topo, base - height - margin)
    return int(x), int(y)


@dataclass
class WindowPrefs:
    """Posição, tamanho e fixação. `x`/`y` nulos significam "use o padrão"."""

    x: int | None = None
    y: int | None = None
    width: int = DEFAULT_WIDTH
    height: int = DEFAULT_HEIGHT
    #: FR-107: por cima das demais é o **padrão**, com controle na janela para desligar.
    always_on_top: bool = True

    # --- leitura e escrita ---------------------------------------------------

    @classmethod
    def load(cls, path: Path | None = None) -> WindowPrefs:
        """Lê o arquivo. **Nunca levanta** — invariante F.

        Cada campo é validado sozinho: um `width` com texto no lugar do número não custa a
        posição salva, e um arquivo ilegível inteiro não custa a gravação.
        """
        destino = path or WINDOW_JSON
        try:
            dados = json.loads(destino.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return cls()
        except (OSError, ValueError) as erro:
            log.warning(
                "%s ilegível (%s) — usando as preferências padrão da janela (invariante F)",
                destino,
                erro,
            )
            return cls()

        if not isinstance(dados, dict):
            log.warning("%s não contém um objeto JSON — usando os padrões", destino)
            return cls()

        padrao = cls()
        return cls(
            x=_inteiro_ou_nulo(dados.get("x")),
            y=_inteiro_ou_nulo(dados.get("y")),
            width=max(MIN_WIDTH, _inteiro(dados.get("width"), padrao.width)),
            height=max(MIN_HEIGHT, _inteiro(dados.get("height"), padrao.height)),
            always_on_top=_booleano(dados.get("always_on_top"), padrao.always_on_top),
        )

    def to_json(self) -> dict[str, Any]:
        return {
            "x": self.x,
            "y": self.y,
            "width": int(self.width),
            "height": int(self.height),
            "always_on_top": bool(self.always_on_top),
        }

    def save(self, path: Path | None = None) -> bool:
        """Escreve de forma atômica. Devolve se conseguiu — **nunca levanta**.

        `.tmp` no mesmo diretório (`os.replace` só é atômico dentro do mesmo volume) e
        `fsync` antes de renomear, como `session.json`. Falhar aqui é perder a posição da
        janela, não uma reunião: o erro vai para o log e a execução segue.
        """
        destino = path or WINDOW_JSON
        payload = json.dumps(self.to_json(), ensure_ascii=False, indent=2)
        try:
            destino.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(dir=destino.parent, prefix=".window-", suffix=".tmp")
            tmp = Path(tmp_name)
            try:
                with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                    handle.write(payload)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(tmp, destino)
            except BaseException:
                tmp.unlink(missing_ok=True)
                raise
        except OSError as erro:
            log.warning("não foi possível gravar %s: %s", destino, erro)
            return False
        return True

    # --- geometria -----------------------------------------------------------

    @property
    def rect(self) -> Rect | None:
        """`(esquerda, topo, direita, base)` da posição salva, ou nulo se não há uma."""
        if self.x is None or self.y is None:
            return None
        return (self.x, self.y, self.x + int(self.width), self.y + int(self.height))

    def with_validated_position(
        self,
        monitors: Sequence[Rect],
        *,
        work_area: Rect | None = None,
    ) -> WindowPrefs:
        """Invariante E: devolve preferências cuja posição **aparece** em algum monitor.

        Posição ausente ou fora de toda a configuração de telas é substituída pelo canto
        inferior direito de `work_area` (a área útil do monitor primário). Sem monitor
        nenhum enumerado — o que só acontece se a enumeração falhar — a posição salva é
        mantida: descartar às cegas moveria uma janela que estava perfeitamente bem.
        """
        if not monitors:
            log.warning("nenhum monitor enumerado — mantendo a posição salva sem validar")
            return replace(self)

        atual = self.rect
        if atual is not None and rect_is_visible(atual, monitors):
            return replace(self)

        area = work_area or monitors[0]
        x, y = default_position(area, int(self.width), int(self.height))
        if atual is not None:
            log.info(
                "posição salva (%d, %d) não intersecta monitor nenhum — descartada em favor "
                "de (%d, %d) (FR-109, invariante E)",
                self.x,
                self.y,
                x,
                y,
            )
        return replace(self, x=x, y=y)


# --- leitura tolerante de campo ------------------------------------------------


def _inteiro_ou_nulo(valor: Any) -> int | None:
    if valor is None:
        return None
    try:
        return int(valor)
    except (TypeError, ValueError):
        log.warning("valor de posição inválido em window.json: %r — ignorado", valor)
        return None


def _inteiro(valor: Any, padrao: int) -> int:
    try:
        return int(valor)
    except (TypeError, ValueError):
        return padrao


def _booleano(valor: Any, padrao: bool) -> bool:
    if isinstance(valor, bool):
        return valor
    return padrao
