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
