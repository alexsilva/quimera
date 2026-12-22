# MCP e ferramentas

## Papel do MCP

O Quimera inicia um servidor MCP embutido por sessão para expor ferramentas do runtime aos agentes compatíveis. O servidor usa JSON-RPC 2.0 e negocia versões do protocolo MCP, mantendo compatibilidade com versões anteriores.

Transportes suportados:

- **socket Unix**: padrão, com proxy stdio para CLIs;
- **HTTP Streamable**: ativado pelo MCP Hub ou por `--mcp-http`, útil para clientes externos;
- **stdio standalone**: `python -m quimera.runtime.mcp` para usos isolados.

## Arquivos persistentes

O diretório base padrão é `~/.local/share/quimera`. Clientes e servidor têm
arquivos de configuração com o mesmo nome no global e no workspace:

| Arquivo relativo ao diretório base | Conteúdo |
|---|---|
| `mcp-connections.json` | Catálogo global de conexões a servidores externos, com `mcp_clients` e `mcp_client_env`, e `mcp_active`: as conexões ligadas em todos os workspaces. |
| `workspaces/<hash>/mcp-connections.json` | Exceções deste workspace ao padrão global (`mcp_active` liga, `mcp_inactive` desliga) e conexões/ambiente locais. |
| `mcp-server.json` | Padrões globais do servidor HTTP: `http_host`, `http_port`, `http_allow_tools` e `http_clients_active`, os clients OAuth liberados em todos os workspaces. `http_enabled` não vale aqui. |
| `workspaces/<hash>/mcp-server.json` | Valores que sobrepõem os padrões globais para esse workspace, inclusive `http_enabled`, e as exceções de clients OAuth ao padrão global: `http_clients_active` libera e `http_clients_inactive` bloqueia o uso do servidor deste workspace. |
| `state/mcp-server.json` | Estado OAuth global: cadastros de clientes e tokens, preservados entre sessões e workspaces. |

O `config.json` do workspace continua reservado às opções gerais, como o sandbox.
Os arquivos de conexões podem conter credenciais: são gravados com modo `0600`
e protegidos pelo sandbox junto com o estado OAuth.

### Catálogo global e ativação por escopo

No MCP Hub (`F9`), a aba **Servidores** lista todo o catálogo global e as
conexões locais. **Ativar/Desativar** (`Ctrl+T`) pergunta onde a decisão vale:

- **Neste workspace** (`L`) grava uma exceção só daqui: `mcp_active` liga e
  `mcp_inactive` desliga, no `mcp-connections.json` do workspace. O padrão
  global não a desfaz.
- **Em todos** (`G`) muda o padrão: `mcp_active` no `mcp-connections.json`
  global. Este workspace apaga a exceção que tinha e volta a segui-lo. Os
  workspaces já abertos aplicam a mudança ao reiniciar.

O foco inicial fica em **Neste workspace**, para o caminho curto nunca ampliar o
alcance sozinho, e `Esc` cancela. A coluna **Escopo** diz onde a configuração
da linha vive: `global` (catálogo) ou `local` (este workspace); uma global com
decisão própria deste workspace aparece como `global (exceção local)`. A linha
de status explica a origem, por exemplo "desligado só neste workspace · o
padrão global o liga". Uma conexão desligada aparece como `inativo`, com
**Reconectar** e **Desconectar** indisponíveis. Conexões locais começam ativas
e não têm padrão global: **Ativar/Desativar** nelas não pergunta o escopo e
grava a decisão (`mcp_inactive`) só neste workspace, sem apagar a spec.

Por exemplo, o global pode conter:

```json
{
  "mcp_clients": ["github=remote:https://api.githubcopilot.com/mcp"],
  "mcp_client_env": ["github=GITHUB_MCP_TOKEN=exemplo"],
  "mcp_active": ["github"]
}
```

E um workspace que não quer essa conexão precisa apenas de:

```json
{"mcp_inactive": ["github"]}
```

**Adicionar/Editar** escolhe o escopo da configuração: global grava a spec e o
ambiente no catálogo, para todos os workspaces; local grava só neste. **Salvar**
é só configuração e nunca liga nem desliga nada, em nenhum escopo: a decisão de
ativação deste workspace é preservada (se a resolução nova a mudaria, o Hub
grava uma exceção local que a mantém), o padrão global não muda e os outros
workspaces não são ligados. Uma conexão global nova entra no catálogo
desligada em todos, inclusive aqui, até **Ativar** (decisões órfãs com esse
nome, de uma conexão removida, saem de todos os overlays antes); uma local
nova começa ativa aqui. Se a conexão está ativa aqui e a spec ou o ambiente mudaram, o
handshake é refeito em background com a configuração nova; inativa, fica só
gravada. Renomear leva ao nome novo o ambiente, o padrão global e a decisão
deste workspace, e a sessão antiga é derrubada; numa conexão do catálogo, as
exceções e o ambiente herdado dos outros workspaces também acompanham o nome
(um override local de spec com o nome antigo é conexão daquele workspace e
fica; um overlay que não puder ser lido ou gravado fica como estava, aquele
workspace passa a seguir o padrão e o aviso vai ao log). Renomear para um nome
já em uso é recusado, inclusive se ele surgir no catálogo durante a gravação. A
decisão de ativação deste workspace é gravada antes do catálogo e o rename
dentro dele é uma escrita só, para uma falha no meio não deixar duas conexões
nem mudar o estado em vigor. O editor abre no escopo em que
a configuração está gravada, o mesmo da coluna **Escopo**. Salvar no global
descarta o override local de mesmo nome desse workspace (senão a edição ficaria
invisível). Uma conexão local com o mesmo nome substitui a spec global, por
exemplo para usar a porta do IDE dessa janela. Salvar no local uma cópia
idêntica à global, com a mesma spec e o mesmo ambiente, não duplica a conexão
nem a liga: a global continua referida aqui como estava. O ambiente local
substitui o global por conexão; quando ausente, ele é herdado. Com escopo
local, limpar o campo de ambiente no editor
grava um override vazio (`"github="`) no workspace, que bloqueia a herança das
variáveis globais. Com escopo global, limpar o campo remove o ambiente do
catálogo para todos os workspaces que o herdam.

**Desconectar** encerra apenas a sessão viva. **Remover** apaga a definição em
vigor. Numa conexão global, pede um segundo toque e a tira do catálogo,
logo de todos os workspaces, com o padrão, as exceções e o ambiente herdado
dela em cada overlay, para nada disso ditar o estado de uma conexão futura com
o mesmo nome; **Desativar** a desliga sem apagá-la.
Num override local, a conexão global de mesmo nome volta a valer e reconecta,
se estiver ativa neste workspace; numa local sem par no catálogo, a decisão de
ativação dela também sai. Alterações no catálogo entram nas sessões de
outros workspaces na partida seguinte ou ao usar **Reconectar**.

Os arquivos anteriores continuam funcionando: conexões locais permanecem
ativas. Na partida, cópias locais idênticas ao catálogo viram referências em
`mcp_active` do workspace; portas ou credenciais locais diferentes são preservadas. O
catálogo não é montado automaticamente a partir dos workspaces existentes:
uma conexão entra nele quando é salva com escopo global. `--mcp-client` grava a
spec como conexão local do workspace ou, se ela for idêntica à do catálogo,
apenas ativa a global; nos dois casos a conexão entra nesta sessão, mesmo que
estivesse desligada aqui.

### Servidor HTTP pelo Hub

A linha **MCP HTTP OAuth** mostra o servidor ativo (URL e perfil de tools), a
falha da última partida ou, com ele parado, a porta configurada e sua origem.
**Ativar** e **Desativar** sobem e derrubam o servidor durante a sessão e
gravam a escolha (`http_enabled`) no workspace: a partir daí ele sobe, ou não,
junto com esse workspace. Ligar o servidor nunca tem escopo global, ao contrário
das conexões e dos clients: todo Quimera aberto disputaria a mesma porta. O
socket interno dos agentes continua disponível ao parar ou reconfigurar o HTTP.

**Configurar** edita host, porta e perfil de tools (`read-local`, `read`,
`agent`, `all` ou CSV) e grava no workspace (padrão) ou no global; cada chave
local tem precedência sobre a global, e o editor mostra a origem de cada valor
(`local`, `global` ou `default`). **Usar global** remove os overrides locais de
host, porta e tools, mantendo a escolha de ativação do workspace. Salvar nunca
decide ativação; aplica a configuração ao estado já escolhido: com o servidor
de pé, reinicia só se host, porta ou tools efetivos mudaram (gravar no global
valores que o workspace sobrepõe não reinicia nada). Com ele parado mas
ativado neste workspace, como depois de uma falha de bind na partida, salvar
tenta subir com os valores novos; desativado, apenas grava a configuração, e
**Ativar** sobe com ela. Se a partida falhar, ele fica parado e a falha aparece
na linha de status. O Hub grava `http_enabled` sempre no workspace; no
`mcp-server.json` global ela é ignorada, mesmo escrita à mão, e a edição
rejeita gravá-la ali.

As flags `--mcp-http`, `--mcp-host`, `--mcp-port` e `--mcp-http-allow-tools`
valem só para a sessão em que foram passadas: são validadas e aplicadas por
cima da configuração persistida (global ← workspace), sem gravá-la. Persistir
é papel do Hub; uma flag gravada reapareceria em partidas sem flag e disputaria
a porta com outro workspace que também a tivesse herdado. As flags
`--mcp-oauth-*` seguem a mesma regra: valem para o provider da sessão,
inclusive quando o HTTP é ativado depois pelo Hub.

Uma falha de bind, como porta ocupada, não derruba a sessão: aparece no bloco
de status e no Hub. O botão continua em **Desativar**, porque o workspace segue
configurado para subir: ajuste a porta em **Configurar**, que tenta de novo ao
salvar, ou use **Desativar** para que ele não suba mais. O servidor HTTP é
encerrado ao sair do app.

### Clients OAuth no Hub

A aba **Clientes** segue o mesmo modelo da aba **Servidores**: o cadastro é
global e a liberação tem escopo, como a ativação das conexões. Os clients vêm do estado OAuth global,
inclusive com o servidor HTTP parado, agrupados pelo nome que declararam ao se
registrar: ChatGPT e similares repetem o registro dinâmico e acumulam
`client_id`, e a tabela mostra `ChatGPT ×3` como um único client. A coluna
**Escopo OAuth** traz os scopes do token; a coluna **Escopo** diz quem decide a
liberação aqui: `global` (o padrão) ou `local` (uma exceção deste workspace).

Um client autorizado começa **inativo** em todos os workspaces. **Ativar** e
**Desativar** perguntam o escopo, com o foco em **Neste workspace** e `Esc`
cancelando:

- **Neste workspace** (`L`) grava o nome em `http_clients_active` (libera) ou
  `http_clients_inactive` (bloqueia) no `mcp-server.json` do workspace. O padrão
  global não desfaz essa exceção.
- **Em todos** (`G`) grava ou remove o nome em `http_clients_active` no
  `mcp-server.json` global, o padrão de todos os workspaces. Este workspace
  apaga a exceção que tinha e volta a segui-lo.

Cada servidor HTTP lê os dois arquivos a cada requisição, então a decisão vale
na requisição seguinte, em todo workspace aberto, sem reiniciar. Liberar em
todos expõe, em todo workspace, o que o perfil de tools permitir, inclusive
shell e escrita nos perfis `agent` e `all`; por isso o caminho curto é o local.
Um client autenticado mas não liberado recebe `403` com código
`-32003` e uma mensagem apontando para o Hub; a resposta não traz
`WWW-Authenticate`, porque o token é válido e um desafio só levaria o client a
repetir uma autorização que seria concedida e barrada de novo. **Desativar**
encerra as sessões MCP e streams SSE já abertos por esse client neste Quimera,
sem tocar nos tokens; nos outros workspaces abertos, as sessões dele recebem
`403` na próxima requisição. A liberação é configuração e funciona com o
servidor parado; o resumo da aba mostra `N autorizados · M ativos aqui`.

**Revogar autorização** continua global: apaga o grant de todos os cadastros
com aquele nome, em todos os workspaces, e só fica disponível com o servidor
ativo, porque depende do provider OAuth vivo. Um client sem autorização válida
aparece em vermelho e não pode ser ativado antes de autorizar.

## Autenticação

Os transportes têm autenticação independente. Clientes do socket Unix enviam uma primeira linha JSON com `quimera_auth_token`; esse token pertence somente ao socket. O transporte HTTP usa exclusivamente OAuth e envia o access token em `Authorization: Bearer <token>`.

## Métodos MCP principais

O servidor implementa, entre outros:

- `initialize` e `notifications/initialized`;
- `tools/list`;
- `tools/call`;
- `ping`;
- recursos, prompts e completion conforme suporte do runtime.

Chamadas de tool podem ser executadas em thread pool, com cancelamento e progresso.
O `tools/list` também publica `annotations` MCP (`readOnlyHint`,
`destructiveHint` e `openWorldHint`) derivadas dos mesmos metadados usados pela
policy. Elas ajudam clientes como Claude e Codex a apresentar e planejar o uso
das tools, mas são apenas hints; autorização e isolamento continuam sendo
aplicados pelo Quimera no servidor.

## Paralelismo de ferramentas

Há dois caminhos de execução, cada um com limite próprio em
`ToolRuntimeConfig`:

- **agentes MCP/CLI**: requisições `tools/call` simultâneas são submetidas ao
  pool do servidor e podem progredir em paralelo, inclusive pela mesma conexão.
  O pool tem `mcp_tool_pool_workers` workers (padrão: 4) e é compartilhado por
  todos os agentes conectados à sessão. `delegate_task` aguarda o agente filho em um
  pool separado, para não ocupar os workers de que as tools do filho precisam;
- **backends nativos de API** (`openai_compat`, Codex Cloud e Claude Cloud):
  quando um turno do modelo contém várias tool calls, runs adjacentes marcadas
  explicitamente como `parallel_safe` são executadas juntas, até
  `max_parallel_tool_calls` por turno (padrão: 4). Os resultados são
  reenviados ao modelo na ordem original das calls, ainda que terminem fora de
  ordem.

Os limites são independentes: reduzir o lote nativo para depurar um agente não
estrangula as tools dos demais agentes MCP, e vice-versa.

O scheduler nativo é fail-closed. Leitura de arquivos, buscas, consultas de
tasks/memória/host e git read-only podem rodar juntas. Mutações, shell,
interação humana, delegação, estado de browser e tools importadas de MCPs
externos formam barreiras seriais. Uma leitura que precise abrir um prompt de
aprovação também fica serial para preservar a ordem observável. O limite
`--threads` controla rodadas/agentes simultâneos e não este pool de tools.

Cancelamento, escopo de aprovação e callback de progresso são propagados para
cada worker. No transporte stdio, o agregador de um batch não bloqueia o reader:
`notifications/cancelled` continua sendo consumido enquanto as calls do lote
estão em andamento. A UI correlaciona início e fim por `tool_call_id`, portanto
duas calls da mesma tool podem concluir fora de ordem sem trocar seus registros;
um resultado sem evento de início ainda gera evidência com o mesmo ID.

## Ferramentas disponíveis

| Tool | Função |
|---|---|
| `list_files` | Lista arquivos/diretórios dentro do workspace. |
| `read_file` | Lê arquivo com intervalo opcional de linhas. |
| `grep_search` | Busca padrão de texto em arquivos. |
| `inspect_symbols` | Lista classes, funções e métodos de um arquivo Python via AST, sem executar código. |
| `write_file` | Cria arquivo; overwrite de arquivo existente exige `read_file` prévio e `replace_existing=true`. |
| `apply_patch` | Aplica patch textual; Update/Delete exigem `read_file` prévio. |
| `replace_text` | Substitui texto literal após `read_file` no mesmo run. |
| `remove_file` | Remove arquivo após leitura, com confirmação por `dry_run=False`. |
| `run_shell` | Executa comando shell simples no workspace. |
| `exec_command` | Executa comando com sessão persistente e polling incremental. |
| `write_stdin` | Escreve no stdin de sessão aberta por `exec_command`. |
| `poll_command_session` | Consulta stdout/stderr incremental de sessão aberta, sem escrever no stdin. |
| `close_command_session` | Fecha sessão persistente de comando. |
| `get_git_status`, `get_git_diff`, `get_git_log`, `stage_git_files`, `create_git_commit`, `list_git_branches`, `checkout_git_branch`, `fetch_git_remote`, `push_git_commits` | Operações git estruturadas no repositório do workspace. |
| `start_browser`, `navigate_browser`, `click_element`, `type_text`, `press_key`, `control_mouse`, `wait_for_condition`, `get_page_snapshot`, `capture_page_screenshot`, `read_console_logs`, `read_network_requests`, `evaluate_javascript`, `get_browser_status`, `close_browser` | Automação de navegador (Chrome/Chromium via Playwright, extra `browser`); screenshots são salvos por sessão no diretório de artefatos do workspace. |
| `capture_tui_screenshot` | Diagnóstico da TUI Textual, só com `--debug`: captura a tela atual em texto (as linhas que o humano vê) com a geometria do feed (`scroll_y`, `max_scroll_y`, `container_height`, `slots`, `first_slot_y`) e salva o SVG em `data/logs/render/screenshots/` da sessão. Fora do debug, ou sem a TUI, a tool não entra no catálogo. |
| `create_task` | Cria uma task pelo fluxo do `/task`: o roteador escolhe o executor e outro agente revisa. |
| `list_tasks` | Lista tasks com filtros, mais recentes primeiro; sem filtro, lista o job atual. Pagina com `limit` (padrão 20) e `offset`; o `content` traz `items`, `total` e `next_offset`. Como o `offset` reflete o estado de cada chamada, mudanças entre páginas podem deslocar itens. |
| `cancel_task` | Cancela uma delegação em execução (apenas quem delegou, ou o humano). |
| `list_jobs` | Lista jobs, mais recentes primeiro. Pagina com `limit` (padrão 20) e `offset`; o `content` traz `items`, `total` e `next_offset`, e `truncated` indica que há página seguinte. Como o `offset` reflete o estado de cada chamada, mudanças entre páginas podem deslocar itens. |
| `get_job` | Obtém detalhes de job. |
| `list_agents` | Lista os agentes ativos na sessão atual. |
| `search_web` | Pesquisa web via DuckDuckGo Lite. |
| `fetch_webpage` | Busca URL e extrai texto. |
| `write_todos` | Cria/atualiza TODOs da sessão. |
| `list_todos` | Lista TODOs da sessão. |
| `save_memory` | Salva/atualiza entrada estruturada da memória do workspace. |
| `retrieve_memory` | Recupera memória do workspace por namespace, key, prefixo ou tags. |
| `update_shared_state` | Atualiza o shared state da sessão. |
| `ask_user` | Faz uma pergunta ao usuário humano e aguarda resposta. |
| `delegate_task` | Delega tarefa a um agente escolhido pelo chamador, sem fila nem revisão. |
| `search_tools` | Habilita ferramentas diferidas sob demanda (ver seção abaixo). |

### Deferral de schemas e `search_tools`

O catálogo completo (~67 tools) custa dezenas de milhares de caracteres por requisição e degrada a seleção de ferramenta em modelos de contexto curto. Com deferral ativo, o agente recebe apenas o **conjunto essencial** com schema completo (`read_file`, `list_files`, `grep_search`, `write_file`, `replace_text`, `apply_patch`, `run_shell`, `ask_user`) mais a tool `search_tools`, cuja descrição carrega um catálogo de uma linha por ferramenta diferida. Ao chamar `search_tools` (por `names` exatos e/ou `query`), o agente recebe os schemas completos e as tools ficam habilitadas para os próximos passos.

Modos via `ToolRuntimeConfig.tool_deferral`:

- `off` — comportamento histórico, catálogo completo em toda requisição.
- `api` (padrão) — ativo nos drivers que montam a própria requisição (`openai_compat` e drivers cloud, que herdam o mesmo loop de tool calling). O set de habilitadas é local ao run; o hop seguinte à chamada de `search_tools` já envia os schemas habilitados.
- `all` — estende às conexões MCP: `tools/list` devolve a visão filtrada, o estado da conexão acumula habilitações e o servidor emite `notifications/tools/list_changed` após cada `search_tools` bem-sucedido. Exige cliente que refaça o `tools/list` (o Claude Code honra a notificação; verifique outros CLIs antes de ativar).

Override por conexão MCP: o prelude autenticado aceita `quimera_tool_deferral: "on"|"off"` (env `QUIMERA_MCP_TOOL_DEFERRAL` no proxy stdio), permitindo testar o deferral num único agente CLI sem mudar o modo global. O override é exclusivo do socket; via HTTP vale o modo global da config.

No transporte HTTP, a notificação `list_changed` só é emitida quando existe canal para entregá-la (socket ou sessão com SSE). Em POST com resposta JSON pura o servidor a suprime — o body do `tools/call` permanece um único objeto JSON — e o cliente deve refazer o `tools/list` após `search_tools`. As habilitações ficam no estado da sessão HTTP e persistem entre requests da mesma `MCP-Session-Id`.

O deferral é **filtro de apresentação, não fronteira de segurança**: allowlist, denylist, policy e capabilities continuam aplicadas antes do filtro, e uma tool diferida continua executável por nome via `tools/call`. Em modos com `allowed_tools` (ex.: debate) que não incluam `search_tools`, o deferral se desativa sozinho e a visão volta ao catálogo filtrado completo.

## Política de segurança

O runtime usa `ToolRuntimeConfig` para definir:

- raiz do workspace e raízes de leitura permitidas;
- timeout de comandos;
- limite de output, leitura de arquivo e resultados de busca;
- exigência de aprovação para mutações;
- allowlist de comandos shell comuns;
- denylist para padrões perigosos como `rm -rf`, `sudo`, `shutdown`, `mkfs`, `dd` e permissões recursivas arriscadas.

### Leitura antes de editar

Por padrão, `read_before_edit="enforce"` impede que um agente altere conteúdo
que não observou no run atual. Uma chamada bem-sucedida de `read_file`, mesmo
com intervalo parcial ou conteúdo truncado, registra o fingerprint do arquivo
no escopo confiável do `run_id`; `grep_search` não conta como leitura.

`replace_text`, overwrite e append de `write_file` sobre arquivo existente,
remoção efetiva e operações Update ou Delete de `apply_patch` consultam esse
registro. Se não houver leitura, a
tool retorna `data.reason="not_read"`. Se tamanho, timestamps ou identidade do
arquivo mudaram desde a leitura — por exemplo, após edição de outro agente — a
tool retorna `data.reason="stale"` e exige nova leitura. Edições próprias
atualizam o fingerprint, permitindo uma sequência de alterações no mesmo run.
O `apply_patch` verifica todas as leituras antes de executar a primeira
operação, evitando aplicar parcialmente um Add antes de descobrir um Update
não autorizado.

Criação de arquivo novo (incluindo append que cria o arquivo), dry-run de
`remove_file` e Add File de patch são isentos. Os modos alternativos `warn` e `off` permitem rollout ou
diagnóstico; `warn` executa a operação e inclui o aviso no resultado. O ledger
é thread-safe e limitado por LRU, mas não substitui file locking: ele reduz a
janela de corrida ao instante entre a checagem e a escrita. Mutações feitas por
shell (`sed`, redirecionamento etc.) continuam fora desse mecanismo e seguem a
policy/aprovação própria do shell.

No MCP via HTTP, o escopo do ledger segue o `run_id` confiável da conexão:
sessões (streamable com `MCP-Session-Id` ou SSE legado) mantêm o mesmo
`run_id` entre requests, e agentes Quimera propagam o próprio run pelo header
`X-Quimera-Run` — o ledger é compartilhado com os demais transportes do
agente. Um POST stateless (sem sessão nem header) recebe `run_id` novo a cada
request: sob `enforce`, o `read_file` de um request não habilita o
`write_file` do seguinte. Clientes HTTP que editam arquivos devem usar sessão
ou `X-Quimera-Run`.

## Aprovação

Ferramentas de mutação podem exigir aprovação. Na app interativa, `/approve` libera a próxima mutação e `/approve-all` muda o comportamento para autoaprovação. Em execução não interativa ou MCP standalone, o handler de aprovação pode ser configurado pelo runtime.

## Cross-MCP e `delegate_task`

A ferramenta `delegate_task` permite que um agente delegue uma tarefa a outro agente do pool. Ela é útil para dividir trabalho por especialidade: arquitetura para Gemini/Claude, edição para Codex/OpenCode, revisão para agentes fortes em review. O resultado entra no fluxo da sessão e pode ser usado como evidência ou contexto para a resposta final.

Cada delegação executa em um `AgentClient` isolado criado por chamada (dispatch de background), com cancel_event próprio: o agente delegado nunca interfere na execução ativa do agente que delegou, e delegações concorrentes não corrompem estado uma da outra. Cancelar o fluxo principal (ESC/Ctrl+C) também cancela as delegações em andamento. O client isolado herda o comportamento de pausa de idle timeout durante tools longas e o supervisor de processos da sessão, garantindo que subprocessos delegados sejam encerrados no shutdown.

## OAuth 2.1 no MCP HTTP

O Quimera embute um Authorization Server completo no próprio servidor MCP HTTP. Nenhum serviço externo nem banco é necessário. A dependência Python `cryptography` só é exigida se você optar por criptografar o arquivo de persistência do store (ver [Persistência do store](#persistencia-do-store)).

### Ligar em um comando

```bash
quimera --mcp-http
```

Isso é suficiente para um cliente MCP OAuth-aware (Claude, Cursor, ChatGPT tunnel-client) conectar sozinho: ele descobre o servidor por RFC 9728, registra-se dinamicamente por RFC 7591, abre a tela de consentimento no navegador e recebe o token. Não há `client_id` para copiar nem arquivo para editar.

A flag vale só para esta sessão. Para o servidor subir sempre com o workspace,
use **Ativar** no MCP Hub (ver [Servidor HTTP pelo Hub](#servidor-http-pelo-hub)).
Depois do consentimento, o client ainda precisa ser liberado, neste workspace ou
em todos, na aba **Clientes** do Hub; até lá, as chamadas MCP dele recebem `403` (ver
[Clients OAuth no Hub](#clients-oauth-no-hub)).

### Endpoints

| Endpoint | RFC | Descrição |
|---|---|---|
| `GET /.well-known/oauth-protected-resource[/mcp]` | RFC 9728 | Declara `/mcp` como recurso protegido e aponta o Authorization Server. |
| `GET /.well-known/oauth-authorization-server` | RFC 8414 | Metadados do AS: endpoints, grants, escopos e PKCE. |
| `GET /oauth/authorize` | RFC 6749 | Tela de consentimento (HTML autocontido). |
| `POST /oauth/authorize` | — | Decisão do usuário (autorizar/negar). |
| `POST /oauth/token` | RFC 6749 | `authorization_code`, `refresh_token`, `client_credentials`. |
| `POST /oauth/register` | RFC 7591 | Registro dinâmico de clients. |
| `POST /oauth/revoke` | RFC 7009 | Revogação de access/refresh token. |
| `POST /oauth/introspect` | RFC 7662 | Introspecção restrita ao client autenticado. |

Os dois endpoints de discovery são **públicos** (não exigem `Authorization`) e não expõem tokens ou segredos. Ao habilitar o HTTP, por `--mcp-http` ou pelo MCP Hub, o Authorization Server OAuth já é iniciado automaticamente.

Requisições não autenticadas em `/mcp` respondem `401` com `WWW-Authenticate` contendo `resource_metadata`, que é o gatilho da auto-descoberta do cliente.

### Garantias do fluxo

- **PKCE `S256` obrigatório** — `plain` só é aceito se `require_pkce=False`.
- **Código de uso único**, com TTL de 5 minutos.
- **Refresh token rotativo**: o anterior é invalidado a cada renovação e não pode ampliar o escopo original.
- **Redirect URI** validado por igualdade exata; portas efêmeras de loopback são aceitas (RFC 8252). `http://` só é permitido em loopback.
- **Audience binding** via parâmetro `resource` (RFC 8707).
- Access tokens são opacos e, enquanto válidos, são persistidos junto com clients dinâmicos e refresh tokens. Reiniciar o servidor não revoga uma autorização ainda válida; tokens expirados ou revogados não são restaurados — ver [Persistência do store](#persistencia-do-store).

### Escopos e perfis de ferramentas

O escopo concedido pode **restringir** o perfil de tools abaixo do configurado em `--mcp-http-allow-tools` ou em **Configurar** no MCP Hub (nunca ampliá-lo):

| Escopo | Efeito |
|---|---|
| `mcp` | Herda o perfil configurado no servidor (padrão). |
| `mcp:read-local` | Leitura local, sem acesso à rede. |
| `mcp:read` | Leitura local + `search_web`/`fetch_webpage`. |
| `mcp:agent` | Leitura, `replace_text`, git e `delegate_task`. |
| `mcp:all` | Todas as tools publicadas pelo transporte. |

As tools fora do escopo desaparecem de `tools/list` e são recusadas em `tools/call`.

### Opções de configuração

| Flag | Variável de ambiente | Efeito |
|---|---|---|
| `--mcp-oauth-issuer URL` | `QUIMERA_MCP_OAUTH_ISSUER` | URL pública do issuer (necessária atrás de proxy/túnel). |
| `--mcp-oauth-client ID[:SECRET]` | `QUIMERA_MCP_OAUTH_CLIENTS` | Client estático; com `SECRET` habilita `client_credentials`. |
| `--mcp-oauth-redirect-uri URI` | `QUIMERA_MCP_OAUTH_REDIRECT_URIS` | Redirects permitidos aos clients estáticos. |
| `--mcp-oauth-passcode-env VAR` | `QUIMERA_MCP_OAUTH_PASSCODE` | Código exigido na tela de consentimento. |
| `--mcp-oauth-auto-approve` | `QUIMERA_MCP_OAUTH_AUTO_APPROVE=1` | Dispensa o consentimento (só desenvolvimento local). |
| `--mcp-oauth-no-register` | `QUIMERA_MCP_OAUTH_ALLOW_REGISTER=0` | Desliga RFC 7591; exige clients estáticos. |
| `--mcp-oauth-store PATH` | `QUIMERA_MCP_OAUTH_STORE` | Arquivo JSON do estado OAuth persistente. |
| — | `QUIMERA_MCP_OAUTH_STORE_KEY` | Passphrase para criptografar o store em disco (Fernet). |
| — | `QUIMERA_MCP_OAUTH_ACCESS_TTL` | TTL do access token (padrão `3600`). |
| — | `QUIMERA_MCP_OAUTH_REFRESH_TTL` | TTL do refresh token (padrão 30 dias). |

Flags têm precedência sobre o ambiente. `--mcp-oauth-passcode-env` aponta por padrão para `QUIMERA_MCP_OAUTH_PASSCODE`: se a variável estiver definida, o consentimento passa a exigir o código; caso contrário, basta clicar em **Autorizar**. Um passcode configurado tem precedência sobre `--mcp-oauth-auto-approve`.

### Persistência do store

O Authorization Server grava em disco clients registrados dinamicamente, access tokens ainda válidos e refresh tokens. Códigos de autorização e pedidos de consentimento em andamento continuam voláteis.

| Aspecto | Comportamento |
|---|---|
| Caminho padrão | `<base_dir>/state/mcp-server.json` (global do app, ex.: `~/.local/share/quimera/state/`; ou `--mcp-oauth-store` / `QUIMERA_MCP_OAUTH_STORE`) |
| Permissões | `0600` após cada gravação atômica |
| Sem `QUIMERA_MCP_OAUTH_STORE_KEY` | JSON em **texto claro**: `client_secret`, access tokens e refresh tokens são legíveis no arquivo |
| Com `QUIMERA_MCP_OAUTH_STORE_KEY` | Payload criptografado com Fernet (prefixo `quimera-oauth-fernet:v1:`); a chave é derivada da passphrase via PBKDF2-SHA256 |
| Dependência | Extra opcional `oauth-store` (`cryptography>=42`). Sem o pacote, a chave é ignorada e o store permanece em claro, com warning no log |
| Store cifrado sem a chave correta | Load vazio (não quebra o servidor; clients/refresh precisam ser recriados) |
| Migração | Arquivo antigo em claro continua legível; na próxima gravação com a chave definida ele é regravado já criptografado |

**Uso recomendado** quando o diretório global do app (`~/.local/share/quimera`) pode ser copiado, sincronizado ou acessado por outros usuários do host:

```bash
pip install 'quimera[oauth-store]'   # ou: pip install cryptography
export QUIMERA_MCP_OAUTH_STORE_KEY='passphrase-longa-e-secreta'
quimera --mcp-http
```

Em uso estritamente local (loopback, disco privado, um único operador), o modo em claro com `0600` costuma ser suficiente. Em qualquer exposição além da máquina local, combine store cifrado com passcode de consentimento e, se possível, `--mcp-oauth-no-register`.

### Exposição pública com túnel

Atrás de proxy, o issuer precisa ser a URL HTTPS externa. Duas formas:

```bash
# 1. Explícita (recomendada)
quimera --mcp-http --mcp-oauth-issuer https://quimera.exemplo.dev

# 2. Automática, se o proxy enviar X-Forwarded-Proto e X-Forwarded-Host
quimera --mcp-http
```

Com exposição pública, defina também `QUIMERA_MCP_OAUTH_PASSCODE` — sem ele, qualquer um que alcance a tela de consentimento pode conceder acesso ao workspace.

### Acesso máquina-a-máquina

Para scripts e CI, use um client confidencial com `client_credentials`:

```bash
quimera --mcp-http --mcp-oauth-client ci-runner:$CI_SECRET

curl -s -X POST http://127.0.0.1:9090/oauth/token \
  -d grant_type=client_credentials \
  -d client_id=ci-runner \
  -d client_secret="$CI_SECRET" \
  -d scope=mcp:read-local
```

O `access_token` retornado vai em `Authorization: Bearer <token>` nas chamadas a `/mcp`.

## ChatGPT Secure MCP Tunnel via HTTP

Clientes OAuth-aware como o `tunnel-client` da OpenAI usam o fluxo OAuth publicado pelo próprio servidor HTTP.

### Configuração do servidor HTTP

Inicie o Quimera com HTTP MCP habilitado e o conjunto de ferramentas `agent`:

```bash
quimera --mcp-http --mcp-port 9095 --mcp-http-allow-tools agent
```

O conjunto `agent` publica apenas:
- `list_files`, `read_file`, `grep_search`, `inspect_symbols`, `list_tasks`, `list_jobs`, `get_job`, `retrieve_memory`, `list_todos` (somente leitura local)
- `get_git_status`, `get_git_log`, `get_git_diff`, `list_git_branches`, `fetch_git_remote` (git somente leitura)
- `search_web`, `fetch_webpage` (leitura de rede)
- `create_task`, `delegate_task`, `cancel_task`, `list_agents` (tasks e delegação para agentes do pool)
- `replace_text`, `save_memory` e git de mutação (`stage_git_files`, `create_git_commit`, `checkout_git_branch`, `push_git_commits`), sujeitos a aprovação

Ferramentas de escrita ampla e shell (`run_shell`, `write_file`, `apply_patch`, `remove_file`, `exec_command`) **não são expostas** por esse conjunto.

### Validação

```bash
# Checar endpoints de discovery
curl -i http://127.0.0.1:9095/.well-known/oauth-protected-resource/mcp
curl -i http://127.0.0.1:9095/.well-known/oauth-authorization-server

# Verificar saúde do servidor
curl http://127.0.0.1:9095/health
```

### Autenticação

O cliente descobre o Authorization Server, conclui o fluxo OAuth e envia o access token resultante em `Authorization: Bearer <token>`. Tokens estáticos e o header legado `X-Quimera-MCP-Token` não são aceitos pelo transporte HTTP.
