"""Exercise reusable map-piece constraints and inventory reconciliation."""
from service.domain import tile_layout
from tests.test_domain_workflow import Workbench


class TileTests(Workbench):
    def setUp(self):
        super().setUp()
        self.catalog = {row["id"]: tile_layout.asset(row) for row in self.inventory["rows"][:-1]}
        self.rows = [tile_layout.measurement(row) for row in self.initial["measurements"]]
        self.request = {key: self.steps[3]["data"][key] for key in tile_layout.REQUIRED}
        self.query = tile_layout.query(self.request)

    def test_seams_join_matching_scale_and_material(self):
        top = tile_layout.rank(self.catalog, self.rows, self.query, self.at)[0]
        a, b = (top["layout"][key] for key in ("a", "b"))
        self.assertEqual(a["seams"][1], b["seams"][3])
        self.assertEqual(top["id"], "entry-amber:0+walk-amber:0")

    def test_mismatched_required_outer_edges_can_break_layout(self):
        self.query["cells"][0]["fixed_ports"][0] = "notched"
        self.assertEqual(tile_layout.rank(self.catalog, self.rows, self.query, self.at), [])

    def test_blocked_batch_cannot_return_even_when_marked_available(self):
        scans = [row | {"available": True} if row.get("tile") == "entry-ash" else row for row in self.rows]
        self.assertIn("embargo_stock_listed", {item["rule"] for item in tile_layout.analyze(self.catalog, scans)})
        candidates = tile_layout.candidate_sets(self.catalog, scans, self.query)
        self.assertTrue(all(row["id"] != "entry-ash" for items in candidates.values() for row, _, _ in items))

    def test_symmetric_piece_rotation_collapses_equivalent_candidates(self):
        tile = self.catalog["entry-amber"] | {"ports": ["wall"] * 4}
        self.assertEqual(list(tile_layout.rotated(tile)), [(0, ("wall",) * 4)])

    def test_duplicate_coordinates_fail_query(self):
        first, second = self.request["cells"]
        with self.assertRaisesRegex(ValueError, "unique coordinates"):
            tile_layout.query(self.request | {"cells": [first, second | {"x": first["x"]}]})

    def test_measured_scale_residual_has_units(self):
        measured = self.rows[0] | {"measured_scale": 270}
        finding = tile_layout.analyze(self.catalog, [measured])[0]
        self.assertEqual((finding["rule"], finding["residual"]), ("scale_reconciliation", 20))
