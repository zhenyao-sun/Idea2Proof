"""Synthetic tests of the Dot-managed research ledger and its two ZIPs."""

from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

import intake
import project_package
import state
import workflow
from test_intake import make_pdf, source_data
import test_state

ASSETS = test_state.ASSETS


class WorkflowTest(unittest.TestCase):
    def test_resume_and_deliver_only_reviewed_current_sources(self):
        run = test_state.Ledger()
        run.setUp()
        self.addCleanup(run.doCleanups)
        note = run.project / "note.md"
        note.write_text("Synthetic research note")
        request = {"note": {"input": str(note)}, "scope": run.scope(),
                   "coordinator": {"session": "synthetic-coordinator", "model": "gpt-6.2-sol",
                                   "effort": "medium", "evidence": "synthetic test"}}
        with patch.object(workflow, "verify_main", return_value="a" * 40):
            opened = workflow.begin(run.project, request)
        run.task = Path(opened["task"])
        run.data = opened
        self.assertEqual(opened["state"]["phase"], "setup")
        shutil.copyfile(ASSETS / "script-template.tex", run.task / "main.tex")
        shutil.copytree(ASSETS / "script-example", run.task / "components")
        pdf = run.project / "source.pdf"
        make_pdf(pdf)
        cited = intake.register_reference(run.project, {**source_data("2026-12-01"),
                                                        "pdf": str(pdf), "id": "study"})
        main = run.task / "main.tex"
        main.write_text(main.read_text().replace(r"\end{biblist}",
                        r"\bib{study}{article}{title={Synthetic reference},date={2026}}" + "\n" + r"\end{biblist}"))
        proof = run.task / "components/main-proof.tex"
        proof.write_text(proof.read_text() + "\n" + r"For attribution, see \cite{study}." + "\n")
        run.change("init")
        self.assertFalse((run.project / ".git").exists())
        self.assertTrue(run.data["state"]["checkpoints"][0]["files"])
        checkpoint = run.project / "checkpoint.zip"
        project_package.export_project(run.task, checkpoint, extra_refs=("study",))
        restored = project_package.import_project(checkpoint, run.project / "receiving")
        run.task = Path(restored["task_directory"])
        with patch.object(workflow, "verify_main", return_value="b" * 40):
            run.data = workflow.resume(run.task, {
                "coordinator": {**request["coordinator"], "session": "synthetic-receiver"},
                "confirmation": "synthetic receiving user accepts the handoff",
            })
        self.assertEqual(run.data["state"]["tool_release"], "b" * 40)
        self.assertFalse((run.task.parent.parent / ".git").exists())
        self.assertIsNone(run.data["state"]["goal"])
        self.assertEqual(run.evaluate({("main-proof", "sources"): [run.source_row(cited)]}), "route")
        run.result(run.action(role="simplification"), "no-simplification")
        run.change("advance")
        output = run.project / "final.zip"
        workflow.final_package(run.task, output)
        with ZipFile(output) as archive:
            self.assertIn("review.json", archive.namelist())
            self.assertEqual(archive.read("references/study.pdf"), pdf.read_bytes())
            self.assertIn("proof/main.tex", archive.namelist())
            for name in archive.namelist():
                self.assertFalse(name.endswith(("state.json", "original.md", "approval.json")))
        self.assertEqual(note.read_text(), "Synthetic research note")
        with patch.object(workflow, "verify_main", return_value="c" * 40):
            restarted = workflow.begin_from_final(run.project / "fresh", output, request)
        self.assertEqual(restarted["state"]["phase"], "setup")
        self.assertEqual(restarted["state"]["counters"], {"rounds": 0, "loops": 0, "explorations": 0})
        self.assertEqual(restarted["state"]["safe"], [])
        self.assertTrue((Path(restarted["task"]) / "research-note/main.tex").is_file())


    def test_import_migrates_legacy_copy_and_preserves_explicit_pause(self):
        run = test_state.Ledger()
        run.setUp()
        self.addCleanup(run.doCleanups)
        run.init()
        run.change("pause", kind="user", evidence="synthetic pause")
        archive = run.project / "old.zip"
        project_package.export_project(run.task, archive)
        initial_ledger = (run.task / state.STATE_FILE).read_bytes()
        imported = project_package.import_project(archive, run.project / "migrated",
                                                  migrate=workflow.migrate_restored_task)
        new_task = Path(imported["task_directory"])
        with patch.object(workflow, "verify_main", return_value="d" * 40):
            adopted = workflow.resume(new_task, {
                "coordinator": {**run.data["state"]["coordinator"], "session": "new-coordinator"},
                "confirmation": "synthetic revealed checkpoint",
            })
        self.assertEqual(adopted["state"]["phase"], "paused")
        self.assertEqual(adopted["state"]["pause"]["kind"], "user")
        self.assertIsNone(adopted["state"]["goal"])
        self.assertFalse((new_task.parent.parent / ".git").exists())
        self.assertEqual((run.task / state.STATE_FILE).read_bytes(), initial_ledger)
        self.assertEqual((new_task / "review-evidence/legacy-state.json").read_bytes(), initial_ledger)

    def test_verify_main_rejects_a_stale_clean_checkout(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source"
            clone = root / "clone"

            def git(*args, directory=root):
                return subprocess.check_output(["git", "-C", str(directory), *args], stderr=subprocess.PIPE).strip().decode()

            git("init", "--initial-branch=main", str(source))
            for message in ("initial", "advance"):
                (source / "marker").write_text(message)
                git("add", "marker", directory=source)
                git("-c", "user.name=Synthetic", "-c", "user.email=test@example.invalid",
                    "commit", "-m", message, directory=source)
                if message == "initial":
                    git("clone", str(source), str(clone))
                    with patch.object(workflow, "UPSTREAM", str(source)):
                        self.assertEqual(workflow.verify_main(clone), git("rev-parse", "HEAD", directory=clone))
            with patch.object(workflow, "UPSTREAM", str(source)):
                with self.assertRaisesRegex(state.Rejected, "official main"):
                    workflow.verify_main(clone)
            self.assertEqual(git("status", "--porcelain", directory=clone), "")

    def test_public_input_is_eligible_without_note_date_cutoff(self):
        with tempfile.TemporaryDirectory() as temporary:
            project = Path(temporary).resolve()
            pdf = project / "note.pdf"
            make_pdf(pdf)
            public = source_data("2020-01-05")
            note = intake.init_target(project, {
                **public, "input": str(pdf), "project_type": "research",
            })
            self.assertIsNone(note["cutoff"])
            original = intake.register_reference(project, {**public, "pdf": str(pdf)})
            later = intake.register_reference(project, {
                **source_data("2026-11-05"), "id": "later", "pdf": str(pdf),
            })
            allowed = intake.verify_citations(project, {"task_id": note["id"], "sources": [
                {"id": row["id"], "sha256": row["sha256"], "cited_locations_physical_pages": {"Example": [1]},
                 "citation_key": key}
                for row, key in ((original, "original"), (later, "later"))
            ]})
            self.assertEqual(len(allowed["sources"]), 2)

    def test_pause_and_recovery_reject_unauthorized_progress(self):
        run = test_state.Ledger()
        run.setUp()
        self.addCleanup(run.doCleanups)
        note = run.project / "sample.md"
        note.write_text("Synthetic recovery test")
        coordinator = {"session": "fixture-coordinator", "model": "gpt-6.2-sol",
                       "effort": "medium", "evidence": "synthetic"}
        with patch.object(workflow, "verify_main", return_value="e" * 40):
            run.data = workflow.begin(run.project, {
                "note": {"input": str(note)}, "scope": run.scope(), "coordinator": coordinator,
            })
            run.task = Path(run.data["task"])
            shutil.copyfile(ASSETS / "script-template.tex", run.task / "main.tex")
            shutil.copytree(ASSETS / "script-example", run.task / "components")
            run.change("init")
            run.change("pause", kind="user", evidence="synthetic explicit pause")
            ledger_file = run.task / state.STATE_FILE
            before = ledger_file.read_bytes()
            with self.assertRaisesRegex(state.Rejected, "research task is paused"):
                run.change("advance")
            with self.assertRaisesRegex(state.Rejected, "research task is paused"):
                run.change("source-resolve")
            self.assertEqual(ledger_file.read_bytes(), before)

            journal = run.task / state.JOURNAL_FILE
            revision = run.data["state"]["revision"]
            state.atomic_write(journal, state.json_bytes({
                "expected_revision": revision,
                "state": {**run.data["state"], "revision": revision + 1},
                "changes": {},
            }))
            with self.assertRaisesRegex(state.Rejected, "replacement session must restore"):
                workflow.resume(run.task, {"coordinator": {**coordinator, "session": "other"}})
            self.assertTrue(journal.is_file())
            self.assertEqual(ledger_file.read_bytes(), before)
            resumed = workflow.resume(run.task, {"coordinator": coordinator})
            self.assertEqual(resumed["state"]["revision"], revision + 1)
            self.assertEqual(resumed["state"]["phase"], "paused")
            self.assertFalse(journal.exists())


class ResearchFixture(unittest.TestCase):
    def setUp(self):
        self.run = test_state.Ledger()
        self.run.setUp()
        self.addCleanup(self.run.doCleanups)
        note = self.run.project / "note.md"
        note.write_text("Synthetic research note")
        self.coordinator = {"session": "fixture-coordinator", "model": "gpt-6.2-sol",
                            "effort": "medium", "evidence": "synthetic host coordinator"}
        with patch.object(workflow, "verify_main", return_value="a" * 40):
            self.run.data = workflow.begin(self.run.project, {
                "note": {"input": str(note)}, "scope": self.run.scope(), "coordinator": self.coordinator,
            })
        self.run.task = Path(self.run.data["task"])
        shutil.copyfile(ASSETS / "script-template.tex", self.run.task / "main.tex")
        shutil.copytree(ASSETS / "script-example", self.run.task / "components")
        self.run.change("init")



class CoordinatorRefactorTest(ResearchFixture):
    def queue_fixer(self):
        self.run.change("advance")
        reviewer = self.run.bind(self.run.action(component="main"))
        self.run.result(reviewer, "nonpass", issue="Route relies on an unjustified bound.", location="Proof")
        self.run.pass_component("setting")
        batcher = self.run.action(role="batcher")
        self.run.result(batcher, "complete", issue_ids=[reviewer["token"]])
        return self.run.bind(self.run.action(role="fixer")), reviewer["token"]

    def block_fixer(self, **fields):
        fixer, issue = self.queue_fixer()
        staged = self.run.staged("fixer-work")
        self.run.result(fixer, "blocked", staging=str(staged.relative_to(self.run.task)),
                        issues={issue: {"status": "blocked", "evidence": "Direct substitution fails."}}, **fields)
        return fixer, issue

    def choose_route(self, **overrides):
        ledger = self.run.data["state"]
        return self.run.change("coordinator-refactor", **{
            "coordinator_session": ledger["coordinator"]["session"],
            "snapshot_digest": ledger["snapshot"]["snapshot_digest"],
            "route_id": "sum-of-nonnegative-terms",
            "plan": "Bound each of the terms directly.",
            "evidence": "The assumptions imply each of the three estimates.",
            "target_meaning_evidence": "The same variables, assumptions and lower bound are retained.",
            **overrides,
        })

    def test_blocked_route_then_distinct_refactor_applies_in_original_round(self):
        fixer, issue = self.block_fixer()
        before = self.run.data["state"]
        self.assertEqual(before["phase"], "refactor-needed")
        self.assertIsNone(before["pause"])
        self.choose_route()
        first = self.run.action(role="refactor")
        self.assertEqual((first["model"], first["effort"]), ("gpt-6.3-astra", "high"))
        self.assertIsNone(first["identity"])
        self.assertEqual(first["targets"], before["snapshot"]["targets"])
        self.assertEqual(first["round_state"], before["round"])
        binding = {"token": first["token"], "snapshot_digest": first["snapshot_digest"],
                   "session": "synthetic-fallback", "model": "gpt-6.2-sol", "effort": "high",
                   "evidence": "Synthetic alternate host launch receipt."}
        with self.assertRaisesRegex(state.Rejected, "failed requested launch"):
            self.run.change("bind", **binding)
        with self.assertRaisesRegex(state.Rejected, "fresh independent"):
            self.run.change("bind", **{**binding, "session": fixer["identity"]["session"],
                                       "model": first["model"], "effort": first["effort"]})
        fallback = {"failure": "Synthetic host rejected requested model availability.",
                    "comparison": "Synthetic compatible independent worker."}
        bound = self.run.change("bind", **binding, model_fallback=fallback)
        self.assertEqual(bound["history"][-1]["requested"], ["gpt-6.3-astra", "high"])
        self.run.result(self.run.action(role="refactor"), "blocked", evidence="First alternative omits the cross term.")
        blocked = self.run.data["state"]
        self.assertEqual(blocked["phase"], "refactor-needed")
        self.assertIsNone(blocked["pause"])
        for overrides in ({}, {"route_id": "renamed", "plan": "  BOUND each of the terms directly.  "}):
            with self.subTest(overrides=overrides), self.assertRaisesRegex(state.Rejected, "already attempted"):
                self.choose_route(**overrides)
        self.choose_route(route_id="complete-square", plan="Prove the bound by completing the square.")
        second = self.run.action(role="refactor")
        self.assertNotEqual(second["token"], first["token"])
        self.assertEqual(second["model"], first["model"])
        self.assertEqual(second["prior_blocked_routes"], [{
            "route_id": first["coordinator_route"], "plan": first["plan"],
            "evidence": "First alternative omits the cross term.",
        }])

        candidate = self.run.staged("square")
        (candidate / "components" / "main-proof.tex").write_text(
            r"Adding \(x\geq0\) to \(x^2\geq0\) gives \(x^2+x\geq0\), hence \(x^2+x+1\geq1\)." + "\n")
        self.run.result(second, "candidate", **self.run.proposal(candidate))
        continued = self.run.action(role="fixer")
        self.assertEqual(continued["identity"], fixer["identity"])
        self.assertEqual(continued["round"], before["round"]["id"])
        self.assertEqual(continued["staging"], self.run.proposal(candidate)["candidate"])
        self.run.result(continued, "candidate", **self.run.proposal(candidate),
                        issues={issue: {"status": "fixed", "evidence": "The dependency is justified directly."}})
        applied = self.run.change("apply-candidate",
                                  changes={"main-proof": {"meaning": "substantive", "meaning_evidence": "New proof."}},
                                  target_meaning_evidence="Same statement and conventions.", target_meaning_changes=[])
        self.assertEqual(applied["scope"], before["scope"])
        self.assertEqual(applied["counters"]["rounds"], before["counters"]["rounds"] + 1)
        self.assertEqual([item["updater"] for item in applied["history"] if item["kind"] == "apply"], ["proofreader"])
        self.assertFalse(any(item["kind"] == "user-decision" for item in applied["history"]))
        self.run.change("advance")
        fresh = self.run.action(role="reviewer", component="main")
        self.assertIsNone(fresh["identity"])
        self.assertNotEqual(fresh["snapshot_digest"], first["snapshot_digest"])
        self.assertNotIn("prior_blocked_routes", fresh)

    def test_outstanding_audit_source_and_user_pause_are_protected(self):
        self.run.change("advance")
        with self.assertRaisesRegex(state.Rejected, "settle outstanding work"):
            self.choose_route()
        setting = self.run.action(component="setting")
        self.run.result(setting, "nonpass", issue="Synthetic setting problem.", location="Setting")
        self.run.pass_component("main")
        batcher = self.run.action(role="batcher")
        self.run.result(batcher, "complete", issue_ids=list(batcher["issues"]))
        fixer = self.run.bind(self.run.action(role="fixer"))
        self.run.result(fixer, "waiting-source", source="fixture-source", required=True, location="Proof")
        with self.assertRaisesRegex(state.Rejected, "source wait"):
            self.run.result(self.run.action(role="fixer"), "blocked")
        with self.assertRaisesRegex(state.Rejected, "source waits"):
            self.choose_route()
        self.run.change("pause", kind="user", evidence="Synthetic user asked to stop.")
        with self.assertRaisesRegex(state.Rejected, "outstanding work"):
            self.choose_route()
        self.run.change("refactor-decision", decision="no-action", confirmation="Synthetic agreed no action.")
        with self.assertRaises(state.Rejected):
            self.choose_route()
        self.assertEqual(self.run.data["state"]["pause"]["kind"], "no-action")

    def test_target_meaning_changes_cannot_use_coordinator_authority(self):
        _, issue = self.block_fixer()
        with self.assertRaisesRegex(state.Rejected, "bound research coordinator"):
            self.choose_route(coordinator_session="another-chat")
        with self.assertRaisesRegex(state.Rejected, "current proof snapshot"):
            self.choose_route(snapshot_digest="stale")
        with self.assertRaisesRegex(state.Rejected, "user decisions"):
            self.choose_route(targets=["main"])
        self.choose_route()
        candidate = self.run.staged("different-target")
        target = candidate / "components" / "main.tex"
        target.write_text(target.read_text().replace(r"\geq", "<", 1))
        self.run.result(self.run.action(role="refactor"), "candidate", **self.run.proposal(candidate),
                        issues={issue: {"status": "fixed", "evidence": "Synthetic change proposal."}})
        with self.assertRaisesRegex(state.Rejected, "target meaning requires user refactor confirmation"):
            self.run.change("apply-candidate", target_meaning_changes=["main"], target_meaning_evidence="New hypothesis.",
                            changes={"main": {"meaning": "substantive", "meaning_evidence": "Different domain."},
                                     "lower-bound": {"transition": "substantive",
                                                     "transition_evidence": "Different preceding theorem."}})
        self.assertEqual(self.run.data["state"]["phase"], "apply")

    def test_real_decision_blocker_stays_paused(self):
        self.block_fixer(user_decision_required=True, evidence="Verified counterexample to the current target.")
        self.assertEqual(self.run.data["state"]["pause"]["kind"], "refactor")
        with self.assertRaisesRegex(state.Rejected, "honor user"):
            self.choose_route()
        self.run.change("refactor-decision", decision="no-action", confirmation="Synthetic agreement to stop.")
        with self.assertRaisesRegex(state.Rejected, "honor user"):
            self.choose_route()

    def test_missing_required_refactor_source_cannot_become_an_alternate_route(self):
        self.block_fixer()
        self.choose_route()
        refactor = self.run.bind(self.run.action(role="refactor"))
        self.run.result(refactor, "waiting-source", source="fixture-source", required=True, location="Proof")
        self.run.change("source-resolve", token=refactor["token"], snapshot_digest=refactor["snapshot_digest"],
                        status="unavailable", evidence="Synthetic source is missing.")
        self.assertTrue(self.run.action(role="refactor")["waiting"]["required"])
        with self.assertRaisesRegex(state.Rejected, "source waits"):
            self.choose_route(route_id="another")
        with self.assertRaisesRegex(state.Rejected, "resolve the source wait first"):
            self.run.result(self.run.action(role="refactor"), "blocked")

    def test_older_interrupted_round_survives_resume_and_checkpoint_transfer(self):
        with patch.object(state, "block_for_refactor", side_effect=lambda ledger, reason, **_:
                          state.pause(ledger, "mathematical-blocker", reason)):
            _, issue = self.block_fixer()
        before = self.run.data["state"]
        self.assertEqual(before["pause"]["resume"], "fix-interrupted")
        with patch.object(workflow, "verify_main", return_value="b" * 40):
            self.run.data = workflow.resume(self.run.task, {
                "coordinator": self.coordinator, "compatibility": "Synthetic schema 1 compatibility check.",
            })
        self.assertEqual(self.run.data["state"]["round"], before["round"])
        self.assertEqual(self.run.data["state"]["tool_release"], "b" * 40)
        archive = self.run.project / "interrupted.zip"
        project_package.export_project(self.run.task, archive)
        receiving = project_package.import_project(archive, self.run.project / "receiving")
        self.run.task = Path(receiving["task_directory"])
        with patch.object(workflow, "verify_main", return_value="b" * 40):
            self.run.data = workflow.resume(self.run.task, {
                "coordinator": {**self.coordinator, "session": "fixture-receiver"},
                "confirmation": "Synthetic authorized checkpoint transfer.",
            })
        with self.assertRaisesRegex(state.Rejected, "bound research coordinator"):
            self.choose_route(coordinator_session=self.coordinator["session"])
        self.choose_route()
        action = self.run.action(role="refactor")
        self.assertEqual(action["round_state"]["batch"], [issue])
        self.assertEqual(action["round_state"]["staging"], before["round"]["staging"])
        self.assertIsNone(action["round_state"]["fixer_identity"])
        self.assertEqual(self.run.data["state"]["counters"], before["counters"])
        self.assertFalse(any(item["kind"] == "user-decision" for item in self.run.data["state"]["history"]))
        self.assertIn("Direct substitution fails.", action["round_state"]["dispositions"][issue]["evidence"])
        self.assertEqual(action["tool_release"], "b" * 40)


class ClosingSimplificationTest(ResearchFixture):
    estimate = {
        "plan": "Derive the main inequality directly from the nonnegative terms.",
        "feasible": True,
        "estimated_reduction_percent": 10,
        "complexity_evidence": "Adding the nonnegative terms removes the auxiliary bound and its proof.",
    }

    def setUp(self):
        super().setUp()
        self.assertEqual(self.run.evaluate(), "route")

    def test_incomplete_and_below_threshold_proposals_leave_assessment_open(self):
        action = self.run.bind(self.run.action(role="simplification"))
        self.assertEqual(action["minimum_reduction_percent"], 10)
        before = (self.run.task / state.STATE_FILE).read_bytes()
        for changes, message in (
            ({"estimated_reduction_percent": 9.99}, "below the 10%"),
            ({"estimated_reduction_percent": None}, "percentage from 0 to 100"),
            ({"estimated_reduction_percent": True}, "percentage from 0 to 100"),
            ({"estimated_reduction_percent": "10"}, "percentage from 0 to 100"),
            ({"estimated_reduction_percent": float("nan")}, "percentage from 0 to 100"),
            ({"complexity_evidence": " "}, "concrete mathematical complexity evidence"),
            ({"feasible": False}, "proposed route is feasible"),
        ):
            with self.subTest(changes=changes), self.assertRaisesRegex(state.Rejected, message):
                self.run.result(action, "simplify", **(self.estimate | changes))
            self.assertEqual((self.run.task / state.STATE_FILE).read_bytes(), before)
            self.assertEqual(self.run.action(role="simplification")["token"], action["token"])
        for field in ("estimated_reduction_percent", "complexity_evidence"):
            with self.subTest(missing=field), self.assertRaises(state.Rejected):
                self.run.result(action, "simplify", **{key: value for key, value in self.estimate.items() if key != field})
            self.assertEqual((self.run.task / state.STATE_FILE).read_bytes(), before)

    def test_exact_threshold_queues_fresh_refactor_on_reviewed_checkpoint(self):
        reviewer = self.run.bind(self.run.action(role="simplification"))
        accepted = self.run.result(reviewer, "simplify", **self.estimate)
        action = self.run.action(role="refactor")
        self.assertEqual(action["snapshot_digest"], reviewer["snapshot_digest"])
        self.assertIsNone(action["identity"])
        self.assertEqual(action["route_result"]["session"], reviewer["identity"]["session"])
        self.assertEqual(action["route_result"]["estimated_reduction_percent"], 10)
        self.assertEqual(action["route_result"]["complexity_evidence"], self.estimate["complexity_evidence"])
        self.assertEqual(accepted["attempt"]["checkpoint"], accepted["checkpoints"][-1]["commit"])

    def test_above_threshold_attempt_keeps_post_review_comparison(self):
        self.run.result(self.run.action(role="simplification"), "simplify",
                        **(self.estimate | {"estimated_reduction_percent": 17.5}))
        candidate = self.run.staged()
        self.run.work_on_proof(candidate)
        self.run.result(self.run.action(role="refactor"), "candidate", **self.run.proposal(candidate))
        self.run.change("apply-candidate",
                        changes={"main-proof": {"meaning": "substantive", "meaning_evidence": "Synthetic new proof."}},
                        target_meaning_evidence="Unchanged theorem.")
        self.assertEqual(self.run.evaluate(), "compare")
        comparison = self.run.action(role="simplification")
        self.assertNotIn("minimum_reduction_percent", comparison)
        reviewed = self.run.result(comparison, "improved", evidence="The fully reviewed route is modestly simpler.")
        self.assertEqual(reviewed["history"][-1]["decision"], "keep")
        self.assertIsNone(reviewed["attempt"])
        self.assertEqual(self.run.change("advance")["phase"], "route")
        self.assertEqual(self.run.action(role="simplification")["minimum_reduction_percent"], 10)

    def test_completed_below_threshold_assessment_seals_same_version(self):
        action = self.run.action(role="simplification")
        main = self.run.task / "main.tex"
        before = main.read_bytes()
        self.run.result(action, "no-simplification", estimated_reduction_percent=6,
                        complexity_evidence="Only one auxiliary estimate can be shortened.",
                        evidence="The completed assessment found no other feasible route.")
        closing = self.run.change("advance")
        self.assertEqual(closing["phase"], "complete")
        self.assertEqual(closing["verification"]["approval"]["working_snapshot_digest"], action["snapshot_digest"])
        self.assertEqual(closing["verification"]["approval"]["route_review_result"]["estimated_reduction_percent"], 6)
        self.assertFalse(any(item["kind"] == "route-attempt" for item in closing["history"]))
        self.assertEqual(main.read_bytes(), before)

    def test_required_source_wait_cannot_close_assessment(self):
        reviewer = self.run.bind(self.run.action(role="simplification"))
        self.run.result(reviewer, "waiting-source", source="synthetic-source", required=True, location="Route assessment")
        self.run.change("source-resolve", token=reviewer["token"], snapshot_digest=reviewer["snapshot_digest"],
                        status="unavailable", evidence="The required source is unavailable.")
        with self.assertRaisesRegex(state.Rejected, "resolve the source wait first"):
            self.run.result(self.run.action(role="simplification"), "no-simplification")

    def save_pre_policy_attempt(self):
        # Simulate the earlier schema-1 receipt shape at a pending implementation.
        ledger = self.run.data["state"]
        for receipt in (ledger["attempt"]["route_review"], ledger["route"]):
            for field in ("estimated_reduction_percent", "complexity_evidence", "feasible"):
                receipt.pop(field, None)
        state.atomic_write(self.run.task / state.STATE_FILE, state.json_bytes(ledger))

    def test_resume_reassesses_older_staged_but_unapplied_candidate(self):
        self.run.result(self.run.action(role="simplification"), "simplify", **self.estimate)
        candidate = self.run.staged()
        self.run.work_on_proof(candidate)
        self.run.result(self.run.action(role="refactor"), "candidate", **self.run.proposal(candidate))
        self.save_pre_policy_attempt()
        with self.assertRaisesRegex(state.Rejected, "reassess the pending simplification"):
            self.run.change("apply-candidate")
        before = self.run.data["state"]
        with patch.object(workflow, "verify_main", return_value="b" * 40):
            self.run.data = workflow.resume(self.run.task, {
                "coordinator": self.coordinator, "compatibility": "Synthetic schema 1 compatibility check.",
            })
        resumed = self.run.data["state"]
        self.assertEqual(resumed["snapshot"], before["snapshot"])
        self.assertEqual(resumed["counters"], before["counters"])
        self.assertEqual(resumed["safe"], before["safe"])
        self.assertTrue(candidate.is_dir())
        self.assertEqual(resumed["phase"], "dispatch")
        self.run.change("advance")
        reassessment = self.run.action(role="simplification")
        self.assertIsNone(reassessment["identity"])
        self.assertEqual(reassessment["prior_attempts"][-1]["decision"], "reassess")
        self.assertEqual(reassessment["prior_attempts"][-1]["proposal"], before["proposal"])

    def test_adoption_reassesses_older_pending_route_after_explicit_resume(self):
        self.run.result(self.run.action(role="simplification"), "simplify", **self.estimate)
        self.run.change("pause", kind="user", evidence="Synthetic user asked to pause.")
        self.save_pre_policy_attempt()
        archive = self.run.project / "paused.zip"
        project_package.export_project(self.run.task, archive)
        restored = project_package.import_project(archive, self.run.project / "receiver")
        self.run.task = Path(restored["task_directory"])
        with patch.object(workflow, "verify_main", return_value="b" * 40):
            self.run.data = workflow.resume(self.run.task, {
                "coordinator": {**self.coordinator, "session": "synthetic-receiver"},
                "confirmation": "Synthetic accepted transfer.",
            })
        self.assertEqual(self.run.data["state"]["pause"]["kind"], "user")
        self.assertFalse(self.run.data["actions"])
        self.run.change("refactor-decision", decision="resume", confirmation="Synthetic explicit continuation.")
        self.run.change("advance")
        self.assertEqual(self.run.action(role="simplification")["minimum_reduction_percent"], 10)
