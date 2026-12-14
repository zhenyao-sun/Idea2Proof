# Dot-managed research workflow

Use the exact [requirements](../../../docs/requirements.md) as the behavioral authority. Older Proof2Game guides in this repository remain references for the mathematical machinery and legacy formats. Their startup, project-type, publication cutoff, Git, Goal and delivery instructions belonged to the former product.

## Dot and Codex handoff

The Dot keeps the official Skill repository address. Collect an existing Research Note and explicit confirmation of the complete proposed target list, even when the user originally named the targets. Incomplete drafts are acceptable. Target Theorems govern when the note differs. Give the session the exact authorized files and confirmed scope, and use a separate Codex Cloud Default Environment session and project directory for each task. For an arXiv input, use the exact pinned PDF and official publication evidence. For a PDF, follow the page-image transcription process in [intake](intake.md).

Clone or fetch the official main at each start or continuation. From the loaded checkout, run `python3 skills/proof2game/scripts/workflow.py verify-main`. An unreachable remote or a different HEAD means wait and retry with a clean, current checkout. Do not begin from a previously cached tag. The same verification runs inside begin, resume and restore. During work, the coordinator may update when safe and must preserve valid evidence and report compatibility limits before switching.

The Dot supervises interruption recovery and verifies the final attachment is accessible. The active session controls mathematical decisions and the ledger. Use the host's actual conversation and attachment features to relay material decisions between Dot and session as they arrive. Identify the task, ledger revision and affected step when handing off. Relay the received decision and immutable file identity, then acknowledge receipt in the other session. Reconcile against the current ledger before asking again or acting. An explicit user pause survives recovery unless the user explicitly requests continuation. Ask the user only for missing material or decisions requiring their involvement.

## Internal tools

Run `scripts/workflow.py begin PROJECT` with JSON on stdin. Give it `note:{input,...}` with the fields from the intake guide (the workflow supplies the research classification), `scope:{confirmation,targets:[{id,number,statement}]}`, and `coordinator:{session,model,effort,evidence}` from the real host. Optional `models` supplies role overrides as `[model,effort]` pairs. Use the resulting task directory. Generate the English Structured Proof with the existing two-section assembly, theorem labels and proof tree. Attach it using the state ledger's `init` at the returned revision. Keep exact original bytes and operate inside the dedicated task directory.

Use the mechanics in [state](state.md), [verification](verification.md) and [workers](workers.md) for the iterative mathematics only. Follow the verified action token, snapshot, scope and session bindings. Reviewers work independently and source-blind through the required early gates. Always attempt the configured worker model and effort using actual host launch. The Explorer, its same-session Optimizer and any fresh Refactor implementer use gpt-6.3-astra/high by default. Check the actual catalog for candidates only after deciding which configured launch to request. If actual launch fails, record the failure and comparison with a nearby model in the ledger's `model_fallback` receipt, then bind the actual successful independent session with its observed model and effort. Pause with a checkpoint if independence or a suitable available fallback cannot be established.

For an evidenced mathematical blocker with a viable route inside the confirmed scope,
use the [coordinator refactor transition](state.md#writes-user-decisions-and-rollback).
Dispatch its fresh Refactor and keep the original suspended round and updater, if any.
For a restored or upgraded research ledger paused at an older math-only interruption,
run the same transition after `resume` when its saved evidence supports proceeding.
Bring confirmed-target changes, required materials and explicit pauses through their
existing decision and recovery paths.

Use locally registered PDFs first. Public editions of the Research Note are eligible when independently verified under the same source and external-theorem gates. There is no target-date cutoff. Private sources and Lean formalizations are not proof authority. A mathematical publication may be eligible even when also formalized. Continue through the independent proof simplification and same-version closure described in the requirements.

## Checkpoint and delivery

Use `workflow.py checkpoint TASK new-checkpoint.zip` at consistent boundaries and when pausing. Make the archive privately accessible to the supervising Dot using a durable file attachment or private Library copy. Verify the recipient can resolve the exact attachment and checksum independently of the producer's workspace. Retain the last verified copy until a newer one is verified. For recovery in a fresh Default Environment, get the archive bytes and verify the checksum, run `workflow.py restore ARCHIVE NEW_PROJECT` and `workflow.py resume TASK` with the new coordinator receipt and receiving confirmation. Use the latest Skill checkout. The receiving ledger replaces unfinished worker identities according to the existing rules and preserves evidence and counts. Coordinate cessation of the old session before actual transfer. For continuation in the same session, also run `resume` with that session identity. Apply an explicit user-approved resume decision in the ledger when required.

After `advance` seals the successful verification, run `workflow.py final TASK OUTPUT.zip`. Give the user the single final ZIP and list the passed targets and verified version. Confirm access with the Dot before ending supervision. A withdrawn task has no success ZIP. A final ZIP can seed a new Research Note and reuse public reference originals, but all mathematical review runs afresh. It contains no recovery ledger.

For a new task from a previously delivered final ZIP, use `workflow.py begin-final PROJECT FINAL.zip` with a newly confirmed scope and actual coordinator. The retained proof becomes the Research Note and registered source PDFs are candidates for fresh review. Old verdicts and counters are not imported.
