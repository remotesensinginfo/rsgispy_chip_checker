"""
The "Chip review" layer group: created once, its raster layers replaced in
place for each chip (keeping position and visibility), its vector layers
re-filtered with subset strings.
"""

import os
import shutil
import tempfile
import urllib.parse
from typing import Any, Dict, List, Optional

import numpy as np
from qgis.core import (
    QgsCoordinateTransform,
    QgsLayerTreeGroup,
    QgsMapLayer,
    QgsProject,
    QgsRasterLayer,
    QgsRectangle,
    QgsVectorLayer,
)

from . import burn, renderers
from .config import palette_for
from .session import ChipState, ReviewSession

GROUP_NAME = "Chip review"

# Roles from top to bottom of the group.
ROLE_ORDER = ["outline", "edits", "unlabelled", "preview", "current", "auto", "overlays",
              "image", "basemap"]


class ChipLayers:
    """Owns the layers of the review group."""

    def __init__(self, iface: Any, session: ReviewSession):
        self.iface = iface
        self.session = session
        self.project = QgsProject.instance()
        self.layers: Dict[str, QgsMapLayer] = {}
        self.overlay_layers: List[QgsMapLayer] = []
        self._new_overlays: List[QgsMapLayer] = []
        self.legend: List[Any] = []
        self.tmpdir = tempfile.mkdtemp(prefix="chip_checker_")
        self._tmp_n = 0
        self._label_visible = True
        self._group: Optional[QgsLayerTreeGroup] = None
        self._stats_cache: Dict[str, Dict[int, Any]] = {}

    # ------------------------------------------------------------------
    # Group and nodes
    # ------------------------------------------------------------------
    @property
    def group(self) -> QgsLayerTreeGroup:
        root = self.project.layerTreeRoot()
        if self._group is None or root.findGroup(GROUP_NAME) is None:
            grp = root.findGroup(GROUP_NAME)
            if grp is None:
                grp = root.insertGroup(0, GROUP_NAME)
            self._group = grp
        return self._group

    def _index_for(self, role: str) -> int:
        """Position in the group for a new layer of a role."""
        rank = ROLE_ORDER.index(role if role in ROLE_ORDER else "overlays")
        idx = 0
        for child in self.group.children():
            lid = child.layerId() if hasattr(child, "layerId") else None
            crole = self._role_of(lid)
            if crole is not None and ROLE_ORDER.index(crole) <= rank:
                idx += 1
        return idx

    def _role_of(self, layer_id: Optional[str]) -> Optional[str]:
        if layer_id is None:
            return None
        for role, lyr in self.layers.items():
            if lyr is not None and lyr.id() == layer_id:
                return role
        for lyr in self.overlay_layers + self._new_overlays:
            if self._alive(lyr) and lyr.id() == layer_id:
                return "overlays"
        return None

    def _place(self, role: str, layer: QgsMapLayer, old: Optional[QgsMapLayer],
               visible_default: bool = True) -> None:
        """Insert a layer where the old one was (keeping its visibility)."""
        grp = self.group
        visible = visible_default
        idx = None
        if old is not None and self._alive(old):
            node = grp.findLayer(old.id())
            if node is not None:
                visible = node.isVisible()
                idx = grp.children().index(node)
        self.project.addMapLayer(layer, False)
        if idx is None:
            idx = self._index_for(role)
        node = grp.insertLayer(idx, layer)
        node.setItemVisibilityChecked(visible)
        node.setExpanded(False)
        if old is not None and self._alive(old):
            self.project.removeMapLayer(old.id())

    def _alive(self, layer: QgsMapLayer) -> bool:
        try:
            return self.project.mapLayer(layer.id()) is not None
        except RuntimeError:
            return False

    def set_role_visible(self, role: str, visible: bool) -> None:
        lyr = self.layers.get(role)
        if lyr is not None and self._alive(lyr):
            node = self.group.findLayer(lyr.id())
            if node is not None:
                node.setItemVisibilityChecked(visible)

    def role_visible(self, role: str) -> bool:
        lyr = self.layers.get(role)
        if lyr is None or not self._alive(lyr):
            return False
        node = self.group.findLayer(lyr.id())
        return bool(node and node.isVisible())

    def remove_all(self) -> None:
        root = self.project.layerTreeRoot()
        grp = root.findGroup(GROUP_NAME)
        ids = [lyr.id() for lyr in list(self.layers.values()) + self.overlay_layers
               if lyr is not None and self._alive(lyr)]
        if ids:
            self.project.removeMapLayers(ids)
        if grp is not None:
            root.removeChildNode(grp)
        self.layers = {}
        self.overlay_layers = []
        self._group = None
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    # ------------------------------------------------------------------
    # Vector layers (once per session)
    # ------------------------------------------------------------------
    def ensure_vectors(self) -> None:
        sess = self.session
        cfg = sess.cfg
        ds = sess.ds
        if "edits" not in self.layers and sess.edits_layer is not None and sess.target.is_editable:
            # A display layer of its own: the session's writer layer is never
            # owned by the project, so removing this one cannot break writes.
            lyr = QgsVectorLayer(f"{ds.index_path}|layername=label_edits", "Label edits", "ogr")
            if lyr.isValid():
                renderers.edits_style(lyr, sess.target)
                self._place("edits", lyr, None)
                self.layers["edits"] = lyr
                self._edit_defaults(lyr)
                lyr.afterCommitChanges.connect(sess.update_preview)
        if "outline" not in self.layers and cfg.get("show_chip_boundary", True):
            lyr = QgsVectorLayer(f"{ds.index_path}|layername=chips", "Chip boundary", "ogr")
            if lyr.isValid():
                renderers.outline_style(lyr)
                lyr.setReadOnly(True)
                self._place("outline", lyr, None)
                self.layers["outline"] = lyr
        self.update_basemap()

    def _edit_defaults(self, layer: QgsVectorLayer) -> None:
        """Default values so edits digitised with QGIS's own tools are complete too."""
        from qgis.core import QgsDefaultValue, QgsEditFormConfig  # pylint: disable=import-outside-toplevel

        defaults = {
            "target": f"'{self.session.target_name}'",
            "label_id": "@chip_checker_label_id",
            "value": "@chip_checker_class",
            "editor": "@chip_checker_reviewer",
            "created": "format_date(now(), 'yyyy-MM-dd''T''HH:mm:ss')",
        }
        for name, expr in defaults.items():
            idx = layer.fields().indexOf(name)
            if idx >= 0:
                layer.setDefaultValueDefinition(idx, QgsDefaultValue(expr))
        conf = layer.editFormConfig()
        try:
            conf.setSuppress(QgsEditFormConfig.SuppressOn)
        except AttributeError:  # QGIS 4 scoped enum
            from qgis.core import Qgis  # pylint: disable=import-outside-toplevel
            conf.setSuppress(Qgis.AttributeFormSuppression.On)
        layer.setEditFormConfig(conf)

    def update_basemap(self) -> None:
        bmap = self.session.cfg.get("basemap", {})
        old = self.layers.get("basemap")
        if not bmap.get("enabled") or not bmap.get("url"):
            if old is not None and self._alive(old):
                self.project.removeMapLayer(old.id())
            self.layers.pop("basemap", None)
            return
        url = urllib.parse.quote(bmap["url"], safe=":/{}?=&")
        uri = f"type=xyz&url={url}&zmax={int(bmap.get('zmax', 19))}&zmin=0"
        if old is not None and self._alive(old) and old.source() == uri:
            return
        lyr = QgsRasterLayer(uri, bmap.get("name") or "Basemap", "wms")
        if lyr.isValid():
            self._place("basemap", lyr, old)
            self.layers["basemap"] = lyr

    # ------------------------------------------------------------------
    # Per chip
    # ------------------------------------------------------------------
    def load_chip(self, zoom: bool = True) -> None:
        sess = self.session
        state = sess.state
        if state is None:
            return
        self.ensure_vectors()
        self._set_variables(state)
        self._load_image(state)
        self._load_overlays(state)
        self._load_labels(state)
        self.update_preview()
        rec = state.rec
        if "edits" in self.layers:
            lid = rec.label_id.replace("'", "''")
            tgt = sess.target_name.replace("'", "''")
            self.layers["edits"].setSubsetString(
                f"\"target\" = '{tgt}' AND (\"label_id\" = '{lid}' OR \"label_id\" IS NULL)")
        if "outline" in self.layers:
            cid = rec.chip_id.replace("'", "''")
            self.layers["outline"].setSubsetString(f"\"chip_id\" = '{cid}'")
        if zoom:
            self.zoom_to_chip()

    def _set_variables(self, state: ChipState) -> None:
        from qgis.core import QgsExpressionContextUtils  # pylint: disable=import-outside-toplevel

        QgsExpressionContextUtils.setProjectVariable(self.project, "chip_checker_label_id",
                                                     state.rec.label_id)
        QgsExpressionContextUtils.setProjectVariable(self.project, "chip_checker_reviewer",
                                                     self.session.reviewer)

    def set_class_variable(self, value: Optional[float]) -> None:
        from qgis.core import QgsExpressionContextUtils  # pylint: disable=import-outside-toplevel

        QgsExpressionContextUtils.setProjectVariable(self.project, "chip_checker_class", value)

    def zoom_to_chip(self) -> None:
        state = self.session.state
        if state is None:
            return
        canvas = self.iface.mapCanvas()
        crs = state.crs
        if self.project.crs() != crs:
            self.project.setCrs(crs)
        chip = state.chip
        rect = QgsRectangle(chip.xmin, chip.ymin, chip.xmax, chip.ymax)
        canvas_crs = canvas.mapSettings().destinationCrs()
        if canvas_crs != crs:
            rect = QgsCoordinateTransform(crs, canvas_crs, self.project).transformBoundingBox(rect)
        margin = float(self.session.cfg.get("zoom_margin", 0.05))
        rect.scale(1.0 + 2.0 * margin)
        canvas.setExtent(rect)
        canvas.refresh()

    def _raster(self, path: str, name: str) -> Optional[QgsRasterLayer]:
        lyr = QgsRasterLayer(path, name, "gdal")
        return lyr if lyr.isValid() else None

    def _image_ranges(self, path: str, bands: List[int]) -> List[Any]:
        cfg = self.session.cfg
        img = cfg.get("image", {})
        stretch = img.get("stretch", {})
        mode = stretch.get("mode", "per_chip")
        inp = self.session.ds.inputs.get(img.get("input"))
        nodata = inp.nodata if inp else None
        low, high = float(stretch.get("low", 2)), float(stretch.get("high", 98))
        if mode == "fixed" and stretch.get("min") and stretch.get("max"):
            mins, maxs = stretch["min"], stretch["max"]
            return [(float(mins[i % len(mins)]), float(maxs[i % len(maxs)]))
                    for i in range(len(bands))]
        if mode == "dataset":
            stats = cfg.get("dataset_stats", {}).get(img.get("input"), {})
            key = f"{low:g}-{high:g}"
            vals = stats.get(key, {})
            if all(str(b) in vals for b in bands):
                return [tuple(vals[str(b)]) for b in bands]
        chip = self.session.cache.get(path)
        return [burn.percentile_range(chip.band(b), nodata, low, high) for b in bands]

    def _load_image(self, state: ChipState) -> None:
        cfg = self.session.cfg
        img = cfg.get("image", {})
        old = self.layers.get("image")
        if not state.image_path:
            return
        inp = self.session.ds.inputs.get(img.get("input"))
        name = f"{img.get('input')} {state.rec.chip_id}"
        if inp is not None and inp.steps > 1 and state.image_step is not None:
            name = f"{img.get('input')} ({inp.step_name(int(state.image_step))}) {state.rec.chip_id}"
        lyr = self._raster(state.image_path, name)
        if lyr is None or inp is None:
            return
        bands = [inp.band_index(b) for b in img.get("bands") or [1]]
        ranges = self._image_ranges(state.image_path, bands)
        if len(bands) >= 3:
            renderers.multiband(lyr, bands[:3], ranges[:3])
        else:
            renderers.grey(lyr, bands[0], *ranges[0])
        renderers.set_filters(lyr, img.get("gamma", 1.0), img.get("brightness", 0),
                              img.get("contrast", 0))
        self._place("image", lyr, old)
        self.layers["image"] = lyr

    def restyle_image(self) -> None:
        """Re-apply the band combination and stretch to the current image."""
        state = self.session.state
        if state is not None:
            self._load_image(state)

    def _load_overlays(self, state: ChipState) -> None:
        sess = self.session
        olds = list(self.overlay_layers)
        self.legend = []
        news: List[QgsMapLayer] = []
        self._new_overlays = news
        for i, ovl in enumerate(sess.cfg.get("overlays", [])):
            inp = sess.ds.inputs.get(ovl.get("input"))
            if inp is None:
                continue
            path = sess.ds.input_path(state.rec.chip_id, inp.name, ovl.get("step"),
                                      state.rec.valid_start, state.rec.valid_end)
            if not path:
                continue
            band = inp.band_index(ovl.get("band") or 1)
            lyr = self._raster(path, f"{inp.name}: {inp.band_name(band)}")
            if lyr is None:
                continue
            opacity = float(ovl.get("opacity", 0.6))
            if ovl.get("style") == "paletted":
                chip = sess.cache.get(path)
                values = [int(v) for v in np.unique(chip.band(band))
                          if inp.nodata is None or v != inp.nodata]
                pal = dict(ovl.get("palette") or {})
                if not pal and 0 in values:
                    pal["0"] = "none"
                values = sorted(set(values) | {int(k) for k in pal})
                cols = palette_for(values, pal)
                renderers.paletted(lyr, band, {v: (c, str(v)) for v, c in cols.items()}, opacity)
                self.legend.append((f"{inp.name}: {inp.band_name(band)}", inp.description,
                                    sorted(cols.items())))
            else:
                if ovl.get("min") is not None and ovl.get("max") is not None:
                    vmin, vmax = float(ovl["min"]), float(ovl["max"])
                else:
                    chip = sess.cache.get(path)
                    vmin, vmax = burn.percentile_range(chip.band(band), inp.nodata, 2, 98)
                renderers.grey(lyr, band, vmin, vmax, opacity)
            old = olds[i] if i < len(olds) else None
            self._place("overlays", lyr, old, visible_default=bool(ovl.get("visible", False)))
            news.append(lyr)
        for old in olds[len(news):]:
            if self._alive(old):
                self.project.removeMapLayer(old.id())
        self.overlay_layers = news
        self._new_overlays = []

    def _load_labels(self, state: ChipState) -> None:
        sess = self.session
        cfg = sess.cfg
        opacity = float(cfg.get("label_opacity", 0.7))
        entries = renderers.label_entries(sess.target, cfg.get("label_transparent_classes", []))
        specs = [("auto", sess.ds.resolve(state.rec.auto_label_path), "Automated label",
                  bool(cfg.get("show_auto_label", False)))]
        cur = sess.ds.resolve(state.rec.label_path)
        if cur and cur != specs[0][1] and os.path.exists(cur):
            specs.append(("current", cur, "Current label (final)",
                          bool(cfg.get("show_current_label", False))))
        else:
            old = self.layers.pop("current", None)
            if old is not None and self._alive(old):
                self.project.removeMapLayer(old.id())
        for role, path, name, vis in specs:
            if not path or not os.path.exists(path):
                continue
            lyr = self._raster(path, name)
            if lyr is None:
                continue
            if sess.target.classes:
                renderers.paletted(lyr, 1, entries, opacity)
            else:
                chip = sess.cache.get(path)
                renderers.grey(lyr, 1, *burn.percentile_range(chip.band(1), sess.target.nodata,
                                                              2, 98), opacity)
            self._place(role, lyr, self.layers.get(role), visible_default=vis)
            self.layers[role] = lyr

    def _tmp_path(self, stem: str) -> str:
        self._tmp_n += 1
        return os.path.join(self.tmpdir, f"{stem}_{self._tmp_n}.tif")

    def update_preview(self) -> None:
        """Write the preview label and unlabelled mask and show them."""
        sess = self.session
        state = sess.state
        if state is None or state.preview is None or state.auto is None:
            return
        cfg = sess.cfg
        opacity = float(cfg.get("label_opacity", 0.7))
        nodata = sess.target.nodata
        old_srcs = [self._source(self.layers.get(r)) for r in ("preview", "unlabelled")]
        path = self._tmp_path("preview")
        burn.write_geotiff(path, state.preview, state.auto.transform, state.auto.wkt, nodata)
        lyr = self._raster(path, "Label (preview)")
        if lyr is not None:
            if sess.target.classes:
                renderers.paletted(lyr, 1, renderers.label_entries(
                    sess.target, cfg.get("label_transparent_classes", [])), opacity)
            self._place("preview", lyr, self.layers.get("preview"),
                        visible_default=bool(cfg.get("show_preview", True)))
            self.layers["preview"] = lyr
        if state.unlabelled is not None:
            upath = self._tmp_path("unlabelled")
            burn.write_geotiff(upath, state.unlabelled.astype(np.uint8), state.auto.transform,
                               state.auto.wkt, 0)
            ulyr = self._raster(upath, "Unlabelled pixels")
            if ulyr is not None:
                renderers.mask_style(ulyr, cfg.get("unlabelled_colour", "#ff00ff"))
                self._place("unlabelled", ulyr, self.layers.get("unlabelled"))
                self.layers["unlabelled"] = ulyr
        for src in old_srcs:
            if src and src.startswith(self.tmpdir):
                try:
                    os.remove(src)
                except OSError:
                    pass
        edits = self.layers.get("edits")
        if edits is not None and self._alive(edits) and not edits.isEditable():
            edits.reload()
            edits.triggerRepaint()

    def _source(self, layer: Optional[QgsMapLayer]) -> Optional[str]:
        if layer is None or not self._alive(layer):
            return None
        return layer.source()

    # ------------------------------------------------------------------
    # Display toggles
    # ------------------------------------------------------------------
    def cycle_label(self) -> str:
        """Cycle which label is shown: preview -> automated -> current -> preview."""
        roles = [r for r in ("preview", "auto", "current") if r in self.layers]
        if not roles:
            return ""
        shown = [r for r in roles if self.role_visible(r)]
        nxt = roles[(roles.index(shown[0]) + 1) % len(roles)] if shown else roles[0]
        for role in roles:
            self.set_role_visible(role, role == nxt)
        return {"preview": "preview", "auto": "automated label",
                "current": "current label"}[nxt]

    def toggle_labels(self) -> bool:
        """Hide or show every label, edit and overlay layer (to see the image)."""
        self._label_visible = not self._label_visible
        grp = self.group
        roles = ("edits", "unlabelled", "preview", "current", "auto")
        if not self._label_visible:
            self._saved_vis = {}
            for role in roles:
                self._saved_vis[role] = self.role_visible(role)
                self.set_role_visible(role, False)
            for lyr in self.overlay_layers:
                node = grp.findLayer(lyr.id())
                if node is not None:
                    self._saved_vis[lyr.id()] = node.isVisible()
                    node.setItemVisibilityChecked(False)
        else:
            saved = getattr(self, "_saved_vis", {})
            for role in roles:
                if saved.get(role):
                    self.set_role_visible(role, True)
            for lyr in self.overlay_layers:
                node = grp.findLayer(lyr.id())
                if node is not None and saved.get(lyr.id()):
                    node.setItemVisibilityChecked(True)
        return self._label_visible

    def set_label_opacity(self, opacity: float) -> None:
        for role in ("preview", "auto", "current"):
            lyr = self.layers.get(role)
            if lyr is not None and self._alive(lyr) and lyr.renderer() is not None:
                lyr.renderer().setOpacity(float(opacity))
                lyr.triggerRepaint()
