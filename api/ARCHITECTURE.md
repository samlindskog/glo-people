# Architecture: functionality levels

Every unit of functionality in `api/app` sits at one level. A level says who the unit is for and
what its result looks like; a module imports only lower levels (or listed peers at its own level),
and `tests/test_architecture.py` enforces it.

| Level | Name | Modules | Contract |
|---|---|---|---|
| 0 | Rules & adapters | `fields` (text toolkit: `fold`, `clean`, `distinct`, `sentence`), `names` (what a human name looks like: `is_full_name`, `title_case`, `looks_broken`, the company/handle/URL patterns), `history`, `normalize` (the parser; canonical forms for keyword/url/contact lookups), `property_specs` (typed specs plus the shared constants `IDENTITY_KEYS`, `DESCRIBES_PERSON`, `AUDIT_KEYS`, `MAX_ENUM_VALUE_CHARS`), `embedder`, `urls`, `config`, `db`, `mongo`, `auth`, `permissions`, `activity`, `observability`, `jobs`, `integrations/`, `safe_html` (authored HTML for the public boards: what a job description may contain, `clean` reports what it dropped) | pure functions, data shapes, provider calls; no app-level decisions. `fields.MAX_TEXT_CHARS` (about 5000 words) is the only cap on a text value, stored or shown to an agent |
| 1 | Stores | `ops` (the owned telemetry: `request_log` — one row per request, the API's own with the route template and `X-Request-Id`, nginx's over syslog with what the app never saw —, `app_log` — every warning and error with its traceback and request id —, `note()` for a page's or tool's facts on its request, pruned after `ops_retention_days`; `status`, `summary` and the reads behind the ops MCP), `properties` (registry, enum sets, name vectors), `people` (documents; the only writer; `Transaction` stages one document's changes for one compare-and-set commit, replaying them on a concurrent write; the write hooks run off the writer's path: a commit queues its `WriteInfo` and returns, one worker per process runs the hooks in commit order in a copy of the writer's context, `flush_writes` waits for the queue — the CLI before it exits, the API at shutdown for `write_hooks_drain_s` —, tests set `HOOKS_INLINE`; `reparse` is the batch API the reparse assistant drives; `find_candidates` finds the people sharing an identity key or name with a record; `merge_documents` folds a duplicate document into another, every entry kept with its own time and source; `duplicate_groups` lists documents sharing a LinkedIn URL or email), `embeddings` (passage vectors, one per history entry of every embeddable property — text and list types plus the specs that opt in: role, company, industry, location, city, entity_type, enrichment_passage; `sync_people` per batch, a tier change rewrites rows in place), `importer` (incoming records: CSV parsing — a preamble skipped, `fields.NULL_TOKENS` as empty cells, `fields.HEADER_ALIASES` and a caller's column mapping —, the plan for one record, the match of a record to a person; writes nothing), `boards` (glojobs.app in Postgres: the shared catalogue of companies, jobs and talent, each with sanitised HTML, and the boards — one page per person behind a UUID — holding ordered slug lists; `resolve` renders a board's items, skipping what is closed, hidden or gone; `talent_draft` prefills an entry from a person's record; every board and talent entry is a person's by foreign key to the mirrored `people` table, which the writers upsert and `sync_person`, the write observer, keeps current — a merge re-keys, a delete cascades; `ensure_person` turns a record into an id: a match is `PersonExists` with the id, several are `PersonAmbiguous`, only a stranger is created; `presence` is where a person is on glojobs.app; `GUIDE` is what an agent reads first; `audit_people` is the CLI's `boards-link`) | typed reads; writers return `WriteResult{person, changes}`; compare-and-set |
| 2 | Tools | `tools/search`, `tools/plan`, `tools/record`, `tools/store`, `tools/normalize`, `tools/repair`, `tools/site`, `tools/company`; `tools/invoke` (running one); `agents/common`, `agents/fakes` (model plumbing) | **one record, one shot**: a writing tool takes a `ToolContext` and only *stages* on its transaction; `tools.invoke` commits once after it returns, so a stopped tool has written nothing; activity through `ctx.emit`, Firecrawl spend on the context's budget; a Pydantic result for programs built on `history.Change` with `credits` and `calls`; no prose for humans; each tool's model agent is defined inside the tool |
| 3 | Assistants | per person: `assistants/enrich`, `assistants/normalize`, `assistants/update`; over batches: `assistants/merge`, `embed`, `reparse`; one item: `assistants/ask`; `assistants/base`, `runner`, `context`, `credits`; `assistants/auto_review` (the write observer that starts a `normalize` run over people written by human or API sources, debounced) | compose tools (per-person assistants change data only through `deps.tool`) or drive the level-1 batch APIs; return `text` for a human plus `changes`; every assistant is a run that persists its state, pauses, resumes, stops and survives a restart; the CLI executes its runs in its own process |
| 4 | Surfaces | `routers/`, `mcp_server`, `ops_mcp` (the read-only ops MCP and `/ops/health`, under `/ops/`; its answers fit one read: compact request rows or counts per group — route, path, host, status, client, tool, method —, the ledger without shapes unless asked, each call labelled with its conversation; reachable only over the ops tunnel: prod's nginx serves `/ops/` on :8800 for the laptop's tunnel address alone and answers 404 for it on the public hosts; the app itself answers only to the Hosts in `ops_hosts` and to no foreign Origin, against DNS rebinding), `cli`, `main` (the dispatcher: every request gets a request id and a row in the request log), `wiring` (the composition root both processes share: what reacts to a person write), `glojobs/` (the public glojobs.app pages: Jinja2 templates ported from the reference site, served under `/glojobs/`, no auth — the UUID is the secret, an unknown or disabled board and a slug the board does not list answer the same 404 page), `web/` | adapt tools (structured, non-blocking invocations with an event stream) and assistants (runs with an event stream; text + changes) to REST, MCP, CLI, UI; no logic. The web has six pages: People (search, Ask as a run, the import dialog: column plans, match sample, dry run or merge), a person (tools run as invocations with live activity and a Stop; the person's boards), Properties, Assistants (start any assistant; running runs with live activity, credits, Pause / Resume / Stop; history), Boards (the glojobs.app pages: a board's person — searched, or created on the spot —, kind, title, intro and ordered job / talent lists; the job and talent catalogues with an HTML editor and a sanitised preview), History (searches, activity) and Accounts (users, my API keys); the top bar shows the Firecrawl balance |

## The shared vocabulary: `history.Change`

```
Change{key, action: set | append | removed | normalized | flagged | property_created | enum_value_added | note,
       value, previous, flag}
```
Writers produce it (`people.Transaction`, through `update`, `create`, `update_norm`), tools return it
(`ToolResult.changes`), assistants carry it beside their text (`AssistantResult.changes`), surfaces
render it. `append` is a merge into the current value (list items unioned by `fields.fold`, a text
line added unless already present). `kept` is a value recorded in the history that does not replace
the shown one. `note` is something that did *not* happen and why (a normalised value dropped on
replay because its text changed concurrently); `assistants/review.describe` shows both.

**Which entry is shown** (`history.pick`): `h` is append-only and `v` is the shown value chosen from it
by the trust of each entry's source — a person's own edit (`ui`, `api`, `mcp`) outranks an assistant's
finding (`agent`), which outranks a bulk upload (`import`, `legacy`) — newest first within a class. An
entry flagged `derived` was computed from the value shown at the time (a list merge, a mechanical fix,
the repair agent's correction of a broken name, enrich's completion of a bare name, a rule's correction
of the kind) and supersedes the shown entry whatever its source, inheriting its trust. A weaker later
write is recorded and reported as `kept`; writing an earlier value again from a human surface restores
it. `python -m app.cli recompute-shown [--yes]` is the backfill (dry run reports the flips).

## Tools (level 2)

### The invocation contract

```
ctx = await invoke.make_context(person_id | None, source, principal, tier=…, source_doc=…, firecrawl=…, sink=…)   # None → 404; person_id None = a person the first commit creates
inv = invoke.invoke(tool, ctx, **kwargs)        # Invocation{id, status, events, result, credits, stop(), wait(), subscribe()}
result = await inv.wait()                        # or invoke.run(tool, ctx, **kwargs)
```

A writing tool is `tool(ctx: ToolContext, ...) -> ToolResult`. It reads `ctx.tx.view` (the record as
it will be), stages with `ctx.stage(values, append=…, tier=…, src=…)` / `ctx.stage_norm(parsed)` (the
one write path: they stage on the transaction and emit the `write` events), reports registry changes
it made with `ctx.tx.record_catalog`, and narrates with `ctx.emit(kind, message, **data)` (`step`,
`agent`, `provider`, `write`, `note`, `error`; the invocation adds the final `result`). Attribution
rule: an agent's verdict is written under the context's source (`agent <assistant>/<agent>`),
deterministic code under `system/<tool>` (the parser `system/normalize`, mechanical fixes
`system/repair`), a value copied from a file under its provenance (`import <file> row n`); a merge or a
correction of the shown value is staged `derived`. It never
writes: the invocation's driver commits `people.Transaction` once after the tool returns (rebasing on
a concurrent write), so `stop()` before that point leaves the record untouched and removes the
unused properties and enum values the tool created. A tool that calls another tool hands it
`ctx.child(agent)`: same transaction, same budget, same activity, the assistant prefix kept
(`enrich/storage` → `enrich/normalizer` → `enrich/repair`) — one commit for `store → normalize →
repair`. The model agent's tool calls and retries become `agent` events
(`run_agent(..., on_event)`), each paid Firecrawl call a `provider` event (`Budget.on_charge`).

| Tool | Call | Result |
|---|---|---|
| search | `run_search(SearchRequest)` | `SearchResponse` (read-only; `record_search` keeps the history) |
| plan | `plan_search(question, tier, filters, Tuning)` | `PlanResult{request: SearchRequest, rationale}` |
| record | `write(ctx, values, tier, append)` | `ToolResult` — the smallest write (keys in `append` merge into the current value); assistants and the merge's verbatim copies write through it |
| store | `store(ctx, passage, StoreOptions{max_new, near_duplicate, overflow, locked, audit_key})` | `StoreResult{changes, confirmed, ignored, conflicts, created_properties, redirected, to_notes, dropped, evidence, normalization}` — the agent's proposal is checked before anything is staged (evidence quoted from the passage, fold-compared; `locked` keys may only be confirmed; a confirmation needs a current value; every labelled line accounted for; a new-property proposal naming an existing key is redirected); list and `notes` writes append; facts beyond `max_new` are appended to notes or, with `overflow="ignore"`, dropped and reported; `audit_key` stages the passage itself in the same commit when anything was filed or confirmed; audit properties (`property_specs.AUDIT_KEYS`) are never shown to the agent as current values |
| normalize | `normalize(ctx, NormalizeOptions{allocate, max_new_values, agent, repair, force})` | `NormalizeResult{changes, agent_called, unmapped, merged, allocated, rejected, repair}` — the parser first (`system/normalize`; keyword, url and contact properties get their canonical lookup form here and are never asked of the agent), then, with `agent`, the normaliser for number / boolean / date / enum values the parser could not map (an enum text is merged into an existing value, stored as an alias, allocated as a new canonical value within `allocate` / `max_new_values`, or dropped), then, with `repair`, the repair tool when the record has no kind (or `force`) |
| repair | `repair(ctx, RepairOptions)` | `RepairResult{kind, name_source, signals, mechanical, agent_called, confidence, note, rejected, changes}` — mechanical fixes (`names.looks_broken`: mojibake, Title Case; `system/repair`), then — unless a full name behind a LinkedIn profile URL with nothing looking wrong settles it as a Person without a model call — the agent: `record_kind` (Person / Company / Unidentifiable, allocatable), a full name only from the record's own evidence (`property_specs.DESCRIBES_PERSON`, clipped by `DESCRIBE_CLIP`), misfiled values moved (an append on the target); never a data provider (the normalise assistant enriches a nameless person before repair); the kind is common sense (a human first name alone is a Person; a full name with a LinkedIn profile URL is a Person whatever the agent says; Unidentifiable only with nothing identifying) |
| site | `read_site(deps, name, url, markdown, links, follow_cap)` | `SiteFindings` (read-only; takes the agent plumbing's `AgentDeps`, not a `ToolContext`, because it stages nothing) |
| company | `research_company(deps, company, candidate, context, allow_search, pages_cap)` | `CompanySummary` (read-only; `AgentDeps` likewise) |

Tools may use other tools (`store → normalize`, `normalize → repair`, `plan → search`) and the agent plumbing; never
assistants or surfaces.

### The closing review (level 3, shared)

`assistants/review.review(deps, repair, force, allocate, max_new_values)` is the one closing step of
every per-record item: the normalize tool with repair on, under the agent name `normalizer` (so the
entries read `<assistant>/normalizer` and `<assistant>/repair`), returning the dict every item
carries as `result["review"]` (`kind, name, name_source, mechanical, note, rejected, repaired,
unmapped, merged, allocated, rejected_values, agent_called`); `describe(review, changes)` is its one
line for a human. Enrich, normalise and merge all end with it; nothing else re-judges a record.

## Assistants (level 3)

Each spec carries a one-line `description` and a long-form `details` text (the full functionality
spec), both returned by `GET /api/assistants` and MCP `list_assistants`; the Assistants page shows
the details in a "How it works" toggle on the card.

| Assistant | Scope | Items | Item result |
|---|---|---|---|
| ask | single (`people:read`) | the question (`options.question`, tuning, tier, filters) | `{text, citations, request, rationale, total, results, search_id}`; MCP `ask_people` calls `ask()` directly for a synchronous answer |
| enrich | people (selector `linkedin`) | one per person | `{text, changes, skipped, not_found, storage, passage, passage_hash, stored, confirmed, providers, review, credits, …}`; the data providers (`enrich/providers.py`: People Data Labs then FullEnrich by default, `options.providers`, `provider_policy="gaps"` asks the next one only for what is still missing) are asked in order and `budget.worst_case` must fit the item cap; identifiers are written directly (the employer's site as `company_website`, the person's own as `website`), everything prose- or tag-like from the providers and the site reader is one labelled passage the storage step files through the store tool (`max_new` = the run's `max_new_properties`, default 0; `overflow="ignore"`; `locked` = every key the ladder wrote itself; `audit_key="enrichment_passage"` keeps the passage in the same commit), then the shared closing review; a redo skips a paid step whose entry is already on the record (TTL), a refresh whose passage is unchanged makes no storage call |
| normalize | people (selector `name`) | one per person | `{text, changes, skipped, enrich, review, agent_called, unmapped, merged, allocated, rejected}`; the parser runs first (free, `agent=False`), then a person-looking record with a LinkedIn profile URL and still no full name is enriched (the enrich ladder on the same item and budget, `refresh` on; not again within the enrich TTL), then the shared closing review judges the completed record (forced when the record was Unidentifiable; the enrichment's own review counts when it settled a kind) |
| merge | batches | `MergeOptions{tier (created people only), max_new_properties, agent, review, dry_run}`; one item per incoming record: the surface parses a CSV (`importer.parse_csv`), creates its columns (`properties.ensure`) and groups the rows of one person (`merge.items_for_csv`), or `prepare` takes `records` (dicts; MCP `merge_person` merges one synchronously via `merge_one`) | `{text, changes, skipped, person_id, created, match{decision, tier, keys, candidates}, plan{direct, agent, unknown}, written, filed, review}`; `importer.match_record` decides by a shared identifier (email, phone, LinkedIn, GitHub, the file's ID, on canonical forms), else a unique or corroborated name, else `new`; several plausible people → item `skipped` with the candidates, nothing written; known values that are not long prose go verbatim through the record tool (`Source("import", file, "row n")` or the surface's), long prose and unknown keys to the store tool as labelled lines (`overflow="notes"`, `locked` = the verbatim keys), then the review; a dry run reports match and plan only. The runner takes `person_id` from the item result when the item had none |
| update | people | one per person; `UpdateOptions{values, append, tier, review, dry_run}` | `{text, written, kept, review, changes, skipped}` — the same edit on many people through the record tool under the starter's source, then the review when a property changed; `dry_run` reports `would`. The bulk edit behind "mark everyone from that upload as plus two" |
| embed | batches | `EmbedOptions{fields, batch}`; everyone or `person_ids`; property-name vectors synced in `prepare` | `{text, vectors}` per batch |
| reparse | batches | `ReparseOptions{force, batch}` | `{text, written}` per batch (`people.reparse`) |

`python -m app.cli import [--dry-run --no-agent --no-review --map HEADER=KEY]|embed|normalize --all|recompute-shown [--yes]` create these runs (import = a merge run) and execute them in the CLI
process (`worker = cli:<pid>`), printing the events; the API's scheduler leaves a run alone while
its owner heartbeats. Other CLI commands: `dedupe [--yes]` (documents sharing a LinkedIn URL or email: same name merged, oldest kept; else listed), `properties` (the catalog with coverage), `drop-property
<key>… [--yes]` (removes test leftovers: documents, vectors, registry; refuses spec keys),
`providers [--alexandria]` (the enrich ladder's provider table and, free, the Firecrawl catalogue's
people-data tools with live prices and inputs).

### Runs

The runner persists runs, items and events (`workflow_runs`, `workflow_run_items`,
`workflow_run_events`; the `workflow` column holds the assistant key). One scheduler per process
(`worker` = `api:<pid>` or `cli:<pid>`) dispatches the queued items of the runs it owns
round-robin, up to `assistant_concurrency` items in flight for the whole process, each item in
its own Logfire trace and inside the starter's context. Items are people (`person_id`), batches
or rows (`payload`), or the single item of a one-shot assistant (`scope`).

```
queued ──start──▶ running ──pause / credit cap / account credits──▶ pausing ──in-flight done──▶ paused ──resume(options)──▶ running
running ──all items done──▶ done        running | pausing | paused ──stop──▶ cancelled (in-flight tools stopped, queue skipped)
```

Credits: each in-flight item reserves its worst case (`spec.item_cap`; `spec.describe_cost`
tells a plan what the options cost and warns about a dear choice); when the run's
`max_credits` is reached the run pauses with `pause_reason = credit cap` and a resume with a
higher cap continues it; a Firecrawl 402 requeues the item and pauses every run that spends
(`account credits`). `done`, `failed` and `credits_used` are kept per item end. The owner
heartbeats every `run_heartbeat_s`; the API adopts a run whose worker is gone (none, stale beyond
`run_stale_s`, or any `api:` worker at startup), requeueing its running items (`attempts`; an
item interrupted `item_max_attempts` times fails). An item still running after `item_timeout_s` fails as `timed out`
(nothing written: tools stop on cancellation), and every model and embedding request has
its own deadline and retry count (`model_timeout_s`, `model_max_retries`), so one hung
request cannot hold a run. Shutdown cancels in-flight items (their tool
invocations roll back), requeues them and releases the runs, so a deploy loses nothing. Every
tool event during an item is persisted with the item and published on the in-process hub;
`runner.subscribe` replays then follows (polling the table for a run another process owns).
Events of runs finished more than `run_events_retention_days` ago are pruned.

## Surfaces (level 4)

REST: `POST /api/search` (tool), `POST /api/search/plan` (tool), `POST /api/search/ask`
(assistant, synchronous), `POST /api/people/import` (multipart CSV → a merge run; form `dry_run`, `agent`, `review`), `POST /api/people/import/preview` (column plans, match decisions of the first rows), `POST /api/people/merge` (one record now). `GET /api/people/find?name|email|phone|linkedin|github` (identity lookup: the merge assistant's match decision), `POST /api/people/{keep}/merge/{drop}` (fold a duplicate). The upload endpoints take `columns` (JSON header → key | id | skip). Runs: `GET /api/assistants`, `POST /api/assistants/{key}/plan` (the estimate before a run), `POST /api/assistants/{key}/runs` (a people assistant takes exactly one selector: `person_ids`, `from_run` — the people another run touched —, `where` filters with `tier`, or `all_with_field`; merge takes `records`), `GET /runs?status=active`,
`GET /runs/{id}` (+ `/items?status&after&limit`, `/events` as Server-Sent Events replayable with
`Last-Event-ID`), `POST /runs/{id}/pause | resume {options} | stop` (`cancel` is an alias); `GET
/api/credits` is the Firecrawl balance with the credits the running assistants reserve. A writing tool on one record is non-blocking: `POST
/api/people/{id}/store`, `/store/file` and `/normalize` answer 202 with the invocation (`?wait=true`
blocks for the result), `GET /api/invocations/{id}` has its state and result, `GET
/api/invocations/{id}/events` streams its activity (Server-Sent Events, replayable with
`Last-Event-ID`), `POST /api/invocations/{id}/stop` stops it before the commit (409 when too late).
MCP mirrors them: `search_people` (`tier` is one tier or a list; a semantic result carries `at_or_above`, the hit counts at a few tighter thresholds), `get_people` (up to 50 records in one call), `plan_search`, `store_about_person`, `normalize_person` return
tool results and forward the activity as progress notifications while they run; `ask_people`
returns text; `find_people` is the identity lookup; `merge_people` folds a duplicate; `merge_person` merges one record and `enrich_person` enriches one (each a one-item run waited for, `runner.run_one`); `list_assistants`,
`start_assistant` (the same selectors, `records` for merge, `wait_seconds` to return the run finished), `plan_run` (the same selectors: people selected, what an enrichment can work on and would skip, the recent cost per item from `runner.history_averages`, estimated credits/tokens/minutes, the balance, a recommended `max_credits`), `get_credits`, `list_runs`, `get_run` (items with a compact result summary and `progress`: percent, items per minute, ETA, credits per done item, model tokens), `pause_run`, `resume_run`,
`stop_run` drive runs. Every item result carries `tokens` (the model usage of its agent calls, summed by `agents/common.USAGE`). The server instructions are a playbook for an agent acting for a non-technical person. `POST /api/assistants/{key}/runs` ignores empty ids in `person_ids` and
answers 422 when none is left.
Boards (glojobs.app): `GET|PUT|DELETE /api/boards/companies/{slug}`, `/api/boards/jobs[/{slug}]` (`?company&status&q`), `/api/boards/talent[/{slug}]` (`?status&q&person_id`; `GET /api/boards/talent/draft?person_id` prefills from a record), `POST /api/boards/preview` (the sanitised form of a fragment), `GET|POST /api/boards`, `GET|PATCH|DELETE /api/boards/{id}` (a GET resolves the items, each with its `url`), `GET /api/boards/guide`, `GET /api/boards/presence/{person_id}`; a talent PUT or a board POST takes `person_id` or `person` (a record): a match answers 409 `person_exists` with the id to pass, several 409 `person_ambiguous` with the candidates; writes need `people:write`, every PUT returns `stripped` (the tags the sanitiser dropped). MCP mirrors them (`boards_guide` first; `get_person` carries `glojobs.boards` and `glojobs.listed_on`): `list_board_companies`, `upsert_board_company`, `list_board_jobs`, `get_board_job`, `upsert_board_job`, `delete_board_job`, `list_board_talent`, `get_board_talent`, `upsert_board_talent` (a `person_id` drafts the gaps), `delete_board_talent`, `list_boards`, `get_board`, `create_board` (`person_id`, or `person` = a record matched or created through `merge.merge_one`), `update_board` (lists replaced, or `add_* / remove_*` in place), `delete_board`. The public pages: `GET /glojobs/`, `/glojobs/{uuid}`, `/glojobs/{uuid}/roles/{slug}`, `/glojobs/{uuid}/people/{slug}`, `/glojobs/static/*`; prod's nginx serves glojobs.app by mapping its root onto `/glojobs/`, dev reaches the prefix directly (`GLOJOBS_PUBLIC_URL` carries the base the links and the UI use).
Every REST handler and MCP tool docstring starts with its kind ("Tool:" / "Assistant:").
The MCP transport (`mcp_server.build_app`) is stateless streamable HTTP with SSE responses: a call that finishes within 15 s answers plain JSON, a longer one streams with a keepalive ping every 15 s, so Cloudflare (100 s without bytes) and nginx (300 s) never cut it. No tool blocks longer than `MAX_WAIT_S` (50 s, under Claude Code's default 60 s per call): `merge_person`, `create_board` and `start_assistant` hand a run still going back as `running` with its `run_id`. `list_properties`, `GET /api/properties` and the agents' catalog prompts read the coverage counts from the shared cache (`people.coverage(max_age_s=people.COVERAGE_MAX_AGE_S)`, ten minutes): a stale cache is answered at once and one background scan refreshes it, so only a process's first call waits for the scan; the CLI's `properties` is exact. `find_people` / `GET /api/people/find` answer a match with the person's current values (`person`), so an agent writes without a read first; `get_person` also takes `person_id`; `find_people(records=[…])` decides up to 50 records in one call (`importer.match_many`: `matches` in order, the matched `people` once by id). A merge record's keys go through `importer.alias_record` (header spellings and `fields.HEADER_ALIASES`: `Phone` → `phone_number`), so a key an agent spells like a column is written verbatim instead of reaching the storage agent as an unknown key. The server instructions are short and head-first — clients show only their start — with the one-call recipe for each task (batch lookups, `ask_people` for a question, `start_assistant("merge", records=…)` for several people) and the details in the tool descriptions. An unknown property key — in a write, a filter, a sort or a semantic field — is refused with the keys it probably meant (`properties.unknown_message`). Literal filters: `contains` / `starts_with` on a keyword property match the folded `norm.v` with a case-sensitive regex, so Mongo scans that property's index keys instead of every document (a case-insensitive regex can use no index); every typed property's `norm.v` is indexed; a literal search counts the collection only when its page is full. `APIKeyAuth` notes the JSON-RPC method of every POST on the request's ops row (`attrs.method`), beside the tool of a `tools/call`, so the connector's handshake and the POST it holds open for minutes are named in the request log and in `ops_summary.mcp_other_posts`, apart from the tools' latency in `mcp_tools`.

Outages (`app.outages`, level 0): a classifier over the providers' exceptions — OpenAI through pydantic-ai's categorised errors or the SDK's own (the embeddings client), Firecrawl's typed errors — into `Outage{service, kind: credits | auth | not_configured | rate_limit | unavailable}` with a plain-words `message` that says what to do, and the last outage noted per service until a call to it goes through (`run_agent`, `embed_texts`, a paid Firecrawl call, the balance read). The MCP tools answer an outage with its message (`_tool_error`); the runner pauses a run whose item hit one that `pauses_run` — credits or a rejected key; a missing key fails the item fast with the message — (pause_reason "openai credits", "openai auth", "account credits"…, cascading to every running run for OpenAI, to the credit-spending ones for Firecrawl) and requeues the item, so nothing fails one by one and resume_run continues; `run_one` reports the pause with the message; `get_credits.services` shows the last failure per service.

## Backups

Outside the application: `deploy/backup.sh` runs on glousfr1 as root (`make prod-backup`, `prod-backups`, `prod-restore STAMP=…`, `prod-backup-timer`) and dumps both databases — Mongo's `glo` as a gzipped mongodump archive, Postgres's `glo` as a pg_dump custom-format file — into `/var/backups/glo-people/<stamp>/` with a MANIFEST (checksums, the release, the people count), `latest` pointing at the newest and the newest 14 kept; `prod-backup` also copies the new backup into `./backups`. `restore <stamp>` stops the API, verifies the checksums, replaces both databases and starts it again, after the stamp is typed back. `install-timer` makes it nightly (03:15 UTC). Neither the API nor either MCP can reach any of it.

## Observability

Two systems, deliberately separate. **Logfire** holds the agents: every pydantic-ai run with its model requests and the HTTP calls its tools make, each assistant item as its own trace (`observability.setup`). **The owned telemetry** (`app.ops`) holds the application's record of its own running, in the same Postgres: every HTTP request (the API's rows carry the route template, status, duration, client and `attrs` — a public page's `outcome`, the MCP tool called and whether it succeeded; nginx's rows, shipped as JSON over syslog/UDP to the API, carry what the app never saw, a 429 or a 502, with the CF-Ray), and every warning and error the app logs with its traceback and the id of the request it happened in. The `X-Request-Id` header on every response is the key between the two logs. The ops MCP (`app.ops_mcp`, `ops_status`, `ops_summary`, `ops_requests`, `ops_request`, `ops_logs`, `ops_errors`, `ops_mcp_calls`, `ops_activity`, `ops_runs`) and `/ops/health` read it, over the ops tunnel only: a direct WireGuard link from the laptop to glousfr1 (`deploy/ops-tunnel.sh`, wg1 10.89.0.1 ↔ 10.89.0.2), on which nginx exposes `/ops/` on :8800 to the laptop's address alone. The build's git sha is baked into the image (`GIT_SHA`) and reported by `ops_status`.