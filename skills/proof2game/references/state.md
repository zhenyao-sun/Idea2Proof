# State and checkpoint commands

Run `python3 scripts/state.py --task TASK --status` from the skill directory.
`TASK` is the target-version work directory reported by intake. New tasks use
`PROJECT/.proof2game/<id>`. Existing `PROJECT/.mathgrove/<id>` tasks are opened
in place with their original Git and source records. The command resolves the
work directory by version ID in either location and stops if the ID occurs in
both. Its entrypoints are
`target.json` (intake receipt), `main.tex` (working assembly), and `state.json` (the verification
ledger). The original named by `target.json` is checked before using the ledger. Use script
operations to change the ledger. The commands record accepted judgments and real host
identities. Mathematical judgment belongs to the workers described in [workers.md](workers.md).

Send one operation as a JSON object on stdin or with `--request JSON_FILE`. The command returns
`state`, current dispatchable `actions`, the full `unsafe` list, any pending
`theorem_supplements`, and the stale and pending-write flags.
Each mutation after initialization takes `expected_revision` from the latest state. Reads and
recovery are revision-free. For parallel reviews, collect actual worker responses in parallel
and record them against the current revision one at a time. Retry a request rejected solely for
a concurrent revision after checking the action is still pending. A superseded token, changed
script or different host session never counts as a result.

To check session capacity, use `python3 scripts/state.py --task TASK --host-sessions -` with the normalized actual host inventory. It returns a read-only retirement plan; the coordinator verifies actual session state before acting.

## Initialization, dispatch, and completion

| Operation | Additional fields |
| --- | --- |
| `begin` | `entry` of `guided` or `verify`, actual `tool_release`, real `coordinator:{session,model,effort,evidence}`, and `scope:{confirmation,targets:[{id,number,statement}]}`. Use `host:"codex-cloud"` in Cloud. Use the user's actual confirmation and stable Main Results statement IDs. For unnumbered theorems use a source locator as `number`. Optional `models` overrides named roles except the specified unpublished-paper Writer launch. Optional `deliveries` maps requested product names to specific user-request evidence. This creates a setup checkpoint before `main.tex` is required. |
| `track-goal` | The real host receipt `goal:{id,evidence}`, or `goal_fallback:{reason,evidence}` with `unavailable` or `declined`. The same fields can be included in `begin`. Use this operation during setup or when reentering verification with unsettled tracking. When an unrelated Goal is present, preserve it and ask the user before action. |
| `init` | In setup, the latest `expected_revision` attaches `main.tex` to the recorded scope and tracking. For an existing script without a ledger, `init` may also take all `begin` fields and the Goal receipt or fallback in one operation. Manual refactor uses `entry:refactor`, the selected release, and concrete `reason`. Include an actual Goal receipt for a standalone action only if the user separately requested one. |
| `set-scope` | On the same manuscript version, pass the new user-confirmed `scope`. Keep the current Goal. The ledger archives interrupted review actions, retains valid evidence, and recalculates the dependency union. Finish or preserve staged writes at a recoverable boundary first. Use this to reconcile a resumed older ledger with the confirmed scope after an approved upgrade, while keeping its historical receipts. |
| `start` | Start a new verification after the previous run ended, using the same fields as direct `init`. An explicit abandonment of a paused verification takes `abandon_evidence` and, if its bound Goal remains open, `previous_goal_end:{id,evidence}` for the real recorded closure. |
| `takeover` | For macOS chats sharing the same directory, at a paused boundary record the transfer `confirmation` and new `coordinator` in the same format as `begin`. If previously Goal-bound, record `previous_goal_end:{id,evidence}` with the old Goal's actual closure and bind the new `goal` or eligible host fallback. Do this only after confirming the old chat is stopped at its checkpoint and the user chose transfer. Resume separately. |
| `adopt-package` | For a [private ZIP import](project-package.md), use the receiving `coordinator`, verified `tool_release`, and explicit continuation `confirmation`. For unfinished verification use this chat's own `goal` or applicable `goal_fallback`. Accepted evidence stays at its saved revision, and unfinished workers get fresh identities. |
| `advance` | After setup, dispatch the next work. At a same-version route pass, seal the verified script and return `state.verification`. After confirmed final withdrawal, record the ended verification with outcome `withdrawn`. After verification and any Goal close, activate explicitly requested deliveries. An approved legacy task may first need an external-theorem supplement. |
| `goal-complete` | When the verification endpoint is recorded and the actual host Goal has closed, save its matching `goal_id` and the observed closure `evidence`. Keep the actual verifier outcome distinct from the lifecycle receipt. Ledger-only verification ends when the verification receipt is recorded. |
| `select-release` | Actual `tool_release`, verified `compatibility`, and supported ledger `schema` (currently 1). Legacy workflows also require user `approval`; research uses the official main check in `workflow.py resume`. Retains completed results and rebinds unfinished actions. At a paused, unapplied review boundary, `restart_review:true` and `restart_review_evidence` archive the interrupted round and bindings without counting it. Settle an active application or prepared delivery before switching its release, except when an upgrade must first obtain a supplemental theorem review. |

The first round contains the confirmed target statements and their applicable
Main Results conventions. Each later round reviews unsafe components in the confirmed
dependency union plus applicable supplemental external-theorem reviews.
A supplement uses the component's bound legacy `sources` result and schedules only
`external_theorems`. The `reuse` result alone does not create a supplement. An unfinished
legacy round can finish with its saved gate positions. The ledger supplements any resulting
relevant old safe pass at the next boundary. A failed supplement goes through Fixer and a
fresh full review. `dispatch` schedules Explorer when no review work remains.
Explorer carries the computed union, proposed additions
and removals. The ledger applies the final structural union in manuscript order, removes the
old classification of each retired component, and marks an admitted or readmitted component
unsafe. Files and earlier results are retained. The loop counter increases only at completed
loop boundaries, and the round counter only after its updater. Each re-queued Reviewer action
contains its one gate and exact binding. Use [workers.md](workers.md) to prepare a scoped packet.
Keep all ledgers, sibling role output, paper URLs, and blocked evidence outside blind gates.

## Optional compact CLI response

For scheduling only, `scripts/state.py --compact` (status or transaction) and `scripts/review_dispatch.py --receipt ... --session ... --compact` return the current revision, phase, round ID, snapshot digest/cone, safe/universe IDs, selected release, exact actions and flags without repeating full historical ledger data. The full response is still the default. Read the real full ledger/status for evidence, detailed histories, role packets, and recovery. Compact mode does not change transaction validation, receipt binding, revision locking, or persisted ledger contents.

## Action receipts

Every action-specific operation includes the action's `token` and `snapshot_digest`.
`bind` also needs actual `session`, `model`, `effort`, and `evidence`. Bind a session only once;
a Reviewer continues with the same identity on subsequent gate tokens. `result`,
`replace`, and `fixer-progress` repeat the bound `session`. Each completed result or
replacement includes checkable `evidence`.

`review-bindings` takes a `bindings` array of ordinary `bind` fields to record observed fresh Reviewer sessions in one atomic transaction. Each row goes through the same token, snapshot, and independent session checks as `bind`. A rejected row leaves all bindings in that transaction unwritten. Bind only workers the host actually started.

When several distinct current Reviewer gates have returned, `scripts/review_dispatch.py --task TASK --batch-receipts FILE --compact` records them in one atomic ledger transaction. Supply a JSON array of objects with `session` (the observed returning host session) and `receipt` (the exact validated receipt object). Use `-` to read the array from stdin. Each row retains its independent packet and binding checks and its own history entry. A rejected row leaves the whole batch unwritten, so correct it or submit the other verified receipts separately. Dispatch each next gate only after recording its predecessor.

- Reviewer verdicts are `pass`, `nonpass`, and `waiting-source`. Nonpass also takes
  `location` and `issue`. Sources and reuse pass need `sources` with the actual intake
  records used (an explicit empty list when none). Include an ID, original SHA-256,
  and locators with nonempty physical page lists per [intake.md](intake.md). The runtime
  validates date, version, original digest, and intake completeness. A sources
  pass also reports `theorem_uses`, one object per theorem actually used, with
  `id`, `sha256` and `locator` matching `sources`, plus `statement` and `use`.
  A saved older sources receipt may omit `theorem_uses`. Source-blind gates receive
  no literature material or receipt.
- An `external_theorems` pass takes `theorems`, with `id`, `sha256`, `locator`
  and a one-sentence `reason` per theorem, or `[]` when none applies. If the
  Reviewer used specific material, include `materials` as a list of
  `{source,locator}` objects. A nonpass reports `issue` and `location`, and
  for a bound external theorem includes `theorem_finding` with the same
  identity fields, `kind` of `uncertain`, `proof-error` or `counterexample`,
  and `materials` if used. This evidence is distinct from `sources` and can
  include material after the script cutoff. If the Reviewer cannot resolve
  a doubt, return `nonpass`.
- Waiting-source takes `source` (the reference's stable project work key), `source_version`
  when an exact edition is required, `location`, and boolean `required`. Omit `source_version` when unknown.
  The runtime treats the earlier literal `unknown` as an omitted version. Identify the work in `evidence`.
  The other Reviewers may continue. Use `source-resolve` with `status` of `available`,
  `unavailable`, or optional-only `waived`, with the actual check or user response as
  `evidence`. For `available`, provide the ingested reference ID. Its work key and any specified version must match the wait.
  If the user explicitly chooses another eligible edition of the same work, include
  `version_override: {version, user_confirmation}` with the exact registered version and the user's decision.
  Both versions are recorded and the same Reviewer continues from the waiting gate.
  A pass after a required wait must cite the resolved reference ID and original SHA-256 with physical pages.
  For a Reviewer, `status: unavailable` with `user_confirmation` records that the user cannot obtain the source and releases the same gate to give a verdict. The Reviewer must record `nonpass` if the source is indispensable. An unconfirmed search failure leaves the wait in place. An optional waiver can resume the gate and is reusable while the source remains optional.
- After all Reviewer verdicts, Batcher returns `issue_ids`, a lossless ordered
  list of the entire batch. Include `groups` in a structured handoff. Each group
  supplies a nonempty `relationship` and its ordered `issue_ids`; the combined
  groups must match the full order. If a group copies each finding, the object
  must match the accepted record exactly with its `id` added. The ledger then
  queues one serial Fixer. The `pending_source_tokens` field is empty for a
  current batch. Older saved partial batches are gathered again after all verdicts.
  `fixer-progress` and Fixer results take optional `issues`, a map from issue ID to
  `{status,evidence}` for `fixed`, `resolved`, `irrelevant`, `clarified`, `disagreed`, or
  `blocked`, and the task-relative `staging` directory. The whole round must be
  accounted for. A blocked Fixer reports `blocked` and may set `attempt_infeasible:true`
  for a failed route attempt. Otherwise it returns `no-change` or `candidate`.
  For a concrete proof error or counterexample, the completed disposition also
  gives `theorem_resolution:{status,evidence,affected_components}` with
  `confirmed` or `refuted` and any additional actual affected component IDs.
  The ledger reopens matching uses when the finding is confirmed, including
  when a component's text did not change. List additional consumers that
  depend on the same claim through other citations or interfaces. Any `sources`
  submitted by the Fixer remain bound to the script cutoff.
- Explorer returns `no-change`, `candidate`, or a concretely evidenced `blocked`.
  Use `blocked` when a mathematical blocker needs refactor. A failed attempt to weaken a
  lemma, or an incidental defect Explorer cannot reliably address, goes to ordinary
  review as specified in [verification.md](verification.md).
- The public route reviewer returns `pass` or `nonpass`. The simplification reviewer
  returns `no-simplification` or `simplify`. A negative public verdict or proposed
  simplification takes a concrete `plan`. For research, `simplify` also requires
  `feasible:true`, a numeric `estimated_reduction_percent` of at least 10, and
  `complexity_evidence` explaining the mathematical basis against the current verified
  proof. A missing assessment or a below-threshold proposal leaves the review open.
  Use `no-simplification` with evidence of the completed assessment when no feasible
  candidate meets the threshold. If citing a candidate's estimate, record both
  `estimated_reduction_percent` and `complexity_evidence`. This verdict can close the
  review on the current snapshot. After implementation and new mathematical review,
  private comparison returns
  `improved`, `worse`, or `tradeoffs`. Tradeoffs also require the main coordinator's
  `decision` (`keep` or `rollback`) and `decision_evidence`.
- A Refactor implementation returns `candidate`, `no-change`, or `blocked`. A
  candidate from Fixer, Explorer, or Refactor supplies task-relative `candidate`
  (under `staging/`, a complete staged game script) and the parsed `candidate_digest` from `manuscript.py inspect CANDIDATE/main.tex --targets ID ...` using the action’s target IDs, when supplied.
  This does not apply it. The coordinator inspects compilation, evidence and the proposed
  effect, then submits the operation below. For a merged round, pass any newly resolved
  issues with their independent supporting reason. If issues remain, the Fixer continues
  the original batch with staged refactor changes.
- To replace a confirmed lost session, submit `replace`. The replacement Reviewer
  restarts only that component at its first assigned gate. A supplement retries
  only the external-theorem gate. A replacement Fixer gets original
  issues, dispositions and staging for verification and continuation. Neither step
  invents a result or increments a completed-round counter.

When Fixer confirms a hard flaw in the original public target, maintain `TASK/report.md`
with the exact version, locator, checkable grounds, impact, and any necessary detour.
Include `report_findings` with structured `id`, `location`, `original_conclusion`,
`evidence`, `verification`, and optional user-confirmed `confirmed_revision:
{new_conclusion,user_confirmation}`. See [writer.md](writer.md) for the downstream
meaning of these fields. The route action and delivery receipt bind the report hash.
External file or classification issues should be diagnosed, not marked passed.

## Writes, user decisions, and rollback

`apply-candidate` takes `target_meaning_evidence` and the list `target_meaning_changes`.
`changes` maps stable component IDs to an evidenced `meaning` or `transition` judgment
where the corresponding structural inputs or reader context changed. Each is
`equivalent` or `substantive`, with `meaning_evidence` / `transition_evidence` as applicable.
A renderer or hash change is a reason to obtain a judgment, not an automatic finding
about the underlying mathematics. Substantive dependency, convention, proof-pair and
statement-transition changes trigger affected existing reviews. Newly created and
previously retired components enter through Explorer. The command independently checks
the staged binding, recompiles and checks cross-references, and uses just the originating
updater.

In research, a mathematical blocker enters `refactor-needed`. A blocked Fixer, Explorer
or Refactor that has found a genuine user decision (for example a checked target
counterexample) supplies `user_decision_required:true` with the concrete evidence and
uses the user decision path. Report missing required PDFs via `waiting-source`. Existing
simplification attempts keep their rollback path.

When an evidenced viable route preserves all confirmed target meanings and membership,
submit `coordinator-refactor` with the latest `expected_revision`, bound
`coordinator_session`, current `snapshot_digest`, a stable `route_id`, concrete `plan`,
viability `evidence` and `target_meaning_evidence`. Use the same route ID for the same
mathematical approach. On a blocked implementation, read the negative evidence and
choose a materially different, evidenced route if available. Record a concrete pause
when progress really needs user input or a missing capability. The coordinator operation
cannot accept a user decision or clear a user, no-action, capability or source pause.
It uses the same candidate checks, updater and new independent reviews. Bind the
fresh worker only after observing its actual host launch, with the existing fallback
receipt if the configured launch failed.

After `workflow.py resume`, the same operation can use an older research ledger's
math-only `paused` interruption from Fixer, Explorer, Refactor or open proof obligations.
Read the saved blocker and current scope before choosing the route. The original round,
dispositions and staging remain bound. A checkpoint transfer keeps the former Fixer's
receipt and requires a new Fixer session if that role must continue in the receiving chat.

Use `pause` with `kind` (`user`, `capability`, or `refactor`) and `evidence` for a
concrete blocking condition. The paused phase and live action tokens are retained.
For a real user decision use `refactor-decision` with exact `confirmation` and
`decision` of `implement`, `resume`, `no-action`, `withdraw-last`, or
`maintain-withdrawal`. Implementation takes `plan`. A change to a target theorem's
mathematical meaning or membership also takes the exact list `targets` and the
confirmed staged `candidate_digest`. Do not edit the working script during discussion.
A confirmed no-action pause requires `replace_no_action:true` and evidence of explicit
user authorization before leaving it. Last-target withdrawal binds all remaining target
IDs and verified evidence. In a public project provide the verified `counterexample`
and `report_findings` for the report-only branch.

The runtime creates local Git checkpoints for the managed script and scripts' assets.
It uses the active project branch and preserves unrelated changes. It does not push a
project. `checkpoint` records an additional baseline if needed. When the phase is
`rollback`, call `rollback` with evidence of the failed attempt. It restores recorded
resource bytes and effective classifications without pruning the audit trail. New files
from a discarded route are archived. All counters and attempted-route records survive.
Put private comparison snapshots and render evidence under the task's top-level
`review-evidence/` directory and record their exact paths. That directory is not a
script asset, so rollback leaves its bytes and paths intact. It is for evidence,
not for assets included in the live or staged TeX.

When upgrading or adopting a research checkpoint, a pending simplification proposed
before the entry assessment was required returns to a fresh route review if its
candidate has yet to be applied. The original proposal, receipts and staged files
are retained as an unimplemented proposal for reassessment. Completed closing reviews
and attempts already applied continue through their saved verification or comparison steps.

If an application or rollback is interrupted, `recover` resumes its journal only from
the bound old or already applied bytes. It stops on unrelated external changes. If status
is stale without a journal, inspect the live files and existing checkpoint with the
coordinator. Preserve the user's independent edits separately and stage any approved
changes using the same workflow. Never reinitialize around an existing legacy ledger.

## Delivery

Use only the products the user requested. During verification or after its endpoint, record them with `request-delivery` and a `deliveries` object mapping each requested product to the user's actual instruction. Use `game`, `paper` for unpublished work, `referee` for a verified public manuscript, or `withdrawal-referee` for an explicitly requested public hard-error report after withdrawal. A request can also be recorded at `begin` or direct `init`. After verification and any bound Goal have closed, `advance` opens the requested products.

For a verified script use `state.verification.approval_path` and its adjacent sealed `main.tex`. For delivery the same binding appears in `state.delivery`. A public approval with `referee_comparison: true` binds comparison to the preserved original. Report-only withdrawal uses a distinct certificate with `snapshot_digest: null`. For a paper, use `state.delivery.paper_approval_path` and its adjacent `main.tex` as the retained approved script input. Historical paper approvals may use `approval_path`. The [paper handoff](writer.md#complete-paper) specifies the rest of the input and the compilation and file checks.

Submit `deliverable` for each product (`game`, `paper`, or `referee`) with the exact
`snapshot_digest` (including null for withdrawal), its `kind`, `status`, and `evidence`.
Statuses are `pending`, `blocked`, `checked`, and `delivered`. Checked takes the
task-relative `artifact` and its actual `sha256`. Current Writer receipts are revalidated against the retained Humanizer guide. Its version and source stay in the private project record.
Record actual user delivery after check. Track each requested product to delivery. Independent output problems affect only that product.

For a user-requested replacement referee report on the same approval, finish and verify the new Writer bundle, then hand over its editable Markdown file. Record a `deliverable` for `kind: referee` with `status: replacement-delivered`, the usual snapshot, artifact, sha256 and verification evidence, the previous report's `previous_sha256`, and a `message_receipt` for the new handoff. This replaces the referee entry in one transaction and records its predecessor in history. Use a fresh bundle. The same operation works after the guided task has finished.

For an incidental substantial math concern in the game or public referee report, the
`incident` operation takes `kind` (`script` or `counterexample`), the exact current
`snapshot_digest`, affected `components` when known, and specific `evidence`.
It revokes the affected approval, records prior receipts for replacement notices,
and reenters validation. The earlier Goal and closure remain in history. Record the new validation tracking with `track-goal` before dispatch. A counterexample concern is first rechecked by the queued
Fixer. Its result is `confirmed`, `refuted`, or `blocked`, with any revised
`report_findings`. A failed withdrawal ground can return to user refactor. Use the
game production flow for translation corrections.

For a concrete external-theorem defect found at delivery, use `incident` with
`kind: external-theorem`, the active snapshot and `theorem_finding` as above.
The ledger suspends the affected handoffs while Fixer checks the claim. A
`refuted` result resumes the earlier delivery. A `confirmed` result revokes
the approval and reopens matching consumers. Include any additional
`affected_components` as an array of IDs. If the check is `blocked`, the
delivery remains suspended.

During an unpublished game's shared-script incident, the current paper moves to
`state.independent_paper`. Use its `approval_path`, adjacent `main.tex`,
`snapshot_digest`, and `products.paper` to continue checking or delivering that
paper under its original input. A replacement `state.delivery` covers the game.
Track the retained paper and any requested replacement game until their individual deliveries. Use a current verified script for a new paper or revision. The retained input remains
available to check an already bound paper or its marked copy.
