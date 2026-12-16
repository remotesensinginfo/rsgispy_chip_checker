"""The QGIS plugin: toolbar, keyboard shortcuts and the wiring between parts."""

import os
import traceback
from typing import Any, Callable, Dict, List, Optional

from qgis.core import QgsApplication, QgsCoordinateReferenceSystem, QgsCoordinateTransform, \
    QgsPointXY, QgsProject, QgsSettings
from qgis.PyQt.QtCore import QUrl
from qgis.PyQt.QtGui import QDesktopServices, QIcon, QKeySequence
from qgis.PyQt.QtWidgets import (
    QApplication,
    QComboBox,
    QCompleter,
    QFileDialog,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QToolButton,
)

from . import config as cfgmod
from .compat import QAction, QShortcut, enum, msg_level, qt
from .dataset import STATUS_COLOURS, ChipDataset, ChipDatasetError, match_chip_text
from .layers import ChipLayers
from .session import ReviewError, ReviewSession, default_reviewer
from .tools import DeleteEditTool, PatchFillTool, PolygonTool
from .ui.dock import ReviewDock
from .ui.settings_dialog import SettingsDialog, compute_dataset_stats

PLUGIN_NAME = "Chip checker"
SETTINGS_KEY = "rsgispy_chip_checker"
STATUS_FILTERS = ["all", "unchecked", "reviewed", "confirmed", "corrected", "uncertain",
                  "rejected"]
SHIFT_DIGITS = ")!@#$%^&*("  # US layout characters of Shift+0..Shift+9


def class_key_map(values: List[int]) -> Dict[int, List[str]]:
    """
    Keyboard keys for class values: the digit itself for 0-9 and Shift+digit
    for 10-19 when every value is in 0-19; otherwise by position (1..9, 0,
    then Shift+1..).
    """
    out: Dict[int, List[str]] = {}
    if values and all(0 <= v <= 19 for v in values):
        for val in values:
            digit = val % 10
            out[val] = [str(digit)] if val < 10 else [f"Shift+{digit}", SHIFT_DIGITS[digit]]
        return out
    order = "1234567890"
    for i, val in enumerate(values[:20]):
        digit = order[i % 10]
        out[val] = [digit] if i < 10 else [f"Shift+{digit}", SHIFT_DIGITS[int(digit)]]
    return out


class ChipCheckerPlugin:
    def __init__(self, iface: Any):
        self.iface = iface
        self.canvas = iface.mapCanvas()
        self.plugin_dir = os.path.dirname(__file__)
        self.ds: Optional[ChipDataset] = None
        self.cfg: Dict[str, Any] = {}
        self.session: Optional[ReviewSession] = None
        self.layers: Optional[ChipLayers] = None
        self.active_class: Optional[float] = None
        self.class_keys: Dict[int, List[str]] = {}
        self.shortcuts: List[QShortcut] = []
        self.class_shortcuts: List[QShortcut] = []
        self.actions: List[QAction] = []
        self.toolbar = None
        self.dock: Optional[ReviewDock] = None
        self.tools: Dict[str, Any] = {}
        self.cursor_point: Optional[QgsPointXY] = None
        self.settings = QgsSettings()

    # ------------------------------------------------------------------
    # GUI setup
    # ------------------------------------------------------------------
    def icon(self, name: str = "icon.svg") -> QIcon:
        return QIcon(os.path.join(self.plugin_dir, "icons", name))

    def _action(self, text: str, slot: Callable, tip: str = "", icon: Optional[QIcon] = None,
                toolbar: bool = True) -> QAction:
        act = QAction(icon, text, self.iface.mainWindow()) if icon else \
            QAction(text, self.iface.mainWindow())
        act.setToolTip(tip or text)
        act.triggered.connect(lambda _=False: self._safe(slot))
        if toolbar:
            self.toolbar.addAction(act)
        self.actions.append(act)
        return act

    def initGui(self):  # noqa: N802 (QGIS API)
        self.toolbar = self.iface.addToolBar(PLUGIN_NAME)
        self.toolbar.setObjectName("RsgispyChipCheckerToolbar")

        open_btn = QToolButton()
        open_btn.setIcon(self.icon())
        open_btn.setText("Open chips")
        open_btn.setToolTip("Open an rsgispy chip dataset (any folder inside it)")
        open_btn.setToolButtonStyle(qt("ToolButtonStyle", "ToolButtonTextBesideIcon"))
        open_btn.setPopupMode(enum(QToolButton, "ToolButtonPopupMode", "MenuButtonPopup"))
        open_btn.clicked.connect(lambda: self._safe(self.choose_dataset))
        self.recent_menu = QMenu(open_btn)
        self.recent_menu.aboutToShow.connect(self._fill_recent)
        open_btn.setMenu(self.recent_menu)
        self.toolbar.addWidget(open_btn)
        self.toolbar.addSeparator()

        self.nav_actions = [
            self._action("⏮", lambda: self.session.first(), "First label"),
            self._action("◀", lambda: self.session.previous(), "Previous label (← or P)"),
        ]
        self.chip_box = QLineEdit()
        self.chip_box.setPlaceholderText("chip no. or id (G)")
        self.chip_box.setMaximumWidth(170)
        self.chip_box.setToolTip("Type a chip number (42, 00042) or id and press Enter")
        self.chip_box.returnPressed.connect(lambda: self._safe(self.goto_typed_chip))
        self.toolbar.addWidget(self.chip_box)
        self.nav_actions += [
            self._action("▶", lambda: self.session.next(), "Next label (→ or N)"),
            self._action("⏭", lambda: self.session.last(), "Last label"),
            self._action("⏩ unchecked", lambda: self.session.next_unchecked(),
                         "Next unchecked label (Ctrl+→)"),
        ]
        self.toolbar.addSeparator()
        self.filter_combo = QComboBox()
        self.filter_combo.addItems(STATUS_FILTERS)
        self.filter_combo.setToolTip("Labels in the queue, by status")
        self.filter_combo.activated.connect(lambda _i: self._safe(self.filter_changed))
        self.toolbar.addWidget(QLabel(" Show: "))
        self.toolbar.addWidget(self.filter_combo)
        self.list_act = self._action("ID list…", self.load_id_list,
                                     "Review only the label/chip ids listed in a text or CSV "
                                     "file (e.g. a review sample); cancel to clear")
        self.status_lbl = QLabel("  no dataset  ")
        self.toolbar.addWidget(self.status_lbl)
        self.toolbar.addSeparator()
        self.dock_act = self._action("Panel", self.toggle_dock, "Show or hide the review panel")
        self.settings_act = self._action("Settings", self.open_settings, "Review settings")
        self.close_act = self._action("Close", self.close_dataset, "Close the dataset")
        self.plugin_act = QAction(self.icon(), "Open chip dataset…", self.iface.mainWindow())
        self.plugin_act.triggered.connect(lambda _=False: self._safe(self.choose_dataset))
        self.iface.addPluginToMenu(PLUGIN_NAME, self.plugin_act)

        self.dock = ReviewDock(self.iface.mainWindow())
        self.iface.addDockWidget(qt("DockWidgetArea", "RightDockWidgetArea"), self.dock)
        self.dock.hide()
        self._connect_dock()

        self.tools = {
            "patch": PatchFillTool(self.canvas, lambda: self.session, lambda: self.active_class),
            "polygon": PolygonTool(self.canvas, lambda: self.session, lambda: self.active_class),
            "delete": DeleteEditTool(self.canvas, lambda: self.session,
                                     lambda: self.active_class),
        }
        for tool in self.tools.values():
            tool.failed.connect(lambda t: self.msg(t, "Warning", 3))
            tool.done.connect(lambda t: self.msg(t, "Info", 1))
        self.canvas.mapToolSet.connect(self._map_tool_changed)
        self.canvas.xyCoordinates.connect(self._cursor_moved)
        self._make_shortcuts()
        self._set_enabled(False)

    def unload(self):
        try:
            self.close_dataset()
        except Exception:  # pylint: disable=broad-except
            pass
        for sc in self.shortcuts + self.class_shortcuts:
            sc.setEnabled(False)
            sc.deleteLater()
        self.shortcuts = []
        self.class_shortcuts = []
        try:
            self.canvas.mapToolSet.disconnect(self._map_tool_changed)
            self.canvas.xyCoordinates.disconnect(self._cursor_moved)
        except (TypeError, RuntimeError):
            pass
        for tool in self.tools.values():
            if self.canvas.mapTool() is tool:
                self.canvas.unsetMapTool(tool)
        self.iface.removePluginMenu(PLUGIN_NAME, self.plugin_act)
        if self.dock is not None:
            self.iface.removeDockWidget(self.dock)
            self.dock.deleteLater()
            self.dock = None
        if self.toolbar is not None:
            self.toolbar.deleteLater()
            self.toolbar = None

    def _connect_dock(self) -> None:
        d = self.dock
        d.decisionRequested.connect(lambda s: self._safe(self.decide, s))
        d.skipRequested.connect(lambda: self._safe(self.skip))
        d.excludeRequested.connect(lambda: self._safe(self.toggle_exclude))
        d.undoRequested.connect(lambda: self._safe(self.undo))
        d.classSelected.connect(self.set_active_class)
        d.toolRequested.connect(self.set_tool)
        d.clearEditsRequested.connect(lambda: self._safe(self.clear_edits))
        d.presetChosen.connect(lambda n: self._safe(self.apply_preset, n))
        d.stepChosen.connect(lambda s: self._safe(self.apply_step, s))
        d.settingsRequested.connect(lambda: self._safe(self.open_settings))
        d.labelOpacityChanged.connect(self.set_label_opacity)
        d.cycleLabelRequested.connect(lambda: self._safe(self.cycle_label))
        d.toggleLabelsRequested.connect(lambda: self._safe(self.toggle_labels))
        d.contextRequested.connect(lambda k: self._safe(self.open_context, k))
        d.notesEdited.connect(lambda t: self._safe(self.save_notes, t))

    def _make_shortcuts(self) -> None:
        def add(seq: str, slot: Callable, needs_session: bool = True) -> None:
            sc = QShortcut(QKeySequence(seq), self.canvas)
            sc.setContext(qt("ShortcutContext", "WidgetWithChildrenShortcut"))

            def _run():
                if needs_session and (self.session is None or self.session.state is None):
                    return
                self._safe(slot)

            sc.activated.connect(_run)
            sc.activatedAmbiguously.connect(_run)
            self.shortcuts.append(sc)

        add("A", lambda: self.decide("confirmed"))
        add("R", lambda: self.decide("rejected"))
        add("U", lambda: self.decide("uncertain"))
        add("S", self.skip)
        add("X", self.toggle_exclude)
        add("Ctrl+Z", self.undo)
        for seq in ("Right", "N"):
            add(seq, lambda: self.session.next())
        for seq in ("Left", "P"):
            add(seq, lambda: self.session.previous())
        add("Ctrl+Right", lambda: self.session.next_unchecked())
        add("G", self.focus_chip_box, needs_session=False)
        add("F", lambda: self.set_tool("patch"))
        add("D", lambda: self.set_tool("polygon"))
        add("E", lambda: self.set_tool("delete"))
        add("Esc", self.escape, needs_session=False)
        add("L", self.cycle_label)
        add("T", self.toggle_labels)
        add("B", self.cycle_preset)
        add("Space", self.fill_at_cursor)
        add("I", lambda: self.set_active_class(self._ignore_value()))

    def _make_class_shortcuts(self) -> None:
        for sc in self.class_shortcuts:
            sc.setEnabled(False)
            sc.deleteLater()
        self.class_shortcuts = []
        for val, seqs in self.class_keys.items():
            for seq in seqs:
                sc = QShortcut(QKeySequence(seq), self.canvas)
                sc.setContext(qt("ShortcutContext", "WidgetWithChildrenShortcut"))
                sc.activated.connect(lambda v=val: self.set_active_class(v))
                sc.activatedAmbiguously.connect(lambda v=val: self.set_active_class(v))
                self.class_shortcuts.append(sc)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def msg(self, text: str, level: str = "Info", duration: int = 4) -> None:
        self.iface.messageBar().pushMessage(PLUGIN_NAME, text, msg_level(level), duration)

    def _safe(self, func: Callable, *args) -> Any:
        """Run a handler, reporting errors in the message bar instead of raising."""
        try:
            return func(*args)
        except (ReviewError, ChipDatasetError) as err:
            self.msg(str(err), "Warning", 5)
        except Exception as err:  # pylint: disable=broad-except
            QgsApplication.messageLog().logMessage(traceback.format_exc(), PLUGIN_NAME,
                                                   msg_level("Critical"))
            self.msg(f"{type(err).__name__}: {err} (details in the log)", "Critical", 8)
        return None

    def _set_enabled(self, enabled: bool) -> None:
        for act in self.nav_actions + [self.settings_act, self.close_act, self.list_act]:
            act.setEnabled(enabled)
        self.chip_box.setEnabled(enabled)
        self.filter_combo.setEnabled(enabled)

    def save_cfg(self) -> None:
        if self.ds is not None:
            try:
                cfgmod.save_config(self.ds, self.cfg)
            except OSError as err:
                self.msg(f"Could not save the settings: {err}", "Warning")

    def _ignore_value(self) -> Optional[float]:
        if self.session is None:
            return None
        special = self.session.target.special_values
        return float(special[0]) if special else None

    # ------------------------------------------------------------------
    # Opening and closing
    # ------------------------------------------------------------------
    def _recent(self) -> List[str]:
        val = self.settings.value(f"{SETTINGS_KEY}/recent", [])
        if isinstance(val, str):
            val = [val] if val else []
        return [v for v in (val or []) if v]

    def _fill_recent(self) -> None:
        self.recent_menu.clear()
        recent = self._recent()
        if not recent:
            act = self.recent_menu.addAction("No recent datasets")
            act.setEnabled(False)
        for path in recent:
            act = self.recent_menu.addAction(path)
            act.triggered.connect(lambda _=False, p=path: self._safe(self.open_dataset, p))

    def choose_dataset(self) -> None:
        start = self._recent()[0] if self._recent() else os.path.expanduser("~")
        path = QFileDialog.getExistingDirectory(self.iface.mainWindow(),
                                                "Choose a folder in an rsgispy chip dataset",
                                                start)
        if path:
            self.open_dataset(path)

    def open_dataset(self, path: str) -> None:
        ds = ChipDataset(path)
        targets = ds.reviewable_targets()
        if not targets:
            raise ChipDatasetError("The dataset has no target to review.")
        cfg = cfgmod.load_config(ds)
        target = cfg.get("target") if cfg.get("target") in targets else None
        if target is None:
            if len(targets) == 1:
                target = targets[0]
            else:
                target, ok = QInputDialog.getItem(self.iface.mainWindow(), PLUGIN_NAME,
                                                  "Target to review:", targets, 0, False)
                if not ok:
                    return
        self.close_dataset()
        cfg["target"] = target
        self.ds = ds
        self.cfg = cfg
        reviewer = self.settings.value(f"{SETTINGS_KEY}/reviewer", "") or default_reviewer()
        self.session = ReviewSession(ds, cfg, target, reviewer)
        self.layers = ChipLayers(self.iface, self.session)
        self.session.chipLoaded.connect(lambda: self._safe(self._chip_loaded))
        self.session.previewUpdated.connect(lambda: self._safe(self._preview_updated))
        self.session.statusChanged.connect(lambda _l, _s: self._safe(self._status_changed))
        self.session.queueChanged.connect(lambda: self._safe(self._queue_changed))
        self.session.message.connect(lambda lvl, txt: self.msg(txt, lvl))

        tgt = self.session.target
        values = [c.value for c in tgt.classes] + [v for v in tgt.special_values
                                                   if tgt.class_by_value(v) is None]
        self.class_keys = class_key_map([c.value for c in tgt.classes])
        for val in tgt.special_values:
            if tgt.class_by_value(val) is None:
                self.class_keys.setdefault(val, ["I"])
        self._make_class_shortcuts()
        labels = {v: " / ".join(s for s in seqs if len(s) > 1 or s.isalnum())
                  for v, seqs in self.class_keys.items()}
        self.dock.set_target(tgt, labels)
        self.dock.set_quick_notes(cfg.get("quick_notes", []))
        self.dock.set_presets(list(cfg.get("presets", {}).keys()), cfg.get("active_preset"))
        self._sync_step_dock()
        self.dock.opacity_slider.blockSignals(True)
        self.dock.opacity_slider.setValue(int(round(100 * float(cfg.get("label_opacity", 0.7)))))
        self.dock.opacity_slider.blockSignals(False)
        self.filter_combo.setCurrentText(cfg.get("filters", {}).get("status", "all"))
        self.set_active_class(self.active_class if self.active_class in values else None)
        self._remember(ds.root)
        self.dock.show()
        self._set_enabled(True)
        self._ensure_dataset_stats()
        QApplication.setOverrideCursor(qt("CursorShape", "WaitCursor"))
        try:
            self.session.start()
        finally:
            QApplication.restoreOverrideCursor()
        self.msg(f"Opened '{ds.title}' ({len(self.session.records)} labels in the queue).",
                 "Success", 3)
        self.canvas.setFocus()

    def _remember(self, root: str) -> None:
        recent = [root] + [p for p in self._recent() if p != root]
        self.settings.setValue(f"{SETTINGS_KEY}/recent", recent[:8])

    def close_dataset(self) -> None:
        for tool in self.tools.values():
            if self.canvas.mapTool() is tool:
                self.canvas.unsetMapTool(tool)
        if self.layers is not None:
            self.layers.remove_all()
        self.layers = None
        self.session = None
        if self.ds is not None:
            self.ds.close()
        self.ds = None
        if self.dock is not None:
            self.dock.set_steps(None, None)
            self.dock.show_label(_Empty())
        self.status_lbl.setText("  no dataset  ")
        self._set_enabled(False)

    def _ensure_dataset_stats(self) -> None:
        """Compute the dataset-wide percentiles the stretch needs (once, then cached)."""
        img = self.cfg.get("image", {})
        stretch = img.get("stretch", {})
        if stretch.get("mode") != "dataset" or not img.get("input"):
            return
        key = f"{float(stretch.get('low', 2)):g}-{float(stretch.get('high', 98)):g}"
        stats = self.cfg.setdefault("dataset_stats", {}).setdefault(img["input"], {})
        if key in stats:
            return
        self.msg("Computing dataset-wide stretch from 50 chips…", "Info", 2)
        QApplication.setOverrideCursor(qt("CursorShape", "WaitCursor"))
        try:
            stats[key] = compute_dataset_stats(self.ds, img["input"],
                                               float(stretch.get("low", 2)),
                                               float(stretch.get("high", 98)))
        finally:
            QApplication.restoreOverrideCursor()
        self.save_cfg()

    # ------------------------------------------------------------------
    # Session events
    # ------------------------------------------------------------------
    def _chip_loaded(self) -> None:
        sess = self.session
        if sess is None:
            return
        if self.layers is not None and sess.state is not None:
            self.layers.load_chip()
        self.dock.show_label(sess)
        self.dock.show_progress(sess)
        self.dock.set_other_keys(self._legend_html())
        self._update_status_label()
        rec = sess.current
        if rec is not None:
            self.chip_box.setText(rec.chip_id)

    def _legend_html(self) -> str:
        """Key of the paletted overlays and the review statuses."""
        parts = []
        for name, desc, entries in (self.layers.legend if self.layers else []):
            items = " ".join(
                f"<span style='color:{c}'>■</span>&nbsp;{v}" if c not in ("none", "")
                else f"□&nbsp;{v}" for v, c in entries)
            parts.append(f"<b>{name}</b>: {items}"
                         + (f"<br><span style='color:#666'>{desc}</span>" if desc else ""))
        colour = self.cfg.get("unlabelled_colour", "#ff00ff")
        parts.append(f"<span style='color:{colour}'>■</span>&nbsp;pixels still without a class"
                     " &nbsp; <span style='color:#cccc00'>┅</span>&nbsp;chip boundary")
        return "<br>".join(parts)

    def _preview_updated(self) -> None:
        if self.layers is not None:
            self.layers.update_preview()
        if self.session is not None:
            self.dock.show_preview(self.session)

    def _status_changed(self) -> None:
        sess = self.session
        self.dock.show_label(sess)
        self.dock.show_progress(sess)
        self._update_status_label()

    def _queue_changed(self) -> None:
        sess = self.session
        comp = QCompleter(sorted(set(sess.chip_ids())), self.chip_box)
        comp.setCaseSensitivity(qt("CaseSensitivity", "CaseInsensitive"))
        comp.setFilterMode(qt("MatchFlag", "MatchContains"))
        self.chip_box.setCompleter(comp)
        self.dock.show_progress(sess)

    def _update_status_label(self) -> None:
        sess = self.session
        rec = sess.current if sess else None
        if rec is None:
            self.status_lbl.setText("  empty queue  ")
            return
        colour = STATUS_COLOURS.get(rec.status, "#9e9e9e")
        counts = sess.counts()
        self.status_lbl.setText(
            f"  {sess.pos + 1}/{len(sess.records)}  <b style='color:{colour}'>{rec.status}</b>"
            f"  ({counts.get('unchecked', 0)} unchecked)  ")

    # ------------------------------------------------------------------
    # Navigation
    # ------------------------------------------------------------------
    def focus_chip_box(self) -> None:
        self.chip_box.setFocus()
        self.chip_box.selectAll()

    def goto_typed_chip(self) -> None:
        sess = self.session
        if sess is None:
            return
        text = self.chip_box.text()
        cid = match_chip_text(text, sess.chip_ids())
        if cid is None:
            all_ids = [r.chip_id for r in self.ds.labels(sess.target_name)]
            other = match_chip_text(text, all_ids)
            if other:
                self.msg(f"Chip '{other}' is not in the queue: change the filters (Show: all, "
                         "Settings ▸ Review) to reach it.", "Warning", 5)
            else:
                self.msg(f"No chip matches '{text}'.", "Warning", 3)
            return
        sess.goto_chip(cid)
        self.canvas.setFocus()

    def filter_changed(self) -> None:
        if self.session is None:
            return
        self.cfg.setdefault("filters", {})["status"] = self.filter_combo.currentText()
        self.session.start()
        self.canvas.setFocus()

    def load_id_list(self) -> None:
        if self.session is None:
            return
        path, _ = QFileDialog.getOpenFileName(self.iface.mainWindow(),
                                              "Label or chip ids to review (cancel to clear)",
                                              self.ds.root, "Text/CSV (*.txt *.csv);;All (*)")
        n_recs = self.session.load_id_list(path or None)
        self.list_act.setText("ID list ✓" if path else "ID list…")
        self.msg(f"{n_recs} labels in the queue" + (" (from the ID list)." if path else "."),
                 "Info", 3)
        self.session.start()

    def skip(self) -> None:
        self.session.next()

    # ------------------------------------------------------------------
    # Decisions
    # ------------------------------------------------------------------
    def decide(self, status: str) -> None:
        sess = self.session
        state = sess.state
        if state is None:
            return
        if status == "confirmed" and state.n_unlabelled > 0:
            mode = self.cfg.get("unlabelled_accept", "warn")
            text = f"{state.n_unlabelled} pixels of {state.rec.chip_id} still have no class."
            if mode == "block":
                self.msg(text + " Label them (or blank them out with the ignore class) before "
                         "accepting.", "Warning", 5)
                return
            if mode == "warn":
                ans = QMessageBox.question(
                    self.iface.mainWindow(), PLUGIN_NAME, text + "\n\nAccept anyway?",
                    enum(QMessageBox, "StandardButton", "Yes")
                    | enum(QMessageBox, "StandardButton", "No"),
                    enum(QMessageBox, "StandardButton", "No"))
                if ans != enum(QMessageBox, "StandardButton", "Yes"):
                    self.canvas.setFocus()
                    return
        set_to = sess.decide(status, self.dock.notes())
        if set_to == "corrected" and status == "confirmed":
            self.msg("Accepted with edits: status 'corrected'. Run rsgispy apply_label_edits "
                     "later to write the corrected label files.", "Info", 3)
        self.canvas.setFocus()
        if self.cfg.get("auto_advance", True) and status != "unchecked":
            if not sess.next_unchecked():
                self._status_changed()

    def save_notes(self, text: str) -> None:
        if self.session is not None and self.session.current is not None:
            if (self.session.current.review_notes or "") != (text or ""):
                self.session.set_notes(text)

    def toggle_exclude(self) -> None:
        sess = self.session
        chip = sess.state.chip
        if chip.active is not None and int(chip.active) == 0:
            sess.set_chip_active(True)
            self.msg(f"Chip {chip.chip_id} included again.", "Info", 2)
            self.dock.show_label(sess)
            return
        reasons = self.cfg.get("exclude_reasons", []) or ["bad data"]
        reason, ok = QInputDialog.getItem(self.iface.mainWindow(), PLUGIN_NAME,
                                          f"Exclude chip {chip.chip_id} (active = 0) because:",
                                          reasons, 0, True)
        self.canvas.setFocus()
        if not ok:
            return
        sess.set_chip_active(False, reason.strip() or None)
        self.msg(f"Chip {chip.chip_id} excluded ({reason}).", "Info", 2)
        self.dock.show_label(sess)
        if self.cfg.get("auto_advance", True):
            sess.next_unchecked()

    def undo(self) -> None:
        what = self.session.undo()
        self.msg(f"Undone: {what}." if what else "Nothing to undo.", "Info", 2)
        if self.session.state is not None:
            self.dock.show_label(self.session)
            self.dock.show_progress(self.session)
            self._update_status_label()

    # ------------------------------------------------------------------
    # Editing
    # ------------------------------------------------------------------
    def set_active_class(self, value: Any) -> None:
        self.active_class = None if value is None else float(value)
        if self.dock is not None:
            self.dock.show_active_class(self.active_class)
        if self.layers is not None:
            self.layers.set_class_variable(self.active_class)
        if self.active_class is not None and self.session is not None and \
                self.canvas.mapTool() not in self.tools.values() and \
                self.session.target.is_editable:
            self.set_tool("patch")

    def set_tool(self, name: str) -> None:
        if name == "pan" or name not in self.tools:
            self.iface.actionPan().trigger()
            self.dock.set_tool("pan")
            return
        if self.session is None or not self.session.target.is_editable:
            return
        self.canvas.setMapTool(self.tools[name])
        self.dock.set_tool(name)
        self.canvas.setFocus()

    def _map_tool_changed(self, new_tool: Any, _old: Any = None) -> None:
        if self.dock is None:
            return
        for name, tool in self.tools.items():
            if tool is new_tool:
                self.dock.set_tool(name)
                return
        self.dock.set_tool("")

    def escape(self) -> None:
        tool = self.canvas.mapTool()
        poly = self.tools.get("polygon")
        if tool is poly and poly.points:
            poly.reset()
            return
        self.set_tool("pan")

    def _cursor_moved(self, point: QgsPointXY) -> None:
        self.cursor_point = QgsPointXY(point)
        sess = self.session
        if sess is None or sess.state is None or self.dock is None:
            return
        if sess.state.mask_band is None:
            return
        try:
            src = self.canvas.mapSettings().destinationCrs()
            cpt = point
            if src != sess.state.crs:
                cpt = QgsCoordinateTransform(src, sess.state.crs, QgsProject.instance()
                                             ).transform(point)
            from .burn import pixel_of  # pylint: disable=import-outside-toplevel
            row, col = pixel_of(sess.state.transform, cpt.x(), cpt.y())
            self.dock.show_allowed(sess.allowed_classes_at(row, col))
        except Exception:  # pylint: disable=broad-except
            pass

    def fill_at_cursor(self) -> None:
        if self.cursor_point is None:
            return
        self.tools["patch"].fill_at(self.cursor_point, add=False)

    def clear_edits(self) -> None:
        sess = self.session
        if sess.state is None or sess.state.n_edits == 0:
            return
        ans = QMessageBox.question(
            self.iface.mainWindow(), PLUGIN_NAME,
            f"Delete the edits of label {sess.state.rec.label_id}? (Undo restores them one by "
            "one.)",
            enum(QMessageBox, "StandardButton", "Yes") | enum(QMessageBox, "StandardButton", "No"),
            enum(QMessageBox, "StandardButton", "No"))
        if ans == enum(QMessageBox, "StandardButton", "Yes"):
            n_del = sess.clear_edits()
            self.msg(f"{n_del} edits deleted.", "Info", 2)

    # ------------------------------------------------------------------
    # Display
    # ------------------------------------------------------------------
    def _sync_step_dock(self) -> None:
        if self.ds is None or self.dock is None:
            return
        img = self.cfg.get("image", {})
        inp = self.ds.inputs.get(img.get("input"))
        step = img.get("step")
        try:
            active = inp.step_index(step) if inp is not None else None
        except ChipDatasetError:
            active = None
        self.dock.set_steps(inp, active)

    def apply_step(self, step: Optional[int]) -> None:
        if self.session is None:
            return
        self.cfg.setdefault("image", {})["step"] = step
        self.save_cfg()
        if self.layers is not None:
            self.session.reload_image()
            self.layers.restyle_image()
        self._sync_step_dock()
        self.canvas.setFocus()

    def apply_preset(self, name: str) -> None:
        pre = self.cfg.get("presets", {}).get(name)
        if not pre:
            return
        old_img = self.cfg.get("image", {})
        img = dict(pre)
        if img.get("step") is None and img.get("input") == old_img.get("input") and \
                old_img.get("step") is not None:
            img["step"] = old_img["step"]
        self.cfg["image"] = img
        self.cfg["active_preset"] = name
        self.save_cfg()
        self._ensure_dataset_stats()
        if self.layers is not None:
            self.session._load_state()  # image path may depend on the input
            self.layers.restyle_image()
        self.dock.set_presets(list(self.cfg.get("presets", {}).keys()), name)
        self._sync_step_dock()
        self.canvas.setFocus()

    def cycle_preset(self) -> None:
        names = list(self.cfg.get("presets", {}).keys())
        if not names:
            return
        cur = self.cfg.get("active_preset")
        nxt = names[(names.index(cur) + 1) % len(names)] if cur in names else names[0]
        self.apply_preset(nxt)
        self.msg(f"Bands: {nxt}", "Info", 1)

    def set_label_opacity(self, opacity: float) -> None:
        self.cfg["label_opacity"] = opacity
        if self.layers is not None:
            self.layers.set_label_opacity(opacity)

    def cycle_label(self) -> None:
        if self.layers is not None:
            shown = self.layers.cycle_label()
            if shown:
                self.msg(f"Showing the {shown}.", "Info", 1)

    def toggle_labels(self) -> None:
        if self.layers is not None:
            vis = self.layers.toggle_labels()
            self.msg("Labels shown." if vis else "Labels hidden (T to show).", "Info", 1)

    def toggle_dock(self) -> None:
        self.dock.setVisible(not self.dock.isVisible())

    def open_context(self, kind: str) -> None:
        state = self.session.state if self.session else None
        if state is None:
            return
        x, y = state.chip.centre
        xform = QgsCoordinateTransform(state.crs, QgsCoordinateReferenceSystem("EPSG:4326"),
                                       QgsProject.instance())
        pt = xform.transform(QgsPointXY(x, y))
        lat, lon = pt.y(), pt.x()
        dist = max(state.chip.xmax - state.chip.xmin, state.chip.ymax - state.chip.ymin)
        urls = {
            "earth": f"https://earth.google.com/web/@{lat:.6f},{lon:.6f},0a,{dist * 1.6:.0f}d,"
                     f"35y,0h,0t,0r",
            "maps": f"https://www.google.com/maps/@{lat:.6f},{lon:.6f},{dist * 1.6:.0f}m/"
                    f"data=!3m1!1e3",
            "wayback": f"https://livingatlas.arcgis.com/wayback/#mapCenter={lon:.6f}%2C"
                       f"{lat:.6f}%2C14",
        }
        QDesktopServices.openUrl(QUrl(urls[kind]))

    def open_settings(self) -> None:
        if self.ds is None:
            return
        dlg = SettingsDialog(self.ds, self.cfg, self.session.reviewer, self.iface.mainWindow())
        if not dlg.exec():
            return
        self.cfg.clear()
        self.cfg.update(dlg.cfg)
        if dlg.reviewer:
            self.session.reviewer = dlg.reviewer
            self.settings.setValue(f"{SETTINGS_KEY}/reviewer", dlg.reviewer)
        self.save_cfg()
        self._ensure_dataset_stats()
        self.dock.set_quick_notes(self.cfg.get("quick_notes", []))
        self.dock.set_presets(list(self.cfg.get("presets", {}).keys()),
                              self.cfg.get("active_preset"))
        self._sync_step_dock()
        if self.layers is not None:
            self.layers.update_basemap()
        pos = self.session.pos
        self.session.build_queue()
        if self.session.records:
            self.session.goto(min(max(pos, 0), len(self.session.records) - 1))


class _Empty:
    """Stand-in session for an empty dock."""

    state = None
    current = None
