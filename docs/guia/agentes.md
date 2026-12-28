# Agentes e conexões

## Modelo de profile

Cada agente é descrito por um `ExecutionProfile` com:

- nome canônico (`name`) e prefixo slash (`prefix`);
- comando CLI ou driver OpenAI-compatible;
- estilo visual, ícone e aliases;
- capacidades (`capabilities`), tipos preferidos de task e tipos a evitar;
- flags como `supports_tools`, `supports_code_editing`, `supports_long_context`, `supports_task_execution` e `supports_warm_pool`;
- metadados de confiabilidade de ferramenta e tier base.

Esses metadados alimentam tanto a UI quanto o roteamento de tasks.

## Profiles disponíveis

O registry combina profiles fornecidos pelo projeto com conexões dinâmicas
persistidas pelo usuário. Os nomes, prefixos, drivers e capacidades efetivos
dependem da instalação e da configuração da sessão; qualquer lista fixa seria
apenas uma fotografia parcial.

Consulte `/agents` no chat ou `list_agents` via MCP para descobrir os membros
do pool. Use os metadados do profile para verificar capacidades como edição,
execução de tasks, ferramentas e contexto longo. Não deduza capacidades pelo
nome do provider ou do modelo.

O `AGENTS.md` do repositório contém regras operacionais duráveis, não um
catálogo de modelos ou uma classificação fixa por fornecedor.

## Escolher agentes da sessão

```bash
quimera --agents claude codex gemini
```

Padrões com `*` são expandidos contra profiles disponíveis:

```bash
quimera --agents opencode*
```

## Conexões persistidas

O comando `--connect` cria ou edita uma conexão persistida no diretório de dados do Quimera. Ele pode ser interativo ou receber flags.

### Conexão CLI

```bash
quimera --connect meu-cli --driver cli --cmd minha-cli --flag valor
```

A conexão salva comando, cwd/env opcionais, formato de output e se o prompt deve ser passado como argumento.

### Conexão OpenAI-compatible

```bash
quimera --connect meu-api \
  --driver openai \
  --model modelo \
  --base-url https://api.exemplo/v1 \
  --api-key-env MINHA_API_KEY
```

`--extra-body` aceita JSON para parâmetros específicos de provedor:

```bash
quimera --connect deepseek --driver openai --model deepseek-reasoner \
  --base-url https://api.deepseek.com/v1 --api-key-env DEEPSEEK_API_KEY \
  --extra-body '{"thinking":{"type":"enabled"}}'
```

## Herdar comando de profile base

Alguns profiles CLI têm placeholder `--model=`. É possível criar uma conexão usando `--profile` e `--model`:

```bash
quimera --connect opencode-qwen --profile opencode --model qwen/qwen3-coder
```

## Listar e remover conexões

```bash
quimera --list-connections
```

No chat, use:

```text
/disconnect meu-agente
/reload
```

`/reload` reaplica conexões persistidas e atualiza a lista de profiles conhecidos.

## Integração MCP por agente

Consulte ARCHITECTURE.md (seção *MCP Injection*) para detalhes sobre injeção MCP por perfil de agente.
