# Tasks, roteamento e review

## Criar uma task

No chat:

```text
/task implemente cache no parser e rode os testes relacionados
```

O Quimera:

1. extrai a descrição;
2. classifica o tipo de task;
3. escolhe um agente elegível considerando capacidades e carga;
4. grava a task em SQLite no workspace;
5. acorda executores em background;
6. atualiza `shared_state` com visão das tasks.

## Tipos de task

| Tipo | Exemplos de palavras-chave |
|---|---|
| `code_edit` | corrija, implemente, edite, refatore, altere, modifique |
| `bug_investigation` | investigue, erro, falha, bug, quebrou, não funciona |
| `test_execution` | execute testes, rode pytest, rodar testes |
| `code_review` | revise, review, code review, inspecione |
| `architecture` | arquitetura, design, protocolo, estratégia |
| `documentation` | documente, README, documentação, docs |
| `general` | fallback quando nenhuma heurística casa |

A classificação também infere complexidade, necessidade de tools, necessidade de edição e nível de risco.

## Scoring de roteamento

Para cada profile elegível, o roteador calcula um score base:

- tier maior soma pontos;
- tipo preferido soma pontos;
- tipo evitado subtrai pontos;
- suporte a edição, longo contexto e tools soma conforme o tipo;
- confiabilidade de tool impacta `test_execution` e `bug_investigation`;
- capacidades específicas (`code_editing`, `bug_investigation`, `documentation`, `architecture` etc.) dão boosts.

Depois aplica balanceamento de carga:

```text
effective_score = base_score - total_de_tarefas_abertas_do_agente
```

As tarefas abertas consideradas são `pending` e `in_progress`. A fórmula
é aplicada pelo roteador de tasks; não deve ser confundida com políticas de
elegibilidade ou disponibilidade do pool.

## Estados da task

| Estado | Significado |
|---|---|
| `pending` | Criada e aguardando execução ou claim. |
| `approved` | Aprovada explicitamente e pronta para execução. |
| `in_progress` | Reservada por um executor. |
| `pending_review` | Execução terminou e aguarda revisão. |
| `reviewing` | Um revisor assumiu a avaliação. |
| `completed` | Concluída com sucesso. |
| `failed` | Falhou sem requeue aplicável. |
| `rejected` | Rejeitada antes ou durante fluxo de aprovação. |
| `proposed` | Proposta aguardando aceite, usada em fluxos compatíveis. |

As transições válidas são controladas centralmente para evitar estados inválidos.

## Review cruzado

Quando há agentes elegíveis além do executor, o Quimera pode selecionar um revisor operacional. A política evita self-review comparando nomes, prefixos e aliases. Se o review falhar e ainda houver candidato, a task pode voltar para `pending` com o agente falho registrado para não repetir a mesma atribuição.

## Failover

Uma task pode ser reatribuída quando:

- o agente executor falhou;
- há outro agente ativo elegível;
- o repositório confirma que a task ainda pode ser assumida por outro candidato.

O histórico de agentes falhos fica na própria task, junto com contador de tentativas.

A disponibilidade é distinta da associação ao pool. Um agente suspenso continua
membro do pool, mas não reivindica tasks nem reviews enquanto durar a suspensão.
O `AgentFailureTracker` suspende após duas falhas comuns consecutivas; o primeiro
prazo é de 5 min e dobra a cada suspensão consecutiva (10, 20, 40 min, teto de
1 h). Um sucesso zera a sequência. Rate limit do provedor é tratado separadamente:
suspende imediatamente, sem esperar duas falhas e sem incrementar o contador de
falhas consecutivas. Quando há `Retry-After`, o prazo respeita o valor informado,
limitado entre 5 s e 1 h; sem prazo válido, usa o backoff escalonado.

A ferramenta MCP `list_agents` continua listando os membros suspensos e inclui
`available: false`, `retry_after_s` (quando conhecido) e `reason`. Para agentes
disponíveis, o campo `available` é omitido. O prefixo explícito de um agente
suspenso ainda pode ser usado no chat; a suspensão afeta a disponibilidade para
roteamento e claims, não remove a conexão nem o membro do pool.

Quando um worker termina uma execução ou um review, todos os executores são acordados: o review de outro agente e o requeue após falha passam a ser reivindicados na hora, em vez de esperar o próximo poll (5 s).

## Inspecionar tasks por ferramenta

Agentes com MCP podem chamar:

- `create_task` para criar uma task pelo mesmo fluxo do `/task` (roteador + revisão por outro agente);
- `delegate_task` para delegar a um agente escolhido, sem fila nem revisão;
- `rate_delegation` para avaliar explicitamente, de 1 a 5 estrelas, uma etapa concluída que você delegou; informe `task_id` e `step_index` (zero-based; padrão `0`);
- `list_tasks` para filtrar tasks, mais recentes primeiro (sem filtro, lista o job atual); pagina com `limit`/`offset` e devolve `items`, `total` e `next_offset`;
- `cancel_task` para cancelar uma delegação em execução (só quem delegou, ou o humano);
- `list_jobs` para listar jobs de sessão, mais recentes primeiro; pagina com `limit` (padrão 20) e `offset` e devolve `items`, `total` e `next_offset`;
- `get_job` para detalhes de um job.

As listagens paginadas usam `offset` sobre o estado lido em cada chamada. Se jobs ou tasks forem criados/atualizados enquanto um agente percorre várias páginas, itens podem mudar de posição; use `next_offset` como continuação operacional e confira `next_offset=null` para saber que chegou ao fim daquele percurso.

## Avaliações de execução dos agentes

A avaliação é uma ação explícita do agente que delegou, depois de examinar o resultado. A conclusão da task e a aprovação de um review não geram nota automaticamente. Em delegações com vários passos, cada etapa bem-sucedida pode receber uma avaliação independente pelo seu `step_index`; o executor efetivo é registrado, inclusive quando houve fallback.

`rate_delegation` aceita notas inteiras de 1 a 5. Somente o agente identificado pelo contexto confiável como delegador pode avaliar a task, e somente depois de concluída. Reenviar a avaliação da mesma etapa corrige a nota existente, sem criar uma observação adicional.

`list_agents` apresenta `ratings` quando houver dados, agrupados por tipo de task e contribuição, com média aritmética e quantidade de avaliações. A ausência de `ratings` significa que ainda não há observações; não equivale a nota zero. As notas medem execução e não são misturadas com qualidade de revisão.

No prompt, o Quimera injeta uma visão resumida das tasks abertas e resultados concluídos quando disponível.
