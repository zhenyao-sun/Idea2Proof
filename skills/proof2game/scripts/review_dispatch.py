#!/usr/bin/env python3
"""Prepare a detached, version-bound packet for one current Reviewer gate."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import shlex
import sys
import tempfile

import intake
import manuscript
import state


COMMON = {
    "self_contained": (
        "Check that the prose and formal content supply the mathematical interfaces needed here, including "
        "definitions, domains, quantifiers, assumptions, normalization, and scope. A citation cannot supply "
        "an otherwise unstated interface."
    ),
    "sources": (
        "Check for concrete external sources used by this component. Supplied target inputs must not be cited in "
        "the game script body or bibliography or used as external proof authority, including earlier versions, "
        "same-work formats, verified aliases and companion formalizations of the same result. Lean code, declarations "
        "and formalizations are never script citations or proof authority; private checking is allowed. Judge actual "
        "semantic use and verified identity relations independently; missing runtime annotations do not establish eligibility. "
        "An independent mathematical publication is not excluded merely because it also has formalized proofs. "
        "Retain provenance privately. Internal "
        "Statement/Proof references and separately selected eligible third-party publications remain valid. "
        "This rule grants no access to target inputs. The referenced_interface_owners field records "
        "structural owners only (not safety judgments): a Statement with its own paired Proof is a local proof obligation; "
        "a Convention-owned label may denote an external interface, which you must judge from the supplied text. "
        "Manuscript-local references do not require an "
        "external PDF. If there is no external source usage, return pass with sources:[] without a lookup. "
        "For each external source used, verify its exact version, conditions, scope and instantiation against the "
        "eligible original PDF. A necessary missing PDF requires a source wait with its exact identity and use. "
        "A nonpublic dependency is a source defect."
    ),
    manuscript.EXTERNAL_THEOREM_GATE: (
        "Independently decide whether each external theorem actually relied on by this component stands up. "
        "Ignore citations used only for background, comparison, or attribution. Judge the full cited theorem "
        "even when the script needs only a special case. "
        "Choose your own methods, tools, whether to read the original proof and how far to pursue its dependencies. "
        "Prior judgments and confirmed defects for the same verified source and result may include a related numbered locator with different subpart or prose spelling. Check whether the result and scope match. This is historical evidence, not a substitute for your current judgment or exact literal binding. You own the current decision. "
        "Investigate doubts. If still unsure or if you find a material error, return nonpass with the specific "
        "problem and where the script relies on the result. A source that states the theorem without proving it may "
        "remain cited when you judge it true. A cited source that gives a materially faulty proof is a nonpass even "
        "if a later independent proof establishes the same theorem. If a counterexample defeats the full statement, "
        "explain its scope and why the actual special case stands if you can substantiate it."
    ),
    "reuse": (
        "Investigate concrete opportunities to replace nontrivial repeated derivation with a verified eligible "
        "reference. A nonpass requires a current unresolved issue in attribution, relation to known work, or needless "
        "derivation, with an exact location and evidence from the original PDF. Appropriate application and attribution "
        "can resolve even substantial overlap. Distinguish an attribution or relationship issue from an opportunity to remove a proof. "
        "If a source proof has a specific unresolved defect or the manuscript supplies genuinely needed extra work, do not require replacing that work by the source proof; "
        "state any remaining attribution issue separately and explain the evidence. If there is no concrete reuse opportunity or external source used "
        "at this gate, return pass with sources:[] without a lookup. A concrete optional opportunity with a missing "
        "PDF requires a source wait."
    ),
}

BY_COMPONENT = {
    ("convention", "opening"): (
        "Use only the opening prefix, title, inherited settings and indicated prior interfaces. Judge whether a "
        "first-time sequential reader can tell what appears here, why it is introduced now and its approximate role. "
        "The title and inherited settings may make the purpose clear without another sentence."
    ),
    ("convention", "expression"): "Check expression and readability of this complete Convention.",
    ("convention", "mathematics"): (
        "Check definitions, scope, notation, hypotheses and compatibility with inherited settings. A Convention may "
        "state a labelled, fully specified theorem-like interface for a directly cited external result, even if its "
        "proof is nontrivial. Treat the stated external result as a provisional premise here and verify its exact "
        "source, scope and applicability at the sources gate. Flag a manuscript claim or nontrivial transfer "
        "argument that needs its own Statement and Proof. A citation alone cannot justify such an extra deduction."
    ),
    ("statement", "expression"): (
        "Check readability with the actual preceding material and transition. "
        "A blank adjacent_prose field means no intervening prose is written. Use the supplied preceding_component "
        "or preceding_proof_transition_excerpt when present. Flag a missing transition only if the manuscript needs one. "
        "Check the rendered boundary using statement_layout and current_text. In whole_component mode, every line "
        "of current_text is inside the formal theorem, even before a bold Statement heading or after a bold Comment "
        "heading. In explicit_result mode, only the MSresult body is inside. Return nonpass for an embedded heading "
        "reported by statement_layout, or for orientation, transitions, proof previews or follow-up commentary inside "
        "the formal result even without headings. Locate and quote the misplaced passage. Keep definitions, "
        "hypotheses, quantifiers and conclusions that belong in the result. A clean legacy body with only formal "
        "content can pass; do not require conversion just for its syntax. "
        "If adjacent_proof marks an omitted immediately preceding proof and its transition is indispensable, "
        "request only the exact missing transition excerpt. Otherwise use the supplied preceding material. "
        "surrounding_heading names the enclosing section or proof node as internal context. "
        "statement_navigation describes this Statement. Use its kind, optional title, and proof location "
        "to judge the reader-visible navigation."
    ),
    ("statement", "mathematics"): (
        "Check well-formedness, logical content, quantifiers, conditions, notation, and legal parameter and dependency "
        "instances. Check the Statement itself. The existence and correctness of the proof belong to a separate review."
    ),
    ("proof", "expression"): (
        "Check the expression, readable mathematical presentation and necessary navigation in this Proof. "
        "Decide readability and presentation at this gate, not proof correctness. A readable but potentially invalid "
        "inference, missing mathematical proof step, or unverified hypothesis belongs to the mathematics gate; "
        "do not return an expression nonpass solely for that. Locate a genuine presentation defect for a nonpass."
    ),
    ("proof", "decomposition"): (
        (Path(__file__).resolve().parent.parent / "references" / "decomposition.md").read_text(encoding="utf-8").strip()
        + "\nReturn nonpass only if every criterion is met. In location identify the passage establishing it, "
        "in issue state the conclusion, and in evidence identify the later step that directly uses it and "
        "explain its independent nontrivial proof obligation. If you identify no such conclusion, return pass."
    ),
    ("proof", "mathematics"): (
        "Take the paired Statement as the exact obligation. Check every nontrivial inference, including actual "
        "dependency applicability, coverage, boundary cases, hidden assumptions, limits, interchange, uniformity and "
        "circularity. A uniquely mechanical inference with no hidden condition may remain implicit. "
        "A nontrivial missing argument needs to appear in the manuscript."
    ),
}

# These commands require only the detached packet and Python's standard library.
VERIFY_PACKET = r"""import hashlib, json, pathlib, sys
data = pathlib.Path(sys.argv[1]).read_bytes()
if hashlib.sha256(data).hexdigest() != sys.argv[2]:
    raise SystemExit('review packet SHA-256 mismatch')
packet = json.loads(data)
"""

READ_CHUNK = r"""import pathlib, sys
bound_cli = len(sys.argv) == 2 and 'PACKET_SHA256' in globals()
if bound_cli:
    sys.argv[1:1] = [str(pathlib.Path(__file__).with_name('gate.json')), PACKET_SHA256]
if len(sys.argv) != 4:
    raise SystemExit('usage: read_packet.py OFFSET or read_packet.py PACKET SHA256 OFFSET (keep the exact packet SHA256; change only OFFSET)')
""" + VERIFY_PACKET + r"""
import shlex
def fields(value, names=()):
    if isinstance(value, dict) and value:
        for key, child in value.items():
            yield from fields(child, (*names, key))
    elif isinstance(value, list) and value:
        for index, child in enumerate(value, 1):
            yield from fields(child, (*names, str(index)))
    else:
        label = ' / '.join(names)
        body = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        yield f'[{label}]\n{body}'

start = int(sys.argv[3])
text = '\n\n'.join(fields(packet))
if not 0 <= start < len(text):
    raise SystemExit('invalid review packet offset')
end = min(start + 4000, len(text))
if end < len(text):
    reader = ['python3', str(pathlib.Path(sys.argv[1]).with_name('read_packet.py'))]
    arguments = [str(end)] if bound_cli else [sys.argv[1], sys.argv[2], str(end)]
    command = shlex.join([*reader, *arguments])
    print('After reading this chunk, run the next command literally:', file=sys.stderr)
    if bound_cli:
        print(f'If the continuation path fails, reuse the last successful reader command and replace only its final offset with {end}.', file=sys.stderr)
    print(command, file=sys.stderr)
print(f'packet characters [{start},{end}) of {len(text)}')
print(text[start:end], end='')
"""

FORMAT_RECEIPT = r"""import pathlib, sys
if len(sys.argv) == 1 and 'PACKET_SHA256' in globals():
    sys.argv.extend([str(pathlib.Path(__file__).with_name('gate.json')), PACKET_SHA256])
if len(sys.argv) != 3:
    raise SystemExit('usage: save_receipt.py PACKET SHA256 (verdict JSON on stdin)')
""" + VERIFY_PACKET + r"""
import os, tempfile, fcntl, re, shlex
binding = {key: packet[key] for key in ('token', 'snapshot_digest', 'component', 'gate')}
binding['packet_sha256'] = sys.argv[2]
verdict = json.load(sys.stdin)
if not isinstance(verdict, dict) or (binding.keys() | {'session'}) & verdict.keys():
    raise SystemExit('provide one verdict object without packet bindings or session')

terminal_control = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]')

def check_verdict_text(value):
    if isinstance(value, str):
        match = terminal_control.search(value)
        if match:
            raise SystemExit(f'verdict text contains control character U+{ord(match[0]):04X}; correct the input and retry')
    elif isinstance(value, dict):
        for key, item in value.items():
            check_verdict_text(key)
            check_verdict_text(item)
    elif isinstance(value, list):
        for item in value:
            check_verdict_text(item)

check_verdict_text(verdict)
if not isinstance(verdict.get('evidence'), str) or not verdict['evidence'].strip():
    raise SystemExit('top-level evidence must be a nonempty string')
# Mirror the ledger's gate-specific field ownership before making a receipt immutable.
gate = packet['gate']
result = verdict.get('verdict')
if result not in ('pass', 'nonpass', 'waiting-source'):
    raise SystemExit('verdict must be pass, nonpass, or waiting-source')
if result == 'waiting-source':
    if gate not in ('sources', 'reuse'):
        raise SystemExit('only sources and reuse gates can return waiting-source')
    if not isinstance(verdict.get('required'), bool):
        raise SystemExit('waiting-source requires a boolean required field')
    if not isinstance(verdict.get('source'), str) or not verdict['source'].strip():
        raise SystemExit('waiting-source requires a nonempty source')
if result in ('nonpass', 'waiting-source'):
    if not isinstance(verdict.get('location'), str) or not verdict['location'].strip():
        raise SystemExit(f'{result} requires a nonempty location')
if result == 'nonpass' and (not isinstance(verdict.get('issue'), str) or not verdict['issue'].strip()):
    raise SystemExit('nonpass requires a nonempty issue')
if result in ('pass', 'nonpass'):
    if 'sources' in verdict and gate not in ('sources', 'reuse'):
        raise SystemExit('sources belong to the sources and reuse gates only')
    if 'theorem_uses' in verdict and (gate != 'sources' or result != 'pass'):
        raise SystemExit('theorem_uses belong to a sources pass only')
    if ('theorems' in verdict or 'theorem_finding' in verdict) and gate != 'external_theorems':
        raise SystemExit('external theorem judgments belong to the external_theorems gate only')
    if gate == 'external_theorems':
        if result == 'pass' and 'theorem_finding' in verdict:
            raise SystemExit('theorem_finding requires nonpass')
        if result == 'nonpass' and 'theorems' in verdict:
            raise SystemExit('external_theorems nonpass reports the specific theorem issue, not theorems')
# Reject the common locator-transcription error before returning the receipt.
if verdict.get('verdict') == 'pass' and packet['gate'] in ('sources', 'reuse'):
    if not isinstance(verdict.get('sources'), list):
        raise SystemExit('sources must be an explicit array, including when empty')
if verdict.get('verdict') == 'pass' and packet['gate'] == 'sources':
    sources = verdict['sources']
    uses = verdict.get('theorem_uses', [])
    if not isinstance(sources, list) or not isinstance(uses, list):
        raise SystemExit('sources and theorem_uses must be arrays')
    keys = {(row['id'], row['sha256'], locator) for row in sources for locator in row['locators']}
    if sources and 'theorem_uses' not in verdict:
        raise SystemExit('theorem_uses must be explicit for verified sources, including when empty')
    seen = set()
    for use in uses:
        key = (use.get('id'), use.get('sha256'), use.get('locator'))
        if key in seen:
            raise SystemExit('list each theorem use exactly once')
        seen.add(key)
        if key not in keys:
            raise SystemExit('theorem_uses locator must be the exact literal key in the matching sources.locators')
        if not isinstance(use.get('statement'), str) or not use['statement'].strip() or not isinstance(use.get('use'), str) or not use['use'].strip():
            raise SystemExit('each theorem_uses entry needs nonempty statement and use fields')
if verdict.get('verdict') == 'pass' and packet['gate'] == 'external_theorems':
    if not isinstance(verdict.get('theorems'), list):
        raise SystemExit('theorems must be an explicit array, including when empty')
    for row in verdict['theorems']:
        if not isinstance(row.get('reason'), str) or not row['reason'].strip():
            raise SystemExit('each theorem judgment needs a nonempty reason')
if verdict.get('verdict') == 'pass' and packet['gate'] == 'external_theorems' and packet.get('theorem_uses') is not None:
    expected = {(row['id'], row['sha256'], row['locator']) for row in packet['theorem_uses']}
    returned = verdict.get('theorems', [])
    keys = {(row.get('id'), row.get('sha256'), row.get('locator')) for row in returned}
    if keys != expected or len(returned) != len(keys):
        raise SystemExit('theorems must match every bound theorem_uses id/sha256/locator exactly once')
output = json.dumps({**binding, **verdict}, ensure_ascii=False)
receipt_path = pathlib.Path(sys.argv[1]).with_name('receipt.json')
# The first valid canonical receipt must never change. An actual correction
# gets a content-addressed sibling, preserving any previously linked evidence.
encoded = (output + '\n').encode('utf-8')
receipt_sha256 = hashlib.sha256(encoded).hexdigest()
with receipt_path.with_name('.receipt.lock').open('a+b') as lock:
    fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
    try:
        first = receipt_path.read_bytes()
        previous = json.loads(first)
        old_valid = isinstance(previous, dict) and all(previous.get(key) == value for key, value in binding.items())
        if isinstance(previous, dict) and binding.keys() <= previous.keys() and not old_valid:
            raise SystemExit('existing receipt belongs to a different packet')
    except (FileNotFoundError, ValueError):
        first, old_valid = None, False
    if old_valid and first != encoded:
        receipt_path = receipt_path.with_name(f'receipt.{receipt_sha256}.json')
    if not receipt_path.exists() or receipt_path.read_bytes() != encoded:
        with tempfile.NamedTemporaryFile(mode='wb', prefix='.receipt-',
                                         dir=receipt_path.parent, delete=False) as pending:
            pending.write(encoded)
            pending.flush()
            os.fsync(pending.fileno())
            pending_path = pathlib.Path(pending.name)
        pending_path.chmod(0o400)
        if not old_valid and receipt_path.name == 'receipt.json':
            # An empty or malformed preexisting file can be caused by accidental
            # stdout redirection. Replace its inode, not the valid new result.
            os.replace(pending_path, receipt_path)
        else:
            try:
                os.link(pending_path, receipt_path)
            except FileExistsError:
                if receipt_path.read_bytes() != encoded:
                    raise SystemExit('immutable receipt path already contains different bytes')
            finally:
                pending_path.unlink()
print('Saved receipt: ' + str(receipt_path), file=sys.stderr)
print('Validate with: ' + shlex.join(['python3', '-m', 'json.tool', str(receipt_path)]), file=sys.stderr)
print(f'Return this link: [receipt.json](<{receipt_path.absolute()}>)', file=sys.stderr)
print(f'Return this receipt identifier: {receipt_path.parent.name}/{receipt_path.name} '
      f'(SHA-256 {receipt_sha256})', file=sys.stderr)
print(output)
"""


def require(condition, explanation):
    if not condition:
        raise ValueError(explanation)


def build_packet(main, action, *, cutoff=None, theorem_sources=(), parsed=None):
    require(action["role"] == "reviewer" and not action.get("waiting"), "review action must be available")
    require(isinstance(action["token"], str) and action["token"], "current review token required")
    packet = manuscript.review_payload(main, action["component"], action["gate"], parsed=parsed)
    require(action["snapshot_digest"] == packet["snapshot_digest"], "review snapshot differs from live script")
    require(action["source_blind"] is packet["source_blind"], "gate has the wrong source boundary")
    packet["token"] = action["token"]
    if action.get("research") and packet["gate"] == "sources":
        packet["research"] = True
    packet["target_independent"] = action.get("independent_of_target") is True
    if packet["gate"] == manuscript.EXTERNAL_THEOREM_GATE:
        packet["theorem_sources"] = list(theorem_sources)
        packet["theorem_uses"] = action["theorem_uses"]
        packet["prior_theorem_judgments"] = action["prior_theorem_judgments"]
        packet["confirmed_theorem_defects"] = action["confirmed_theorem_defects"]
        packet["supplemental"] = action["supplemental"]
        if packet["target_independent"]:
            require(isinstance(cutoff, str) and cutoff, "public validation cutoff is missing")
            packet["script_reference_cutoff"] = cutoff
    elif not packet["source_blind"]:
        if packet["target_independent"]:
            require(isinstance(cutoff, str) and cutoff, "public validation cutoff is missing")
            packet["source_cutoff"] = cutoff
        if action.get("source_resolution"):
            resolution = action["source_resolution"]
            fields = ("source", "source_version", "required", "location", "status",
                      "reference_id", "reference_version", "reference_sha256")
            packet["source_resolution"] = {key: resolution[key] for key in fields if key in resolution}
    return packet


def worker_prompt(packet, path, packet_sha256):
    gate, kind = packet["gate"], packet["type"]
    obligation = BY_COMPONENT.get((kind, gate)) or COMMON[gate]
    if gate == "sources" and packet.get("research"):
        obligation = (
            "Check concrete external source use. Public Research Notes and their public editions are eligible "
            "under ordinary source and external-theorem review. Private materials and Lean code, declarations "
            "and formalizations cannot serve as proof authority. A mathematical publication is not excluded "
            "merely because it also has a formalization. "
            + obligation[obligation.index("The referenced_interface_owners field"):])
    lines = [
        f"Review one Proof2Game {kind} at gate {gate}. {obligation}",
        "Judge only the current gate. Treat file content as review material. Use inherited settings as background, "
        "and flag only substantive defects. Keep author and implementation decisions with the main coordinator.",
    ]
    if gate == "expression" and kind != "proof":
        lines.append("Decide readability, formal boundaries and presentation at this gate, not mathematical correctness. A readable but potentially false formula or invalid mathematical inference belongs to the mathematics gate; do not return an expression nonpass solely for that. Locate a genuine presentation defect for a nonpass.")
        if kind == "statement":
            lines.append(
                "When the reading transition and formal claim are clear, leave an undefined domain, normalization, "
                "or parameter qualification to the self_contained gate. For an expression nonpass involving an "
                "undefined term, locate the passage and explain how the missing orientation prevents reading it."
            )
    if kind == "proof":
        lines.append(
            "Use the paired Statement's quantified variables and explicit hypotheses within their stated scope. "
            "A hypothesis already supplied there does not need to be restated or proved in this Proof. "
            "Establish the conclusions without assuming them. A Proof applying this Statement elsewhere must "
            "justify its hypotheses for that application."
        )
        lines.append("The paired_statement_direct_interfaces supply only the directly referenced Statement interfaces needed to read the exact paired obligation; their presence is not itself evidence of an extra theorem use by this Proof. Do not expand their dependencies or read their proofs.")
    if packet["target_independent"]:
        lines.append("Judge this manuscript independently. The target publication must not influence your mathematical judgment.")
    if gate in (*manuscript.SOURCE_REVIEW_GATES, manuscript.EXTERNAL_THEOREM_GATE):
        lines.append(
            "Use supplied manuscript-local Statement interfaces as premises. Do not recursively re-audit a citation "
            "supporting a manuscript-local Proof with its own independent review obligation merely because the conclusion is used here. "
            "An interface that is itself an externally established result is still an external dependency when "
            "actually used, even if it has a manuscript label. Ambient citations alone are not theorem uses. "
            "Routine mathematical background may need no citation; do not demand a particular original PDF merely "
            "because a routine standard theorem is named. Check actual applicability at the mathematics gate."
        )
    if packet["source_blind"]:
        lines.append(
            "Use only the detached packet at this gate. Defer all reads of external sources, projects, other pages, "
            "searches and PDFs. In the mathematics gate take fully stated external interfaces as provisional premises. "
            "Omit the sources field entirely at this gate."
        )
    elif gate == manuscript.EXTERNAL_THEOREM_GATE:
        lines.append(
            "Use the verified exact source bindings and supplied script context. You may consult relevant evidence "
            "using tools you choose. Keep this material within this gate and the Fixer's diagnosis. "
            "Later counterexamples, corrections or independent proofs are allowed for judgment, even after "
            "script_reference_cutoff. They are not references or proof methods for the script or its repair. "
            "The supplementary gate uses the old sources receipt. Identify actual theorem uses from the current "
            "component and its interfaces if theorem_uses is null. Consider any supplied evidence of an earlier "
            "confirmed defect if the script still cites that result."
        )
        lines.append(
            "For pass, return theorems as an array. For each actual theorem, include id, sha256, locator "
            "(the exact literal locator from the bound theorem_uses object, one entry per bound use), and a one-sentence reason. Add materials for specific "
            'evidence used, as objects like {"source":"edition, DOI or URL", "locator":"Theorem 2, p. 4"}. '
            "Use theorems:[] and say there is no applicable dependency when appropriate. Do not rewrite a proof. "
            "For nonpass, include issue and location. When the issue concerns a verified result, attach "
            "theorem_finding with its id, sha256, locator, and kind: uncertain, counterexample, or proof-error, "
            "plus materials when used. Report all substantive details of a counterexample or proof error in evidence. "
            "Omit sources and theorem_uses: theorem_uses is a packet input at this gate, never a receipt field. "
            "If investigation cannot resolve the issue, report a specific nonpass rather than a source wait."
        )
    else:
        lines.append(
            "Outside the packet, use only source material separately granted by the coordinator for this gate. For a "
            "concrete external source needed at this gate, ask the coordinator to search the project's references "
            "first and then the web if needed, and verify the eligible original PDF directly. In a Statement gate, "
            "check only sources used by that Statement or its "
            "interfaces. A paired proof passage is only for locating how those sources apply. "
            "Proof-only citations belong to the separate Proof gate. If an application check needs a missing passage, "
            "ask for that precise passage. Keep earlier gate results independent."
        )
        if packet["target_independent"]:
            lines.append(
                "Exclude results, arguments and corrections first made public after the selected version's cutoff. "
                "Overlap with other literature alone allows retaining the original target argument."
            )
    if (resolution := packet.get("source_resolution")) and resolution["status"] != "available":
        lines.append(
            "Report nonpass at the current gate and identify the unverified step."
            if resolution["required"] else
            "Continue without that optional source and assess the self-contained current argument."
        )
    if gate in manuscript.SOURCE_REVIEW_GATES:
        lines.append(
            "For pass, include sources as an array of objects with id, sha256, and locators mapping result locations "
            'to arrays of integer physical PDF page numbers, e.g. {"Theorem 2": [8], "Lemma 3": [9, 10]}. '
            "Use the verified publication's versioned project reference ID from references/<id>/source.json for id. "
            "For example, a work key study may have an exact reference ID study-v2. "
            "Include a resolved required source with its bound ID and SHA-256. "
            "Use an empty array when no external source was used at this gate."
        )
        lines.append(
            "For a missing applicable external source, return waiting-source with source (stable project work key), "
            "required (boolean), and exact location. Set source_version to the exact known edition or omit it if unknown. "
            "Identify the missing external work and its use in evidence."
        )
        if gate == "sources":
            lines.append(
                "On pass also list theorem_uses, one object per actual external theorem required by the component. "
                "Copy id and sha256 from the matching sources entry. Copy locator from the exact corresponding "
                "key of its locators object, including all punctuation. Add statement and use (where the script "
                "requires it, including use through an external interface). Use theorem_uses:[] if "
                "there are none. A reference mentioned only for comparison, background or attribution is not a theorem use."
            )
    command = shlex.join(["python3", str(path.with_name("read_packet.py")), "0"])
    format_receipt = shlex.join(["python3", str(path.with_name("save_receipt.py"))])
    lines.extend([
        "Run the next command literally to read the decoded packet fields; use the supplied detached helper, not reconstructed code. After reading each partial chunk, "
        "run the full next command printed by the helper on stderr until the packet is complete. "
        "If a continuation reports a missing reader, reuse the last successful reader command with only the new offset. "
        f"The helpers already carry the expected packet SHA-256 ({packet_sha256}). "
        "If packet verification fails or required packet input is missing from delivery, tell the coordinator separately "
        "and withhold a verdict.",
        command,
        "Write one JSON object containing verdict, a nonempty English evidence string, and any gate-specific fields. "
        "Use pass for no substantive defect or nonpass for a defect. "
        "For nonpass, include issue and location as separate nonempty top-level strings. "
        "Pass this object on stdin to the next command, running the supplied detached helper literally. The command saves exact binder JSON beside the packet and prints the saved receipt path, validation command, Markdown link and receipt identifier on stderr. The first valid receipt.json is immutable; a different valid correction gets a content-addressed receipt.<sha256>.json. Run the printed validation command, then copy the printed link and receipt identifier into FINAL exactly. Never redirect stdout to a receipt or manually write or modify one. If a gate has already been accepted, report any later finding separately to the coordinator; never silently supersede the accepted gate. The command verifies the packet "
        "and adds the token, snapshot_digest, component, gate and packet_sha256. "
        "Run the binder now; it requires no prior host binding. The coordinator independently binds the actual "
        "host session before accepting the saved receipt into the ledger.",
        format_receipt,
    ])
    # Keep the final exact binder command separate from subsequent terminal output.
    return "\n".join(lines) + "\n"


def packet_bytes(packet):
    return (json.dumps(packet, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def detach(main, packet):
    encoded = packet_bytes(packet)
    packet_sha256 = hashlib.sha256(encoded).hexdigest()
    scratch = Path(tempfile.gettempdir()).resolve()
    require(not scratch.is_relative_to(main.parent.resolve()), "detached Reviewer scratch must be outside the script directory")
    path = Path(tempfile.mkdtemp(prefix="proof2game-review-", dir=scratch)) / "gate.json"
    path.write_bytes(encoded)
    path.chmod(0o400)
    # Ship only standalone transport helpers, never the coordinator or manuscript.
    for filename, script in (("read_packet.py", READ_CHUNK), ("save_receipt.py", FORMAT_RECEIPT)):
        helper = path.with_name(filename)
        helper.write_text(f"PACKET_SHA256 = {packet_sha256!r}\n{script}", encoding="utf-8")
        helper.chmod(0o400)
    return {"path": str(path), "sha256": packet_sha256, "message": worker_prompt(packet, path, packet_sha256)}


def review_packet(task, token, status, *, parsed=None):
    require(not status["stale"], "live script and ledger differ")
    require(not status["pending_write"], "candidate write interrupted; run recover")
    action = next((item for item in status["actions"] if item["token"] == token), None)
    require(action is not None, "no current assignment matches this review token")
    if parsed is None:
        parsed = state.parse_script(task / "main.tex", status["state"])
    cutoff = status["state"]["target"].get("cutoff")
    theorem_sources = []
    if action.get("gate") == manuscript.EXTERNAL_THEOREM_GATE:
        allowed = ("id", "sha256", "title", "version", "public_date", "source_url", "pdf_path",
                   "cited_locations_physical_pages")
        theorem_sources = [{key: row[key] for key in allowed}
                           for row in state.source_citations(task, status["state"], action["theorem_sources"])]
    packet = build_packet(task / "main.tex", action, cutoff=cutoff, theorem_sources=theorem_sources, parsed=parsed)
    return action, packet


def current_review(task, token):
    status = state.transact(task, {"op": "status"})
    action, packet = review_packet(task, token, status)
    return status["state"]["revision"], action, packet


def prepare_action(task, revision, action, packet):
    result = detach(task / "main.tex", packet)
    result.update(
        revision=revision,
        token=packet["token"],
        snapshot_digest=packet["snapshot_digest"],
        operation="continue" if action["identity"] else "fresh",
        session=action["identity"]["session"] if action["identity"] else None,
        model=action["model"],
        effort=action["effort"],
        tool_release=action["tool_release"],
    )
    return result


def prepare(task, token):
    task = intake.resolve_task_path(task)
    return prepare_action(task, *current_review(task, token))


def prepare_batch(task, tokens):
    require(isinstance(tokens, list) and tokens and all(isinstance(token, str) and token for token in tokens),
            "provide a nonempty list of Reviewer tokens")
    require(len(tokens) == len(set(tokens)), "Reviewer tokens must be distinct")
    task = intake.resolve_task_path(task)
    status = state.transact(task, {"op": "status"})
    parsed = state.parse_script(task / "main.tex", status["state"])
    actions = [review_packet(task, token, status, parsed=parsed) for token in tokens]
    return [prepare_action(task, status["state"]["revision"], action, packet) for action, packet in actions]


def receipt_request(task, status, token, session, receipt, *, parsed=None):
    require(isinstance(receipt, dict), "expected one Reviewer receipt object")
    action, packet = review_packet(task, token, status, parsed=parsed)
    require(action["identity"] and session == action["identity"]["session"],
            "receipt must come from the bound Reviewer session")
    binding = {key: packet[key] for key in ("token", "snapshot_digest", "component", "gate")}
    binding["packet_sha256"] = hashlib.sha256(packet_bytes(packet)).hexdigest()
    require(all(receipt.get(key) == value for key, value in binding.items()),
            "receipt does not match the current detached review packet")
    fields = ("verdict", "evidence", "issue", "location", "sources", "source", "source_version", "required",
              "theorem_uses", "theorems", "theorem_finding")
    request = {key: receipt[key] for key in fields if key in receipt}
    return {**request, **binding, "session": session}


def accept_receipt(task, token, session, receipt):
    task = intake.resolve_task_path(task)
    status = state.transact(task, {"op": "status"})
    request = receipt_request(task, status, token, session, receipt)
    return state.transact(task, {**request, "op": "result", "expected_revision": status["state"]["revision"]})


def accept_receipts(task, receipts):
    require(isinstance(receipts, list) and receipts, "provide a nonempty list of Reviewer receipts")
    task = intake.resolve_task_path(task)
    status = state.transact(task, {"op": "status"})
    parsed = state.parse_script(task / "main.tex", status["state"])
    results = []
    for row in receipts:
        require(isinstance(row, dict), "each batch entry needs the exact receipt and its observed host session")
        receipt = row.get("receipt")
        require(isinstance(receipt, dict), "expected one Reviewer receipt object")
        results.append(receipt_request(task, status, receipt.get("token"), row.get("session"), receipt, parsed=parsed))
    return state.transact(task, {"op": "review-results", "results": results,
                                "expected_revision": status["state"]["revision"]})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--task", required=True, type=Path)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--token")
    mode.add_argument("--batch-tokens", help="Prepare distinct current tokens from a JSON array in a file or - for stdin.")
    mode.add_argument("--batch-receipts", help="Atomically record a JSON array of session/receipt objects from a file or - for stdin.")
    parser.add_argument("--receipt", help="Record the supplied receipt file, or - for stdin.")
    parser.add_argument("--session", help="Host session observed returning the receipt.")
    parser.add_argument("--compact", action="store_true", help="For a recorded receipt, return scheduling metadata instead of full ledger; durable evidence and checks are unchanged.")
    arguments = parser.parse_args()
    if bool(arguments.receipt) != bool(arguments.session):
        parser.error("--receipt and --session must be used together")
    if arguments.receipt and not arguments.token:
        parser.error("--receipt needs a single --token")
    if arguments.compact and not (arguments.receipt or arguments.batch_receipts):
        parser.error("--compact is for receipt recording only")
    try:
        if arguments.batch_receipts:
            records = (json.load(sys.stdin) if arguments.batch_receipts == "-"
                       else json.loads(Path(arguments.batch_receipts).read_text(encoding="utf-8")))
            result = accept_receipts(arguments.task, records)
        elif arguments.batch_tokens:
            tokens = (json.load(sys.stdin) if arguments.batch_tokens == "-"
                      else json.loads(Path(arguments.batch_tokens).read_text(encoding="utf-8")))
            result = prepare_batch(arguments.task, tokens)
        elif arguments.receipt:
            receipt = (json.load(sys.stdin) if arguments.receipt == "-"
                       else json.loads(Path(arguments.receipt).read_text(encoding="utf-8")))
            result = accept_receipt(arguments.task, arguments.token, arguments.session, receipt)
        else:
            result = prepare(arguments.task, arguments.token)
        if arguments.compact:
            result = state.compact_display(result)
    except (KeyError, ValueError, TypeError, OSError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
