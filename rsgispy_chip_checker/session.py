"""
The review session: the label queue, the current chip, status decisions,
label edits, the preview burn and an undo stack.

Writes go through QGIS vector data providers (OGR) so that the GeoPackage
triggers run: R-tree updates, and the rsgispy review log, which also sets
``reviewed_at`` and clears ``reviewed_sha256`` when a status changes
(``rsgispy.ml.chips.sync_reviews`` fills the hash in later).
"""

import datetime
import getpass
import os
import threading
from collections import OrderedDict
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
from qgis.core import (
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsFeature,
    QgsFeatureRequest,
    QgsGeometry,
    QgsProject,
    QgsRectangle,
    QgsVectorLayer,
)
from qgis.PyQt.QtCore import QObject, pyqtSignal

from . import burn
from .dataset import ChipDataset, ChipInfo, LabelRecord, TargetInfo, first_unchecked, \
    next_with_status, read_id_list


def utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def default_reviewer() -> str:
    try:
        return getpass.getuser()
    except Exception:  # pylint: disable=broad-except
        return ""


class ReviewError(Exception):
    pass


class RasterCache:
    """Small thread-safe LRU cache of :class:`burn.RasterChip` by path."""

    def __init__(self, size: int = 24):
        self._size = size
        self._data: "OrderedDict[str, burn.RasterChip]" = OrderedDict()
        self._lock = threading.Lock()

    def get(self, path: Optional[str]) -> Optional[burn.RasterChip]:
        if not path or not os.path.exists(path):
            return None
        with self._lock:
            if path in self._data:
                self._data.move_to_end(path)
                return self._data[path]
        chip = burn.RasterChip(path)
        with self._lock:
            self._data[path] = chip
            while len(self._data) > self._size:
                self._data.popitem(last=False)
        return chip

    def drop(self, path: Optional[str]) -> None:
        with self._lock:
            self._data.pop(path, None)


class ChipState:
    """Everything loaded for the current label."""

    def __init__(self, rec: LabelRecord, chip: ChipInfo):
        self.rec = rec
        self.chip = chip
        self.crs = QgsCoordinateReferenceSystem(chip.proj_code)
        self.image_path: Optional[str] = None
        self.image_step: Optional[int] = None
        self.auto: Optional[burn.RasterChip] = None
        self.current: Optional[burn.RasterChip] = None
        self.mask_band: Optional[np.ndarray] = None
        self.preview: Optional[np.ndarray] = None
        self.covered: Optional[np.ndarray] = None
        self.unlabelled: Optional[np.ndarray] = None
        self.n_edits = 0
        self.counts: Dict[int, int] = {}
        self.stale: Optional[bool] = None

    @property
    def transform(self) -> burn.GeoTransform:
        chip = self.chip
        return (chip.xmin, chip.res_x, 0.0, chip.ymax, 0.0, -chip.res_y)

    @property
    def shape(self) -> Tuple[int, int]:
        return self.chip.height, self.chip.width

    @property
    def n_unlabelled(self) -> int:
        return int(self.unlabelled.sum()) if self.unlabelled is not None else 0


class ReviewSession(QObject):
    """Queue, navigation and writes for one target of one dataset."""

    chipLoaded = pyqtSignal()
    previewUpdated = pyqtSignal()
    statusChanged = pyqtSignal(str, str)  # label_id, status
    queueChanged = pyqtSignal()
    message = pyqtSignal(str, str)  # level, text

    def __init__(self, ds: ChipDataset, cfg: Dict[str, Any], target: str, reviewer: str):
        super().__init__()
        self.ds = ds
        self.cfg = cfg
        self.target_name = target
        self.target: TargetInfo = ds.targets[target]
        self.reviewer = reviewer or default_reviewer()
        self.records: List[LabelRecord] = []
        self.pos = -1
        self.state: Optional[ChipState] = None
        self.cache = RasterCache()
        self.undo_stack: List[Tuple[str, Dict[str, Any]]] = []
        self.session_reviews = 0
        self.session_started = datetime.datetime.now()
        self.id_list: Optional[List[str]] = None
        self.last_edit: Optional[Dict[str, Any]] = None
        self.edits_layer = self._open_layer("label_edits")
        self.target_layer = self._open_layer(self.target.layer_name)
        self.chips_layer = self._open_layer("chips")
        self.index_crs = self.edits_layer.crs() if self.edits_layer else \
            QgsCoordinateReferenceSystem(ds.index_crs)
        self._prefetch: Optional[threading.Thread] = None

    # ------------------------------------------------------------------
    # Layers of the index
    # ------------------------------------------------------------------
    def _open_layer(self, name: str) -> Optional[QgsVectorLayer]:
        if not self.ds.has_table(name):
            return None
        uri = f"{self.ds.index_path}|layername={name}"
        layer = QgsVectorLayer(uri, name, "ogr")
        if not layer.isValid():
            raise ReviewError(f"Cannot open layer '{name}' of '{self.ds.index_path}'.")
        return layer

    def _field(self, layer: QgsVectorLayer, name: str) -> int:
        idx = layer.fields().indexOf(name)
        if idx < 0:
            raise ReviewError(f"Layer '{layer.name()}' has no field '{name}'.")
        return idx

    def _write_attrs(self, layer: QgsVectorLayer, fid: int, values: Dict[str, Any]) -> None:
        changes = {self._field(layer, k): v for k, v in values.items()}
        prov = layer.dataProvider()
        if not prov.changeAttributeValues({int(fid): changes}):
            errs = "; ".join(prov.errors()) if hasattr(prov, "errors") else ""
            raise ReviewError(f"Could not write to '{layer.name()}': {errs}")
        layer.reload()

    # ------------------------------------------------------------------
    # Queue
    # ------------------------------------------------------------------
    def build_queue(self) -> None:
        """Load the labels matching the filters, in review order."""
        flt = self.cfg.get("filters", {})
        conds: List[str] = []
        params: List[Any] = []
        status = flt.get("status", "all")
        if status == "reviewed":
            conds.append("l.status <> 'unchecked'")
        elif status not in ("all", "", None):
            conds.append("l.status = ?")
            params.append(status)
        if flt.get("active_only", True) and "active" in self.ds.chip_columns():
            conds.append("(c.active IS NULL OR c.active <> 0)")
        sql = (flt.get("sql") or "").strip()
        if sql:
            conds.append(sql)
        where = " AND ".join(f"({c})" for c in conds) if conds else None
        recs = self.ds.labels(self.target_name, where, params)
        if self.id_list:
            order = {lid: i for i, lid in enumerate(self.id_list)}
            recs = [r for r in recs if r.label_id in order or r.chip_id in order]
            recs.sort(key=lambda r: order.get(r.label_id, order.get(r.chip_id, 0)))
        self.records = recs
        self.queueChanged.emit()

    def load_id_list(self, path: Optional[str]) -> int:
        self.id_list = read_id_list(path) if path else None
        self.build_queue()
        return len(self.records)

    def start(self) -> None:
        """Build the queue and open the first unchecked label."""
        self.build_queue()
        if not self.records:
            self.message.emit("Warning", "No labels match the current filters.")
            self.pos = -1
            self.state = None
            self.chipLoaded.emit()
            return
        idx = first_unchecked(self.records)
        if self.records[idx].status != "unchecked":
            self.message.emit("Info", "Every label in the queue has been reviewed.")
        self.goto(idx)

    @property
    def current(self) -> Optional[LabelRecord]:
        if 0 <= self.pos < len(self.records):
            return self.records[self.pos]
        return None

    def counts(self) -> Dict[str, int]:
        out: Dict[str, int] = {}
        for rec in self.records:
            out[rec.status] = out.get(rec.status, 0) + 1
        return out

    def chip_ids(self) -> List[str]:
        return [r.chip_id for r in self.records]

    # ------------------------------------------------------------------
    # Navigation
    # ------------------------------------------------------------------
    def goto(self, idx: int) -> None:
        if not self.records:
            return
        idx = max(0, min(idx, len(self.records) - 1))
        self.pos = idx
        self._refresh_record()
        self._load_state()
        self.chipLoaded.emit()
        self._start_prefetch()

    def next(self) -> None:
        if self.pos < len(self.records) - 1:
            self.goto(self.pos + 1)
        else:
            self.message.emit("Info", "This is the last label in the queue.")

    def previous(self) -> None:
        if self.pos > 0:
            self.goto(self.pos - 1)

    def first(self) -> None:
        self.goto(0)

    def last(self) -> None:
        self.goto(len(self.records) - 1)

    def next_unchecked(self) -> bool:
        if not self.records:
            return False
        idx = next_with_status(self.records, self.pos, "unchecked")
        if idx is None:
            self.message.emit("Success", "Every label in the queue has been reviewed.")
            return False
        self.goto(idx)
        return True

    def goto_chip(self, chip_id: str) -> bool:
        for i, rec in enumerate(self.records):
            if rec.chip_id == chip_id or rec.label_id == chip_id:
                self.goto(i)
                return True
        return False

    def reload_current(self) -> None:
        if self.current is not None:
            self.goto(self.pos)

    def _refresh_record(self) -> None:
        rec = self.current
        if rec is None:
            return
        fresh = self.ds.label(self.target_name, rec.label_id)
        if fresh is not None:
            self.records[self.pos] = fresh

    # ------------------------------------------------------------------
    # Loading
    # ------------------------------------------------------------------
    def _paths_for(self, rec: LabelRecord) -> Dict[str, Optional[str]]:
        img = self.cfg.get("image", {})
        mask = self.cfg.get("edit_mask", {})
        patch = self.cfg.get("patch_source", {})
        out = {
            "image": self.ds.input_path(rec.chip_id, img.get("input"), img.get("step"),
                                        rec.valid_start, rec.valid_end)
            if img.get("input") else None,
            "auto": self.ds.resolve(rec.auto_label_path),
            "current": self.ds.resolve(rec.label_path),
        }
        if mask.get("enabled") and mask.get("input"):
            out["mask"] = self.ds.input_path(rec.chip_id, mask["input"], mask.get("step"),
                                             rec.valid_start, rec.valid_end)
        if patch.get("kind") == "input" and patch.get("input"):
            out["patch"] = self.ds.input_path(rec.chip_id, patch["input"], patch.get("step"),
                                              rec.valid_start, rec.valid_end)
        return out

    def _resolve_image(self, rec: LabelRecord) -> Tuple[Optional[str], Optional[int]]:
        img = self.cfg.get("image", {})
        if not img.get("input"):
            return None, None
        row = self.ds.input_row(rec.chip_id, img["input"], img.get("step"),
                                rec.valid_start, rec.valid_end)
        if not row:
            return None, None
        return self.ds.resolve(row["path"]), row.get("step")

    def reload_image(self) -> None:
        """Update the image path and step for the current chip after display changes."""
        if self.state is None:
            return
        self.state.image_path, self.state.image_step = self._resolve_image(self.state.rec)

    def _load_state(self) -> None:
        rec = self.current
        if rec is None:
            self.state = None
            return
        chip = self.ds.chip(rec.chip_id)
        if chip is None:
            raise ReviewError(f"Chip '{rec.chip_id}' is not in the chips layer.")
        state = ChipState(rec, chip)
        paths = self._paths_for(rec)
        state.image_path, state.image_step = self._resolve_image(rec)
        try:
            state.auto = self.cache.get(paths.get("auto"))
        except (IOError, RuntimeError) as err:
            self.message.emit("Warning", f"Cannot read the automated label: {err}")
        if paths.get("current") and paths.get("current") != paths.get("auto"):
            self.cache.drop(paths.get("current"))
            try:
                state.current = self.cache.get(paths.get("current"))
            except (IOError, RuntimeError):
                state.current = None
        mask = self.cfg.get("edit_mask", {})
        if paths.get("mask"):
            mchip = self.cache.get(paths["mask"])
            if mchip is not None:
                inp = self.ds.inputs[mask["input"]]
                state.mask_band = mchip.band(inp.band_index(mask.get("band") or 1))
        if rec.reviewed_sha256:
            label = state.current or state.auto
            if label is not None:
                state.stale = burn.array_sha256(label.data) != rec.reviewed_sha256
        self.state = state
        self.update_preview(emit=False)

    def _start_prefetch(self) -> None:
        if self.pos + 1 >= len(self.records):
            return
        nxt = self.records[self.pos + 1]
        paths = [p for p in self._paths_for(nxt).values() if p]

        def _work():
            for path in paths:
                try:
                    self.cache.get(path)
                except Exception:  # pylint: disable=broad-except
                    pass

        self._prefetch = threading.Thread(target=_work, daemon=True)
        self._prefetch.start()

    # ------------------------------------------------------------------
    # Edits and the preview
    # ------------------------------------------------------------------
    def _xform(self, src: QgsCoordinateReferenceSystem, dst: QgsCoordinateReferenceSystem
               ) -> QgsCoordinateTransform:
        if not src.isValid() or not dst.isValid():
            raise ReviewError(f"Invalid CRS ({src.authid() or '?'} -> {dst.authid() or '?'}).")
        xform = QgsCoordinateTransform(src, dst, QgsProject.instance())
        if not xform.isValid():
            raise ReviewError(f"Cannot transform {src.authid()} -> {dst.authid()}.")
        return xform

    def _to_chip(self) -> QgsCoordinateTransform:
        return self._xform(self.index_crs, self.state.crs)

    def _from_chip(self) -> QgsCoordinateTransform:
        return self._xform(self.state.crs, self.index_crs)

    def chip_edits(self) -> List[Dict[str, Any]]:
        """The edits that apply to the current label, with geometries in the chip CRS."""
        state = self.state
        if state is None or self.edits_layer is None:
            return []
        chip = state.chip
        rect = QgsRectangle(chip.xmin, chip.ymin, chip.xmax, chip.ymax)
        try:
            bbox = self._from_chip().transformBoundingBox(rect)
        except Exception:  # pylint: disable=broad-except
            bbox = None
        req = QgsFeatureRequest()
        target = self.target_name.replace("'", "''")
        req.setFilterExpression(f"\"target\" = '{target}'")
        if bbox is not None:
            req.setFilterRect(bbox)
        xform = self._to_chip()
        self.edits_layer.reload()  # pick up edits saved by other layers (e.g. QGIS digitising)
        out = []
        for feat in self.edits_layer.getFeatures(req):
            edit = {
                "edit_id": feat.id(),
                "value": feat["value"],
                "label_id": feat["label_id"],
                "valid_start": _date_str(feat["valid_start"]),
                "valid_end": _date_str(feat["valid_end"]),
                "created": feat["created"],
            }
            for key in ("value", "label_id", "created"):
                if _is_null(edit[key]):
                    edit[key] = None
            if not burn.edit_applies(edit, state.rec.label_id, state.rec.valid_start,
                                     state.rec.valid_end):
                continue
            geom = QgsGeometry(feat.geometry())
            if geom.isEmpty():
                continue
            geom.transform(xform)
            edit["wkb"] = bytes(geom.asWkb())
            edit["geometry"] = geom
            out.append(edit)
        return out

    def update_preview(self, emit: bool = True) -> None:
        state = self.state
        if state is None:
            return
        if state.auto is None:
            state.preview = None
            state.unlabelled = None
            if emit:
                self.previewUpdated.emit()
            return
        edits = self.chip_edits() if self.target.is_editable else []
        state.n_edits = len(edits)
        arr, covered = burn.burn_edits(state.auto.data, state.auto.transform, edits)
        state.preview = arr
        state.covered = covered
        required = burn.required_mask(state.mask_band, self.cfg.get("edit_mask", {}))
        special = [v for v in (self.target.nodata, self.target.ignore_value) if v is not None]
        state.unlabelled = burn.unlabelled_mask(arr, covered, required, special)
        state.counts = burn.class_counts(arr, [c.value for c in self.target.classes])
        if emit:
            self.previewUpdated.emit()

    def patch_band(self) -> Optional[np.ndarray]:
        """The raster patches are taken from (see the ``patch_source`` setting)."""
        state = self.state
        if state is None:
            return None
        src = self.cfg.get("patch_source", {})
        kind = src.get("kind", "auto_label")
        if kind == "input" and src.get("input"):
            path = self._paths_for(state.rec).get("patch")
            chip = self.cache.get(path)
            if chip is None:
                return None
            inp = self.ds.inputs[src["input"]]
            return chip.band(inp.band_index(src.get("band") or 1))
        if kind == "preview" and state.preview is not None:
            return state.preview[0]
        if state.auto is not None:
            return state.auto.band(1)
        return None

    def allowed_classes_at(self, row: int, col: int) -> Optional[List[int]]:
        state = self.state
        if state is None or state.mask_band is None:
            return None
        if not (0 <= row < state.shape[0] and 0 <= col < state.shape[1]):
            return None
        return burn.classes_at(state.mask_band, self.cfg.get("edit_mask", {}), row, col,
                               [c.value for c in self.target.classes])

    def _allowed(self, value: float) -> Optional[np.ndarray]:
        state = self.state
        return burn.allowed_mask(state.mask_band, self.cfg.get("edit_mask", {}), value,
                                 self.target.special_values)

    def _check_editable(self) -> None:
        if self.state is None:
            raise ReviewError("No chip is loaded.")
        if self.edits_layer is None:
            raise ReviewError("The index has no label_edits layer.")
        if not self.target.is_editable:
            raise ReviewError(f"Target '{self.target_name}' ({self.target.task}) cannot be "
                              "edited with polygons.")

    def patch_fill(self, row: int, col: int, value: float, add: bool = False) -> Optional[int]:
        """
        Add an edit covering the connected patch at a pixel (limited to the
        pixels where the class is allowed). With ``add``, the patch is merged
        into the previous edit if it has the same class.
        """
        self._check_editable()
        state = self.state
        band = self.patch_band()
        if band is None:
            raise ReviewError("No raster to take patches from (see the settings).")
        allowed = self._allowed(value)
        if allowed is not None and not allowed[row, col]:
            classes = self.allowed_classes_at(row, col) or []
            names = ", ".join(str(c) for c in classes) or "none"
            raise ReviewError(f"Class {value:g} is not allowed on this pixel "
                              f"(allowed: {names}).")
        conn = int(self.cfg.get("connectivity", 8))
        mask = burn.connected_patch(band, row, col, conn, valid=allowed)
        wkb = burn.polygonize_mask(mask, state.transform, densify=state.chip.res_x)
        if wkb is None:
            raise ReviewError("The patch is empty.")
        return self._store_edit(wkb, value, add)

    def polygon_edit(self, geom_chip: QgsGeometry, value: float) -> Optional[int]:
        """Add an edit from a drawn polygon (in the chip CRS), clipped to allowed pixels."""
        self._check_editable()
        state = self.state
        chip = state.chip
        box = QgsGeometry.fromRect(QgsRectangle(chip.xmin, chip.ymin, chip.xmax, chip.ymax))
        geom = geom_chip.intersection(box)
        if geom.isEmpty():
            raise ReviewError("The polygon is outside the chip.")
        allowed = self._allowed(value)
        if allowed is not None:
            wkb = burn.mask_geometry(bytes(geom.asWkb()), allowed, state.transform,
                                     densify=chip.res_x)
            if wkb is None:
                raise ReviewError(f"Class {value:g} is not allowed anywhere inside the polygon.")
        else:
            geom = geom.densifyByDistance(chip.res_x)
            wkb = bytes(geom.asWkb())
            inside = burn.rasterize_wkb([wkb], state.shape, state.transform)
            if not inside.any():
                raise ReviewError("The polygon covers no pixel centre.")
        return self._store_edit(wkb, value, False)

    def _store_edit(self, wkb_chip: bytes, value: float, add: bool) -> Optional[int]:
        state = self.state
        geom = QgsGeometry()
        geom.fromWkb(wkb_chip)
        geom.transform(self._from_chip())
        layer = self.edits_layer
        prov = layer.dataProvider()
        last = self.last_edit
        if (add and last and last.get("label_id") == state.rec.label_id
                and float(last.get("value")) == float(value)):
            old = self._edit_geometry(last["fid"])
            if old is not None:
                merged = old.combine(geom)
                if not prov.changeGeometryValues({int(last["fid"]): merged}):
                    raise ReviewError("Could not update the edit.")
                self.undo_stack.append(("edit_geom", {"fid": last["fid"], "geometry": old}))
                layer.reload()
                self.update_preview()
                return int(last["fid"])
        feat = QgsFeature(layer.fields())
        feat.setGeometry(geom)
        vals = {"target": self.target_name, "value": float(value),
                "label_id": state.rec.label_id, "editor": self.reviewer, "created": utc_now()}
        for key, val in vals.items():
            idx = layer.fields().indexOf(key)
            if idx >= 0:
                feat.setAttribute(idx, val)
        ok, feats = prov.addFeatures([feat])
        if not ok or not feats:
            errs = "; ".join(prov.errors()) if hasattr(prov, "errors") else ""
            raise ReviewError(f"Could not add the edit: {errs}")
        fid = int(feats[0].id())
        self.last_edit = {"fid": fid, "value": float(value), "label_id": state.rec.label_id}
        self.undo_stack.append(("edit_add", {"fid": fid}))
        layer.updateExtents()
        layer.reload()
        self.update_preview()
        return fid

    def _edit_geometry(self, fid: int) -> Optional[QgsGeometry]:
        feat = next(self.edits_layer.getFeatures(QgsFeatureRequest(int(fid))), None)
        return QgsGeometry(feat.geometry()) if feat is not None else None

    def edits_at(self, x: float, y: float) -> List[Dict[str, Any]]:
        """Edits of the current label containing a point (chip CRS), newest first."""
        pt = QgsGeometry.fromWkt(f"POINT({x} {y})")
        hits = [e for e in self.chip_edits() if e["geometry"].contains(pt)]
        return sorted(hits, key=burn.edit_sort_key, reverse=True)

    def delete_edit(self, fid: int) -> None:
        layer = self.edits_layer
        feat = next(layer.getFeatures(QgsFeatureRequest(int(fid))), None)
        if feat is None:
            return
        if not layer.dataProvider().deleteFeatures([int(fid)]):
            raise ReviewError("Could not delete the edit.")
        self.undo_stack.append(("edit_delete", {"feature": QgsFeature(feat)}))
        if self.last_edit and self.last_edit.get("fid") == fid:
            self.last_edit = None
        layer.reload()
        self.update_preview()

    def clear_edits(self) -> int:
        """Delete the edits scoped to the current label (not shared edits)."""
        edits = [e for e in self.chip_edits() if e.get("label_id") == self.state.rec.label_id]
        for edit in edits:
            self.delete_edit(edit["edit_id"])
        return len(edits)

    # ------------------------------------------------------------------
    # Decisions
    # ------------------------------------------------------------------
    def decide(self, status: str, notes: Optional[str] = None) -> str:
        """
        Set the status of the current label. ``confirmed`` becomes
        ``corrected`` when edits apply to the label. Returns the status set.
        """
        rec = self.current
        if rec is None or self.target_layer is None:
            raise ReviewError("No label is loaded.")
        if status == "confirmed" and self.state is not None and self.state.n_edits > 0:
            status = "corrected"
        old = {"status": rec.status, "reviewer": rec.reviewer, "review_notes": rec.review_notes}
        vals: Dict[str, Any] = {"status": status, "reviewer": self.reviewer}
        if notes is not None:
            vals["review_notes"] = notes or None
        self._write_attrs(self.target_layer, rec.fid, vals)
        self.undo_stack.append(("status", {"fid": rec.fid, "label_id": rec.label_id,
                                           "values": old}))
        if rec.status == "unchecked" and status != "unchecked":
            self.session_reviews += 1
        self._refresh_record()
        self.statusChanged.emit(rec.label_id, status)
        return status

    def set_notes(self, notes: str) -> None:
        rec = self.current
        if rec is None:
            return
        self._write_attrs(self.target_layer, rec.fid, {"review_notes": notes or None})
        self._refresh_record()

    def set_chip_active(self, active: bool, reason: Optional[str] = None) -> None:
        """Exclude a chip (``active = 0`` with a reason) or include it again."""
        state = self.state
        if state is None or self.chips_layer is None:
            raise ReviewError("No chip is loaded.")
        old = {"active": state.chip.active, "exclude_reason": state.chip.exclude_reason}
        vals = {"active": 1 if active else 0, "exclude_reason": None if active else reason}
        vals = {k: v for k, v in vals.items() if self.chips_layer.fields().indexOf(k) >= 0}
        self._write_attrs(self.chips_layer, state.chip.fid, vals)
        self.undo_stack.append(("chip", {"fid": state.chip.fid, "values": old}))
        state.chip = self.ds.chip(state.chip.chip_id)
        self.records[self.pos].active = vals.get("active")

    def undo(self) -> Optional[str]:
        """Undo the last status change or edit. Returns a description."""
        if not self.undo_stack:
            return None
        kind, data = self.undo_stack.pop()
        if kind == "status":
            self._write_attrs(self.target_layer, data["fid"], data["values"])
            for i, rec in enumerate(self.records):
                if rec.label_id == data["label_id"]:
                    fresh = self.ds.label(self.target_name, rec.label_id)
                    if fresh is not None:
                        self.records[i] = fresh
                    if i != self.pos:
                        self.goto(i)
                    break
            self.statusChanged.emit(data["label_id"], data["values"]["status"])
            return f"status of {data['label_id']} restored to {data['values']['status']}"
        if kind == "edit_add":
            self.edits_layer.dataProvider().deleteFeatures([int(data["fid"])])
            self.edits_layer.reload()
            if self.last_edit and self.last_edit.get("fid") == data["fid"]:
                self.last_edit = None
            self.update_preview()
            return "edit removed"
        if kind == "edit_delete":
            feat = QgsFeature(data["feature"])
            self.edits_layer.dataProvider().addFeatures([feat])
            self.edits_layer.reload()
            self.update_preview()
            return "edit restored"
        if kind == "edit_geom":
            self.edits_layer.dataProvider().changeGeometryValues(
                {int(data["fid"]): data["geometry"]})
            self.edits_layer.reload()
            self.update_preview()
            return "edit shape restored"
        if kind == "chip":
            self._write_attrs(self.chips_layer, data["fid"], data["values"])
            if self.state is not None:
                self.state.chip = self.ds.chip(self.state.chip.chip_id)
            return "chip exclusion undone"
        return None

    def rate_per_hour(self) -> float:
        hours = (datetime.datetime.now() - self.session_started).total_seconds() / 3600.0
        return self.session_reviews / hours if hours > 0 else 0.0


def _is_null(val: Any) -> bool:
    if val is None:
        return True
    try:
        from qgis.PyQt.QtCore import QVariant  # pylint: disable=import-outside-toplevel
        if isinstance(val, QVariant):
            return val.isNull()
    except ImportError:
        pass
    return False


def _date_str(val: Any) -> Optional[str]:
    if _is_null(val):
        return None
    if hasattr(val, "toString"):
        text = val.toString("yyyy-MM-dd")
        return text or None
    return str(val)[:10] if val else None
