"""Retenção: compressão em Opus e expiração do áudio (T079–T081).

Um módulo só, `cleanup.py`, porque as duas operações compartilham a mesma regra de
proteção: sessão em `gravando`, `transcrevendo` ou `falhou` tem o áudio intocável
(invariante 3 de data-model.md, FR-055). A transcrição local nunca é apagada — é o áudio
que cresce sem limite (FR-047).
"""
