#!/usr/bin/env python3
"""Task-local verification ledger. JSON operations record real role evidence."""
import argparse
import copy
import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import uuid

import intake
from intake import resolve_task_path
import manuscript

REVIEW_LIMIT = 10
STATEMENT_EXPRESSION_POLICY = 1
MIN_SIMPLIFICATION_REDUCTION_PERCENT = 10

GATES = manuscript.GATES
EXTERNAL_THEOREM_GATE = manuscript.EXTERNAL_THEOREM_GATE
THEOREM_DEFECTS = ("counterexample", "proof-error")
STATE_FILE = "state.json"
JOURNAL_FILE = "state.pending.json"
PACKAGE_RECEIPT = ".proof2game-import.json"
REVIEW_EVIDENCE_DIR = "review-evidence"
SCRIPT_SUFFIXES = {
    ".tex", ".sty", ".cls", ".def", ".cfg", ".clo", ".bib", ".bst", ".png", ".jpg",
    ".jpeg", ".svg", ".eps", ".pdf", ".ttf", ".otf", ".csv", ".dat", ".tikz",
}
RESERVED_DIRS = {"deliveries", "staging", "originals", "checkpoints", "ocr", ".git", "references"}


class Rejected(ValueError):
    """An operation failed a recorded precondition."""


def require(condition, message):
    if not condition:
        raise Rejected(message)


def evidence(value, *, field=None):
    message = f"{field} must be a nonempty string" if field else "nonempty evidence required"
    require(isinstance(value, str) and value.strip(), message)
    return value


def read_json(path):
    with Path(path).open(encoding="utf-8") as stream:
        return json.load(stream)


def default_models():
    configured = read_json(Path(__file__).resolve().parents[1] / "references" / "roles.json")
    return {role: [value["model"], value["reasoning_effort"]] for role, value in configured.items()}


def atomic_write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(prefix=f".{path.name}-", dir=path.parent, delete=False) as stream:
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(stream.name, path)
    fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def json_bytes(record):
    return (json.dumps(record, indent=2, ensure_ascii=False) + "\n").encode()


def file_digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None


def confined(root, name):
    require(isinstance(name, str) and name, "expected a task-relative path")
    relative = Path(name)
    output = root / relative
    require(not relative.is_absolute() and ".." not in relative.parts and output.resolve().is_relative_to(root),
            f"path leaves its working directory: {name}")
    require(output.absolute() == output.resolve(), f"symlink in managed path: {name}")
    return output


def components(snapshot):
    return {component["id"]: component for component in snapshot["components"]}


def root_target(task):
    target = read_json(task / "target.json")
    require(target["project_type"] in ("unpublished", "public", "research"), "unknown project type")
    require(target["id"] == task.name, "target identity does not match its version work directory")
    if target["project_type"] == "public":
        require(datetime.date.fromisoformat(target["cutoff"]).isoformat() == target["cutoff"] == target["public_date"],
                "public validation requires the selected version's exact publication date")
    else:
        require(target.get("cutoff") is None, "unpublished validation has no public cutoff")
    original = confined(task, target["original_path"])
    require(file_digest(original) == target["sha256"], "target original differs from its intake record")
    return target


def optional_goal(request):
    goal = request.get("goal")
    if goal is not None:
        require(isinstance(goal, dict), "expected a real host Goal receipt or null")
        evidence(goal.get("id"), field="Goal id")
        evidence(goal.get("evidence"), field="Goal evidence")
    return goal


def goal_tracking(request, *, required):
    goal = optional_goal(request)
    fallback = request.get("goal_fallback")
    if fallback is not None:
        require(goal is None and isinstance(fallback, dict)
                and fallback.get("reason") in ("unavailable", "declined"),
                "ledger-only validation needs an unavailable Goal capability or explicit user refusal")
        evidence(fallback.get("evidence"), field="Goal fallback evidence")
    require(not required or goal is not None or fallback is not None,
            "record the native Goal or why it cannot be created before starting verification")
    return goal, fallback


def confirmed_scope(request):
    scope = request.get("scope")
    require(isinstance(scope, dict), "confirm the target theorem list with the user first")
    confirmation = evidence(scope.get("confirmation"), field="target theorem confirmation")
    targets = scope.get("targets")
    require(isinstance(targets, list) and targets, "confirm at least one target theorem")
    confirmed = []
    for item in targets:
        require(isinstance(item, dict), "each target needs an ID, a number or locator, and a short statement")
        confirmed.append({key: evidence(item.get(key), field=f"target {key}")
                          for key in ("id", "number", "statement")})
    require(len({item["id"] for item in confirmed}) == len(confirmed), "duplicate confirmed target theorem")
    return {"targets": confirmed, "confirmation": confirmation}


def selected_targets(state):
    scope = state.get("scope")
    return [item["id"] for item in scope["targets"]] if scope else None


def parse_script(main, state):
    return manuscript.parse(main, target_ids=selected_targets(state))


def delivery_requests(target, request):
    products = request.get("deliveries", {})
    kinds = {"game", "referee", "withdrawal-referee"} if target["project_type"] == "public" else {"game", "paper"}
    require(isinstance(products, dict) and products.keys() <= kinds,
            "request delivery of a game, a private paper, or a public referee report as applicable")
    return {kind: evidence(value, field=f"{kind} user request") for kind, value in products.items()}


def entry_fields(target, request, models, *, preparing=False):
    entry = request["entry"]
    require(entry in ("guided", "verify", "refactor", "research"), "unknown entry")
    require((entry == "research") == (target["project_type"] == "research"), "use the research workflow for Research Notes")
    coordinator = request.get("coordinator")
    for role, value in request.get("models", {}).items():
        require(role in models and isinstance(value, list) and len(value) == 2, f"bad role configuration: {role}")
        require(role != "paper_writer" or value == models[role], "the unpublished paper Writer model and effort are fixed")
        models[role] = [evidence(value[0]), evidence(value[1])]
    if entry == "research":
        require(not any(key in request for key in ("goal", "goal_fallback", "deliveries")),
                "research does not take Goal or legacy delivery fields")
        require(request.get("host") == "codex-cloud", "research requires Codex Cloud")
        active_roles = {"coordinator", "reviewer", "batcher", "fixer", "explorer", "simplification", "refactor"}
        require(request.get("models", {}).keys() <= active_roles, "model override names an inactive role")
        models = {role: values for role, values in models.items() if role in active_roles}
        for role in ("explorer", "refactor"):
            if role not in request.get("models", {}):
                models[role] = ["gpt-6.3-astra", "high"]
        goal, fallback = None, None
    else:
        goal, fallback = goal_tracking(request, required=entry != "refactor" and not preparing)
    host = request.get("host", "macos")
    require(host in ("macos", "codex-cloud"), "unknown authoring host")
    fields = {"entry": entry, "host": host, "goal": goal, "goal_fallback": fallback, "goal_complete": None,
              "coordinator": coordinator, "tool_release": evidence(request.get("tool_release")), "models": models}
    if entry != "refactor":
        check_coordinator(coordinator, models["coordinator"], host)
        fields.update(scope=confirmed_scope(request), delivery_requests=delivery_requests(target, request),
                      verification=None)
    return fields


def init(task, target, request, *, preparing=False):
    fields = entry_fields(target, request, default_models(), preparing=preparing)
    state = {
        "schema": 1, "revision": 0, "phase": "setup", "target": target, **fields,
        "snapshot": None, "universe": [], "safe": [],
        "round": None, "loop_active": False, "actions": {}, "used_sessions": {},
        "counters": {"rounds": 0, "loops": 0, "explorations": 0}, "history": [],
        "round_serial": 0, "optional_unavailable": {}, "findings": [], "source_results": {},
        "external_theorem_results": {},
        "explored_digest": None, "route": None, "attempt": None, "checkpoints": [],
        "delivery": None, "superseded": [], "pause": None, "decision": None,
        "withdrawal": None,
        "statement_expression_policy": STATEMENT_EXPRESSION_POLICY,
    }
    if fields.get("scope"):
        record(state, "scope-confirmed", scope=fields["scope"])
    if preparing:
        require(state["entry"] in ("guided", "verify", "research"), "setup is for manuscript or script verification")
    else:
        attach_script(task, state, request)
    return state


def attach_script(task, state, request):
    if state["entry"] not in ("refactor", "research"):
        require(state["goal"] is not None or state["goal_fallback"] is not None,
                "record the native Goal or its fallback before starting verification")
    live, _ = parse_script(task / "main.tex", state)
    state.update(phase="dispatch", snapshot=live, universe=list(live["main_results"]))
    if state["entry"] == "refactor":
        pause(state, "manual-refactor", evidence(request.get("reason")))
    else:
        ensure_checkpoint(task, state)


def check_identity(identity, config):
    require(isinstance(identity, dict), "real worker identity required")
    require([identity.get("model"), identity.get("effort")] == config, "host role configuration mismatch")
    evidence(identity.get("evidence"))
    return evidence(identity.get("session"))


def check_coordinator(identity, config, host):
    if host == "codex-cloud":
        require(isinstance(identity, dict), "real coordinator identity required")
        # The active chat already has a model. Its observed configuration is
        # recorded independently of the desired profile for a new session.
        config = [evidence(identity.get(key), field=key) for key in ("model", "effort")]
    return check_identity(identity, config)


def record(state, kind, **details):
    state["history"].append({"kind": kind, **details})


def pause(state, kind, reason):
    state["pause"] = {"kind": kind, "reason": reason, "resume": state["phase"]}
    state["phase"] = "paused"
    record(state, "pause", pause=state["pause"])


def block_for_refactor(state, reason, *, needs_user=False):
    if state["entry"] != "research" or state["attempt"]:
        pause(state, "mathematical-blocker", reason)
    elif needs_user or (state["decision"] or {}).get("targets"):
        pause(state, "refactor", reason)
    else:
        state["phase"] = "refactor-needed"
        record(state, "refactor-needed", snapshot_digest=live_digest(state), evidence=reason)


def ordered(state, ids):
    snapshot = state["snapshot"]
    return [row["id"] for row in snapshot["components"] if row["id"] in ids] if snapshot else []


def unsafe(state):
    return set(state["universe"]) - set(state["safe"])


def live_digest(state):
    return state["snapshot"]["snapshot_digest"]


def role_action(state, role, **context):
    token = uuid.uuid4().hex
    model, effort = state["models"][role]
    if identity := context.get("identity"):
        model, effort = identity["model"], identity["effort"]
    state["actions"][token] = {
        "token": token, "role": role, "snapshot_digest": live_digest(state),
        "model": model, "effort": effort, "tool_release": state["tool_release"],
        "identity": None, "waiting": None, **context,
    }
    if role != "reviewer" and (targets := selected_targets(state)) is not None:
        state["actions"][token]["targets"] = targets
    return state["actions"][token]


def gate_plan(state, component, review):
    if "gate_plan" in review:
        return review["gate_plan"]
    # A round already in progress keeps its saved gate positions and source waits.
    # Its old passes will be eligible for a supplemental review at the boundary.
    typ = components(state["snapshot"])[component]["type"]
    return [gate for gate in GATES[typ] if gate != EXTERNAL_THEOREM_GATE]


def prior_source_rows(state, component):
    # Legacy source_results stores the sources receipt first and the reuse receipt second.
    return next(iter(state["source_results"].get(component, [])), [])


def pending_theorem_reviews(state):
    if not state["snapshot"] or state.get("withdrawal") or state["entry"] == "refactor":
        return set()
    reviewed = state.get("external_theorem_results", {})
    eligible = (set(state["safe"]) & set(state["snapshot"]["cone"])) - reviewed.keys()
    return {cid for cid in eligible if prior_source_rows(state, cid)}


def theorem_key(row):
    require(isinstance(row, dict), "each external theorem must identify a source and result locator")
    return tuple(evidence(row.get(field), field=field) for field in ("id", "sha256", "locator"))


# An exact literal locator is still required for binding, receipts and confirmed
# affected-consumer mechanics. Historical evidence lookup is more permissive:
# a prior judgment about the same numbered result in the same immutable source
# can be relevant even when one locator names a subsection or appends prose.
NUMBERED_RESULT = re.compile(
    r"^\s*(theorem|proposition|lemma|corollary)\s+"
    r"((?:[IVXLCDM]+\.)?\d+(?:\.\d+)*)(?=\s|[(:,;\[]|$|\.(?!\d))",
    re.IGNORECASE,
)


def related_theorem_evidence(left, right):
    if left == right:
        return True
    if left[:2] != right[:2]:
        return False
    labels = [NUMBERED_RESULT.match(key[2]) for key in (left, right)]
    return bool(all(labels) and tuple(x.casefold() for x in labels[0].group(1, 2))
                == tuple(x.casefold() for x in labels[1].group(1, 2)))


def source_theorem_keys(rows):
    return {(row["id"], row["sha256"], locator) for row in rows
            for locator in row.get("locators", row.get("cited_locations_physical_pages", {}))}


def review_action(state, component, review):
    plan = gate_plan(state, component, review)
    gate = plan[review["gate_position"]]
    context = {}
    if gate == EXTERNAL_THEOREM_GATE:
        supplemental = plan == [EXTERNAL_THEOREM_GATE]
        checked = next((row for row in review["gates"] if row["gate"] == "sources"), {})
        rows = prior_source_rows(state, component) if supplemental else checked["sources"]
        uses = checked.get("theorem_uses")
        keys = source_theorem_keys(rows) if uses is None else {theorem_key(row) for row in uses}
        prior = [item for cid, result in state.get("external_theorem_results", {}).items()
                 if cid != component for item in result["theorems"]
                 if any(related_theorem_evidence(theorem_key(item), key) for key in keys)]
        confirmed = [{"finding": event["finding"], "evidence": event["evidence"],
                      "verification": event["verification"]}
                     for event in state["history"] if event["kind"] == "external-theorem-defect-confirmed"
                     and any(related_theorem_evidence(theorem_key(event["finding"]), key) for key in keys)]
        context = {"theorem_sources": rows, "theorem_uses": uses, "prior_theorem_judgments": prior,
                   "confirmed_theorem_defects": confirmed, "supplemental": supplemental}
    return role_action(state, "reviewer", round=state["round"]["id"], component=component,
                       gate=gate, source_blind=gate not in manuscript.LITERATURE_GATES,
                       independent_of_target=state["target"]["project_type"] == "public",
                       research=state["entry"] == "research",
                       identity=review["identity"], source_resolution=review.get("source_resolution"), **context)


def add_reviews(state):
    current = state["round"]
    reviewers = [action for action in state["actions"].values() if action["role"] == "reviewer"]
    running = sum(not action["waiting"] for action in reviewers)
    dispatched = {action["component"] for action in reviewers}
    for component, review in current["reviews"].items():
        if running >= REVIEW_LIMIT:
            break
        if component not in dispatched and review["verdict"] is None:
            review_action(state, component, review)
            running += 1


def queue_fixer(state):
    current = state["round"]
    state["phase"] = "fix"
    role_action(state, "fixer", round=current["id"], issues=current["issues"], order=current["batch"],
                cutoff=state["target"].get("cutoff"))


def validate_batch_groups(groups, issue_ids, issues):
    require(isinstance(groups, list), "batch groups must be a list")
    grouped_ids = []
    for group in groups:
        require(isinstance(group, dict), "batch group must be an object")
        relationship = group.get("relationship")
        require(isinstance(relationship, str) and relationship.strip(), "batch group needs a repair relationship")
        members = group.get("issue_ids")
        require(isinstance(members, list) and members and
                all(isinstance(key, str) and key in issues for key in members),
                "batch group must name accepted issues")
        grouped_ids.extend(members)
        if "findings" in group:
            originals = [{"id": key, **issues[key]} for key in members]
            require(group["findings"] == originals, "batch group changed accepted finding evidence")
    require(grouped_ids == issue_ids, "batch groups must match the complete issue order")


def advance_review(state):
    add_reviews(state)
    current = state["round"]
    if state["actions"] or any(review["verdict"] is None for review in current["reviews"].values()):
        return
    if not current["issues"]:
        finish_round(state, set())
    else:
        state["phase"] = "batch"
        role_action(state, "batcher", round=current["id"], issues=current["issues"], pending_source_tokens=[])


def refresh_statement_expression(state):
    """An old statement pass did not require checking the formal environment."""
    if state.get("statement_expression_policy", 0) >= STATEMENT_EXPRESSION_POLICY:
        return False
    state["statement_expression_policy"] = STATEMENT_EXPRESSION_POLICY
    old_passes = {row["id"] for row in state["snapshot"]["components"] if row["type"] == "statement"}
    recheck = old_passes & set(state["safe"])
    if not recheck:
        return False
    state["safe"] = ordered(state, set(state["safe"]) - recheck)
    retain_safe_evidence(state)
    state["route"] = None
    record(state, "statement-expression-policy", policy=STATEMENT_EXPRESSION_POLICY,
           recheck=ordered(state, recheck))
    return True


def reopen_review(state):
    if state["phase"] not in ("batch", "fix"):
        return
    for token, action in list(state["actions"].items()):
        if action["role"] in ("batcher", "fixer"):
            require(action["role"] != "fixer" or not action["identity"], "cannot reopen an active Fixer")
            record(state, "review-resumed-before-fix", action=action)
            del state["actions"][token]
    state["round"]["batch"] = None
    state["phase"] = "review"


def dispatch(state, task):
    if state["phase"] != "dispatch" or state["actions"]:
        return
    require(state["entry"] == "research" or not state.get("scope") or state["goal"] is not None or state.get("goal_fallback") is not None,
            "record the native Goal or its fallback with track-goal before resuming verification")
    refresh_statement_expression(state)
    snapshot = state["snapshot"]
    todo = unsafe(state) & set(snapshot["cone"])
    if not state["round_serial"]:
        todo |= unsafe(state) & set(snapshot["main_results"])
    supplements = pending_theorem_reviews(state)
    if todo or supplements:
        if not state["loop_active"]:
            state["loop_active"] = True
        state["round_serial"] += 1
        byid = components(snapshot)
        reviews = {
            cid: {"gate_position": 0, "identity": None, "gates": [], "verdict": None,
                  "gate_plan": [EXTERNAL_THEOREM_GATE] if cid in supplements else list(GATES[byid[cid]["type"]])}
            for cid in ordered(state, todo | supplements)
        }
        state["round"] = {"id": state["round_serial"], "reviews": reviews, "issues": {},
                          "dispositions": {}, "batch": None, "staging": None}
        state["phase"] = "review"
        add_reviews(state)
        return
    if state["loop_active"]:
        state["counters"]["loops"] += 1
        state["loop_active"] = False
    if state["explored_digest"] != live_digest(state):
        state["phase"] = "explore"
        cone = set(snapshot["cone"])
        role_action(state, "explorer", cone=snapshot["cone"], added=ordered(state, cone - set(state["universe"])),
                    removed=ordered(state, set(state["universe"]) - cone), cutoff=state["target"].get("cutoff"))
        return
    require(set(snapshot["cone"]) <= set(state["safe"]), "scope is not fully safe")
    if snapshot["open_obligations"]:
        block_for_refactor(state, "Open proof obligations: " + ", ".join(snapshot["open_obligations"]))
        return
    check_bound_sources(task, state)
    if state.get("compiled_digest") != live_digest(state):
        record(state, "compiled-script", build=compile_script(task, target_ids=selected_targets(state)),
               snapshot_digest=live_digest(state))
        state["compiled_digest"] = live_digest(state)
    if state["attempt"] is not None and state["target"]["project_type"] != "public":
        state["phase"] = "compare"
        role_action(state, "simplification", checkpoint=state["attempt"]["checkpoint"],
                    prior_attempts=route_attempt_history(state))
        return
    if (route := state["route"]) and route["verdict"] in ("pass", "no-simplification") \
            and route["snapshot_digest"] == live_digest(state) \
            and route["report_sha256"] == report_digest(task, state["findings"]):
        finish_route(state)
        return
    state["phase"] = "route"
    role = "public_route" if state["target"]["project_type"] == "public" else "simplification"
    threshold = ({"minimum_reduction_percent": MIN_SIMPLIFICATION_REDUCTION_PERCENT}
                 if state["entry"] == "research" else {})
    role_action(state, role, cutoff=state["target"].get("cutoff"), prior_attempts=route_attempt_history(state),
                findings=state["findings"], report_sha256=report_digest(task, state["findings"]),
                **threshold)


def route_attempt_history(state):
    return [item for item in state["history"] if item["kind"] in ("route-attempt", "route-resolution")]


def report_digest(task, findings):
    if not findings:
        return None
    digest = file_digest(confined(task, "report.md"))
    require(digest is not None, "confirmed hard findings require project report.md")
    return digest


def get_action(state, request, *, bound=False):
    action = state["actions"].get(request.get("token"))
    require(action is not None and request.get("snapshot_digest") == action["snapshot_digest"] == live_digest(state),
            "stale or missing action binding")
    if bound:
        require(action["identity"] and request.get("session") == action["identity"]["session"],
                "the bound role session must return the result")
    return action


def bind(state, request):
    action = get_action(state, request)
    require(not action["identity"] and not action["waiting"], "action already bound or waiting")
    identity = {field: request.get(field) for field in ("session", "model", "effort", "evidence")}
    requested = [action["model"], action["effort"]]
    config = [identity["model"], identity["effort"]]
    if config != requested and state.get("host") == "codex-cloud":
        fallback = request.get("model_fallback")
        require(isinstance(fallback, dict), "record the failed requested launch and the comparable Cloud substitute")
        failure = evidence(fallback.get("failure"), field="actual requested launch failure")
        comparison = evidence(fallback.get("comparison"), field="comparable capability and cost")
        config = [evidence(value) for value in config]
        record(state, "cloud-model-fallback", token=action["token"], role=action["role"],
               requested=requested, actual=config, session=identity["session"],
               failure=failure, comparison=comparison)
        action.update(model=config[0], effort=config[1])
    else:
        config = requested
    session = check_identity(identity, config)
    require(session not in state["used_sessions"] and session != (state["coordinator"] or {}).get("session"),
            "a fresh independent host session is required")
    state["used_sessions"][session] = {"role": action["role"], "component": action.get("component")}
    action["identity"] = identity
    if action["role"] == "reviewer":
        state["round"]["reviews"][action["component"]]["identity"] = identity


def replace(state, request):
    action = get_action(state, request, bound=True)
    record(state, "lost-session", action=action, evidence=evidence(request.get("evidence")))
    del state["actions"][action["token"]]
    if action["role"] == "reviewer":
        reopen_review(state)
        cid = action["component"]
        review = state["round"]["reviews"][cid]
        if "gate_plan" not in review:
            review["gate_plan"] = list(GATES[components(state["snapshot"])[cid]["type"]])
        review.update(gate_position=0, identity=None, gates=[], source_resolution=None)
        add_reviews(state)
        return
    fields = {key: value for key, value in action.items() if key not in
              ("token", "role", "identity", "model", "effort", "tool_release", "waiting", "snapshot_digest",
               "dispositions", "staging")}
    if action["role"] == "fixer" and state["round"] is not None:
        current = state["round"]
        fields.update(dispositions=current["dispositions"], staging=current["staging"], verify_previous_repairs=True)
    role_action(state, action["role"], waiting=action["waiting"], **fields)


def source_wait_version(version):
    if version is None:
        return None
    exact_version = evidence(version)
    # Earlier reviewer prompts led workers to send this placeholder as a version.
    return None if exact_version.strip().casefold() == "unknown" else exact_version


def wait_source(state, action, request):
    if action["role"] == "reviewer":
        require(action["gate"] in manuscript.SOURCE_REVIEW_GATES,
                "only sources and reuse gates can queue a citation PDF wait")
    role_specific = request.get("required")
    require(isinstance(role_specific, bool), "mark a source as required or optional")
    source = intake.identifier(request.get("source"))
    version = source_wait_version(request.get("source_version"))
    location = evidence(request.get("location"))
    prior = state["optional_unavailable"].get(source)
    if not role_specific and prior and source_wait_version(prior.get("source_version")) == version:
        action["source_resolution"] = {**prior, "source_version": version, "location": location}
        return
    action["waiting"] = {"source": source, "source_version": version, "required": role_specific, "location": location,
                         "evidence": evidence(request.get("evidence"))}
    record(state, "source-wait", action=action["token"], **action["waiting"])
    if action["role"] == "reviewer":
        advance_review(state)


def resolve_source(task, state, request):
    action = get_action(state, request)
    wait = action["waiting"]
    require(wait is not None, "the action is not waiting for a source")
    require(wait.get("kind") != "reviewer-sources", "resolve the waiting Reviewer source using its own token")
    status = request.get("status")
    require(status in ("available", "unavailable", "waived"), "unknown source resolution")
    require(status != "waived" or not wait["required"], "a required source cannot be waived")
    override = request.get("version_override")
    if "version_override" in request:
        require(status == "available" and isinstance(override, dict),
                "an edition override requires an available source and explicit user confirmation")
    user_confirmation = request.get("user_confirmation")
    if user_confirmation is not None:
        require(status == "unavailable" and action["role"] == "reviewer",
                "confirm an unavailable source with the waiting Reviewer")
        evidence(user_confirmation, field="user source confirmation")
    closing_assessment = action["role"] == "simplification" and state["phase"] == "route"
    internal_required = (state["entry"] == "research" and wait["required"]
                         and (action["role"] in ("refactor", "explorer") or closing_assessment))
    if (status == "unavailable" and (action["role"] in ("reviewer", "fixer") or internal_required)
            and user_confirmation is None):
        record(state, "source-still-unavailable", action=action["token"], evidence=evidence(request.get("evidence")))
        if state["phase"] == "review":
            advance_review(state)
        return
    version = source_wait_version(wait.get("source_version"))
    resolution = {**wait, "source_version": version, "status": status, "evidence": evidence(request.get("evidence"))}
    if user_confirmation is not None:
        resolution["user_confirmation"] = user_confirmation
    if status == "available":
        reference = intake.checked_record(task.parent.parent, "reference", evidence(request.get("reference_id")))
        intake.check_external_reference(state["target"], reference)
        cutoff = state["target"].get("cutoff")
        require(not cutoff or intake.published_by(reference["public_date"], cutoff),
                "source needs an eligible version before resuming")
        require(reference["work_key"] == wait["source"], "reference does not match the requested source work key")
        if override is not None:
            selected = evidence(override.get("version"), field="version_override.version")
            confirmation = evidence(override.get("user_confirmation"), field="version_override.user_confirmation")
            require(reference["version"] == selected, "reference does not match the user-selected source version")
            resolution.update(requested_source_version=version, source_version=selected,
                              version_override={"version": selected, "user_confirmation": confirmation})
        elif version is not None:
            require(reference["version"] == version, "reference does not match the requested source version")
        resolution.update(reference_id=reference["id"], reference_version=reference["version"],
                          reference_sha256=reference["sha256"])
    if action["role"] == "reviewer":
        assigned = [row for row in state["actions"].values()
                    if row["role"] == "reviewer" and not row["waiting"]]
        if len(assigned) >= REVIEW_LIMIT:
            queued = next((row for row in reversed(assigned) if not row["identity"]), None)
            require(queued is not None, "all Reviewer slots are bound; resume this source when a slot opens")
            del state["actions"][queued["token"]]
            record(state, "review-dispatch-deferred", action=queued, resumed=action["token"])
        reopen_review(state)
    action["waiting"] = None
    action["source_resolution"] = resolution
    if action["role"] == "reviewer":
        state["round"]["reviews"][action["component"]]["source_resolution"] = resolution
    if status != "available" and not wait["required"]:
        state["optional_unavailable"][wait["source"]] = resolution
    record(state, "source-resolution", action=action["token"], **resolution)


def source_citations(task, state, rows):
    require(isinstance(rows, list), "provide sources: [] when this decision uses no outside sources")
    if not rows:
        return []
    normalized = []
    for row in rows:
        require(isinstance(row, dict), "each cited source must be an object")
        item = dict(row)
        if "locators" in item:
            locators = item.pop("locators")
            require(item.get("cited_locations_physical_pages", locators) == locators,
                    "conflicting physical page locators")
            item["cited_locations_physical_pages"] = locators
        normalized.append(item)
    return intake.verify_citations(task.parent.parent, {
        "task_id": state["target"]["id"], "sources": normalized,
    })["sources"]


def verify_source_rows(task, state, rows):
    source_citations(task, state, rows)
    return rows


def check_bound_sources(task, state):
    for cid in set(state["safe"]) & set(state["snapshot"]["cone"]):
        for rows in state["source_results"].get(cid, []):
            verify_source_rows(task, state, rows)


def theorem_rows(rows, allowed, *required_fields):
    require(isinstance(rows, list), "external theorem records must be an array")
    seen = set()
    for row in rows:
        key = theorem_key(row)
        require(key in allowed, "external theorem receipt must match a verified sources locator")
        require(key not in seen, "record each external theorem once per component")
        seen.add(key)
        for field in required_fields:
            evidence(row.get(field), field=field)
    return seen


def check_theorem_materials(row):
    materials = row.get("materials", [])
    require(isinstance(materials, list), "theorem assessment materials must be an array")
    for material in materials:
        require(isinstance(material, dict), "assessment materials need a source and locator")
        evidence(material.get("source"), field="materials.source")
        evidence(material.get("locator"), field="materials.locator")


def check_theorem_finding(finding, allowed):
    require(theorem_key(finding) in allowed, "theorem finding must match a verified sources locator")
    require(finding.get("kind") in ("uncertain", *THEOREM_DEFECTS), "unknown external theorem finding kind")
    check_theorem_materials(finding)


def external_theorem_result(action, request, result):
    allowed = source_theorem_keys(action["theorem_sources"])
    if result["verdict"] == "pass":
        require("theorem_finding" not in request, "a theorem finding requires nonpass")
        checks = request.get("theorems")
        reviewed = theorem_rows(checks, allowed, "reason")
        if action["theorem_uses"] is not None:
            require(reviewed == {theorem_key(row) for row in action["theorem_uses"]},
                    "record a judgment for every external theorem identified at the sources gate")
        for check in checks:
            check_theorem_materials(check)
        result["theorems"] = checks
    else:
        require("theorems" not in request, "a nonpass reports the specific theorem issue")
        if "theorem_finding" in request:
            finding = request["theorem_finding"]
            check_theorem_finding(finding, allowed)
            result["theorem_finding"] = finding


def review_result(task, state, action, request):
    current = state["round"]
    cid = action["component"]
    review = current["reviews"][cid]
    verdict = request.get("verdict")
    require(verdict in ("pass", "nonpass"), "expected pass or nonpass")
    if action["gate"] == "expression" and verdict == "pass":
        component = components(state["snapshot"])[cid]
        if component["type"] == "statement":
            text = confined(task, component["path"]).read_text(encoding="utf-8")
            layout = manuscript.statement_layout(text, component.get("explicit_statement", False))
            require(not layout["embedded_headings"],
                    "Statement expression cannot pass with a bold Statement. or Comment. heading inside the formal result.")
    if (resolution := action.get("source_resolution")) and resolution["required"] and resolution["status"] == "unavailable":
        require(verdict == "nonpass", "reviewer must report missing indispensable evidence as nonpass")
    result = {"gate": action["gate"], "verdict": verdict, "evidence": evidence(request.get("evidence")),
              "session": action["identity"]["session"], "snapshot_digest": live_digest(state)}
    if state["entry"] == "research":
        result["component_binding"] = components(state["snapshot"])[cid]
        if request.get("packet_sha256"):
            result["packet_sha256"] = request["packet_sha256"]
    gate = action["gate"]
    if gate in manuscript.SOURCE_REVIEW_GATES and (verdict == "pass" or "sources" in request):
        result["sources"] = verify_source_rows(task, state, request.get("sources"))
    else:
        require("sources" not in request, "only sources and reuse gates can record proof citations")
    if "theorem_uses" in request:
        require(gate == "sources" and verdict == "pass", "theorem uses belong to a sources pass")
        uses = request["theorem_uses"]
        theorem_rows(uses, source_theorem_keys(result["sources"]), "statement", "use")
        result["theorem_uses"] = uses
    elif gate == "sources" and verdict == "pass" and EXTERNAL_THEOREM_GATE in gate_plan(state, cid, review):
        require(not result["sources"], "list the actual theorem_uses for the verified sources")
        result["theorem_uses"] = []
    if gate == EXTERNAL_THEOREM_GATE:
        verify_source_rows(task, state, action["theorem_sources"])
        external_theorem_result(action, request, result)
    else:
        require("theorems" not in request and "theorem_finding" not in request,
                "external theorem judgments belong to the external theorem gate")
    if verdict == "pass" and resolution and resolution["required"] and resolution["status"] == "available":
        reference_id = resolution.get("reference_id")
        sha256 = resolution.get("reference_sha256")
        require(sha256 and any(row.get("id") == reference_id and row.get("sha256") == sha256
                               for row in result.get("sources", [])),
                "pass must cite the resolved required source and its original SHA-256")
        reference = intake.checked_record(task.parent.parent, "reference", reference_id)
        require(reference["work_key"] == resolution["source"] and reference["version"] == resolution.get("reference_version"),
                "resolved required source metadata changed; recheck the source")
    review["gates"].append(result)
    if verdict == "nonpass":
        result["location"] = evidence(request.get("location"), field="location")
        result["issue"] = evidence(request.get("issue"), field="issue")
        current["issues"][action["token"]] = {"component": cid, **result}
        review["verdict"] = verdict
        if result.get("theorem_finding", {}).get("kind") == "counterexample":
            record(state, "external-theorem-counterexample", issue=action["token"], component=cid)
    elif review["gate_position"] + 1 == len(gate_plan(state, cid, review)):
        review["verdict"] = "pass"
    else:
        review["gate_position"] += 1
        review["source_resolution"] = None
        review_action(state, cid, review)
    advance_review(state)


def retain_safe_evidence(state):
    safe = set(state["safe"])
    for key in ("source_results", "external_theorem_results", "accepted_gates"):
        state[key] = {cid: rows for cid, rows in state.get(key, {}).items() if cid in safe}


def theorem_consumers(state, finding, *, reviews=()):
    key = theorem_key(finding)
    checked = state.get("external_theorem_results", {})
    active = set(state["snapshot"]["cone"])
    matches = set()
    for cid in active:
        if cid in checked:
            if any(theorem_key(row) == key for row in checked[cid]["theorems"]):
                matches.add(cid)
        elif key in source_theorem_keys(prior_source_rows(state, cid)):
            matches.add(cid)
    for cid, review in reviews:
        if cid in active and any(theorem_key(row) == key for gate in review["gates"]
                                 for row in gate.get("theorems", [])):
            matches.add(cid)
    return matches


def affected_components(state, resolution):
    require(isinstance(resolution, dict) and resolution.get("status") in ("confirmed", "refuted"),
            "theorem resolution needs an independent confirmed or refuted judgment")
    evidence(resolution.get("evidence"))
    affected = resolution.get("affected_components", [])
    require(isinstance(affected, list) and all(isinstance(cid, str) for cid in affected)
            and set(affected) <= set(state["snapshot"]["cone"]), "affected components must be in the dependency union")
    require(not affected or resolution["status"] == "confirmed", "a refuted finding cannot invalidate other components")
    return set(affected)


def finish_round(state, invalidated):
    current = state["round"]
    require(not state["actions"], "worker result pending")
    require(all(item["verdict"] is not None for item in current["reviews"].values()),
            "complete every independent review before closing its round")
    require(set(current["dispositions"]) == set(current["issues"]), "each finding needs a Fixer disposition")
    passed = {cid for cid, item in current["reviews"].items() if item["verdict"] == "pass"}
    failed = current["reviews"].keys() - passed
    for issue_id, issue in current["issues"].items():
        finding = issue.get("theorem_finding", {})
        if finding.get("kind") not in THEOREM_DEFECTS:
            continue
        resolution = current["dispositions"][issue_id].get("theorem_resolution")
        require(resolution is not None, "Fixer must confirm or refute the concrete theorem defect")
        if resolution["status"] == "confirmed":
            affected = theorem_consumers(state, finding, reviews=current["reviews"].items())
            affected.update(resolution.get("affected_components", []))
            affected.add(issue["component"])
            invalidated |= affected
            record(state, "external-theorem-defect-confirmed", finding=finding, affected=ordered(state, affected),
                   snapshot_digest=issue["snapshot_digest"], evidence=issue["evidence"], verification=resolution["evidence"])
    if failed or invalidated:
        state["route"] = None
    state["safe"] = ordered(state, ((set(state["safe"]) | passed) & set(state["universe"])) - failed - invalidated)
    retain_round_passes(state, current, passed & set(state["safe"]))
    retain_safe_evidence(state)
    state["round"] = None
    state["counters"]["rounds"] += 1
    record(state, "round", round=current, invalidated=ordered(state, invalidated), safe=state["safe"],
           unsafe=ordered(state, unsafe(state)))
    state["phase"] = "dispatch"


def retain_round_passes(state, current, accepted):
    for cid in accepted:
        gates = current["reviews"][cid]["gates"]
        if state["entry"] == "research":
            by_gate = state.setdefault("accepted_gates", {}).setdefault(cid, {})
            for gate in gates:
                require(gate["verdict"] == "pass", "only passing gate evidence can be retained")
                by_gate[gate["gate"]] = gate
        citations = [gate["sources"] for gate in gates if "sources" in gate]
        if citations:
            state["source_results"][cid] = citations
        for gate in gates:
            if gate["gate"] == EXTERNAL_THEOREM_GATE:
                state.setdefault("external_theorem_results", {})[cid] = gate


def record_fix(state, action, request):
    current = state["round"]
    if request.get("staging"):
        current["staging"] = evidence(request["staging"])
    if request.get("issues"):
        for issue, disposition in request["issues"].items():
            require(issue in current["issues"], "unknown finding")
            require(disposition.get("status") in ("fixed", "resolved", "irrelevant", "clarified", "disagreed", "blocked"),
                    "unknown finding disposition")
            evidence(disposition.get("evidence"))
            previous = current["dispositions"].get(issue, {}).get("theorem_resolution")
            if "theorem_resolution" in disposition or previous:
                require(current["issues"][issue].get("theorem_finding", {}).get("kind") in THEOREM_DEFECTS,
                        "there is no concrete theorem defect to confirm or refute")
                resolution = disposition.get("theorem_resolution", previous)
                affected_components(state, resolution)
                disposition = {**disposition, "theorem_resolution": resolution}
            current["dispositions"][issue] = {**disposition, "session": action["identity"]["session"]}


def finding_records(task, state, items):
    require(state["target"]["project_type"] == "public", "hard findings are for public targets")
    require(isinstance(items, list), "hard findings must be a list")
    seen = set()
    for item in items:
        for field in ("id", "location", "original_conclusion", "evidence", "verification"):
            evidence(item.get(field))
        require(item["id"] not in seen, "duplicate hard finding")
        seen.add(item["id"])
        if revision := item.get("confirmed_revision"):
            evidence(revision.get("new_conclusion"))
            evidence(revision.get("user_confirmation"))
    report_digest(task, items)
    state["findings"] = items


def finish_explore(state):
    before = set(state["universe"])
    after = set(state["snapshot"]["cone"])
    state["universe"] = ordered(state, after)
    state["safe"] = ordered(state, set(state["safe"]) & after)
    retain_safe_evidence(state)
    state["explored_digest"] = live_digest(state)
    state["counters"]["explorations"] += 1
    record(state, "exploration", added=ordered(state, after - before), removed=sorted(before - after),
           snapshot_digest=live_digest(state))
    state["phase"] = "dispatch"


def result(task, state, request):
    action = get_action(state, request, bound=True)
    require(not action["waiting"], "resolve the source wait first")
    role = action["role"]
    outcome = request.get("verdict")
    if outcome == "waiting-source":
        wait_source(state, action, request)
        return
    worker_evidence = evidence(request.get("evidence"))
    needs_user = request.get("user_decision_required", False)
    if "user_decision_required" in request:
        require(state["entry"] == "research" and outcome == "blocked"
                and role in ("fixer", "explorer", "refactor") and isinstance(needs_user, bool),
                "a user decision flag requires a concrete research blocker")
    record(state, "worker-result", action=action, result=request)
    del state["actions"][action["token"]]
    if role == "reviewer":
        review_result(task, state, action, request)
    elif role == "batcher":
        current = state["round"]
        ordered_issues = request.get("issue_ids")
        require(isinstance(ordered_issues, list) and len(ordered_issues) == len(current["issues"])
                and set(ordered_issues) == set(current["issues"]), "batch must preserve every issue")
        if "groups" in request:
            validate_batch_groups(request["groups"], ordered_issues, current["issues"])
        if "pending_source_tokens" in request:
            require(request["pending_source_tokens"] == action["pending_source_tokens"],
                    "batch must preserve pending source tokens")
        if state["actions"] or any(review["verdict"] is None for review in current["reviews"].values()):
            require(action["pending_source_tokens"], "finish every review before the Fixer handoff")
            # An older release could dispatch Batcher while Reviewers were waiting.
            # Keep that receipt in history and gather the complete batch later.
            reopen_review(state)
            advance_review(state)
        else:
            current["batch"] = ordered_issues
            queue_fixer(state)
    elif role == "fixer":
        if "sources" in request:
            verify_source_rows(task, state, request["sources"])
        if action.get("purpose") == "incident":
            check_incident_result(task, state, action, request)
            return
        record_fix(state, action, request)
        if "report_findings" in request:
            finding_records(task, state, request["report_findings"])
        if outcome == "blocked":
            if state["attempt"] and request.get("attempt_infeasible") is True:
                state["phase"] = "rollback"
                state["attempt"]["rollback_reason"] = worker_evidence
                return
            state["round"]["fixer_identity"] = action["identity"]
            state["phase"] = "fix-interrupted"
            block_for_refactor(state, worker_evidence, needs_user=needs_user)
        else:
            require(outcome in ("no-change", "candidate"), "unexpected Fixer result")
            require(set(state["round"]["dispositions"]) == set(state["round"]["issues"]), "every finding needs disposition")
            if outcome == "candidate":
                state["phase"] = "apply"
                set_proposal(state, request, "proofreader")
            else:
                require(all(item["status"] not in ("fixed", "blocked") for item in state["round"]["dispositions"].values()),
                        "repairs or blocker require candidate or refactor")
                finish_round(state, set())
    elif role == "explorer":
        if "sources" in request:
            verify_source_rows(task, state, request["sources"])
        require(outcome in ("no-change", "candidate", "blocked"), "unexpected Explorer result")
        if outcome == "candidate":
            state["phase"] = "apply"
            set_proposal(state, request, "optimizer")
        elif outcome == "blocked":
            state["phase"] = "explore-interrupted"
            block_for_refactor(state, worker_evidence, needs_user=needs_user)
        else:
            finish_explore(state)
    elif role in ("public_route", "simplification"):
        if "sources" in request:
            verify_source_rows(task, state, request["sources"])
        route_result(task, state, action, request)
    elif role == "refactor":
        if "sources" in request:
            verify_source_rows(task, state, request["sources"])
        require(outcome in ("candidate", "no-change", "blocked"), "unexpected implementation result")
        if outcome == "blocked":
            if state["attempt"]:
                state["phase"] = "rollback"
                state["attempt"]["rollback_reason"] = worker_evidence
            else:
                block_for_refactor(state, worker_evidence, needs_user=needs_user)
        elif outcome == "candidate":
            if state["round"]:
                record_fix(state, action, {**request, "staging": request.get("candidate")})
                incomplete = set(state["round"]["issues"]) - set(state["round"]["dispositions"])
                blocked = any(value["status"] == "blocked" for value in state["round"]["dispositions"].values())
                if incomplete or blocked:
                    resume_fixer(state)
                else:
                    state["phase"] = "apply"
                    set_proposal(state, request, "proofreader")
            else:
                state["phase"] = "apply"
                set_proposal(state, request, "refactor")
        elif state["entry"] == "refactor":
            state["phase"] = "complete"
        else:
            require(not state["attempt"] and not action.get("coordinator_route"),
                    "a route implementation must change the route or report failure")
            return_to_validation(state)
    else:
        raise Rejected("unknown role")


def set_proposal(state, request, updater):
    state["proposal"] = {
        "path": evidence(request.get("candidate")),
        "snapshot_digest": evidence(request.get("candidate_digest")),
        "updater": updater,
    }


def route_result(task, state, action, request):
    if pending_theorem_reviews(state):
        return_to_validation(state)
        return
    verdict = request.get("verdict")
    result = {"verdict": verdict, "evidence": evidence(request.get("evidence")),
              "session": action["identity"]["session"], "snapshot_digest": live_digest(state)}
    if state["phase"] == "compare":
        require(verdict in ("improved", "worse", "tradeoffs"), "a completed comparison needs its actual outcome")
        decision = request.get("decision") if verdict == "tradeoffs" else ("keep" if verdict == "improved" else "rollback")
        require(decision in ("keep", "rollback"), "coordinator must record tradeoff decision")
        reason = evidence(request.get("decision_evidence")) if verdict == "tradeoffs" else result["evidence"]
        if decision == "rollback":
            state["phase"] = "rollback"
            state["attempt"]["rollback_reason"] = reason
        else:
            record(state, "route-resolution", attempt=state["attempt"], comparison=result, decision=decision, reason=reason)
            state["attempt"] = None
            state["phase"] = "dispatch"
        return
    old_report_digest = action.get("report_sha256")
    require(old_report_digest == report_digest(task, state["findings"]), "hard finding documentation changed during route review")
    result["report_sha256"] = old_report_digest
    project_type = state["target"]["project_type"]
    require(verdict in (("pass", "nonpass") if project_type == "public" else ("no-simplification", "simplify")),
            "route verdict incompatible with project type")
    if state["entry"] == "research":
        has_estimate = any(key in request for key in ("plan", "estimated_reduction_percent", "complexity_evidence"))
        if verdict == "simplify" or has_estimate:
            reduction = request.get("estimated_reduction_percent")
            require(type(reduction) in (int, float) and 0 <= reduction <= 100,
                    "provide the estimated overall mathematical complexity reduction as a percentage from 0 to 100")
            rationale = evidence(request.get("complexity_evidence"), field="concrete mathematical complexity evidence")
            if verdict == "simplify":
                require(request.get("feasible") is True, "confirm that the proposed route is feasible")
                require(reduction >= MIN_SIMPLIFICATION_REDUCTION_PERCENT,
                        "the estimated reduction is below the 10% threshold; continue assessing feasible routes")
            result.update(estimated_reduction_percent=reduction, complexity_evidence=rationale)
        if verdict == "simplify":
            result["feasible"] = True
    state["route"] = result
    if verdict in ("pass", "no-simplification"):
        if refresh_statement_expression(state):
            state["phase"] = "dispatch"
        else:
            finish_route(state)
        return
    plan = evidence(request.get("plan"))
    checkpoint = ensure_checkpoint(task, state)
    state["attempt"] = {"checkpoint": checkpoint["commit"], "baseline": checkpoint["baseline"],
                        "plan": plan, "route_review": result}
    record(state, "route-attempt", checkpoint=checkpoint["commit"], plan=plan, route_review=result)
    state["phase"] = "implement"
    role_action(state, "refactor", plan=plan, route_result=result, cutoff=state["target"].get("cutoff"))


def finish_route(state):
    delivery = state["delivery"]
    if state.get("scope"):
        state["phase"] = "approved"
    elif state["entry"] != "guided":
        state["phase"] = "complete"
    elif (delivery and delivery.get("pending_theorem_review")
          and delivery["approval"].get("route_review_result") == state["route"]):
        delivery.pop("pending_theorem_review")
        state["phase"] = "delivery"
        finish_delivery_if_ready(state)
    else:
        state["phase"] = "approved"


def script_files(root, excluded=()):
    files = {}
    for current, dirs, names in os.walk(root):
        # Review evidence may itself contain TeX and PDF, but is not part of
        # the live or staged manuscript tree. Reserve only the top-level path.
        excluded_dirs = RESERVED_DIRS | {REVIEW_EVIDENCE_DIR, "research-note"} if Path(current) == root else RESERVED_DIRS
        dirs[:] = sorted(name for name in dirs if name not in excluded_dirs and not name.startswith("."))
        for name in sorted(names):
            path = Path(current) / name
            relative = str(path.relative_to(root))
            if relative in excluded or path.suffix.lower() not in SCRIPT_SUFFIXES or name.startswith("."):
                continue
            path = confined(root, relative)
            require(path.is_file(), f"script resource must be a file: {relative}")
            files[relative] = file_digest(path)
    require("main.tex" in files, f"main.tex missing in {root}")
    return files


def git(project, *args, okay=False):
    result = subprocess.run(["git", "-C", str(project), *args], capture_output=True, check=False)
    if result.returncode and not okay:
        raise Rejected("Git checkpoint failed: " + result.stderr.decode(errors="replace").strip())
    return result


def repository(task):
    project = task.parent.parent
    if git(project, "rev-parse", "--is-inside-work-tree", okay=True).returncode:
        git(project, "init")
    root = Path(git(project, "rev-parse", "--show-toplevel").stdout.decode().strip()).resolve()
    branch = git(project, "symbolic-ref", "--quiet", "--short", "HEAD", okay=True)
    require(not branch.returncode, "select a project work branch before recording checkpoints")
    return root, branch.stdout.decode().strip()


def ensure_checkpoint(task, state):
    files = live_files(task, state["target"])
    baseline = {key: copy.deepcopy(state[key]) for key in
                ("snapshot", "universe", "safe", "source_results", "explored_digest", "route", "findings")}
    baseline["external_theorem_results"] = copy.deepcopy(state.get("external_theorem_results", {}))
    if state["entry"] == "research":
        baseline["accepted_gates"] = copy.deepcopy(state.get("accepted_gates", {}))
    baseline["statement_expression_policy"] = state.get("statement_expression_policy", 0)
    if state["entry"] == "research":
        for name, sha in files.items():
            blob = confined(task, f"checkpoints/blobs/{sha}")
            if not blob.exists():
                data = confined(task, name).read_bytes()
                require(hashlib.sha256(data).hexdigest() == sha, "file changed while checkpointing")
                atomic_write(blob, data)
            require(file_digest(blob) == sha, "checkpoint blob is damaged")
        identity = hashlib.sha256(json_bytes({"files": files, "baseline": baseline})).hexdigest()
        same = next((row for row in reversed(state["checkpoints"]) if row["commit"] == identity), None)
        if same:
            return same
        checkpoint = {"commit": identity, "branch": None, "files": files, "baseline": baseline,
                      "history_offset": len(state["history"])}
        state["checkpoints"].append(checkpoint)
        record(state, "checkpoint", commit=identity, branch=None)
        return checkpoint
    root, branch = repository(task)
    same = next((entry for entry in reversed(state["checkpoints"]) if entry["files"] == files and entry["branch"] == branch
                 and entry["baseline"] == baseline
                 and not git(root, "cat-file", "-e", entry["commit"] + "^{commit}", okay=True).returncode), None)
    if same:
        return same
    pathspec = [str((task / path).relative_to(root)) for path in files]
    git(root, "--literal-pathspecs", "add", "--force", "--", *pathspec)
    different = git(root, "--literal-pathspecs", "diff", "--cached", "--quiet", "--", *pathspec, okay=True)
    if different.returncode == 1:
        git(root, "--literal-pathspecs", "-c", "user.name=Proof2Game checkpoint",
            "-c", "user.email=checkpoint@proof2game.invalid", "commit", "--only", "-m",
            f"Proof2Game checkpoint {task.name} {live_digest(state)[:12]}", "--", *pathspec)
    else:
        require(different.returncode == 0, different.stderr.decode(errors="replace"))
    commit = git(root, "rev-parse", "HEAD").stdout.decode().strip()
    checkpoint = {"commit": commit, "branch": branch, "files": files, "baseline": baseline,
                  "history_offset": len(state["history"])}
    state["checkpoints"].append(checkpoint)
    record(state, "checkpoint", commit=commit, branch=branch)
    return checkpoint


def compile_script(source, *, target_ids=None):
    return {"navigation_numbers": manuscript.verify_numbering(source / "main.tex", target_ids=target_ids)}


def live_files(task, target):
    files = script_files(task, (target["original_path"],))
    if target["project_type"] == "public" and (report := file_digest(confined(task, "report.md"))) is not None:
        files["report.md"] = report
    return files


def semantic_change(before, after, request):
    old = components(before)
    new = components(after)
    assessments = request.get("changes", {})
    require(isinstance(assessments, dict) and set(assessments) <= old.keys() & new.keys(),
            "classification must name stable components that still exist")
    substantive = set(old.keys() ^ new.keys())
    transitions = set()
    for cid in old.keys() & new.keys():
        prev, current = old[cid], new[cid]
        fields = ("type", "digest", "renderer_digest", "paired", "deps", "ambient")
        changed = any(prev.get(field) != current.get(field) for field in fields)
        transition = current["type"] == "statement" and prev.get("transition_digest") != current.get("transition_digest")
        supplied = assessments.get(cid, {})
        if changed or "meaning" in supplied:
            require(supplied.get("meaning") in ("equivalent", "substantive"), f"need semantic judgment for {cid}")
            evidence(supplied.get("meaning_evidence"))
            if supplied["meaning"] == "substantive" or prev["type"] != current["type"]:
                substantive.add(cid)
        if transition or "transition" in supplied:
            require(supplied.get("transition") in ("equivalent", "substantive"), f"need transition judgment for {cid}")
            evidence(supplied.get("transition_evidence"))
            if supplied["transition"] == "substantive":
                transitions.add(cid)
    invalidated = substantive | transitions
    for cid in old.keys() & new.keys():
        prev, current = old[cid], new[cid]
        used = set(prev["deps"] + current["deps"] + prev["ambient"] + current["ambient"])
        if current["type"] == "proof":
            used.update((prev.get("paired"), current.get("paired")))
        if used & substantive or prev["ambient"] != current["ambient"] or prev.get("paired") != current.get("paired"):
            invalidated.add(cid)
    target_scope = set(before["targets"]) | set(after["targets"])
    declared = set(request.get("target_meaning_changes", []))
    evidence(request.get("target_meaning_evidence"))
    mandatory = (set(before["targets"]) ^ set(after["targets"])) | (substantive & target_scope)
    require(mandatory <= declared <= target_scope, "declare all changes to target theorem meaning or membership")
    return invalidated, declared


def apply_candidate(task, state, request):
    require(state["phase"] == "apply", "no accepted worker proposal")
    proposal = state["proposal"]
    staging = confined(task, proposal["path"])
    require(staging.is_relative_to(task / "staging") and staging.is_dir(), "candidate must be isolated under staging/")
    files = script_files(staging)
    require(state["target"]["original_path"] not in files, "a candidate cannot edit the original")
    candidate = parse_script(staging / "main.tex", state)[0]
    require(proposal["snapshot_digest"] == candidate["snapshot_digest"], "candidate differs from the accepted proposal")
    invalidated, modified_targets = semantic_change(state["snapshot"], candidate, request)
    if modified_targets:
        approval = state.get("decision") or {}
        require(approval.get("confirmation"), "target meaning requires user refactor confirmation")
        require(approval.get("candidate_digest") == candidate["snapshot_digest"]
                and set(approval.get("targets", [])) == modified_targets,
                "user refactor confirmation must bind this candidate and exact target changes")
    ensure_checkpoint(task, state)
    build = compile_script(staging, target_ids=selected_targets(state))
    require(script_files(staging) == files, "candidate changed during compilation")
    writes = {}
    for name in files:
        content = confined(staging, name).read_bytes()
        require(hashlib.sha256(content).hexdigest() == files[name], f"candidate resource changed: {name}")
        writes[name] = content
    state["snapshot"] = candidate
    state["compiled_digest"] = candidate["snapshot_digest"]
    current = set(components(candidate))
    state["universe"] = ordered(state, set(state["universe"]) & current)
    state["safe"] = ordered(state, set(state["safe"]) & current)
    state["route"] = None
    state["proposal"] = None
    updater = proposal["updater"]
    record(state, "apply", updater=updater, proposal=proposal, judgment=request, build=build)
    if updater == "proofreader":
        require(all(item["status"] != "blocked" for item in state["round"]["dispositions"].values()),
                "resolve the interrupted round's blocker before applying")
        finish_round(state, invalidated)
    else:
        state["safe"] = ordered(state, set(state["safe"]) - invalidated)
        retain_safe_evidence(state)
        if updater == "optimizer":
            finish_explore(state)
        elif state["entry"] == "refactor":
            state["phase"] = "complete"
        else:
            return_to_validation(state)
    state["decision"] = None
    return writes


def return_to_validation(state):
    if state.get("verification"):
        archive_verification(state, "revalidation")
    state["phase"] = "dispatch"
    state["route"] = None
    state["pause"] = None


def resume_fixer(state):
    state["phase"] = "fix"
    current = state["round"]
    role_action(state, "fixer", round=current["id"], issues=current["issues"], order=current["batch"],
                dispositions=current["dispositions"], staging=current["staging"], verify_previous_repairs=True,
                cutoff=state["target"].get("cutoff"), identity=current["fixer_identity"])


def checkpoint_contents(task, checkpoint, name):
    expected = checkpoint["files"][name]
    require(re.fullmatch(r"[0-9a-f]{64}", expected), "invalid checkpoint resource hash")
    portable = confined(task, f"checkpoints/blobs/{expected}")
    if portable.is_file():
        payload = portable.read_bytes()
    else:
        require(checkpoint.get("branch") is not None, "portable checkpoint blob is missing")
        root, branch = repository(task)
        require(checkpoint["branch"] == branch, "rollback requires the recorded project work branch")
        relative = str(confined(task, name).relative_to(root))
        payload = git(root, "show", f"{checkpoint['commit']}:{relative}").stdout
    require(expected == hashlib.sha256(payload).hexdigest(), f"checkpoint resource mismatch: {name}")
    return payload


def rollback(task, state, request):
    require(state["phase"] == "rollback" and state["attempt"], "no failed route attempt pending")
    attempt = state["attempt"]
    checkpoint = next(entry for entry in reversed(state["checkpoints"]) if entry["commit"] == attempt["checkpoint"]
                      and entry["baseline"] == attempt["baseline"])
    writes = {name: checkpoint_contents(task, checkpoint, name) for name in checkpoint["files"]}
    for name in live_files(task, state["target"]).keys() - writes.keys():
        writes[name] = None
    record(state, "route-resolution", attempt=attempt, decision="rollback",
           reason=attempt["rollback_reason"], evidence=evidence(request.get("evidence")), discarded_round=state["round"])
    state.update(copy.deepcopy(checkpoint["baseline"]))
    state["external_theorem_results"] = copy.deepcopy(checkpoint["baseline"].get("external_theorem_results", {}))
    reopened = set()
    for item in state["history"][checkpoint.get("history_offset", 0):]:
        if item["kind"] == "external-theorem-defect-confirmed":
            reopened.update(theorem_consumers(state, item["finding"]))
    state["safe"] = ordered(state, set(state["safe"]) - reopened)
    retain_safe_evidence(state)
    state["statement_expression_policy"] = checkpoint["baseline"].get("statement_expression_policy", 0)
    state["attempt"] = None
    state["round"] = None
    state["loop_active"] = False
    state["actions"] = {}
    return_to_validation(state)
    return writes


def coordinator_refactor(state, request):
    require(state["entry"] == "research" and request.get("coordinator_session") == state["coordinator"]["session"],
            "only the bound research coordinator can authorize this route")
    require(request.keys() <= {"op", "expected_revision", "coordinator_session", "snapshot_digest",
                               "route_id", "plan", "evidence", "target_meaning_evidence"},
            "coordinator routes cannot carry user decisions, scope changes or candidate approvals")
    snapshot = live_digest(state)
    require(request.get("snapshot_digest") == snapshot, "the route must bind the current proof snapshot")
    require(not state["actions"] and not state["withdrawal"] and not state["attempt"] and not state.get("proposal"),
            "settle outstanding work, including source waits and rollback, before choosing a route")
    require(not (state["decision"] or {}).get("targets"), "resolve the pending target meaning decision first")
    require(state.get("scope") and set(selected_targets(state)) == set(state["snapshot"]["targets"]),
            "confirm the current targets before choosing a route")
    round_state = state["round"]
    if round_state is not None:
        require(round_state["batch"] and "fixer_identity" in round_state
                and all(review["verdict"] is not None for review in round_state["reviews"].values()),
                "complete the independent audits and batching before refactoring their repairs")

    pause_record = state["pause"]
    if state["phase"] == "refactor-needed":
        blocker = next((event for event in reversed(state["history"]) if event["kind"] == "refactor-needed"
                        and event["snapshot_digest"] == snapshot), None)
        require(blocker is not None, "an evidenced mathematical blocker is required")
        reason = blocker["evidence"]
    else:
        require(state["phase"] == "paused" and pause_record["kind"] == "mathematical-blocker",
                "an evidenced mathematical blocker is required; honor user and capability pauses")
        # Schema 1 research ledgers recorded these interruptions as pauses.
        previous = pause_record["resume"]
        require((previous == "fix-interrupted" and round_state is not None)
                or previous in ("explore-interrupted", "implement")
                or (previous == "dispatch" and state["snapshot"]["open_obligations"] and round_state is None),
                "this interruption needs its own recovery or user decision")
        reason = pause_record["reason"]

    route_id = evidence(request.get("route_id"), field="stable route ID").strip().casefold()
    plan = evidence(request.get("plan"), field="route plan")
    justification = evidence(request.get("evidence"), field="evidence that this route is viable")
    unchanged = evidence(request.get("target_meaning_evidence"), field="evidence that target meaning is unchanged")
    prior = [
        {"route_id": action.get("coordinator_route"), "plan": action["plan"], "evidence": entry["result"]["evidence"]}
        for entry in state["history"]
        if entry["kind"] == "worker-result" and (action := entry["action"])["role"] == "refactor"
        and action["snapshot_digest"] == snapshot and entry["result"]["verdict"] == "blocked"
    ]
    attempted_plans = [item["plan"] for item in prior]
    for entry in state["history"]:
        if entry["kind"] == "coordinator-refactor" and entry["snapshot_digest"] == snapshot:
            require(route_id != entry["route_id"], "this route was already attempted on the current snapshot")
            attempted_plans.append(entry["plan"])
    require(plan.casefold().split() not in [old.casefold().split() for old in attempted_plans],
            "this route was already attempted on the current snapshot")
    record(state, "coordinator-refactor", route_id=route_id, plan=plan, evidence=justification,
           target_meaning_evidence=unchanged, snapshot_digest=snapshot, blocker=reason, recovered_pause=pause_record,
           round=round_state["id"] if round_state else None, coordinator_session=request["coordinator_session"])
    state.update(phase="implement", pause=None, decision=None)
    role_action(state, "refactor", plan=plan, coordinator_route=route_id, blocker=reason,
                prior_blocked_routes=prior, round_state=round_state, cutoff=state["target"].get("cutoff"))


def refactor_decision(task, state, request):
    require(state["phase"] == "paused", "record a concrete refactor pause before a decision")
    kind = request.get("decision")
    require(kind in ("implement", "resume", "no-action", "withdraw-last", "maintain-withdrawal"),
            "unknown refactor decision")
    confirmation = evidence(request.get("confirmation"))
    record(state, "user-decision", decision=request, pause=state["pause"])
    if kind == "no-action":
        state["pause"]["kind"] = "no-action"
        state["pause"]["confirmation"] = confirmation
        return
    if state["pause"]["kind"] == "no-action":
        require(request.get("replace_no_action") is True, "user must explicitly replace the agreed no-action pause")
    if kind == "withdraw-last":
        targets = request.get("targets")
        require(isinstance(targets, list) and targets and set(targets) == set(state["snapshot"]["targets"]),
                "withdraw-last requires explicit approval covering every remaining target")
        withdrawal = {"targets": targets, "evidence": evidence(request.get("evidence")), "user_confirmation": confirmation}
        if state["target"]["project_type"] == "public":
            withdrawal["counterexample"] = evidence(request.get("counterexample"))
            finding_records(task, state, request["report_findings"])
            require(state["findings"], "a withdrawal report needs verified findings")
        state["withdrawal"] = withdrawal
        supersede(state, "the user withdrew the last target")
        state["actions"] = {}
        state["round"] = None
        state["pause"] = None
        state["phase"] = "withdrawn"
        return
    if kind == "maintain-withdrawal":
        require(state["withdrawal"] and state["pause"]["kind"] == "withdrawal-evidence", "no pending withdrawal decision")
        state["withdrawal"]["maintained"] = confirmation
        state["pause"] = None
        state["phase"] = "complete"
        return
    previous = state["pause"]["resume"]
    pause_kind = state["pause"]["kind"]
    state["pause"] = None
    if state["withdrawal"]:
        record(state, "withdrawal-reopened", withdrawal=state["withdrawal"])
        state["withdrawal"] = None
    if kind == "implement":
        require(not state["round"] or state["round"]["batch"], "finish the independent reviews before merging a refactor into their repairs")
        if state["round"] and "fixer_identity" not in state["round"]:
            action = next((item for item in state["actions"].values() if item["role"] == "fixer"), None)
            require(action is not None, "no active Fixer for this round")
            state["round"]["fixer_identity"] = action["identity"]
        state["decision"] = {"confirmation": confirmation, "plan": evidence(request.get("plan")),
                             "targets": request.get("targets", []), "candidate_digest": request.get("candidate_digest")}
        state["actions"] = {}
        state["phase"] = "implement"
        role_action(state, "refactor", plan=state["decision"]["plan"], cutoff=state["target"].get("cutoff"),
                    round_state=state["round"])
    elif previous == "refactor-needed":
        state["phase"] = previous
    elif state["round"] and not state["actions"] and state["round"]["batch"]:
        resume_fixer(state)
    elif state["actions"] or (previous in ("dispatch", "apply", "rollback", "approved", "delivery", "withdrawn")
                             and pause_kind in ("user", "capability", "refactor", "no-action")):
        state["phase"] = previous
    else:
        return_to_validation(state)


def paper_input_certificate(approval):
    certificate = {key: approval[key] for key in (
        "schema", "snapshot_digest", "components", "project_type", "cutoff",
        "math_review", "proof_obligations", "route_review",
    )} | {"purpose": "paper-input"}
    if "targets" in approval:
        certificate["targets"] = approval["targets"]
    return certificate


def retain_paper_input(task, delivery):
    """Keep the verified writing input usable after a game approval is revoked."""
    snapshot = delivery["snapshot_digest"]
    approval = paper_input_certificate(delivery["approval"])
    scope = ("-" + hashlib.sha256(json_bytes(approval["targets"])).hexdigest()[:16]
             if "targets" in approval else "")
    path = confined(task, f"deliveries/paper-inputs/{snapshot}{scope}/approval.json")
    if not path.parent.exists():
        main = confined(task, delivery["approval_path"]).with_name("main.tex")
        path.parent.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".paper-input-", dir=path.parent.parent) as scratch:
            staged = Path(scratch) / "snapshot"
            manuscript.materialize_snapshot(main, staged)
            atomic_write(staged / "approval.json", json_bytes(approval))
            os.rename(staged, path.parent)
    require(read_json(path) == approval and manuscript.parse(path.with_name("main.tex"))[0]["snapshot_digest"] == snapshot,
            "retained paper input differs from the verified writing snapshot")
    return {"approval_path": str(path.relative_to(task)), "snapshot_digest": snapshot, "approval": approval}


def verify_approval(task, state):
    require(state["route"] and state["route"]["snapshot_digest"] == live_digest(state)
            and state["route"]["verdict"] in ("pass", "no-simplification"), "same-version route pass required")
    require(state["explored_digest"] == live_digest(state)
            and set(state["snapshot"]["cone"]) <= set(state["safe"])
            and not state["snapshot"]["open_obligations"], "dependency review and proof closure required")
    require(not pending_theorem_reviews(state), "supplemental external theorem review is still pending")
    report = report_digest(task, state["findings"])
    require(state["route"]["report_sha256"] == report, "hard finding documentation changed after route review")
    (task / "staging").mkdir(exist_ok=True)
    build = Path(tempfile.mkdtemp(prefix=".snapshot-", dir=task / "staging"))
    main = manuscript.materialize_snapshot(task / "main.tex", build, target_ids=selected_targets(state))
    filtered = manuscript.parse(main)[0]
    require([row["id"] for row in filtered["components"]] == state["snapshot"]["cone"],
            "materialized snapshot differs from the verified dependency union")
    check_bound_sources(task, state)
    build_result = compile_script(build)
    require(parse_script(task / "main.tex", state)[0]["snapshot_digest"] == live_digest(state)
            and root_target(task) == state["target"]
            and report_digest(task, state["findings"]) == report, "working proof or source inputs changed during delivery preparation")
    digest = filtered["snapshot_digest"]
    receipt_dir = f"verified/{digest}-r{state['revision'] + 1}" if state.get("scope") else digest
    install = confined(task, f"deliveries/{receipt_dir}")
    install.parent.mkdir(parents=True, exist_ok=True)
    if install.exists():
        existing = manuscript.parse(install / "main.tex")[0]
        require(existing["snapshot_digest"] == digest, "a stored delivery snapshot has changed")
    else:
        os.replace(build, install)
    approval = {
        "schema": 1, "snapshot_digest": digest, "components": filtered["cone"],
        "project_type": state["target"]["project_type"], "cutoff": state["target"].get("cutoff"),
        "math_review": "pass", "proof_obligations": "closed", "route_review": "pass",
        "working_snapshot_digest": live_digest(state), "route_review_result": state["route"],
        "report_findings": state["findings"], "report_sha256": report,
        "original_sha256": state["target"]["sha256"], "build": build_result,
    }
    public = state["target"]["project_type"] == "public"
    if public:
        approval["referee_comparison"] = True
    if state.get("scope"):
        approval["targets"] = state["snapshot"]["targets"]
    atomic_write(install / "approval.json", json_bytes(approval))
    receipt = {"snapshot_digest": digest, "approval_path": str((install / "approval.json").relative_to(task)),
               "approval": approval}
    if state.get("scope"):
        state["verification"] = {"outcome": "verified", **receipt}
        state["phase"] = "complete"
        record(state, "verification-ended", outcome="verified", snapshot_digest=digest,
               working_snapshot_digest=live_digest(state), targets=state["snapshot"]["targets"],
               approval_path=receipt["approval_path"])
        return
    kinds = ["game"]
    if public:
        kinds.append("referee")
    elif not state.get("independent_paper"):
        kinds.append("paper")
    delivery = {**receipt, "products": {kind: {"status": "pending"} for kind in kinds}}
    if "paper" in kinds:
        delivery["paper_approval_path"] = retain_paper_input(task, delivery)["approval_path"]
        state["models"]["paper_writer"] = default_models()["paper_writer"]
    state["delivery"] = delivery
    state["phase"] = "delivery"
    record(state, "approved", route=state["route"], digest=digest, kinds=kinds)


def withdrawal_delivery(task, state):
    if state["target"]["project_type"] != "public" or (
            not state.get("scope") and state["entry"] != "guided"):
        state["phase"] = "delivery" if state.get("independent_paper") else "complete"
        finish_delivery_if_ready(state)
        return
    approval = {
        "schema": 1, "kind": "referee", "project_type": "public", "reason": "last-target-withdrawn",
        "snapshot_digest": None, "cutoff": state["target"]["cutoff"], "withdrawal": state["withdrawal"],
        "report_findings": state["findings"], "report_sha256": report_digest(task, state["findings"]),
        "original_sha256": state["target"]["sha256"],
    }
    path = (f"deliveries/withdrawals/r{state['revision'] + 1}/approval.json" if state.get("scope")
            else "deliveries/withdrawal-approval.json")
    atomic_write(confined(task, path), json_bytes(approval))
    state["delivery"] = {"snapshot_digest": None, "approval_path": path, "approval": approval,
                         "products": {"referee": {"status": "pending"}}}
    state["phase"] = "delivery"


def finish_withdrawal(task, state):
    if state.get("scope"):
        state["verification"] = {"outcome": "withdrawn", "withdrawal": state["withdrawal"],
                                 "working_snapshot_digest": live_digest(state)}
        state["phase"] = "complete"
        record(state, "verification-ended", outcome="withdrawn", withdrawal=state["withdrawal"],
               working_snapshot_digest=live_digest(state))
    else:
        withdrawal_delivery(task, state)


def open_requested_deliveries(task, state):
    verification = state.get("verification")
    if not verification:
        return
    requested = state["delivery_requests"]
    if verification["outcome"] == "withdrawn":
        kinds = {"referee"} if "withdrawal-referee" in requested else set()
    else:
        kinds = requested.keys() - {"withdrawal-referee"}
    delivery = state["delivery"]
    kinds -= (delivery["products"].keys() if delivery else set())
    if state.get("independent_paper"):
        kinds -= {"paper"}
    if not kinds:
        return
    require(state["goal"] is None or state["goal_complete"],
            "close the verification Goal before starting the requested deliveries")
    if verification["outcome"] == "withdrawn":
        withdrawal_delivery(task, state)
        return
    receipt = {key: verification[key] for key in ("snapshot_digest", "approval_path", "approval")}
    require(read_json(confined(task, receipt["approval_path"])) == receipt["approval"],
            "the verified script approval changed before delivery")
    if delivery is None:
        delivery = state["delivery"] = {**receipt, "products": {}}
    delivery["products"].update({kind: {"status": "pending"} for kind in sorted(kinds)})
    if "paper" in kinds:
        delivery["paper_approval_path"] = retain_paper_input(task, delivery)["approval_path"]
    state["phase"] = "delivery"
    record(state, "deliveries-started", requested={kind: requested[kind] for kind in sorted(kinds)},
           snapshot_digest=delivery["snapshot_digest"])


def verify_game_artifact(artifact, approval_path, approval):
    from game_developer import site_digest, site_inventory, browser_assets
    from reference_ocr import check_markdown, clip_metadata, export_pages, metadata

    require(artifact.is_dir(), "game must be the checked website directory")
    inventory = site_inventory(artifact)
    require((artifact / "proof2game.json").is_file(), "game website is missing launch files")
    manifest = read_json(artifact / "proof2game.json")
    if manifest.get("launch_mode") == "browser":
        runtime = browser_assets(manifest.get("connector"))
        assets = set(runtime) | {"proof2game.json"}
        require(all((artifact / name).is_file() and (artifact / name).read_bytes() == payload
                    for name, payload in runtime.items()), "browser runtime is missing or changed")
    else:
        # Retain verification of existing local-runtime deliveries and recovery checkpoints.
        assets = {".nojekyll", "index.html", "launch.css", "launch.js", "proof2game.json"}
    require(assets | {"game.json"} <= inventory.keys(), "game website is missing launch files")
    package = read_json(artifact / "game.json")
    require(manifest.get("schema") == 1 and package.get("distribution") == "pages"
            and manifest.get("game_id") == package.get("id") and manifest.get("launch_mode") in ("local", "browser"),
            "game website schema or distribution is invalid")
    require(package.get("approval_snapshot_digest") == approval["snapshot_digest"]
            and package.get("project_type") == approval["project_type"] and package.get("cutoff") == approval["cutoff"],
            "game website does not bind the active approved snapshot")
    require([level["id"] for level in package["levels"]] == approval["components"]
            and package["chinese"]["levels"].keys() == set(approval["components"]),
            "game must include the approved English and Chinese levels in scope")
    require(not package["reference_files"], "game website must not embed reference PDFs")
    require(manifest.get("paper") == package.get("paper")
            and (approval["project_type"] != "public" or bool(package.get("paper"))),
            "game website must bind the launch page's paper attribution")
    data = {name: entry for name, entry in inventory.items() if name not in assets}
    transcripts = package.get("reference_texts", {})
    transcript_scope = package.get("reference_transcription")
    require(transcript_scope in (None, "cited-fragments"), "unknown reference transcription format")
    refs = {ref["key"]: ref for ref in package.get("references", [])}
    plans = package.get("reference_page_plans")
    expected = {}
    if manifest["launch_mode"] == "browser":
        if plans is None:
            expected = dict.fromkeys(refs)
        else:
            require(isinstance(plans, dict) and plans.keys() == refs.keys(),
                    "the game must record a page plan for every reference")
            for key, ref in refs.items():
                cited = sorted({page for loc in ref["locations"] for page in loc["physical_pages"]})
                try:
                    context, link_only, selected = export_pages(ref["pages"], cited, plans[key])
                except ValueError as exc:
                    raise Rejected(f"invalid reference page plan for {key}: {exc}") from exc
                require(plans[key] == {"context_pages": context, "link_only_pages": link_only},
                        f"invalid reference page plan for {key}")
                if selected:
                    expected[key] = selected
    require(isinstance(transcripts, dict) and transcripts.keys() == expected.keys(),
            "game must bundle exactly the transcriptions selected for distribution")
    transcript_paths = set()
    for key, entry in transcripts.items():
        require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}", key) and ".." not in key,
                f"invalid citation key: {key}")
        name = f"references/{key}.md"
        require(isinstance(entry, dict) and entry.get("file") == name and name in data,
                f"missing reference transcription: {key}")
        original = entry.get("pdf_sha256", "")
        pages = refs[key]["pages"]
        payload = (artifact / name).read_bytes()
        if transcript_scope == "cited-fragments":
            record = clip_metadata(payload, pages, original, expected[key], entry.get("selection"),
                                   entry.get("model"), entry.get("reasoning_effort"))
        else:
            record = metadata(payload, pages, original, expected[key])
            check_markdown(payload, pages, expected[key])
        require(isinstance(original, str) and re.fullmatch(r"[a-f0-9]{64}", original)
                and entry == dict(record, file=name),
                f"unverified reference transcription: {key}")
        transcript_paths.add(name)
    require(manifest.get("files") == data and
            data.keys() == ({"game.json", "reading-sentences.json"} if manifest["launch_mode"] == "browser"
                            else {"game.json"}) | package["snapshot_files"].keys() | transcript_paths,
            "game website contains missing, changed or unexpected files")
    for name, expected in package["snapshot_files"].items():
        path = Path(name)
        require(name.startswith(("snapshot/", "translation/zh/")) and path.suffix.lower() not in (".pdf", ".md")
                and data[name]["sha256"] == expected, f"invalid game website resource: {name}")
    main = approval_path.with_name("main.tex")
    snapshot = manuscript.parse(main)[0]
    for relative in ["main.tex", *snapshot["resources"], *(row["path"] for row in snapshot["components"])]:
        expected = file_digest(confined(main.parent, relative))
        require(expected == package["snapshot_files"].get("snapshot/" + relative),
                f"game script resource differs from its approval: {relative}")
    return site_digest(inventory)


def checked_artifact_digest(kind, artifact):
    if kind == "game" and artifact.is_dir():
        from game_developer import site_digest, site_inventory

        # The artifact's byte inventory was verified when the checked receipt
        # was made. A release update can change the current browser runtime.
        return site_digest(site_inventory(artifact))
    return file_digest(artifact)


def verify_writer_artifact(kind, artifact, approval_path, delivery, task):
    import writer

    main = approval_path.with_name("main.tex") if delivery["snapshot_digest"] else None
    withdrawal = approval_path if main is None else None
    target = task / "target.json" if kind == "referee" else None
    receipt = writer.verify_delivery(kind, artifact.parent,
                                     lambda: writer.applicable_inputs(kind, main, target, withdrawal))
    if kind == "referee":
        require(receipt["schema"] in writer.REFEREE_MARKDOWN_SCHEMAS,
                "prepare the Markdown referee report with the current Writer")
    require(receipt.get("artifact", receipt.get("pdf")) == artifact.name,
            "checked artifact differs from the Writer's verified file")


def finish_delivery_if_ready(state):
    deliveries = [entry for key in ("delivery", "independent_paper") if (entry := state.get(key))]
    if state["phase"] == "delivery" and deliveries and all(
            product["status"] == "delivered" for entry in deliveries for product in entry["products"].values()):
        state["phase"] = "complete"


def deliverable(task, state, request):
    status = request.get("status")
    kind = request.get("kind")
    replacement = status == "replacement-delivered" and kind == "referee"
    independent = state.get("independent_paper") if kind == "paper" else None
    paper_can_continue = independent and (state.get("pause") or {}).get("kind") != "user"
    require(state["phase"] == "delivery" or paper_can_continue or (replacement and state["phase"] == "complete"),
            "no active delivery approval")
    delivery = independent or state["delivery"]
    require(delivery is not None, "this product is outside the active delivery")
    if not independent and state["phase"] == "delivery":
        require(not pending_theorem_reviews(state), "advance to the supplemental external theorem review before delivery")
    require("snapshot_digest" in request and request["snapshot_digest"] == delivery["snapshot_digest"],
            "artifact must be bound to the active delivery snapshot")
    approval_path = confined(task, delivery.get("paper_approval_path", delivery["approval_path"])
                             if kind == "paper" else delivery["approval_path"])
    approval = (paper_input_certificate(delivery["approval"])
                if kind == "paper" and "paper_approval_path" in delivery else delivery["approval"])
    require(read_json(approval_path) == approval, "delivery approval changed on disk")
    if approval.get("report_findings"):
        require(approval["report_sha256"] == report_digest(task, state["findings"]),
                "hard finding documentation changed during delivery")
    require(kind in delivery["products"], "this product is outside the active delivery")
    product = delivery["products"][kind]
    if status in ("blocked", "pending"):
        require(product["status"] in ("blocked", "pending"), "a checked artifact cannot go backward without an incident")
        product.update(status=status, evidence=evidence(request.get("evidence")))
    elif status == "checked" or replacement:
        if replacement:
            require(product["status"] == "delivered" and request.get("previous_sha256") == product["sha256"],
                    "identify the currently delivered referee report being replaced")
            require(confined(task, request["artifact"]).parent != confined(task, product["artifact"]).parent,
                    "keep the previous report and build the replacement in a separate bundle")
        else:
            require(product["status"] in ("pending", "blocked"), "product check was already recorded")
        artifact = confined(task, request["artifact"])
        expected = evidence(request.get("sha256"))
        actual = (verify_game_artifact(artifact, approval_path, approval) if kind == "game"
                  else file_digest(artifact))
        require(actual == expected, "artifact bytes differ from its check receipt")
        if kind != "game":
            verify_writer_artifact(kind, artifact, approval_path, delivery, task)
            if replacement:
                message = evidence(request.get("message_receipt"))
                record(state, "referee-replaced", previous=copy.deepcopy(product),
                       snapshot_digest=delivery["snapshot_digest"])
                product["message_receipt"] = message
        product.update(status="delivered" if replacement else status, artifact=request["artifact"], sha256=expected,
                       evidence=evidence(request.get("evidence")))
    elif status == "delivered":
        require(product["status"] == "checked", "check the artifact before delivering it")
        artifact = confined(task, product["artifact"])
        actual = checked_artifact_digest(kind, artifact)
        require(actual == product["sha256"], "checked artifact changed before delivery")
        if kind == "paper":
            verify_writer_artifact(kind, artifact, approval_path, delivery, task)
        product.update(status=status, message_receipt=evidence(request.get("evidence")))
        finish_delivery_if_ready(state)
    else:
        raise Rejected("unknown deliverable status")
    record(state, "deliverable", product=kind, check=copy.deepcopy(product), snapshot_digest=delivery["snapshot_digest"])


def supersede(state, reason):
    if state["delivery"]:
        state["superseded"].append({**state["delivery"], "reason": reason, "status": "invalidated"})
        state["delivery"] = None


def separate_paper_delivery(task, state):
    delivery = state["delivery"]
    if delivery["approval"]["project_type"] == "unpublished" and "paper" in delivery["products"]:
        retained = retain_paper_input(task, delivery)
        retained["products"] = {"paper": delivery["products"].pop("paper")}
        state["independent_paper"] = retained
        delivery.pop("paper_approval_path", None)
        record(state, "paper-delivery-retained", snapshot_digest=retained["snapshot_digest"])


def revoke_delivery(task, state, reason):
    delivery = state["delivery"]
    separate_paper_delivery(task, state)
    approval_path = confined(task, delivery["approval_path"])
    previous = delivery["approval"]
    revoked = {**previous, "math_review": "invalidated", "route_review": "invalidated", "revoked": reason}
    on_disk = read_json(approval_path)
    require(on_disk in (previous, revoked), "delivery approval changed on disk")
    if on_disk == previous:
        atomic_write(approval_path, json_bytes(revoked))
    supersede(state, reason)
    if state.get("verification"):
        archive_verification(state, reason)
    else:
        state["goal_complete"] = None


def archive_verification(state, reason):
    record(state, "earlier-verification", verification=state.get("verification"), goal=state["goal"],
           goal_complete=state.get("goal_complete"), goal_fallback=state.get("goal_fallback"),
           scope=state.get("scope"), reason=reason)
    state.update(verification=None, goal=None, goal_complete=None, goal_fallback=None)


def incident(task, state, request):
    require(state["phase"] in ("delivery", "complete") and state["delivery"], "there is no active delivery to suspend")
    require(request.get("snapshot_digest") == state["delivery"]["snapshot_digest"], "incident applies to an earlier delivery")
    reason = evidence(request.get("evidence"))
    kind = request.get("kind")
    require(kind in ("script", "counterexample", "external-theorem"), "only shared substantial math incidents suspend deliveries")
    require(not state["withdrawal"] or kind == "counterexample",
            "report-only withdrawal requires a counterexample incident")
    cites = set(request.get("components", []))
    require(cites <= set(state["snapshot"]["cone"]), "incident components must lie in the delivery dependency union")
    record(state, "incident", details=request)
    if kind == "external-theorem":
        finding = request.get("theorem_finding")
        allowed = source_theorem_keys([row for cid in state["snapshot"]["cone"] for row in prior_source_rows(state, cid)])
        check_theorem_finding(finding, allowed)
        require(finding["kind"] in THEOREM_DEFECTS, "delivery incidents need a concrete external theorem defect")
        separate_paper_delivery(task, state)
        queue_external_incident(state, request, state["phase"])
        return
    revoke_delivery(task, state, reason)
    state["route"] = None
    state["safe"] = ordered(state, set(state["safe"]) - (cites or set(state["snapshot"]["cone"])))
    retain_safe_evidence(state)
    state["explored_digest"] = None
    if kind == "counterexample":
        state["phase"] = "incident-check"
        role_action(state, "fixer", purpose="incident", incident=request, withdrawal=state["withdrawal"],
                    findings=state["findings"], cutoff=state["target"].get("cutoff"))
    else:
        return_to_validation(state)


def queue_external_incident(state, incident, resume_phase):
    state["phase"] = "incident-check"
    role_action(state, "fixer", purpose="incident", incident=incident, resume_phase=resume_phase,
                cutoff=state["target"].get("cutoff"))


def check_incident_result(task, state, action, request):
    verdict = request.get("verdict")
    require(verdict in ("confirmed", "refuted", "blocked"), "counterexample recheck needs an evidenced outcome")
    if "report_findings" in request:
        finding_records(task, state, request["report_findings"])
    incident = action["incident"]
    if incident["kind"] == "external-theorem":
        if verdict == "blocked":
            queue_external_incident(state, incident, action["resume_phase"])
            pause(state, "mathematical-blocker", request["evidence"])
        elif verdict == "refuted":
            state["phase"] = action["resume_phase"]
            finish_delivery_if_ready(state)
        else:
            finding = incident["theorem_finding"]
            affected = theorem_consumers(state, finding)
            affected.update(affected_components(state, {**request, "status": verdict}))
            require(affected, "identify consumers still relying on the confirmed theorem defect")
            revoke_delivery(task, state, request["evidence"])
            state["safe"] = ordered(state, set(state["safe"]) - affected)
            retain_safe_evidence(state)
            record(state, "external-theorem-defect-confirmed", finding=finding, affected=ordered(state, affected),
                   evidence=incident["evidence"], verification=request["evidence"])
            return_to_validation(state)
    elif verdict == "blocked":
        pause(state, "withdrawal-evidence" if state["withdrawal"] else "mathematical-blocker", request["evidence"])
    elif state["withdrawal"]:
        if verdict == "confirmed":
            require(state["findings"], "a confirmed withdrawal needs a verified report finding")
            state["phase"] = "withdrawn"
        else:
            pause(state, "withdrawal-evidence", request["evidence"])
    else:
        return_to_validation(state)


def defer_theorem_delivery(state):
    state["delivery"]["pending_theorem_review"] = True
    state["phase"] = "dispatch"
    record(state, "delivery-awaiting-external-theorem-review", components=ordered(state, pending_theorem_reviews(state)))


def unapplied_legacy_simplification(state):
    attempt = state.get("attempt")
    phase = (state.get("pause") or {}).get("resume", state["phase"])
    if state["entry"] != "research" or not attempt or phase not in ("implement", "apply"):
        return False
    review = attempt["route_review"]
    return (review["snapshot_digest"] == live_digest(state)
            and state["round"] is None and "estimated_reduction_percent" not in review)


def reopen_legacy_simplification(state):
    if not unapplied_legacy_simplification(state):
        return
    record(state, "route-resolution", attempt=state["attempt"], decision="reassess",
           reason="The unimplemented route requires the current simplification entry assessment.",
           actions=list(state["actions"].values()), proposal=state.get("proposal"))
    state.update(attempt=None, route=None, actions={}, proposal=None)
    if state["phase"] == "paused":
        state["pause"]["resume"] = "dispatch"
    else:
        state["phase"] = "dispatch"


def select_release(state, request):
    selected = evidence(request.get("tool_release"))
    require(selected != state["tool_release"], "the task already uses this release")
    if state["entry"] != "research":
        evidence(request.get("approval"))
    evidence(request.get("compatibility"))
    require(request.get("schema") == state["schema"], "new release must support the exact task state schema")
    reopen_legacy_simplification(state)
    phase = state["phase"]
    supplements = pending_theorem_reviews(state)
    require(phase != "apply" and (state["entry"] == "research" or phase not in ("approved", "delivery") or supplements),
            "settle the staged write or prepared delivery before switching its loaded release")
    if supplements and phase in ("route", "compare", "approved", "delivery"):
        if phase == "delivery":
            defer_theorem_delivery(state)
        else:
            for action in state["actions"].values():
                record(state, "review-approval-deferred", action=action)
            state["actions"] = {}
            state["phase"] = "dispatch"
    if request.get("restart_review"):
        require(phase == "paused" and state["pause"]["resume"] == "review"
                and state["round"] and not state["round"]["staging"],
                "restart_review requires a paused unapplied review round")
        record(state, "review-policy-restart", round=state["round"], actions=list(state["actions"].values()),
               evidence=evidence(request.get("restart_review_evidence")))
        state["round"] = None
        state["actions"] = {}
        state["pause"]["resume"] = "dispatch"
    previous = state["tool_release"]
    state["tool_release"] = selected
    if state["entry"] != "research":
        state["models"]["paper_writer"] = default_models()["paper_writer"]
    for action in list(state["actions"].values()):
        if action["token"] not in state["actions"]:
            continue
        if action["identity"] is None:
            action["tool_release"] = selected
        else:
            replace(state, {"token": action["token"], "snapshot_digest": action["snapshot_digest"],
                            "session": action["identity"]["session"],
                            "evidence": "The approved release changed. Restart this unfinished session under its selected version."})
    record(state, "release-selection", previous=previous, current=selected, approval=request.get("approval"),
           compatibility=request["compatibility"])


def takeover(state, request):
    require(state["phase"] == "paused" and state["entry"] in ("guided", "verify")
            and state.get("coordinator")
            and not state.get("goal_complete"),
            "takeover requires a paused, unfinished task with a coordinator")
    confirmation = evidence(request.get("confirmation"))
    scoped = bool(state.get("scope"))
    goal, fallback = goal_tracking(request, required=scoped)
    previous_goal = state.get("goal")
    if previous_goal is not None:
        if scoped:
            ended = request.get("previous_goal_end")
            require(isinstance(ended, dict) and ended.get("id") == previous_goal["id"],
                    "record the closure of the previous Goal before taking over")
            evidence(ended.get("evidence"), field="previous Goal closure")
            require(not goal or goal["id"] != previous_goal["id"], "the Goal has not changed")
        else:
            require(goal is not None, "takeover of a Goal-bound task requires a real replacement Goal receipt")
            require(goal["id"] != previous_goal["id"], "the Goal has not changed")
    coordinator = request.get("coordinator")
    session = check_identity(coordinator, state["models"]["coordinator"])
    require(session != state["coordinator"]["session"] and session not in state["used_sessions"],
            "takeover requires a new coordinator session")
    record(state, "takeover", previous_goal=state["goal"], previous_coordinator=state["coordinator"],
           previous_goal_end=request.get("previous_goal_end"),
           previous_outcome="transferred" if scoped and previous_goal else None,
           goal=goal, goal_fallback=fallback, coordinator=coordinator, confirmation=confirmation)
    state["goal"] = goal
    state["goal_fallback"] = fallback
    state["coordinator"] = coordinator


def adopt_package(state, request, receipt):
    require(receipt and state.get("package_id") != receipt["package_id"]
            and state["revision"] == receipt["ledger_revision"],
            "adoption requires the untouched imported ledger in a new workspace")
    confirmation = evidence(request.get("confirmation"))
    selected = evidence(request.get("tool_release"))
    coordinator = request.get("coordinator")
    session = check_coordinator(coordinator, state["models"]["coordinator"], "codex-cloud")
    require(session != (state["coordinator"] or {}).get("session"), "use the receiving coordinator session")
    phase = (state.get("pause") or {}).get("resume", state["phase"])
    ended = state.get("verification") or (not state.get("scope") and phase in ("complete", "delivery"))
    goal, fallback = goal_tracking(request, required=state["entry"] not in ("refactor", "research") and not ended)
    require(not ended or (goal is None and fallback is None),
            "a concluded verification needs no replacement Goal")
    require(not goal or goal["id"] != (state.get("goal") or {}).get("id"),
            "the receiving chat needs its own Goal")
    record(state, "package-adopted", package_id=receipt["package_id"], confirmation=confirmation,
           previous_goal=state["goal"], previous_goal_complete=state.get("goal_complete"),
           previous_goal_fallback=state.get("goal_fallback"), previous_coordinator=state["coordinator"],
           previous_sessions=state["used_sessions"],
           previous_release=state["tool_release"], tool_release=selected, goal=goal,
           goal_fallback=fallback, coordinator=coordinator)
    state.update(package_id=receipt["package_id"], host="codex-cloud", coordinator=coordinator,
                 goal=goal, goal_fallback=fallback, goal_complete=None, tool_release=selected, used_sessions={})

    reopen_legacy_simplification(state)
    # No imported session is live in the recipient account. Keep completed
    # receipts, and use the usual replacement rules for unfinished roles.
    pause_record = state.get("pause")
    if pause_record:
        state["phase"] = pause_record["resume"]
    if current := state["round"]:
        if identity := current.pop("fixer_identity", None):
            record(state, "imported-fixer-session", identity=identity, round=current["id"])
            current["fixer_identity"] = None
    for token in list(state["actions"]):
        action = state["actions"].get(token)
        if action and action["identity"]:
            replace(state, {"token": token, "snapshot_digest": action["snapshot_digest"],
                            "session": action["identity"]["session"],
                            "evidence": "Imported cross-account project copy; use a new role session."})
    for action in state["actions"].values():
        action["tool_release"] = selected
    if pause_record and (state["entry"] == "research" or pause_record["kind"] != "user"):
        pause_record["resume"] = state["phase"]
        state["phase"] = "paused"
    elif pause_record:
        state["pause"] = None


def start_entry(task, state, request):
    require(state["phase"] == "complete" or (state["phase"] == "paused"
             and request.get("abandon_evidence")), "finish or explicitly abandon the existing task first")
    models = copy.deepcopy(state["models"])
    models["paper_writer"] = default_models()["paper_writer"]
    fields = entry_fields(state["target"], request, models)
    entry = fields["entry"]
    if previous_goal := state.get("goal"):
        if state.get("scope") and not state.get("goal_complete"):
            ended = request.get("previous_goal_end")
            require(isinstance(ended, dict) and ended.get("id") == previous_goal["id"],
                    "settle the prior verification Goal before starting a new entry")
            state["goal_complete"] = evidence(ended.get("evidence"), field="previous Goal closure")
        require(not fields["goal"] or fields["goal"]["id"] != previous_goal["id"],
                "a new entry cannot reuse the previous closed Goal")
    if state["phase"] == "paused":
        evidence(request["abandon_evidence"])
        record(state, "abandoned", round=state["round"], pause=state["pause"], evidence=request["abandon_evidence"])
    if retained := state.pop("independent_paper", None):
        record(state, "earlier-paper-delivery", delivery=retained)
    if earlier := state.pop("delivery", None):
        record(state, "earlier-delivery", delivery=earlier)
    archive_verification(state, "new entry")
    state.pop("scope", None)
    state.pop("delivery_requests", None)
    state.update(fields, delivery=None)
    rebind_scope(state, parse_script(task / "main.tex", state)[0])
    state["phase"] = "dispatch"
    state["pause"] = None
    state["round"] = None
    state["route"] = None
    state["actions"] = {}
    state["attempt"] = None
    state["loop_active"] = False
    state["decision"] = None
    if state["withdrawal"]:
        require(entry == "refactor", "restore withdrawn targets by a user refactor decision")
    if entry == "refactor":
        pause(state, "manual-refactor", evidence(request.get("reason")))
    else:
        record(state, "scope-confirmed", scope=state["scope"])
        ensure_checkpoint(task, state)


def rebind_scope(state, snapshot, *, keep_round_passes=False):
    previous, current = components(state["snapshot"]), components(snapshot)
    unchanged = {cid for cid in previous.keys() & current.keys()
                 if previous[cid] == current[cid] and cid in snapshot["cone"]}
    safe = set(state["safe"]) & unchanged
    if keep_round_passes and (running := state["round"]):
        accepted = {cid for cid, review in running["reviews"].items()
                    if review["verdict"] == "pass" and cid in unchanged}
        safe |= accepted
        retain_round_passes(state, running, accepted)
    state["snapshot"] = snapshot
    state["universe"] = ordered(state, (set(state["universe"]) & set(snapshot["cone"])) | set(snapshot["main_results"]))
    state["safe"] = ordered(state, safe)
    retain_safe_evidence(state)
    state["explored_digest"] = None


def change_scope(task, state, request):
    require(state["entry"] in ("guided", "verify", "research") and not state.get("verification")
            and state["phase"] in ("dispatch", "review", "batch", "fix", "explore", "route", "approved", "paused",
                                   "refactor-needed"),
            "change the target list at a verification checkpoint")
    require(not state["withdrawal"] and not state["attempt"]
            and not (state["round"] and state["round"]["staging"]),
            "preserve and settle the staged work before changing the target list")
    previous = state.get("scope") or {"legacy_targets": state["snapshot"]["targets"]}
    scope = confirmed_scope(request)
    state["scope"] = scope
    state.setdefault("delivery_requests", {})
    if set(selected_targets(state)) == set(state["snapshot"]["targets"]) and "legacy_targets" not in previous:
        record(state, "scope-confirmed", scope=scope)
        return
    snapshot = parse_script(task / "main.tex", state)[0]
    record(state, "scope-changed", previous=previous, scope=scope, round=state["round"],
           actions=list(state["actions"].values()))
    rebind_scope(state, snapshot, keep_round_passes=True)
    state.update(round=None, actions={}, route=None)
    if state["phase"] == "paused":
        state["pause"]["resume"] = "dispatch"
    else:
        state["phase"] = "dispatch"


def track_goal(state, request):
    require(state.get("scope") and not state["goal"] and not state.get("goal_fallback")
            and ((state["phase"] == "setup" and not state["snapshot"])
                 or (state["phase"] == "dispatch" and not state.get("verification"))),
            "tracking is already bound or this is not a verification start")
    goal, fallback = goal_tracking(request, required=True)
    state.update(goal=goal, goal_fallback=fallback)
    record(state, "verification-tracking", goal=goal, goal_fallback=fallback)


def operation(task, state, request):
    op = request["op"]
    writes = {}
    history_offset = len(state["history"])
    if op == "advance":
        reopen_legacy_simplification(state)
        if state["phase"] == "approved":
            if refresh_statement_expression(state):
                state["phase"] = "dispatch"
            elif pending_theorem_reviews(state):
                state["phase"] = "dispatch"
            else:
                verify_approval(task, state)
        elif state["phase"] == "delivery" and pending_theorem_reviews(state):
            defer_theorem_delivery(state)
        elif state["phase"] == "withdrawn":
            finish_withdrawal(task, state)
        elif state["phase"] == "refactor-needed":
            raise Rejected("record an evidenced coordinator route or a concrete condition that requires pausing")
        elif state["phase"] == "review":
            advance_review(state)
        elif state["phase"] in ("batch", "fix") and any(action["role"] == "reviewer"
                                                        for action in state["actions"].values()):
            reopen_review(state)
            advance_review(state)
        elif state["entry"] == "research" and state["phase"] == "complete":
            require(False, "the research verification has ended")
        elif state.get("scope") and state["phase"] in ("complete", "delivery"):
            open_requested_deliveries(task, state)
        else:
            dispatch(state, task)
    elif op == "bind":
        require(state["phase"] != "paused", "the task is paused")
        bind(state, request)
    elif op == "review-bindings":
        require(state["phase"] != "paused", "the task is paused")
        bindings = request.get("bindings")
        require(isinstance(bindings, list) and bindings, "provide a nonempty list of Reviewer bindings")
        for binding in bindings:
            require(isinstance(binding, dict), "each Reviewer binding must be an object")
            require(get_action(state, binding)["role"] == "reviewer", "only Reviewer actions may be batch bound")
            bind(state, binding)
    elif op == "result":
        require(state["phase"] != "paused", "the task is paused")
        result(task, state, request)
    elif op == "review-results":
        require(state["phase"] != "paused", "the task is paused")
        receipts = request.get("results")
        require(isinstance(receipts, list) and receipts, "provide a nonempty list of Reviewer results")
        tokens = set()
        for receipt in receipts:
            require(isinstance(receipt, dict), "each Reviewer result must be an object")
            action = get_action(state, receipt, bound=True)
            require(action["role"] == "reviewer" and action["token"] not in tokens,
                    "a batch requires distinct current Reviewer actions")
            tokens.add(action["token"])
        for receipt in receipts:
            result(task, state, {**receipt, "op": "result", "expected_revision": state["revision"]})
    elif op == "source-resolve":
        resolve_source(task, state, request)
    elif op == "replace":
        require(state["phase"] != "paused", "the task is paused")
        replace(state, request)
    elif op == "fixer-progress":
        action = get_action(state, request, bound=True)
        require(state["phase"] == "fix" and action["role"] == "fixer", "no active Fixer")
        require(not action["waiting"], "resolve the source wait first")
        record_fix(state, action, request)
    elif op == "apply-candidate":
        writes = apply_candidate(task, state, request)
    elif op == "pause":
        require(state["phase"] not in ("paused", "complete"), "task cannot be paused in this phase")
        kind = request.get("kind")
        require(kind in ("user", "capability", "refactor"), "unknown pause kind")
        pause(state, kind, evidence(request.get("evidence")))
    elif op == "coordinator-refactor":
        coordinator_refactor(state, request)
    elif op == "refactor-decision":
        refactor_decision(task, state, request)
    elif op == "checkpoint":
        ensure_checkpoint(task, state)
    elif op == "rollback":
        writes = rollback(task, state, request)
    elif op == "deliverable":
        deliverable(task, state, request)
    elif op == "incident":
        incident(task, state, request)
    elif op == "start":
        start_entry(task, state, request)
    elif op == "set-scope":
        change_scope(task, state, request)
    elif op == "track-goal":
        track_goal(state, request)
    elif op == "request-delivery":
        require(state.get("scope"), "delivery requests need a confirmed verification run")
        requests = delivery_requests(state["target"], request)
        require(requests, "record at least one requested product")
        if state.get("withdrawal"):
            require(requests.keys() == {"withdrawal-referee"}, "only a requested public withdrawal report is available")
        state["delivery_requests"].update(requests)
        record(state, "deliveries-requested", requests=requests)
    elif op == "takeover":
        takeover(state, request)
    elif op == "select-release":
        select_release(state, request)
    elif op == "goal-complete":
        require(state["phase"] == "complete" and state["goal"]
                and (not state.get("scope") or state.get("verification"))
                and request.get("goal_id") == state["goal"]["id"], "the active Goal is not ready")
        receipt = evidence(request.get("evidence"))
        require(not state.get("goal_complete") or state["goal_complete"] == receipt,
                "retain the original Goal closure receipt")
        if not state.get("goal_complete"):
            state["goal_complete"] = receipt
            record(state, "goal-completed", goal_id=request["goal_id"], evidence=receipt,
                   outcome=(state.get("verification") or {}).get("outcome"))
    else:
        raise Rejected(f"unknown operation: {op}")
    if delivery := state.get("delivery"):
        working_digest = delivery["approval"].get("working_snapshot_digest")
        confirmed = next((event for event in state["history"][history_offset:]
                          if event["kind"] == "external-theorem-defect-confirmed"
                          and event.get("snapshot_digest") == working_digest), None)
        if confirmed:
            revoke_delivery(task, state, confirmed["verification"])
        elif delivery.get("pending_theorem_review") and (state["route"] is None or state["phase"] == "approved"):
            revoke_delivery(task, state, "The earlier delivery needs a new approval after supplemental theorem review.")
    return writes


def journal_writes(task, old, state, before, writes):
    import base64

    for name in writes:
        require(file_digest(confined(task, name)) == before.get(name), f"concurrent change in {name}; keep the original candidate")
    require(parse_script(task / "main.tex", old)[0]["snapshot_digest"] == live_digest(old),
            "live script changed during candidate compilation or rollback preparation")
    journal = {
        "expected_revision": old["revision"],
        "state": state,
        "changes": {name: {"before": before.get(name),
                           "data": base64.b64encode(content).decode() if content is not None else None}
                    for name, content in writes.items()},
    }
    atomic_write(task / JOURNAL_FILE, json_bytes(journal))
    replay_journal(task)


def clear_journal(task):
    archive = task / "staging" / ".receipts"
    archive.mkdir(parents=True, exist_ok=True)
    os.replace(task / JOURNAL_FILE, archive / f"transaction-{uuid.uuid4().hex}.json")


def replay_journal(task):
    import base64

    journal = read_json(task / JOURNAL_FILE)
    old = read_json(task / STATE_FILE)
    state = journal["state"]
    require(old["revision"] in (journal["expected_revision"], state["revision"]),
            "pending write journal does not match the ledger")
    if old["revision"] == state["revision"]:
        clear_journal(task)
        return old
    decoded = {}
    for name, change in journal["changes"].items():
        path = confined(task, name)
        data = base64.b64decode(change["data"]) if change["data"] is not None else None
        expected = hashlib.sha256(data).hexdigest() if data is not None else None
        actual = file_digest(path)
        require(actual in (change["before"], expected), f"concurrent change in {name}; retain pending journal")
        if actual != expected:
            decoded[name] = data
    archive = task / "staging" / ".discarded" / str(state["revision"])
    for name, data in decoded.items():
        path = confined(task, name)
        require(file_digest(path) == journal["changes"][name]["before"], f"concurrent change in {name}; retain pending journal")
        if data is None:
            saved = archive / name
            saved.parent.mkdir(parents=True, exist_ok=True)
            os.replace(path, saved)
        else:
            atomic_write(path, data)
    require(parse_script(task / "main.tex", state)[0]["snapshot_digest"] == live_digest(state),
            "saved script differs from the staged candidate; retain pending journal")
    ensure_checkpoint(task, state)
    atomic_write(task / STATE_FILE, json_bytes(state))
    clear_journal(task)
    return state


def display(state, *, stale=None, pending=False):
    if state is None:
        return {"state": None, "actions": [], "unsafe": [], "theorem_supplements": [],
                "stale": stale, "pending_write": pending}
    actions = [] if stale or pending or state["phase"] == "paused" else list(state["actions"].values())
    return {"state": state, "actions": actions, "unsafe": ordered(state, unsafe(state)),
            "theorem_supplements": ordered(state, pending_theorem_reviews(state)),
            "stale": stale, "pending_write": pending}



def compact_display(result):
    """Project a normal response for scheduling; never change its durable ledger."""
    ledger = result.get("state")
    if ledger is None:
        return result
    summary = {key: ledger[key] for key in ("schema", "revision", "phase", "tool_release", "safe", "universe")}
    summary["round"] = {"id": ledger["round"]["id"]} if ledger.get("round") else None
    summary["snapshot"] = ({key: ledger["snapshot"][key] for key in ("snapshot_digest", "cone")}
                           if ledger["snapshot"] else None)
    for key in ("host", "scope", "goal", "goal_fallback", "goal_complete", "delivery_requests"):
        if key in ledger:
            summary[key] = ledger[key]
    if verification := ledger.get("verification"):
        summary["verification"] = {key: value for key, value in verification.items() if key != "approval"}
    return {**result, "state": summary}


def pending_import(task, ledger):
    marker = task.parent.parent / PACKAGE_RECEIPT
    receipt = read_json(marker) if marker.is_file() else None
    if (receipt and receipt.get("task_id") == task.name
            and receipt["ledger_revision"] is not None
            and receipt["package_id"] != ledger.get("package_id")):
        return receipt
    return None


def transact(task, request):
    task = resolve_task_path(task)
    path = task / STATE_FILE
    pending = task / JOURNAL_FILE
    op = request.get("op")
    with (task / "state.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = read_json(path) if path.is_file() else None
        if op == "status":
            try:
                stale = state is not None and (
                    root_target(task) != state["target"] or
                    (state["snapshot"] is not None and
                     parse_script(task / "main.tex", state)[0]["snapshot_digest"] != live_digest(state)))
            except (OSError, ValueError, KeyError, TypeError):
                stale = True
            return display(state, stale=stale, pending=pending.exists())
        if op == "recover":
            require(pending.is_file(), "no interrupted candidate transaction")
            if state and state["entry"] == "research":
                require(request.get("coordinator_session") == state["coordinator"]["session"],
                        "only the bound research coordinator can recover a pending write")
                require(not pending_import(task, state), "bind the receiving chat before recovering writes")
                require(request.get("expected_revision") == state["revision"], "stale recovery revision")
            return display(replay_journal(task))
        require(not pending.exists(), "candidate write interrupted; run recover")
        target = root_target(task)
        if not state:
            require(op in ("begin", "init"), "initialize or resume a task before mutating it")
            (task / "staging").mkdir(exist_ok=True)
            require(not (task / "blackboard.json").exists(), "preserve and reconcile the legacy state before initialization")
            state = init(task, target, request, preparing=op == "begin")
            atomic_write(path, json_bytes(state))
            return display(state)
        require(state["schema"] == 1, "unsupported state schema")
        if state["entry"] == "research":
            require(op not in {"track-goal", "goal-complete", "takeover", "request-delivery",
                               "deliverable", "start"},
                    "operation is outside the research workflow")
            require(not any(key in request for key in ("goal", "goal_fallback", "deliveries")),
                    "research does not take Goal or legacy delivery fields")
        require(request.get("expected_revision") == state["revision"], "stale ledger revision; reload status")
        receipt = pending_import(task, state)
        needs_adoption = receipt is not None
        require(not needs_adoption or op == "adopt-package",
                "bind the receiving chat with adopt-package before continuing")
        if state["entry"] == "research" and state["phase"] == "paused":
            require(op in {"adopt-package", "coordinator-refactor", "refactor-decision", "checkpoint",
                           "select-release", "set-scope"},
                    "the research task is paused; record the authorized resume first")
        if op == "adopt-package":
            require(needs_adoption and target == state["target"], "no matching imported checkpoint to adopt")
            if state["snapshot"]:
                require(parse_script(task / "main.tex", state)[0]["snapshot_digest"] == live_digest(state),
                        "the imported script changed before adoption")
            adopt_package(state, request, receipt)
            state["revision"] += 1
            atomic_write(path, json_bytes(state))
            return display(state)
        if state["snapshot"] is None:
            require(target == state["target"], "target changed during verification setup")
            if op == "init" and state["phase"] == "setup":
                attach_script(task, state, request)
            elif op == "select-release" and state["entry"] == "research":
                select_release(state, request)
            elif op == "track-goal":
                track_goal(state, request)
            elif op == "pause" and state["phase"] == "setup":
                kind = request.get("kind")
                require(kind in ("user", "capability"), "setup pause needs a user or capability reason")
                pause(state, kind, evidence(request.get("evidence")))
            elif op == "takeover" and state["phase"] == "paused":
                takeover(state, request)
            elif op == "refactor-decision" and state["phase"] == "paused" and request.get("decision") == "resume":
                record(state, "user-decision", decision={"confirmation": evidence(request.get("confirmation")),
                                                         "decision": "resume"}, pause=state["pause"])
                state.update(phase="setup", pause=None)
            else:
                raise Rejected("finish the verification setup before running that operation")
            state["revision"] += 1
            atomic_write(path, json_bytes(state))
            return display(state)
        live, _ = parse_script(task / "main.tex", state)
        require(target == state["target"] and live["snapshot_digest"] == live_digest(state),
                "target or live script changed outside the saved transaction; reject stale results")
        if op in ("bind", "result", "apply-candidate"):
            require(not unapplied_legacy_simplification(state),
                    "resume or advance to reassess the pending simplification before implementation")
        journal_operation = op in ("apply-candidate", "rollback")
        # Only manuscript file writes need a pre-mutation ledger for journal recovery.
        # All other operations mutate a freshly loaded in-memory object and commit atomically.
        old = copy.deepcopy(state) if journal_operation else None
        before = live_files(task, target) if journal_operation else None
        writes = operation(task, state, request)
        state["revision"] += 1
        if writes:
            require(journal_operation, "unexpected manuscript writes for a ledger-only operation")
            journal_writes(task, old, state, before, writes)
            return display(read_json(path))
        atomic_write(path, json_bytes(state))
        return display(state)


def worker_cleanup(status, inventory):
    """Find completed ledger workers that still occupy a host slot."""
    state = status["state"]
    require(state is not None and not status["stale"] and not status["pending_write"],
            "a current ledger is required to reconcile host sessions")
    sessions = inventory.get("agents") if isinstance(inventory, dict) else None
    require(isinstance(sessions, list), "supply a host session inventory with an agents array")
    running = set()
    names = set()
    for row in sessions:
        require(isinstance(row, dict) and "agent_status" in row, "invalid host session row")
        session = evidence(row.get("agent_name"), field="agent_name")
        require(session not in names, "duplicate host session identity")
        names.add(session)
        if row["agent_status"] == "running":
            running.add(session)

    retained = {action["identity"]["session"] for action in state["actions"].values()
                if action.get("identity")}
    current_round = state.get("round") or {}
    for review in current_round.get("reviews", {}).values():
        if review.get("verdict") is None and review.get("identity"):
            retained.add(review["identity"]["session"])
    if identity := current_round.get("fixer_identity"):
        retained.add(identity["session"])

    accepted = {entry["action"]["identity"]["session"] for entry in state["history"]
                if entry["kind"] == "worker-result" and entry.get("action", {}).get("identity")}
    owned = set(state["used_sessions"])
    return {"revision": state["revision"], "running": len(running),
            "retire": sorted(running & owned & accepted - retained)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--task", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--request", type=Path)
    mode.add_argument("--status", action="store_true")
    mode.add_argument("--host-sessions", help="Compare a host agent inventory JSON path or - for stdin.")
    parser.add_argument("--compact", action="store_true", help="Return scheduling metadata instead of the full ledger; durable state and checks are unchanged.")
    arguments = parser.parse_args()
    try:
        if arguments.host_sessions:
            inventory = json.load(sys.stdin) if arguments.host_sessions == "-" else read_json(Path(arguments.host_sessions))
            result = worker_cleanup(transact(arguments.task, {"op": "status"}), inventory)
        else:
            request = {"op": "status"} if arguments.status else (
                read_json(arguments.request) if arguments.request else json.load(sys.stdin))
            result = transact(arguments.task, request)
            if arguments.compact:
                result = compact_display(result)
        print(json.dumps(result, ensure_ascii=False))
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        print(json.dumps({"error": str(exc), "committed": False}, ensure_ascii=False), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
