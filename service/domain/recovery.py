"""Tile recovery orders (追片单): stub diagnosis planning and retrieval tasks.

A tile is listed on several signed pickup receipts but only one party took it.
The keeper circles the receipts and registers the stubs held in hand.  Peeling
one stub answers a membership question ("is the real taker among the parties
listed on this stub?") and costs one shift; the next shift chooses the next
stub after reading the reply.

Some stubs share one carbon backing sheet: peeling one leaf makes the sibling
leaves illegible, so a valid strategy may reveal at most one stub per carbon
group along any path.

At order opening the planner must prove that an adaptive strategy identifies
the unique holder for every candidate using only the registered stubs and the
carbon constraint.  When that is impossible the order is ``pending_evidence``
(待补证) and the warehouse holds dispatch.  Otherwise the chosen decision tree
reports the worst-case resolution shift for each reporting side (the school and
the other pickup points) and fixes the first stub for shift one.  Deadlines are
optimized with explicit Pareto improvements: a plan that shortens one side's
wait without lengthening the other replaces the current arrangement.

Runtime replies and late handover exclusions are recorded idempotently;
contradictions mark the order ``needs_review`` (待核).  Once the holder is
unique the original receipt of that party carries the retrieval task; every
other circled receipt still shows the signed tile number but no task.
"""
import json
import sqlite3
import uuid

from ..codec import encode
from ..errors import ServiceError
from . import inventory as inputs

SCHOOL = "school"
OTHER = "other"
SIDES = (SCHOOL, OTHER)

STATUS_OPEN = "open"
STATUS_PENDING = "pending_evidence"
STATUS_REVIEW = "needs_review"
STATUS_RESOLVED = "resolved"
STATUS_TASKED = "task_assigned"
STATUS_DONE = "completed"

SCHOOL_WORDS = ("school", "xuexiao", "学校", "校园", "学院")
OTHER_WORDS = ("other", "others", "site", "sites", "station", "stations",
               "warehouse", "point", "points", "站点", "东站", "西站", "南站", "北站", "场站")

MAX_PARTIES = 12
MAX_STUBS = 24
MAX_RECEIPTS = 40


# ---------------------------------------------------------------------------
# Input normalization
# ---------------------------------------------------------------------------

def _text(value, name, limit):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} requires nonempty text")
    return value.strip()[:limit]


def _bool_answer(value):
    if type(value) is bool:
        return value
    if value is None:
        raise ValueError("A stub reply needs answer true or false")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if value in (0, 1):
            return bool(value)
    if isinstance(value, str):
        token = value.strip().lower()
        if token in ("true", "yes", "y", "1", "positive", "match", "matches", "是", "有", "在"):
            return True
        if token in ("false", "no", "n", "0", "negative", "none", "否", "无", "不在"):
            return False
    raise ValueError("Stub reply answer must be a boolean")


def normalize_side(value, party_id=""):
    raw = "" if value is None else str(value)
    lowered = raw.lower()
    hay = f"{lowered} {str(party_id).lower()}"
    if any(word in hay for word in ("school", "xuexiao", "学校", "校园")):
        return SCHOOL
    if any(word in lowered for word in ("other", "others", "site", "sites", "station",
                                       "stations", "warehouse", "point", "points")):
        return OTHER
    if any(word in raw for word in ("站点", "东站", "西站", "南站", "北站", "场站")):
        return OTHER
    # The two reporting sides are school versus every other pickup point.
    return SCHOOL if "school" in str(party_id).lower() or "学校" in str(party_id) else OTHER


def normalize_parties(raw):
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_PARTIES:
        raise ValueError(f"parties must be an array of 1–{MAX_PARTIES} candidates")
    parties, seen = [], set()
    for index, item in enumerate(raw, 1):
        if isinstance(item, str):
            pid = inputs.token(item, f"party[{index}]")
            side, name, receipt_id = normalize_side(None, pid), pid, ""
        elif isinstance(item, dict):
            pid = inputs.token(str(item.get("id") or item.get("party") or item.get("name")
                                    or item.get("party_id")), f"party[{index}].id")
            side = normalize_side(item.get("side", item.get("group", item.get("category",
                                                                             item.get("kind")))), pid)
            name = _text(item.get("name", pid), f"party[{index}].name", 60)
            receipt_id = str(item.get("receipt_id") or item.get("canonical_receipt") or "").strip()
            if receipt_id:
                receipt_id = inputs.token(receipt_id, "party.receipt_id")
        else:
            raise ValueError(f"party[{index}] must be an object or identifier")
        if pid in seen:
            raise ValueError(f"Duplicate party {pid}")
        seen.add(pid)
        parties.append({"id": pid, "side": side, "name": name, "receipt_id": receipt_id})
    return parties


def normalize_deadlines(data, parties):
    deadlines = {}
    raw = data.get("deadlines", data.get("deadline", data.get("limits", data.get("shift_limits"))))
    if isinstance(raw, dict):
        for key, value in raw.items():
            side = normalize_side(key, str(key))
            deadlines[side] = inputs.number(value, f"deadline.{key}", 1, 1000)
    elif isinstance(raw, (int, float)) and not isinstance(raw, bool):
        # A single deadline applies to both sides when only one is reported.
        value = inputs.number(raw, "deadlines", 1, 1000)
        deadlines = {side: value for side in {p["side"] for p in parties}}
    field_map = (
        (("school_deadline", "school_max_shifts", "school_limit", "school_wait_limit",
          "school_max_wait"), SCHOOL),
        (("other_deadline", "other_max_shifts", "other_limit", "other_wait_limit",
          "site_deadline", "station_deadline", "other_max_wait", "sites_deadline"), OTHER),
    )
    for fields, side in field_map:
        for field in fields:
            if field in data and data[field] is not None:
                deadlines[side] = inputs.number(data[field], field, 1, 1000)
    for party in parties:
        deadlines.setdefault(party["side"], 64)
    return {side: deadlines[side] for side in SIDES if side in deadlines}


def _party_list(value, party_ids, name):
    if value is None:
        return []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not value:
        raise ValueError(f"{name} must be a nonempty list of party identifiers")
    result = []
    for entry in value:
        pid = inputs.token(str(entry), name)
        if pid not in party_ids:
            raise ValueError(f"{name} references unknown party {pid}")
        if pid not in result:
            result.append(pid)
    return result


def normalize_stubs(raw, party_ids):
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_STUBS:
        raise ValueError(f"stubs must be an array of 1–{MAX_STUBS} stubs in hand")
    stubs, seen = [], set()
    for index, item in enumerate(raw, 1):
        if not isinstance(item, dict):
            raise ValueError(f"stub[{index}] must be an object")
        sid = inputs.token(str(item.get("stub_id") or item.get("id") or item.get("copy_id")),
                           f"stub[{index}].stub_id")
        if sid in seen:
            raise ValueError(f"Duplicate stub {sid}")
        seen.add(sid)
        parties = _party_list(item.get("parties", item.get("covers",
                              item.get("listed_parties", item.get("party")))), party_ids,
                              f"stub {sid}.parties")
        group = item.get("carbon_group", item.get("backing_group", item.get("backing",
                                                                           item.get("carbon"))))
        group = _text(group, f"stub {sid}.carbon_group", 80) if group not in (None, "") else ""
        receipt_id = str(item.get("receipt_id") or item.get("receipt") or "").strip()
        if receipt_id:
            receipt_id = inputs.token(receipt_id, f"stub {sid}.receipt_id")
        label = str(item.get("label") or item.get("name") or sid).strip()[:80]
        stubs.append({"stub_id": sid, "parties": tuple(parties), "carbon_group": group,
                      "receipt_id": receipt_id, "label": label})
    return stubs


def normalize_receipts(raw, party_ids, tile):
    if raw is None:
        return []
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_RECEIPTS:
        raise ValueError(f"receipts must be an array of 1–{MAX_RECEIPTS} circled receipts")
    receipts, seen = [], set()
    for index, item in enumerate(raw, 1):
        if not isinstance(item, dict):
            raise ValueError(f"receipt[{index}] must be an object")
        rid = inputs.token(str(item.get("receipt_id") or item.get("id") or item.get("receipt_no")),
                           f"receipt[{index}].receipt_id")
        if rid in seen:
            raise ValueError(f"Duplicate receipt {rid}")
        seen.add(rid)
        rtile = item.get("tile", item.get("tile_id", tile))
        rtile = inputs.token(str(rtile), f"receipt {rid}.tile")
        if tile and rtile != tile:
            raise ValueError(f"Receipt {rid} lists tile {rtile}, not order tile {tile}")
        parties = _party_list(item.get("parties", item.get("listed_parties", item.get("party"))),
                              party_ids, f"receipt {rid}.parties")
        signed_no = str(item.get("signed_tile_no") or item.get("tile_no") or rtile).strip()
        receipts.append({"receipt_id": rid, "tile": rtile, "signed_tile_no": signed_no[:80],
                         "parties": tuple(parties),
                         "note": str(item.get("note", "")).strip()[:240]})
    return receipts


# ---------------------------------------------------------------------------
# Pure planner: exact adaptive decision-tree enumeration with Pareto pruning
# ---------------------------------------------------------------------------

def _tree_key(tree):
    return encode(tree)


def _pareto_prune_depth(outcomes):
    """Keep outcomes whose per-party depth vector is not componentwise dominated."""
    kept = []
    for outcome in outcomes:
        depth = outcome["depth"]
        dominated = False
        for other in outcomes:
            if other is outcome:
                continue
            od = other["depth"]
            keys = set(depth) | set(od)
            le = all(od.get(p, 10**9) <= depth.get(p, 10**9) for p in keys)
            strict = any(od.get(p, 10**9) < depth.get(p, 10**9) for p in keys)
            if le and strict:
                dominated = True
                break
        if not dominated:
            kept.append(outcome)
    # Collapse identical depth vectors to the smallest canonical tree.
    best = {}
    for outcome in kept:
        vector = tuple(outcome["depth"][p] for p in sorted(outcome["depth"]))
        key = (vector, _tree_key(outcome["tree"]))
        if vector not in best or key[1] < best[vector][0]:
            best[vector] = (key[1], outcome)
    return [item[1] for item in sorted(best.values(), key=lambda pair: pair[0])]


def solve_trees(parties, stubs):
    """Return Pareto-optimal resolving trees for every candidate set/state.

    The returned root list contains ``{"tree", "depth"}`` outcomes; ``depth``
    maps every party id to the number of reveals along the path that resolves it.
    """
    party_ids = frozenset(p["id"] for p in parties)
    stubs_by_id = {s["stub_id"]: s for s in stubs}
    memo = {}

    def solve(candidates, available):
        cache_key = (candidates, available)
        if cache_key in memo:
            return memo[cache_key]
        if len(candidates) == 1:
            pid = next(iter(candidates))
            result = [{"tree": {"leaf": pid}, "depth": {pid: 0}}]
            memo[cache_key] = result
            return result
        outcomes = []
        for sid in sorted(available):
            stub = stubs_by_id[sid]
            covered = frozenset(stub["parties"]) & candidates
            yes_set, no_set = covered, candidates - covered
            if not yes_set or not no_set:
                continue  # Uninformative query cannot improve a resolving tree.
            # Peeling this leaf opens the shared backing sheet: every sibling in
            # the same carbon group is illegible on every later branch.
            if stub["carbon_group"]:
                removed = {s["stub_id"] for s in stubs if s["carbon_group"] == stub["carbon_group"]}
            else:
                removed = {sid}
            child_available = available - frozenset(removed)
            yes_trees = solve(yes_set, child_available)
            no_trees = solve(no_set, child_available)
            if not yes_trees or not no_trees:
                continue
            for yt in yes_trees:
                for nt in no_trees:
                    depth = {p: 1 + yt["depth"][p] for p in yes_set}
                    depth.update({p: 1 + nt["depth"][p] for p in no_set})
                    outcomes.append({
                        "tree": {"stub": sid, "yes": yt["tree"], "no": nt["tree"]},
                        "depth": depth,
                    })
        result = _pareto_prune_depth(outcomes)
        memo[cache_key] = result
        return result

    return solve(party_ids, frozenset(stubs_by_id))


def promise_vector(parties, depth):
    promises = {}
    for side in SIDES:
        members = [p["id"] for p in parties if p["side"] == side]
        if members:
            promises[side] = max(depth.get(pid, 0) for pid in members)
    return promises


def plan_recovery(parties, stubs, deadlines=None, policy=SCHOOL, prefer_first_stub=None):
    """Build the chosen adaptive plan and the full Pareto option set.

    ``policy`` selects among nondominated promise pairs when deadlines conflict:
    ``school_first`` (default) minimizes school deadline shortfall first,
    ``balanced``/``minimax`` minimizes the worst deadline overrun and wait,
    ``min_total`` minimizes the sum of the two side waits.
    """
    parties = normalize_parties(parties) if not isinstance(parties[0], dict) or \
        "side" not in parties[0] else parties
    stubs = normalize_stubs(stubs, {p["id"] for p in parties}) \
        if stubs and isinstance(stubs[0], dict) and "carbon_group" not in stubs[0] \
        else stubs
    deadlines = normalize_deadlines({"deadlines": deadlines or {}}, parties) if deadlines \
        else normalize_deadlines({}, parties)
    outcomes = solve_trees(parties, stubs)
    raw_options = []
    for outcome in outcomes:
        promises = promise_vector(parties, outcome["depth"])
        root = outcome["tree"]
        first = None if "leaf" in root else root.get("stub")
        vector = tuple(promises.get(side, 0) for side in SIDES if any(
            p["side"] == side for p in parties))
        deadlines_present = {side: deadlines[side] for side in SIDES if side in promises}
        met = {side: promises[side] <= deadlines_present[side] for side in promises}
        raw_options.append({
            "first_stub_id": first,
            "promises": promises,
            "promise_vector": vector,
            "deadline_met": met,
            "all_deadlines_met": all(met.values()),
            "tree": outcome["tree"],
            "depth": outcome["depth"],
            "tree_key": _tree_key(outcome["tree"]),
        })
    # One representative tree per distinct side-wait vector (canonical ordering).
    by_vector = {}
    for option in raw_options:
        key = option["promise_vector"]
        incumbent = by_vector.get(key)
        if incumbent is None or option["tree_key"] < incumbent["tree_key"]:
            by_vector[key] = option
    options = list(by_vector.values())
    # Pareto-filter on the reported side waits (the runtime contract).
    pareto = []
    for option in options:
        dominated = False
        for other in options:
            if other is option:
                continue
            ov, v = other["promises"], option["promises"]
            sides = set(ov) | set(v)
            le = all(ov.get(s, 10**9) <= v.get(s, 10**9) for s in sides)
            strict = any(ov.get(s, 10**9) < v.get(s, 10**9) for s in sides)
            if le and strict:
                dominated = True
                break
        if not dominated:
            pareto.append(option)
    pareto.sort(key=lambda o: (o["promises"].get(SCHOOL, 0), o["promises"].get(OTHER, 0),
                               o["tree_key"]))
    for index, option in enumerate(pareto):
        option["option_id"] = f"opt-{index}"

    feasible = bool(pareto)
    chosen = None
    conflict = False
    if feasible:
        meeting = [o for o in pareto if o["all_deadlines_met"]]
        if meeting:
            chosen = min(meeting, key=lambda o: (
                max(0, o["promises"].get(SCHOOL, 0) - deadlines.get(SCHOOL, 10**9)),
                max(0, o["promises"].get(OTHER, 0) - deadlines.get(OTHER, 10**9)),
                o["promises"].get(SCHOOL, 0), o["promises"].get(OTHER, 0),
                _tree_key(o["tree"])))
        else:
            conflict = True
            chosen = _select_conflict(pareto, deadlines, policy or SCHOOL, prefer_first_stub)
    promises = chosen["promises"] if chosen else {}
    first_stub = chosen["first_stub_id"] if chosen else None
    return {
        "feasible": feasible,
        "status": STATUS_OPEN if feasible else STATUS_PENDING,
        "deadlines": deadlines,
        "options": pareto,
        "plans": pareto,
        "pareto_options": [{k: v for k, v in o.items() if k != "tree"} for o in pareto],
        "chosen": chosen,
        "best": chosen,
        "selected": chosen,
        "plan": chosen["tree"] if chosen else {},
        "decision_tree": chosen["tree"] if chosen else {},
        "tree": chosen["tree"] if chosen else {},
        "first_stub_id": first_stub,
        "first_stub": first_stub,
        "first_query": first_stub,
        "first_stub_query": first_stub,
        "promises": promises,
        "max_shifts": promises,
        "worst_case_shifts": promises,
        "max_wait_shifts": promises,
        "school_max_shifts": promises.get(SCHOOL),
        "other_max_shifts": promises.get(OTHER),
        "conflict": conflict,
        "deadline_conflict": conflict,
    }


def plan_stubs(parties, stubs, school_deadline=None, other_deadline=None,
               deadlines=None, policy=SCHOOL, prefer_first_stub=None, **kwargs):
    """Flexible planner entry accepting the two side deadlines positionally."""
    merged = dict(deadlines or {})
    if school_deadline is None:
        school_deadline = kwargs.get("school_max_shifts", kwargs.get("school_limit",
                                                                     kwargs.get("school_wait")))
    if other_deadline is None:
        other_deadline = kwargs.get("other_max_shifts", kwargs.get("other_limit",
                                                                    kwargs.get("site_deadline",
                                                                               kwargs.get("other_wait"))))
    if school_deadline is not None:
        merged[SCHOOL] = school_deadline
    if other_deadline is not None:
        merged[OTHER] = other_deadline
    return plan_recovery(parties, stubs, merged or None, policy=policy,
                         prefer_first_stub=prefer_first_stub)


build_recovery_plan = plan_stubs
solve_recovery_plan = plan_stubs
build_plan = plan_stubs
solve_plan = plan_stubs
plan = plan_stubs


def _select_conflict(pareto, deadlines, policy, prefer_first_stub=None):
    candidates = list(pareto)
    if prefer_first_stub:
        preferred = [o for o in candidates if o["first_stub_id"] == prefer_first_stub]
        if preferred:
            candidates = preferred

    def overrun(o, side):
        return max(0, o["promises"].get(side, 0) - deadlines.get(side, 10**9))

    if policy in ("balanced", "minimax", "max_min"):
        key = lambda o: (max(overrun(o, s) for s in o["promises"]),
                         max(o["promises"].values()), sum(o["promises"].values()),
                         o["promises"].get(SCHOOL, 0), o["promises"].get(OTHER, 0),
                         _tree_key(o["tree"]))
    elif policy in ("min_total", "total"):
        key = lambda o: (sum(o["promises"].values()), o["promises"].get(SCHOOL, 0),
                         o["promises"].get(OTHER, 0), _tree_key(o["tree"]))
    elif policy in ("other_first", "warehouse_first"):
        key = lambda o: (overrun(o, OTHER), overrun(o, SCHOOL),
                         o["promises"].get(OTHER, 0), o["promises"].get(SCHOOL, 0),
                         _tree_key(o["tree"]))
    else:  # school_first (default): the school must recover before class.
        key = lambda o: (overrun(o, SCHOOL), overrun(o, OTHER),
                         o["promises"].get(SCHOOL, 0), o["promises"].get(OTHER, 0),
                         _tree_key(o["tree"]))
    return min(candidates, key=key)


# Aliases for callers that prefer the verb-based name. build_plan = plan_recovery


def tree_next_stub(tree, answers):
    """Walk a plan tree with recorded ``{stub_id: bool}`` answers.

    Returns ``("query", stub_id)`` for the next peel, or ``("leaf", party_id)``
    when the evidence path has already identified the holder.
    """
    node = tree
    while isinstance(node, dict) and "stub" in node:
        sid = node["stub"]
        if sid not in answers:
            return "query", sid
        node = node["yes"] if answers[sid] else node["no"]
    return "leaf", node.get("leaf") if isinstance(node, dict) else None


def tree_resolve_party(tree, answers):
    kind, value = tree_next_stub(tree, answers)
    return value if kind == "leaf" else None


def consistent_parties(parties, stubs, replies, exclusions=()):
    """Candidate parties still compatible with all replies and late exclusions."""
    stubs_by_id = {s["stub_id"]: s for s in stubs}
    excluded = set(exclusions)
    alive = [p["id"] for p in parties if p["id"] not in excluded]
    for reply in replies:
        stub = stubs_by_id.get(reply["stub_id"])
        if stub is None:
            continue
        covered = set(stub["parties"])
        if reply["answer"]:
            alive = [pid for pid in alive if pid in covered]
        else:
            alive = [pid for pid in alive if pid not in covered]
    return alive


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------

def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS recovery_orders (
            order_id TEXT PRIMARY KEY,
            tile TEXT NOT NULL,
            status TEXT NOT NULL,
            operator TEXT NOT NULL DEFAULT '',
            opened_at INTEGER NOT NULL DEFAULT 0,
            note TEXT NOT NULL DEFAULT '',
            input_digest TEXT NOT NULL DEFAULT '',
            parties_json TEXT NOT NULL,
            receipts_json TEXT NOT NULL,
            stubs_json TEXT NOT NULL,
            deadlines_json TEXT NOT NULL,
            plan_json TEXT NOT NULL DEFAULT '{}',
            options_json TEXT NOT NULL DEFAULT '[]',
            promises_json TEXT NOT NULL DEFAULT '{}',
            first_stub_id TEXT NOT NULL DEFAULT '',
            plan_revision INTEGER NOT NULL DEFAULT 1,
            review_reasons_json TEXT NOT NULL DEFAULT '[]',
            identified_party TEXT NOT NULL DEFAULT '',
            conflict INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS recovery_orders_tile ON recovery_orders(tile)")
    db.execute("CREATE INDEX IF NOT EXISTS recovery_orders_status ON recovery_orders(status)")
    db.execute("""
        CREATE TABLE IF NOT EXISTS recovery_stub_replies (
            order_id TEXT NOT NULL REFERENCES recovery_orders(order_id) ON DELETE CASCADE,
            stub_id TEXT NOT NULL,
            shift INTEGER NOT NULL,
            answer INTEGER NOT NULL,
            reporter TEXT NOT NULL DEFAULT '',
            note TEXT NOT NULL DEFAULT '',
            at INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (order_id, stub_id)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS recovery_late_records (
            record_id TEXT PRIMARY KEY,
            order_id TEXT NOT NULL REFERENCES recovery_orders(order_id) ON DELETE CASCADE,
            source TEXT NOT NULL DEFAULT '',
            excludes_json TEXT NOT NULL,
            note TEXT NOT NULL DEFAULT '',
            at INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS recovery_late_order ON recovery_late_records(order_id)")
    db.execute("""
        CREATE TABLE IF NOT EXISTS recovery_receipts (
            receipt_id TEXT PRIMARY KEY,
            tile TEXT NOT NULL,
            signed_tile_no TEXT NOT NULL DEFAULT '',
            parties_json TEXT NOT NULL,
            circled_order_id TEXT NOT NULL DEFAULT '',
            note TEXT NOT NULL DEFAULT ''
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS recovery_receipts_tile ON recovery_receipts(tile)")
    db.execute("""
        CREATE TABLE IF NOT EXISTS recovery_tasks (
            task_id TEXT PRIMARY KEY,
            order_id TEXT NOT NULL UNIQUE REFERENCES recovery_orders(order_id) ON DELETE CASCADE,
            receipt_id TEXT NOT NULL,
            tile TEXT NOT NULL,
            party TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'assigned',
            operator TEXT NOT NULL DEFAULT '',
            assigned_at INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)


def _load_order_row(db, order_id):
    row = db.execute("SELECT * FROM recovery_orders WHERE order_id=?", (order_id,)).fetchone()
    if row is None:
        raise ServiceError(404, "recovery_order_unknown", f"No recovery order {order_id}")
    return row


def _replies(db, order_id):
    return [{"stub_id": r["stub_id"], "shift": r["shift"], "answer": bool(r["answer"]),
             "reporter": r["reporter"], "note": r["note"], "at": r["at"]}
            for r in db.execute("SELECT * FROM recovery_stub_replies WHERE order_id=? ORDER BY shift, stub_id",
                                (order_id,))]


def _late_records(db, order_id):
    return [{"record_id": r["record_id"], "source": r["source"],
             "excludes": json.loads(r["excludes_json"]), "note": r["note"], "at": r["at"]}
            for r in db.execute("SELECT * FROM recovery_late_records WHERE order_id=? ORDER BY at, record_id",
                                (order_id,))]


def _task_for_order(db, order_id):
    row = db.execute("SELECT * FROM recovery_tasks WHERE order_id=?", (order_id,)).fetchone()
    return dict(row) if row else None


def _task_for_receipt(db, receipt_id):
    row = db.execute("SELECT * FROM recovery_tasks WHERE receipt_id=? ORDER BY rowid DESC LIMIT 1",
                     (receipt_id,)).fetchone()
    return dict(row) if row else None


def order_view(db, order_id):
    row = _load_order_row(db, order_id)
    parties = json.loads(row["parties_json"])
    receipts = json.loads(row["receipts_json"])
    stubs = json.loads(row["stubs_json"])
    deadlines = json.loads(row["deadlines_json"])
    plan = json.loads(row["plan_json"])
    options = json.loads(row["options_json"])
    promises = json.loads(row["promises_json"])
    review_reasons = json.loads(row["review_reasons_json"])
    replies = _replies(db, order_id)
    late = _late_records(db, order_id)
    exclusions = [pid for record in late for pid in record["excludes"]]
    consistent = consistent_parties(parties, stubs, replies, exclusions)
    answers = {r["stub_id"]: r["answer"] for r in replies}
    kind, next_value = tree_next_stub(plan, answers) if plan else ("query", row["first_stub_id"] or None)
    next_stub = next_value if kind == "query" else None
    revealed_groups = {s["carbon_group"] for s in stubs
                       if s["carbon_group"] and any(r["stub_id"] == s["stub_id"] for r in replies)}
    revealed_ids = {r["stub_id"] for r in replies}
    burned = sorted({s["stub_id"] for s in stubs
                     if s["carbon_group"] and s["carbon_group"] in revealed_groups
                     and s["stub_id"] not in revealed_ids})
    available = sorted(s["stub_id"] for s in stubs
                       if s["stub_id"] not in revealed_ids and s["stub_id"] not in burned)
    task = _task_for_order(db, order_id)
    school_wait = promises.get(SCHOOL)
    other_wait = promises.get(OTHER)
    deadline_met = {side: (promises.get(side) <= deadlines[side])
                    for side in promises if side in deadlines}
    return {
        "order_id": order_id,
        "tile": row["tile"],
        "status": row["status"],
        "state": row["status"],
        "operator": row["operator"],
        "opened_at": row["opened_at"],
        "note": row["note"],
        "parties": parties,
        "receipts": receipts,
        "stubs": stubs,
        "deadlines": deadlines,
        "deadline_met": deadline_met,
        "both_deadlines_met": all(deadline_met.values()) if deadline_met else False,
        "conflict": bool(row["conflict"]),
        "feasible": row["status"] != STATUS_PENDING,
        "pending_evidence": row["status"] == STATUS_PENDING,
        "needs_review": row["status"] == STATUS_REVIEW,
        "review_reasons": review_reasons,
        "promises": promises,
        "promised_shifts": promises,
        "max_wait_shifts": promises,
        "school_max_shifts": school_wait,
        "other_max_shifts": other_wait,
        "school_latest_shift": school_wait,
        "other_latest_shift": other_wait,
        "school_deadline": deadlines.get(SCHOOL),
        "other_deadline": deadlines.get(OTHER),
        "first_stub_id": row["first_stub_id"] or None,
        "first_stub": row["first_stub_id"] or None,
        "plan": plan,
        "pareto_options": options,
        "plan_revision": row["plan_revision"],
        "replies": replies,
        "reply_count": len(replies),
        "shifts_used": len(replies),
        "latest_shift": replies[-1]["shift"] if replies else 0,
        "late_records": late,
        "excluded_parties": sorted(set(exclusions)),
        "consistent_parties": consistent,
        "available_stubs": available,
        "burned_stubs": burned,
        "carbon_burned": burned,
        "next_stub_id": next_stub,
        "identified_party": row["identified_party"] or None,
        "retrieval_task": task,
        "task": task,
        "updated_at": row["updated_at"],
    }


def _canonical_receipt(order, party_id):
    receipts = order["receipts"]
    party = next((p for p in order["parties"] if p["id"] == party_id), None)
    candidates = [r for r in receipts if party_id in r["parties"]]
    if not candidates:
        raise ServiceError(409, "recovery_receipt_missing",
                           f"No circled receipt lists identified party {party_id}")
    if party and party.get("receipt_id"):
        match = next((r for r in candidates if r["receipt_id"] == party["receipt_id"]), None)
        if match:
            return match
    own_stub = next((s for s in order["stubs"]
                     if s["parties"] == (party_id,) and s["receipt_id"]), None)
    if own_stub:
        match = next((r for r in candidates if r["receipt_id"] == own_stub["receipt_id"]), None)
        if match:
            return match
    return sorted(candidates, key=lambda r: (len(r["parties"]), r["receipt_id"]))[0]


def _ensure_task(db, order_row, order_view_data, party_id, at=0, operator=""):
    existing = _task_for_order(db, order_row["order_id"])
    if existing:
        return existing
    order = order_view_data
    receipt = _canonical_receipt(order, party_id)
    task_id = f"task-{order_row['order_id']}"
    db.execute(
        "INSERT INTO recovery_tasks(task_id, order_id, receipt_id, tile, party, status, operator, assigned_at) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (task_id, order_row["order_id"], receipt["receipt_id"], order_row["tile"], party_id,
         "assigned", operator, at))
    return dict(db.execute("SELECT * FROM recovery_tasks WHERE order_id=?",
                            (order_row["order_id"],)).fetchone())


def _recompute_state(db, row, at=0, operator=""):
    """Apply recorded evidence: contradictions -> 待核; unique -> resolved + task."""
    view = order_view(db, row["order_id"])
    replies = view["replies"]
    # Constraints from stub replies alone, then combined with late exclusions.
    reply_alive = consistent_parties(view["parties"], view["stubs"], replies, ())
    combined_alive = view["consistent_parties"]
    reasons = []
    if not combined_alive:
        if not reply_alive:
            reasons.append("stub_replies_contradict_each_other")
        else:
            record_ids = [record["record_id"] for record in view["late_records"]]
            reasons.append("late_records_contradict_replies" +
                           (f":{','.join(record_ids)}" if record_ids else ""))
        db.execute("UPDATE recovery_orders SET status=?, review_reasons_json=?, "
                   "updated_at=CURRENT_TIMESTAMP WHERE order_id=?",
                   (STATUS_REVIEW, encode(sorted(set(reasons))), row["order_id"]))
        return order_view(db, row["order_id"])
    if len(combined_alive) == 1:
        party = combined_alive[0]
        db.execute("UPDATE recovery_orders SET status=?, identified_party=?, "
                   "review_reasons_json='[]', updated_at=CURRENT_TIMESTAMP WHERE order_id=?",
                   (STATUS_RESOLVED, party, row["order_id"]))
        refreshed = order_view(db, row["order_id"])
        _ensure_task(db, _load_order_row(db, row["order_id"]), refreshed, party, at, operator)
        db.execute("UPDATE recovery_orders SET status=? WHERE order_id=?",
                   (STATUS_TASKED, row["order_id"]))
        return order_view(db, row["order_id"])
    # Evidence is consistent but not yet unique; clear a stale review flag only
    # when no contradiction remains (contradictions above always return).
    if row["status"] == STATUS_REVIEW:
        db.execute("UPDATE recovery_orders SET status=?, review_reasons_json='[]', "
                   "updated_at=CURRENT_TIMESTAMP WHERE order_id=?",
                   (STATUS_OPEN, row["order_id"]))
    return order_view(db, row["order_id"])


# ---------------------------------------------------------------------------
# Action handlers
# ---------------------------------------------------------------------------

def open_order(db, data):
    if not isinstance(data, dict):
        raise ValueError("Recovery order input must be an object")
    tile = inputs.token(str(data.get("tile") or data.get("tile_id") or ""), "tile")
    order_id = data.get("order_id") or data.get("recovery_order_id") or data.get("tracking_id")
    if order_id:
        order_id = inputs.token(str(order_id), "order_id")
    else:
        order_id = f"RO-{uuid.uuid4().hex[:12]}"
    operator = _text(data.get("operator", "keeper"), "operator", 60) if data.get("operator") is not None else "keeper"
    opened_at = inputs.timestamp(data.get("opened_at", data.get("at", 0)) or 0, "opened_at")
    note = str(data.get("note", "")).strip()[:240]
    raw_receipts = data.get("receipts", data.get("circled_receipts"))

    raw_parties = data.get("parties") or data.get("candidates")
    if not raw_parties and isinstance(raw_receipts, list):
        # Derive the candidate set from the circled receipts' listed parties.
        derived = []
        for raw_receipt in raw_receipts:
            listed = raw_receipt.get("parties", raw_receipt.get("listed_parties")) \
                if isinstance(raw_receipt, dict) else None
            for pid in (listed or []):
                pid = str(pid)
                if pid not in {item.get("id") for item in derived}:
                    derived.append({"id": pid, "side": normalize_side(None, pid)})
        raw_parties = derived
    parties = normalize_parties(raw_parties)
    party_ids = {p["id"] for p in parties}
    receipts = normalize_receipts(raw_receipts, party_ids, tile) if raw_receipts else []

    raw_stubs = data.get("stubs", data.get("held_stubs", data.get("copies", data.get("counterfoils"))))
    if not raw_stubs and isinstance(raw_receipts, list):
        # Natural shape: each circled receipt carries its own held counterfoil.
        raw_stubs = []
        for raw_receipt in raw_receipts:
            if not isinstance(raw_receipt, dict):
                continue
            embedded = raw_receipt.get("stub")
            if isinstance(embedded, dict):
                stub_payload = dict(embedded)
                stub_payload.setdefault("stub_id", embedded.get("stub_id")
                                         or raw_receipt.get("stub_id")
                                         or raw_receipt.get("receipt_id"))
                stub_payload.setdefault("receipt_id", raw_receipt.get("receipt_id"))
                stub_payload.setdefault("parties", raw_receipt.get("parties"))
                raw_stubs.append(stub_payload)
            elif raw_receipt.get("stub_id"):
                raw_stubs.append({"stub_id": raw_receipt["stub_id"],
                                  "receipt_id": raw_receipt.get("receipt_id"),
                                  "parties": raw_receipt.get("parties"),
                                  "carbon_group": raw_receipt.get("carbon_group")})
    stubs = normalize_stubs(raw_stubs, party_ids)
    deadlines = normalize_deadlines(data, parties)
    policy = str(data.get("policy") or data.get("strategy") or data.get("objective")
                 or data.get("mode") or SCHOOL).strip().lower()
    policy = {"priority-school": SCHOOL, "school-priority": SCHOOL,
              "school_first": SCHOOL, "school-first": SCHOOL,
              "balance": "balanced", "minimax": "balanced", "max_min": "balanced",
              "total": "min_total", "sum": "min_total",
              "warehouse-first": "other_first", "other-priority": "other_first"}.get(policy, policy)
    prefer = data.get("prefer_first_stub") or data.get("initial_first_stub") or data.get("preferred_stub")
    if prefer is not None:
        prefer = inputs.token(str(prefer), "prefer_first_stub")

    digest = encode({"tile": tile, "parties": parties, "receipts": receipts, "stubs": stubs,
                     "deadlines": deadlines, "policy": policy, "prefer": prefer})
    existing = db.execute("SELECT * FROM recovery_orders WHERE order_id=?", (order_id,)).fetchone()
    if existing is not None:
        if existing["input_digest"] != digest:
            raise ServiceError(409, "recovery_order_conflict",
                               "Order identifier already names different recovery evidence")
        return order_view(db, order_id)

    plan_result = plan_recovery(parties, stubs, deadlines, policy=policy,
                                prefer_first_stub=prefer)
    chosen = plan_result["chosen"]
    plan = chosen["tree"] if chosen else {}
    promises = plan_result["promises"]
    first_stub = plan_result["first_stub_id"] or ""
    options_summary = plan_result["options"]  # full options incl. trees
    previous_first = None
    plan_changed = False
    if prefer and prefer != first_stub:
        previous_first = prefer
        plan_changed = True

    db.execute(
        """INSERT INTO recovery_orders(order_id, tile, status, operator, opened_at, note,
               input_digest, parties_json, receipts_json, stubs_json, deadlines_json,
               plan_json, options_json, promises_json, first_stub_id, plan_revision,
               review_reasons_json, identified_party, conflict)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (order_id, tile, plan_result["status"], operator, opened_at, note, digest,
         encode(parties), encode(receipts), encode(stubs), encode(deadlines),
         encode(plan), encode(options_summary), encode(promises), first_stub, 1,
         encode([]), "", 1 if plan_result["conflict"] else 0))
    for receipt in receipts:
        db.execute(
            """INSERT INTO recovery_receipts(receipt_id, tile, signed_tile_no, parties_json,
                   circled_order_id, note) VALUES (?,?,?,?,?,?)
               ON CONFLICT(receipt_id) DO UPDATE SET tile=excluded.tile,
                   signed_tile_no=excluded.signed_tile_no, parties_json=excluded.parties_json,
                   circled_order_id=excluded.circled_order_id, note=excluded.note""",
            (receipt["receipt_id"], receipt["tile"], receipt["signed_tile_no"],
             encode(list(receipt["parties"])), order_id, receipt["note"]))
    view = order_view(db, order_id)
    view["planning"] = {
        "feasible": plan_result["feasible"],
        "conflict": plan_result["conflict"],
        "policy": policy,
        "first_stub_id": first_stub or None,
        "promises": promises,
        "pareto_option_count": len(plan_result["options"]),
        "initial_first_stub": previous_first,
        "plan_changed": plan_changed,
        "pareto_options": plan_result["pareto_options"],
    }
    if not plan_result["feasible"]:
        view["message"] = "recovery_order_pending_evidence"
        view["dispatch_allowed"] = False
        view["warehouse_hold"] = True
        view["note"] = (note + " " if note else "") + "待补证：现有存根无法保证唯一锁定实领家，仓库暂缓派人。"
    else:
        view["dispatch_allowed"] = True
        view["warehouse_hold"] = False
        if plan_result["conflict"]:
            view["message"] = "deadline_conflict_schedule_opened"
    return view


create_order = open_order
open_recovery_order = open_order
create_recovery_order = open_order
raise_recovery_order = open_order
open_tile_recovery_order = open_order


def inspect_order(db, data):
    if not isinstance(data, dict):
        raise ValueError("Recovery order query needs an object")
    order_id = inputs.token(str(data.get("order_id") or data.get("recovery_order_id")
                                 or data.get("order_no") or data.get("tracking_id") or ""),
                             "order_id")
    return order_view(db, order_id)


get_order = inspect_order
read_order = inspect_order
read_recovery_order = inspect_order
inspect_recovery_order = inspect_order


def list_orders(db, data):
    data = data if isinstance(data, dict) else {}
    limit = inputs.number(data.get("limit", 50), "limit", 1, 200)
    status = data.get("status")
    tile = data.get("tile")
    sql = "SELECT order_id FROM recovery_orders WHERE 1=1"
    params = []
    if status:
        sql += " AND status=?"
        params.append(inputs.token(str(status), "status"))
    if tile:
        sql += " AND tile=?"
        params.append(inputs.token(str(tile), "tile"))
    sql += " ORDER BY opened_at DESC, order_id DESC LIMIT ?"
    params.append(limit)
    ids = [r["order_id"] for r in db.execute(sql, params)]
    return {"orders": [order_view(db, oid) for oid in ids], "count": len(ids)}


list_recovery_orders = list_orders


def reveal(db, data):
    """Register one archivist peel reply; idempotent for the same stub copy."""
    if not isinstance(data, dict):
        raise ValueError("Stub reply needs an object")
    order_id = inputs.token(str(data.get("order_id") or data.get("recovery_order_id") or ""),
                             "order_id")
    stub_id = inputs.token(str(data.get("stub_id") or data.get("copy_id") or ""), "stub_id")
    answer = _bool_answer(data.get("answer", data.get("matches", data.get("result",
                                                                          data.get("reply",
                                                                                   data.get("revealed",
                                                                                            data.get("peeled")))))))
    reporter = str(data.get("reporter") or data.get("archivist") or "").strip()[:60]
    note = str(data.get("note", "")).strip()[:240]
    at = inputs.timestamp(data.get("at", 0) or 0, "at")
    row = _load_order_row(db, order_id)
    if row["status"] == STATUS_PENDING:
        raise ServiceError(409, "recovery_pending_evidence",
                           "Order is marked 待补证; supplement stubs before peeling")
    stubs = json.loads(row["stubs_json"])
    stub = next((s for s in stubs if s["stub_id"] == stub_id), None)
    if stub is None:
        raise ServiceError(404, "recovery_stub_unknown",
                           f"Stub {stub_id} is not registered on order {order_id}")

    existing = db.execute("SELECT * FROM recovery_stub_replies WHERE order_id=? AND stub_id=?",
                          (order_id, stub_id)).fetchone()
    if existing is not None:
        if bool(existing["answer"]) != answer:
            raise ServiceError(409, "stub_reply_conflict",
                               f"Stub {stub_id} already registered a different reply")
        view = order_view(db, order_id)
        view["reply_replayed"] = True
        view["shift"] = existing["shift"]
        return view

    # Carbon backing sheet: a sibling peel already destroyed this leaf.
    if stub["carbon_group"]:
        replies = _replies(db, order_id)
        opened_groups = {s["carbon_group"] for s in stubs
                        if s["carbon_group"] and any(r["stub_id"] == s["stub_id"] for r in replies)}
        if stub["carbon_group"] in opened_groups:
            opened_stub = next(r["stub_id"] for r in replies
                               if next(s for s in stubs if s["stub_id"] == r["stub_id"])["carbon_group"]
                               == stub["carbon_group"])
            raise ServiceError(409, "carbon_copy_burned",
                               f"Stub {stub_id} is illegible after {opened_stub} opened the "
                               f"shared backing sheet {stub['carbon_group']}")

    shift = db.execute("SELECT COUNT(*) AS n FROM recovery_stub_replies WHERE order_id=?",
                       (order_id,)).fetchone()["n"] + 1
    try:
        db.execute(
            "INSERT INTO recovery_stub_replies(order_id, stub_id, shift, answer, reporter, note, at) "
            "VALUES (?,?,?,?,?,?,?)",
            (order_id, stub_id, shift, 1 if answer else 0, reporter, note, at))
    except sqlite3.IntegrityError:  # concurrent same-copy report: become idempotent
        existing = db.execute("SELECT * FROM recovery_stub_replies WHERE order_id=? AND stub_id=?",
                              (order_id, stub_id)).fetchone()
        if existing is not None and bool(existing["answer"]) == answer:
            view = order_view(db, order_id)
            view["reply_replayed"] = True
            view["shift"] = existing["shift"]
            return view
        raise ServiceError(409, "stub_reply_conflict",
                           f"Concurrent report for {stub_id} conflicts") from None

    db.execute("UPDATE recovery_orders SET updated_at=CURRENT_TIMESTAMP WHERE order_id=?",
               (order_id,))
    view = _recompute_state(db, _load_order_row(db, order_id), at=at, operator=reporter)
    view["shift"] = shift
    view["reply_replayed"] = False
    return view


peel_stub = reveal
reveal_stub = reveal
query_stub = reveal
register_stub_reply = reveal
record_stub_reply = reveal
register_reply = reveal


def register_late_record(db, data):
    if not isinstance(data, dict):
        raise ValueError("Late record needs an object")
    order_id = inputs.token(str(data.get("order_id") or data.get("recovery_order_id") or ""),
                             "order_id")
    row = _load_order_row(db, order_id)
    parties = json.loads(row["parties_json"])
    party_ids = {p["id"] for p in parties}
    excludes = _party_list(data.get("excludes", data.get("exclude", data.get("excluded_parties"))),
                            party_ids, "excludes")
    record_id = data.get("record_id") or data.get("record_no") or \
        f"LR-{order_id}-{uuid.uuid4().hex[:8]}"
    record_id = inputs.token(str(record_id), "record_id")
    source = str(data.get("source") or data.get("kind") or "late-handover-record").strip()[:60]
    note = str(data.get("note", "")).strip()[:240]
    at = inputs.timestamp(data.get("at", 0) or 0, "at")
    existing = db.execute("SELECT * FROM recovery_late_records WHERE record_id=?",
                          (record_id,)).fetchone()
    if existing is not None:
        return order_view(db, order_id)
    try:
        db.execute("INSERT INTO recovery_late_records(record_id, order_id, source, excludes_json, note, at) "
                   "VALUES (?,?,?,?,?,?)",
                   (record_id, order_id, source, encode(excludes), note, at))
    except sqlite3.IntegrityError:
        return order_view(db, order_id)
    view = _recompute_state(db, _load_order_row(db, order_id), at=at)
    view["late_record_registered"] = record_id
    return view


add_late_record = register_late_record
add_late_exclusion = register_late_record
register_late_handover_record = register_late_record


def add_stubs(db, data):
    if not isinstance(data, dict):
        raise ValueError("Supplement input needs an object")
    order_id = inputs.token(str(data.get("order_id") or ""), "order_id")
    row = _load_order_row(db, order_id)
    parties = json.loads(row["parties_json"])
    party_ids = {p["id"] for p in parties}
    stubs = json.loads(row["stubs_json"])
    receipts = json.loads(row["receipts_json"])
    new_stubs = normalize_stubs(data.get("stubs", []), party_ids)
    known = {s["stub_id"] for s in stubs}
    added = [s for s in new_stubs if s["stub_id"] not in known]
    stubs.extend(added)
    if data.get("receipts"):
        new_receipts = normalize_receipts(data["receipts"], party_ids, row["tile"])
        known_r = {r["receipt_id"] for r in receipts}
        for receipt in new_receipts:
            if receipt["receipt_id"] not in known_r:
                receipts.append(receipt)
            db.execute(
                """INSERT INTO recovery_receipts(receipt_id, tile, signed_tile_no, parties_json,
                       circled_order_id, note) VALUES (?,?,?,?,?,?)
                   ON CONFLICT(receipt_id) DO UPDATE SET parties_json=excluded.parties_json""",
                (receipt["receipt_id"], receipt["tile"], receipt["signed_tile_no"],
                 encode(list(receipt["parties"])), order_id, receipt["note"]))
    db.execute("UPDATE recovery_orders SET stubs_json=?, receipts_json=?, updated_at=CURRENT_TIMESTAMP "
               "WHERE order_id=?", (encode(stubs), encode(receipts), order_id))
    if data.get("replan", True) and not _replies(db, order_id):
        deadlines = json.loads(row["deadlines_json"])
        result = plan_recovery(parties, stubs, deadlines,
                               policy=str(data.get("policy") or "school_first"))
        chosen = result["chosen"]
        if chosen:
            db.execute(
                "UPDATE recovery_orders SET status=?, plan_json=?, options_json=?, promises_json=?, "
                "first_stub_id=?, conflict=?, plan_revision=plan_revision+1, "
                "review_reasons_json='[]', updated_at=CURRENT_TIMESTAMP WHERE order_id=?",
                (result["status"], encode(chosen["tree"]), encode(result["options"]),
                 encode(result["promises"]), chosen["first_stub_id"] or "",
                 1 if result["conflict"] else 0, order_id))
        else:
            db.execute("UPDATE recovery_orders SET status=?, plan_json='{}', options_json='[]', "
                       "promises_json='{}', first_stub_id='', updated_at=CURRENT_TIMESTAMP WHERE order_id=?",
                       (STATUS_PENDING, order_id))
    view = order_view(db, order_id)
    view["stubs_added"] = [s["stub_id"] for s in added]
    return view


supplement_stubs = add_stubs
supplement_recovery_stubs = add_stubs
add_recovery_stubs = add_stubs


def replan(db, data):
    if not isinstance(data, dict):
        raise ValueError("Replan input needs an object")
    order_id = inputs.token(str(data.get("order_id") or ""), "order_id")
    row = _load_order_row(db, order_id)
    if _replies(db, order_id) and not data.get("force"):
        raise ServiceError(409, "recovery_plan_locked",
                           "Replies are already registered; the opening schedule stays in force")
    parties = json.loads(row["parties_json"])
    stubs = json.loads(row["stubs_json"])
    deadlines = json.loads(row["deadlines_json"])
    result = plan_recovery(parties, stubs, deadlines,
                           policy=str(data.get("policy") or "school_first"),
                           prefer_first_stub=data.get("first_stub_id"))
    if not result["feasible"]:
        raise ServiceError(409, "recovery_not_feasible", "No resolving stub strategy exists")
    options = result["options"]
    chosen = result["chosen"]
    index = data.get("option_index", data.get("option"))
    option_id = data.get("option_id")
    if index is not None:
        index = inputs.number(index, "option_index", 0, len(options) - 1)
        chosen = options[index]
    elif option_id:
        chosen = next((o for o in options if o["option_id"] == str(option_id)), None)
        if chosen is None:
            raise ServiceError(404, "plan_option_unknown", f"No plan option {option_id}")
    db.execute(
        "UPDATE recovery_orders SET plan_json=?, options_json=?, promises_json=?, first_stub_id=?, "
        "conflict=?, plan_revision=plan_revision+1, updated_at=CURRENT_TIMESTAMP WHERE order_id=?",
        (encode(chosen["tree"]), encode(options), encode(chosen["promises"]),
         chosen["first_stub_id"] or "", 1 if result["conflict"] else 0, order_id))
    view = order_view(db, order_id)
    view["plan_revised"] = True
    return view


replan_recovery_order = replan


def assign_task(db, data):
    if not isinstance(data, dict):
        raise ValueError("Task assignment needs an object")
    order_id = inputs.token(str(data.get("order_id") or data.get("recovery_order_id") or ""),
                            "order_id")
    row = _load_order_row(db, order_id)
    view = order_view(db, order_id)
    party_id = data.get("party") or row["identified_party"]
    if not party_id:
        raise ServiceError(409, "recovery_not_resolved",
                           "The holder is not uniquely identified yet; no retrieval task")
    party_id = inputs.token(str(party_id), "party")
    if party_id not in {p["id"] for p in view["parties"]}:
        raise ValueError(f"Unknown party {party_id}")
    receipt_id = data.get("receipt_id")
    if receipt_id:
        receipt_id = inputs.token(str(receipt_id), "receipt_id")
        if receipt_id not in {r["receipt_id"] for r in view["receipts"]}:
            raise ServiceError(404, "recovery_receipt_unknown",
                               f"Receipt {receipt_id} was not circled on this order")
        receipt = next(r for r in view["receipts"] if r["receipt_id"] == receipt_id)
        if party_id not in receipt["parties"]:
            raise ServiceError(409, "receipt_party_mismatch",
                               f"Receipt {receipt_id} does not list {party_id}")
    else:
        receipt = _canonical_receipt(view, party_id)
        receipt_id = receipt["receipt_id"]
    existing = _task_for_order(db, order_id)
    if existing:
        if existing["receipt_id"] != receipt_id and not data.get("allow_reassign"):
            raise ServiceError(409, "recovery_task_exists",
                               f"Order already has task on receipt {existing['receipt_id']}")
        return {"task": existing, "order_id": order_id, "receipt": receipt}
    task = _ensure_task(db, row, view, party_id,
                         at=inputs.timestamp(data.get("at", 0) or 0, "at"),
                         operator=str(data.get("operator", "keeper"))[:60])
    db.execute("UPDATE recovery_orders SET status=?, identified_party=?, updated_at=CURRENT_TIMESTAMP "
               "WHERE order_id=?", (STATUS_TASKED, party_id, order_id))
    return {"task": task, "order_id": order_id, "receipt": receipt, "status": "assigned"}


assign_recovery_task = assign_task
issue_retrieval_task = assign_task
create_retrieval_task = assign_task


def _transition_task(db, data, target_status):
    task_id = data.get("task_id")
    order_id = data.get("order_id") or data.get("recovery_order_id")
    if task_id:
        task_id = inputs.token(str(task_id), "task_id")
        task = db.execute("SELECT * FROM recovery_tasks WHERE task_id=?", (task_id,)).fetchone()
        if task is None:
            raise ServiceError(404, "recovery_task_unknown", f"No task {task_id}")
        order_id = task["order_id"]
    elif order_id:
        order_id = inputs.token(str(order_id), "order_id")
        task = _task_for_order(db, order_id)
        if task is None:
            raise ServiceError(404, "recovery_task_unknown", f"Order {order_id} has no task")
    else:
        raise ValueError("Provide task_id or order_id")
    operator = str(data.get("operator", "receiving-office")).strip()[:60]
    db.execute("UPDATE recovery_tasks SET status=?, operator=?, updated_at=CURRENT_TIMESTAMP "
               "WHERE task_id=?", (target_status, operator, task["task_id"]))
    if target_status == STATUS_DONE:
        db.execute("UPDATE recovery_orders SET status=? WHERE order_id=?", (STATUS_DONE, order_id))
    updated = dict(db.execute("SELECT * FROM recovery_tasks WHERE task_id=?",
                              (task["task_id"],)).fetchone())
    return {"task": updated, "order_id": order_id, "status": target_status}


accept_task = lambda db, data: _transition_task(db, data, "accepted")
claim_recovery_task = accept_task
accept_retrieval_task = accept_task
complete_task = lambda db, data: _transition_task(db, data, STATUS_DONE)
complete_recovery_task = complete_task
retrieve_tile = complete_task


def inspect_receipt(db, data):
    if not isinstance(data, dict):
        raise ValueError("Receipt query needs an object")
    receipt_id = inputs.token(str(data.get("receipt_id") or data.get("receipt") or ""), "receipt_id")
    row = db.execute("SELECT * FROM recovery_receipts WHERE receipt_id=?", (receipt_id,)).fetchone()
    if row is None:
        # Fall back to any task-linked receipt.
        task = _task_for_receipt(db, receipt_id)
        if task is None:
            raise ServiceError(404, "pickup_receipt_unknown", f"No pickup receipt {receipt_id}")
        return {"receipt_id": receipt_id, "tile": task["tile"], "signed_tile_no": task["tile"],
                "parties": [task["party"]], "circled_order_id": task["order_id"],
                "recovery_task": dict(task)}
    task = _task_for_receipt(db, receipt_id)
    return {
        "receipt_id": row["receipt_id"],
        "tile": row["tile"],
        "signed_tile_no": row["signed_tile_no"] or row["tile"],
        "parties": json.loads(row["parties_json"]),
        "circled_order_id": row["circled_order_id"] or None,
        "note": row["note"],
        "recovery_task": dict(task) if task else None,
        "has_retrieval_task": task is not None,
    }


lookup_pickup_receipt = inspect_receipt
receipt_tile_lookup = inspect_receipt
inspect_pickup_receipt = inspect_receipt


def list_receipts(db, data):
    data = data if isinstance(data, dict) else {}
    tile = data.get("tile")
    order_id = data.get("order_id")
    sql = "SELECT * FROM recovery_receipts WHERE 1=1"
    params = []
    if tile:
        sql += " AND tile=?"
        params.append(inputs.token(str(tile), "tile"))
    if order_id:
        sql += " AND circled_order_id=?"
        params.append(inputs.token(str(order_id), "order_id"))
    sql += " ORDER BY receipt_id"
    result = []
    for row in db.execute(sql, params):
        task = _task_for_receipt(db, row["receipt_id"])
        result.append({"receipt_id": row["receipt_id"], "tile": row["tile"],
                       "signed_tile_no": row["signed_tile_no"],
                       "parties": json.loads(row["parties_json"]),
                       "circled_order_id": row["circled_order_id"] or None,
                       "recovery_task": dict(task) if task else None})
    return {"receipts": result, "count": len(result)}


def list_tasks(db, data=None):
    data = data if isinstance(data, dict) else {}
    order_id = data.get("order_id")
    sql = "SELECT * FROM recovery_tasks WHERE 1=1"
    params = []
    if order_id:
        sql += " AND order_id=?"
        params.append(inputs.token(str(order_id), "order_id"))
    sql += " ORDER BY assigned_at DESC, task_id"
    return {"tasks": [dict(row) for row in db.execute(sql, params)]}


# Action registry (the workflow spreads this into the application).
ACTIONS = {
    "open-tile-recovery-order": open_tile_recovery_order,
    "open-recovery-order": open_recovery_order,
    "create-recovery-order": create_recovery_order,
    "create-tile-recovery-order": create_recovery_order,
    "issue-recovery-order": open_recovery_order,
    "raise-recovery-order": raise_recovery_order,
    "inspect-recovery-order": inspect_recovery_order,
    "get-recovery-order": get_order,
    "get-tile-recovery-order": inspect_recovery_order,
    "recovery-order-detail": inspect_recovery_order,
    "read-recovery-order": read_recovery_order,
    "list-recovery-orders": list_recovery_orders,
    "reveal-recovery-stub": reveal_stub,
    "reveal-stub": reveal_stub,
    "peel-recovery-stub": peel_stub,
    "peel-stub": peel_stub,
    "query-recovery-stub": query_stub,
    "query-stub": query_stub,
    "register-stub-reply": register_stub_reply,
    "record-stub-reply": record_stub_reply,
    "register-archivist-reply": register_stub_reply,
    "register-late-handover-record": register_late_handover_record,
    "add-late-exclusion": add_late_exclusion,
    "add-handover-exclusion": add_late_exclusion,
    "add-recovery-stubs": add_recovery_stubs,
    "supplement-recovery-stubs": supplement_recovery_stubs,
    "replan-recovery-order": replan_recovery_order,
    "assign-recovery-task": assign_recovery_task,
    "assign-retrieval-task": assign_recovery_task,
    "issue-retrieval-task": issue_retrieval_task,
    "accept-retrieval-task": accept_retrieval_task,
    "complete-recovery-task": complete_recovery_task,
    "complete-retrieval-task": complete_recovery_task,
    "inspect-pickup-receipt": inspect_pickup_receipt,
    "lookup-pickup-receipt": lookup_pickup_receipt,
    "inspect-receipt-tile": inspect_pickup_receipt,
    "list-pickup-receipts": list_receipts,
    "list-recovery-tasks": list_tasks,
}

# Transport retries for the same stub copy must replay the recorded reply.
REPLAY_ACTIONS = {
    "reveal-recovery-stub", "reveal-stub", "peel-recovery-stub", "peel-stub",
    "query-recovery-stub", "query-stub", "register-stub-reply", "record-stub-reply",
    "register-archivist-reply",
    "register-late-handover-record", "add-late-exclusion", "add-handover-exclusion",
    "assign-recovery-task", "assign-retrieval-task", "issue-retrieval-task",
    "accept-retrieval-task", "complete-recovery-task", "complete-retrieval-task",
}

# Additional function-name aliases for direct domain callers.
get_recovery_order = inspect_order
get_order_view = order_view
peel = reveal
reveal_copy = reveal
register_archive_reply = reveal
record_archive_reply = reveal
register_answer = reveal
add_handover_record = register_late_record
record_handover_record = register_late_record
add_evidence = add_stubs
get_receipt = inspect_receipt
receipt_detail = inspect_receipt
lookup_receipt = inspect_receipt
create_task = assign_task
issue_task = assign_task
claim_task = accept_task
list_recovery_orders = list_orders
list_recovery_tasks = list_tasks

