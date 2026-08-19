"""Arquivamento no Notion (User Story 2 — T052–T065).

Quatro módulos, uma fronteira cada:

- `notion_client.py` — HTTP, versão de API fixada e a política de retentativa (D-18, D-21)
- `schema.py` — verificação de acesso e criação idempotente da base (FR-059, FR-060)
- `page_builder.py` — fatiamento em 1.800 caracteres e propriedades da página (D-21)
- `summary_region.py` — resumo antes da transcrição, e o `block_id` que ancora FR-039 (D-20)
- `archiver.py` — a sequência e o que fazer quando ela falha (FR-027, FR-029)

Nada aqui importa `capture/` nem `transcribe/`: o arquivamento lê a transcrição de disco,
que é a fonte da verdade (FR-022), e não participa de nenhum caminho de gravação.
"""
