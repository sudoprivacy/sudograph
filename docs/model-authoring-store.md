# Transactional model authoring

`compiler.workspace` implements ordinary model edits without GitLab review. It
shares the checked YAML entrance with the optional GitLab publisher through
`compiler.model_contract`; neither path accepts generated HTML or caller-chosen
source paths. The existing publisher's review gates remain unchanged.

The canonical payload is YAML in a host-owned SQLite store. Each immutable
revision retains its parent, YAML, identity reservations, compiled model, shared
renderer HTML, deterministic context and host actor. HTML and context carry the
same model revision. These products are committed with the current-version
pointer and operation receipt in one transaction. Compiler or renderer failure
leaves the previous usable revision intact. This store is the authoring
authority; a Git export must be a derived history, not a second writable model.

## Operator registration

Register a complete read-only SQLite projection before exposing model tools:

```sh
python -m tools.model_workspace --source sqlite:///customer.sqlite --store models/customer.db --namespace customer --lang en
```

The default registers complete source structure without embedding record rows,
plus a private source binding in the host store. Version-bound MCP record reads
use the [bounded live source reader](source-records.md). The path is absent from
the canonical YAML, graph, context and contract. `--snapshot-records` explicitly
chooses a frozen record export instead. This private reader does not establish
row/field authorization: the host must authorize the complete registered source
on every call. The existing permission-aware gateway still needs a catalogue
adapter for customer scopes.

Registration is a deployment operation. Paths, namespace, locale, pointers and
the source baseline belong to the host. The command uses the same
[retryable registration boundary](source-registration.md) as the native host:
discovery, validation and projection compilation share one SQLite read
transaction. The canonical store owns the connection/coverage receipt. Retrying
the same operation and settings returns it without scanning again; a different
registration cannot rebind an existing store. Source relocation and rename
mappings are separate work; this does not replace the scanner's current path
identity or merge copied databases by their contents.

## Checked writes and concurrent sessions

`Workspace.apply(request, actor=host_actor)` accepts exactly:

```json
{"base_revision":"<revision from contract>","operation_id":"<stable retry identity>","model":"<complete checked YAML>"}
```

The source pin and registered namespace are enforced. Every branch passes the
business compiler and canonical identity registry before merging. Independent
processes serialize commits through SQLite. Disjoint edits merge by canonical
concept identity; changing an author key does not create a new concept. The
same definition, evidence document or view is atomic during a concurrent merge.
Conflicting changes return `MODEL_CONFLICT` with affected paths. A merged model
must pass the compiler again, including dependency and version checks.

`contract.write.document_schema` exposes the business YAML's JSON Schema: the
actual pinned baseline and namespace, required mappings, allowed fields and
enums, role/category conditions, evidence shapes and a minimal format example.
Field names and enums are shared with the compiler. This is tool-readable
reference data, not a workflow prompt or a second model. The example contains no
customer business facts and is never applied automatically. Source IDs still
come from the current context catalogue. Provenance quotes, reference meaning,
identity reservations and version history still require semantic compilation.
`review_status` and generated IDs belong to the compiler, not submitted YAML.

A real fresh-session trial exposed the missing contract: the model guessed one
field at a time from compiler errors. Structural rejection protected the source
but did not make the authoring experience acceptable. The exported format and
tests now verify that a new author can discover a compilable document through
the contract, while malformed fields are rejected by both the schema and the
compiler. No particular database or business definition is special-cased.

The same operation, payload and actor reuse the original receipt after restart
or a lost response. Reusing an operation ID for a different payload or actor is
refused. Retired identity reservations remain available to later revisions.

The host subprocess protocol is JSON lines:

```sh
python -m compiler.workspace --store models/customer.db --actor <authenticated-host-actor>
```

It exposes `contract`, `apply`, `read` and version-bound `context_read` operations.
The host-only `overview` operation reads the current revision/digest and source
registration receipt without transferring compiled model rows or HTML. It
reports recorded scan evidence, not current connection availability.
The context compiler emits MCP tool names and exact argument objects for this
host path; agents do not translate generic HTTP pointers themselves. The shared
renderer previews the same transport and registered pointers. Existing HTTP
context exports retain their original contract.
Only the host launches this process. It is not an authenticated public server.
The embedding service must authorize the project before every call and retain
its tenant/session binding. The subprocess cannot authorize a caller from YAML.

## Private calculation follow-ups

The authorized workspace host can send the following JSON lines.

```json
{"operation":"capabilities"}
{"operation":"contract"}
```

Use `contract.calculation_gaps.queries` verbatim for existing views. Each query binds
the original revision, context digest and business view. For a new model,
`write.document_schema.examples[1]` illustrates a recorded count with an estimate,
an unknown quantity and a reconciliation. The example uses illustrative values.
Check `calculation_gaps.binding` and use the supplied catalog request if needed.
Preflight the intended edit with its actual intent and input references.
After apply, use the receipt's revision and digest.

```json
{"operation":"calculation_gaps","revision":"<revision>","context_digest":"<digest>","view":"business:review"}
```

A checklist includes each declared (job, hook) once, even across imports.
Direct and downstream results may overlap. Never total their values as a loss.
A null result is unknown. A residual is the signed result minus its control
and is withheld when that control is outside the view. A zero residual does
not clear a declared question. Follow-up categories come from the author.
Missing classifications stay unspecified. Source pointers are structural
references, not proof of completeness or approval.

Check each item's `readiness` before requesting material. The same counts appear
in the checklist's `summary` and the view's `preflight.gap_summary`.

- `dispatch_ready` counts hooks with an owner, a declared category and a
  material request. `needs_details` counts the remaining hooks once. Their
  `blockers` can overlap (`unassigned`, `unclassified`, `missing_material`).
- A missing `follow_up` keeps the original `resolve_when` as `next_action`.
  That fallback cannot fill in a category or material. Ask the owner for both.
- `distinct_actions` and `reused_actions` count distinct instructions and
  those occurring more than once. `items_with_reused_action` counts all
  affected hooks. `items_with_reused_fallback` counts the ones using the fallback.
  `readiness.action_uses` compares case-folded text with whitespace collapsed
  in this view only. The original wording and hook identities are preserved.

Review repeated instructions and verify the actual recipient. The check accepts
a role as an owner. It cannot tell whether a person has accepted the task
or the material request is specific enough. It sends nothing.

For several authorized views at the same pin, use `capabilities.calculation_gaps.batch`.
Pass one to 32 distinct view names from the revision you intend to inspect.

```json
{"operation":"calculation_gaps_batch","revision":"<revision>","context_digest":"<digest>","views":["business:forecast","business:comparison"]}
```

`Workspace.calculation_gaps_batch` and private `context_read` with
`id="calculation_gaps_batch"` accept the same three inputs. The response
contains the shared pin and history audit plus `reports` in request order.
Keep that header with each report. Each report has its own `view`, `summary`
and `items`. A control visible in another report stays hidden here. When
combining tasks across views, match the same (job, hook) at the same pin
and retain per-view effects. Never add the view counts together.

One read transaction verifies the entire chain once per batch. Any invalid
view or failed check rejects the whole call. No verified state survives into
the next request. The trusted host must authorize the actor, workspace and
every requested view before the call and recheck before releasing results.
Caller-provided grants are rejected.

This private read verifies every revision and reports historical dependency
breaks. It cannot authorize publication. A malformed current citation blocks
the checklist. The public review and publication interfaces expose no such
operation. Reauthorize the project and actor on every host call.

### Ask only about unresolved evidence

Start with the returned `follow_up` worklist. Run permitted `reads` first.
Use `capabilities.calculation_gaps.follow_up` for the input schema and
add findings to the worklist's `prepare` request. One example finding is

```json
{"job":"plan","hook":"confirm","subject":"Forecast increment","checked":"The source contains only the recorded count.","observation":"unknown","input_refs":[]}
```

The response contains private drafts. A trusted host can use
`compiler.calculation_questions.ask` with `authorize(**target)` and
`ask_user(target, form)`. The former checks live access and returns None
or raises. The latter presents the form in the original conversation,
deduplicates sends and returns a list containing the matching `id` and
`value`. The host must enforce current access at delivery and validate
external references. It owns conversation identity and receipts.
Show the description and question together. If delivery is uncertain,
check the conversation before retrying. Keep the item open after a reply
and check the evidence before proposing a model change.

## Sudowork implementation boundary

The matching Sudowork branch introduces a project authority registry, separates
conversation ownership from RDF payload storage, refuses legacy RDF access to
registered Sudograph projects and selects canonical MCP tools from the persisted
authority. Creation and restoration read the current deterministic context.
Successful MCP edits emit a versioned `ontology.model-changed` event.

This is the first host adapter slice. It is not deployed product acceptance.
The [canonical review transport](canonical-review-transport.md) now serves the
same committed model and on-demand source pages through the existing authority
interface. Reload reads the latest successful revision. Native SQLite form
registration and project metadata are wired; authenticated standalone launch,
cloud connector registration, automatic review-page refresh, active-session
context refresh, durable ShareOne comment delivery, account revocation and the
Moss/WebUI provider still require implementation and joint acceptance. The
native local-profile transport does not establish multi-tenant authorization.
No new business-summary model call or production-data executor is included.

## Reproducible host-boundary acceptance

With Bun and both implementation checkouts available:

```sh
python -m tools.accept_workspace_adapter --sudowork ../sudowork --receipt adapter-receipt.json
```

On Windows, `--bun` may name the actual `bun.exe` when the interactive command
is a PowerShell wrapper. The test uses the real TypeScript client and Python
compiler against an unrelated SQLite fixture: two actors, separate worker
processes, compatible merge, incompatible edit, durable retry, one graph/context
revision and an unchanged source database. The context preloads zero rows.
The live source page is verified against that same fixture. CI runs this
cross-repository acceptance against an immutable paired Sudowork adapter revision
and retains the receipt; it does not rely on an author remembering to run it.
It also registers the source through the actual TypeScript client, verifies a
durable registration retry and checks the shared source-observation receipt.
This receipt proves the subprocess boundary, not browser or cloud deployment.
