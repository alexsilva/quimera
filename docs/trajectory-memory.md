# Memória de trajetória

A memória de trajetória mantém um registro operacional limitado durante uma única execução de agente. Ela complementa a compactação do histórico de ferramentas: o histórico preserva pares recentes e o ledger registra chamadas removidas; a trajetória conserva fatos curtos que ainda ajudam a orientar os próximos passos.

## Escopo e ciclo de vida

- Uma instância de `TrajectoryManager` é criada por invocation no `ToolCallingDriver`.
- OpenAICompatDriver e CloudDriver compartilham a mesma implementação.
- A memória é volátil e liberada ao fim do run. Não substitui `SessionSummarizer`, `ContextManager` nem `WorkspaceMemoryStore`.
- Sem `context_window` declarada, a mensagem de trajetória não é injetada e o comportamento anterior é preservado.
- Não há chamada de LLM para resumir a própria trajetória.

## Eventos

`ToolResult.trajectory_events` permite que a ferramenta emissora registre semântica confirmada, sem o manager tentar deduzi-la a partir do nome da ferramenta.

`TrajectoryEvent` possui:
- `category`: `discovery`, `decision`, `state` ou `outcome`;
- `description`: fato curto e autossuficiente;
- `retention`: `critical`, `relevant` ou `operational`.

O manager também registra automaticamente metadados factuais de cada resultado: ferramenta, sucesso/falha, tipo e hint de erro, exit code, duração e truncamento. Conteúdo integral, `data` e `content_blocks` não são copiados para a trajetória.

### Emissores integrados

- `search_tools`: descoberta de ferramentas diferidas efetivamente habilitadas.
- `update_shared_state`: alteração de estado, decisões (`decisions`) e evidências (`evidence`) fornecidas explicitamente pelo agente.
- `write_todos`: atualização do plano de trabalho e seus totais de estado.
- `delegate_task`: início ou conclusão confirmada da delegação, agentes envolvidos e identificador da task quando disponível.

Outros componentes podem emitir `TrajectoryEvent` ao produzir um `ToolResult`. Decisões internas do modelo não são inferidas; precisam ser declaradas por um emissor confiável.

## Retenção e degradação

- Rastros são limitados por quantidade e caracteres.
- Ao exceder a quantidade, descartam-se primeiro rastros operacionais antigos, depois relevantes e, por último, críticos.
- Sob pressão de caracteres, ações operacionais são compactadas e removidas antes de eventos relevantes; eventos críticos cedem por último.
- A mensagem é contabilizada pelo `TokenCounter` junto das instruções efêmeras.
- Se a requisição não couber, o manager degrada seus rastros e recalcula. Nunca trunca a solicitação atual nem instruções protegidas para forçar o encaixe.
- Se o contexto protegido continuar inviável após esgotar a trajetória, o driver mantém o erro explícito de contexto.

## Limites conhecidos

A trajetória é uma memória factual, não um mecanismo de raciocínio ou de persistência entre sessões. Ela não substitui o ledger de chamadas removidas e não armazena referências recuperáveis para conteúdos integrais já descartados. A margem futura continua sendo tratada pelo orçamento existente; não há predição baseada em telemetria longitudinal nesta versão.

## Testes

`tests/test_trajectory_manager.py` cobre fatos de ferramentas, eventos semânticos, prioridades de retenção, limites, degradação, proteção do presente e longevidade sintética de centenas de hops. Os testes de OpenAICompatDriver e CloudDriver cobrem a integração compartilhada.
