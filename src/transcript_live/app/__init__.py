"""O residente: supervisor do aplicativo, retrato de apresentação e periféricos dele.

**Este pacote roda no processo núcleo.** Ele pode tocar em sessão, captura e disco — é
onde vive a única autoridade sobre o estado (FR-114).

A fronteira com `ui/window/` é a fronteira entre os dois processos: aquele pacote roda no
filho e **não importa** `capture/`, `transcribe/`, `archive/` nem `session.py`. Os módulos
daqui que atravessam o canal — `presentation`, `prefs`, `commands` — precisam continuar
importáveis pelo filho, porque o `pickle` os importa lá para reconstruir o retrato. Por
isso eles não importam nada do domínio: quebrar essa regra arrastaria `session.py` para
dentro do processo da janela pela porta de trás (research.md § J-02, contracts/window-ipc.md).

Nada aqui é importado na hora do import do pacote: o log tem de subir antes de qualquer
módulo do projeto (FR-056), e quem faz isso é `__main__.py`.
"""
