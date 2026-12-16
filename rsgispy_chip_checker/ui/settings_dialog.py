"""Settings dialog: display, overlays, editing rules and review options."""

import copy
import random
from typing import Any, Dict, List, Optional

from qgis.PyQt.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from .. import burn
from ..compat import enum, qt
from ..config import UNLABELLED_ACCEPT
from ..dataset import ChipDataset, ChipDatasetError, InputInfo

STRETCH_MODES = [("dataset", "Dataset-wide percentiles (consistent between chips)"),
                 ("per_chip", "Percentiles of each chip"),
                 ("fixed", "Fixed min/max (stored values)")]
NONE_BAND = "—"


def _csv_numbers(text: str) -> List[float]:
    out = []
    for part in (text or "").replace(";", ",").split(","):
        part = part.strip()
        if part:
            num = float(part)
            out.append(int(num) if num.is_integer() else num)
    return out


def _csv_text(vals: Optional[List[Any]]) -> str:
    return ", ".join(str(v) for v in (vals or []))


def parse_palette(text: str) -> Dict[str, str]:
    """``0:none, 1:#ff0000`` -> {"0": "none", "1": "#ff0000"}."""
    out = {}
    for part in (text or "").replace(";", ",").split(","):
        if ":" in part:
            key, val = part.split(":", 1)
            out[str(int(float(key.strip())))] = val.strip()
    return out


def palette_text(pal: Dict[str, str]) -> str:
    return ", ".join(f"{k}:{v}" for k, v in (pal or {}).items())


def compute_dataset_stats(ds: ChipDataset, input_name: str, low: float, high: float,
                          n_chips: int = 50) -> Dict[str, List[float]]:
    """Percentiles of every band of an input over a random sample of chips."""
    inp = ds.inputs[input_name]
    with ds.connect() as con:
        rows = con.execute("SELECT path FROM chip_inputs WHERE input = ? AND path IS NOT NULL",
                           (input_name,)).fetchall()
    paths = [ds.resolve(r[0]) for r in rows]
    rnd = random.Random(42)
    if len(paths) > n_chips:
        paths = rnd.sample(paths, n_chips)
    bands = [b.index for b in inp.bands] or [1]
    stats = burn.sample_percentiles(paths, bands, inp.nodata, low, high)
    return {str(b): [float(v[0]), float(v[1])] for b, v in stats.items()}


class SettingsDialog(QDialog):
    def __init__(self, ds: ChipDataset, cfg: Dict[str, Any], reviewer: str,
                 parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.setWindowTitle(f"Chip checker settings – {ds.title}")
        self.resize(720, 620)
        self.ds = ds
        self.cfg = copy.deepcopy(cfg)
        self.reviewer = reviewer
        lay = QVBoxLayout(self)
        note = QLabel(f"Shared settings are saved in <code>{ds.review_dir}/chipreview.json</code>"
                      " so everyone reviewing this dataset sees the same display.")
        note.setWordWrap(True)
        lay.addWidget(note)
        tabs = QTabWidget()
        lay.addWidget(tabs)
        tabs.addTab(self._display_tab(), "Display")
        tabs.addTab(self._overlay_tab(), "Overlays")
        tabs.addTab(self._edit_tab(), "Editing")
        tabs.addTab(self._review_tab(), "Review")
        btns = QDialogButtonBox(enum(QDialogButtonBox, "StandardButton", "Ok")
                                | enum(QDialogButtonBox, "StandardButton", "Cancel"))
        btns.accepted.connect(self._accept)
        btns.rejected.connect(self.reject)
        lay.addWidget(btns)
        self._load_image(self.cfg.get("image", {}))

    # ------------------------------------------------------------------
    # Display
    # ------------------------------------------------------------------
    def _display_tab(self) -> QWidget:
        wid = QWidget()
        lay = QVBoxLayout(wid)
        grp = QGroupBox("Image (used for the classification)")
        form = QFormLayout(grp)
        self.preset_combo = QComboBox()
        self.preset_combo.addItems(list(self.cfg.get("presets", {}).keys()))
        if self.cfg.get("active_preset"):
            self.preset_combo.setCurrentText(self.cfg["active_preset"])
        self.preset_combo.activated.connect(self._preset_picked)
        save_btn = QPushButton("Save as preset…")
        save_btn.clicked.connect(self._save_preset)
        del_btn = QPushButton("Delete preset")
        del_btn.clicked.connect(self._delete_preset)
        row = QHBoxLayout()
        row.addWidget(self.preset_combo, 1)
        row.addWidget(save_btn)
        row.addWidget(del_btn)
        form.addRow("Preset:", row)
        self.input_combo = QComboBox()
        self.input_combo.addItems(list(self.ds.inputs.keys()))
        self.input_combo.currentTextChanged.connect(self._input_changed)
        form.addRow("Input:", self.input_combo)
        self.step_combo = QComboBox()
        form.addRow("Step:", self.step_combo)
        self.band_combos = []
        brow = QHBoxLayout()
        for colour in ("Red", "Green", "Blue"):
            cmb = QComboBox()
            self.band_combos.append(cmb)
            brow.addWidget(QLabel(colour))
            brow.addWidget(cmb, 1)
        form.addRow("Bands:", brow)
        self.stretch_combo = QComboBox()
        for key, text in STRETCH_MODES:
            self.stretch_combo.addItem(text, key)
        form.addRow("Stretch:", self.stretch_combo)
        prow = QHBoxLayout()
        self.low_spin = QDoubleSpinBox()
        self.low_spin.setRange(0, 50)
        self.high_spin = QDoubleSpinBox()
        self.high_spin.setRange(50, 100)
        prow.addWidget(QLabel("low %"))
        prow.addWidget(self.low_spin)
        prow.addWidget(QLabel("high %"))
        prow.addWidget(self.high_spin)
        self.stats_btn = QPushButton("Compute dataset statistics")
        self.stats_btn.setToolTip("Percentiles of each band over 50 random chips (cached in the "
                                  "settings file)")
        self.stats_btn.clicked.connect(self._compute_stats)
        prow.addWidget(self.stats_btn)
        form.addRow("Percentiles:", prow)
        self.stats_lbl = QLabel("")
        self.stats_lbl.setWordWrap(True)
        form.addRow("", self.stats_lbl)
        self.min_edit = QLineEdit()
        self.max_edit = QLineEdit()
        self.min_edit.setPlaceholderText("e.g. 0, 0, 0 (one per band, stored values)")
        self.max_edit.setPlaceholderText("e.g. 3000, 3000, 3000")
        form.addRow("Fixed min:", self.min_edit)
        form.addRow("Fixed max:", self.max_edit)
        grow = QHBoxLayout()
        self.gamma_spin = QDoubleSpinBox()
        self.gamma_spin.setRange(0.1, 10)
        self.gamma_spin.setSingleStep(0.1)
        self.bright_spin = QSpinBox()
        self.bright_spin.setRange(-255, 255)
        self.contrast_spin = QSpinBox()
        self.contrast_spin.setRange(-100, 100)
        for text, spin in (("gamma", self.gamma_spin), ("brightness", self.bright_spin),
                           ("contrast", self.contrast_spin)):
            grow.addWidget(QLabel(text))
            grow.addWidget(spin)
        form.addRow("Adjust:", grow)
        lay.addWidget(grp)

        grp = QGroupBox("Labels and map")
        form = QFormLayout(grp)
        self.opacity_spin = QDoubleSpinBox()
        self.opacity_spin.setRange(0, 1)
        self.opacity_spin.setSingleStep(0.05)
        self.opacity_spin.setValue(float(self.cfg.get("label_opacity", 0.7)))
        form.addRow("Label opacity:", self.opacity_spin)
        self.transparent_edit = QLineEdit(_csv_text(self.cfg.get("label_transparent_classes")))
        self.transparent_edit.setPlaceholderText("e.g. 0 (classes not drawn, so the image "
                                                 "shows through)")
        form.addRow("Transparent classes:", self.transparent_edit)
        self.show_preview_chk = QCheckBox("preview (automated label + edits)")
        self.show_preview_chk.setChecked(bool(self.cfg.get("show_preview", True)))
        self.show_auto_chk = QCheckBox("automated label")
        self.show_auto_chk.setChecked(bool(self.cfg.get("show_auto_label", False)))
        self.show_cur_chk = QCheckBox("current (final) label")
        self.show_cur_chk.setChecked(bool(self.cfg.get("show_current_label", False)))
        vrow = QHBoxLayout()
        for chk in (self.show_preview_chk, self.show_auto_chk, self.show_cur_chk):
            vrow.addWidget(chk)
        form.addRow("Show at start:", vrow)
        self.boundary_chk = QCheckBox()
        self.boundary_chk.setChecked(bool(self.cfg.get("show_chip_boundary", True)))
        form.addRow("Chip boundary:", self.boundary_chk)
        self.margin_spin = QDoubleSpinBox()
        self.margin_spin.setRange(0, 2)
        self.margin_spin.setSingleStep(0.05)
        self.margin_spin.setValue(float(self.cfg.get("zoom_margin", 0.05)))
        form.addRow("Zoom margin (fraction):", self.margin_spin)
        bmap = self.cfg.get("basemap", {})
        self.bmap_chk = QCheckBox("show")
        self.bmap_chk.setChecked(bool(bmap.get("enabled")))
        self.bmap_name = QLineEdit(bmap.get("name", ""))
        self.bmap_url = QLineEdit(bmap.get("url", ""))
        self.bmap_url.setToolTip("XYZ tile URL with {x}, {y} and {z}")
        brow = QHBoxLayout()
        brow.addWidget(self.bmap_chk)
        brow.addWidget(self.bmap_name, 1)
        form.addRow("Basemap:", brow)
        form.addRow("Basemap URL:", self.bmap_url)
        lay.addWidget(grp)
        lay.addStretch(1)
        return wid

    def _populate_steps(self, inp: Optional[InputInfo], selected: Any = None) -> None:
        self.step_combo.clear()
        self.step_combo.addItem("auto (label period)", None)
        if inp is not None:
            for idx in range(inp.steps):
                self.step_combo.addItem(inp.step_label(idx), idx)
            self.step_combo.setEnabled(inp.steps > 1)
        else:
            self.step_combo.setEnabled(False)
        target = None
        if selected is not None and inp is not None:
            try:
                target = inp.step_index(selected)
            except ChipDatasetError:
                target = None
        pos = self.step_combo.findData(target)
        self.step_combo.setCurrentIndex(max(pos, 0))

    def _input_changed(self, name: str) -> None:
        inp = self.ds.inputs.get(name)
        names = [b.name for b in inp.bands] if inp else []
        for i, cmb in enumerate(self.band_combos):
            cur = cmb.currentText()
            cmb.clear()
            cmb.addItems(names if i == 0 else [NONE_BAND] + names)
            if cur in names:
                cmb.setCurrentText(cur)
        self._populate_steps(inp, self.step_combo.currentData())
        self._show_stats()

    def _load_image(self, img: Dict[str, Any]) -> None:
        if img.get("input"):
            self.input_combo.setCurrentText(img["input"])
        self._input_changed(self.input_combo.currentText())
        bands = list(img.get("bands") or [])
        for i, cmb in enumerate(self.band_combos):
            if i < len(bands):
                cmb.setCurrentText(str(bands[i]))
            elif i > 0:
                cmb.setCurrentText(NONE_BAND)
        self._populate_steps(self.ds.inputs.get(self.input_combo.currentText()), img.get("step"))
        stretch = img.get("stretch", {})
        idx = self.stretch_combo.findData(stretch.get("mode", "per_chip"))
        self.stretch_combo.setCurrentIndex(max(idx, 0))
        self.low_spin.setValue(float(stretch.get("low", 2)))
        self.high_spin.setValue(float(stretch.get("high", 98)))
        self.min_edit.setText(_csv_text(stretch.get("min")))
        self.max_edit.setText(_csv_text(stretch.get("max")))
        self.gamma_spin.setValue(float(img.get("gamma", 1.0)))
        self.bright_spin.setValue(int(img.get("brightness", 0)))
        self.contrast_spin.setValue(int(img.get("contrast", 0)))
        self._show_stats()

    def _image(self) -> Dict[str, Any]:
        bands = [c.currentText() for c in self.band_combos if c.currentText()
                 and c.currentText() != NONE_BAND]
        if len(bands) == 2:
            bands = bands[:1]
        return {
            "input": self.input_combo.currentText(),
            "step": self.step_combo.currentData(),
            "bands": bands,
            "stretch": {"mode": self.stretch_combo.currentData(), "low": self.low_spin.value(),
                        "high": self.high_spin.value(),
                        "min": _csv_numbers(self.min_edit.text()) or None,
                        "max": _csv_numbers(self.max_edit.text()) or None},
            "gamma": self.gamma_spin.value(), "brightness": self.bright_spin.value(),
            "contrast": self.contrast_spin.value(),
        }

    def _preset_picked(self, _idx: int) -> None:
        name = self.preset_combo.currentText()
        pre = self.cfg.get("presets", {}).get(name)
        if pre:
            self._load_image(pre)

    def _save_preset(self) -> None:
        name, ok = QInputDialog.getText(self, "Save preset", "Preset name:",
                                        text=self.preset_combo.currentText())
        if not ok or not name.strip():
            return
        name = name.strip()
        self.cfg.setdefault("presets", {})[name] = self._image()
        if self.preset_combo.findText(name) < 0:
            self.preset_combo.addItem(name)
        self.preset_combo.setCurrentText(name)

    def _delete_preset(self) -> None:
        name = self.preset_combo.currentText()
        if name and name in self.cfg.get("presets", {}):
            del self.cfg["presets"][name]
            self.preset_combo.removeItem(self.preset_combo.currentIndex())

    def _stats_key(self) -> str:
        return f"{self.low_spin.value():g}-{self.high_spin.value():g}"

    def _show_stats(self) -> None:
        if not hasattr(self, "stats_lbl"):
            return
        name = self.input_combo.currentText()
        stats = self.cfg.get("dataset_stats", {}).get(name, {}).get(self._stats_key())
        inp = self.ds.inputs.get(name)
        if stats and inp:
            txt = ", ".join(f"{inp.band_name(int(b))} {v[0]:.4g}–{v[1]:.4g}"
                            for b, v in stats.items())
            self.stats_lbl.setText(f"Dataset percentiles: {txt}")
        else:
            self.stats_lbl.setText("No dataset statistics for these percentiles yet "
                                   "(computed automatically when the stretch is used).")

    def _compute_stats(self) -> None:
        name = self.input_combo.currentText()
        if name not in self.ds.inputs:
            return
        QApplication.setOverrideCursor(qt("CursorShape", "WaitCursor"))
        try:
            stats = compute_dataset_stats(self.ds, name, self.low_spin.value(),
                                          self.high_spin.value())
        finally:
            QApplication.restoreOverrideCursor()
        self.cfg.setdefault("dataset_stats", {}).setdefault(name, {})[self._stats_key()] = stats
        self._show_stats()

    # ------------------------------------------------------------------
    # Overlays
    # ------------------------------------------------------------------
    def _overlay_tab(self) -> QWidget:
        wid = QWidget()
        lay = QVBoxLayout(wid)
        lay.addWidget(QLabel("Other inputs drawn over the image (e.g. a change mask). "
                             "Palette: <code>value:colour</code> pairs, "
                             "<code>none</code> = transparent; empty = automatic colours."))
        self.ovl_table = QTableWidget(0, 7)
        self.ovl_table.setHorizontalHeaderLabels(["Input", "Band", "Style", "Visible",
                                                  "Opacity", "Palette", "Min, max"])
        self.ovl_table.horizontalHeader().setSectionResizeMode(
            5, enum(QHeaderView, "ResizeMode", "Stretch"))
        lay.addWidget(self.ovl_table)
        row = QHBoxLayout()
        add = QPushButton("Add")
        add.clicked.connect(lambda: self._add_overlay({}))
        rem = QPushButton("Remove selected")
        rem.clicked.connect(lambda: self.ovl_table.removeRow(self.ovl_table.currentRow()))
        row.addWidget(add)
        row.addWidget(rem)
        row.addStretch(1)
        lay.addLayout(row)
        for ovl in self.cfg.get("overlays", []):
            self._add_overlay(ovl)
        return wid

    def _add_overlay(self, ovl: Dict[str, Any]) -> None:
        row = self.ovl_table.rowCount()
        self.ovl_table.insertRow(row)
        inp_cmb = QComboBox()
        inp_cmb.addItems(list(self.ds.inputs.keys()))
        band_cmb = QComboBox()

        def _bands(name: str, keep: Optional[str] = None) -> None:
            band_cmb.clear()
            inp = self.ds.inputs.get(name)
            band_cmb.addItems([b.name for b in inp.bands] if inp else [])
            if keep:
                band_cmb.setCurrentText(keep)

        inp_cmb.currentTextChanged.connect(_bands)
        if ovl.get("input"):
            inp_cmb.setCurrentText(ovl["input"])
        _bands(inp_cmb.currentText(), ovl.get("band"))
        style = QComboBox()
        style.addItems(["paletted", "grey"])
        style.setCurrentText(ovl.get("style", "paletted"))
        vis = QCheckBox()
        vis.setChecked(bool(ovl.get("visible", True)))
        opa = QDoubleSpinBox()
        opa.setRange(0, 1)
        opa.setSingleStep(0.05)
        opa.setValue(float(ovl.get("opacity", 0.6)))
        self.ovl_table.setCellWidget(row, 0, inp_cmb)
        self.ovl_table.setCellWidget(row, 1, band_cmb)
        self.ovl_table.setCellWidget(row, 2, style)
        self.ovl_table.setCellWidget(row, 3, vis)
        self.ovl_table.setCellWidget(row, 4, opa)
        self.ovl_table.setItem(row, 5, QTableWidgetItem(palette_text(ovl.get("palette", {}))))
        rng = "" if ovl.get("min") is None else f"{ovl.get('min')}, {ovl.get('max')}"
        self.ovl_table.setItem(row, 6, QTableWidgetItem(rng))

    def _overlays(self) -> List[Dict[str, Any]]:
        out = []
        for row in range(self.ovl_table.rowCount()):
            rng = _csv_numbers(self.ovl_table.item(row, 6).text()
                               if self.ovl_table.item(row, 6) else "")
            out.append({
                "input": self.ovl_table.cellWidget(row, 0).currentText(),
                "band": self.ovl_table.cellWidget(row, 1).currentText(),
                "style": self.ovl_table.cellWidget(row, 2).currentText(),
                "visible": self.ovl_table.cellWidget(row, 3).isChecked(),
                "opacity": self.ovl_table.cellWidget(row, 4).value(),
                "palette": parse_palette(self.ovl_table.item(row, 5).text()
                                         if self.ovl_table.item(row, 5) else ""),
                "min": rng[0] if len(rng) == 2 else None,
                "max": rng[1] if len(rng) == 2 else None,
            })
        return out

    # ------------------------------------------------------------------
    # Editing
    # ------------------------------------------------------------------
    def _edit_tab(self) -> QWidget:
        wid = QWidget()
        lay = QVBoxLayout(wid)
        grp = QGroupBox("Patch fill")
        form = QFormLayout(grp)
        patch = self.cfg.get("patch_source", {})
        self.patch_kind = QComboBox()
        self.patch_kind.addItem("Automated label", "auto_label")
        self.patch_kind.addItem("Preview (label with edits)", "preview")
        self.patch_kind.addItem("An input band", "input")
        self.patch_kind.setCurrentIndex(max(self.patch_kind.findData(
            patch.get("kind", "auto_label")), 0))
        form.addRow("Patches from:", self.patch_kind)
        self.patch_input, self.patch_band = self._input_band_combos(patch.get("input"),
                                                                    patch.get("band"))
        prow = QHBoxLayout()
        prow.addWidget(self.patch_input)
        prow.addWidget(self.patch_band)
        form.addRow("Input band:", prow)
        self.conn_combo = QComboBox()
        self.conn_combo.addItem("8 (diagonal neighbours join)", 8)
        self.conn_combo.addItem("4", 4)
        self.conn_combo.setCurrentIndex(0 if int(self.cfg.get("connectivity", 8)) == 8 else 1)
        form.addRow("Connectivity:", self.conn_combo)
        lay.addWidget(grp)

        mask = self.cfg.get("edit_mask", {})
        grp = QGroupBox("Valid edit mask: which classes may be drawn where")
        form = QFormLayout(grp)
        self.mask_chk = QCheckBox("enabled")
        self.mask_chk.setChecked(bool(mask.get("enabled")))
        form.addRow(self.mask_chk)
        self.mask_input, self.mask_band = self._input_band_combos(mask.get("input"),
                                                                  mask.get("band"))
        mrow = QHBoxLayout()
        mrow.addWidget(self.mask_input)
        mrow.addWidget(self.mask_band)
        form.addRow("Mask input band:", mrow)
        self.rule_table = QTableWidget(0, 2)
        self.rule_table.setHorizontalHeaderLabels(["Mask values", "Allowed classes"])
        self.rule_table.horizontalHeader().setSectionResizeMode(
            enum(QHeaderView, "ResizeMode", "Stretch"))
        for rule in mask.get("rules", []):
            self._add_rule(rule)
        form.addRow(self.rule_table)
        rrow = QHBoxLayout()
        add = QPushButton("Add rule")
        add.clicked.connect(lambda: self._add_rule({}))
        rem = QPushButton("Remove rule")
        rem.clicked.connect(lambda: self.rule_table.removeRow(self.rule_table.currentRow()))
        rrow.addWidget(add)
        rrow.addWidget(rem)
        rrow.addStretch(1)
        form.addRow(rrow)
        self.other_edit = QLineEdit(_csv_text(mask.get("other_classes")))
        self.other_edit.setPlaceholderText("classes allowed on pixels no rule matches")
        form.addRow("Other pixels:", self.other_edit)
        self.req_edit = QLineEdit(_csv_text(mask.get("require_values")))
        self.req_edit.setPlaceholderText("mask values that must get a class (default: all rule "
                                         "values)")
        form.addRow("Must be labelled:", self.req_edit)
        lay.addWidget(grp)

        grp = QGroupBox("Accepting a label with unlabelled pixels")
        form = QFormLayout(grp)
        self.unl_combo = QComboBox()
        for key in UNLABELLED_ACCEPT:
            self.unl_combo.addItem(key, key)
        self.unl_combo.setCurrentIndex(max(self.unl_combo.findData(
            self.cfg.get("unlabelled_accept", "warn")), 0))
        form.addRow("When accepting:", self.unl_combo)
        self.unl_colour = QLineEdit(self.cfg.get("unlabelled_colour", "#ff00ff"))
        form.addRow("Highlight colour:", self.unl_colour)
        lay.addWidget(grp)
        lay.addStretch(1)
        return wid

    def _input_band_combos(self, input_name: Optional[str], band: Optional[str]):
        inp_cmb = QComboBox()
        inp_cmb.addItems(list(self.ds.inputs.keys()))
        band_cmb = QComboBox()

        def _bands(name: str) -> None:
            band_cmb.clear()
            inp = self.ds.inputs.get(name)
            band_cmb.addItems([b.name for b in inp.bands] if inp else [])

        inp_cmb.currentTextChanged.connect(_bands)
        if input_name:
            inp_cmb.setCurrentText(input_name)
        _bands(inp_cmb.currentText())
        if band:
            band_cmb.setCurrentText(str(band))
        return inp_cmb, band_cmb

    def _add_rule(self, rule: Dict[str, Any]) -> None:
        row = self.rule_table.rowCount()
        self.rule_table.insertRow(row)
        self.rule_table.setItem(row, 0, QTableWidgetItem(_csv_text(rule.get("values"))))
        self.rule_table.setItem(row, 1, QTableWidgetItem(_csv_text(rule.get("classes"))))

    def _rules(self) -> List[Dict[str, Any]]:
        out = []
        for row in range(self.rule_table.rowCount()):
            vals = _csv_numbers(self.rule_table.item(row, 0).text()
                                if self.rule_table.item(row, 0) else "")
            classes = _csv_numbers(self.rule_table.item(row, 1).text()
                                   if self.rule_table.item(row, 1) else "")
            if vals:
                out.append({"values": vals, "classes": [int(c) for c in classes]})
        return out

    # ------------------------------------------------------------------
    # Review
    # ------------------------------------------------------------------
    def _review_tab(self) -> QWidget:
        wid = QWidget()
        form = QFormLayout(wid)
        self.reviewer_edit = QLineEdit(self.reviewer)
        self.reviewer_edit.setToolTip("Stored for you only (not in the shared settings)")
        form.addRow("Reviewer name:", self.reviewer_edit)
        self.advance_chk = QCheckBox("move to the next label after a decision")
        self.advance_chk.setChecked(bool(self.cfg.get("auto_advance", True)))
        form.addRow("Auto-advance:", self.advance_chk)
        self.notes_edit = QLineEdit(", ".join(self.cfg.get("quick_notes", [])))
        form.addRow("Quick notes:", self.notes_edit)
        self.reasons_edit = QLineEdit(", ".join(self.cfg.get("exclude_reasons", [])))
        form.addRow("Exclude reasons:", self.reasons_edit)
        flt = self.cfg.get("filters", {})
        self.active_chk = QCheckBox("only chips that are active")
        self.active_chk.setChecked(bool(flt.get("active_only", True)))
        form.addRow("Queue:", self.active_chk)
        self.sql_edit = QLineEdit(flt.get("sql", ""))
        cols = ", ".join(self.ds.user_columns()[:6])
        self.sql_edit.setPlaceholderText(f"SQL on labels (l.) and chips (c.), e.g. "
                                         f"c.region = 'Asia'{' or c.' + cols.split(',')[0] + ' = …' if cols else ''}")
        form.addRow("Extra filter:", self.sql_edit)
        return wid

    # ------------------------------------------------------------------
    def _accept(self) -> None:
        image = self._image()
        if not image["bands"]:
            QMessageBox.warning(self, "Settings", "Choose at least one band.")
            return
        sql = self.sql_edit.text().strip()
        if sql:
            try:
                self.ds.labels(self.cfg.get("target") or self.ds.reviewable_targets()[0], sql)
            except Exception as err:  # pylint: disable=broad-except
                QMessageBox.warning(self, "Settings", f"The extra filter is not valid SQL:\n{err}")
                return
        try:
            rules = self._rules()
            other = [int(c) for c in _csv_numbers(self.other_edit.text())]
            req = _csv_numbers(self.req_edit.text())
            overlays = self._overlays()
            transparent = [int(v) for v in _csv_numbers(self.transparent_edit.text())]
        except ValueError as err:
            QMessageBox.warning(self, "Settings", f"Could not read a number: {err}")
            return
        cfg = self.cfg
        cfg["image"] = image
        name = self.preset_combo.currentText()
        if name and name in cfg.get("presets", {}):
            cfg["presets"][name] = copy.deepcopy(image)
            cfg["active_preset"] = name
        cfg["label_opacity"] = self.opacity_spin.value()
        cfg["label_transparent_classes"] = transparent
        cfg["show_preview"] = self.show_preview_chk.isChecked()
        cfg["show_auto_label"] = self.show_auto_chk.isChecked()
        cfg["show_current_label"] = self.show_cur_chk.isChecked()
        cfg["show_chip_boundary"] = self.boundary_chk.isChecked()
        cfg["zoom_margin"] = self.margin_spin.value()
        cfg["basemap"] = {"enabled": self.bmap_chk.isChecked(), "name": self.bmap_name.text(),
                          "url": self.bmap_url.text().strip(),
                          "zmax": cfg.get("basemap", {}).get("zmax", 19)}
        cfg["overlays"] = overlays
        cfg["patch_source"] = {"kind": self.patch_kind.currentData(),
                               "input": self.patch_input.currentText(),
                               "band": self.patch_band.currentText()}
        cfg["connectivity"] = self.conn_combo.currentData()
        cfg["edit_mask"] = {"enabled": self.mask_chk.isChecked(),
                            "input": self.mask_input.currentText(),
                            "band": self.mask_band.currentText(),
                            "rules": rules, "other_classes": other, "require_values": req}
        cfg["unlabelled_accept"] = self.unl_combo.currentData()
        cfg["unlabelled_colour"] = self.unl_colour.text().strip() or "#ff00ff"
        cfg["auto_advance"] = self.advance_chk.isChecked()
        cfg["quick_notes"] = [n.strip() for n in self.notes_edit.text().split(",") if n.strip()]
        cfg["exclude_reasons"] = [n.strip() for n in self.reasons_edit.text().split(",")
                                  if n.strip()]
        cfg.setdefault("filters", {})
        cfg["filters"]["active_only"] = self.active_chk.isChecked()
        cfg["filters"]["sql"] = sql
        self.reviewer = self.reviewer_edit.text().strip()
        self.accept()
