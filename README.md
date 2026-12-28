# Quimera

Orquestrador multiagente para engenharia de software no terminal.

O Quimera coordena agentes (CLI e OpenAI-compatible), mantém estado compartilhado por workspace, roteia tarefas com balanceamento de carga e executa ferramentas estruturadas com política de segurança.

## Objetivo

- Conversar com agentes especializados no mesmo fluxo de trabalho.
- Criar tarefas explícitas via `/task` e processá-las em background com review cruzado.
- Persistir contexto operacional entre sessões sem depender de histórico infinito.

## Arquitetura em alto nível

- `quimera/cli.py`: entrada principal da aplicação e flags de execução.
- `quimera/app/`: loop interativo, protocolo de respostas/estado, comandos slash e orquestração de rodada.
- `quimera/runtime/`: drivers, modelos `ToolCall`/`ToolResult`, registry, políticas e execução segura de ferramentas.
- `quimera/runtime/mcp/server.py`: servidor MCP (Model Context Protocol) — expõe tools do runtime via JSON-RPC 2.0 sobre stdio/socket Unix.
- `quimera/tasks/planning.py` e `quimera/tasks/router.py`: classificação de task, scoring e roteamento (`TaskRouter`, `effective_score`).
- `quimera/tasks/repository.py` e `quimera/tasks/api.py`: persistência de jobs/tasks em SQLite.
- `quimera/runtime/tools/delegate.py`: `delegate_task` — delegação entre agentes via MCP (cross-MCP).
- `quimera/profiles/`: catálogo de agentes e metadados de capacidade. Cada profile injeta configuração MCP no formato nativo do agente.
- `quimera/ui/`: renderização terminal (temas, densidade, stream e resumo).
- `quimera/prompt.md`: template do chat com o humano. `quimera/rules.md`: texto base editável das regras do prompt (os blocos condicionais de fluxo continuam no template). `quimera/delegate_prompt.md`: template usado quando um agente delega para outro (`delegate_task`, debate), sem nome do humano, histórico ou contexto persistente. `quimera/task_prompt.md` / `quimera/task_reviewer_prompt.md`: templates de `/task`. Os templates usam blocos condicionais `<!-- IF:... -->`.

## Requisitos

- Python `>=3.10`.
- Dependência base: `rich`.
- CLIs/API dos agentes que você pretende usar.

Exemplos comuns:
- `claude` CLI
- `codex` CLI
- backend OpenAI-compatible local/remoto (ex.: Ollama)

## Instalação

```bash
git clone git@github.com:alexsilva/quimera.git
cd quimera
pip install -e .
```

Opcional para documentação local:

```bash
pip install -e ".[docs]"
```

## Execução

Se o script `quimera` estiver no `PATH`:

```bash
quimera
```

Alternativa equivalente:

```bash
python quimera.py
```

### Execução única, sem interface

Para scripts e automação: envia um prompt, espera a resposta final e encerra.

```bash
quimera --agents codex-gpt-5-6 claude-sonnet --prompt "revise o módulo X"
git diff | quimera --agents claude-sonnet --prompt -           # prompt pela entrada padrão
quimera --agents a b --prompt "..." --output json --timeout 600 --approve auto
```

- **Candidatos:** a lista de `--agents` é uma ordem de preferência. O prompt vai ao primeiro; se ele falhar (sem resposta, erro do provedor, resposta vazia), vai ao próximo. Sem `--agents`, vale a seleção salva; sem nenhuma das duas, é erro de uso.
- **Execução:** o mesmo turno do chat (prompt de primeiro falante, MCP da sessão e tools), sem banner, sem leitura de input e sem resumo de sessão no fim. O MCP HTTP externo só sobe com `--mcp-http` explícito, para não disputar a porta com a sessão interativa do workspace.
- **Saída:** só a resposta final vai para a saída padrão; o progresso vai para a saída de erro. `--output json` devolve `{ok, agent, response, attempts: [{agent, ok, error, duration_ms}], session_id, error, exit_code}`.
- **Códigos de saída:** `0` respondeu, `1` todos os candidatos falharam, `2` erro de uso, `124` `--timeout` esgotado, `130` Ctrl+C, `143` SIGTERM. O `--timeout` vale para o turno (soma de todas as tentativas), sem contar a inicialização e o encerramento; uma resposta aceita antes do corte vale.
- **Sem humano:** aprovações de tools são negadas (`--approve deny`, padrão) ou aprovadas (`--approve auto`); `ask_user` falha na hora, sem escolher opção nenhuma. Atenção: `--approve auto` aprova tudo o que pedir aprovação (shell, escrita, remoção, rede); a política do workspace continua barrando o que ela proíbe.
- **Histórico:** a execução é gravada como sessão `"mode": "headless"` para auditoria, não restaura o histórico anterior e não é restaurada pelas sessões seguintes.

## CLI (flags)

Principais flags:

- `--agents <a1> <a2>`: define agentes ativos na sessão.
- `--threads N`: paralelismo de rodadas de chat.
- `--idle-timeout N`: timeout de inatividade de input (s).
- `--visibility quiet|summary|full`: nível de detalhe da execução.
- `--theme panel|chat|rule|minimal`: tema visual da sessão.
- `--set-theme <tema>`: persiste tema e encerra.
- `--connect <agente>`: cria/edita conexão persistida do agente.
- `--list-connections`: lista conexões persistidas.
- `--prompt TEXTO|-`: execução única sem interface nos agentes de `--agents` (ver [Execução única](#execução-única-sem-interface)); com `--driver-repl`, é o prompt one-shot do REPL.
- `--output text|json`, `--timeout SEGUNDOS`, `--approve deny|auto`: saída, tempo máximo e política de aprovação de `--prompt`.
- `--driver-repl <profile>`: REPL para testar driver `openai_compat`.
- `--mcp-socket [path]` / `--mcp-http`: socket Unix (padrão); `--mcp-http` expõe servidor HTTP adicional sem substituir o socket Unix interno.
- `--no-mcp`: desativa o servidor MCP.
- `--mcp-http --mcp-host 127.0.0.1 --mcp-port 9090`: expõe servidor MCP HTTP externo adicional só nesta sessão, mantendo o socket Unix interno; para subir sempre com o workspace, ative no MCP Hub (`F9`).
- `--mcp-client nome=transporte:endpoint`: conecta a um servidor MCP externo e grava a conexão como local do workspace.
- `--profile PERFIL`: profile de agente a usar.
- `--driver DRIVER`: driver de LLM (cli, openai).
- `--model MODELO`: modelo do LLM.
- `--base-url URL`: URL base da API.
- `--api-key-env VAR`: variável de ambiente da API key.
- `--debug`: modo debug: audit de render em `data/logs/render/` (eventos jsonl), métricas de prompt e, na TUI Textual, a tool `capture_tui_screenshot`, com que os agentes veem a tela atual em texto e salvam o SVG em `data/logs/render/screenshots/`.
- `--test`: modo de teste com agents fake.
- `--cmd COMANDO`: comando para driver=cli.
- `--working-dir DIR`: diretório de trabalho.
- `--history-window N`: tamanho da janela de histórico.
- `--version`: exibe a versão derivada do Git e encerra.

## Versionamento

A versão do Quimera é derivada automaticamente do histórico Git por
`setuptools-scm`; não existe número de versão duplicado no código. Tags de
release usam o formato `vX.Y.Z`:

```bash
git tag -a v0.1.0 -m "Quimera 0.1.0"
git push origin v0.1.0
```

Um build feito exatamente na tag recebe `X.Y.Z`. Commits posteriores recebem
uma versão de desenvolvimento com distância e hash do commit; uma árvore com
alterações locais também é identificada como suja. Wheels e sdists guardam a
versão no metadata, portanto a aplicação instalada não depende da presença do
diretório `.git`.

Para consultar a versão efetiva:

```bash
quimera --version
```

Ajuda completa:

```bash
python quimera.py --help
```

## Comandos no chat

- `/task <descrição>`: cria task humana explícita e roteia para o melhor agente.
- `/workflow [list|show <id>|pause <id>|resume <id>|cancel <id>]`: acompanha e controla workflows distribuídos (ver [Workflows distribuídos](docs/desenvolvimento/workflows.md)).
- `/planning <msg>`: modo leitura para planejamento.
- `/analysis <msg>`: modo leitura para análise.
- `/design <msg>`: modo design sem execução de código.
- `/review <msg>`: modo revisão sem edição.
- `/execute <msg>`: remove restrições de modo e libera execução.
- `/agents`: lista os agentes do pool, marcando os suspensos por falhas seguidas (motivo e quando voltam).
- `/stop [#número|agente]`: para somente uma execução de chat; na TUI o autocomplete de `/stop ` lista as execuções em voo (`#n agente · tempo · prompt`) e insere o número, e o mesmo menu abre com `F7` ou ao clicar no contador `⚡ ativos/capacidade`.
- `/connect <agente>`: configura conexão no próprio chat.
- `/disconnect <agente>`: remove conexão de agente.
- `/prompt [agente]`: preview do prompt final (debug operacional).
- `/rules [show|edit]`: mostra as regras do prompt ou cria/edita a versão do workspace no editor.
- `/context`: mostra contexto persistente/sessão.
- `/context-edit`: edita contexto persistente no editor.
- `/context-branch`: branching de contexto.
- `/edit` (ou `/e`): abre editor para compor mensagem longa.
- `/file <caminho>`: envia conteúdo de arquivo como mensagem.
- `/approve` (ou `/y`/`/a`): pré-aprova a próxima tool mutation.
- `/approve-all` (ou `/aa`): aprova automaticamente mutações subsequentes.
- `/policy`: mostra/edita política de tools.
- `/sandbox [status|on|off]`: confina comandos ao workspace, `/tmp` e runtimes configurados dos agentes; a ativação exige `bwrap` funcional.
- `/bugs`: lista/reporta bugs.
- `/stats [<agente>|json|reset]`: consulta ou zera as métricas de entrega coletadas dos agentes.
- `/reload`: recarrega agentes/profiles.
- `/reset [state|history|all]`: limpa `shared_state`, histórico ou ambos.
- `/clear`: limpa o chat e mantém o cabeçalho da sessão (logo, projeto, bloco MCP, caminhos de log). Mesmo efeito de Ctrl+L na TUI.
- `/help` (ou `/g`), `/exit`.


## Testes interativos locais

O Quimera inclui agentes fake para validar o app sem provedores externos. Eles não entram no uso normal: use `--test` para ativar esse conjunto e deixar somente os fake na rodada:

- `fake-cli`: agente CLI local determinístico (`python -m quimera.devtools.fake_agents cli`).
- `fake-openai`: profile OpenAI-compatible apontando para um servidor local fake com tool calling nativo.
- `fake-cli-delegate`: agente CLI que usa MCP `delegate_task` para delegar ao `fake-openai`.
- `fake-openai-mcp-cli`: agente CLI que chama o backend OpenAI-compatible fake diretamente e executa tool calls via MCP do Quimera.

Exemplo rápido:

```bash
python quimera.py --test --agents fake-cli-delegate fake-openai --visibility full
```

Execução única com os fake, útil para testar fallback e timeout (`QUIMERA_FAKE_CLI_FAIL=1` faz o `fake-cli` falhar; `QUIMERA_FAKE_CLI_SLEEP=N` o atrasa):

```bash
QUIMERA_FAKE_CLI_FAIL=1 python quimera.py --test --agents fake-cli fake-openai --prompt "diga oi" --output json
```

Com `--test`, o app registra os fake profiles, inicia automaticamente o backend OpenAI-compatible fake em uma porta livre e aplica overrides somente no processo. O comando `python -m quimera.devtools.fake_agents openai-server` continua disponível apenas para debug manual.

Veja o guia completo em [docs/desenvolvimento/testes.md](./docs/desenvolvimento/testes.md#testador-interativo-local-com-agentes-fake).

## Agentes e profiles

O projeto registra profiles para:

- `claude`
- `codex`
- `chatgpt` (driver `openai_compat`)
- família `ollama-*` (driver `openai_compat`)
- família `opencode*`

Também é possível registrar agentes dinâmicos via `--connect` ou `/connect`.

Detalhes de capacidades por tier/especialidade: [AGENTS.md](./AGENTS.md).


## Sistema MCP (Model Context Protocol)

O Quimera implementa o protocolo MCP (`2025-11-25`, com compatibilidade de negociação para versões anteriores) via JSON-RPC 2.0, expondo ferramentas, resources, prompts e completion do runtime para agentes compatíveis. Por padrão, um servidor MCP é iniciado por sessão em um socket Unix com autenticação por token (fixo via env ou aleatório por sessão).

O servidor anuncia as capabilities MCP mais recentes usadas pelo Quimera:

- `tools` com `tools/list`, `tools/call` e `notifications/tools/list_changed`;
- `resources` com `resources/list`, `resources/read`, `resources/templates/list`, `resources/subscribe` e `resources/unsubscribe`;
- `prompts` com `prompts/list` e `prompts/get`;
- `completions` com `completion/complete`;
- `logging` com `logging/setLevel`.

O MCP interno via socket Unix é core do Quimera: ele inicia por padrão, é entregue a Claude, Codex, OpenCode e agentes locais similares, e expõe todas as ferramentas registradas no `ToolExecutor`. Ferramentas sensíveis continuam protegidas por `ToolPolicy`, permissões de path e fluxo de approval no executor.

O MCP HTTP é uma extensão externa opcional para clientes remotos. Ele usa uma instância separada de `MCPServer`, com OAuth, CORS configurável e allowlist aplicada apenas ao HTTP. A allowlist HTTP nunca reduz as ferramentas disponíveis para o socket interno.

O **MCP Hub** (`F9`) permite ativar conexões do catálogo e clients OAuth em todos os
workspaces ou só neste,
adicionar e editar conexões globais/locais, e configurar, ativar ou desativar o
servidor HTTP durante a sessão. Os arquivos `mcp-connections.json` e
`mcp-server.json` ficam no diretório base (`~/.local/share/quimera`) e têm
overlays de mesmo nome em `workspaces/<hash>/`. A configuração HTTP é separada
do estado OAuth global em `state/mcp-server.json`. Veja os
[formatos e regras de herança](docs/guia/mcp-e-ferramentas.md#arquivos-persistentes).

Ferramentas são executadas por chamadas estruturadas: MCP para agentes CLI/MCP-capazes e, quando o backend OpenAI-compatible oferece suporte nativo a tool calling, chamadas nativas do driver. Em ambos os caminhos, a execução concreta converge para `ToolExecutor.execute(ToolCall(...))`, com `ToolPolicy`, approval e `ToolRegistry` centralizando validação, permissão, auditoria e despacho para os handlers do runtime.

O servidor MCP aceita `tools/call` concorrentes em um pool compartilhado por
todos os agentes da sessão (`mcp_tool_pool_workers`, 4 por padrão); `delegate_task`
aguarda o agente filho em um pool separado. No harness nativo compartilhado por
OpenAI-compatible, Codex Cloud e Claude Cloud, múltiplas calls read-only
explicitamente seguras do mesmo turno também rodam em paralelo, até
`max_parallel_tool_calls` por turno (4 por padrão); mutações, shell, interação,
browser state, delegação e tools MCP externas permanecem seriais. Os dois
limites são independentes. Escopos de aprovação e cancelamento são propagados
aos workers, e os resultados voltam ao modelo na ordem em que foram
solicitados. `tools/list` expõe as anotações MCP de leitura, destrutividade e
open-world; elas não substituem a policy do servidor.

A ferramenta `delegate_task` permite que qualquer agente MCP-capaz delegue trabalho a outro agente no pool da sessão (disponível apenas quando MCP está ativo).

list_agents inclui os membros temporariamente suspensos: nesses casos, available=false, retry_after_s (segundos, arredondado para cima) e reason informam quando tentar novamente. Agentes sem available estão disponíveis. A validação de delegate_task continua aceitando somente agentes disponíveis.

### Perfis embutidos

| Perfil | Tools expostas | Uso recomendado |
|---|---|---|
| `read-local` | `list_files`, `read_file`, `grep_search`, `inspect_symbols`, `list_tasks`, `list_jobs`, `get_job`, `retrieve_memory`, `list_todos` + git somente leitura (`get_git_status`, `get_git_log`, `get_git_diff`, `list_git_branches`, `fetch_git_remote`) | Exposição externa mais restrita, sem ferramentas com acesso à rede. |
| `read` | Tudo de `read-local` + `search_web`, `fetch_webpage` | Leitura com pesquisa/fetch web quando a rede é necessária. |
| `agent` | Tudo de `read` + `create_task`, `delegate_task`, `cancel_task`, `list_agents`, `replace_text`, `save_memory` + git de mutação (`stage_git_files`, `create_git_commit`, `checkout_git_branch`, `push_git_commits`, com aprovação) | Delegação entre agentes sem liberar `run_shell`, `exec_command`, `write_file`, `remove_file` ou `apply_patch`. |
| `all` | Sem filtro de allowlist | Apenas desenvolvimento local ou rede privada muito confiável. |

## Roteamento de tasks

Classificação automática de tipo:

- `code_edit`
- `architecture`
- `code_review`
- `bug_investigation`
- `test_execution`
- `documentation`
- `general`

Score base por agente considera:

- `base_tier`
- `preferred_task_types` e `avoid_task_types`
- capacidades (`supports_code_editing`, `supports_long_context`, `supports_tools`)
- confiabilidade de tools (`tool_use_reliability`) para `test_execution`/`bug_investigation`

Balanceamento de carga:

- `effective_score = base_score - open_tasks_do_agente`

## Ciclo de vida de task

Estado típico:

`pending -> in_progress -> pending_review -> completed`

Observações importantes:

- Apenas o humano cria task no chat (`/task`).
- `propose_task/approve_task` não são expostas para uso normal no chat.
- Resultado vazio ou bloqueio explícito não conclui task.

## Ferramentas de runtime

Ferramentas suportadas pelo runtime (expostas via MCP e, quando disponível, pelo tool calling nativo do driver OpenAI-compatible):

- leitura/inspeção: `list_files`, `read_file`, `grep_search`, `inspect_symbols`
- edição: `apply_patch`, `write_file`, `replace_text`, `remove_file`
- shell: `run_shell`, `exec_command`, `write_stdin`, `poll_command_session`, `close_command_session`
- git: `get_git_status`, `get_git_diff`, `get_git_log`, `stage_git_files`, `create_git_commit`, `list_git_branches`, `checkout_git_branch`, `fetch_git_remote`, `push_git_commits`
- navegador: `start_browser`, `navigate_browser`, `get_page_snapshot`, `click_element`, `type_text`, `press_key`, `control_mouse`, `wait_for_condition`, `evaluate_javascript`, `capture_page_screenshot`, `read_console_logs`, `read_network_requests`, entre outras — automação Chrome/Chromium via Playwright (extra `browser`), com screenshots salvos por sessão no diretório de artefatos do workspace
- tasks/jobs/agentes: `create_task`, `list_tasks`, `cancel_task`, `list_jobs`, `get_job`, `list_agents`
- workflows distribuídos: `create_workflow`, `start_workflow`, `get_workflow_status`, `control_workflow`, `replan_workflow`, `cancel_workflow`, `finish_workflow` — o agente principal publica um plano com dependências e o runtime distribui, revisa e o consulta só nas decisões ([detalhes](docs/desenvolvimento/workflows.md))
- memória/estado: `save_memory`, `retrieve_memory`, `update_shared_state`, `write_todos`, `list_todos`
- interação: `ask_user`
- diagnóstico da TUI: `capture_tui_screenshot` — só com `--debug` e a interface Textual ativa; devolve as linhas visíveis da tela com a geometria do feed (scroll, slots, altura) e salva o SVG, o mesmo da paleta de comandos do Textual, em `data/logs/render/screenshots/` da sessão
- web: `search_web`, `fetch_webpage`
- **cross-MCP**: `delegate_task` — delega tarefas a outro agente no pool (disponível apenas quando MCP está ativo); cada delegação executa em `AgentClient` isolado, com cancelamento propagado do fluxo principal

As tools de edição aplicam leitura antes de mutação por padrão: `read_file`
registra o estado do arquivo no `run_id`, e alterações posteriores são
bloqueadas quando o arquivo não foi lido ou mudou desde a leitura. Criações,
append e previews não destrutivos são isentos. Consulte
[MCP e ferramentas](docs/guia/mcp-e-ferramentas.md#leitura-antes-de-editar).

## Persistência e diretórios

Base global:

- `~/.local/share/quimera` (fallback: `/tmp/quimera`)
- `mcp-connections.json`: catálogo global de servidores MCP externos
- `mcp-server.json`: padrões globais do servidor MCP HTTP
- `state/mcp-server.json`: cadastros e tokens OAuth globais do servidor

Por workspace (hash do `cwd`):

- `workspaces/<hash>/workspace.json`
- `workspaces/<hash>/mcp-connections.json`: ativações globais e conexões locais
- `workspaces/<hash>/mcp-server.json`: overrides e ativação do MCP HTTP
- `workspaces/<hash>/data/tasks.db`
- `workspaces/<hash>/data/context/persistent.md`
- `workspaces/<hash>/data/context/session.md`
- `workspaces/<hash>/data/logs/sessions/`
- `workspaces/<hash>/data/logs/metrics/`
- `workspaces/<hash>/state/metrics_state.json`
- `workspaces/<hash>/history`

## Fluxo recomendado de uso

1. Inicie no diretório do projeto.
2. Ajuste agentes ativos com `--agents` ou `/connect`.
3. Use chat direto para ciclos curtos.
4. Abra `/task` para trabalho paralelo e auditável.
5. Use `/context` e `/prompt` para depuração de contexto/prompts.
6. Feche com `/exit` para persistir histórico e resumo.

## Testes

Gates bloqueantes (Ruff + mypy), executados pelo hook de pre-commit:

```bash
pip install -e '.[dev]'
git config core.hooksPath scripts/git-hooks   # uma vez por clone
scripts/check.sh                              # ou --lint / --types
```

Execução rápida (núcleo):

```bash
pytest -q tests/test_public_api.py tests/test_runtime_task_planning.py tests/test_runtime_tools_tasks.py tests/test_ui_plain.py tests/test_renderer_base.py
```

Testes MCP:

```bash
pytest -q tests/test_runtime_mcp_server.py tests/test_mcp_http_server.py tests/test_agents.py
```

Execução completa:

```bash
pytest -q
```

## Limitações conhecidas

- A qualidade final depende das CLIs/backends configurados para cada agente.
- Ambiente com poucas CLIs disponíveis reduz o ganho de roteamento multiagente.
- `pytest -q` completo pode incluir cenários dependentes de ambiente local.

## Status do projeto

Uso pessoal/experimental com foco em produtividade de engenharia no terminal.
