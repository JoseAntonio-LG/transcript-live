"""A janela do painel — **roda no processo filho**, com o Tk na thread principal dele.

Tk numa thread secundária do núcleo funciona enquanto roda e quebra na finalização
(`Tcl_AsyncDelete: async handler deleted by the wrong thread`, código de saída 3,
reproduzido em research.md § J-02). O processo separado dá ao Tk a thread principal sem
tomá-la do `SessionController`, e transforma FR-126/SC-045 em propriedade estrutural: uma
falha da janela não pode interromper a captura porque não compartilham processo.

**Restrição de import, verificada por `tests/unit/test_window_isolation.py`**: nenhum
módulo deste pacote importa `capture/`, `transcribe/`, `archive/` nem `session.py`. É o
que torna verificável por leitura que a janela não é uma segunda autoridade sobre o estado
(FR-114) e que não existe caminho pelo qual transcrição ou segredo cheguem aqui (FR-128,
FR-129).

**A janela não decide nada.** Todo callback de widget envia um comando e retorna
(contracts/window-ipc.md, regra 1). Ela não toca em `SessionRecord`, não escreve em disco,
não abre dispositivo de áudio e não fala com o Notion.
"""
