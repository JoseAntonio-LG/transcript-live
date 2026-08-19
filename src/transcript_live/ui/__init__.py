"""Interface residente: ícone de bandeja, atalhos globais e notificações.

Regra que atravessa o pacote: callbacks de menu e de atalho **apenas enfileiram e
retornam**. Eles rodam na bomba de mensagens de `pystray` e da thread que
registrou o atalho; trabalho síncrono ali congela o menu (D-15, D-17).
"""
