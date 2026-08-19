"""Glossário assistido: o vocabulário da casa, sob controle do usuário.

Três artefatos em `config/`, todos legíveis e editáveis à mão, e uma fronteira clara: este
pacote fala com **arquivos locais** e com a **página do Notion**, nunca com o motor de
transcrição. Quem aplica as correções ao texto é `transcribe/merge.py`, no momento em que a
transcrição é produzida (FR-080b) — daqui sai apenas a lista do que corrigir.

| Módulo | Responsabilidade |
|---|---|
| `corrections.py` | ler `correcoes.txt` e aplicar as substituições ao texto |
| `glossary_writer.py` | acrescentar e promover termos em `glossario.txt`, sem tocar no que o usuário escreveu |
| `state.py` | ler e escrever `vocabulario-estado.toml`: frequência, procedência, recusas |
| `candidates.py` | ler o item da página e decidir se dois termos são o mesmo |
| `homographs.py` | as palavras comuns que exigem confirmação antes de virar correção |
| `harvest.py` | orquestrar a colheita e emitir o relatório |

**A colheita nunca roda sozinha** (FR-083d). Nada aqui é acionado por um passe de
transcrição, por um arquivamento ou por um temporizador: o vocabulário não muda sem o
usuário pedir.
"""
