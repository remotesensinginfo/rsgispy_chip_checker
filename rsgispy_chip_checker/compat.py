"""
Small helpers so the plugin runs on QGIS 3 (Qt5) and QGIS 4 (Qt6).

Qt6 and QGIS 4 only accept scoped enum names (``Qt.Key.Key_A``) while old
PyQt5/QGIS builds may only have the flat ones (``Qt.Key_A``); :func:`enum`
tries the scoped name first.
"""

from typing import Any

from qgis.PyQt.QtCore import Qt

try:  # Qt6
    from qgis.PyQt.QtGui import QAction, QActionGroup, QShortcut  # type: ignore
except ImportError:  # Qt5
    from qgis.PyQt.QtWidgets import QAction, QActionGroup, QShortcut  # type: ignore

from qgis.core import Qgis


def enum(owner: Any, scope: str, name: str) -> Any:
    """``owner.scope.name`` if it exists, else ``owner.name``."""
    scoped = getattr(owner, scope, None)
    if scoped is not None and hasattr(scoped, name):
        return getattr(scoped, name)
    return getattr(owner, name)


def qt(scope: str, name: str) -> Any:
    return enum(Qt, scope, name)


def key(name: str) -> Any:
    """A Qt key code, e.g. ``key('A')`` or ``key('Right')``."""
    return qt("Key", f"Key_{name}")


def msg_level(name: str) -> Any:
    """A Qgis message level: Info, Warning, Critical, Success."""
    return enum(Qgis, "MessageLevel", name)


def polygon_geometry_type() -> Any:
    if hasattr(Qgis, "GeometryType"):
        return Qgis.GeometryType.Polygon
    from qgis.core import QgsWkbTypes  # pylint: disable=import-outside-toplevel
    return QgsWkbTypes.PolygonGeometry


def point_geometry_type() -> Any:
    if hasattr(Qgis, "GeometryType"):
        return Qgis.GeometryType.Point
    from qgis.core import QgsWkbTypes  # pylint: disable=import-outside-toplevel
    return QgsWkbTypes.PointGeometry


def left_button() -> Any:
    return qt("MouseButton", "LeftButton")


def right_button() -> Any:
    return qt("MouseButton", "RightButton")


def shift_modifier() -> Any:
    return qt("KeyboardModifier", "ShiftModifier")


def has_modifier(event: Any, modifier: Any) -> bool:
    return bool(event.modifiers() & modifier)


__all__ = ["QAction", "QActionGroup", "QShortcut", "enum", "qt", "key", "msg_level",
           "polygon_geometry_type", "point_geometry_type", "left_button", "right_button",
           "shift_modifier", "has_modifier"]
