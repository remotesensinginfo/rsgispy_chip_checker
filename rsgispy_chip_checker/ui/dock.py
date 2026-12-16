"""The review dock: chip status, decisions, class key/picker, edit tools, display, info."""

import json
from typing import Any, Dict, List, Optional

from qgis.PyQt.QtCore import pyqtSignal
from qgis.PyQt.QtGui import QColor, QIcon, QPixmap
from qgis.PyQt.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDockWidget,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSlider,
    QTableWidget,
    QTableWidgetItem,
    QTextBrowser,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from ..compat import enum, qt
from ..dataset import STATUS_COLOURS, STATUSES, TargetInfo


def swatch(colour: str, size: int = 14) -> QIcon:
    pix = QPixmap(size, size)
    pix.fill(QColor(colour))
    return QIcon(pix)


def _button(text: str, tip: str = "", colour: Optional[str] = None) -> QPushButton:
    btn = QPushButton(text)
    btn.setToolTip(tip)
    btn.setFocusPolicy(qt("FocusPolicy", "NoFocus"))
    if colour:
        btn.setStyleSheet(f"QPushButton {{ font-weight: bold; color: white; background: {colour};"
                          f" border-radius: 3px; padding: 4px 6px; }}"
                          f"QPushButton:disabled {{ background: #bbbbbb; }}")
    return btn


def _flow_row(widgets: List[QWidget]) -> QWidget:
    wid = QWidget()
    lay = QHBoxLayout(wid)
    lay.setContentsMargins(0, 0, 0, 0)
    lay.setSpacing(3)
    for w in widgets:
        lay.addWidget(w)
    lay.addStretch(1)
    return wid


class ReviewDock(QDockWidget):
    """Emits requests; the plugin acts on them."""

    decisionRequested = pyqtSignal(str)
    skipRequested = pyqtSignal()
    excludeRequested = pyqtSignal()
    undoRequested = pyqtSignal()
    classSelected = pyqtSignal(object)  # value or None
    toolRequested = pyqtSignal(str)  # patch, polygon, delete, pan
    clearEditsRequested = pyqtSignal()
    presetChosen = pyqtSignal(str)
    stepChosen = pyqtSignal(object)  # step index or None (auto)
    settingsRequested = pyqtSignal()
    labelOpacityChanged = pyqtSignal(float)
    cycleLabelRequested = pyqtSignal()
    toggleLabelsRequested = pyqtSignal()
    contextRequested = pyqtSignal(str)  # earth, maps, wayback
    notesEdited = pyqtSignal(str)

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__("Chip checker", parent)
        self.setObjectName("RsgispyChipCheckerDock")
        self.setMinimumWidth(420)
        self.target: Optional[TargetInfo] = None
        self.class_keys: Dict[Any, str] = {}
        self._class_rows: Dict[int, int] = {}
        self._active_class: Optional[float] = None
        self._quick_notes: List[str] = []

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        body = QWidget()
        lay = QVBoxLayout(body)
        lay.setContentsMargins(4, 4, 4, 4)
        lay.setSpacing(6)
        scroll.setWidget(body)
        self.setWidget(scroll)

        # --- header -----------------------------------------------------
        self.title_lbl = QLabel("No dataset open")
        self.title_lbl.setStyleSheet("font-size: 15px; font-weight: bold;")
        self.title_lbl.setWordWrap(True)
        self.status_lbl = QLabel("")
        self.status_lbl.setStyleSheet("padding: 2px 6px; border-radius: 3px;")
        self.pos_lbl = QLabel("")
        self.warn_lbl = QLabel("")
        self.warn_lbl.setWordWrap(True)
        self.warn_lbl.setStyleSheet("color: #b71c1c; font-weight: bold;")
        lay.addWidget(self.title_lbl)
        lay.addWidget(_flow_row([self.status_lbl, self.pos_lbl]))
        lay.addWidget(self.warn_lbl)

        # --- decisions --------------------------------------------------
        grp = QGroupBox("Decision")
        glay = QGridLayout(grp)
        glay.setSpacing(3)
        self.accept_btn = _button("Accept (A)", "Confirm the label (corrected if it has edits)",
                                  STATUS_COLOURS["confirmed"])
        self.reject_btn = _button("Reject (R)", "Reject the label: it is not used for training",
                                  STATUS_COLOURS["rejected"])
        self.uncertain_btn = _button("Uncertain (U)", "Flag for a second look",
                                     STATUS_COLOURS["uncertain"])
        self.reset_btn = _button("Reset", "Set back to unchecked")
        self.skip_btn = _button("Skip (S)", "Move on without changing the status")
        self.exclude_btn = _button("Exclude chip (X)",
                                   "Set the chip inactive (bad data) / include it again")
        self.undo_btn = _button("Undo (Ctrl+Z)", "Undo the last decision or edit")
        glay.addWidget(self.accept_btn, 0, 0)
        glay.addWidget(self.reject_btn, 0, 1)
        glay.addWidget(self.uncertain_btn, 0, 2)
        glay.addWidget(self.reset_btn, 1, 0)
        glay.addWidget(self.skip_btn, 1, 1)
        glay.addWidget(self.undo_btn, 1, 2)
        glay.addWidget(self.exclude_btn, 2, 0, 1, 3)
        self.notes_edit = QLineEdit()
        self.notes_edit.setPlaceholderText("Review notes (saved with the decision)")
        self.notes_edit.editingFinished.connect(self._notes_done)
        glay.addWidget(self.notes_edit, 3, 0, 1, 3)
        self.quick_row = QWidget()
        self.quick_lay = QHBoxLayout(self.quick_row)
        self.quick_lay.setContentsMargins(0, 0, 0, 0)
        self.quick_lay.setSpacing(2)
        glay.addWidget(self.quick_row, 4, 0, 1, 3)
        lay.addWidget(grp)
        self.accept_btn.clicked.connect(lambda: self.decisionRequested.emit("confirmed"))
        self.reject_btn.clicked.connect(lambda: self.decisionRequested.emit("rejected"))
        self.uncertain_btn.clicked.connect(lambda: self.decisionRequested.emit("uncertain"))
        self.reset_btn.clicked.connect(lambda: self.decisionRequested.emit("unchecked"))
        self.skip_btn.clicked.connect(self.skipRequested.emit)
        self.exclude_btn.clicked.connect(self.excludeRequested.emit)
        self.undo_btn.clicked.connect(self.undoRequested.emit)

        # --- editing ----------------------------------------------------
        self.edit_grp = QGroupBox("Edit labels")
        elay = QVBoxLayout(self.edit_grp)
        elay.setSpacing(3)
        self.unlabelled_lbl = QLabel("")
        self.unlabelled_lbl.setWordWrap(True)
        elay.addWidget(self.unlabelled_lbl)
        self.tool_btns: Dict[str, QToolButton] = {}
        row = []
        for name, text, tip in (("patch", "Patch (F)", "Click a patch to give it the active class;"
                                 " Shift+click adds to the last edit; Space fills under the cursor"),
                                ("polygon", "Polygon (D)", "Click vertices, right-click to finish;"
                                 " drag to draw freehand"),
                                ("delete", "Delete (E)", "Click an edit to delete it"),
                                ("pan", "Pan (Esc)", "Back to panning")):
            btn = QToolButton()
            btn.setText(text)
            btn.setToolTip(tip)
            btn.setCheckable(name != "pan")
            btn.setFocusPolicy(qt("FocusPolicy", "NoFocus"))
            btn.clicked.connect(lambda _=False, n=name: self.toolRequested.emit(n))
            self.tool_btns[name] = btn
            row.append(btn)
        elay.addWidget(_flow_row(row))
        self.clear_btn = _button("Clear this label's edits")
        self.clear_btn.clicked.connect(self.clearEditsRequested.emit)
        self.active_lbl = QLabel("Active class: none")
        elay.addWidget(_flow_row([self.active_lbl, self.clear_btn]))
        self.class_table = QTableWidget(0, 4)
        self.class_table.setHorizontalHeaderLabels(["", "Key", "Class", "Pixels"])
        self.class_table.verticalHeader().setVisible(False)
        self.class_table.setSelectionBehavior(
            enum(QAbstractItemView, "SelectionBehavior", "SelectRows"))
        self.class_table.setSelectionMode(
            enum(QAbstractItemView, "SelectionMode", "SingleSelection"))
        self.class_table.setEditTriggers(
            enum(QAbstractItemView, "EditTrigger", "NoEditTriggers"))
        self.class_table.setFocusPolicy(qt("FocusPolicy", "NoFocus"))
        hdr = self.class_table.horizontalHeader()
        hdr.setSectionResizeMode(2, enum(QHeaderView, "ResizeMode", "Stretch"))
        for col in (0, 1, 3):
            hdr.setSectionResizeMode(col, enum(QHeaderView, "ResizeMode", "ResizeToContents"))
        self.class_table.setTextElideMode(qt("TextElideMode", "ElideRight"))
        self.class_table.setWordWrap(False)
        self.class_table.itemSelectionChanged.connect(self._class_clicked)
        elay.addWidget(self.class_table)
        lay.addWidget(self.edit_grp)

        # --- other keys -------------------------------------------------
        self.keys_grp = QGroupBox("Other layers")
        klay = QVBoxLayout(self.keys_grp)
        self.keys_lbl = QLabel("")
        self.keys_lbl.setWordWrap(True)
        self.keys_lbl.setTextFormat(qt("TextFormat", "RichText"))
        klay.addWidget(self.keys_lbl)
        lay.addWidget(self.keys_grp)

        # --- display ----------------------------------------------------
        grp = QGroupBox("Display")
        dlay = QGridLayout(grp)
        self.preset_combo = QComboBox()
        self.preset_combo.setFocusPolicy(qt("FocusPolicy", "NoFocus"))
        self.preset_combo.activated.connect(
            lambda i: self.presetChosen.emit(self.preset_combo.itemText(i)))
        settings_btn = _button("Settings…", "Band combination, stretch, overlays, editing rules")
        settings_btn.clicked.connect(self.settingsRequested.emit)
        dlay.addWidget(QLabel("Bands (B):"), 0, 0)
        dlay.addWidget(self.preset_combo, 0, 1)
        dlay.addWidget(settings_btn, 0, 2)
        self.step_lbl = QLabel("Step:")
        self.step_combo = QComboBox()
        self.step_combo.setFocusPolicy(qt("FocusPolicy", "NoFocus"))
        self.step_combo.activated.connect(
            lambda i: self.stepChosen.emit(self.step_combo.itemData(i)))
        dlay.addWidget(self.step_lbl, 1, 0)
        dlay.addWidget(self.step_combo, 1, 1, 1, 2)
        self.step_lbl.hide()
        self.step_combo.hide()
        self.opacity_slider = QSlider(qt("Orientation", "Horizontal"))
        self.opacity_slider.setRange(0, 100)
        self.opacity_slider.setValue(70)
        self.opacity_slider.setFocusPolicy(qt("FocusPolicy", "NoFocus"))
        self.opacity_slider.valueChanged.connect(
            lambda v: self.labelOpacityChanged.emit(v / 100.0))
        dlay.addWidget(QLabel("Label opacity:"), 2, 0)
        dlay.addWidget(self.opacity_slider, 2, 1, 1, 2)
        cyc = _button("Switch label (L)", "Preview / automated / current label")
        cyc.clicked.connect(self.cycleLabelRequested.emit)
        tog = _button("Hide labels (T)", "Toggle labels and overlays to see the image")
        tog.clicked.connect(self.toggleLabelsRequested.emit)
        dlay.addWidget(_flow_row([cyc, tog]), 3, 0, 1, 3)
        ctx = []
        for key, text in (("earth", "Google Earth"), ("maps", "Google Maps"),
                          ("wayback", "Esri Wayback")):
            btn = _button(text, "Open the chip centre in a web browser")
            btn.clicked.connect(lambda _=False, k=key: self.contextRequested.emit(k))
            ctx.append(btn)
        dlay.addWidget(_flow_row(ctx), 4, 0, 1, 3)
        lay.addWidget(grp)

        # --- chip info --------------------------------------------------
        grp = QGroupBox("Chip information")
        ilay = QVBoxLayout(grp)
        self.info_table = QTableWidget(0, 2)
        self.info_table.horizontalHeader().setVisible(False)
        self.info_table.verticalHeader().setVisible(False)
        self.info_table.horizontalHeader().setSectionResizeMode(
            1, enum(QHeaderView, "ResizeMode", "Stretch"))
        self.info_table.setEditTriggers(enum(QAbstractItemView, "EditTrigger", "NoEditTriggers"))
        self.info_table.setFocusPolicy(qt("FocusPolicy", "NoFocus"))
        self.info_table.setMinimumHeight(140)
        ilay.addWidget(self.info_table)
        self.history = QTextBrowser()
        self.history.setMaximumHeight(90)
        self.history.setFocusPolicy(qt("FocusPolicy", "NoFocus"))
        ilay.addWidget(QLabel("Review history:"))
        ilay.addWidget(self.history)
        lay.addWidget(grp)

        # --- progress ---------------------------------------------------
        grp = QGroupBox("Progress")
        play = QVBoxLayout(grp)
        self.progress = QProgressBar()
        self.progress_lbl = QLabel("")
        self.progress_lbl.setWordWrap(True)
        self.progress_lbl.setTextFormat(qt("TextFormat", "RichText"))
        play.addWidget(self.progress)
        play.addWidget(self.progress_lbl)
        lay.addWidget(grp)
        lay.addStretch(1)
        self.set_enabled(False)

    # ------------------------------------------------------------------
    def set_enabled(self, enabled: bool) -> None:
        for wid in (self.accept_btn, self.reject_btn, self.uncertain_btn, self.reset_btn,
                    self.skip_btn, self.exclude_btn, self.undo_btn, self.notes_edit,
                    self.edit_grp, self.quick_row):
            wid.setEnabled(enabled)

    def _notes_done(self) -> None:
        if self.notes_edit.isModified():
            self.notes_edit.setModified(False)
            self.notesEdited.emit(self.notes_edit.text())

    def notes(self) -> str:
        return self.notes_edit.text().strip()

    def set_quick_notes(self, notes: List[str]) -> None:
        while self.quick_lay.count():
            item = self.quick_lay.takeAt(0)
            if item.widget() is not None:
                item.widget().deleteLater()
        for note in notes:
            btn = QToolButton()
            btn.setText(note)
            btn.setFocusPolicy(qt("FocusPolicy", "NoFocus"))
            btn.clicked.connect(lambda _=False, n=note: self._add_note(n))
            self.quick_lay.addWidget(btn)
        self.quick_lay.addStretch(1)

    def _add_note(self, note: str) -> None:
        cur = self.notes_edit.text().strip()
        parts = [p.strip() for p in cur.split(";") if p.strip()]
        if note in parts:
            parts.remove(note)
        else:
            parts.append(note)
        self.notes_edit.setText("; ".join(parts))
        self.notesEdited.emit(self.notes_edit.text())

    # ------------------------------------------------------------------
    # Class key
    # ------------------------------------------------------------------
    def set_target(self, target: TargetInfo, class_keys: Dict[Any, str]) -> None:
        self.target = target
        self.class_keys = class_keys
        self.edit_grp.setVisible(target.is_editable)
        rows = [(c.value, c.colour, c.name, c.description) for c in target.classes]
        for special in target.special_values:
            if target.class_by_value(special) is None:
                rows.append((special, "#000000", "ignore / blank out",
                             "Ignored in training (use for ambiguous areas)"))
        self.class_table.setRowCount(len(rows))
        self._class_rows = {}
        for i, (val, colour, name, desc) in enumerate(rows):
            sw = QTableWidgetItem()
            sw.setIcon(swatch(colour))
            sw.setData(qt("ItemDataRole", "UserRole"), val)
            self.class_table.setItem(i, 0, sw)
            self.class_table.setItem(i, 1, QTableWidgetItem(class_keys.get(val, "")))
            item = QTableWidgetItem(f"{val}  {name}")
            item.setToolTip(desc or name)
            self.class_table.setItem(i, 2, item)
            self.class_table.setItem(i, 3, QTableWidgetItem(""))
            self._class_rows[int(val)] = i
        self.class_table.resizeRowsToContents()
        height = sum(self.class_table.rowHeight(r) for r in range(len(rows)))
        self.class_table.setMinimumHeight(min(height + 30, 420))

    def _class_clicked(self) -> None:
        rows = self.class_table.selectionModel().selectedRows()
        if not rows:
            return
        val = self.class_table.item(rows[0].row(), 0).data(qt("ItemDataRole", "UserRole"))
        self.classSelected.emit(val)

    def show_active_class(self, value: Optional[float]) -> None:
        self._active_class = value
        if value is None or self.target is None:
            self.active_lbl.setText("Active class: none")
            return
        cls = self.target.class_by_value(int(value))
        name = cls.name if cls else "ignore / blank out"
        self.active_lbl.setText(f"Active class: <b>{int(value)} {name}</b>")
        row = self._class_rows.get(int(value))
        if row is not None:
            self.class_table.blockSignals(True)
            self.class_table.selectRow(row)
            self.class_table.blockSignals(False)

    def show_counts(self, counts: Dict[int, int]) -> None:
        for val, row in self._class_rows.items():
            item = self.class_table.item(row, 3)
            if item is not None:
                n_px = counts.get(val)
                item.setText("" if not n_px else str(n_px))

    def show_allowed(self, allowed: Optional[List[int]]) -> None:
        """Grey out the classes that cannot be drawn under the cursor."""
        for val, row in self._class_rows.items():
            ok = allowed is None or val in allowed or (
                self.target is not None and val in self.target.special_values)
            for col in (1, 2):
                item = self.class_table.item(row, col)
                if item is not None:
                    item.setForeground(QColor("#000000" if ok else "#b0b0b0"))

    def set_tool(self, name: str) -> None:
        for key, btn in self.tool_btns.items():
            if btn.isCheckable():
                btn.setChecked(key == name)

    # ------------------------------------------------------------------
    # Per chip
    # ------------------------------------------------------------------
    def show_label(self, sess: Any) -> None:
        state = sess.state
        rec = sess.current
        if rec is None or state is None:
            self.title_lbl.setText("No label loaded")
            self.status_lbl.setText("")
            self.pos_lbl.setText("")
            self.warn_lbl.setText("")
            self.set_enabled(False)
            return
        self.set_enabled(True)
        chip = state.chip
        self.title_lbl.setText(f"{rec.chip_id}   <span style='font-weight:normal; "
                               f"font-size:11px'>label {rec.label_id}</span>")
        self.title_lbl.setTextFormat(qt("TextFormat", "RichText"))
        self.show_status(rec.status)
        self.pos_lbl.setText(f"{sess.pos + 1} / {len(sess.records)}")
        warns = []
        if chip.active is not None and int(chip.active) == 0:
            warns.append(f"Chip excluded ({chip.exclude_reason or 'no reason'})")
        if state.stale:
            warns.append("The label changed after it was reviewed (stale review)")
        if state.auto is None:
            warns.append("No automated label file")
        self.warn_lbl.setText("\n".join(warns))
        self.exclude_btn.setText("Include chip (X)" if chip.active is not None
                                 and int(chip.active) == 0 else "Exclude chip (X)")
        self.notes_edit.setText(rec.review_notes or "")
        self.notes_edit.setModified(False)
        self.show_info(sess)
        self.show_preview(sess)

    def show_status(self, status: str) -> None:
        colour = STATUS_COLOURS.get(status, "#9e9e9e")
        self.status_lbl.setText(status)
        self.status_lbl.setStyleSheet(f"padding: 2px 6px; border-radius: 3px; color: white; "
                                      f"background: {colour}; font-weight: bold;")

    def show_preview(self, sess: Any) -> None:
        state = sess.state
        if state is None:
            return
        self.show_counts(state.counts)
        n_un = state.n_unlabelled
        edits = f"{state.n_edits} edit{'s' if state.n_edits != 1 else ''}"
        if state.auto is None:
            self.unlabelled_lbl.setText("No automated label to edit.")
        elif n_un:
            self.unlabelled_lbl.setText(f"<span style='color:#c2185b; font-weight:bold'>"
                                        f"{n_un} pixels still without a class</span> · {edits}")
        else:
            self.unlabelled_lbl.setText(f"<span style='color:#2e7d32; font-weight:bold'>"
                                        f"Every pixel has a class</span> · {edits}")

    def show_info(self, sess: Any) -> None:
        state = sess.state
        rec = state.rec
        chip = state.chip
        rows = [("chip_id", chip.chip_id), ("label_id", rec.label_id),
                ("period", f"{rec.valid_start} – {rec.valid_end}"),
                ("crs", chip.proj_code), ("method", rec.method), ("priority", rec.priority),
                ("reviewer", rec.reviewer), ("reviewed_at", rec.reviewed_at),
                ("agreement", rec.agreement), ("edit_ids", rec.edit_ids)]
        for key in ("region", "split", "fold", "stratum", "valid_frac", "qa_flags", "notes"):
            if chip.attrs.get(key) not in (None, ""):
                rows.append((key, chip.attrs.get(key)))
        for key in sess.ds.user_columns():
            rows.append((key, chip.attrs.get(key)))
        if rec.class_counts:
            try:
                cc = json.loads(rec.class_counts)
                rows.append(("class_counts (auto)", ", ".join(f"{k}: {v}" for k, v in cc.items())))
            except ValueError:
                rows.append(("class_counts", rec.class_counts))
        rows = [(k, v) for k, v in rows if v not in (None, "")]
        self.info_table.setRowCount(len(rows))
        for i, (key, val) in enumerate(rows):
            if isinstance(val, float):
                val = f"{val:.4g}"
            self.info_table.setItem(i, 0, QTableWidgetItem(str(key)))
            self.info_table.setItem(i, 1, QTableWidgetItem(str(val)))
        self.info_table.resizeColumnToContents(0)
        hist = sess.ds.review_history(sess.target_name, rec.label_id)
        if hist:
            lines = [f"{h['logged_at'][:19].replace('T', ' ')}  {h['old_status']} → "
                     f"<b>{h['new_status']}</b>  {h['reviewer'] or ''}"
                     f"{'  (' + h['notes'] + ')' if h['notes'] else ''}" for h in hist]
            self.history.setHtml("<br>".join(lines))
        else:
            self.history.setHtml("<i>Not reviewed yet</i>")

    def show_progress(self, sess: Any) -> None:
        counts = sess.counts()
        total = len(sess.records)
        done = total - counts.get("unchecked", 0)
        self.progress.setRange(0, max(total, 1))
        self.progress.setValue(done)
        self.progress.setFormat(f"{done} / {total} reviewed (%p%)")
        parts = []
        for status in STATUSES:
            if counts.get(status):
                parts.append(f"<span style='color:{STATUS_COLOURS[status]}'>■</span> "
                             f"{status}: {counts[status]}")
        rate = sess.rate_per_hour()
        parts.append(f"<br>This session: {sess.session_reviews} reviewed"
                     f"{f' ({rate:.0f}/hour)' if sess.session_reviews >= 3 else ''}")
        self.progress_lbl.setText("  ".join(parts))

    def set_presets(self, names: List[str], active: Optional[str]) -> None:
        self.preset_combo.blockSignals(True)
        self.preset_combo.clear()
        self.preset_combo.addItems(names)
        if active in names:
            self.preset_combo.setCurrentIndex(names.index(active))
        self.preset_combo.blockSignals(False)

    def set_steps(self, inp: Any, active: Optional[int]) -> None:
        multi = inp is not None and inp.steps > 1
        self.step_lbl.setVisible(multi)
        self.step_combo.setVisible(multi)
        self.step_combo.blockSignals(True)
        self.step_combo.clear()
        if multi:
            self.step_combo.addItem("auto (label period)", None)
            for idx in range(inp.steps):
                self.step_combo.addItem(inp.step_label(idx), idx)
            pos = self.step_combo.findData(active)
            self.step_combo.setCurrentIndex(max(pos, 0))
        self.step_combo.blockSignals(False)

    def set_other_keys(self, html: str) -> None:
        self.keys_lbl.setText(html)
        self.keys_grp.setVisible(bool(html))
