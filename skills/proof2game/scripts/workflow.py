#!/usr/bin/env python3
"""Internal entry for a Dot-managed Idea2Proof research session."""

import argparse
import fcntl
import hashlib
import json
import shutil
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile

import intake
import manuscript
import project_package
import state

UPSTREAM = "https://github.com/zhenyao-sun/Idea2Proof.git"
FORMER_UPSTREAM = "https://github.com/zhenyao-sun/Proof2Game.git"
REPO = Path(__file__).resolve().parents[3]


def verify_main(repo=REPO):
    def git(*args):
        result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=60)
        if result.returncode:
            raise ValueError(result.stderr.strip() or "Git could not verify the Idea2Proof checkout")
        return result.stdout.strip()

    origin = git("remote", "get-url", "origin")
    state.require(origin in {UPSTREAM, FORMER_UPSTREAM}, "use the official Idea2Proof repository")
    state.require(not git("status", "--porcelain", "--untracked-files=all"), "use a clean Skill checkout")
    head = git("rev-parse", "HEAD")
    remote = git("ls-remote", "--exit-code", origin, "refs/heads/main").split()
    state.require(remote == [head, "refs/heads/main"], "fetch and load the official main commit before continuing")
    return head


def require_research(task):
    task = intake.resolve_task_path(task)
    state.require(state.root_target(task)["project_type"] == "research",
                  "this task requires legacy checkpoint migration before it can run as Idea2Proof")
    return task


def begin(project, request):
    head = verify_main()
    state.confirmed_scope(request)
    fields = {"entry": "research", "host": "codex-cloud", "tool_release": head,
              "scope": request["scope"], "coordinator": request.get("coordinator")}
    state.check_coordinator(fields["coordinator"], state.default_models()["coordinator"], "codex-cloud")
    if "models" in request:
        fields["models"] = request["models"]
    target = intake.init_target(project.resolve(), {**request["note"], "project_type": "research"})
    task = Path(target["directory"])
    prior = state.transact(task, {"op": "status"})
    state.require(prior.get("state") is None, "use resume for an existing verification")
    return {"task": str(task), **state.transact(task, {"op": "begin", **fields})}


def resume(task, request):
    head = verify_main()
    task = require_research(task)
    before = state.transact(task, {"op": "status"})
    ledger = before["state"]
    state.require(ledger, "restore a consistent checkpoint before resuming")
    session = state.check_coordinator(request.get("coordinator"), ledger["models"]["coordinator"], "codex-cloud")
    if state.pending_import(task, ledger):
        state.require(not before.get("pending_write") and not before.get("stale"),
                      "restore a consistent checkpoint before adopting")
        return state.transact(task, {"op": "adopt-package", "expected_revision": ledger["revision"],
                                     "tool_release": head, "coordinator": request.get("coordinator"),
                                     "confirmation": request.get("confirmation")})
    state.require(session == ledger["coordinator"]["session"],
                  "a replacement session must restore and adopt a private checkpoint")
    if before.get("pending_write"):
        before = state.transact(task, {"op": "recover", "coordinator_session": session,
                                       "expected_revision": ledger["revision"]})
        ledger = before["state"]
    state.require(not before.get("stale"), "restore a consistent checkpoint before resuming")
    if head == ledger["tool_release"]:
        return before
    return state.transact(task, {"op": "select-release", "expected_revision": ledger["revision"],
                                 "tool_release": head, "schema": ledger["schema"],
                                 "compatibility": request.get("compatibility")})


def migrate_restored_task(task):
    """Convert only a verified copy in the unpublished import staging directory."""
    target = state.root_target(task)
    if target["project_type"] == "research":
        return
    ledger_path = task / state.STATE_FILE
    state.require(ledger_path.is_file(), "legacy intake without a ledger needs a new confirmed workflow")
    ledger = state.read_json(ledger_path)
    state.require(ledger.get("scope") and ledger.get("coordinator"),
                  "legacy checkpoint lacks a confirmed scope or coordinator")
    phase = (ledger.get("pause") or {}).get("resume", ledger["phase"])
    state.require(phase in {"setup", "dispatch", "review", "explore", "route", "approved", "complete"}
                  and not (ledger.get("attempt") or ledger.get("proposal") or ledger.get("withdrawal")
                           or ledger.get("findings")),
                  "settle the legacy staged change, withdrawal or findings before migration")
    state.require(not (ledger.get("round") or {}).get("staging"), "settle legacy staged review work")
    # Retain the original ledger for audit and portable rollback. Recover gate
    # passes only when their snapshot and safe membership are both verifiable.
    state.atomic_write(task / "review-evidence" / "legacy-state.json", state.json_bytes(ledger))
    state.atomic_write(task / "review-evidence" / "legacy-intake.json", state.json_bytes(target))
    target["project_type"] = "research"
    target["cutoff"] = None
    state.atomic_write(task / "target.json", state.json_bytes(target))
    current = ledger.get("snapshot")
    retained = {}
    if current:
        for event in ledger["history"]:
            if event["kind"] != "round":
                continue
            for cid, review in event["round"]["reviews"].items():
                if cid not in ledger["safe"] or cid not in event["safe"] or review.get("verdict") != "pass":
                    continue
                records = {gate["gate"]: gate for gate in review["gates"]
                           if gate["snapshot_digest"] == current["snapshot_digest"] and gate["verdict"] == "pass"}
                retained.setdefault(cid, {}).update(records)
        by_id = state.components(current)
        retained = {cid: records for cid, records in retained.items()
                    if set(state.GATES[by_id[cid]["type"]]) <= records.keys()}
    old_pause = ledger.get("pause")
    ledger.pop("independent_paper", None)
    new_phase = "dispatch" if current else "setup"
    ledger.update(target=target, entry="research", goal=None, goal_fallback=None, goal_complete=None,
                  accepted_gates=retained, safe=[cid for cid in ledger["safe"] if cid in retained],
                  phase="paused" if old_pause else new_phase, round=None, actions={}, route=None,
                  delivery=None, delivery_requests={}, verification=None)
    ledger["models"] = {r: values for r, values in ledger["models"].items()
                        if r in {"coordinator", "reviewer", "batcher", "fixer", "explorer", "simplification", "refactor"}}
    for role in ("explorer", "refactor"):
        if ledger["models"].get(role, [None])[0] == "gpt-6.2-astra":
            ledger["models"][role][0] = "gpt-6.3-astra"
    if old_pause:
        old_pause["resume"] = new_phase
    state.retain_safe_evidence(ledger)
    state.record(ledger, "research-migration", retained=list(retained), original_phase=phase)
    state.atomic_write(ledger_path, state.json_bytes(ledger))


def final_package(task, output):
    task = require_research(task)
    output = output.parent.resolve() / output.name
    state.require(output.suffix == ".zip" and not output.is_relative_to(task),
                  "choose a new ZIP outside the task directory")
    with (task / "state.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state.require(not (task / state.JOURNAL_FILE).exists(), "recover the interrupted transaction first")
        ledger = state.read_json(task / state.STATE_FILE)
        state.require(not state.pending_import(task, ledger), "adopt the restored checkpoint before final delivery")
        verification = ledger.get("verification") or {}
        state.require(ledger["phase"] == "complete" and verification.get("outcome") == "verified",
                      "same-version mathematical and closing review must pass first")
        state.require(state.root_target(task) == ledger["target"], "the original intake binding changed")
        current, _ = state.parse_script(task / "main.tex", ledger)
        state.require(current == ledger["snapshot"], "the current proof differs from the accepted snapshot")
        approval = verification["approval"]
        sealed = state.confined(task, verification["approval_path"])
        state.require(state.read_json(sealed) == approval, "the sealed approval was modified")
        proof = sealed.with_name("main.tex")
        snapshot, full, (prefix, body, _, _), resources = manuscript.read_assembly(proof)
        state.require(snapshot["snapshot_digest"] == approval["snapshot_digest"], "the sealed proof was modified")
        keys = manuscript.retained_citation_keys(prefix, body, full["components"], resources)
        refs = {}
        records = {}
        accepted = ledger.get("accepted_gates", {})
        for cid in snapshot["cone"]:
            kind = state.components(snapshot)[cid]["type"]
            passes = accepted.get(cid, {})
            state.require(set(state.GATES[kind]) <= set(passes), f"final review records missing for {cid}")
            records[cid] = {"component": state.components(current)[cid],
                            "gates": {gate: {key: value for key, value in passes[gate].items() if key != "session"}
                                      for gate in state.GATES[kind]}}
            for rows in ledger["source_results"].get(cid, []):
                for source in state.source_citations(task, ledger, rows):
                    key = source["citation_key"]
                    if key in keys:
                        state.require(key not in refs or refs[key]["sha256"] == source["sha256"],
                                      f"conflicting citation bindings for {key}")
                        refs[key] = source
        state.require(refs.keys() == keys, "final citations missing reviewed PDFs: " + ", ".join(sorted(keys - refs.keys())))
        for name in ("digest", "ambient", "deps", "renderer_digest"):
            state.require(all(state.components(current)[cid][name] == state.components(snapshot)[cid][name]
                              for cid in snapshot["cone"]),
                          f"snapshot changed the reviewed component {name}")
        state.compile_script(proof.parent)
        public_approval = {key: value for key, value in approval.items() if key != "original_sha256"}
        evidence = {"schema": 1, "approval": public_approval, "scope": ledger["scope"], "review": records,
                    "dependency_snapshot": snapshot,
                    "references": {k: {f: v for f, v in r.items() if f not in {"pdf_path", "original_name", "target_relation"}}
                                   for k, r in refs.items()}}
        with TemporaryDirectory(prefix=".idea2proof-final-", dir=output.parent) as temp:
            archive_path = Path(temp) / "final.zip"
            with ZipFile(archive_path, "w", ZIP_DEFLATED) as archive:
                proof_files = {"main.tex", *resources, *(row["path"] for row in full["components"])}
                for name in sorted(proof_files):
                    archive.write(state.confined(proof.parent, name), "proof/" + name)
                for key, ref in refs.items():
                    data = Path(ref["pdf_path"]).read_bytes()
                    state.require(hashlib.sha256(data).hexdigest() == ref["sha256"], f"source changed: {key}")
                    archive.writestr(f"references/{key}.pdf", data)
                archive.writestr("review.json", state.json_bytes(evidence))
            with ZipFile(archive_path) as archive:
                state.require(archive.testzip() is None, "the final ZIP is damaged")
            output.hardlink_to(archive_path)
    return {"archive": str(output), "sha256": intake.digest(output),
            "snapshot_digest": snapshot["snapshot_digest"], "targets": snapshot["targets"]}


def begin_from_final(project, archive_path, request):
    """Treat a previous final ZIP as intake. Its verdicts cannot seed the ledger."""
    verify_main()
    project = project.resolve()
    project.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".idea2proof-intake-", dir=project) as temp:
        staged = Path(temp)
        with ZipFile(archive_path) as archive:
            contents = [entry.filename for entry in archive.infolist()]
            state.require(sum(entry.file_size for entry in archive.infolist()) < shutil.disk_usage(staged).free,
                          "insufficient workspace storage for the final ZIP")
            state.require(len(contents) == len(set(contents)) and "review.json" in contents,
                          "expected a final proof ZIP with unique members and a review record")
            for name in contents:
                if name == "review.json":
                    continue
                parts = project_package.portable_name(name)
                state.require(parts[0] == "proof" or (parts[0] == "references"
                              and len(parts) == 2 and parts[-1].endswith(".pdf")),
                              f"unexpected final ZIP member: {name}")
                output = staged.joinpath(*parts)
                output.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(name) as src, output.open("xb") as dst:
                    shutil.copyfileobj(src, dst)
            review = json.loads(archive.read("review.json"))
        snapshot, _, _, _ = manuscript.read_assembly(staged / "proof/main.tex")
        state.require(snapshot["snapshot_digest"] == review["approval"]["snapshot_digest"],
                      "final ZIP proof does not match its recorded snapshot")
        expected = review["references"]
        state.require({p.stem for p in (staged / "references").glob("*.pdf")} == expected.keys(),
                      "final ZIP reference files do not match their recorded bindings")
        for key, row in expected.items():
            path = staged / "references" / f"{key}.pdf"
            state.require(intake.digest(path) == row["sha256"], f"final ZIP reference changed: {key}")
        result = begin(project, {**request, "note": {"input": str(staged / "proof/main.tex")}})
        task = Path(result["task"])
        shutil.copytree(staged / "proof", task / "research-note")
        state.atomic_write(task / "research-note" / "historical-review.json", state.json_bytes(review))
        for key, row in expected.items():
            intake.register_reference(project, {**row, "pdf": str(staged / "references" / f"{key}.pdf")})
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("verify-main", "begin", "begin-final", "resume", "checkpoint", "restore", "final"))
    parser.add_argument("paths", nargs="*", type=Path)
    args = parser.parse_args()
    try:
        if args.action == "verify-main":
            result = {"commit": verify_main()}
        elif args.action in ("begin", "resume"):
            path, = args.paths
            result = (begin if args.action == "begin" else resume)(path, json.load(sys.stdin))
        elif args.action == "begin-final":
            project, archive = args.paths
            result = begin_from_final(project, archive, json.load(sys.stdin))
        elif args.action == "checkpoint":
            task, output = args.paths
            result = project_package.export_project(require_research(task), output)
        elif args.action == "restore":
            archive, destination = args.paths
            verify_main()
            result = project_package.import_project(archive, destination, migrate=migrate_restored_task)
        else:
            task, output = args.paths
            result = final_package(task, output)
        print(json.dumps(result, ensure_ascii=False))
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as error:
        print(json.dumps({"error": str(error)}, ensure_ascii=False), file=sys.stderr)
        raise SystemExit(2)


if __name__ == "__main__":
    main()
