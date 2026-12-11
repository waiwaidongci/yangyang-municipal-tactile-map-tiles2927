"""Place scale-consistent tactile map tiles with complementary seams and traceable lots."""
from . import diagnostics as diag, inventory as fields

REQUIRED = ("scale", "cells", "material")
OPTIONAL = ("limit",)
SIDES = ("north", "east", "south", "west")
NEIGHBORS = ((0, -1), (1, 0), (0, 1), (-1, 0))
ASSET = ("id", "kind", "lot", "scale", "material", "ports", "wear")


def ports(value):
    fields.fields(value, SIDES)
    return tuple(fields.token(value[side], side).lower() for side in SIDES)


def asset(data):
    fields.fields(data, ASSET)
    kind = data["kind"]
    if kind not in ("crossing", "walkway", "entry", "boundary", "plaza"):
        raise ValueError("Unsupported tactile map symbol")
    return {key: fields.token(data[key], key).lower() if key in ("lot", "material") else fields.token(data[key], key)
            for key in ("id", "lot", "material")} | {
        "kind": kind, "scale": fields.number(data["scale"], "scale", 50, 2000), "ports": list(ports(data["ports"])),
        "wear": fields.number(data["wear"], "wear", 0, 10)}


def measurement(data):
    fields.fields(data, ("event", "kind"), ("tile", "lot", "embargo", "available", "measured_scale", "measured_material"))
    event = fields.token(data["event"], "event")
    if data["kind"] == "lot":
        fields.fields(data, ("event", "kind", "lot", "embargo"))
        return {"event": event, "kind": "lot", "lot": fields.token(data["lot"], "lot").lower(),
                "embargo": fields.boolean(data["embargo"], "embargo")}
    fields.fields(data, ("event", "kind", "tile", "available", "measured_scale", "measured_material"))
    if data["kind"] != "tile":
        raise ValueError("Observation must be a tile check or a lot restriction")
    return {"event": event, "kind": "tile", "tile": fields.token(data["tile"], "tile"),
            "available": fields.boolean(data["available"], "available"),
            "measured_scale": fields.number(data["measured_scale"], "measured_scale", 50, 2000),
            "measured_material": fields.token(data["measured_material"], "measured_material").lower()}


def analyze(catalog, rows):
    blocked = {row["lot"] for row in rows if row["kind"] == "lot" and row["embargo"]}
    findings, seen = [], set()
    for row in rows:
        event = row["event"]
        subject = row.get("tile", row.get("lot"))
        key = row["kind"], subject
        if key in seen:
            findings.append(diag.finding("duplicate_inspection", event, 1, {"subject": subject}))
            continue
        seen.add(key)
        if row["kind"] == "lot":
            continue
        source = catalog.get(subject)
        if source is None:
            findings.append(diag.finding("unknown_tile", event, 1, {"tile": subject}))
            continue
        difference = abs(source["scale"] - row["measured_scale"])
        if difference:
            findings.append(diag.finding("scale_reconciliation", event, difference, {"declared": source["scale"], "measured": row["measured_scale"]}))
        if source["material"] != row["measured_material"]:
            findings.append(diag.finding("material_reconciliation", event, 1, {"lot": source["lot"], "measured": row["measured_material"]}))
        if row["available"] and source["lot"] in blocked:
            findings.append(diag.finding("embargo_stock_listed", event, 1, {"lot": source["lot"], "tile": subject}))
    return findings


def query(data):
    raw = data["cells"]
    if not isinstance(raw, list) or not 1 <= len(raw) <= 5:
        raise ValueError("Choose 1–5 map cells")
    cells, seen = [], set()
    for row in raw:
        fields.fields(row, ("cell", "x", "y", "kind"), ("fixed_ports",))
        x, y = (fields.number(row[key], key, 0, 8) for key in ("x", "y"))
        key = fields.token(row["cell"], "cell")
        if (x, y) in seen or any(item["cell"] == key for item in cells):
            raise ValueError("Each cell needs unique coordinates and identifier")
        seen.add((x, y))
        fixed = row.get("fixed_ports", {})
        fields.fields(fixed, (), SIDES)
        cells.append({"cell": key, "x": x, "y": y, "kind": fields.token(row["kind"], "kind").lower(),
                      "fixed_ports": {SIDES.index(side): fields.token(mark, side).lower() for side, mark in fixed.items()}})
    return {"cells": cells, "scale": fields.number(data["scale"], "scale", 50, 2000),
            "material": fields.token(data["material"], "material").lower(),
            "limit": fields.number(data.get("limit", 4), "limit", 1, 8)}


def rotated(tile):
    used = set()
    values = tuple(tile["ports"])
    for offset in range(4):
        changed = values[-offset:] + values[:-offset]
        if changed not in used:
            used.add(changed)
            yield offset, changed


def candidate_sets(catalog, rows, request):
    available = {row["tile"] for row in rows if row["kind"] == "tile" and row["available"]}
    lots = {row["lot"] for row in rows if row["kind"] == "lot" and row["embargo"]}
    options = {}
    for cell in request["cells"]:
        choices = []
        for key in sorted(available):
            tile = catalog.get(key)
            if not tile or tile["lot"] in lots or (tile["scale"], tile["material"], tile["kind"]) != (request["scale"], request["material"], cell["kind"]):
                continue
            for turns, edges in rotated(tile):
                if all(edges[i] == mark for i, mark in cell["fixed_ports"].items()):
                    choices.append((tile, turns, edges))
        options[(cell["x"], cell["y"])] = choices
    return options


def rank(catalog, rows, request, at):
    choices = candidate_sets(catalog, rows, request)
    seen = {}
    used = set()
    best = []
    labels = {(cell["x"], cell["y"]): cell["cell"] for cell in request["cells"]}

    def allowed(position, turns):
        x, y = position
        for side, (dx, dy) in enumerate(NEIGHBORS):
            adjacent = seen.get((x + dx, y + dy))
            if adjacent and turns[side] != adjacent[2][(side + 2) % 4]:
                return False
        return True

    def solve(cost):
        if len(best) == request["limit"] and cost > -best[-1]["score"]:
            return
        if len(seen) == len(choices):
            layout = {labels[pos]: {"tile": item[0]["id"], "rotation": item[1] * 90, "seams": list(item[2]),
                                    "lot": item[0]["lot"]} for pos, item in sorted(seen.items())}
            identity = "+".join(f"{tile['tile']}:{tile['rotation']}" for _, tile in sorted(layout.items()))
            best.append({"id": identity, "score": -cost, "layout": layout, "scale": request["scale"], "material": request["material"]})
            best.sort(key=lambda item: (-item["score"], item["id"]))
            del best[request["limit"]:]
            return
        pool = {pos: [item for item in options if item[0]["id"] not in used and allowed(pos, item[2])]
                for pos, options in choices.items() if pos not in seen}
        position = min(pool, key=lambda pos: (len(pool[pos]), pos))
        for item in pool[position]:
            seen[position] = item
            used.add(item[0]["id"])
            solve(cost + item[0]["wear"] * 4 + min(item[1], 4 - item[1]))
            used.remove(item[0]["id"])
            del seen[position]
    solve(0)
    return best
