"""Palavras comuns do português — a barreira que impede uma correção de destruir texto.

Existe por causa de um caso real desta máquina: a transcrição de 18/08 escreveu **"ciclo"**
no lugar de uma sigla como **"SICRO"**. Aprovar `ciclo => SICRO` sem pensar transformaria
toda ocorrência
legítima da palavra "ciclo" num nome de tabela de custos — silenciosamente, num arquivo que
o usuário vai consultar meses depois, e sem nada no texto sugerindo que houve substituição.

A fronteira de palavra de `corrections.py` evita o caso vizinho (substituir *dentro* de
outra palavra) mas **não** protege contra homógrafos: "ciclo" é uma palavra inteira. A única
defesa possível é perguntar, e é o que FR-080e manda fazer.

## Por que uma lista, e não um dicionário do sistema

Um dicionário completo do português marcaria também nomes próprios que existem como
substantivo comum e cuja correção é inofensiva na prática. A lista aqui é deliberadamente
**curta e frequente**: palavras que aparecem em conversa de reunião, onde uma substituição
indevida seria notada tarde. Termo ausente da lista **não** é bloqueado (contrato
§ Entradas que exigem confirmação) — a barreira erra para o lado de deixar passar, porque
um alerta em toda aprovação viraria ritual, e ritual é o que se despacha sem ler.

A comparação ignora acento e caixa, pela mesma regra de igualdade de termo de FR-074:
"Ciclo", "ciclo" e "cíclo" são a mesma palavra para efeito desta pergunta. Formas com
espaço nunca são palavra comum — "Sra. Cava" não corre esse risco.
"""

from __future__ import annotations

from .candidates import normalize_term

#: Palavras de uso corrente em português cuja substituição atingiria ocorrências
#: legítimas. Ordenadas por famílias para a lista continuar revisável a olho.
COMMON_WORDS: frozenset[str] = frozenset(
    normalize_term(palavra)
    for palavra in (
        # verbos e auxiliares de altíssima frequência
        "é", "são", "ser", "sendo", "sido", "foi", "for", "fora", "era", "eram",
        "está", "estão", "estar", "estava", "esteve", "tem", "têm", "ter", "tinha",
        "teve", "vai", "vão", "ir", "foi", "vem", "vêm", "vir", "veio", "faz",
        "fazer", "feito", "fez", "dar", "dá", "deu", "dado", "pode", "podem",
        "poder", "pôde", "quer", "querem", "querer", "sabe", "saber", "diz",
        "dizer", "disse", "dito", "ver", "vê", "viu", "visto", "põe", "pôr",
        "fica", "ficar", "ficou", "passa", "passar", "passou", "vamos", "temos",
        "conta", "contar", "contou", "olha", "olhar", "acha", "achar", "achou",
        "fala", "falar", "falou", "chama", "chamar", "leva", "levar", "traz",
        "trazer", "entra", "entrar", "sai", "sair", "chega", "chegar", "volta",
        "voltar", "corre", "correr", "cabe", "caber", "vale", "valer", "cai",
        "cair", "solta", "soltar", "monta", "montar", "roda", "rodar", "gera",
        "gerar", "usa", "usar", "mede", "medir", "abre", "abrir", "fecha",
        "fechar", "sobe", "subir", "desce", "descer", "junta", "juntar",
        # substantivos de reunião e de escritório
        "ano", "anos", "mês", "meses", "dia", "dias", "hora", "horas", "semana",
        "hoje", "ontem", "amanhã", "agora", "antes", "depois", "sempre", "nunca",
        "caso", "casos", "conta", "contas", "custo", "custos", "preço", "preços",
        "valor", "valores", "prazo", "prazos", "meta", "metas", "risco", "riscos",
        "ponto", "pontos", "parte", "partes", "lado", "lados", "fase", "fases",
        "etapa", "etapas", "passo", "passos", "base", "bases", "linha", "linhas",
        "meio", "meios", "modo", "modos", "forma", "formas", "tipo", "tipos",
        "nome", "nomes", "número", "números", "nível", "níveis", "grupo", "grupos",
        "time", "times", "área", "áreas", "campo", "campos", "área", "setor",
        "obra", "obras", "projeto", "projetos", "planta", "plantas", "peça",
        "peças", "serviço", "serviços", "produto", "produtos", "cliente",
        "clientes", "contrato", "contratos", "acordo", "acordos", "reunião",
        "reuniões", "pauta", "ata", "nota", "notas", "carta", "cartas", "conta",
        "página", "páginas", "arquivo", "arquivos", "pasta", "pastas", "dado",
        "dados", "texto", "textos", "termo", "termos", "lista", "listas",
        "tabela", "tabelas", "planilha", "planilhas", "coluna", "colunas",
        "chave", "chaves", "porta", "portas", "casa", "casas", "sala", "salas",
        "mesa", "mesas", "carro", "carros", "banco", "bancos", "caixa", "caixas",
        "cima", "baixo", "frente", "fundo", "fundos", "canto", "cantos",
        "ciclo", "ciclos", "faixa", "faixas", "medida", "medidas", "regra",
        "regras", "curso", "cursos", "turma", "turmas", "aula", "aulas",
        "prova", "provas", "certo", "errado", "verdade", "mentira", "problema",
        "problemas", "solução", "soluções", "questão", "questões", "dúvida",
        "dúvidas", "ideia", "ideias", "opção", "opções", "escolha", "escolhas",
        "mudança", "mudanças", "ajuste", "ajustes", "melhoria", "melhorias",
        "cava", "cavas", "vaga", "vagas", "sino", "sinos", "selo", "selos",
        "sede", "sedes", "rede", "redes", "renda", "rendas", "verba", "verbas",
        "saldo", "saldos", "taxa", "taxas", "juro", "juros", "lucro", "lucros",
        "perda", "perdas", "gasto", "gastos", "receita", "receitas",
        # adjetivos, advérbios e conectivos correntes
        "todo", "toda", "todos", "todas", "cada", "outro", "outra", "outros",
        "outras", "mesmo", "mesma", "mesmos", "mesmas", "próprio", "própria",
        "grande", "grandes", "pequeno", "pequena", "novo", "nova", "novos",
        "novas", "velho", "velha", "alto", "alta", "baixa", "longo", "longa",
        "curto", "curta", "bom", "boa", "bons", "boas", "melhor", "melhores",
        "pior", "piores", "muito", "muita", "muitos", "muitas", "pouco", "pouca",
        "mais", "menos", "tanto", "tanta", "quanto", "quanta", "quase", "talvez",
        "então", "assim", "também", "apenas", "ainda", "já", "logo", "aqui",
        "ali", "lá", "onde", "quando", "como", "porque", "pois", "mas", "porém",
        "embora", "caso", "para", "por", "com", "sem", "sobre", "entre", "até",
        "desde", "após", "conforme", "segundo", "durante", "contra", "perante",
        "primeiro", "segunda", "terceiro", "último", "última", "final", "inicial",
        "geral", "gerais", "total", "totais", "parcial", "único", "única",
        "simples", "duplo", "livre", "livres", "pronto", "pronta", "aberto",
        "aberta", "fechado", "fechada", "claro", "clara", "certo", "exato",
        "possível", "impossível", "normal", "comum", "comuns", "junto", "juntos",
    )
)

#: Palavras curtas nunca entram na barreira: siglas de duas ou três letras são o caso
#: normal do vocabulário técnico, e casá-las contra a lista só produziria falso alerta.
MIN_LENGTH = 3


def is_common_word(texto: str) -> bool:
    """A forma errada é palavra de uso comum? (FR-080e)

    `False` para qualquer coisa com espaço: uma correção de duas palavras não atinge o uso
    corrente de nenhuma delas isoladamente, e é o caso de `Sra. Cava => Sorocaba`.

    Erra deliberadamente para o lado de **não** bloquear. Um termo ausente da lista passa
    sem confirmação, e é o comportamento que o contrato descreve — a lista existe para
    pegar o caso perigoso conhecido, não para auditar o português do usuário.
    """
    limpo = texto.strip()
    if not limpo or " " in limpo or len(limpo) < MIN_LENGTH:
        return False
    return normalize_term(limpo) in COMMON_WORDS
