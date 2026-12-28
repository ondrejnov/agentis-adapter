# Jak funguje Agentis adapter

## K čemu adapter slouží

Adapter je most mezi ticket systémem **Agentis** a projektovými workflow. Přijímá od Agentisu JSON-RPC příkazy (`start`, `add_message`, `approve`, `abort`, `undo`), pro task připraví git worktree a spustí deklarativní workflow. Příprava prostředí, testy, agenti, commit, pull request i úklid jsou volitelné kroky workflow; jejich průběh a výstupy adapter posílá zpět do Agentisu.

Klíčové zdrojáky:

| Soubor | Role |
| --- | --- |
| `app/cli.py` | Entrypoint `agentis-adapter` — spuštění transportů |
| `common/rpc/passive_websocket.py` | WebSocket transport k Agentisu pro příjem JSON-RPC |
| `common/rpc/dispatcher.py` | JSON-RPC dispatch — validace, mapování metod, chybové kódy |
| `common/rpc/jsonrpc.py` | `AgentJsonRpcService` — logika metod `start`/`add_message`/`approve`/`abort`/`undo` |
| `common/adapter_base.py` | `BaseAdapterService` — společné workspace a reporting operace |
| `common/git_adapter.py` | `GitAdapterService` — worktree a branch per task |
| `common/agentis.py` | `AgentisJsonRpcClient` — HTTP JSON-RPC klient na Agentis backend |
| `common/workflow/manager.py` | `WorkflowManager` — výběr workflow, spec pro engine, čtení JSONL událostí a `result.json`, Agentis callbacky |
| `common/workflow/engine_cli.py` | Volání CLI enginu `agentis-workflow` (`check`, `run --spec`, `abort`); adapter engine neimportuje |

## Architektura v kostce

```mermaid
flowchart LR
    agentis["Agentis backend"]
    websocket["Outbound WebSocket<br/>common/rpc/passive_websocket.py"]
    dispatcher["JSON-RPC dispatcher<br/>common/rpc/dispatcher.py"]
    service["AgentJsonRpcService<br/>start / add_message / approve / abort / undo"]
    git["GitAdapterService<br/>worktree, branch, snapshots"]
    workflow["WorkflowManager<br/>spec.json, check, reader thread"]
    engine["agentis-workflow CLI<br/>samostatný projekt (subprocess)"]
    executor{"Executor kroků<br/>v enginu"}
    k8s["Kubernetes Job<br/>kubectl"]
    bash["Lokální bash<br/>subproces"]
    reporting["AgentisJsonRpcClient<br/>eventy, aktivita, komentáře, session_id"]
    status["FastAPI observabilita<br/>/health, /status, /log"]

    agentis -->|"JSON-RPC příkazy<br/>wss, spojení iniciuje adapter"| websocket
    websocket --> dispatcher --> service --> git --> workflow
    workflow -->|"check, run --spec<br/>JSONL na stdout, result.json"| engine
    engine --> executor
    executor -->|"kubernetes"| k8s
    executor -->|"local"| bash
    k8s --> reporting
    bash --> reporting
    reporting -->|"HTTP JSON-RPC"| agentis
    service -.->|"snapshot stavu"| status

    classDef external fill:#eef2ff,stroke:#4f46e5,color:#111827
    classDef transport fill:#f8fafc,stroke:#64748b,color:#111827
    classDef adapter fill:#ecfeff,stroke:#0891b2,color:#111827
    classDef runtime fill:#f0fdf4,stroke:#16a34a,color:#111827
    classDef report fill:#fff7ed,stroke:#ea580c,color:#111827
    class agentis external
    class websocket,dispatcher transport
    class service,git,status adapter
    class workflow,engine,executor,k8s,bash runtime
    class reporting report
```

Důležité vlastnosti:

- **Spojení iniciuje adapter** — drží outbound WebSocket na Agentis (`AGENTIS_WS_ENDPOINT`), Agentis do adapteru nevolá žádné HTTP. Adapter tak může běžet za NATem.
- **Aplikační HTTP endpointy jsou jen read-only observabilita** — `/health`, `/status`, `/log`, `/runs/{run_id}/log`. JSON-RPC přes HTTP adapter nevystavuje; FastAPI navíc standardně nabízí `/docs`, `/redoc` a `/openapi.json`.
- **Stav je in-memory** — registry workflow runů nepřežije restart procesu, záměrně bez perzistence.

## Vstupní body

| Příkaz | Co dělá |
| --- | --- |
| `agentis-adapter [--id <adapter-id>]` | Spustí adapter proces: FastAPI app (observabilita) + WebSocket transport |

Serving adapter je **jeden generický** (`app/adapter_api.py`), žádný `--adapter` výběr. Definuje `create_app()` (FastAPI app se službami na `app.state`) a tabulku `_DISPATCH` (JSON-RPC metody → handler) a `adapter_factory` instancuje `GitAdapterService` napřímo — adapter dělá jen git worktree/snapshot plumbing.

Serving adapter nevybírá ani neimportuje konkrétní nástroj. Každý krok je libovolný bash skript z workflow YAML. Dodávaná šablona může zavolat externě nainstalovaný `agentiscode`, ale stejným způsobem lze spustit test runner, deploy nástroj, vlastní skript nebo workflow bez coding agenta.

## Transport: WebSocket iniciovaný adapterem

`PassiveWebSocketClient` (`common/rpc/passive_websocket.py`):

- připojuje se na `AGENTIS_WS_ENDPOINT` s hlavičkami `Authorization: Bearer <API token>` a `X-Agentis-Adapter-Id: <AGENTIS_ADAPTER_ID>`; API token se bere z `AGENTIS_API_TOKEN`, jinak `AGENTIS_TOKEN`, a pro ne-localhost se vyžaduje `wss://`,
- každou přijatou zprávu parsne jako JSON-RPC 2.0, zvaliduje parametry přes Pydantic model z `_DISPATCH` a handler spustí v threadu (`asyncio.to_thread`); requesty dispatchuje souběžně, odesílání přes jeden WebSocket serializuje a odpověď posílá zpět jen pokud request měl `id`,
- při výpadku reconnectuje s exponenciálním backoffem (konfigurovatelné `AGENTIS_WS_RECONNECT_*`),
- **graceful shutdown**: první SIGTERM/SIGINT zavře WebSocket (žádné nové zprávy), rozpracovaný dispatch doběhne a pak se čeká na běžící agenty a workflow až `ADAPTER_SHUTDOWN_GRACE_PERIOD` sekund (0 = bez limitu). Druhý signál ukončí proces okamžitě.

## JSON-RPC metody

| Metoda | Parametry | Co dělá |
| --- | --- | --- |
| `start` | `context`, volitelně `fork_from_session_id` | Připraví workspace a spustí workflow; `fork_from_session_id` se přijme, ale aktuálně se nepoužívá |
| `add_message` | `run_id`, `context`, `message`, `role`, `attachments` | Spustí workflow s follow-up promptem; běžící workflow tasku nejdřív přeruší (viz níže). `role` má default `user`, ale handler jej aktuálně nerozlišuje |
| `approve` | `context`, `approval_id`, `metadata`, volitelně `timeout_seconds` | Nad existujícím workspace synchronně spustí pojmenované approval workflow a vrátí `1`/`0`, případně objekt s rozhodnutím a metadaty |
| `abort` | `context` | Idempotentně označí známý run i jeho approval runy jako abortované a pošle SIGTERM procesu enginu (ten zruší kroky); bez běžícího procesu uklidí joby podle labelů přes `agentis-workflow abort`; může uspět i bez známého runu |
| `undo` | `context` | Vrátí workspace do source snapshotu evidovaného u posledního runu tasku |

Chyby vrací `AgentJsonRpcException` s kódem, který dispatcher mapuje na HTTP-like status (`404` → not found, `>=500`/`-32603` → internal, jinak 400). Nevalidní parametry = standardní `-32602 Invalid params`.

Centrální vstup do metod je `AgentJsonRpcService` (`common/rpc/jsonrpc.py`). Produkční `_DISPATCH` vystavuje pět metod v tabulce; například `question` vrátí `-32601 Method not found`. `start` i `add_message` připraví workspace a vždy předají řízení `WorkflowManager`u. `approve` workspace pouze dohledá a nikdy ho nevytváří ani neresetuje. `context.adapter.runtime` nerozhoduje o routingu: hodnoty `docker` a `local` vynutí odpovídající workflow executor. Jakákoli jiná hodnota ponechá výběr na `workflow.executor` a `WORKFLOW_EXECUTOR`; model runtime zatím neomezuje na pevný výčet.

### `approve`

`approve` vyžaduje neprázdné `context.adapter.workflow`, stabilní `approval_id` (max. 255 znaků) a `metadata` (celý JSON objekt požadavku, případně `null`). Metadata musí obsahovat platné JSON hodnoty s konečnými čísly. `timeout_seconds` je celkový deadline v rozsahu `(0, 3600]` sekund, default 300 sekund. Adapter zpřístupní metadata všem krokům approval workflow jako JSON řetězec v env `AGENTIS_APPROVE_METADATA`; `{}` i `null` se zachovají. Workflow si samo vybírá a validuje potřebná pole, například `command`. Samostatný RPC parametr `command` již není podporován a approval `prompt.md` je prázdný. Metadata se nevkládají do shellového skriptu a redigují se z dispatcher logů i validačních error detailů. Změna kontraktu vyžaduje odpovídající verzi Agentis backendu i adapteru.

Approval workflow musí deklarovat právě jeden `var` output `APPROVED`. Jeho úspěšný, nepřeskočený krok musí zapsat přesně `1` nebo `0` (okolní whitespace se ignoruje). Bez metadat se vrací JSON-RPC integer `result` jako dosud.

Volitelně lze deklarovat právě jeden další `var` output `APPROVED_METADATA` s `valueFrom` odkazujícím na UTF-8 JSON soubor relativně k run adresáři. Obsah musí být JSON objekt, například `{"score": 0.95}`; `{}` je platná hodnota. S tímto outputem má JSON-RPC `result` tvar `{"approved": 1, "resolved_metadata": {"score": 0.95}}` (také pro `approved: 0`). Metadata se vracejí jako objekt, nikoli JSON string. Deklarovaný output musí pocházet z úspěšného, nepřeskočeného kroku a jeho soubor musí existovat a obsahovat platný JSON objekt; pole, skaláry, `null` a nefinite čísla nejsou povolené. Agentis backend přijímá oba tvary odpovědi a metadata ukládá do `approves.resolved_metadata`.

Chybějící/neplatný deklarovaný output, failed/aborted run, timeout nebo chyba executoru jsou JSON-RPC error, nikoli `result: 0`. Obsah neplatných metadat se do chyby nevypisuje.

Approval run je v manageru oddělený od hlavního workflow stejného tasku, používá vlastní namespace/task label a neposílá `run.adapter_event`, completion outputs ani změny lifecycle. Stejné `approval_id` se stejným contextem a celými vstupními metadaty se v paměti připojí k běžícímu runu nebo vrátí jeho dokončený výsledek; jiné vstupy pod stejným ID jsou chyba. Pořadí klíčů JSON objektů nerozhoduje. Metadata se při zahájení zmrazí pro všechny kroky. Deadline prvního requestu je autoritativní i pro retry a při překročení cíleně abortuje resources daného attemptu. Manager drží nejvýše 1000 dokončených approval záznamů; registry nepřežije restart adapteru.

## Workflow runtime

Průběh `start` / `add_message`:

1. **Workspace** — `GitAdapterService` pro task scope založí nebo znovu použije worktree `<ADAPTER_WORKTREE_ROOT>/<task-safe-id>` na task větvi. Project scope běží přímo v `context.working_dir`.
2. **Prompt, role a přílohy** — adapter složí prompt z kontextu nebo follow-up zprávy. Pokud kontext obsahuje `project_role`, před prompt vloží tělo Markdown role z `.agentis/role/*.md`, vyhledané podle `name` v YAML front matteru nebo podle názvu souboru. Projektová role má přednost před `project_role.prompt` z Agentisu; vybraný text role je obalen tagy `<role>...</role>`, aby byl oddělený od hlavního zadání. MCP metadata se zatím nepoužívají. V režimu plného kontextu přidá pro podúkol strukturovaný blok `<parent_task_context>` s nadřazeným úkolem, jeho komentáři a všemi podúkoly, ale bez polí `attachments`; přílohy aktuálního úkolu materializuje do workspace. Nakonec přidá limit UltraCode: pokud `context.adapter.ultracode` (volba z Agentisu `ultracode`: `3`–`25` nebo `"unlimited"`) obsahuje číslo, připojí na konec promptu větu „Use the dynamic ultracode workflow with at most X agents. This is an upper limit, not a target: use only as many agents as the task actually needs.“ (strop je maximum, ne cíl); u hodnoty `"unlimited"` větu „Use the dynamic ultracode workflow.“ bez počtu; obě varianty doplní větou „For each agent in the dynamic workflow, choose a suitable model (openai/gpt-6.3-astra, opus, sonnet, or haiku) and set the corresponding effort.“ a instrukcí, že agent s OpenAI modelem musí dostat `adapter: 'opencode'` (např. `await agent('Navrhni řešení.', { model: 'openai/gpt-6.3-astra', adapter: 'opencode' })`); při vypnutém UltraCode (volba chybí) se nic nepřipojuje. Volba `ultracode_sequential: true` přidá větu „Prefer run the workflow agents sequentially.“ (Agentis ji ukládá explicitně, výchozí je `true`). Volba `ultracode_models` (řetězec oddělený čárkami, `claude` a/nebo `astra`; chybějící nebo prázdná = obě) zúží větu o výběru modelu: jen `claude` → „(opus, sonnet, or haiku) … Do not use OpenAI models.“ bez instrukce `adapter: 'opencode'`; jen `astra` → „use the model openai/gpt-6.3-astra … Do not use Claude models.“ s instrukcí `adapter: 'opencode'`. Při zapnutém UltraCode adapter navíc exportuje do env kroků workflow `AGENTIS_ULTRACODE_MODELS` (např. `claude,astra`), aby ji mohl použít i skript workflow nebo runtime ultracode.
3. **Výběr workflow** — pojmenovaná akce použije `<name>.yaml`, project scope `project.yaml`, ostatní runy `default.yaml`. Projektový soubor má přednost před bundled fallbackem z `ADAPTER_BUNDLED_WORKFLOW_DIR` (předá se jako `search_paths` enginu). YAML validuje, interpoluje a vyhodnocuje až engine; adapter zapíše `prompt.md`, `context.json` a `spec.json`.
4. **Kontrola** — synchronně `agentis-workflow check --spec <run_dir>/spec.json`: engine načte a zvaliduje workflow, vyřeší executor, ověří images a busy stav. Nevalidní workflow (exit `2`) vrátí `start` chybu s textem ze stderr, busy (exit `3`) vrátí 409. Odpověď `start` (`action`, `task_id`, `attempt`, `namespace`, `executor`, `workflow`, `workflow_file`, `steps`) vychází z výstupu `check`.
5. **Spuštění** — manager zapíše `spec.json` (bez secretů; `AGENTIS_SERVICE_TOKEN` jde jen v env child procesu přes `pass_env`), zaregistruje run a spustí `agentis-workflow run --spec … --events jsonl` v nové process group a background reader thread. Ten pořídí source snapshot, události enginu převádí na `run.adapter_event` a status registry a po skončení čte `result.json`. `start` / `add_message` proto vrací rychle a bez `session_id`.
6. **Reporting** — průběh kroků (`started`, `success`, `failed`, `skipped`) jde jako `run.adapter_event` se stejnými payloady jako dřív; agentí krok s `agentiscode` může navíc průběžně posílat session ID a aktivitu. Po doběhnutí manager z `result.json` aplikuje outputs (completion komentář, přílohy, artefakty z `artifact-staging/` v run dir, session ID) a followup akce, které engine již vyhodnotil podle `if`.

Manager blokuje start, pokud v tomto procesu už eviduje aktivní workflow stejného tasku, chybou 409 (busy); evidence není sdílená mezi procesy. Výjimkou je `add_message`: pokud task má aktivní workflow, `WorkflowManager.interrupt()` ho zastaví (SIGTERM enginu, čeká až `ABORT_WAIT_SECONDS`) a teprve pak spustí nový běh se zprávou; agent pokračuje přes `AGENTIS_SESSION_ID` (resume session, kterou agent nahlásil Agentisu už při startu). Přerušený běh pokračuje pod stejným `run_id`, proto už do Agentisu ani do status registry nic nereportuje (žádný `step_failed`, `idle`, outputs ani `run_finished`) — jinak by Agentis run ukončil a task přepnul do review. Když se engine nezastaví včas, `add_message` vrátí 409. Po vyhodnocení diffu na konci runu se kopie aktuálního stavu smaže a ve zdrojovém snapshotu zůstane jen obsah souborů, které run změnil nebo smazal; `undo` proto vrací jen je (a odstraní nově vzniklé soubory), později upravené soubory, kterých se run nedotkl, nechá být. `undo` funguje jen se snapshotem dostupným v in-memory evidenci. Pojmenovaná workflow snapshot nevytvářejí a po přepsání evidence tasku proto může `undo` vrátit chybu; project scope naopak obnovuje přímo projektový workspace. Syntaxi YAML, executory, outputs a CLI enginu popisuje dokumentace v repozitáři `agentis-workflow` (`docs/workflow.md`, `docs/cli.md`).

## Volitelný `agentiscode`

`agentiscode` je samostatný produkt a Python balíček. Adapter na něm nemá instalační ani importovou závislost. Pokud je příkaz dostupný na hostu nebo ve workflow image, lze jej použít jako běžný krok; podporuje původní parametry včetně `--task-id` a `--run-id`, průběžnou aktivitu v Agentisu, session output a finální komentář. S předaným `--run-id` dokončení celého runu nadále vlastní workflow orchestrátor.

## Komunikace s Agentisem

Veškerý reporting jde přes `AgentisJsonRpcClient` jako HTTP JSON-RPC na `AGENTIS_ENDPOINT`. Běžné metody používají `X-Auth-Token`; metody v `SERVICE_TOKEN_METHODS` (například komentáře a session activity) používají `X-Service-Token`, pokud je service token nastaven. Bearer autentizace patří pouze WebSocket spojení, které adapter iniciuje vůči Agentisu.

| Metoda | Kdy |
| --- | --- |
| `run.adapter_event` | Průběh lifecycle a workflow kroků (`started`, `success`, `failed`, `skipped`) |
| `run.store_session_id` | Po založení session — Agentis si session přiřadí k runu |
| `session.store_activity_log` | Průběžný snapshot aktivity agenta (zprávy/tool cally) |
| `task.add_agent_comment` | Completion komentář s přílohami, artefakty, status změnou a followup akcemi |

Selhání průběžné telemetrie je best-effort a loguje se na stderr; selhání některých závěrečných workflow RPC může podle místa volání shodit zpracování runu. Autentizační tokeny jsou uloženy v settings, ne v běžném run payloadu. `RunStatePayload.safe_dump()` je však aktuálně pouze `model_dump()` a neprovádí rekurzivní scrub libovolných tokenových hodnot vložených například do `context.headers`; citlivá data proto do kontextu nepatří.

## Konfigurace (env / `.env`)

| Proměnná | Default | Význam |
| --- | --- | --- |
| `AGENTIS_ENDPOINT` | `https://agentis.cz/api` | HTTP JSON-RPC endpoint Agentisu |
| `AGENTIS_API_TOKEN` / `AGENTIS_TOKEN` | `1234` | API token; `AGENTIS_API_TOKEN` má přednost. HTTP jej posílá jako `X-Auth-Token`, WebSocket jako Bearer |
| `AGENTIS_SERVICE_TOKEN` | — | Token pro service RPC (`X-Service-Token`) a callbacky agentího kroku |
| `AGENTIS_WS_ENDPOINT` | `wss://agentis.cz/api/adapters/passive/ws` | WebSocket endpoint; výsledná hodnota musí být `ws(s)://`, mimo localhost `wss://` |
| `AGENTIS_ADAPTER_ID` | — | Identita adapteru vůči Agentisu (povinné; lze předat `--id`) |
| `ADAPTER_HOST` / `ADAPTER_PORT` | `0.0.0.0` / `8001` | Status HTTP server |
| `ADAPTER_PUBLIC_URL` | odvozeno nebo — | Veřejná URL adapteru; bez ní se může odvodit z `K8S_SERVICE_NAME`, `K8S_NAMESPACE` a `K8S_SERVICE_PORT` |
| `ADAPTER_WORKTREE_ROOT` | `<repo>/worktrees` | Kořen pro task worktrees |
| `ADAPTER_PROJECT_RUN_ROOT` | `/tmp/agentis` | Run soubory project scope a pojmenovaných workflow (mimo worktree) |
| `ADAPTER_BUNDLED_WORKFLOW_DIR` | `<repo>/workflows` | Fallback workflow, pokud projekt nemá vlastní soubor |
| `ADAPTER_NAMESPACE_PREFIX` | `Task` | Prefix Kubernetes namespace pro číslované tasky |
| `ADAPTER_SHUTDOWN_GRACE_PERIOD` | `0` | Sekundy čekání na doběhnutí práce při shutdownu (0 = bez limitu) |
| `WORKFLOW_EXECUTOR` | `kubernetes` | Executor workflow kroků (`kubernetes` / `docker` / `local`), pokud ho neurčí YAML |
| `AGENTIS_WORKFLOW_COMMAND` | `agentis-workflow` vedle běžícího interpretu, jinak z `PATH` | Příkaz enginu (shlex); adapter volá jen CLI. `kubectl` a `docker` konfiguruje engine |
| `AGENTIS_WS_HEARTBEAT_INTERVAL`, `AGENTIS_WS_MAX_MESSAGE_SIZE`, `AGENTIS_WS_RECONNECT_*` | viz `common/config.py` | Ladění WebSocket transportu |

## Observabilita

- Každá přijatá WebSocket zpráva a každý HTTP požadavek má stručný jednořádkový JSON záznam na stdout (`Incoming request`). WebSocket uvádí známou RPC metodu a velikost zprávy (počet znaků pro text, bajtů pro binární zprávy); neznámé metody a neplatný JSON mají označení `unknown` a `invalid_json`. HTTP se loguje po dispatchi a uvádí metodu a šablonu route, případně `unknown`. Těla, ID, hlavičky, query parametry ani konkrétní hodnoty v URL se nelogují.
- `GET /health` — liveness.
- `GET /status` — snapshot status registru: stav WebSocket spojení, běžící/dokončené runy, statistiky od startu.
- `GET /log?after=&limit=` — in-memory ring buffer strukturovaných záznamů poslaných přes `log_json`; nezahrnuje automaticky Python logging, stderr ani log soubory kroků.
- `GET /runs/{run_id}/log?after=&limit=` — krátký in-memory activity feed runu, nikoli stdout/stderr executoru; neznámý run vrátí 404.
- `GET /docs`, `/redoc`, `/openapi.json` — standardní FastAPI dokumentace read-only HTTP endpointů.

## Testy

`tests/test_api.py` jsou in-process integrační testy Pydantic kontraktu a dispatcheru; helper v `tests/support.py` payload předá přímo dispatcheru, nejde o síťový end-to-end test. Hlavní oblasti:

- adaptérová strana workflow (spec, check, události, outputs, abort, approval) proti falešné binárce `tests/fake_agentis_workflow.py`: `tests/test_workflow_manager.py`,
- integrace se skutečným enginem z venv a validace bundled workflow přes `agentis-workflow validate`: `tests/test_workflow_engine_integration.py`, `tests/test_bundled_workflows.py`,
- workflow engine (schema, executory, scheduler) je testovaný v repozitáři `agentis-workflow`,
- WebSocket transport a reconnect: `tests/test_passive_websocket.py`,
- HTTP klient a autentizační hlavičky: `tests/test_agentis_rpc.py`,
- observabilita a shutdown: `tests/test_status.py`, `tests/test_shutdown.py`,
- snapshoty a screenshoty: `tests/test_source_snapshot.py`, `tests/test_screenshots.py`.

Celá sada se spouští přes `poetry run pytest -q`; statická kontrola přes `poetry run ruff check .`.
