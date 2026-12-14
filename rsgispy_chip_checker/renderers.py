"""Raster and vector renderers built from the review settings."""

from typing import Dict, List, Optional, Sequence, Tuple

from qgis.core import (
    QgsCategorizedSymbolRenderer,
    QgsContrastEnhancement,
    QgsFillSymbol,
    QgsMultiBandColorRenderer,
    QgsPalettedRasterRenderer,
    QgsRasterLayer,
    QgsRendererCategory,
    QgsSingleBandGrayRenderer,
    QgsVectorLayer,
)
from qgis.PyQt.QtGui import QColor

from .compat import enum
from .dataset import TargetInfo


def _stretch(layer: QgsRasterLayer, band: int, vmin: float, vmax: float) -> QgsContrastEnhancement:
    cen = QgsContrastEnhancement(layer.dataProvider().dataType(band))
    cen.setContrastEnhancementAlgorithm(
        enum(QgsContrastEnhancement, "ContrastEnhancementAlgorithm", "StretchToMinimumMaximum"))
    cen.setMinimumValue(float(vmin))
    cen.setMaximumValue(float(vmax))
    return cen


def set_filters(layer: QgsRasterLayer, gamma: float = 1.0, brightness: int = 0,
                contrast: int = 0) -> None:
    flt = layer.brightnessFilter()
    if flt is not None:
        flt.setBrightness(int(brightness))
        flt.setContrast(int(contrast))
        if hasattr(flt, "setGamma"):
            flt.setGamma(float(gamma))


def multiband(layer: QgsRasterLayer, bands: Sequence[int], ranges: Sequence[Tuple[float, float]]
              ) -> None:
    """RGB composite of three bands stretched to the given (min, max)."""
    prov = layer.dataProvider()
    rend = QgsMultiBandColorRenderer(prov, int(bands[0]), int(bands[1]), int(bands[2]))
    rend.setRedContrastEnhancement(_stretch(layer, bands[0], *ranges[0]))
    rend.setGreenContrastEnhancement(_stretch(layer, bands[1], *ranges[1]))
    rend.setBlueContrastEnhancement(_stretch(layer, bands[2], *ranges[2]))
    layer.setRenderer(rend)


def grey(layer: QgsRasterLayer, band: int, vmin: float, vmax: float, opacity: float = 1.0
         ) -> None:
    rend = QgsSingleBandGrayRenderer(layer.dataProvider(), int(band))
    rend.setContrastEnhancement(_stretch(layer, band, vmin, vmax))
    rend.setOpacity(float(opacity))
    layer.setRenderer(rend)


def paletted(layer: QgsRasterLayer, band: int, entries: Dict[int, Tuple[str, str]],
             opacity: float = 1.0) -> None:
    """
    Paletted renderer. ``entries`` maps value -> (colour, label); a colour
    of ``none`` (or empty) leaves the value transparent.
    """
    classes = []
    for val in sorted(entries):
        colour, label = entries[val]
        if not colour or str(colour).lower() in ("none", "transparent"):
            continue
        classes.append(QgsPalettedRasterRenderer.Class(float(val), QColor(colour), label))
    rend = QgsPalettedRasterRenderer(layer.dataProvider(), int(band), classes)
    rend.setOpacity(float(opacity))
    layer.setRenderer(rend)


def label_entries(target: TargetInfo, transparent: Sequence[int] = ()
                  ) -> Dict[int, Tuple[str, str]]:
    """Palette of the target classes; ``transparent`` classes are not drawn."""
    hide = {int(v) for v in transparent}
    return {c.value: ("none" if c.value in hide else c.colour, f"{c.value} {c.name}")
            for c in target.classes}


def mask_style(layer: QgsRasterLayer, colour: str, label: str = "unlabelled") -> None:
    paletted(layer, 1, {1: (colour, label)}, opacity=1.0)


def edits_style(layer: QgsVectorLayer, target: TargetInfo, fill_alpha: int = 90) -> None:
    """Edit polygons coloured by class (value) with a dark outline."""
    cats: List[QgsRendererCategory] = []
    values = [(c.value, c.colour, f"{c.value} {c.name}") for c in target.classes]
    for special in target.special_values:
        if target.class_by_value(special) is None:
            values.append((special, "#000000", f"{special} ignore/blank"))
    for val, colour, label in values:
        col = QColor(colour)
        fill = QColor(col)
        fill.setAlpha(fill_alpha)
        sym = QgsFillSymbol.createSimple({
            "color": f"{fill.red()},{fill.green()},{fill.blue()},{fill.alpha()}",
            "outline_color": f"{col.darker(160).red()},{col.darker(160).green()},"
                             f"{col.darker(160).blue()},255",
            "outline_width": "0.5",
            "style": "solid" if val not in target.special_values else "b_diagonal",
        })
        cats.append(QgsRendererCategory(float(val), sym, label))
    rend = QgsCategorizedSymbolRenderer("value", cats)
    layer.setRenderer(rend)


def outline_style(layer: QgsVectorLayer, colour: str = "#ffff00", width: float = 0.6) -> None:
    from qgis.core import QgsSingleSymbolRenderer  # pylint: disable=import-outside-toplevel

    sym = QgsFillSymbol.createSimple({"color": "0,0,0,0", "style": "no",
                                      "outline_color": colour, "outline_width": str(width),
                                      "outline_style": "dash"})
    layer.setRenderer(QgsSingleSymbolRenderer(sym))


def colour_or_none(colour: Optional[str]) -> Optional[QColor]:
    if not colour or str(colour).lower() in ("none", "transparent"):
        return None
    return QColor(colour)
