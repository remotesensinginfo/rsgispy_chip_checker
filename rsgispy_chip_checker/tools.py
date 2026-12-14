"""Map tools: patch fill, polygon/freehand drawing and deleting edits."""

from typing import Any, Callable, List, Optional

from qgis.core import QgsCoordinateTransform, QgsGeometry, QgsPointXY, QgsProject
from qgis.gui import QgsMapTool, QgsRubberBand
from qgis.PyQt.QtCore import pyqtSignal
from qgis.PyQt.QtGui import QColor

from . import burn
from .compat import has_modifier, key, left_button, polygon_geometry_type, right_button, \
    shift_modifier
from .session import ReviewError, ReviewSession


class _ChipTool(QgsMapTool):
    """Base: converts canvas points to the chip CRS and reports errors."""

    failed = pyqtSignal(str)
    done = pyqtSignal(str)

    def __init__(self, canvas: Any, session_getter: Callable[[], Optional[ReviewSession]],
                 class_getter: Callable[[], Optional[float]]):
        super().__init__(canvas)
        self.canvas = canvas
        self.session_getter = session_getter
        self.class_getter = class_getter

    def _session(self) -> Optional[ReviewSession]:
        sess = self.session_getter()
        if sess is None or sess.state is None:
            self.failed.emit("No chip is loaded.")
            return None
        return sess

    def _to_chip(self, sess: ReviewSession, point: QgsPointXY) -> QgsPointXY:
        src = self.canvas.mapSettings().destinationCrs()
        if src == sess.state.crs:
            return point
        xform = QgsCoordinateTransform(src, sess.state.crs, QgsProject.instance())
        return xform.transform(point)

    def _pixel(self, sess: ReviewSession, point: QgsPointXY):
        cpt = self._to_chip(sess, point)
        return burn.pixel_of(sess.state.transform, cpt.x(), cpt.y())

    def _class(self) -> Optional[float]:
        val = self.class_getter()
        if val is None:
            self.failed.emit("Pick a class first (number keys or the class key).")
        return val


class PatchFillTool(_ChipTool):
    """Click: edit the connected patch under the cursor. Shift+click: add to last edit."""

    def canvasReleaseEvent(self, event):  # noqa: N802 (Qt API)
        if event.button() != left_button():
            return
        self.fill_at(event.mapPoint(), has_modifier(event, shift_modifier()))

    def fill_at(self, point: QgsPointXY, add: bool = False) -> None:
        sess = self._session()
        if sess is None:
            return
        val = self._class()
        if val is None:
            return
        row, col = self._pixel(sess, point)
        height, width = sess.state.shape
        if not (0 <= row < height and 0 <= col < width):
            self.failed.emit("Click inside the chip.")
            return
        try:
            sess.patch_fill(row, col, val, add=add)
            self.done.emit(f"Patch set to class {val:g}.")
        except ReviewError as err:
            self.failed.emit(str(err))


class PolygonTool(_ChipTool):
    """
    Click to add vertices, right-click/Enter/double-click to finish,
    Backspace to undo a vertex, Esc to cancel. Holding the left button and
    dragging draws freehand.
    """

    def __init__(self, *args):
        super().__init__(*args)
        self.band = QgsRubberBand(self.canvas, polygon_geometry_type())
        col = QColor("#ff00ff")
        self.band.setStrokeColor(col)
        fill = QColor(col)
        fill.setAlpha(50)
        self.band.setFillColor(fill)
        self.band.setWidth(2)
        self.points: List[QgsPointXY] = []
        self._pressed = False
        self._dragged = False

    def _redraw(self, extra: Optional[QgsPointXY] = None) -> None:
        pts = list(self.points)
        if extra is not None:
            pts.append(extra)
        self.band.reset(polygon_geometry_type())
        for pt in pts:
            self.band.addPoint(pt, False)
        self.band.show()
        if pts:
            self.band.addPoint(pts[-1], True)

    def canvasPressEvent(self, event):  # noqa: N802
        if event.button() == left_button():
            self._pressed = True
            self._dragged = False

    def canvasMoveEvent(self, event):  # noqa: N802
        pt = event.mapPoint()
        if self._pressed:
            # Freehand: add a vertex every few screen pixels while dragging.
            if not self.points:
                self.points.append(pt)
            last = self.toCanvasCoordinates(self.points[-1])
            if (last - event.pos()).manhattanLength() >= 4:
                self.points.append(pt)
                self._dragged = True
            self._redraw()
        elif self.points:
            self._redraw(pt)

    def canvasReleaseEvent(self, event):  # noqa: N802
        if event.button() == right_button():
            self.finish()
            return
        if event.button() != left_button():
            return
        self._pressed = False
        if self._dragged:
            self._dragged = False
            self.finish()
            return
        self.points.append(event.mapPoint())
        self._redraw()

    def canvasDoubleClickEvent(self, event):  # noqa: N802
        self.finish()

    def keyPressEvent(self, event):  # noqa: N802
        k = event.key()
        if k == key("Escape"):
            self.reset()
        elif k in (key("Return"), key("Enter")):
            self.finish()
        elif k in (key("Backspace"), key("Delete")) and self.points:
            self.points.pop()
            self._redraw()
        else:
            event.ignore()

    def reset(self) -> None:
        self.points = []
        self._pressed = False
        self._dragged = False
        self.band.reset(polygon_geometry_type())

    def finish(self) -> None:
        pts = self.points
        self.reset()
        if len(pts) < 3:
            return
        sess = self._session()
        if sess is None:
            return
        val = self._class()
        if val is None:
            return
        chip_pts = [self._to_chip(sess, p) for p in pts]
        geom = QgsGeometry.fromPolygonXY([chip_pts + [chip_pts[0]]])
        if not geom.isGeosValid():
            geom = geom.makeValid()
        try:
            sess.polygon_edit(geom, val)
            self.done.emit(f"Polygon set to class {val:g}.")
        except ReviewError as err:
            self.failed.emit(str(err))

    def deactivate(self):
        self.reset()
        super().deactivate()


class DeleteEditTool(_ChipTool):
    """Click an edit of the current label to delete it (the newest one on top)."""

    def canvasReleaseEvent(self, event):  # noqa: N802
        if event.button() != left_button():
            return
        sess = self._session()
        if sess is None:
            return
        cpt = self._to_chip(sess, event.mapPoint())
        hits = sess.edits_at(cpt.x(), cpt.y())
        if not hits:
            self.failed.emit("No edit here.")
            return
        try:
            sess.delete_edit(hits[0]["edit_id"])
            self.done.emit(f"Edit {hits[0]['edit_id']} deleted.")
        except ReviewError as err:
            self.failed.emit(str(err))
