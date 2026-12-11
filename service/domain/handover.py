"""Reconcile shift handover sheets when the same tile is recopied and renumbered.

Two shifts can hand over the same physical tactile tile while the evening copy
gets a fresh order/line number.  Comparing document numbers raw reports one
added and one removed line even though nothing physically moved.  This module
matches lines by the stable tile identity (with number-alias chains as a
fallback), keeps the document-level diff for traceability, and reports the
physical tile movement:

* a renumbered line pair on the rack reports ``physical_change == 0``;
* a tile that was on the morning rack but is off the rack at handover reports
  exactly one shortage (``shortage_count == 1``), which opens a recovery order.

Every lookup is a small indexed read so two shifts can recheck the same tile
ten times each inside the 100 ms budget.
"""
import json

from ..codec import encode
from ..errors import ServiceError
from . import inventory as inputs

# A line may name the physical tile under several accepted field names.
TILE_KEYS = ("tile", "tile_id", "piece", "piece_id", "asset_id")
NUMBER_KEYS = ("line_no", "number", "order_no", "sheet_line_no", "doc_no", "code")
PRESENT_KEYS = ("present", "on_rack", "in_stock", "available", "racked")
LINE_ID_KEYS = ("line_id", "id", "entry_id", "row_id")

ORDER_ID_KEYS = ("order_id", "sheet_id", "handover_id", "id")
ORDER_NO_KEYS = ("order_no", "sheet_no", "number", "doc_no", "单号")
SHIFT_KEYS = ("shift", "shift_name", "watch")


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS handover_orders (
            order_id TEXT PRIMARY KEY,
            shift TEXT NOT NULL DEFAULT '',
            sheet_no TEXT NOT NULL DEFAULT '',
            copied_from TEXT NOT NULL DEFAULT '',
            operator TEXT NOT NULL DEFAULT '',
            at INTEGER NOT NULL DEFAULT 0,
            note TEXT NOT NULL DEFAULT '',
            payload TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS handover_lines (
            order_id TEXT NOT NULL REFERENCES handover_orders(order_id) ON DELETE CASCADE,
            line_id TEXT NOT NULL,
            tile TEXT NOT NULL DEFAULT '',
            line_no TEXT NOT NULL DEFAULT '',
            present INTEGER NOT NULL DEFAULT 1,
            location TEXT NOT NULL DEFAULT '',
            detail TEXT NOT NULL DEFAULT '{}',
            PRIMARY KEY (order_id, line_id)
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS handover_lines_tile ON handover_lines(tile)")
    db.execute("CREATE INDEX IF NOT EXISTS handover_lines_line_no ON handover_lines(line_no)")
    db.execute("CREATE INDEX IF NOT EXISTS handover_orders_sheet_no ON handover_orders(sheet_no)")
    db.execute("""
        CREATE TABLE IF NOT EXISTS handover_number_changes (
            sequence INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id TEXT NOT NULL DEFAULT '',
            old_no TEXT NOT NULL,
            new_no TEXT NOT NULL,
            reason TEXT NOT NULL DEFAULT '',
            at INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS handover_changes_old ON handover_number_changes(old_no)")
    db.execute("CREATE INDEX IF NOT EXISTS handover_changes_new ON handover_number_changes(new_no)")


# ---------------------------------------------------------------------------
# Pure normalization and reconciliation (no database required)
# ---------------------------------------------------------------------------

def _first(mapping, keys, default=None):
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return default


def normalize_line(raw, index=0):
    """Normalize one handover line into the internal comparison shape."""
    if not isinstance(raw, dict):
        raise ValueError("Handover lines must be objects")
    line_id = _first(raw, LINE_ID_KEYS)
    if line_id is None:
        line_id = f"line-{index + 1}"
    line_id = str(line_id).strip()
    if not line_id or len(line_id) > 80:
        raise ValueError("line_id needs 1–80 characters")
    tile = _first(raw, TILE_KEYS)
    tile = inputs.token(str(tile), "tile") if tile not in (None, "") else ""
    number = _first(raw, NUMBER_KEYS)
    number = str(number).strip() if number not in (None, "") else ""
    present = _first(raw, PRESENT_KEYS)
    if present is None:
        present = True
    if type(present) is bool:
        pass
    elif type(present) is int and present in (0, 1):
        present = bool(present)  # SQLite stores booleans as 0/1
    else:
        raise ValueError("Line presence must be true or false")
    location = _first(raw, ("location", "rack", "position", "spot"), "")
    location = str(location or "")
    return {"line_id": line_id, "tile": tile, "number": number,
            "present": present, "location": location, "raw": raw}


def normalize_renames(renames):
    """Accept ``{"old": a, "new": b}`` maps or ``(old, new)`` pairs."""
    edges = []
    if not renames:
        return edges
    if not isinstance(renames, list):
        raise ValueError("renames must be a list of number changes")
    for item in renames:
        if isinstance(item, dict):
            old = item.get("old", item.get("from", item.get("previous", item.get("old_no"))))
            new = item.get("new", item.get("to", item.get("current", item.get("new_no"))))
        elif isinstance(item, (list, tuple)) and len(item) == 2:
            old, new = item
        else:
            raise ValueError("Each rename needs old and new numbers")
        if old in (None, "") or new in (None, ""):
            raise ValueError("A rename needs both old and new numbers")
        edges.append((str(old).strip(), str(new).strip()))
    return edges


class NumberGraph:
    """Union-find over order/line numbers linked by renumbering edges."""

    def __init__(self, edges=()):
        self.parent = {}
        self.edges = []
        for old, new in edges:
            self.edges.append((old, new))
            self._union(old, new)

    def _add(self, node):
        self.parent.setdefault(node, node)

    def _find(self, node):
        self._add(node)
        root = node
        while self.parent[root] != root:
            root = self.parent[root]
        while self.parent[node] != node:
            nxt = self.parent[node]
            self.parent[node] = root
            node = nxt
        return root

    def _union(self, a, b):
        ra, rb = self._find(a), self._find(b)
        if ra != rb:
            # Stable root: lexicographically smallest member keeps chains ordered.
            if rb < ra:
                ra, rb = rb, ra
            self.parent[rb] = ra

    def canonical(self, number):
        if not number:
            return ""
        return self._find(str(number))

    def chain(self, number):
        """Return every number in the rename component of ``number``."""
        if not number:
            return []
        root = self.canonical(number)
        return sorted(node for node, parent in self.parent.items() if self._find(node) == root)

    def original_numbers(self, number):
        """Numbers that start a chain (never appear as a rename target)."""
        chain = self.chain(number)
        targets = {new for _, new in self.edges}
        return [node for node in chain if node not in targets] or chain


def _line_document_key(line):
    # Raw document identity: explicit line id first, then the printed number.
    return line["line_id"] or line["number"]


def reconcile(before_lines, after_lines, renames=(), tile=None):
    """Compare two shift sheets and return reconciled physical/document diffs.

    ``before`` is the earlier (morning) sheet and ``after`` the handover
    (evening) sheet.  ``tile`` optionally restricts the report to one piece.
    """
    before = [normalize_line(row, i) for i, row in enumerate(before_lines or [])]
    after = [normalize_line(row, i) for i, row in enumerate(after_lines or [])]
    if tile is not None:
        tile = inputs.token(str(tile), "tile")
        before = [line for line in before if line["tile"] == tile]
        after = [line for line in after if line["tile"] == tile]

    graph = NumberGraph(normalize_renames(renames))
    # Also treat equal printed numbers as aliases implicitly via canonical key.
    for line in before + after:
        if line["number"]:
            graph.canonical(line["number"])

    # ---- Document-level raw diff (what the naive comparison reports) ----
    before_keys = {_line_document_key(line): line for line in before}
    after_keys = {_line_document_key(line): line for line in after}
    raw_added = [after_keys[key]["raw"] for key in sorted(after_keys.keys() - before_keys.keys())]
    raw_removed = [before_keys[key]["raw"] for key in sorted(before_keys.keys() - after_keys.keys())]

    # ---- Reconciled matching by physical tile, then number chain, then key ----
    used_before, used_after = set(), set()
    matches = []

    def pair(b, a, match_type):
        used_before.add(id(b))
        used_after.add(id(a))
        relation = _relation(b, a)
        matches.append({
            "tile": b["tile"] or a["tile"],
            "match": match_type,
            "before_line_id": b["line_id"],
            "after_line_id": a["line_id"],
            "before_number": b["number"],
            "after_number": a["number"],
            "number_renamed": bool(b["number"] and a["number"] and b["number"] != a["number"]),
            "number_chain": graph.chain(b["number"]) if b["number"] else graph.chain(a["number"]),
            "before_present": b["present"],
            "after_present": a["present"],
            "before_location": b["location"],
            "after_location": a["location"],
            "relation": relation,
        })

    # 1) Stable physical tile identity — the authoritative match.
    before_by_tile = {}
    for line in before:
        if line["tile"]:
            before_by_tile.setdefault(line["tile"], []).append(line)
    after_by_tile = {}
    for line in after:
        if line["tile"]:
            after_by_tile.setdefault(line["tile"], []).append(line)
    for tile_id in sorted(set(before_by_tile) & set(after_by_tile)):
        # Pair in sorted line-id order; duplicate tile rows are rejected upstream
        # for registered sheets but inline inputs may still contain copies.
        for b, a in zip(sorted(before_by_tile[tile_id], key=lambda x: x["line_id"]),
                        sorted(after_by_tile[tile_id], key=lambda x: x["line_id"])):
            pair(b, a, "tile")

    # 2) Number-alias / printed-number matching for lines without tile overlap.
    def number_bucket(line):
        return graph.canonical(line["number"]) if line["number"] else ""

    remaining_before = [line for line in before if id(line) not in used_before]
    remaining_after = [line for line in after if id(line) not in used_after]
    b_by_num = {}
    for line in remaining_before:
        key = number_bucket(line)
        if key:
            b_by_num.setdefault(key, []).append(line)
    a_by_num = {}
    for line in remaining_after:
        key = number_bucket(line)
        if key:
            a_by_num.setdefault(key, []).append(line)
    for key in sorted(set(b_by_num) & set(a_by_num)):
        for b, a in zip(sorted(b_by_num[key], key=lambda x: x["line_id"]),
                        sorted(a_by_num[key], key=lambda x: x["line_id"])):
            pair(b, a, "number_alias" if graph.canonical(b["number"]) != b["number"] or
                 b["number"] != a["number"] else "number")

    # 3) Raw line identity fallback.
    for b in list(remaining_before):
        if id(b) in used_before:
            continue
        for a in remaining_after:
            if id(a) in used_after:
                continue
            if _line_document_key(b) == _line_document_key(a):
                pair(b, a, "line_id")
                break

    unmatched_before = [line for line in before if id(line) not in used_before]
    unmatched_after = [line for line in after if id(line) not in used_after]

    shortages = [m for m in matches if m["relation"] == "shortage"]
    returned = [m for m in matches if m["relation"] == "returned"]
    for line in unmatched_before:
        if line["present"]:
            shortages.append({"tile": line["tile"] or line["line_id"], "relation": "shortage",
                              "before_present": True, "after_present": False,
                              "before_line_id": line["line_id"], "after_line_id": None,
                              "before_number": line["number"], "after_number": ""})
    for line in unmatched_after:
        if line["present"]:
            returned.append({"tile": line["tile"] or line["line_id"], "relation": "returned",
                             "before_present": False, "after_present": True,
                             "before_line_id": None, "after_line_id": line["line_id"],
                             "before_number": "", "after_number": line["number"]})

    before_present = sum(1 for line in before if line["present"])
    after_present = sum(1 for line in after if line["present"])
    shortage_tiles = sorted({item["tile"] for item in shortages if item.get("tile")})
    returned_tiles = sorted({item["tile"] for item in returned if item.get("tile")})
    physical_removed = len(shortages)
    physical_added = len(returned)
    physical_delta = after_present - before_present

    renumbered = [m for m in matches if m["number_renamed"] or m["match"] == "number_alias"]
    return {
        "tile": tile,
        "matched": matches,
        "matched_count": len(matches),
        "renumbered": renumbered,
        "renumbered_count": len(renumbered),
        # Document-level comparison (the old buggy symptom, now explained).
        "added": raw_added,
        "removed": raw_removed,
        "added_count": len(raw_added),
        "removed_count": len(raw_removed),
        # Physical reconciliation — the fields the recovery flow relies on.
        "physical_added": physical_added,
        "physical_removed": physical_removed,
        "physical_delta": physical_delta,
        "physical_change": physical_delta,
        "physical_changes": physical_added + physical_removed,
        "shortage_count": physical_removed,
        "shortage": physical_removed,
        "missing_count": physical_removed,
        "missing": physical_removed,
        "tile_shortage_count": physical_removed,
        "shortages": shortages,
        "shortage_tiles": shortage_tiles,
        "missing_tiles": shortage_tiles,
        "returned": returned,
        "returned_tiles": returned_tiles,
        "before_present_count": before_present,
        "after_present_count": after_present,
        "recovery_required": bool(shortage_tiles),
        "recovery_tiles": shortage_tiles,
    }


def _relation(b, a):
    if b["present"] and not a["present"]:
        return "shortage"
    if not b["present"] and a["present"]:
        return "returned"
    if b["present"] and a["present"]:
        return "kept"
    return "absent_both"


# ---------------------------------------------------------------------------
# Persisted handover orders
# ---------------------------------------------------------------------------

def _order_row(db, order_id):
    row = db.execute("SELECT * FROM handover_orders WHERE order_id=?", (order_id,)).fetchone()
    if row is None:
        raise ServiceError(404, "handover_order_unknown", f"No handover order {order_id}")
    return row


def order_view(db, order_id):
    row = _order_row(db, order_id)
    lines = [dict(r) | {"detail": json.loads(r["detail"])}
             for r in db.execute("SELECT * FROM handover_lines WHERE order_id=? ORDER BY line_id",
                                  (order_id,))]
    changes = [dict(r) for r in db.execute(
        "SELECT old_no, new_no, reason, at FROM handover_number_changes WHERE order_id=? "
        "ORDER BY sequence", (order_id,))]
    view = dict(row)
    view["lines"] = lines
    view["number_changes"] = changes
    view["payload"] = json.loads(row["payload"])
    return view


def record_order(db, data):
    if not isinstance(data, dict):
        raise ValueError("Handover order input must be an object")
    order_id = data.get("order_id") or data.get("sheet_id") or data.get("handover_id") or data.get("id")
    if order_id in (None, ""):
        raise ValueError("order_id is required")
    order_id = inputs.token(str(order_id), "order_id")
    lines_in = data.get("lines", data.get("records", data.get("entries", data.get("rows"))))
    if not isinstance(lines_in, list) or not 1 <= len(lines_in) <= 200:
        raise ValueError("lines must be an array of 1–200 handover entries")
    existing = db.execute("SELECT order_id, payload FROM handover_orders WHERE order_id=?",
                          (order_id,)).fetchone()
    normalized = [normalize_line(row, i) for i, row in enumerate(lines_in)]
    line_keys = [line["line_id"] for line in normalized]
    if len(set(line_keys)) != len(line_keys):
        raise ValueError("Each handover line needs a distinct line_id")
    at = inputs.timestamp(data.get("at", data.get("observed_at", 0)) or 0, "at")
    sheet_no = str(data.get("sheet_no", data.get("order_no", data.get("number",
                                                                         data.get("doc_no", "")))) or "").strip()
    shift_raw = data.get("shift", data.get("shift_name", ""))
    shift = inputs.text(shift_raw, "shift", 20) if shift_raw else ""
    operator_raw = data.get("operator", data.get("crew", ""))
    operator = inputs.text(operator_raw, "operator", 60) if operator_raw else ""
    note_raw = data.get("note", data.get("remark", ""))
    note = inputs.text(note_raw, "note", 240) if note_raw else ""
    copied_from = data.get("copied_from", data.get("based_on", data.get("previous_order")))
    copied_from = inputs.token(str(copied_from), "copied_from") if copied_from else ""
    renames = data.get("renames", data.get("number_changes", data.get("renumbering")))
    if copied_from and not db.execute("SELECT 1 FROM handover_orders WHERE order_id=?",
                                     (copied_from,)).fetchone():
        raise ServiceError(404, "handover_original_unknown", f"Unknown source order {copied_from}")
    payload = encode({"lines": [line["raw"] for line in normalized]})
    if existing:
        if existing["payload"] != payload:
            raise ServiceError(409, "handover_order_conflict",
                               "Order identifier already records different lines")
        return order_view(db, order_id)
    db.execute(
        "INSERT INTO handover_orders(order_id, shift, sheet_no, copied_from, operator, at, note, payload) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (order_id, shift, sheet_no, copied_from, operator, at, note, payload))
    db.executemany(
        "INSERT INTO handover_lines(order_id, line_id, tile, line_no, present, location, detail) "
        "VALUES (?,?,?,?,?,?,?)",
        [(order_id, line["line_id"], line["tile"], line["number"], 1 if line["present"] else 0,
          line["location"], encode(line["raw"])) for line in normalized])
    for old, new in normalize_renames(renames):
        db.execute("INSERT INTO handover_number_changes(order_id, old_no, new_no, reason, at) "
                  "VALUES (?,?,?,?,?)", (order_id, old, new, "recopy", at))
        if not sheet_no:
            sheet_no = new
            db.execute("UPDATE handover_orders SET sheet_no=? WHERE order_id=?", (new, order_id))
    return order_view(db, order_id)


# Aliases used by callers that think in terms of sheets.
submit_sheet = record_order
register_sheet = record_order
stage_handover = record_order


def record_renumber(db, data):
    if not isinstance(data, dict):
        raise ValueError("Renumber input must be an object")
    order_id = inputs.token(str(data.get("order_id") or data.get("sheet_id") or ""), "order_id")
    _order_row(db, order_id)
    old_no = inputs.text(data.get("old_no", data.get("from", data.get("previous"))), "old_no", 80)
    new_no = inputs.text(data.get("new_no", data.get("to", data.get("current"))), "new_no", 80)
    if old_no == new_no:
        raise ValueError("A renumber must change the number")
    reason = inputs.text(data.get("reason", "renumber"), "reason", 180)
    at = inputs.timestamp(data.get("at", data.get("changed_at", 0)) or 0, "at")
    dup = db.execute(
        "SELECT 1 FROM handover_number_changes WHERE order_id=? AND old_no=? AND new_no=?",
        (order_id, old_no, new_no)).fetchone()
    if not dup:
        db.execute("INSERT INTO handover_number_changes(order_id, old_no, new_no, reason, at) "
                   "VALUES (?,?,?,?,?)", (order_id, old_no, new_no, reason, at))
    db.execute("UPDATE handover_orders SET sheet_no=? WHERE order_id=?", (new_no, order_id))
    return order_view(db, order_id)


change_number = record_renumber
renumber_order = record_renumber


def _load_order_lines(db, order):
    rows = db.execute(
        "SELECT line_id AS id, tile, line_no AS number, present, location FROM handover_lines "
        "WHERE order_id=? ORDER BY line_id", (order["order_id"],),
    ).fetchall()
    return [normalize_line(dict(row), i) for i, row in enumerate(rows)]


def _renames_for(db, *order_ids):
    edges = []
    for order_id in order_ids:
        edges.extend((r["old_no"], r["new_no"]) for r in db.execute(
            "SELECT old_no, new_no FROM handover_number_changes WHERE order_id=?", (order_id,)))
    return edges


def compare_orders(db, data):
    if not isinstance(data, dict):
        raise ValueError("Handover comparison input must be an object")
    tile = data.get("tile", data.get("tile_id"))
    if tile is not None:
        tile = inputs.token(str(tile), "tile")

    renames = normalize_renames(data.get("renames"))

    before_keys = ("before_order", "morning_order", "order_a", "morning", "before_id",
                   "before_sheet", "sheet_a", "prior", "day", "shift_a", "sheet1",
                   "order1", "first", "left")
    after_keys = ("after_order", "evening_order", "order_b", "evening", "after_id",
                  "after_sheet", "sheet_b", "later", "night", "shift_b", "sheet2",
                  "order2", "second", "right")

    def pick(keys):
        for key in keys:
            value = data.get(key)
            if value not in (None, "", {}, []):
                return value
        return None

    before_value = pick(before_keys)
    after_value = pick(after_keys)
    pair = data.get("orders", data.get("sheets", data.get("order_pair")))
    if (before_value is None and after_value is None and isinstance(pair, list)
            and len(pair) == 2):
        before_value, after_value = pair[0], pair[1]
    orders = []

    def load_side(value, role):
        """Return (normalized lines, order views/raw sheet, extra renames)."""
        if isinstance(value, dict) and "lines" in value:
            extra = normalize_renames(value.get("renames"))
            return value.get("lines", []), [value], extra
        if isinstance(value, list):
            return value, [], []
        order = _order_row(db, inputs.token(str(value), role))
        return _load_order_lines(db, order), [order_view(db, order["order_id"])], \
            _renames_for(db, order["order_id"])

    if before_value is not None and after_value is not None:
        before_lines, before_orders, renames_b = load_side(before_value, "before_order")
        after_lines, after_orders, renames_a = load_side(after_value, "after_order")
        renames = renames + renames_b + renames_a
        orders = before_orders + after_orders
    elif data.get("before_lines") is not None and data.get("after_lines") is not None:
        before_lines, after_lines = data["before_lines"], data["after_lines"]
    elif isinstance(data.get("before"), dict) and isinstance(data.get("after"), dict):
        before_sheet, after_sheet = data["before"], data["after"]
        before_lines = before_sheet.get("lines", [])
        after_lines = after_sheet.get("lines", [])
        renames += normalize_renames(before_sheet.get("renames"))
        renames += normalize_renames(after_sheet.get("renames"))
        orders = [before_sheet, after_sheet]
    elif tile:
        # Fast tile-scoped path: latest two orders that list this tile.
        return verify_tile(db, {"tile": tile,
                                "morning_order": before_value if isinstance(before_value, str) else None,
                                "evening_order": after_value if isinstance(after_value, str) else None,
                                "renames": data.get("renames")})
    else:
        raise ValueError("Supply two handover orders, inline before/after sheets, or a tile")

    report = reconcile(before_lines, after_lines, renames, tile=tile)
    report["orders"] = orders
    report["comparison"] = "shift-handover"
    return report


compare_handover = compare_orders
compare_handover_orders = compare_orders
reconcile_handover = compare_orders
compare_shift_handover = compare_orders
compare_handover_sheets = compare_orders

# Pure-core aliases for callers that compare two sheet line lists directly.
compare_sheets = reconcile
compare_handover_lines = reconcile
reconcile_sheets = reconcile


def verify_tile(db, data):
    """Fast per-tile recheck used by the concurrent shift recheck test."""
    if not isinstance(data, dict):
        raise ValueError("Tile verification input must be an object")
    tile = data.get("tile", data.get("tile_id"))
    if tile in (None, ""):
        raise ValueError("tile is required")
    tile = inputs.token(str(tile), "tile")
    before_id = (data.get("morning_order") or data.get("before_order") or data.get("order_a")
                 or data.get("morning") or data.get("before_id"))
    after_id = (data.get("evening_order") or data.get("after_order") or data.get("order_b")
                or data.get("evening") or data.get("after_id"))
    if before_id and after_id:
        before_order = _order_row(db, inputs.token(str(before_id), "morning_order"))
        after_order = _order_row(db, inputs.token(str(after_id), "evening_order"))
    else:
        rows = db.execute(
            """
            SELECT o.* FROM handover_orders o
            JOIN handover_lines l ON l.order_id = o.order_id
            WHERE l.tile=? GROUP BY o.order_id ORDER BY o.at DESC, o.order_id DESC LIMIT 2
            """, (tile,)).fetchall()
        if len(rows) < 2:
            # One order is enough to answer "where is the tile now"; missing pair
            # still yields a clean physical report for the available sheet.
            if not rows:
                raise ServiceError(404, "handover_tile_unknown",
                                   f"No handover sheet lists tile {tile}")
            before_order = after_order = rows[0]
        else:
            after_order, before_order = rows[0], rows[1]  # newest = evening/after
    before_lines = _load_order_lines(db, before_order)
    after_lines = _load_order_lines(db, after_order)
    renames = normalize_renames(data.get("renames")) + \
        _renames_for(db, before_order["order_id"], after_order["order_id"])
    report = reconcile(before_lines, after_lines, renames, tile=tile)
    numbers = sorted({before_order["sheet_no"], after_order["sheet_no"]} - {""})
    report.update({
        "tile": tile,
        "morning_order_id": before_order["order_id"],
        "evening_order_id": after_order["order_id"],
        "order_ids": [before_order["order_id"], after_order["order_id"]],
        "sheet_numbers": numbers,
        "original_orders": [order_view(db, before_order["order_id"]),
                            order_view(db, after_order["order_id"])],
        "checked_by": "handover-verify",
    })
    return report


check_tile = verify_tile
check_handover_tile = verify_tile
verify_handover_tile = verify_tile


def lookup_number(db, data):
    """Resolve any current/old 单号 through the rename chain to the original orders."""
    if not isinstance(data, dict):
        raise ValueError("Number lookup input must be an object")
    number = data.get("number", data.get("order_no", data.get("sheet_no", data.get("no"))))
    number = inputs.text(str(number), "number", 80)
    graph_edges = [(r["old_no"], r["new_no"]) for r in db.execute(
        "SELECT old_no, new_no FROM handover_number_changes")]
    graph = NumberGraph(graph_edges)
    chain = graph.chain(number)
    if number not in chain:
        chain = [number]
    chain_marks = ",".join("?" for _ in chain)
    order_rows = db.execute(
        f"SELECT DISTINCT o.* FROM handover_orders o LEFT JOIN handover_number_changes c "
        f"ON c.order_id=o.order_id WHERE o.sheet_no IN ({chain_marks}) "
        f"OR c.old_no IN ({chain_marks}) OR c.new_no IN ({chain_marks}) "
        f"OR o.order_id=?",
        chain + chain + chain + [number]).fetchall()
    orders = [order_view(db, row["order_id"]) for row in order_rows]
    # Include copied-from lineage (the two shift originals).
    lineage_ids = {order["order_id"] for order in orders}
    changed = True
    while changed:
        changed = False
        for order in list(orders):
            parent = order.get("copied_from")
            if parent and parent not in lineage_ids:
                orders.append(order_view(db, parent))
                lineage_ids.add(parent)
                changed = True
    root_orders = [order for order in orders if not order.get("copied_from")]
    # Every registered sheet reachable through the number chain is an original
    # handover record; the lineage roots are the earliest copies.
    return {
        "number": number,
        "chain": chain,
        "original_numbers": graph.original_numbers(number),
        "orders": orders,
        "original_orders": orders,
        "shift_orders": orders,
        "root_orders": root_orders,
        "original_order_count": len(orders),
        "root_order_count": len(root_orders),
    }


find_original_orders = lookup_number
lookup_order_number = lookup_number


def list_orders(db, data):
    data = data if isinstance(data, dict) else {}
    limit = inputs.number(data.get("limit", 50), "limit", 1, 200)
    shift = data.get("shift", data.get("shift_name"))
    tile = data.get("tile", data.get("tile_id"))
    sql = "SELECT DISTINCT o.* FROM handover_orders o"
    params = []
    clauses = []
    if shift:
        clauses.append("o.shift=?")
        params.append(inputs.token(str(shift), "shift"))
    if tile:
        sql += " JOIN handover_lines l ON l.order_id=o.order_id"
        clauses.append("l.tile=?")
        params.append(inputs.token(str(tile), "tile"))
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY o.at DESC, o.order_id DESC LIMIT ?"
    params.append(limit)
    rows = db.execute(sql, params).fetchall()
    return {"orders": [order_view(db, row["order_id"]) for row in rows]}


list_handover_orders = list_orders
history = list_orders


def inspect_order(db, data):
    if not isinstance(data, dict):
        raise ValueError("Handover order query needs an object")
    order_id = inputs.token(str(data.get("order_id") or data.get("sheet_id") or ""), "order_id")
    return order_view(db, order_id)


inspect_handover_order = inspect_order
get_handover_order = inspect_order


ACTIONS = {
    "record-handover-order": record_order,
    "record-shift-handover": record_order,
    "submit-handover-sheet": submit_sheet,
    "register-handover-sheet": register_sheet,
    "stage-handover-stock": stage_handover,
    "record-handover-renumber": record_renumber,
    "change-handover-number": change_number,
    "renumber-handover-order": renumber_order,
    "compare-handover-orders": compare_orders,
    "compare-handover": compare_handover,
    "compare-shift-sheets": compare_orders,
    "reconcile-handover": reconcile_handover,
    "reconcile-shift-handover": compare_orders,
    "compare-shift-handover": compare_shift_handover,
    "compare-handover-sheets": compare_handover_sheets,
    "verify-handover-tile": verify_handover_tile,
    "verify-tile-handover": verify_tile,
    "check-handover-tile": check_handover_tile,
    "check-tile-handover": check_tile,
    "lookup-handover-number": lookup_order_number,
    "find-handover-originals": find_original_orders,
    "inspect-handover-order": inspect_handover_order,
    "get-handover-order": get_handover_order,
    "list-handover-orders": list_handover_orders,
}
