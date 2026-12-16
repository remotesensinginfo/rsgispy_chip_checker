"""
Tests that need QGIS: the plugin opened on a copy of a chip dataset with a
stand-in iface. Run with QGIS's Python, e.g. on macOS::

    QT_QPA_PLATFORM=offscreen python -m unittest discover tests
"""

import os
import sqlite3
import sys
import unittest

import numpy as np

try:
    from qgis.core import QgsApplication, QgsPointXY, QgsProject
except ImportError:  # pragma: no cover
    QgsApplication = None

from fixtures import copy_dataset, remove_dataset, source_dataset

_APP = None


def setUpModule():  # noqa: N802
    global _APP  # pylint: disable=global-statement
    if QgsApplication is None or source_dataset() is None:
        return
    if QgsApplication.instance() is None:
        _APP = QgsApplication([], True)
        _APP.initQgis()


MASK = {"enabled": True, "input": "gmw", "band": "chng_2025",
        "rules": [{"values": [1], "classes": [1, 2, 3, 4, 5, 6, 7]},
                  {"values": [2], "classes": [8, 9, 10, 11]}],
        "other_classes": [0], "require_values": [1, 2]}


@unittest.skipIf(QgsApplication is None, "QGIS is not available")
@unittest.skipIf(source_dataset() is None, "no test dataset (set CHIP_CHECKER_TEST_DATASET)")
class PluginTests(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, os.path.dirname(__file__))
        from qgis_iface import FakeIface  # pylint: disable=import-outside-toplevel
        from rsgispy_chip_checker.plugin import ChipCheckerPlugin  # pylint: disable=import-outside-toplevel

        self.root = copy_dataset()
        self.iface = FakeIface()
        self.plugin = ChipCheckerPlugin(self.iface)
        self.plugin.initGui()
        self.plugin.open_dataset(os.path.join(self.root, "inputs"))
        self.sess = self.plugin.session
        self.uses_gmw = "gmw" in self.sess.ds.inputs and \
            "chng_driver" in self.sess.ds.targets

    def tearDown(self):
        self.plugin.unload()
        QgsProject.instance().clear()
        remove_dataset(self.root)

    def _sql(self, query, params=()):
        con = sqlite3.connect(os.path.join(self.root, "chips.gpkg"))
        try:
            return con.execute(query, params).fetchall()
        finally:
            con.close()

    def test_opens_first_unchecked_and_loads_layers(self):
        self.assertEqual(self.sess.current.status, "unchecked")
        grp = QgsProject.instance().layerTreeRoot().findGroup("Chip review")
        names = [n.name() for n in grp.children()]
        self.assertIn("Label (preview)", names)
        self.assertIn("Label edits", names)
        self.assertEqual(QgsProject.instance().crs().authid(), self.sess.state.chip.proj_code)

    def test_decision_logged_by_trigger(self):
        lid = self.sess.current.label_id
        self.plugin.cfg["unlabelled_accept"] = "allow"
        self.plugin.dock.notes_edit.setText("looks right")
        self.plugin.decide("confirmed")
        rows = self._sql(f'SELECT status, reviewer, review_notes, reviewed_at FROM '
                         f'"target_{self.sess.target_name}" WHERE label_id = ?', (lid,))
        self.assertEqual(rows[0][0], "confirmed")
        self.assertEqual(rows[0][2], "looks right")
        self.assertIsNotNone(rows[0][3])
        log = self._sql("SELECT old_status, new_status FROM review_log WHERE label_id = ?", (lid,))
        self.assertEqual(log, [("unchecked", "confirmed")])
        self.assertNotEqual(self.sess.current.label_id, lid)  # auto-advanced
        self.plugin.undo()
        self.assertEqual(self.sess.current.label_id, lid)
        self.assertEqual(self.sess.current.status, "unchecked")

    def test_block_accept_with_unlabelled(self):
        if not self.uses_gmw:
            self.skipTest("needs the GMW change-driver dataset")
        self.plugin.cfg["edit_mask"] = MASK
        self.sess.reload_current()
        self.assertGreater(self.sess.state.n_unlabelled, 0)
        self.plugin.cfg["unlabelled_accept"] = "block"
        lid = self.sess.current.label_id
        self.plugin.decide("confirmed")
        self.assertEqual(self.sess.current.label_id, lid)
        self.assertEqual(self.sess.current.status, "unchecked")

    def test_patch_fill_edit_attributes_and_mask(self):
        if not self.uses_gmw:
            self.skipTest("needs the GMW change-driver dataset")
        self.plugin.cfg["edit_mask"] = MASK
        self.plugin.cfg["patch_source"] = {"kind": "input", "input": "gmw", "band": "chng_2025"}
        self.sess.reload_current()
        state = self.sess.state
        before = state.n_unlabelled
        rows, cols = np.where(state.mask_band == 1)
        gt = state.transform
        pt = QgsPointXY(gt[0] + (cols[0] + 0.5) * gt[1], gt[3] + (rows[0] + 0.5) * gt[5])
        self.plugin.set_active_class(8)  # a gain class on a loss pixel: refused
        self.plugin.tools["patch"].fill_at(pt)
        self.assertEqual(self.sess.state.n_edits, 0)
        self.plugin.set_active_class(2)
        self.plugin.tools["patch"].fill_at(pt)
        self.assertEqual(self.sess.state.n_edits, 1)
        self.assertLess(self.sess.state.n_unlabelled, before)
        rows = self._sql("SELECT target, value, label_id, editor, created FROM label_edits")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][:3], (self.sess.target_name, 2.0, state.rec.label_id))
        self.assertTrue(rows[0][4].endswith("Z"))
        # the edit is stored in the index CRS (lon/lat)
        box = self._sql("SELECT minx, maxx FROM rtree_label_edits_geom")[0]
        self.assertTrue(-180 <= box[0] <= 180)
        self.plugin.undo()
        self.assertEqual(self.sess.state.n_edits, 0)

    def test_chip_box_and_filters(self):
        cid = self.sess.records[2].chip_id
        self.plugin.chip_box.setText(cid[-3:])
        self.plugin.goto_typed_chip()
        self.assertEqual(self.sess.current.chip_id, cid)
        self.plugin.filter_combo.setCurrentText("rejected")
        self.plugin.filter_changed()
        self.assertEqual(len(self.sess.records), 0)

    def test_presets_cycle(self):
        before = self.plugin.cfg.get("active_preset")
        self.plugin.cycle_preset()
        if len(self.plugin.cfg.get("presets", {})) > 1:
            self.assertNotEqual(self.plugin.cfg["active_preset"], before)
        self.assertTrue(os.path.isfile(os.path.join(self.root, "review", "chipreview.json")))


@unittest.skipIf(QgsApplication is None, "QGIS is not available")
class MultiStepPluginTests(unittest.TestCase):
    def setUp(self):
        import json  # pylint: disable=import-outside-toplevel
        import tempfile  # pylint: disable=import-outside-toplevel
        from osgeo import ogr, osr  # pylint: disable=import-outside-toplevel
        from rsgispy_chip_checker import burn  # pylint: disable=import-outside-toplevel
        sys.path.insert(0, os.path.dirname(__file__))
        from qgis_iface import FakeIface  # pylint: disable=import-outside-toplevel
        from rsgispy_chip_checker.plugin import ChipCheckerPlugin  # pylint: disable=import-outside-toplevel

        self.tmp = tempfile.TemporaryDirectory(prefix="chip_checker_multistep_")
        self.root = self.tmp.name
        os.makedirs(os.path.join(self.root, "inputs", "landsat"))
        os.makedirs(os.path.join(self.root, "labels", "cls", "auto"))

        spec = {
            "type": "rsgispy_chip_dataset",
            "id": "multistep_test",
            "index": "chips.gpkg",
            "index_crs": "EPSG:4326",
            "inputs": {
                "landsat": {
                    "dtype": "uint16",
                    "nodata": 0,
                    "steps": ["1990", "2000", "2025"],
                    "bands": [
                        {"name": "Blue", "common_name": "blue"},
                        {"name": "Green", "common_name": "green"},
                        {"name": "Red", "common_name": "red"},
                        {"name": "NIR", "common_name": "nir"},
                    ],
                }
            },
            "targets": {
                "cls": {
                    "task": "segmentation",
                    "nodata": 255,
                    "ignore_value": 255,
                    "classes": [{"value": 1, "name": "loss", "colour": "#e69f00"}],
                }
            },
        }
        with open(os.path.join(self.root, "dataset.json"), "w", encoding="utf-8") as fh:
            json.dump(spec, fh)

        gt = (500000.0, 30.0, 0.0, 1000000.0, 0.0, -30.0)
        wkt = burn.srs_wkt("EPSG:32632")
        for s in range(3):
            base = np.arange(1, 65, dtype=np.uint16).reshape(1, 8, 8)
            arr = np.repeat(base, 4, axis=0) + (s + 1) * 100
            burn.write_geotiff(
                os.path.join(self.root, "inputs", "landsat", f"c1_s{s}.tif"),
                arr, gt, wkt, 0,
            )
        lbl = np.full((1, 8, 8), 1, dtype=np.uint8)
        burn.write_geotiff(
            os.path.join(self.root, "labels", "cls", "auto", "c1_1.tif"),
            lbl, gt, wkt, 255,
        )

        gpkg_path = os.path.join(self.root, "chips.gpkg")
        drv = ogr.GetDriverByName("GPKG")
        ds_ogr = drv.CreateDataSource(gpkg_path)
        srs = osr.SpatialReference()
        srs.ImportFromEPSG(4326)
        poly = ogr.CreateGeometryFromWkt("POLYGON((9 9, 9.01 9, 9.01 9.01, 9 9.01, 9 9))")

        chips = ds_ogr.CreateLayer("chips", srs, ogr.wkbMultiPolygon)
        for name, ftype in (("chip_id", ogr.OFTString), ("proj_code", ogr.OFTString),
                            ("proj_xmin", ogr.OFTReal), ("proj_ymin", ogr.OFTReal),
                            ("proj_xmax", ogr.OFTReal), ("proj_ymax", ogr.OFTReal),
                            ("width", ogr.OFTInteger), ("height", ogr.OFTInteger),
                            ("active", ogr.OFTInteger)):
            chips.CreateField(ogr.FieldDefn(name, ftype))
        feat = ogr.Feature(chips.GetLayerDefn())
        feat.SetGeometry(ogr.ForceToMultiPolygon(poly))
        for k, v in (("chip_id", "c1"), ("proj_code", "EPSG:32632"),
                     ("proj_xmin", 500000.0), ("proj_ymin", 999760.0),
                     ("proj_xmax", 500240.0), ("proj_ymax", 1000000.0),
                     ("width", 8), ("height", 8), ("active", 1)):
            feat.SetField(k, v)
        chips.CreateFeature(feat)

        tgt = ds_ogr.CreateLayer("target_cls", srs, ogr.wkbMultiPolygon)
        for name, ftype in (("label_id", ogr.OFTString), ("chip_id", ogr.OFTString),
                            ("status", ogr.OFTString), ("valid_start", ogr.OFTString),
                            ("valid_end", ogr.OFTString), ("priority", ogr.OFTReal),
                            ("label_path", ogr.OFTString), ("auto_label_path", ogr.OFTString)):
            tgt.CreateField(ogr.FieldDefn(name, ftype))
        feat = ogr.Feature(tgt.GetLayerDefn())
        feat.SetGeometry(ogr.ForceToMultiPolygon(poly))
        for k, v in (("label_id", "c1_1"), ("chip_id", "c1"), ("status", "unchecked"),
                     ("valid_start", "1985-01-01"), ("valid_end", "2025-12-31"),
                     ("label_path", "labels/cls/auto/c1_1.tif"),
                     ("auto_label_path", "labels/cls/auto/c1_1.tif")):
            feat.SetField(k, v)
        tgt.CreateFeature(feat)

        edits = ds_ogr.CreateLayer("label_edits", srs, ogr.wkbMultiPolygon)
        for name, ftype in (("target", ogr.OFTString), ("value", ogr.OFTReal),
                            ("label_id", ogr.OFTString), ("valid_start", ogr.OFTString),
                            ("valid_end", ogr.OFTString), ("editor", ogr.OFTString),
                            ("created", ogr.OFTString)):
            edits.CreateField(ogr.FieldDefn(name, ftype))
        ds_ogr = None

        con = sqlite3.connect(gpkg_path)
        try:
            con.execute(
                "CREATE TABLE chip_inputs (fid INTEGER PRIMARY KEY, chip_id TEXT, input TEXT, "
                "step INTEGER, variant INTEGER, acq_start TEXT, acq_end TEXT, path TEXT)"
            )
            for s, year in enumerate((1990, 2000, 2025)):
                con.execute(
                    "INSERT INTO chip_inputs (chip_id, input, step, variant, acq_start, acq_end, path) "
                    "VALUES ('c1', 'landsat', ?, 0, ?, ?, ?)",
                    (s, f"{year}-01-01", f"{year}-12-31", f"inputs/landsat/c1_s{s}.tif"),
                )
            con.commit()
        finally:
            con.close()

        self.iface = FakeIface()
        self.plugin = ChipCheckerPlugin(self.iface)
        self.plugin.initGui()
        self.plugin.open_dataset(self.root)

    def tearDown(self):
        self.plugin.unload()
        QgsProject.instance().clear()
        self.tmp.cleanup()

    def test_named_steps_display_switching_and_settings(self):
        from rsgispy_chip_checker.ui.settings_dialog import SettingsDialog  # pylint: disable=import-outside-toplevel

        dock = self.plugin.dock
        self.assertFalse(dock.step_combo.isHidden())
        items = [dock.step_combo.itemText(i) for i in range(dock.step_combo.count())]
        self.assertEqual(items, ["auto (label period)", "1990 (step 0)", "2000 (step 1)",
                                 "2025 (step 2)"])
        self.assertEqual(self.plugin.session.state.image_step, 0)
        self.assertEqual(self.plugin.layers.layers["image"].name(), "landsat (1990) c1")

        self.plugin.apply_step(2)
        self.assertEqual(self.plugin.cfg["image"]["step"], 2)
        self.assertEqual(self.plugin.session.state.image_step, 2)
        self.assertTrue(self.plugin.session.state.image_path.endswith("c1_s2.tif"))
        self.assertEqual(self.plugin.layers.layers["image"].name(), "landsat (2025) c1")
        self.assertEqual(dock.step_combo.currentData(), 2)

        # Cycling band presets keeps the chosen step when the preset has step=None
        self.plugin.cycle_preset()
        self.assertEqual(self.plugin.cfg["image"]["step"], 2)
        self.assertEqual(self.plugin.session.state.image_step, 2)

        dlg = SettingsDialog(self.plugin.ds, self.plugin.cfg, "tester")
        self.assertEqual(dlg.step_combo.currentData(), 2)
        dlg.step_combo.setCurrentIndex(dlg.step_combo.findData(1))
        dlg._accept()
        self.assertEqual(dlg.cfg["image"]["step"], 1)


if __name__ == "__main__":
    unittest.main()
