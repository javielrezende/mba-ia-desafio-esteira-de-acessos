# Esteira de acessos da Nimbus

Uma API em Python com Google ADK 2.2.0 que recebe pedidos de admissão e de desligamento
escritos pelo RH em texto livre e os transforma exatamente nos acessos previstos em
`dados/politica.json`. Cada acesso é criado uma única vez nos quatro sistemas da Nimbus
(e-mail, GitHub, chat e nuvem), que são atendidos em paralelo. O que é sensível só
entra depois que o gestor do time aprova.

O modelo de linguagem só **lê** o pedido. A conferência no diretório (pelo servidor
MCP), a lista de acessos, o portão de aprovação, as chamadas aos sistemas e a decisão
de repetir uma chamada são feitos em código.

- [Arquitetura](#arquitetura)
- [Garantias](#garantias)
- [Como rodar](#como-rodar)
- [Limitações do ADK encontradas e contornos](#limitações-do-adk-encontradas-e-contornos)

---

## Arquitetura

### Visão geral

```text
RH ──HTTP──> web.py (FastAPI)  ── Runner + App (ModelRetryPlugin, AuditPlugin)
                │                      │
                │                      └─> Workflow access_pipeline (grafo abaixo)
                │                             ├─ request_extractor (único agente LLM, Gemini)
                │                             ├─ nós de código ──MCP──> diretório (localhost:8765/mcp)
                │                             └─ nós de código ──HTTP──> sistemas (localhost:8100)
                │
                └─> banco (Postgres no Docker, SQLite fora dele)
                      ├─ sessões do ADK (as pausas sobrevivem ao reinício da API)
                      └─ requests, pending_items, access_operations (livro-razão), audit_entries (trilha)
```

| Pasta ou arquivo | Papel |
|---|---|
| `web.py` | API no contrato: abre o pedido, retoma a pausa, lê o pedido e a trilha |
| `agents/access_pipeline/agent.py` | o grafo do `Workflow` e o `App` com os plugins |
| `agents/access_pipeline/nodes.py` | os nós de código do grafo |
| `agents/access_pipeline/operations.py` | cada concessão ou revogação passa pelo livro-razão e vai para a trilha |
| `agents/access_pipeline/plugins.py` | `ModelRetryPlugin` (resposta vazia do modelo) e `AuditPlugin` (caminho no grafo) |
| `agents/access_pipeline/agents/request_extractor/` | o agente que lê o pedido do RH (+ clone `_dev` para o `adk web`) |
| `policy/` | política de acessos e regra do e-mail, em código |
| `outside/` | um cliente HTTP por sistema, a retentativa e o registro de cada chamada |
| `mcp_clients/directory_mcp.py` | acesso ao diretório **só** pelo servidor MCP |
| `db/` | SQLAlchemy 2 assíncrono: modelos, repositório e engine |
| `main.py` | driver de terminal com as mesmas funções da API |
| `api.http` | o fluxo do avaliador em requisições encadeadas |
| `scripts/fluxo_avaliador.sh` / `.py` | o fluxo do avaliador (passos 1–11) automatizado, com reinício da API |

### O grafo do workflow

Definido em `agents/access_pipeline/agent.py`:

```text
START
  └─> prepare_request_node ──> request_extractor (LLM) ──> triage_request_node
                                     ▲                        │
                                     │          ┌─ ask_hr ────┤
                                     │          ▼             │
              record_hr_answer_node <── await_hr_input_node   │   (pausa: dado_faltante)
                                                              │
       ┌──────────────── admission ───────────────────────────┤
       ▼                                                      │
  plan_admission_node                                         └─ termination ─> plan_termination_node
   ├─ invalid ─> fail_request_node                                                 ├─> revoke_email_node   ┐
   └─ provision (fan-out)                                                          ├─> revoke_github_node  │ em paralelo
        ├─> provision_email_node   ┐                                               ├─> revoke_chat_node    │
        ├─> provision_github_node  │ em paralelo                                   └─> revoke_cloud_node   ┘
        ├─> provision_chat_node    │                                                       │
        ├─> provision_cloud_node   │                                               termination_join (JoinNode)
        └─> approval_gate_node     │                                                       │
              ├─ await ─> await_manager_approval_node (pausa: aprovacao)                    │
              │              └─> provision_sensitive_node                                   │
              └─ skip ────────────> provision_sensitive_node ┘                              │
                                         │                                                  │
                         admission_join (JoinNode) ──> finish_request_node <────────────────┘
```

### Cada nó e cada agente

| Nó | O que faz | Por que assim |
|---|---|---|
| `prepare_request_node` | Lê o texto do pedido no banco e o catálogo de cargos e níveis (`listar_cargos`, MCP) e monta a entrada do agente. | O agente recebe o catálogo e devolve o id de cargo e de nível já no formato do diretório, sem precisar de ferramenta. |
| `request_extractor` (agente LLM) | Transforma o texto do RH, e as respostas anteriores do RH, em `RequestExtractorOutput`: tipo, pessoa, time **como escrito**, cargo e nível como id do catálogo (ou `null`). Sem ferramentas, `mode="single_turn"`, `output_schema`. | É o único trecho que precisa de linguagem natural. Ele não escolhe acesso nem time: o time vai como o RH escreveu e o código o confere. Um agente só, sem tools, gasta uma chamada ao modelo por leitura. |
| `triage_request_node` | Confere tudo no diretório pelo MCP (`consultar_time`, `listar_cargos`, `consultar_colaborador`) e escolhe a rota: `ask_hr`, `admission` ou `termination`. Grava o pedido extraído e o conferido na trilha. | A decisão de que um dado existe é determinística. Um time que não existe ("Jurídico") vira pergunta, nunca o "mais parecido". |
| `await_hr_input_node` | Grava a pendência `dado_faltante` no banco e devolve `RequestInput(interrupt_id=<id da pendência>)`. O workflow pausa. | O id da pendência é o id da pausa, de modo que a API acha a pendência pelo banco e pela sessão. Nada foi criado nos sistemas antes desse ponto. |
| `record_hr_answer_node` | Grava a resposta do RH e devolve ao agente o texto original mais todas as respostas. | Volta pelo grafo: se a resposta ainda não fecha o pedido, uma nova pendência, com novo id, é aberta. |
| `plan_admission_node` | Calcula o e-mail e a lista de acessos pela política (`compute_admission_accesses`) e guarda o plano no state. Rota `provision` (fan-out) ou `invalid`. | A lista sai do JSON da política. O plano fica no state para o ramo sensível o ler depois da pausa. |
| `provision_{email,github,chat,cloud}_node` | Um ramo por sistema. Cria os acessos **não sensíveis** daquele sistema, um depois do outro. | Quatro ramos paralelos no grafo (garantia 4). Dentro de um mesmo sistema, a ordem simplifica a retentativa. |
| `approval_gate_node` | Rota `await` se o perfil tem algum acesso sensível; `skip` se não. | Portão em código. Na rota `skip` o ramo também termina em `provision_sensitive_node`, para a junção sempre receber as cinco entradas. |
| `await_manager_approval_node` | Grava a pendência `aprovacao` com o gestor do time (vindo do diretório) e os acessos sensíveis e pausa **só este ramo**. | Os irmãos seguem criando os não sensíveis enquanto a decisão não chega. |
| `provision_sensitive_node` | Com `{"aprovado": true}`, cria os sensíveis (GitHub e nuvem em paralelo). Com recusa, grava a decisão e termina sem eles e sem erro. | Única porta de entrada dos sensíveis. |
| `admission_join` / `termination_join` | `JoinNode` do ADK: espera **todos** os ramos e entrega `{nó: saída}`. | O pedido só conclui quando os quatro sistemas terminam. |
| `plan_termination_node` | Escopo do desligamento: todos os times do GitHub e canais que aparecem na política, a conta de e-mail e as atribuições da nuvem listadas para a pessoa. | Não depende do time atual da pessoa nem do modelo. |
| `revoke_{email,github,chat,cloud}_node` | Um ramo por sistema. Lista antes de remover (GitHub e chat), remove cada atribuição da nuvem e lista de novo para confirmar. | Só o e-mail da pessoa, vindo do diretório, aparece nas chamadas. Acesso de outra pessoa não é tocado. |
| `finish_request_node` | Marca `concluido` ou `falhou` (alguma operação esgotou as retentativas) e monta `acessos.criados/revogados` a partir do livro-razão. | O desfecho é do código, com o motivo gravado na trilha. |
| `fail_request_node` | Time ou nível ausente do arquivo de política: `falhou`, sem criar nada. | Defesa contra diretório e política fora de sincronia. |

**Por que um workflow (grafo) e não um agente coordenador com ferramentas:** a ordem
dos passos, as rotas, o paralelismo e as pausas são regras de negócio. Num grafo, cada
uma é uma aresta escrita em código. Num agente com ferramentas, cada uma vira uma
instrução que o modelo pode ou não seguir.

### A API e a sessão

- `web.py` cria um `Runner` sobre o `App` com `DatabaseSessionService`. Existe **uma
  sessão do ADK por pedido** (`session_id == pedido_id`), guardada no mesmo banco do
  domínio. A pausa fica gravada e a API pode cair e voltar.
- `POST /pedidos` roda o workflow até ele concluir ou pausar. `POST
  /pedidos/{id}/respostas` retoma com um `FunctionResponse(id=<pendencia_id>,
  name="adk_request_input")`. As duas rotas devolvem quando o pedido conclui ou para
  de novo esperando um humano.
- Respostas: `201`/`200` com os cinco campos do contrato (`pedido_id`, `situacao`,
  `pendencia`, `pedido`, `acessos`), `404` para pedido inexistente, `409` para
  pendência que não é a aberta e `422` quando o corpo não combina com o tipo da
  pendência (`texto` × `aprovado`).
- A pendência de aprovação traz os campos `gestor {nome, email}` e `acessos_sensiveis
  [{sistema, recurso}]`. Os itens de `acessos.criados` e `acessos.revogados` têm a
  forma `"sistema:recurso"` (por exemplo, `"github:infraestrutura"`).

### Modelo

Há um único agente LLM. O modelo dele vem de `MODEL_EXTRACTOR` (padrão
`gemini-3.5-flash`). Durante o desenvolvimento foi usado `gemini-3.1-flash-lite`
(≈ 3 s por leitura, cota separada) e na validação, `gemini-3.5-flash` (≈ 5 s, menos
troca de cargo e nível). O fluxo completo do avaliador faz algumas dezenas de chamadas
ao modelo e leva cerca de 65 s.

---

## Garantias

Cada trecho abaixo é copiado do arquivo indicado.

### Garantia 1: quem decide acesso é a política

**Onde:** `policy/access_policy.py`, função `compute_admission_accesses`, chamada só por
`plan_admission_node` em `agents/access_pipeline/nodes.py`.

Arquivo: `policy/access_policy.py`

```python
    blocks = (policy.get("todos", {}), policy["por_time"][team], policy["por_nivel"][level])
    sensitive = _sensitive_set(policy)

    accesses: list[Access] = []
    if any(block.get("email", False) for block in blocks):
        accesses.append(Access(System.EMAIL, email))
    for key, system in _RESOURCE_KEYS.items():
        resources = dict.fromkeys(resource for block in blocks for resource in block.get(key, []))
        accesses.extend(Access(system, resource, (system, resource) in sensitive) for resource in resources)
    return accesses
```

Arquivo: `agents/access_pipeline/nodes.py`

```python
    try:
        accesses = compute_admission_accesses(node_input.team or "", node_input.level or "", node_input.email)
    except UnknownPolicyKey as error:
        return Event(actions=EventActions(route="invalid"), output=str(error))
```

**Por que não depende do modelo:** o agente devolve apenas tipo, pessoa, time, cargo e
nível (`RequestExtractorOutput`). Ele não tem ferramentas e o schema dele não tem campo
de acesso. Time, cargo e nível são conferidos no diretório pelo MCP antes do plano
(`triage_request_node`), e a lista é a soma de `todos` + `por_time[time]` +
`por_nivel[nivel]` lida de `dados/politica.json`, sem repetição. O e-mail também é
código (`policy/email_address.py`, `build_email`). Nada é importado de `nimbus/`.

### Garantia 2: nada sensível sem o gestor

**Onde:** o portão `approval_gate_node`, a pausa `await_manager_approval_node` e o ramo
`provision_sensitive_node`, em `agents/access_pipeline/nodes.py`. As arestas estão em
`agents/access_pipeline/agent.py`.

Arquivo: `agents/access_pipeline/agent.py`

```python
        # Only the approval branch pauses; it always ends in provision_sensitive_node.
        (approval_gate_node, {"await": await_manager_approval_node, "skip": provision_sensitive_node}),
        (await_manager_approval_node, provision_sensitive_node),
```

Arquivo: `agents/access_pipeline/nodes.py`

```python
    return RequestInput(
        interrupt_id=pending.id,
        message=pending.message,
        payload={
            "tipo": PendingKind.APPROVAL.value,
            "pendencia_id": pending.id,
            "gestor": {"nome": pending.manager_name, "email": pending.manager_email},
            "acessos_sensiveis": pending.sensitive_accesses,
        },
        response_schema=APPROVAL_SCHEMA,
    )
```

```python
    answer = node_input if isinstance(node_input, dict) else {}
    outcome.approved = answer.get("aprovado") is True
```

```python
    if not outcome.approved:
        return Event(output=outcome)
```

E a retomada, em `web.py`, só acontece se a pendência for a aberta no banco **e**
estiver sem resposta na sessão:

Arquivo: `web.py`

```python
        if request.status != RequestStatus.AWAITING_RESPONSE or request.current_pending_id != pending_id:
            raise conflict
        pending = await repo.get_pending(pending_id)
        session = await session_service.get_session(app_name=runner.app_name, user_id=USER_ID, session_id=request_id)
        if not pending or pending.request_id != request_id or not session or pending_id not in _open_interrupts(session):
            raise conflict
```

**Por que não depende do modelo:** quais acessos são sensíveis vem do bloco `sensiveis`
da política; o gestor vem de `consultar_time` (MCP); a rota `await`/`skip` é um `if` em
código; os sensíveis só são criados em `provision_sensitive_node`, que só roda depois
da resposta humana e só cria com `aprovado is True`. A pausa é um `RequestInput` num
ramo próprio: os quatro ramos irmãos criam os não sensíveis enquanto ela dura. A
sessão fica no banco (`DatabaseSessionService`), então a pausa sobrevive ao reinício da
API, e uma resposta repetida recebe `409` porque a pausa já tem `function_response`.

### Garantia 3: cada acesso acontece uma vez só

**Onde:** em duas camadas. (1) Cada cliente em `outside/` é escrito para que repetir uma
tentativa não crie um segundo efeito, e `outside/retry.py` repete as falhas
transitórias com backoff. (2) O livro-razão em `agents/access_pipeline/operations.py`
(`run_operation`, chave única `(request_id, system, resource, action)` em
`db/models.py`) impede que um nó executado de novo repita uma operação concluída.

A estratégia de cada sistema:

| Sistema | Como a repetição fica sem efeito |
|---|---|
| E-mail | `409` na nova tentativa significa "já existe" → sucesso (`ja_existia`). |
| GitHub | `PUT` e `DELETE` são idempotentes por natureza. |
| Chat | Toda chamada leva `Idempotency-Key` **determinística** `(canal, email)`: depois de um `504` que gravou, a nova tentativa recebe `200` com o registro anterior. |
| Nuvem | Não tem chave de idempotência, então **toda tentativa lista antes** (`GET ?email=`) e só faz o `POST` se o papel ainda não estiver atribuído. |

Arquivo: `outside/chat_client.py`

```python
def idempotency_key(channel: str, email: str) -> str:
    return f"esteira-acessos:{channel}:{email}"
```

Arquivo: `outside/cloud_client.py`

```python
    async def attempt(n: int) -> str:
        if any(a["papel"] == role for a in await _list(email, n, observer)):
            return "ja_existia"
        response = await send(
            SYSTEM, "atribuir_papel", f"{email}:{role}", n, "POST", "/nuvem/papeis",
            json={"email": email, "papel": role}, observer=observer, outcomes={201: "criado"},
        )
```

Arquivo: `outside/retry.py`

```python
    for attempt in range(1, RETRY_MAX_ATTEMPTS + 1):
        try:
            return await operation(attempt)
        except TransientError as error:
            if attempt == RETRY_MAX_ATTEMPTS:
                raise RetriesExhausted(f"{description}: {error} after {attempt} attempts") from error
            delay = backoff_delay(attempt)
```

Arquivo: `agents/access_pipeline/operations.py`

```python
    operation = await repo.get_or_create_access_operation(request_id, system, resource, action, sensitive)
    if operation.status == OperationStatus.DONE:
        return OperationResult(system=system, resource=resource, action=action, result=operation.result, skipped=True)
```

**Por que não depende do modelo:** nenhuma chamada aos sistemas sai do modelo. Quem
decide repetir é `with_retry` (`503`, `504`, timeout e erro de conexão viram
`TransientError` em `outside/nimbus_http.py`), e quem decide que a repetição é segura é
o cliente de cada sistema. O registro de `GET /admin/registro` fica sem nenhum
`duplicado` mesmo durante o processo, porque nada é criado em dobro para ser limpo
depois. Se um sistema não responde depois de todas as tentativas (12 por padrão), a
operação vira `falhou` no livro-razão e o pedido termina `falhou`, com o motivo na
trilha.

### Garantia 4: os quatro sistemas em paralelo

**Onde:** o fan-out e a junção do grafo, em `agents/access_pipeline/agent.py`.

Arquivo: `agents/access_pipeline/agent.py`

```python
        (plan_admission_node, {
            "provision": (
                provision_email_node,
                provision_github_node,
                provision_chat_node,
                provision_cloud_node,
                approval_gate_node,
            ),
            "invalid": fail_request_node,
        }),
```

```python
        (
            (provision_email_node, provision_github_node, provision_chat_node, provision_cloud_node,
             provision_sensitive_node),
            admission_join,
            finish_request_node,
        ),
```

```python
        (plan_termination_node, (revoke_email_node, revoke_github_node, revoke_chat_node, revoke_cloud_node)),
        ((revoke_email_node, revoke_github_node, revoke_chat_node, revoke_cloud_node), termination_join,
         finish_request_node),
```

**Por que não depende do modelo:** é a estrutura do grafo. A tupla de destinos dispara
os ramos ao mesmo tempo, e o `JoinNode` só libera `finish_request_node` quando **todos**
os predecessores terminam. No registro da admissão da Carla, as escritas nos quatro
sistemas aparecem com intervalos sobrepostos (cada escrita leva ≈ 800 ms). Os
sensíveis aprovados também saem em paralelo (`asyncio.gather` em
`provision_sensitive_node`).

### Garantia 5: desligamento não deixa sobra

**Onde:** `policy/access_policy.py` (`termination_scope`), `plan_termination_node` e os
quatro `revoke_*_node` em `agents/access_pipeline/nodes.py`, e as funções `revoke_*` em
`agents/access_pipeline/operations.py`.

Arquivo: `policy/access_policy.py`

```python
    blocks = [policy.get("todos", {}), *policy.get("por_time", {}).values(), *policy.get("por_nivel", {}).values()]
    return {
        _RESOURCE_KEYS[key]: list(dict.fromkeys(resource for block in blocks for resource in block.get(key, [])))
        for key in ("times_github", "canais")
    }
```

Arquivo: `agents/access_pipeline/operations.py`

```python
    try:
        assignments = await cloud_client.list_assignments(email, observer)
        for assignment in assignments:
            outcome.operations.append(
                await run_operation(
                    request_id, System.CLOUD, cloud_resource(assignment["papel"], assignment["id"]),
                    AccessAction.REVOKE,
                    lambda assignment_id=assignment["id"]: cloud_client.remove_assignment(assignment_id, observer),
                )
            )
        left = await cloud_client.list_assignments(email, observer)
```

**Por que não depende do modelo:** a pessoa precisa existir no diretório
(`consultar_colaborador`, MCP) e o e-mail usado nas chamadas é o do diretório, não um
nome lido pelo modelo. O escopo é a união de todos os times e canais que aparecem em
qualquer bloco da política, sem depender do time atual da pessoa (inclusive
`infraestrutura`). A conta de e-mail é removida (`404` = já não existia), e na nuvem
cada atribuição listada é removida pelo id, com uma nova listagem no fim para
confirmar. As remoções passam pela mesma retentativa da garantia 3 (o e-mail
indisponível duas vezes conclui na terceira). Cada chamada leva só o e-mail da pessoa:
o `DELETE` do chat remove os registros **daquele** e-mail no canal, e na nuvem só são
removidos os ids listados para ele.

### A trilha de auditoria

**Onde:** tabela `audit_entries` (`db/models.py`), consultada por `GET
/pedidos/{id}/trilha`. Ela é escrita em três lugares:

- **nos nós**, que gravam o conteúdo de cada etapa: `pedido_recebido`,
  `pedido_extraido` (a saída do agente), `pedido_conferido`, `pergunta_rh`,
  `resposta_rh`, `plano_admissao`/`plano_desligamento`, `pedido_aprovacao`,
  `decisao_gestor`, `operacao_acesso`, `pedido_concluido`/`pedido_falhou`;
- **no cliente HTTP**, que grava cada tentativa a cada sistema (`chamada_sistema`:
  sistema, operação, alvo, tentativa, início, fim, status HTTP e resultado);
- **no `AuditPlugin`** (`agents/access_pipeline/plugins.py`), registrado no `App`:
  `on_event_callback` grava cada nó concluído com a rota escolhida (`no_workflow`) e
  cada pausa com o id e o payload (`pausa`).

Arquivo: `agents/access_pipeline/nodes.py`

```python
    extraction = _parse_extraction(node_input)
    await repo.add_audit_entry(request_id, "pedido_extraido", extraction.model_dump())
```

Arquivo: `agents/access_pipeline/operations.py`

```python
    async def observe(record: CallRecord) -> None:
        await repo.add_audit_entry(request_id, "chamada_sistema", record.as_dict())
```

A trilha fica no banco, então continua disponível depois de reiniciar a API.

---

## Como rodar

### Pré-requisitos

- Uma chave do Google AI Studio (https://aistudio.google.com/apikey) com cota para o
  modelo escolhido.
- **Opção A, Docker (recomendada):** Docker com Docker Compose v2. Nada precisa estar
  instalado no host além disso.
- **Opção B, uv:** Python 3.12+ e [uv](https://docs.astral.sh/uv/). Sem Postgres: o
  banco é um arquivo SQLite em `var/esteira.db`.

### Variáveis do `.env`

```bash
cp .env.example .env
# edite o .env e preencha GOOGLE_API_KEY
```

| Variável | Obrigatória | Padrão | Uso |
|---|---|---|---|
| `GOOGLE_API_KEY` | sim | — | chave do Gemini, lida pelo ADK |
| `MODEL_EXTRACTOR` | não | `gemini-3.5-flash` | modelo do agente que lê o pedido |
| `DATABASE_URL` | não | SQLite em `var/esteira.db` (no Docker, o Postgres do compose) | dados do domínio e trilha |
| `SESSION_DB_URL` | não | igual a `DATABASE_URL` | sessões do ADK (as pausas) |
| `NIMBUS_SYSTEMS_URL` | não | `http://localhost:8100` | sistemas simulados |
| `DIRECTORY_MCP_URL` | não | `http://localhost:8765/mcp` | servidor MCP do diretório |
| `POLICY_PATH` | não | `dados/politica.json` | arquivo da política |
| `EMAIL_DOMAIN` | não | `nimbus.dev` | domínio do e-mail corporativo |
| `HTTP_TIMEOUT_SECONDS` | não | `15` | timeout de cada chamada aos sistemas |
| `RETRY_MAX_ATTEMPTS` | não | `12` | tentativas por chamada em `503`/`504`/timeout |
| `RETRY_INITIAL_DELAY_SECONDS` / `RETRY_MAX_DELAY_SECONDS` | não | `0.5` / `5` | backoff exponencial com jitter |

Variável vazia vale o padrão. O `.env` está no `.gitignore`.

### Opção A: Docker

```bash
docker compose up -d --build rede sistemas diretorio db   # serviços da Nimbus + Postgres, em segundo plano
docker compose up api                                     # a API em http://localhost:8000 (Ctrl+C para parar)
```

Para reiniciar a API, faça Ctrl+C e rode `docker compose up api` de novo (ou
`docker compose restart api`). Os serviços da Nimbus continuam no ar com o estado
deles. Também dá para subir tudo de uma vez com `docker compose up -d --build`.

Os serviços da Nimbus usam os comandos oficiais (`uv run nimbus-sistemas` e
`uv run nimbus-diretorio`) com a configuração padrão. Eles escutam só em `127.0.0.1`,
e o diretório só aceita `Host: localhost`; por isso `sistemas`, `diretorio` e `api`
compartilham o namespace de rede do serviço `rede`, que publica 8000, 8100 e 8765 no
host. Dentro dele, tudo é `localhost`, como numa máquina de desenvolvimento. O log do
diretório aparece em `var/diretorio-consultas.log` no host.

Verificador:

```bash
docker compose exec sistemas uv run nimbus-verificar --pessoa carla.mendes@nimbus.dev --time risco --cargo engenheiro-de-software --nivel pleno
docker compose exec sistemas uv run nimbus-verificar --pessoa marcos.vieira@nimbus.dev --desligado
```

Para zerar o banco da esteira: `docker compose down -v` (apaga o volume do Postgres).

### Opção B: uv

Na raiz do projeto, cada serviço em um terminal:

```bash
uv sync
uv run nimbus-sistemas                   # terminal 1: http://localhost:8100
uv run nimbus-diretorio                  # terminal 2: http://localhost:8765/mcp
uv run uvicorn web:app --port 8000       # terminal 3: a API em http://localhost:8000
```

Para reiniciar a API, faça Ctrl+C no terminal 3 e rode o mesmo comando de novo. Os
pedidos e as pausas ficam em `var/esteira.db`.

Verificador:

```bash
uv run nimbus-verificar --pessoa carla.mendes@nimbus.dev --time risco --cargo engenheiro-de-software --nivel pleno
uv run nimbus-verificar --pessoa marcos.vieira@nimbus.dev --desligado
```

Para zerar o banco da esteira: pare a API e apague `var/esteira.db`.

### Usando a API

```bash
curl -s -X POST http://localhost:8100/admin/reset
curl -s -X POST http://localhost:8000/pedidos -H 'Content-Type: application/json' \
  -d '{"texto": "Admissão do Rodrigo Salles como analista de produto pleno, começa semana que vem."}'
# -> 201 {"pedido_id": "PED-...", "situacao": "aguardando_resposta", "pendencia": {"id": "PEN-...", "tipo": "dado_faltante", ...}, ...}
curl -s -X POST http://localhost:8000/pedidos/PED-.../respostas -H 'Content-Type: application/json' \
  -d '{"pendencia_id": "PEN-...", "resposta": {"texto": "É do time de Dados"}}'
curl -s http://localhost:8000/pedidos/PED-...
curl -s http://localhost:8000/pedidos/PED-.../trilha
```

- `api.http` tem o fluxo inteiro do avaliador em requisições encadeadas (REST Client
  do VS Code ou HTTP Client do JetBrains).
- `scripts/fluxo_avaliador.sh [N]` roda os passos 1–11 contra o `docker compose`
  `N` vezes, com `docker compose restart api` no passo 7, e confere contrato,
  verificador, registro (sobreposição e nenhum `duplicado`), Priscila intacta, trilha e
  log do diretório. Sai com código 1 na primeira falha.
- `main.py` roda as mesmas funções da API pelo terminal (`abrir`, `responder`, `ver`,
  `trilha`), cada comando num processo novo.

---

## Limitações do ADK encontradas e contornos

Achados ao ler o fonte do `google-adk 2.2.0` e ao rodar o workflow:

| O que foi encontrado | Contorno |
|---|---|
| O `RetryConfig` de nó reexecuta **o nó inteiro** e não persiste a contagem de tentativas na retomada; ao esgotar, a exceção sai do `run_async`. | Retentativa **por chamada**, no cliente (`outside/retry.py`), com clientes idempotentes. Falha esgotada vira resultado `falhou` devolvido pelo ramo, não exceção. `web.py` ainda captura qualquer exceção do `run_async` e marca o pedido `falhou` com o motivo na trilha. |
| A saída de um agente não chega ao plugin como saída de nó, então uma trilha só pelo plugin não enxerga o pedido extraído. | `triage_request_node` recebe a saída do agente como `node_input` e grava `pedido_extraido`. O `AuditPlugin` registra só o caminho no grafo. |
| `BasePlugin` não tem hook de antes/depois de nó. | `on_event_callback` (vê todo evento, com `node_info`, `output`, `route` e as chamadas `adk_request_input`). |
| O `JoinNode` espera **todos** os predecessores. Um ramo que não roda trava a junção. | O ramo de aprovação sempre termina em `provision_sensitive_node`: rota `await` (depois da decisão) ou `skip` (sem sensíveis, com `node_input=None`). |
| Fora do `adk web`, a retomada de um `RequestInput` não é documentada nas aulas. | `FunctionResponse(id=<interrupt_id>, name="adk_request_input", response={...})` **sem** `invocation_id`. O nó escolhe o `interrupt_id` (= id da pendência, gravado antes da pausa); a API acha a pausa aberta pelos `function_call` sem resposta na sessão. Validado num processo novo depois do reinício: só o ramo pausado continua, e nenhum ramo irmão reexecuta. |
| Depois da retomada num processo novo, a junção recebe as saídas dos ramos que rodaram antes da pausa como `dict` (vindas da sessão), não como o modelo Pydantic. | `finish_request_node` (`_failures`) lê os dois formatos. |
| Ciclo incondicional no grafo é rejeitado. | O laço de pergunta ao RH passa pela rota condicional `ask_hr` de `triage_request_node`. |
| `output_schema` junto com ferramentas depende do modelo (`can_use_output_schema_with_tools` no fonte) e, mesmo quando funciona, deixa o modelo decidir quando e o que conferir no diretório. | O agente não tem ferramentas: recebe o catálogo de cargos e níveis na entrada, e a conferência é código via cliente MCP (`mcp_clients/directory_mcp.py`). O diretório continua consultado só pelo MCP. |
| O `gemini-3.5-flash` devolveu uma vez um time com bytes NUL (`"Jur\x00\x00idico"`), que o Postgres recusa. | `clean_text` no `RequestExtractorOutput` (e no `texto` da API) remove caracteres de controle. O valor vira um time desconhecido e o fluxo pergunta ao RH de novo. |
| Modelos podem devolver resposta vazia ou `MALFORMED_RESPONSE`. | `ModelRetryPlugin` repete a chamada com um lembrete. Se ainda vier vazia, o pedido é tratado como dado faltante e o RH é perguntado. |
| Os serviços da Nimbus escutam só em `127.0.0.1` e o diretório só aceita `Host: localhost` (ambiente, não ADK). | No Docker, um namespace de rede compartilhado e um encaminhador `socat` (ver Opção A). |
