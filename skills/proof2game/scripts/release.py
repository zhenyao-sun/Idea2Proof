#!/usr/bin/env python3
"""Select an installed Proof2Game release without writing to a research project."""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

UPSTREAM = "https://github.com/zhenyao-sun/Idea2Proof.git"
FORMER_UPSTREAM = "https://github.com/zhenyao-sun/Proof2Game.git"
LEGACY_UPSTREAM = "https://github.com/zhenyao-sun/MathGrove.git"
TAG = re.compile(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\Z")
OID = re.compile(r"[0-9a-f]{40}\Z")
OFFLINE_ERRORS = (
    "could not resolve", "unable to connect", "failed to connect",
    "connection timed out", "connection reset", "network is unreachable",
    "the requested url returned error: 502", "the requested url returned error: 503",
    "the requested url returned error: 504", "operation timed out",
)


class ReleaseError(Exception):
    pass


class GitError(ReleaseError):
    pass


class Unreachable(ReleaseError):
    pass


def git(*args, cwd=None):
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    try:
        result = subprocess.run(
            ["git", *args], cwd=cwd, env=env, text=True, capture_output=True, timeout=45
        )
    except subprocess.TimeoutExpired as exc:
        raise Unreachable("Git timed out") from exc
    except OSError as exc:
        raise ReleaseError(str(exc)) from exc
    if result.returncode:
        message = result.stderr.strip() or f"Git exited with status {result.returncode}"
        if any(error in message.lower() for error in OFFLINE_ERRORS):
            raise Unreachable(message)
        raise GitError(message)
    return result.stdout.strip()


def order(tag):
    match = TAG.fullmatch(tag)
    if not match:
        raise ReleaseError(f"Invalid release tag: {tag}")
    return tuple(map(int, match.groups()))


def verify(repo, local_commit=None):
    repo = Path(repo).resolve()
    if Path(git("rev-parse", "--show-toplevel", cwd=repo)).resolve() != repo:
        raise ReleaseError("The release must be the root of its own Git checkout")
    origin = git("config", "--get", "remote.origin.url", cwd=repo)
    if origin not in (UPSTREAM, FORMER_UPSTREAM, LEGACY_UPSTREAM):
        raise ReleaseError("The checkout origin differs from the Proof2Game upstream")
    if git("status", "--porcelain=v1", "--untracked-files=all", cwd=repo):
        raise ReleaseError("The installed checkout contains local changes. Preserve it and use a clean release.")
    tag = (repo / "VERSION").read_text(encoding="ascii").strip()
    order(tag)
    head = git("rev-parse", "--verify", "HEAD^{commit}", cwd=repo)
    tagged_commit = git("rev-parse", "--verify", f"refs/tags/{tag}^{{commit}}", cwd=repo)
    if local_commit is None and head != tagged_commit:
        raise ReleaseError("The loaded commit does not match the release tag")
    if local_commit is not None:
        if local_commit != head:
            raise ReleaseError("The loaded commit does not match the selected local commit")
        try:
            git("merge-base", "--is-ancestor", tagged_commit, head, cwd=repo)
        except GitError as exc:
            raise ReleaseError("The selected local commit does not descend from its release tag") from exc
    entry = repo / "skills/proof2game/SKILL.md"
    if tag == "v0.1.0" and not entry.is_file():
        entry = repo / "skills/mathgrove/SKILL.md"
    if not entry.is_file() or entry.resolve() != entry:
        raise ReleaseError("The release is missing its local skill entrypoint")
    installed = {"tag": tag, "commit": head, "entrypoint": str(entry)}
    if head != tagged_commit:
        installed["base_commit"] = tagged_commit
    return installed


def remote_tags():
    output = git("ls-remote", "--tags", UPSTREAM)
    tags = {}
    annotated = {}
    for line in output.splitlines():
        parts = line.split("\t")
        if len(parts) != 2:
            raise ReleaseError("Unexpected remote Git output")
        oid, ref = parts
        if not ref.startswith("refs/tags/"):
            raise ReleaseError("Unexpected remote Git ref")
        name = ref.removeprefix("refs/tags/")
        peeled = name.endswith("^{}")
        name = name.removesuffix("^{}")
        if TAG.fullmatch(name):
            if not OID.fullmatch(oid):
                raise ReleaseError("Invalid object ID in upstream release")
            (annotated if peeled else tags)[name] = oid
    tags.update(annotated)
    if not tags:
        raise ReleaseError("Upstream supplied no stable Proof2Game release tags")
    return tags


def advertised_update(installed, tags):
    tag = installed["tag"]
    if tags.get(tag) != installed.get("base_commit", installed["commit"]):
        raise ReleaseError("The installed release tag is missing upstream or its commit changed")
    newest = max(tags, key=order)
    if order(newest) > order(tag):
        return {"tag": newest, "commit": tags[newest]}
    return None


def check(repo, local_commit=None):
    installed = verify(repo, local_commit)
    try:
        candidate = advertised_update(installed, remote_tags())
    except Unreachable as exc:
        return {"status": "offline", "installed": installed, "reason": str(exc)}
    if candidate:
        return {"status": "needs-confirmation", "installed": installed, "candidate": candidate}
    return {"status": "current", "installed": installed}


def release_cache(repo):
    if sys.platform == "darwin":
        return Path.home() / "Library/Application Support/Proof2Game/releases"
    # An update stays with the Cloud installation and needs no home-directory writes.
    return Path(repo).resolve().parent


def apply(repo, tag, commit, cache=None, *, local_commit=None):
    installed = verify(repo, local_commit)
    proposed = advertised_update(installed, remote_tags())
    if proposed != {"tag": tag, "commit": commit}:
        raise ReleaseError("The upstream candidate changed. Check again before asking for approval.")
    cache = release_cache(repo) if cache is None else Path(cache)
    cache.mkdir(parents=True, exist_ok=True)
    destination = cache / tag
    if destination.is_symlink():
        raise ReleaseError("The update destination is a symbolic link")
    if not destination.exists():
        with tempfile.TemporaryDirectory(prefix=".proof2game-stage-", dir=cache) as stage:
            clone = Path(stage) / "release"
            git("clone", "--quiet", "--depth", "1", "--branch", tag, UPSTREAM, str(clone))
            if verify(clone)["commit"] != commit:
                raise ReleaseError("The downloaded release commit differs from the approved commit")
            try:
                clone.rename(destination)
            except OSError:
                # A concurrently completed install may already be present. Verify its bytes below.
                if not destination.is_dir() or destination.is_symlink():
                    raise
    selected = verify(destination)
    if selected["tag"] != tag or selected["commit"] != commit:
        raise ReleaseError("The installed update differs from the approved commit")
    return {"status": "updated", "installed": selected}


def main():
    root = Path(__file__).resolve().parents[3]
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    verify_parser = sub.add_parser("verify")
    check_parser = sub.add_parser("check")
    update = sub.add_parser("apply")
    for command in (verify_parser, check_parser, update):
        command.add_argument("--local-commit", help="Exact previously selected local hotfix commit")
    update.add_argument("--tag", required=True)
    update.add_argument("--commit", required=True)
    update.add_argument("--cache", type=Path, help="Writable directory for versioned checkouts.")
    args = parser.parse_args()
    try:
        if args.command == "apply":
            if not OID.fullmatch(args.commit):
                raise ReleaseError("Invalid approved commit")
            result = apply(root, args.tag, args.commit, args.cache, local_commit=args.local_commit)
        elif args.command == "check":
            result = check(root, args.local_commit)
        else:
            result = {"status": "verified", "installed": verify(root, args.local_commit)}
    except (ReleaseError, OSError, UnicodeError) as exc:
        print(json.dumps({"status": "error", "reason": str(exc)}, ensure_ascii=False))
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
