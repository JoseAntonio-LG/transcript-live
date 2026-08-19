"""Transcript.Live — captura, transcrição e inteligência de reuniões.

Aplicação pessoal de desktop que grava reuniões online em **duas trilhas
independentes** (microfone e loopback do sistema), transcreve localmente e sem
custo por minuto e arquiva no Notion. A análise sobre a transcrição arquivada é um
passo externo e deliberado: nenhuma chamada a API cobrada por token roda no caminho
padrão (ver README, § Resumo e candidatos).

Nada aqui importa `logging_setup` na hora do import: sob `pythonw.exe` não existe
console, e a inicialização do log em arquivo é a primeira instrução do processo
(ver `__main__.py`, FR-056).
"""

__version__ = "0.1.0"
