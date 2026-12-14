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


if __name__ == "__main__":
    unittest.main()
