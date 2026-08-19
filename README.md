# Transcript.Live

Gravador e transcritor de reuniões para Windows. Captura **duas trilhas de áudio
separadas** — o seu microfone e o áudio do sistema —, transcreve **localmente** com
`faster-whisper` e, opcionalmente, arquiva o resultado no Notion.

**Local-first, sem custo por minuto.** A captura e a transcrição rodam inteiramente na sua
máquina; nenhum áudio sai dela. O único destino de rede é `api.notion.com`, e só se você
configurar o arquivamento. Nenhum serviço cobrado por minuto é chamado em nenhuma etapa.

**Por que duas trilhas separadas**: é o que permite dizer quem falou o quê sem depender de
diarização. O microfone é `Eu`, o loopback do sistema é `Outros` — atribuição derivada da
**origem do áudio**, nunca inferida do conteúdo. Isso pressupõe **fone de ouvido**: sem ele
as duas trilhas se contaminam e a atribuição perde sentido.

**A porta de entrada é um painel de desktop.** Uma janela pequena, por cima das demais por
padrão, que mostra o que está sendo capturado **enquanto** está sendo capturado: estado,
tempo gravado e o nível de cada trilha, com destaque imediato para uma trilha que emudeceu.
Ela existe porque os dois sinais que mais importam durante a reunião — "o microfone está
mudo" e "o áudio do sistema está mudo" — já eram calculados quatro vezes por segundo e
ficavam invisíveis. Um ícone na área de notificação acompanha o painel e é de onde ele é
reaberto depois de fechado.

```text
┌──────────────────────────────────┐
│ GRAVANDO               ☑ Por cima│
│ 00:12:34                         │
│ Mic e áudio do sistema com sinal │
│                                  │
│ Você (microfone)       -21,4 dBFS│
│ ████████████░░░░░░░░░░░░░░░░░░░░ │
│ Participantes (sistema) SEM SINAL│
│ ░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░ │
│                                  │
│ [ Encerrar reunião ]  [ Pausar ] │
│ [    Abrir pasta da sessão     ] │
│ ⚠ O áudio do sistema está sem    │
│   sinal — verifique agora        │
└──────────────────────────────────┘
```

---

## Requisitos

| Item | Necessário |
|---|---|
| Sistema | **Windows 10 ou 11**. O projeto usa WASAPI, atalhos globais do Win32 e a área de notificação — não é portável para Linux ou macOS como está |
| Python | **3.13** (testado em 3.13.5). Toda a árvore de dependências resolve em wheels binários, sem compilador |
| Áudio | Um microfone e um dispositivo de saída padrão. O áudio dos participantes é capturado por **loopback** do sistema, então funciona com fone de ouvido |
| GPU | **Opcional, mas recomendada.** NVIDIA com driver recente e ~4 GB de VRAM. Sem GPU a transcrição roda em CPU, bem mais devagar |
| Espaço | ~2,5 GB para os modelos, mais o áudio das reuniões (~10 MB por hora por trilha depois da compressão) |
| Notion | **Opcional.** Sem ele, gravar e transcrever funcionam igual; só o arquivamento é desligado |

---

## Instalação

Clone o repositório e crie o ambiente virtual **dentro** dele:

```powershell
git clone <url-do-repositorio> transcript-live
cd transcript-live

py -3.13 -m venv .venv
.\.venv\Scripts\Activate.ps1

pip install -r requirements.txt
pip install --no-deps nvidia-cublas-cu12
```

O `--no-deps` no cuBLAS é deliberado: sem ele o pip arrasta ~186 MB de `nvrtc` que não é
usado. Só as duas DLLs do cuBLAS importam, e **ambas** são necessárias —
`cublas64_12.dll` e `cublasLt64_12.dll`. Se você não tem GPU NVIDIA, pule esta linha.

> **O pacote não é instalado no ambiente virtual, de propósito.** O layout é `src/` sem
> instalação editável, então não há nada a reinstalar depois de editar um arquivo.
> Consequência prática: use `run.py` como ponto de entrada, ou ponha `src` no
> `PYTHONPATH`. As duas formas funcionam igual:
>
> ```powershell
> .\.venv\Scripts\python.exe run.py verificar
> $env:PYTHONPATH = "src"; .\.venv\Scripts\python.exe -m transcript_live verificar
> ```

### Modelos

Baixe os dois **antes** da primeira reunião. O download não acontece no meio de uma
chamada, por decisão de projeto.

```powershell
.\.venv\Scripts\python.exe -c "from faster_whisper import WhisperModel; WhisperModel('mobiuslabsgmbh/faster-whisper-large-v3-turbo', device='cpu')"
.\.venv\Scripts\python.exe -c "from faster_whisper import WhisperModel; WhisperModel('Systran/faster-whisper-small', device='cpu')"
```

**Atenção ao identificador**: o turbo vem de `mobiuslabsgmbh/`, **não** de `Systran/`.
Errar a string baixa 1,5 GB do repositório errado.

O `small` é o degrau intermediário da escada de degradação de VRAM. Não apague: se a placa
apertar no meio de uma reunião, é para ele que o sistema cai, e baixá-lo naquele instante
seria o pior momento possível.

### Configuração

```powershell
Copy-Item config\settings.example.toml config\settings.toml
```

Todos os valores têm padrão e uma chave ausente assume o padrão — o arquivo só precisa
existir. As chaves do Notion são as únicas obrigatórias, e apenas para arquivar.

**`config/settings.toml` está no `.gitignore` e precisa continuar lá**: ele guarda o token
do Notion. O arquivo versionado é o `.example`.

### O atalho da área de trabalho

Um comando, e é o caminho de uso normal:

```powershell
.\.venv\Scripts\python.exe run.py atalho
```

Ele cria um `.lnk` na sua área de trabalho apontando para o `pythonw.exe` deste ambiente
(sem janela de console) e para `run.py`, com o diretório de trabalho na raiz do projeto. O
comando **sobrescreve** um atalho existente — é assim que se conserta o atalho depois de
mover o projeto de lugar. Detalhes e o passo a passo manual em
[docs/atalho.md](docs/atalho.md).

---

## Configurar o Notion (opcional)

Três passos, uma vez. Se você não vai arquivar, pule.

1. **Criar a integração** em [notion.so/my-integrations](https://www.notion.so/my-integrations),
   com as três capabilities: **Read content**, **Insert content**, **Update content**.
   Copie o token (`ntn_…`) para `notion_token` em `config/settings.toml`.

2. **Escolher a página que vai hospedar a base**, numa área de **acesso exclusivo seu** —
   workspace pessoal ou página privada num workspace corporativo. O que importa é que
   ninguém mais leia nem escreva ali; não é o tipo da conta. Copie o id da página para
   `notion_parent_page_id`.

3. **Abrir essa página → menu `···` → Add connections → selecionar a integração.**

**O passo 3 é o que mais se esquece.** Sem ele a API responde **404**, não 403 — o Notion
não vaza a existência de um recurso que o token não alcança, então "não compartilhada" e
"não existe" chegam idênticas. O comando `verificar` diz isso com essas palavras.

A base `Reuniões` é criada sozinha na primeira vez que uma reunião é arquivada, e o
`notion_data_source_id` resultante é gravado na configuração para as execuções seguintes.
Deixe essa chave vazia.

---

## Conferir a instalação

```powershell
.\.venv\Scripts\python.exe run.py verificar
```

Dez passos, cada um isolando **uma** causa: configuração e local de `data/`, token,
página-mãe, capabilities, dispositivos de áudio, VRAM, **transcrever 2 s de áudio de
verdade**, dois sobre escolha de degrau, e o décimo sobre o atalho da área de trabalho.

O passo 7 é o que prova a instalação. Um smoke test de "GPU detectada" **não prova nada**:
`import ctranslate2` e `get_cuda_device_count()` funcionam **sem** o cuBLAS, e o erro só
aparece na primeira inferência.

`AVISO` não é falha e não muda o código de saída. VRAM abaixo da reserva, por exemplo, é
exatamente o caso para o qual a escada de degradação existe; e a ausência do atalho no
passo 10 também não é falha — o programa funciona sem atalho nenhum.

O diagnóstico também roda **pela janela**, sem terminal: botão **Diagnóstico** no painel em
repouso. Ele fica indisponível durante uma gravação, e por um motivo concreto: o passo 7
carrega o modelo e ocuparia a placa de vídeo no meio da reunião.

---

## Uso diário

1. **Clique no atalho.** O painel abre em **repouso**: nada está sendo gravado, nenhum
   arquivo foi criado, e os dois medidores já se mexem. Fale uma frase e veja o do
   microfone reagir; toque qualquer som e veja o do sistema reagir. É a conferência de dois
   segundos que, sem o painel, só aconteceria depois da reunião, na transcrição.
2. **Clique em `Iniciar gravação`.** A sessão nasce e o painel passa a mostrar estado, tempo
   gravado e o nível de cada trilha. Uma trilha que emudecer no meio da reunião aparece
   destacada em segundos, nomeada, e as duas podem aparecer ao mesmo tempo.
3. **Pausar e retomar**: botão `Pausar` na janela ou `Ctrl+Alt+Shift+X`. Executa direto; o
   aviso confirma depois.
4. **Encerrar**: botão `Encerrar reunião` ou `Ctrl+Alt+Shift+Z` — **duas vezes**. O primeiro
   acionamento transforma o próprio botão em `Confirmar encerramento (6 s)`, com a contagem
   à vista, e volta sozinho ao normal se a confirmação não vier. Sem caixa de diálogo, que
   roubaria o foco da chamada.

**Um clique no atalho não grava.** Ele abre o painel; gravar exige a ação explícita. A troca
é deliberada: um clique a mais em troca de conferir o áudio **antes**. Para o caminho de
terminal, `run.py gravar` sobe o residente e já inicia a gravação.

**Fechar a janela pelo X não encerra nada** — ela só se esconde. A gravação continua, o
ícone segue indicando o estado, e o painel volta pelo item **Abrir painel** do menu do
ícone.

Depois de encerrar, sem mais nenhuma ação sua: a janela mostra o progresso da transcrição
**em relação ao total**, depois o desfecho — quantas palavras, se o arquivamento deu certo,
e um botão que abre a transcrição. Dali, `Concluir` devolve a janela ao repouso, pronta para
a reunião seguinte, sem reiniciar nada. A transcrição definitiva fica em
`data/sessions/<id>/transcript.md`.

Com a transcrição progressiva ligada (padrão), uma **versão provisória** aparece durante a
reunião, marcada no cabeçalho com `⚠️ PROVISÓRIA`. Ela é substituída pela definitiva no
mesmo arquivo. A marca sumindo é o sinal de que o texto não muda mais.

---

## Comandos

| Comando | O que faz |
|---|---|
| *(sem argumento)* | **Abre o painel em repouso**, sem gravar nada. É o que o atalho executa |
| `janela` | Idem, explícito |
| `gravar` | Sobe o residente **e já inicia a gravação** |
| `atalho` | Cria o atalho da área de trabalho apontando para o painel |
| `verificar` | Diagnóstico dos dez passos |
| `retranscrever <session_id>` | Nova tentativa a partir do áudio já gravado, sem regravar |
| `retranscrever <id> --saida <arquivo.md>` | Transcreve para outro arquivo, **sem alterar nada** da sessão |
| `retranscrever <id> --sem-vocabulario` | Ignora glossário e correções, sem editar os arquivos deles |
| `arquivar <session_id>` | Nova tentativa de envio ao Notion, sem retranscrever |
| `colher [<session_id>] [--dry-run]` | Aplica ao vocabulário os candidatos aprovados na página do Notion |
| `limpar` | Aplica a política de retenção agora: comprime e expira o áudio |
| `sessoes` | Lista as sessões em disco com estado e duração |

Todos por `run.py <comando>` (ou `python -m transcript_live <comando>` com `src` no
`PYTHONPATH`).

Códigos de saída: `0` sucesso, `1` configuração, `2` nenhum dispositivo de áudio,
`3` Notion inacessível, `4` gravação já em andamento, `5` falha de transcrição.

Duas notas sobre o código `2`: `gravar` sem dispositivo utilizável sai com ele, mas
`janela` **não** — ali a falta de dispositivo não é erro: a janela abre, explica o problema
e sai com `0` quando fechada. E acionar o atalho com o aplicativo já de pé traz a janela
existente para a frente e sai com `0`, sem subir uma segunda instância.

---

## Onde ficam os arquivos

```text
config/
├── settings.toml            # sua configuração — NO .gitignore, guarda o token
├── settings.example.toml    # o modelo versionado
├── glossario.txt            # termos para o reconhecimento, um por linha
├── correcoes.txt            # errada => correta, um par por linha
└── vocabulario-estado.toml  # frequência, procedência e recusas
data/                        # NO .gitignore, inteiro
├── sessions/<id>/
│   ├── mic.wav  / mic.opus
│   ├── system.wav / system.opus
│   ├── session.json         # estado, offsets, pausas
│   └── transcript.md        # ← a fonte da verdade
├── window.json              # posição, tamanho e fixação do painel
└── logs/
    ├── transcript-live.log             # processo principal
    ├── transcript-live-janela.log      # processo da janela
    └── transcript-live-transcritor.log # processo de transcrição
```

**Três processos, três arquivos de log**, e não é redundância: dois
`RotatingFileHandler` no mesmo arquivo quebram a rotação no Windows, em silêncio. A janela
e o transcritor rodam em processos separados — o transcritor porque um estouro de VRAM não
pode matar o gravador, a janela porque o Tk quebra na finalização quando não é dono da
thread principal, e porque assim uma falha dela não pode interromper a captura.

**`window.json` é preferência de exibição, não configuração.** Fica fora de
`config/settings.toml` de propósito: aquele arquivo você edita à mão, e este muda a cada vez
que a janela é arrastada. Apagá-lo, corrompê-lo ou pôr uma posição fora da tela não impede
nada — a janela volta aos padrões, registra no log, e nunca levanta exceção.

`data/` fica **dentro do projeto e fora de qualquer pasta sincronizada com nuvem**. Áudio e
transcrição de reunião não devem sair da máquina, e o `verificar` **falha** se `data/` cair
dentro de OneDrive, Google Drive ou Dropbox.

**Os três arquivos de vocabulário são seus dados, não configuração do produto.** Ficam
juntos em `config/` porque é onde você vai procurá-los, e o sistema só **acrescenta** a
eles — nunca reescreve nem reordena o que você escreveu. Estão no `.gitignore` pela mesma
razão que `settings.toml`: conteúdo de reuniões suas não é código. O repositório versiona
apenas os modelos `.example`.

**`transcript.md` é a fonte da verdade.** O Notion é espelho: se divergirem, o arquivo
local vence.

### Retenção

Depois de uma transcrição bem-sucedida, os WAVs são comprimidos em Ogg/Opus a ~24 kbps
(≈10 MB por hora por trilha) e o áudio expira em 30 dias por padrão
(`retencao_audio_dias`). **A transcrição local sobrevive à expiração do áudio, sempre.**

A compressão só apaga o WAV **depois** de ler o Opus de volta e conferir a duração — sem
isso, um Opus corrompido apagaria a única cópia do áudio.

Áudio de sessão em `gravando`, `transcrevendo` ou `falhou` **não expira**,
independentemente da data: uma sessão em falha pode precisar de `retranscrever`, e isso
exige o áudio.

---

## Vocabulário

São **duas listas**, com propósitos diferentes, e a diferença importa.

| | `glossario.txt` | `correcoes.txt` |
|---|---|---|
| O que faz | orienta o **reconhecimento**: o modelo tende a grafar o termo direito | **substitui** o texto errado pelo certo na hora de escrever a transcrição |
| Formato | um termo por linha | `forma errada => forma correta` |
| Teto | **223 tokens ≈ 800 caracteres**, imposto pelo modelo | nenhum na prática (300+ entradas sem custo perceptível) |
| Quem entra | só termos com 2+ reuniões, promovidos sozinhos | **todo** termo que você aprovar |
| Efeito | probabilístico: ajuda, não garante | determinístico: casa exato ou não faz nada |

**O glossário tem orçamento, e estourá-lo é silencioso.** O modelo trunca em 223 tokens sem
avisar ninguém, e com a transcrição progressiva ligada esse orçamento é dividido com o
contexto entre pedaços — o teto operacional cai para ~500 caracteres. O carregador corta em
termo inteiro e registra no log o que descartou.

**Recomendado 30–60 termos no glossário.** Medido: enviesar tem custo — tempo +29%, texto
+16%, e um termo que já funcionava pode **regredir**. É por isso que a lista de correções
existe: ela é o caminho para as centenas de termos, sem disputar a vaga escassa.

### O fluxo: o vocabulário cresce com o uso

```text
1. reunião gravada e arquivada no Notion
2. um passo externo de análise (veja a seção seguinte) escreve, na página da reunião,
   a área "Glossário — candidatos":
       [ ] TERMO  ⟵  forma que a transcrição escreveu  ·  contexto, citado 6×
3. você revisa na página do Notion:
       marca o que vale · edita a grafia errada · deixa desmarcado o que não quer
4. run.py colher
       → aprovados vão para correcoes.txt
       → os com 2+ reuniões sobem para glossario.txt, sozinhos
       → recusados ficam registrados e não voltam a ser propostos
       → itens aplicados ganham ✅ na página
5. a próxima transcrição já sai corrigida — nenhuma ação sua
```

Só é proposto o termo que a transcrição **errou de fato** naquela reunião. Vocabulário que
já sai certo não é proposto: enviesar o que já funciona é o custo medido acima.

**A revisão acontece no Notion, na própria página da reunião.** As três ações — aprovar,
corrigir a grafia, recusar — são marcar a caixa, editar o texto, ou deixar como está. Não há
sintaxe a decorar.

`colher --dry-run` relata o que faria sem escrever nada.

### Homógrafos: quando a correção pede confirmação

Suponha que a transcrição escreva **"ciclo"** onde a fala era uma sigla técnica parecida.
Aprovar `ciclo => SIGLA` sem pensar transformaria toda ocorrência legítima da palavra
"ciclo" nessa sigla — em silêncio, num arquivo que você vai consultar meses depois.

Quando a forma errada é palavra de uso comum, a colheita **avisa** e a entrada fica no
arquivo **inerte**, sem efeito, até você confirmar em `config/vocabulario-estado.toml`:

```toml
[termos."SIGLA"]
homografo_confirmado = true
```

Termo que não é palavra comum não passa por isso — a barreira existe para o caso perigoso,
não para virar ritual.

### Desfazer

Os três arquivos são seus, e o sistema só acrescenta a eles.

| Quero | Faço |
|---|---|
| tirar uma correção | apago a linha em `correcoes.txt` |
| tirar um termo do reconhecimento | apago a linha em `glossario.txt` — não volta sozinho |
| desfazer uma recusa | apago a tabela do termo em `vocabulario-estado.toml` |
| liberar um homógrafo | `homografo_confirmado = true` |

---

## Resumo e candidatos: um contrato aberto

O produto **não gera resumo**. Ele grava, transcreve, arquiva e prepara o terreno — o
resumo é um passo externo e deliberado, por decisão de projeto: nenhuma chamada a API
cobrada por token roda no caminho padrão.

O que o arquivamento faz por você, na página da reunião:

```text
## Resumo IA                     ← cabeçalho recolhível, criado VAZIO;
                                   o id dele vai para a propriedade "Bloco do Resumo"
## Glossário — candidatos        ← área irmã, escrita pelo passo externo
    [ ] TERMO  ⟵  forma encontrada  ·  contexto
▸ Transcrição completa           ← a transcrição em blocos de ≤1.800 caracteres
```

Isso define um contrato que qualquer ferramenta com acesso ao Notion pode cumprir:

| Elemento | Contrato |
|---|---|
| Onde escrever o resumo | como **filhos** do bloco cujo id está na propriedade `Bloco do Resumo` da reunião. Substituir os filhos, nunca a página |
| Onde escrever os candidatos | numa área **irmã**, sob o cabeçalho `Glossário — candidatos`, em itens `to_do` |
| Formato de cada candidato | `termo ⟵ forma encontrada · contexto`. Os separadores `⟵` e `·` foram escolhidos porque não passam por escape no round-trip da API |
| O que nunca tocar | a transcrição e qualquer anotação sua. A área do resumo é delimitada exatamente para isso |
| Marca de aplicado | `colher` prefixa `✅` no item depois de gravar no vocabulário local — nessa ordem, para que uma queda no meio deixe o item por reprocessar em vez de perdê-lo |

A propriedade `Bloco do Resumo` existir desde o arquivamento é o que torna "substituir só o
resumo" uma operação determinística, em vez de uma busca pelo texto do rótulo — que
quebraria se você renomeasse o cabeçalho.

Uma reunião arquivada e nunca resumida legitimamente mostra a área vazia. O arquivamento não
resume, e não deve.

---

## Degrau de transcrição

A transcrição usa o melhor modelo que a placa comporta no momento, descendo uma **escada**
quando falta memória: `large-v3-turbo` na GPU → `small` na GPU → `turbo` na CPU → postergar.

**Durante a reunião, o passe ao vivo usa o degrau reduzido de propósito.** O degrau
principal ocupa ~2290 MiB, e numa placa de 4 GB com um navegador e um cliente de reunião
abertos a folga chega a ser de dezenas de MiB — perto de derrubar o vídeo da chamada. Com o
`small`, cerca de 1 GB volta para os outros programas, e o degrau principal fica reservado
ao passe definitivo, que roda depois de a chamada terminar.

**Por isso a versão provisória é mais tosca, e isso é esperado.** O cabeçalho dela traz
`⚠️ PROVISÓRIA` **e** `⚠️ DEGRAU REDUZIDO`, e ela é substituída no mesmo arquivo pela
definitiva. As duas marcas sumindo é o sinal de que o texto não muda mais.

**Quando o resultado final sai em degrau reduzido, você fica sabendo** — no cabeçalho da
transcrição e no aviso de conclusão, com o motivo em linguagem comum:

```text
- ⚠️ DEGRAU REDUZIDO — a placa tinha 2529 MiB de memória livre e o degrau principal
  exige 2600 MiB
```

### O que os passos 8 e 9 do `verificar` dizem

Eles respondem perguntas **diferentes**, e é por isso que são dois:

- **Passo 8 — a configuração permite?** Aritmética pura, sem carregar modelo: o total da
  placa menos o que o passe ao vivo retém, contra o que o degrau principal exige. Pega o
  caso que nenhuma medição instantânea pega — uma `reserva_vram_mib` que **nunca** vai
  permitir o melhor resultado, por mais livre que a máquina esteja.
- **Passo 9 — o que de fato aconteceu?** Em que degrau as sessões recentes saíram, lido de
  `session.json`. Funciona retroativamente, sobre reuniões gravadas antes da versão atual.

Um `ok` no 8 **não** encobre um `aviso` no 9: configuração correta com histórico degradado é
exatamente o padrão que passa desapercebido sem estes dois passos.

Degrau reduzido recorrente no passo 9 significa memória disputada em uso real. Fechar o
navegador ou o cliente de reunião antes da chamada é o que resolve; baixar
`reserva_vram_mib` troca qualidade por disponibilidade, e não é recomendado sem medir.

---

## Privacidade

- Captura e transcrição **100% locais**. Nenhum áudio sai da máquina.
- Único destino de rede: `api.notion.com`, e só se você configurar o arquivamento.
- **Zero telemetria.** Nenhuma captura de tela, em nenhum momento.
- O token do Notion nunca aparece em log, em aviso ou em payload — o carregador de
  configuração é o único ponto que o lê, e o filtro do log o redige se alguém o interpolar
  numa mensagem por descuido.
- O log **não** registra texto de transcrição.
- **A janela não exibe texto de transcrição em nenhum estado, nem o segredo do Notion.** A
  garantia é estrutural e não uma regra a lembrar: o retrato que atravessa o canal para o
  processo da janela **não tem campo** para nenhum dos dois. O processo da janela também não
  importa o módulo de arquivamento, não abre soquete e não escreve em disco.
- O painel fica por cima das demais janelas por padrão, o que significa que **ele aparece
  para os outros participantes quando você compartilha a tela inteira**. O controle
  `Por cima` existe exatamente para esse caso; e o painel não mostra conteúdo de reunião.
- `config/settings.toml`, `data/` e os três arquivos de vocabulário estão no `.gitignore`.
  Isso é requisito, não higiene.

---

## Solução de problemas

Sob `pythonw.exe` não existe console. **Os arquivos em `data/logs/` são a única fonte de
diagnóstico**, e é por isso que o log sobe antes de qualquer outra coisa em **cada**
processo. Para um problema de janela, olhe `transcript-live-janela.log`; para o resto,
`transcript-live.log`.

| Sintoma | Causa mais provável |
|---|---|
| Ícone não aparece na área de notificação | Erro antes de o ícone subir — veja `data/logs/transcript-live.log` |
| Painel não abre, mas o ícone aparece | Falha no processo da janela — veja `data/logs/transcript-live-janela.log`. A gravação segue funcionando pelo ícone e pelos atalhos |
| Painel abriu fora da tela ou cortado | Apague `data/window.json`. A posição salva é validada contra a configuração de telas na abertura; se ainda acontecer, o log da janela diz o que ela mediu |
| Clicar no atalho não faz nada | O aplicativo já está de pé e a janela existente foi trazida para a frente. Confira o ícone na área de notificação |
| Botão `Diagnóstico` indisponível | Só roda em repouso: o passo 7 carrega o modelo e ocuparia a placa durante a reunião |
| Botão `Iniciar gravação` indisponível | O diagnóstico está em andamento. A gravação começa quando ele terminar |
| Painel diz `SEM SINAL` numa trilha | É o aviso que o painel existe para dar: aquela trilha recebia som e parou. Verifique o dispositivo **agora**, ainda durante a reunião |
| Passo 10 do `verificar` acusa aviso | O atalho não existe ou aponta para outro ambiente. Rode `run.py atalho` — ausência de atalho não é falha |
| `404` ao arquivar | Falta `Add connections` na página-mãe. Não é a página que não existe |
| `403` ao arquivar | Capability faltando na integração, não compartilhamento |
| `401` ao arquivar | Token inválido — gere outro em notion.so/my-integrations |
| Falha só no passo 7 do `verificar` | cuBLAS fora do `PATH`, ou modelo não baixado |
| Texto de apoio diz `ATALHO INDISPONÍVEL` | Outro programa detém a combinação. Use a janela ou o menu do ícone, ou troque em `settings.toml` |
| Transcrição inteira como `Outros` | Microfone mudo. O cabeçalho traz `⚠️ ATRIBUIÇÃO SUSPEITA` |
| Vídeo da chamada travando | Pressão de VRAM — aumente `reserva_vram_mib` |
| Gravação não inicia, código 4 | Já existe uma sessão ativa. Encerre pela janela ou pelo ícone |
| `colher` diz "não interpretado" num item | O texto do item não casa `termo ⟵ forma encontrada`. Corrija na página e colha de novo — o item continua lá, e nada foi perdido |
| Uma correção aprovada não faz efeito | A forma errada é palavra de uso comum e espera confirmação. Ponha `homografo_confirmado = true` no termo em `config/vocabulario-estado.toml` |
| `colher` avisa de conflito nas correções | Duas linhas com a mesma forma errada e destinos diferentes. **Nenhuma das duas é aplicada** — apague a que não vale |
| `colher` diz "0 reunião processada" com candidatos na página | A reunião não está com `Glossário = Pendente`. Rode `colher <session_id>` para forçar aquela reunião |

Uma reunião interrompida por queda não é perdida: os WAVs têm cabeçalho válido em qualquer
instante e `session.json` é escrito atomicamente. Na próxima abertura o painel mostra a
sessão interrompida com um botão que a leva a transcrição, e `retranscrever <session_id>`
faz o mesmo pelo terminal.

---

## Arquitetura, em cinco linhas

```text
processo principal            processo da janela      processo do transcritor
├─ laço de controle a 4 Hz    └─ Tk na thread         └─ faster-whisper
├─ ícone (thread)                principal dele          (VRAM isolada)
├─ atalhos globais (thread)
└─ captura: 2 threads, 2 arquivos WAV que nunca são mesclados
```

Três processos, e cada separação tem uma razão de falha concreta: um estouro de VRAM no
transcritor não pode matar o gravador; o Tk quebra na finalização quando não é dono da
thread principal do processo; e uma janela que o usuário feche à força não pode interromper
a captura. O processo principal é a **única autoridade** sobre o estado — a janela é um
leitor, e todo controle dela enfileira exatamente o mesmo comando que o ícone e os atalhos
enfileiram.

### Convenções nos comentários do código

O código-fonte é densamente comentado, e os comentários citam identificadores de um
material de especificação que **não** faz parte deste repositório:

| Prefixo | O que é |
|---|---|
| `FR-nnn` | requisito funcional |
| `SC-nnn` | critério de sucesso, sempre mensurável |
| `D-nn`, `J-nn` | decisão técnica **medida**, não estimada |
| `R-nn`, `RJ-nn` | risco conhecido e sua mitigação |
| `T0nn` | tarefa de implementação |

Ler o comentário sozinho funciona: a referência é rastro de proveniência, não um ponteiro
necessário. Onde um número aparece — "9,68% de um núcleo", "257 ms por ciclo", "223 tokens"
— ele foi medido, não estimado, e o comentário diz em que condições.

---

## Limitações conhecidas

- **Windows apenas.** WASAPI, `RegisterHotKey`, área de notificação e `IShellLinkW` são
  Win32. Não há camada de abstração de plataforma.
- **Uma reunião por vez.** Não há gravação simultânea de duas sessões.
- **Fone de ouvido é pressuposto.** Sem ele o microfone captura o áudio dos participantes e
  a separação das trilhas — a razão de existir do projeto — perde sentido.
- **A atribuição é por origem, não por pessoa.** `Outros` é o áudio do sistema inteiro; o
  projeto não faz diarização e não distingue duas pessoas na mesma trilha.
- **Sem instalador.** O atalho da área de trabalho é criado por um comando do próprio
  aplicativo. Não há empacotamento, assinatura de executável nem distribuição.
- **Interface em português apenas**, sem tema e sem personalização visual.
- **Os testes automatizados não fazem parte deste repositório.**

---

## Licença

[MIT](LICENSE). Use, modifique e redistribua livremente, mantendo o aviso de copyright.
Sem garantia de qualquer natureza.
