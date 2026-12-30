"""Read-only whole-thread closure and nomination planner for synthetic fixtures."""
import calendar
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import PurePosixPath, PureWindowsPath

ALLOWED_WINDOWS = {2, 3, 4, 6}
ALLOWED_PROTECTIONS = {"owner-protected", "ambiguous", "manual-hold", "late-reply"}
EXECUTOR_SOURCE_MANIFEST = "c9ebceab2635a74b78398d4debec4880e7a3446b4d6d36966b3c763d25eeac38"
ID_TIME = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{6})(?:-|$)")
RFC3339 = re.compile(
    r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d{1,6}))?(Z|[+-]\d{2}:\d{2})$"
)
MONTH = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
SHA256 = re.compile(r"^[0-9a-f]{64}$")
REPORT_PRECEDENCE = (
    "not-evaluable",
    "missing-closure-authority",
    "structurally-open",
    "no-nominations",
    "no-eligible-moves",
    "executor-schema-unsupported",
    "executor-preconditions-unmet",
)
OCCURRENCE_FIELDS = (
    "id",
    "thread",
    "seat",
    "path",
    "location",
    "type",
    "from",
    "to",
    "re",
    "requires_ack",
    "sent",
    "role",
    "sha256",
    "path_kind",
    "protection_reason",
    "supersedes",
)


class PlannerRefusal(ValueError):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def sent_time(value, allow_unknown=False):
    if not isinstance(value, str):
        raise PlannerRefusal("invalid-input")
    if allow_unknown and value == "unknown":
        return None
    match = RFC3339.fullmatch(value)
    if not match:
        raise PlannerRefusal("invalid-input")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise PlannerRefusal("invalid-input")
    return parsed.astimezone(timezone.utc)


def id_time(letter, own_seats):
    if letter.get("re") and letter.get("id", "").startswith(letter["re"] + "--"):
        return None
    if letter.get("role") != "participant" or letter.get("from") not in own_seats:
        return None
    match = ID_TIME.match(letter.get("id", ""))
    if not match:
        return None
    try:
        return datetime.strptime(match.group(1), "%Y-%m-%dT%H%M%S").replace(tzinfo=timezone.utc)
    except ValueError:
        raise PlannerRefusal("invalid-input")


def subtract_months(value, months):
    year = value.year + (value.month - months - 1) // 12
    month = (value.month - months - 1) % 12 + 1
    day = min(value.day, calendar.monthrange(year, month)[1])
    return value.replace(year=year, month=month, day=day)


def _validate_path(occurrence):
    path = occurrence["path"]
    prefix = f"{occurrence['seat']}/{occurrence['location']}/"
    parts = path.split("/")
    if (
        not path.startswith(prefix)
        or PurePosixPath(path).is_absolute()
        or PureWindowsPath(path).is_absolute()
        or any(part in ("", ".", "..") for part in parts)
    ):
        raise PlannerRefusal("invalid-input")


def _executor_shape_supported(occurrence):
    seat = occurrence["seat"]
    if not seat.isidentifier():
        return False
    prefix = f"{seat}/{occurrence['location']}/"
    path = occurrence["path"]
    name = path[len(prefix):] if path.startswith(prefix) else ""
    return bool(name) and "/" not in name and name.endswith(".md")


def _validate_occurrence(occurrence, own_seats):
    if not isinstance(occurrence, dict):
        raise PlannerRefusal("invalid-input")
    for key in ("id", "thread", "seat", "path", "location", "type", "from", "to", "role", "sha256", "path_kind"):
        if not isinstance(occurrence.get(key), str) or not occurrence[key]:
            raise PlannerRefusal("invalid-input")
    if not isinstance(occurrence.get("re"), str):
        raise PlannerRefusal("invalid-input")
    if occurrence["location"] not in ("inbox", "processed"):
        raise PlannerRefusal("invalid-input")
    if occurrence["role"] not in ("participant", "relay", "nonparticipant"):
        raise PlannerRefusal("invalid-input")
    if occurrence["path_kind"] != "regular-file" or not SHA256.fullmatch(occurrence["sha256"]):
        raise PlannerRefusal("invalid-input")
    if type(occurrence.get("requires_ack")) is not bool:
        raise PlannerRefusal("invalid-input")
    if "sent" in occurrence:
        sent_time(occurrence["sent"], allow_unknown=True)
    protection = occurrence.get("protection_reason")
    if "protection_reason" in occurrence and protection not in ALLOWED_PROTECTIONS:
        raise PlannerRefusal("invalid-input")
    if "supersedes" in occurrence and not isinstance(occurrence["supersedes"], str):
        raise PlannerRefusal("invalid-input")
    _validate_path(occurrence)
    id_time(occurrence, own_seats)


def _validate_inputs(occurrences, as_of, operation_month, registry_generation, months, inventory_complete, closure_decision, own_seats):
    if not isinstance(occurrences, list) or not occurrences:
        raise PlannerRefusal("invalid-input")
    if not isinstance(own_seats, (set, frozenset)) or any(not isinstance(seat, str) or not seat for seat in own_seats):
        raise PlannerRefusal("invalid-input")
    now = sent_time(as_of)
    if not isinstance(operation_month, str) or not MONTH.fullmatch(operation_month) or operation_month != now.strftime("%Y-%m"):
        raise PlannerRefusal("invalid-input")
    if type(registry_generation) is not int or registry_generation <= 0:
        raise PlannerRefusal("invalid-input")
    if months != "disabled" and (type(months) is not int or months not in ALLOWED_WINDOWS):
        raise PlannerRefusal("invalid-input")
    if type(inventory_complete) is not bool:
        raise PlannerRefusal("invalid-input")
    if closure_decision != "none":
        if not isinstance(closure_decision, dict):
            raise PlannerRefusal("invalid-input")
        if (
            closure_decision.get("decision") != "closed"
            or not isinstance(closure_decision.get("decided_by"), str)
            or not closure_decision["decided_by"]
            or not isinstance(closure_decision.get("evidence_id"), str)
            or not closure_decision["evidence_id"]
        ):
            raise PlannerRefusal("invalid-input")
    for occurrence in occurrences:
        _validate_occurrence(occurrence, own_seats)
    if len({occurrence["thread"] for occurrence in occurrences}) != 1:
        raise PlannerRefusal("invalid-input")
    identities = {}
    for occurrence in occurrences:
        if occurrence["id"] in identities:
            raise PlannerRefusal("duplicate-identity")
        identities[occurrence["id"]] = occurrence
    return now, identities


def _relation_check(identities):
    state = {}

    def visit(letter_id):
        if state.get(letter_id) == "visiting":
            raise PlannerRefusal("relation-cycle")
        if state.get(letter_id) == "visited":
            return
        state[letter_id] = "visiting"
        parent = identities[letter_id]["re"]
        if parent in identities:
            visit(parent)
        state[letter_id] = "visited"

    for letter_id in identities:
        visit(letter_id)
    if any(occurrence["re"] and occurrence["re"] not in identities for occurrence in identities.values()):
        raise PlannerRefusal("unresolved-relation")


def _requests(identities):
    return [
        occurrence
        for occurrence in identities.values()
        if occurrence["type"] == "request" and occurrence["requires_ack"] is True
    ]


def _related_terminals(request, identities):
    return [
        occurrence
        for occurrence in identities.values()
        if occurrence["type"] in ("result", "nack") and occurrence["re"] == request["id"]
    ]


def _valid_terminal(request, terminal, times):
    return (
        terminal["from"] == request["to"]
        and terminal["to"] == request["from"]
        and times[terminal["id"]] is not None
    )


def _terminal_contradiction(identities, times):
    for request in identities.values():
        if request["type"] != "request":
            continue
        request_time = times[request["id"]]
        for terminal in _related_terminals(request, identities):
            terminal_time = times[terminal["id"]]
            if request_time is not None and terminal_time is not None and terminal_time < request_time:
                raise PlannerRefusal("thread-contradiction")


def _structural_closure(identities, times):
    closed = True
    for request in _requests(identities):
        terminals = _related_terminals(request, identities)
        valid = [terminal for terminal in terminals if _valid_terminal(request, terminal, times)]
        if valid and len(terminals) > 1:
            raise PlannerRefusal("ambiguous-terminal")
        if len(valid) != 1:
            closed = False
    return closed


def _legacy_time_check(identities, times, own_seats):
    children = {letter_id: [] for letter_id in identities}
    for occurrence in identities.values():
        if occurrence["re"]:
            children[occurrence["re"]].append(occurrence)
    for occurrence in identities.values():
        own_id_time = id_time(occurrence, own_seats)
        if own_id_time is None:
            continue
        own_sent = times[occurrence["id"]]
        if own_sent is not None and own_id_time != own_sent:
            raise PlannerRefusal("legacy-time-contradiction")
        parent_id = occurrence["re"]
        if parent_id:
            parent_time = times[parent_id]
            if parent_time is not None and own_id_time < parent_time:
                raise PlannerRefusal("legacy-time-contradiction")
        child_times = [times[child["id"]] for child in children[occurrence["id"]] if times[child["id"]] is not None]
        if child_times and own_id_time > min(child_times):
            raise PlannerRefusal("legacy-time-contradiction")


def _unknown_time_check(identities, times):
    roots = {}
    depths = {}

    def locate(letter_id):
        if letter_id in depths:
            return roots[letter_id], depths[letter_id]
        parent = identities[letter_id]["re"]
        if parent:
            root, depth = locate(parent)
            roots[letter_id], depths[letter_id] = root, depth + 1
        else:
            roots[letter_id], depths[letter_id] = letter_id, 0
        return roots[letter_id], depths[letter_id]

    maxima = {}
    for letter_id in identities:
        root, depth = locate(letter_id)
        maxima[root] = max(maxima.get(root, depth), depth)
    unknown = [letter_id for letter_id, value in times.items() if value is None]
    if any(depths[letter_id] == maxima[roots[letter_id]] for letter_id in unknown):
        raise PlannerRefusal("undated-latest")
    if unknown:
        raise PlannerRefusal("unknown-publication-time")


def _output_occurrence(occurrence, age_nominated=False, move_eligible=False):
    result = {key: occurrence[key] for key in OCCURRENCE_FIELDS if key in occurrence}
    result["age_nominated"] = age_nominated
    result["move_eligible"] = move_eligible
    return result


def _per_seat(occurrences):
    seats = {}
    for occurrence in occurrences:
        seats.setdefault(occurrence["seat"], []).append(
            {
                "id": occurrence["id"],
                "location": occurrence["location"],
                "age_nominated": occurrence["age_nominated"],
                "move_eligible": occurrence["move_eligible"],
            }
        )
    return {seat: seats[seat] for seat in sorted(seats)}


def _base_output(kind, occurrences, operation_month, registry_generation):
    output_occurrences = [_output_occurrence(occurrence) for occurrence in occurrences]
    return {
        "kind": kind,
        "thread": occurrences[0]["thread"],
        "operation_month": operation_month,
        "registry_generation": registry_generation,
        "age_nominated": False,
        "structurally_closed": None,
        "occurrences": output_occurrences,
        "per_seat": _per_seat(output_occurrences),
    }


def _report(output, structurally_closed, reasons):
    output["kind"] = "non-actionable-report"
    output["structurally_closed"] = structurally_closed
    output["reasons"] = sorted(set(reasons), key=REPORT_PRECEDENCE.index)
    output["reason"] = output["reasons"][0]
    return output


def _plan_thread(occurrences, as_of, operation_month, registry_generation, months, inventory_complete, closure_decision, own_seats):
    now, identities = _validate_inputs(
        occurrences, as_of, operation_month, registry_generation, months, inventory_complete, closure_decision, own_seats
    )
    if not inventory_complete:
        return _report(_base_output("non-actionable-report", occurrences, operation_month, registry_generation), None, ["not-evaluable"])

    times = {
        occurrence["id"]: sent_time(occurrence["sent"], allow_unknown=True) if "sent" in occurrence else None
        for occurrence in occurrences
    }
    _terminal_contradiction(identities, times)
    _relation_check(identities)
    structurally_closed = _structural_closure(identities, times)
    _legacy_time_check(identities, times, own_seats)
    _unknown_time_check(identities, times)
    if any(value > now for value in times.values()):
        raise PlannerRefusal("future-sent")
    if any(occurrence.get("supersedes") for occurrence in occurrences):
        raise PlannerRefusal("unsupported-supersession")

    anchor = max(times.values())
    age_nominated = months != "disabled" and anchor < subtract_months(now, months) - timedelta(hours=24)
    authority_closed = closure_decision != "none"
    planned = []
    for occurrence in occurrences:
        move_eligible = (
            occurrence["location"] == "processed"
            and "protection_reason" not in occurrence
            and age_nominated
            and structurally_closed
            and authority_closed
        )
        planned.append(_output_occurrence(occurrence, age_nominated, move_eligible))

    output = _base_output("actionable-plan", occurrences, operation_month, registry_generation)
    output["occurrences"] = planned
    output["per_seat"] = _per_seat(planned)
    output["age_nominated"] = age_nominated
    output["structurally_closed"] = structurally_closed

    eligible = [occurrence for occurrence in planned if occurrence["move_eligible"]]
    reasons = []
    if not authority_closed:
        reasons.append("missing-closure-authority")
    if not structurally_closed:
        reasons.append("structurally-open")
    if not age_nominated:
        reasons.append("no-nominations")
    if not eligible:
        reasons.append("no-eligible-moves")
    if any(
        (
            occurrence["location"] == "processed"
            and not occurrence["move_eligible"]
            and "protection_reason" in occurrence
        )
        or not _executor_shape_supported(occurrence)
        for occurrence in planned
    ):
        reasons.append("executor-schema-unsupported")
    if eligible and (
        len({occurrence["seat"] for occurrence in eligible}) < 2
        or not any(not occurrence["move_eligible"] for occurrence in planned)
    ):
        reasons.append("executor-preconditions-unmet")
    if reasons:
        return _report(output, structurally_closed, reasons)
    return output


def plan_thread(occurrences, as_of, operation_month, registry_generation, months, inventory_complete, closure_decision, own_seats):
    try:
        return _plan_thread(
            occurrences, as_of, operation_month, registry_generation, months, inventory_complete, closure_decision, own_seats
        )
    except PlannerRefusal as refusal:
        return {"kind": "refusal", "code": refusal.code, "structurally_closed": None, "occurrences": []}


def executor_plan(output):
    if output.get("kind") != "actionable-plan":
        raise PlannerRefusal("non-actionable-executor-mapping")
    occurrences = []
    for occurrence in output["occurrences"]:
        eligible = occurrence["move_eligible"]
        expected_prefix = f"{occurrence['seat']}/{'processed' if eligible else 'inbox'}/"
        if (
            not occurrence["path"].startswith(expected_prefix)
            or not _executor_shape_supported(occurrence)
            or (not eligible and occurrence["location"] != "inbox")
        ):
            raise PlannerRefusal("executor-schema-unsupported")
        occurrences.append(
            {
                "id": occurrence["id"],
                "seat": occurrence["seat"],
                "path": occurrence["path"],
                "eligible": eligible,
                "generation": output["registry_generation"],
                "sha256": occurrence["sha256"],
            }
        )
    return {
        "thread": output["thread"],
        "closure": "closed",
        "month": output["operation_month"],
        "occurrences": occurrences,
    }


def canonical_bytes(output):
    return (json.dumps(output, sort_keys=True, separators=(",", ":"), ensure_ascii=True) + "\n").encode("utf-8")
