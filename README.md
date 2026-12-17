# A Ponte: um agente A2A com MCP por dentro

Entrega do desafio do módulo *Desenvolvimento de Agentes com IA*. São dois processos separados, ambos em Python e com os SDKs oficiais:

| Processo | Arquivo | Porta | Papel |
|---|---|---|---|
| Servidor MCP `central-de-salas` | [servidor-mcp/servidor.py](servidor-mcp/servidor.py) | 7301, `/mcp` | Streamable HTTP na revisão 2026-07-28: 3 tools, 1 resource e o ciclo de MRTR em `reservar_sala` |
| Agente `Central de Salas` | [agente/agente.py](agente/agente.py) | 7300, `/a2a` e `/.well-known/agent-card.json` | Host MCP por dentro e servidor A2A v1.0 (JSON-RPC) por fora |

Stack, com as versões travadas no [pyproject.toml](pyproject.toml) e todas as dependências transitivas no [uv.lock](uv.lock):

- `mcp==2.3.0`: SDK oficial do MCP v2. O servidor usa `MCPServer` e o agente usa `mcp.client.Client`.
- `a2a-sdk[http-server]==1.4.1`: SDK oficial do A2A v1.0. O agente usa `AgentExecutor`, `DefaultRequestHandler` e as rotas JSON-RPC e do card.
- Nenhum SDK de provedor de LLM. O agente decide por regra e não usa modelo.

`dados/`, `validador/` e `exemplos/` não foram alterados.

---

## Como rodar

Pré-requisitos: Python 3.10 ou superior e [uv](https://docs.astral.sh/uv/). Testei em um clone limpo com Python 3.10 e com 3.12.

### 1. Instalar as dependências

```bash
git clone https://github.com/michelspirlandeli/desafio-a2a-com-mcp.git
cd desafio-a2a-com-mcp
uv sync
```

<details>
<summary>Sem uv (pip)</summary>

```bash
python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install .
# Nos comandos abaixo, troque "uv run python" por "python".
```
</details>

### 2. Gerar a chave de integridade do `requestState`

O servidor MCP **não sobe** sem `REQUEST_STATE_SECRET`, que precisa ter no mínimo 32 bytes. A chave não está no código nem no repositório. Gere a sua:

```bash
python3 -c "import secrets; print(secrets.token_hex(32))"
```

Exporte o valor no terminal do servidor MCP:

```bash
export REQUEST_STATE_SECRET=<valor gerado>            # bash/zsh
$env:REQUEST_STATE_SECRET = "<valor gerado>"          # PowerShell
```

Ao reiniciar o servidor MCP, use **o mesmo valor**. É isso que permite que um `requestState` emitido antes do restart continue válido depois dele. Com uma chave nova, o estado antigo é rejeitado com -32602, e esse também é o comportamento correto.

### 3. Subir os dois processos (um terminal para cada)

```bash
# Terminal 1: servidor MCP (os logs saem no stderr)
uv run python servidor-mcp/servidor.py

# Terminal 2: agente
uv run python agente/agente.py
```

A ordem de subida não importa, porque o agente só conecta no MCP quando chega a primeira Task. Variáveis opcionais, com os valores padrão entre parênteses: `MCP_PORT` (7301), `AGENTE_PORT` (7300), `MCP_URL` (`http://127.0.0.1:7301/mcp`), `AGENTE_URL` (`http://127.0.0.1:7300`, usada no card) e `REQUEST_STATE_TTL` (600 segundos).

### 4. Rodar o validador

Com os dois processos **recém-iniciados**:

```bash
python3 validador/validar.py --agente http://localhost:7300 --mcp http://localhost:7301
```

### 5. Conferências manuais do fluxo do avaliador

```bash
# Agent Card
curl -s http://localhost:7300/.well-known/agent-card.json

# Passo 7: sala ocupada, a Task pausa com "alternativas: sala-fusca, sala-mirante"
curl -s http://localhost:7300/a2a -H 'Content-Type: application/json' \
  -H 'traceparent: 00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01' \
  -d '{"jsonrpc":"2.0","id":1,"method":"SendMessage","params":{"message":{"messageId":"m1","role":"ROLE_USER","parts":[{"text":"reservar sala=sala-garagem inicio=2026-11-03T14:00:00-03:00 fim=2026-11-03T15:00:00-03:00 responsavel=Marty"}]}}}'

# Passo 8: continuação (troque <TASK_ID>) e GetTask
curl -s http://localhost:7300/a2a -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":2,"method":"SendMessage","params":{"message":{"messageId":"m2","role":"ROLE_USER","parts":[{"text":"escolha=sala-mirante"}],"taskId":"<TASK_ID>"}}}'
curl -s http://localhost:7300/a2a -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":3,"method":"GetTask","params":{"id":"<TASK_ID>"}}'
```

O que aparece no stderr do servidor MCP, uma linha por request:

```
INFO central-de-salas request method=tools/list id=1 name= traceparent=00-<trace-id do validador>-6d17287b4ea7b198-01 clientCapabilities={"elicitation":{"form":{}}} headers={"mcp-protocol-version":"2026-07-28","mcp-method":"tools/list"}
INFO central-de-salas request method=resources/read id=2 name=politica://uso traceparent=00-<trace-id>-2a265f65eed9f6f2-01 ...
INFO central-de-salas request method=tools/call id=5 name=reservar_sala traceparent=00-<trace-id>-530ec13c86e649e0-01 ... headers={...,"mcp-name":"reservar_sala"}
INFO central-de-salas response id=5 resultType=input_required
INFO central-de-salas request method=tools/call id=6 name=reservar_sala traceparent=00-<trace-id>-bfb9f7e54d7350d4-01 ... retry=sim
INFO central-de-salas response id=6 resultType=complete
```

- O `tools/list` do agente (id 1) vem antes do primeiro `tools/call`.
- O trace-id é o mesmo que o cliente A2A mandou no header, e o span-id é novo a cada request.
- O par `input_required`/retry de uma mesma Task usa ids diferentes (5 e 6), e o retry é marcado com `retry=sim`.
- O log também mostra as `clientCapabilities` e os headers espelhados que o agente envia em cada request.

---

## Onde a ponte acontece

Tudo acontece no executor A2A do agente, a classe `ExecutorDeReserva` em [agente/agente.py](agente/agente.py).

**Ida (MCP → A2A).** O agente chama `reservar_sala` com o cliente oficial do MCP em modo cru: `client.session.call_tool(..., allow_input_required=True)`, em `HostMCP.chamar` ([agente/agente.py:169](agente/agente.py#L169)). Nesse modo o SDK não roda o driver automático de MRTR e não chama nenhum callback de elicitation. O `InputRequiredResult` volta intacto para o agente. Em `_tratar_resultado` ([agente/agente.py:396](agente/agente.py#L396)), o agente extrai do `requestedSchema` a chave do `inputRequests` e o `enum`, e guarda em `PAUSAS[task_id]` ([agente/agente.py:406](agente/agente.py#L406)) um objeto `Pausa` com a tool, os argumentos, a chave, as opções, o trace e o `requestState` opaco. Em seguida publica `TASK_STATE_INPUT_REQUIRED` com a mensagem exata `alternativas: <ids>` e devolve o controle ao cliente A2A, sem ficar esperando.

**Volta (A2A → MCP).** Um `SendMessage` com `taskId` e o texto `escolha=<id>` chega em `_continuar` ([agente/agente.py:349](agente/agente.py#L349)). Uma escolha fora do `enum` mantém a Task em `INPUT_REQUIRED` com a mesma linha de alternativas. Uma escolha válida vira `ElicitResult(action="accept", content={"sala": ...})`, e `recusar` vira `action="decline"`. O agente então repete o mesmo `tools/call` levando `inputResponses` com a mesma chave e o `requestState` ecoado sem modificação ([agente/agente.py:365-373](agente/agente.py#L365-L373)). Como é um request novo do cliente MCP, o id JSON-RPC é novo. O resultado vira `COMPLETED` (com o artifact `reserva`), `CANCELED` (na recusa) ou `FAILED` (em `isError` ou erro de protocolo).

No servidor, o lado oposto da ponte está em `reservar_sala` ([servidor-mcp/servidor.py:327](servidor-mcp/servidor.py#L327)). Quando há conflito, `_perguntar` ([servidor-mcp/servidor.py:268](servidor-mcp/servidor.py#L268)) termina a resposta com `InputRequiredResult`, sem abrir um canal de volta para o cliente. No retry, a tool lê o pedido de dentro do `requestState` verificado, e não dos argumentos reenviados.

---

## Decisões técnicas

### Como o `requestState` é protegido e por quanto tempo vale

- **Utilitário do SDK, sem criptografia própria.** O servidor usa `RequestStateSecurity(keys=[REQUEST_STATE_SECRET], ttl=600)` ([servidor-mcp/servidor.py:191](servidor-mcp/servidor.py#L191)). O `RequestStateBoundary` do SDK sela todo `requestState` que sai e verifica todo `requestState` que volta, antes de qualquer handler rodar.
- **AES-256-GCM.** A chave AES é derivada do segredo por HKDF-SHA256, e o token tem o formato `v1.<kid|nonce|ciphertext|tag>`. Além da integridade exigida pelo enunciado, o conteúdo também fica cifrado, o que era opcional. Trocar um único caractere invalida a tag GCM, e a resposta é -32602 `Invalid or expired requestState`. O motivo real (`seal`, `expired`, `request binding`) vai só para o log do servidor.
- **Claims selados junto com o estado:** `iat`, `exp` (emissão + **10 minutos**, dentro da faixa de 5 a 30), método (`tools/call`), nome da tool, digest SHA-256 dos argumentos e `aud` (o nome do servidor). Um retry com argumentos diferentes dos selados falha na verificação de `request binding` e é rejeitado com -32602.
- **Segunda trava contra argumentos adulterados.** No retry, a tool reconstrói o pedido a partir do estado selado (`{"v":1,"pedido":{...},"opcoes":[...]}`) e ignora os argumentos reenviados. A sala escolhida precisa estar entre as `opcoes` seladas.
- **Nada fica em memória entre as rodadas.** Tudo o que o retry precisa viaja no token, e a chave vem do ambiente. Por isso um retry funciona mesmo depois de o processo do servidor ser reiniciado. Testei assim: o `requestState` emitido antes do restart concluiu a reserva depois dele.
- **Segredo.** Vem só de `REQUEST_STATE_SECRET`. O servidor aborta na subida se o valor faltar ou tiver menos de 32 bytes ([servidor-mcp/servidor.py:53](servidor-mcp/servidor.py#L53)).

### Onde fica o estado das Tasks

- **Tasks A2A** (id, contextId, status, history e artifacts) ficam no `InMemoryTaskStore` do `a2a-sdk`. É o SDK que recusa `SendMessage` para Task em estado terminal e que responde `GetTask`.
- **Pausas da ponte** ficam no dicionário `PAUSAS`, indexado pelo id da Task, no processo do agente. É lá que o `requestState` fica guardado. Ele nunca é aberto, interpretado nem reconstruído pelo agente, e nunca entra em card, artifact, mensagem ou log (o log registra só o tamanho). Como cada Task tem a sua entrada, duas Tasks pausadas ao mesmo tempo não trocam de estado.
- As reservas ficam em memória no servidor MCP e não sobrevivem a um restart, como o enunciado permite.

### Outras decisões

- **MRTR explícito, sem `Resolve`/`Elicit`.** O SDK oferece resolvers (`Resolve(fn)` + `Elicit`) que geram o `input_required` sozinhos, e a primeira versão desta entrega usava esse caminho. Só que o resolver roda de novo no retry e só aceita a resposta se a pergunta renderizada for idêntica à original (`mcp/server/mcpserver/resolve.py`, `_fulfil`: *"Discarding the answer for resolver %r: the question changed since it was asked"*). Depois de um restart, as reservas em memória somem, as alternativas recalculadas mudam e o servidor pergunta de novo em vez de concluir. Isso quebrava o passo 12 do fluxo do avaliador. Por isso a tool devolve `InputRequiredResult` à mão: as alternativas oferecidas vão seladas no `requestState`, e o retry é validado contra elas. Esse caminho é suportado pelo SDK (a tool é anotada com `-> ReservaOut | InputRequiredResult`), e o selo continua sendo feito pelo `RequestStateBoundary`. Consequência: a chave do `inputRequests` é `escolha_de_sala`, e não `__main__:escolha_de_sala` como nos exemplos. O enunciado não fixa esse texto.
- **Capability negociada a cada request.** A elicitation só é enviada se o `_meta` **daquele** request declarar `elicitation` em form mode. Sem isso, o servidor responde -32021 com `data.requiredCapabilities = {"elicitation":{"form":{}}}` e HTTP 400, com a mesma regra e o mesmo formato que o SDK usa nos resolvers. Os demais erros de protocolo vêm do transporte do SDK: `_meta` incompleto gera -32602 com HTTP 400, header que não bate com o corpo gera -32020 com HTTP 400 e URI inexistente gera -32602. Tool inexistente é recusada pelo SDK como erro de execução (`isError: true`, `Unknown tool: <nome>`), uma das duas formas que o enunciado aceita.
- **O agente traduz protocolo e não aplica regra de sala.** Ele descobre as tools via `tools/list`, monta os argumentos pelo `inputSchema` descoberto, lê `politica://uso` para obter a versão que vai no artifact e repassa a pergunta e a resposta da elicitation. Conflito, política e alternativas são decididos só pelo servidor MCP.
- **Trace context.** O agente lê o `traceparent` do header HTTP A2A e, em cada request MCP da Task, envia `00-<mesmo trace-id>-<span-id novo>-<flags>` no `_meta`. Se o cliente não mandar o header, o agente gera um trace-id por Task e o mantém até o retry.
- **Mensagem do agente no histórico.** No `a2a-sdk`, a mensagem do status final fica só em `status.message`. Para que ela também apareça em `history` (por exemplo, `Sala inexistente: ...` numa Task `FAILED`), o agente publica a mensagem primeiro num status `WORKING` e depois no estado de destino (`_publicar`, [agente/agente.py:438](agente/agente.py#L438)).
- **Bind em 127.0.0.1 e ::1.** No Windows, `localhost` tenta IPv6 primeiro, e cada request levava cerca de 2 segundos até cair no fallback. Os dois processos escutam nas duas interfaces de loopback.

### Divergências entre os SDKs e os exemplos, documentadas em vez de contornadas

- **Header `A2A-Version`.** O `a2a-sdk` segue a spec e trata request sem `A2A-Version` como v0.3, recusando com -32009 (`a2a/utils/version_validator.py`: *"If the header is missing or empty, it is interpreted as ... '0.3'"*). O validador não envia esse header. Como o card só anuncia a interface `protocolVersion: "1.0"`, o agente usa um `ServerCallContextBuilder` que assume `1.0` quando o header está ausente (`ContextoV1`, [agente/agente.py:484](agente/agente.py#L484)). Um header presente é respeitado.
- **Resposta do `GetTask`.** O `a2a-sdk` devolve a `Task` direto em `result`, enquanto o exemplo 09 a coloca dentro de `result.task`. O `SendMessage` devolve `result.task`, como no exemplo. O validador aceita as duas formas.
- **Prefixo nas mensagens de erro.** O SDK do MCP prefixa os erros de execução com `Error executing tool <nome>:`, como o enunciado prevê. O texto exato da regra vem logo depois, por exemplo `Error executing tool reservar_sala: Sala inexistente: sala-inexistente`.

---

## Saída do validador

Execução feita em uma cópia limpa do repositório, seguindo os comandos acima, com os dois processos recém-iniciados (código de saída 0):

```
trace-id desta execucao: 808253fb1650c02278292aa71ca12421
procure esse valor no stderr do servidor MCP para conferir a propagacao do traceparent.

PASS 01 tools/list traz as tres tools
PASS 02 toda tool tem inputSchema de objeto
PASS 03 listar_salas devolve structuredContent e o mesmo JSON em texto
PASS 04 _meta sem protocolVersion devolve -32602 e HTTP 400
PASS 05 _meta sem clientCapabilities devolve -32602 e HTTP 400
PASS 06 tool inexistente e recusada, por -32602 ou por isError
PASS 07 resources/read de politica://uso devolve a politica
PASS 08 resources/read de URI inexistente devolve -32602
PASS 09 sala inexistente devolve isError com a mensagem exata
PASS 10 fora da janela devolve isError com a mensagem exata
PASS 11 duracao acima de 2h devolve isError com a mensagem exata
PASS 12 intervalo invertido devolve isError com a mensagem exata
PASS 13 conflito devolve input_required com inputRequests e requestState
PASS 14 a elicitation e form mode e oferece as alternativas na ordem certa
PASS 15 conflito sem a capability elicitation devolve -32021 e HTTP 400
PASS 16 retry com inputResponses e requestState conclui a reserva
PASS 17 requestState adulterado e rejeitado com -32602
PASS 18 argumentos adulterados no retry nao tomam efeito
PASS 19 recusa conclui sem reservar e sem isError
PASS 20 conflito sem alternativa possivel devolve isError com a mensagem exata

PASS 21 agent card responde 200 no well-known com JSON
PASS 22 o card declara a interface JSON-RPC com url e versao 1.0
PASS 23 o card declara a skill reservar-sala
PASS 24 SendMessage com sala livre conclui a Task
PASS 25 o artifact chama reserva e traz a versao da politica
PASS 26 GetTask devolve id, contextId e estado corrente
PASS 27 SendMessage com sala ocupada pausa a Task
PASS 28 a Task pausada lista as alternativas na ordem certa
PASS 29 escolha fora do enum mantem a Task pausada
PASS 30 a continuacao conclui a Task na sala escolhida
PASS 31 SendMessage em Task terminal e recusado
PASS 32 a recusa termina a Task em CANCELED
PASS 33 duas Tasks pausadas ao mesmo tempo concluem cada uma com a sua reserva
PASS 34 nenhuma resposta A2A carrega o requestState
PASS 35 sala inexistente termina a Task em FAILED com a mensagem da tool
PASS 36 o agente e deterministico: o mesmo pedido produz a mesma pausa

resumo: 36 passaram, 0 falharam, de 36 verificacoes
```
