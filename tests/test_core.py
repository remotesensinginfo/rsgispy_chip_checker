"""
Tests of the QGIS-free modules (dataset, config, burn). Run with
``python -m unittest discover tests`` (or pytest) in any Python with numpy
and GDAL.
"""

import json
import os
import tempfile
import unittest

import numpy as np

from rsgispy_chip_checker import burn
from rsgispy_chip_checker.config import default_config, load_config, save_config
from rsgispy_chip_checker.dataset import (
    ChipDataset,
    ChipDatasetError,
    LabelRecord,
    chip_number,
    find_dataset_root,
    first_unchecked,
    match_chip_text,
    next_with_status,
    read_id_list,
)

from fixtures import copy_dataset, remove_dataset, source_dataset

HAVE_DATA = source_dataset() is not None


def _rec(i, status):
    return LabelRecord(fid=i, label_id=f"c{i}_1", chip_id=f"c{i:05d}", status=status,
                       valid_start=None, valid_end=None, priority=None, label_path=None,
                       auto_label_path=None)


class ChipTextTests(unittest.TestCase):
    IDS = ["gmwchng_00000", "gmwchng_00042", "gmwchng_00420", "other_7"]

    def test_chip_number(self):
        self.assertEqual(chip_number("gmwchng_00042"), 42)
        self.assertEqual(chip_number("32750_40256_901248"), 901248)
        self.assertIsNone(chip_number("abc"))

    def test_match(self):
        self.assertEqual(match_chip_text("42", self.IDS), "gmwchng_00042")
        self.assertEqual(match_chip_text("00042", self.IDS), "gmwchng_00042")
        self.assertEqual(match_chip_text("gmwchng_00042", self.IDS), "gmwchng_00042")
        self.assertEqual(match_chip_text("GMWCHNG_00420", self.IDS), "gmwchng_00420")
        self.assertEqual(match_chip_text("0", self.IDS), "gmwchng_00000")
        self.assertEqual(match_chip_text("7", self.IDS), "other_7")
        self.assertIsNone(match_chip_text("999", self.IDS))
        self.assertIsNone(match_chip_text("", self.IDS))


class QueueTests(unittest.TestCase):
    def test_first_unchecked(self):
        recs = [_rec(0, "confirmed"), _rec(1, "rejected"), _rec(2, "unchecked")]
        self.assertEqual(first_unchecked(recs), 2)
        self.assertEqual(first_unchecked([_rec(0, "confirmed")]), 0)

    def test_next_with_status_wraps(self):
        recs = [_rec(0, "unchecked"), _rec(1, "confirmed"), _rec(2, "confirmed")]
        self.assertEqual(next_with_status(recs, 1), 0)
        self.assertIsNone(next_with_status([_rec(0, "confirmed")], 0))

    def test_read_id_list(self):
        with tempfile.TemporaryDirectory() as tmp:
            csv_path = os.path.join(tmp, "s.csv")
            with open(csv_path, "w", encoding="utf-8") as fh:
                fh.write("label_id,weight\na_1,1\nb_1,2\n")
            self.assertEqual(read_id_list(csv_path), ["a_1", "b_1"])
            txt = os.path.join(tmp, "s.txt")
            with open(txt, "w", encoding="utf-8") as fh:
                fh.write("x_1\n\ny_1\n")
            self.assertEqual(read_id_list(txt), ["x_1", "y_1"])


class BurnTests(unittest.TestCase):
    GT = (1000.0, 30.0, 0.0, 2000.0, 0.0, -30.0)

    def _square(self, r0, c0, r1, c1):
        """WKB of a square covering pixel rows r0..r1-1 and cols c0..c1-1."""
        x0, x1 = self.GT[0] + c0 * 30, self.GT[0] + c1 * 30
        y0, y1 = self.GT[3] - r0 * 30, self.GT[3] - r1 * 30
        from osgeo import ogr  # pylint: disable=import-outside-toplevel
        geom = ogr.CreateGeometryFromWkt(
            f"POLYGON(({x0} {y0},{x1} {y0},{x1} {y1},{x0} {y1},{x0} {y0}))")
        return bytes(geom.ExportToWkb())

    def test_burn_order_and_covered(self):
        auto = np.full((1, 10, 10), 255, dtype=np.uint8)
        edits = [
            {"edit_id": 2, "value": 3, "created": "2026-01-02T00:00:00Z",
             "wkb": self._square(0, 0, 5, 5)},
            {"edit_id": 1, "value": 1, "created": "2026-01-01T00:00:00Z",
             "wkb": self._square(0, 0, 10, 10)},
            {"edit_id": 3, "value": 7, "created": None, "wkb": self._square(9, 9, 10, 10)},
        ]
        arr, covered = burn.burn_edits(auto, self.GT, edits)
        # created order: no-created first (7), then 1 (whole chip, overwrites the 7), then 3.
        self.assertEqual(arr[0, 0, 0], 3)
        self.assertEqual(arr[0, 9, 9], 1)
        self.assertEqual(arr[0, 6, 6], 1)
        self.assertTrue(covered.all())

    def test_centre_rule_matches_rasterio(self):
        try:
            import rasterio.features  # pylint: disable=import-outside-toplevel
            import rasterio.transform  # pylint: disable=import-outside-toplevel
            from shapely import wkb as swkb  # pylint: disable=import-outside-toplevel
        except ImportError:
            self.skipTest("rasterio/shapely not installed")
        from osgeo import ogr  # pylint: disable=import-outside-toplevel
        geom = ogr.CreateGeometryFromWkt(
            "POLYGON((1010 1990,1250 1900,1200 1700,1040 1760,1010 1990))")
        wkb = bytes(geom.ExportToWkb())
        ours = burn.rasterize_wkb([wkb], (12, 12), self.GT)
        aff = rasterio.transform.Affine.from_gdal(*self.GT)
        theirs = rasterio.features.geometry_mask([swkb.loads(wkb)], out_shape=(12, 12),
                                                 transform=aff, invert=True)
        np.testing.assert_array_equal(ours, theirs)

    def test_connected_patch(self):
        band = np.zeros((6, 6), dtype=np.uint8)
        band[1, 1] = band[2, 2] = band[3, 3] = 1  # diagonal chain
        band[5, 0] = 1
        self.assertEqual(burn.connected_patch(band, 1, 1, 8).sum(), 3)
        self.assertEqual(burn.connected_patch(band, 1, 1, 4).sum(), 1)
        valid = np.ones_like(band, dtype=bool)
        valid[3, 3] = False
        self.assertEqual(burn.connected_patch(band, 1, 1, 8, valid=valid).sum(), 2)

    def test_polygonize_round_trip(self):
        mask = np.zeros((8, 8), dtype=bool)
        mask[2:5, 1:3] = True
        mask[6, 6] = True
        wkb = burn.polygonize_mask(mask, self.GT, densify=30)
        back = burn.rasterize_wkb([wkb], mask.shape, self.GT)
        np.testing.assert_array_equal(back, mask)
        self.assertIsNone(burn.polygonize_mask(np.zeros((3, 3), dtype=bool), self.GT))

    def test_edit_mask_rules(self):
        band = np.array([[0, 1, 2, 3]], dtype=np.uint8)
        rule = {"enabled": True, "rules": [{"values": [1], "classes": [1, 2]},
                                           {"values": [2], "classes": [8]}],
                "other_classes": [0], "require_values": []}
        np.testing.assert_array_equal(burn.allowed_mask(band, rule, 1), [[0, 1, 0, 0]])
        np.testing.assert_array_equal(burn.allowed_mask(band, rule, 8), [[0, 0, 1, 0]])
        np.testing.assert_array_equal(burn.allowed_mask(band, rule, 0), [[1, 0, 0, 1]])
        self.assertIsNone(burn.allowed_mask(band, rule, 255, special=[255]))
        np.testing.assert_array_equal(burn.required_mask(band, rule), [[0, 1, 1, 0]])
        self.assertEqual(burn.classes_at(band, rule, 0, 1, list(range(12))), [1, 2])
        self.assertEqual(burn.classes_at(band, rule, 0, 3, list(range(12))), [0])
        self.assertIsNone(burn.allowed_mask(band, {"enabled": False}, 1))

    def test_unlabelled(self):
        label = np.array([[[255, 255, 0, 255]]], dtype=np.uint8)
        covered = np.array([[False, True, False, False]])
        required = np.array([[True, True, True, False]])
        out = burn.unlabelled_mask(label, covered, required, [255])
        np.testing.assert_array_equal(out, [[True, False, False, False]])

    def test_array_sha256(self):
        arr = np.zeros((1, 2, 2), dtype=np.uint8)
        self.assertEqual(len(burn.array_sha256(arr)), 64)
        self.assertNotEqual(burn.array_sha256(arr), burn.array_sha256(arr.astype(np.uint16)))


@unittest.skipUnless(HAVE_DATA, "no test dataset (set CHIP_CHECKER_TEST_DATASET)")
class DatasetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = copy_dataset()
        cls.ds = ChipDataset(os.path.join(cls.root, "labels"))

    @classmethod
    def tearDownClass(cls):
        remove_dataset(cls.root)

    def test_root_from_subfolder(self):
        self.assertEqual(self.ds.root, os.path.abspath(self.root))
        with self.assertRaises(ChipDatasetError):
            find_dataset_root(tempfile.gettempdir())

    def test_labels_order(self):
        recs = self.ds.labels(self.ds.reviewable_targets()[0])
        self.assertGreater(len(recs), 0)
        keys = [((r.priority is None), -(r.priority or 0), r.chip_id) for r in recs]
        self.assertEqual(keys, sorted(keys))

    def test_input_path_and_chip(self):
        rec = self.ds.labels(self.ds.reviewable_targets()[0])[0]
        chip = self.ds.chip(rec.chip_id)
        self.assertEqual(chip.chip_id, rec.chip_id)
        name = next(iter(self.ds.inputs))
        path = self.ds.input_path(rec.chip_id, name)
        self.assertTrue(os.path.isfile(path))

    def test_config_round_trip(self):
        cfg = default_config(self.ds)
        self.assertTrue(cfg["presets"])
        cfg["label_opacity"] = 0.3
        path = save_config(self.ds, cfg)
        with open(path, encoding="utf-8") as fh:
            self.assertEqual(json.load(fh)["label_opacity"], 0.3)
        self.assertEqual(load_config(self.ds)["label_opacity"], 0.3)
        os.remove(path)


class NamedStepsTests(unittest.TestCase):
    def _make_dataset(self, root: str, steps_spec) -> str:
        import sqlite3  # pylint: disable=import-outside-toplevel

        spec = {
            "type": "rsgispy_chip_dataset",
            "id": "named_steps_test",
            "index": "chips.gpkg",
            "index_crs": "EPSG:4326",
            "inputs": {
                "landsat": {
                    "dtype": "uint16",
                    "nodata": 0,
                    "steps": steps_spec,
                    "bands": ["Blue", "Green", "Red"],
                }
            },
            "targets": {
                "cls": {
                    "task": "segmentation",
                    "nodata": 255,
                    "classes": [{"value": 1, "name": "change", "colour": "#ff0000"}],
                }
            },
        }
        with open(os.path.join(root, "dataset.json"), "w", encoding="utf-8") as fh:
            json.dump(spec, fh)
        con = sqlite3.connect(os.path.join(root, "chips.gpkg"))
        try:
            con.execute("CREATE TABLE chips (fid INTEGER PRIMARY KEY, chip_id TEXT)")
            con.execute(
                "CREATE TABLE chip_inputs (fid INTEGER PRIMARY KEY, chip_id TEXT, input TEXT, "
                "step INTEGER, variant INTEGER, acq_start TEXT, acq_end TEXT, path TEXT)"
            )
            con.execute("INSERT INTO chips (fid, chip_id) VALUES (1, 'c1')")
            n_steps = len(steps_spec) if isinstance(steps_spec, list) else int(steps_spec or 1)
            for s in range(max(1, n_steps)):
                con.execute(
                    "INSERT INTO chip_inputs (chip_id, input, step, variant, acq_start, acq_end, path) "
                    "VALUES (?, 'landsat', ?, 0, ?, ?, ?)",
                    ("c1", s, f"{1990 + s * 10}-01-01", f"{1990 + s * 10}-12-31",
                     f"inputs/landsat/c1_s{s}.tif"),
                )
            con.commit()
        finally:
            con.close()
        return root

    def test_named_steps_list_and_lookup(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._make_dataset(tmp, ["1990", "2000", "2025"])
            ds = ChipDataset(tmp)
            inp = ds.inputs["landsat"]
            self.assertEqual(inp.steps, 3)
            self.assertEqual(inp.step_names, ["1990", "2000", "2025"])
            self.assertEqual([b.name for b in inp.bands], ["Blue", "Green", "Red"])
            self.assertEqual(inp.step_index("1990"), 0)
            self.assertEqual(inp.step_index("2025"), 2)
            self.assertEqual(inp.step_index(1), 1)
            self.assertEqual(inp.step_index("1"), 1)
            self.assertIsNone(inp.step_index(None))
            with self.assertRaises(ChipDatasetError):
                inp.step_index("1985")
            with self.assertRaises(ChipDatasetError):
                inp.step_index(5)
            self.assertTrue(ds.input_path("c1", "landsat", step=2).endswith("c1_s2.tif"))
            self.assertTrue(ds.input_path("c1", "landsat", step="2025").endswith("c1_s2.tif"))
            row = ds.input_row("c1", "landsat", step="2000")
            self.assertEqual(row["step"], 1)
            cfg = default_config(ds)
            self.assertEqual(cfg["image"]["input"], "landsat")
            self.assertIsNone(cfg["image"]["step"])

    def test_integer_and_empty_steps(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._make_dataset(tmp, 3)
            ds = ChipDataset(tmp)
            inp = ds.inputs["landsat"]
            self.assertEqual(inp.steps, 3)
            self.assertEqual(inp.step_names, ["0", "1", "2"])
            self.assertEqual(inp.step_label(1), "1")
        with tempfile.TemporaryDirectory() as tmp:
            self._make_dataset(tmp, [])
            ds = ChipDataset(tmp)
            self.assertEqual(ds.inputs["landsat"].steps, 1)
            self.assertEqual(ds.inputs["landsat"].step_names, ["0"])


if __name__ == "__main__":
    unittest.main()
