"""
Checks that the plugin's preview burn gives the same label as rsgispy's
``apply_label_edits``. Needs rsgispy (not QGIS): edits are written with OGR.
"""

import os
import unittest

import numpy as np

from rsgispy_chip_checker import burn
from rsgispy_chip_checker.dataset import ChipDataset

from fixtures import copy_dataset, remove_dataset, source_dataset

try:
    import rsgispy.ml.chips as rchips
except ImportError:  # pragma: no cover
    rchips = None


@unittest.skipIf(rchips is None, "rsgispy is not installed")
@unittest.skipIf(source_dataset() is None, "no test dataset (set CHIP_CHECKER_TEST_DATASET)")
class ApplyEditsTests(unittest.TestCase):
    def test_preview_equals_apply_label_edits(self):
        from osgeo import ogr, osr  # pylint: disable=import-outside-toplevel

        root = copy_dataset(3)
        try:
            ds = ChipDataset(root)
            target = ds.reviewable_targets()[0]
            tinfo = ds.targets[target]
            if not tinfo.is_editable:
                self.skipTest("target is not a segmentation target")
            rec = ds.labels(target)[0]
            auto = burn.RasterChip(ds.resolve(rec.auto_label_path))
            values = [c.value for c in tinfo.classes][:3]
            height, width = auto.shape
            # three overlapping edits, drawn in the chip CRS, stored in the index CRS
            masks = []
            for i, val in enumerate(values):
                mask = np.zeros((height, width), dtype=bool)
                mask[20 + 15 * i:120 + 15 * i, 30 + 20 * i:110 + 20 * i] = True
                masks.append((val, burn.polygonize_mask(mask, auto.transform,
                                                        densify=auto.transform[1])))
            chip_srs = osr.SpatialReference()
            chip_srs.ImportFromWkt(auto.wkt)
            idx_srs = osr.SpatialReference()
            idx_srs.SetFromUserInput(ds.index_crs)
            for srs in (chip_srs, idx_srs):
                srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
            xform = osr.CoordinateTransformation(chip_srs, idx_srs)
            gpkg = ogr.Open(ds.index_path, 1)
            lyr = gpkg.GetLayerByName("label_edits")
            for i, (val, wkb) in enumerate(masks):
                geom = ogr.CreateGeometryFromWkb(wkb)
                geom.Transform(xform)
                feat = ogr.Feature(lyr.GetLayerDefn())
                feat.SetGeometry(geom)
                feat.SetField("target", target)
                feat.SetField("value", float(val))
                feat.SetField("label_id", rec.label_id)
                feat.SetField("created", f"2026-01-0{i + 1}T00:00:00.000000Z")
                lyr.CreateFeature(feat)
            gpkg = None
            # what the plugin does: read the edits back, transform to the chip CRS, burn
            back = osr.CoordinateTransformation(idx_srs, chip_srs)
            gpkg = ogr.Open(ds.index_path)
            edits = []
            for feat in gpkg.GetLayerByName("label_edits"):
                geom = feat.GetGeometryRef().Clone()
                geom.Transform(back)
                edits.append({"edit_id": feat.GetFID(), "value": feat.GetField("value"),
                              "created": feat.GetField("created"),
                              "wkb": bytes(geom.ExportToWkb())})
            gpkg = None
            preview, _ = burn.burn_edits(auto.data, auto.transform, edits)
            changed = rchips.apply_label_edits(root, target, use_pbar=False)
            self.assertEqual(changed, [rec.label_id])
            final = burn.RasterChip(os.path.join(root, "labels", target, "final",
                                                 f"{rec.label_id}.tif"))
            np.testing.assert_array_equal(preview, final.data)
        finally:
            remove_dataset(root)


if __name__ == "__main__":
    unittest.main()
