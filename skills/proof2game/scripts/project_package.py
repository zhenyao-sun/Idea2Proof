"""Export and restore a private, independent Proof2Game project checkpoint."""

import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile
import unicodedata
from zipfile import BadZipFile, ZIP_DEFLATED, ZipFile

import intake
import manuscript
import state


MANIFEST = "proof2game-package.json"
FORMAT = "proof2game-project"
IGNORED = {".git", ".ssh", ".aws", ".codex", ".agents", "__pycache__", "node_modules",
           ".venv", ".ds_store", "state.lock", "intake.lock", ".receipt.lock",
           ".netrc", ".npmrc", ".pypirc", ".git-credentials", "credentials.json",
           "secrets.json", "auth.json", state.PACKAGE_RECEIPT}
SECRET_SUFFIXES = {".key", ".pem", ".p12", ".pfx"}


def excluded(part):
    name = part.casefold()
    return (name in IGNORED or name.startswith((".env", ".proof2game-stage-", ".intake-"))
            or Path(name).suffix in SECRET_SUFFIXES)


def portable_name(name):
    parts = name.split("/")
    if any(not part or part in (".", "..") or excluded(part)
           or any(ord(ch) < 32 or ch in "\\:" for ch in part) for part in parts):
        raise ValueError(f"Unsafe or excluded package path: {name!r}")
    return tuple(parts)


def walk_files(project, folder):
    relative = folder.relative_to(project).as_posix()
    portable_name(relative)
    path = state.confined(project, relative)
    if path.is_file():
        yield relative, path
    elif path.is_dir():
        for child in sorted(path.iterdir()):
            if not excluded(child.name):
                yield from walk_files(project, child)
    else:
        raise ValueError(f"Expected a regular project file or directory: {relative}")


def ledger_dicts(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from ledger_dicts(child)
    elif isinstance(value, list):
        for child in value:
            yield from ledger_dicts(child)


def reference_selection(project, files, ledger, extra):
    references = intake.catalog(project)
    known = {row["id"] for row in references}
    selected = {intake.identifier(ref) for ref in extra}
    work_keys = set()
    for row in ledger_dicts(ledger):
        if isinstance(row.get("reference_id"), str):
            selected.add(row["reference_id"])
        if isinstance(row.get("id"), str) and ("locators" in row or row["id"] in known):
            selected.add(row["id"])
        work_keys.update(row[key] for key in ("source", "work_key") if isinstance(row.get(key), str))

    cited = set()
    for path in files.values():
        if path.suffix == ".tex":
            for match in re.finditer(r"\\cite[A-Za-z]*\*?\s*(?:\[[^\]]*\]\s*){0,2}\{([^{}]+)\}",
                                     manuscript.uncomment(path.read_text(encoding="utf-8"))):
                cited.update(key.strip() for key in match[1].split(","))
    selected.update(row["id"] for row in references if row["citation_key"] in cited or row["work_key"] in work_keys)
    if missing := selected - known:
        raise ValueError(f"Missing registered references required by the checkpoint: {', '.join(sorted(missing))}")
    work_keys.update(row["work_key"] for row in references if row["id"] in selected)
    return sorted(selected), work_keys


def verify_checkpoint(project, task, ledger, reference_ids):
    target = intake.checked_record(project, "target", task.name)
    for ref in reference_ids:
        intake.checked_record(project, "reference", ref)
    if ledger is None:
        return
    state.require(ledger["schema"] == 1 and ledger["target"] == target == state.root_target(task),
                  "the saved ledger does not bind the preserved target")
    if ledger["snapshot"]:
        current, _ = state.parse_script(task / "main.tex", ledger)
        state.require(current["snapshot_digest"] == state.live_digest(ledger),
                      "the living script differs from its saved checkpoint")
        state.check_bound_sources(task, ledger)
    for entry in (ledger.get("proposal"), ledger.get("round")):
        if entry and (path := entry.get("path") or entry.get("staging")):
            state.require(state.confined(task, path).is_dir(), f"Missing staged work: {path}")
    if proposal := ledger.get("proposal"):
        candidate, _ = state.parse_script(state.confined(task, proposal["path"]) / "main.tex", ledger)
        state.require(candidate["snapshot_digest"] == proposal["snapshot_digest"],
                      "The staged candidate differs from the accepted proposal.")
    for entry in (ledger.get("verification"), ledger.get("delivery"), ledger.get("independent_paper")):
        if entry and (path := entry.get("approval_path")):
            approval_path = state.confined(task, path)
            state.require(state.read_json(approval_path) == entry["approval"],
                          f"The retained approval differs from the ledger: {path}")
            if entry["approval"].get("snapshot_digest"):
                snapshot, _ = manuscript.parse(approval_path.with_name("main.tex"))
                state.require(snapshot["snapshot_digest"] == entry["approval"]["snapshot_digest"],
                              f"The retained delivery script differs from its approval: {path}")


def describe(task, ledger, references, inventory):
    return {"format": FORMAT, "schema": 1, "task": task.relative_to(task.parent.parent).as_posix(),
            "task_id": task.name, "ledger_revision": ledger["revision"] if ledger else None,
            "tool_release": ledger["tool_release"] if ledger else None,
            "phase": ledger["phase"] if ledger else "intake", "references": references, "files": inventory}


def save_member(archive, name, source):
    before = source.stat()
    with source.open("rb") as original, archive.open("project/" + name, "w", force_zip64=True) as output:
        checksum = hashlib.sha256()
        size = 0
        while block := original.read(1024 * 1024):
            output.write(block)
            checksum.update(block)
            size += len(block)
    after = source.stat()
    if (before.st_ino, before.st_size, before.st_mtime_ns) != (after.st_ino, size, after.st_mtime_ns):
        raise ValueError(f"Project file changed while packaging: {name}")
    return {"sha256": checksum.hexdigest(), "size": size}


def export_project(task, output, extra_refs=(), extra_files=()):
    task = intake.resolve_task_path(task)
    project = task.parent.parent
    output = output.parent.resolve() / output.name
    if output.suffix.lower() != ".zip" or output.resolve().is_relative_to(task):
        raise ValueError("Choose a new .zip path outside the task directory.")
    output.parent.mkdir(parents=True, exist_ok=True)
    with intake.lock(project), (task / "state.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if (task / state.JOURNAL_FILE).exists():
            raise ValueError("Recover the interrupted script transaction before exporting its checkpoint.")
        state_path = task / state.STATE_FILE
        ledger = state.read_json(state_path) if state_path.is_file() else None
        files = dict(walk_files(project, task))
        refs, work_keys = reference_selection(project, files, ledger, extra_refs)
        for ref in refs:
            files.update(walk_files(project, project / "references" / ref))
        for work in work_keys:
            try:
                folder = project / "references" / ".publication" / intake.identifier(work)
            except ValueError:
                continue
            if folder.is_dir():
                files.update(walk_files(project, folder))
        for name in extra_files:
            parts = portable_name(name)
            if parts[0] in (*intake.TASK_NAMESPACES, "references"):
                raise ValueError("Use the selected task and registered references for managed project data.")
            files.update(walk_files(project, project.joinpath(*parts)))
        if output.resolve().is_relative_to(project) and output.relative_to(project).as_posix() in files:
            raise ValueError("The output ZIP cannot also be a project input.")
        verify_checkpoint(project, task, ledger, refs)
        with tempfile.TemporaryDirectory(prefix=".proof2game-package-", dir=output.parent) as temporary:
            zip_path = Path(temporary) / "project.zip"
            inventory = {}
            with ZipFile(zip_path, "w", compression=ZIP_DEFLATED) as archive:
                for name, path in sorted(files.items()):
                    inventory[name] = save_member(archive, name, path)
                for checkpoint in ledger["checkpoints"] if ledger else ():
                    for name, sha in checkpoint["files"].items():
                        member = f"{task.relative_to(project).as_posix()}/checkpoints/blobs/{sha}"
                        if member in inventory:
                            state.require(inventory[member]["sha256"] == sha, f"Invalid checkpoint blob {sha}")
                            continue
                        payload = state.checkpoint_contents(task, checkpoint, name)
                        archive.writestr("project/" + member, payload)
                        inventory[member] = {"sha256": sha, "size": len(payload)}
                manifest = describe(task, ledger, refs, inventory)
                archive.writestr(MANIFEST, intake.json_bytes(manifest))
            verify_checkpoint(project, task, ledger, refs)
            os.link(zip_path, output)
    return {"archive": str(output), "sha256": intake.digest(output), "checkpoint": manifest}


def archive_manifest(archive):
    entries = archive.infolist()
    names = {info.filename: info for info in entries}
    if len(names) != len(entries) or MANIFEST not in names or names[MANIFEST].file_size > 16 * 1024**2:
        raise ValueError("Invalid or ambiguous Proof2Game package manifest.")
    for info in entries:
        mode = stat.S_IFMT(info.external_attr >> 16)
        if info.is_dir() or mode not in (0, stat.S_IFREG) or info.flag_bits & 1:
            raise ValueError(f"Package members must be regular, unencrypted files: {info.filename!r}")
    payload = archive.read(MANIFEST)
    manifest = json.loads(payload)
    if manifest["format"] != FORMAT or manifest["schema"] != 1 or not isinstance(manifest["files"], dict):
        raise ValueError("Unsupported Proof2Game project package.")
    aid = intake.identifier(manifest["task_id"])
    task = portable_name(manifest["task"])
    if len(task) != 2 or task[0] not in intake.TASK_NAMESPACES or task[1] != aid:
        raise ValueError("The package must identify one saved Proof2Game task.")
    refs = manifest["references"]
    if not isinstance(refs, list) or sorted(set(map(intake.identifier, refs))) != refs:
        raise ValueError("Invalid package reference inventory.")
    files = manifest["files"]
    if set(names) != {MANIFEST} | {"project/" + name for name in files}:
        raise ValueError("Package member list differs from its manifest.")
    folded = {}
    for name, entry in files.items():
        parts = portable_name(name)
        if parts[0] in intake.TASK_NAMESPACES and (parts[:2] != task or len(parts) < 3):
            raise ValueError("The package contains data for another task.")
        if parts[0] == "references" and (len(parts) < 3 or parts[1] not in [".publication", *refs]):
            raise ValueError("The package contains an unlisted reference.")
        for length in range(1, len(parts) + 1):
            prefix = "/".join(parts[:length])
            key = unicodedata.normalize("NFC", prefix).casefold()
            if folded.setdefault(key, prefix) != prefix or (length != len(parts) and prefix in files):
                raise ValueError(f"Conflicting package paths at {prefix!r}")
        info = names["project/" + name]
        if (type(entry["size"]) is not int or entry["size"] != info.file_size
                or not re.fullmatch(r"[0-9a-f]{64}", entry["sha256"])):
            raise ValueError(f"Invalid package inventory for {name!r}")
    return manifest, hashlib.sha256(payload).hexdigest()


def summary(manifest, package_id):
    return {key: value for key, value in manifest.items() if key != "files"} | {"package_id": package_id}


def import_project(archive_path, destination, *, migrate=None):
    destination = destination.parent.resolve() / destination.name
    destination.parent.mkdir(parents=True, exist_ok=True)
    with ZipFile(archive_path) as archive:
        manifest, package_id = archive_manifest(archive)
        receipt = summary(manifest, package_id)
        marker = destination / state.PACKAGE_RECEIPT
        if destination.exists():
            if not destination.is_symlink() and marker.is_file() and state.read_json(marker) == receipt:
                return {"project": str(destination), "task_directory": str(destination / manifest["task"]), **receipt}
            raise ValueError("Import into a new project directory to preserve existing files.")
        if sum(row["size"] for row in manifest["files"].values()) >= shutil.disk_usage(destination.parent).free:
            raise ValueError("Insufficient workspace storage to extract the project package.")
        with tempfile.TemporaryDirectory(prefix=".proof2game-import-", dir=destination.parent) as staging:
            project = Path(staging).resolve()
            for name, entry in sorted(manifest["files"].items()):
                path = project / name
                path.parent.mkdir(parents=True, exist_ok=True)
                with archive.open("project/" + name) as original, path.open("xb") as output:
                    shutil.copyfileobj(original, output)
                if intake.digest(path) != entry["sha256"]:
                    raise ValueError(f"Package member hash differs: {name}")
            task = intake.resolve_task_path(project / manifest["task"])
            ledger_path = task / state.STATE_FILE
            ledger = state.read_json(ledger_path) if ledger_path.is_file() else None
            if describe(task, ledger, manifest["references"], manifest["files"]) != manifest:
                raise ValueError("Package metadata differs from the saved checkpoint.")
            verify_checkpoint(project, task, ledger, manifest["references"])
            for checkpoint in ledger["checkpoints"] if ledger else ():
                for sha in checkpoint["files"].values():
                    member = f"{manifest['task']}/checkpoints/blobs/{sha}"
                    if manifest["files"].get(member, {}).get("sha256") != sha:
                        raise ValueError(f"Missing portable rollback data: {sha}")
            # Initialize without inheriting a surrounding workspace repository or
            # the sender's configuration, branches or Git objects.
            if migrate is not None:
                migrate(task)
            if state.root_target(task)["project_type"] != "research":
                started = intake.git(project, "init", "--quiet", "--template=")
                if started.returncode:
                    raise ValueError(started.stderr or "Could not initialize the receiving project repository.")
            intake.write_json(project / state.PACKAGE_RECEIPT, receipt)
            destination.mkdir()
            try:
                project.rename(destination)
            except OSError:
                destination.rmdir()
                raise
    return {"project": str(destination), "task_directory": str(destination / manifest["task"]), **receipt}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    export = sub.add_parser("export")
    export.add_argument("--task", type=Path, required=True)
    export.add_argument("--output", type=Path, required=True)
    export.add_argument("--reference", action="append", default=[], help="Include an additional project reference ID.")
    export.add_argument("--include", action="append", default=[], help="Include an additional project-relative input.")
    inspect = sub.add_parser("inspect")
    restore = sub.add_parser("import")
    for command in (inspect, restore):
        command.add_argument("archive", type=Path)
    restore.add_argument("--project", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.command == "export":
            result = export_project(args.task, args.output, args.reference, args.include)
        elif args.command == "inspect":
            with ZipFile(args.archive) as archive:
                result = summary(*archive_manifest(archive))
        else:
            result = import_project(args.archive, args.project)
    except (BadZipFile, OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
        parser.exit(2, f"Proof2Game package: {exc}\n")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
