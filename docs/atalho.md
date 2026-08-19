# Atalho de partida — um clique abre o painel

**Um clique no atalho não grava.** Ele abre o painel em repouso, com os medidores das duas
trilhas já se mexendo, e gravar passa a exigir uma ação explícita na janela. A troca é
deliberada: um clique a mais em troca de conferir o microfone **antes** da reunião, em vez de
descobrir na transcrição, depois, que ele estava mudo.

O ícone da área de notificação acompanha o painel, e é de lá que a janela é reaberta depois de
fechada.

## Criar o atalho — um comando

Na raiz do projeto, com o ambiente virtual criado:

```powershell
.\.venv\Scripts\python.exe run.py atalho
```

Saída:

```text
Atalho criado: <sua área de trabalho>\Transcript.Live.lnk
  destino:    <raiz do projeto>\.venv\Scripts\pythonw.exe
  argumentos: "<raiz do projeto>\run.py" janela
  pasta:      <raiz do projeto>
  janela:     Normal
```

Confira com o diagnóstico, que verifica o atalho no **passo 10**:

```powershell
.\.venv\Scripts\python.exe run.py verificar
```

```text
[ ok ] 10. Atalho da área de trabalho
       Transcript.Live.lnk aponta para o pythonw.exe deste ambiente
```

Antes de o atalho existir, o passo 10 sai como `[avis]` — **ausência é aviso, não falha**: o
programa funciona sem atalho nenhum.

O comando **sobrescreve** um atalho existente. É assim que se conserta um atalho quebrado
depois de mover o projeto de lugar: rode `atalho` de novo e ele reaponta.

E ele **só roda quando você pede**. Não há criação automática na primeira execução nem em
instalação — não existe instalador neste projeto, e criar atalho sem pedido não é iniciativa
que o programa toma.

## O que o comando faz, e por que cada detalhe

| Propriedade | Valor | Por quê |
|---|---|---|
| Destino | `pythonw.exe` do `.venv` do projeto | `pythonw`, não `python`: é a diferença entre nenhuma janela e um console preto aberto durante a reunião inteira |
| Argumentos | `"<raiz>\run.py" janela` | **`run.py`, não `-m transcript_live`.** Aquele arquivo existe para o caso do `pythonw.exe`, onde não há stderr: ele embrulha o despacho inteiro e grava até uma falha de import em `data/logs/crash.log`. Apontar direto para o módulo perderia essa rede de segurança justamente no clique que você dá quando algo está errado |
| Iniciar em | a raiz do projeto | Não é decorativo: `run.py` resolve `data/` e `config/` a partir dela, e um diretório de trabalho diferente muda onde o log é escrito |
| Executar | **Normal** | Minimizada significaria abrir sem nada à vista **e sem monitoramento de repouso** — o oposto do que o painel existe para fazer |
| Pasta | `SHGetFolderPathW(CSIDL_DESKTOPDIRECTORY)` | Nunca `~/Desktop` montado à mão: em Windows em português, e com a pasta redirecionada para OneDrive ou para um perfil de domínio, o caminho literal não é esse |

Se quiser, fixe o atalho na barra de tarefas (botão direito → **Fixar na barra de tarefas**) e
atribua uma tecla de atalho nas propriedades dele. Aí abrir o painel fica sem mouse também.

## Criar à mão, se preferir

O comando `atalho` faz exatamente isto:

1. Botão direito na área de trabalho → **Novo** → **Atalho**.
2. Em "Digite o local do item", o caminho completo do `pythonw.exe` do `.venv`, seguido do
   caminho completo de `run.py` entre aspas e do argumento `janela`:

   ```text
   <raiz>\.venv\Scripts\pythonw.exe "<raiz>\run.py" janela
   ```

3. Nome: `Transcript.Live`.
4. Botão direito no atalho → **Propriedades**:
   - **Executar**: `Normal`
   - **Iniciar em**: a raiz do projeto
   - **Tecla de atalho** (opcional)

## Conferir que funcionou

Duplo clique no atalho e confira, nesta ordem:

1. **Nenhuma janela de console apareceu.**
2. O painel abriu em poucos segundos, dizendo **"Nada sendo gravado"**, e os dois medidores
   já se mexem: fale uma frase e veja o do microfone reagir; toque qualquer som e veja o do
   sistema reagir. **Nenhum arquivo foi criado** — confira que `data/sessions/` não ganhou
   diretório nenhum.
3. O ícone apareceu na área de notificação. Passe o mouse: o texto de apoio diz
   `EM REPOUSO | mic -42.1 dBFS | sist —`.
4. Acione o atalho **de novo**: a janela existente vem para a frente e **não** sobe uma
   segunda instância.

Se o painel **não** abrir, o diagnóstico está em dois arquivos:
`data/logs/transcript-live.log` (o processo principal) e
`data/logs/transcript-live-janela.log` (o processo da janela). Sob `pythonw.exe` não existe
console, e esses arquivos são a única forma de saber o que houve — é por isso que o log sobe
antes de qualquer outra coisa em **cada** processo.

## Gravar pelo terminal

O caminho de terminal continua existindo:

```powershell
.\.venv\Scripts\python.exe run.py gravar
```

Ele sobe o residente **e já inicia a gravação**. Não é caminho privilegiado: enfileira
exatamente o mesmo comando que o botão da janela.

## Por que não Tarefa Agendada

O Agendador de Tarefas do Windows é a solução aparentemente óbvia e é a errada aqui: uma
tarefa configurada para rodar sem usuário logado executa na **sessão 0**, que não tem área de
trabalho interativa. Sem ela **não existe área de notificação** nem janela visível, e o
processo sobe, grava, e você não tem nenhum controle à vista.

Um `.lnk` roda na sessão interativa do usuário, que é onde o ícone e a janela existem.

## Teste do log — faça uma vez

Vale provar que o caminho de diagnóstico funciona **antes** de precisar dele:

1. Introduza um erro proposital em `config/settings.toml` — por exemplo
   `limite_duracao_horas = "três"`.
2. Clique no atalho.
3. Abra `data/logs/transcript-live.log`. O erro está lá, nomeando a chave.
4. Desfaça a alteração.

## Teste de resiliência do ícone

Mate e reinicie o `explorer.exe`:

```powershell
Stop-Process -Name explorer -Force
# o Windows reinicia o explorer sozinho; se não, rode: explorer.exe
```

O ícone deve **reaparecer** — o `pystray` trata `WM_TASKBARCREATED`. Se não reaparecer, a
gravação continua (o áudio não depende do ícone) e o controle passa a depender da janela e
dos atalhos globais.

## Encerrar

Há quatro vias, e **todas** exigem duas ações deliberadas dentro de seis segundos quando há
gravação em curso:

| Via | Como |
|---|---|
| Janela | Botão **Encerrar reunião**. O primeiro acionamento transforma o próprio botão em `Confirmar encerramento (6 s)`, com contagem à vista, e volta sozinho ao normal se a confirmação não vier. Sem caixa de diálogo, que roubaria o foco da chamada |
| Atalho global | `Ctrl+Alt+Shift+Z`, duas vezes |
| Ícone | Botão direito → **Encerrar**, duas vezes |
| Encerrar o aplicativo | Botão direito no ícone → **Encerrar aplicativo**. Sem gravação, encerra direto. Com gravação em curso, o rótulo vira `Confirmar: encerrar o aplicativo e a gravação` |

Pausar (`Ctrl+Alt+Shift+X`, ou o botão **Pausar** na janela) **não** pede confirmação, de
propósito: um pausar acidental não custa nada, um encerrar acidental perde a reunião.

**Fechar a janela pelo X não encerra nada.** Ela apenas se esconde: a gravação continua, o
ícone segue indicando o estado, e o painel volta pelo item **Abrir painel** do menu do ícone.

Encerrar o aplicativo com uma transcrição em andamento **desiste do passe definitivo**, e
nada é perdido: a sessão fica retomável em disco e volta como sessão interrompida na próxima
abertura, com um botão que a leva a transcrição.

## Quando o atalho global não registra

Não existe API do Windows para descobrir quem detém uma combinação de teclas — o único sinal
é o `RegisterHotKey` devolver falso. Quando isso acontece, o texto de apoio do ícone passa a
mostrar `ATALHO INDISPONÍVEL — use o menu`, a janela mostra o mesmo aviso no rodapé, e
**tudo continua funcionando pela janela e pelo ícone**.

Para trocar a combinação, edite `atalho_pausar` e `atalho_encerrar` em
`config/settings.toml`. Combinações reservadas pelo sistema (`Win+L`, por exemplo) nunca
registram. Duas famílias a evitar, por experiência: a fileira `F1`–`F12`, que utilitários de
fabricante costumam reservar para mídia, e `Ctrl+Alt` sozinha, que colide com o `AltGr` em
teclados ABNT2 e latino-americanos.
