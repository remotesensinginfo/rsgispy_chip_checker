"""
Per-dataset review settings, shared through ``<dataset>/review/chipreview.json``.

The settings are a plain JSON document (a dict). :func:`default_config`
guesses sensible values from ``dataset.json``; :func:`load_config` merges a
saved file over those defaults so new keys appear for old files.
User-only preferences (reviewer name, recent datasets) are kept in
QgsSettings by the plugin, not here.
"""

import copy
import json
import os
from typing import Any, Dict, List, Optional

from .dataset import ChipDataset, InputInfo

CONFIG_NAME = "chipreview.json"
CONFIG_VERSION = 1

QUALITATIVE = ["#e41a1c", "#4daf4a", "#377eb8", "#ff7f00", "#984ea3", "#ffff33",
               "#a65628", "#f781bf", "#999999", "#66c2a5", "#fc8d62", "#8da0cb"]

DEFAULT_BASEMAP = ("https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/"
                   "MapServer/tile/{z}/{y}/{x}")

UNLABELLED_ACCEPT = ("allow", "warn", "block")


def config_path(ds: ChipDataset) -> str:
    return os.path.join(ds.review_dir, CONFIG_NAME)


def _find_band(inp: InputInfo, *names: str) -> Optional[str]:
    for want in names:
        for bnd in inp.bands:
            if want in (bnd.name, bnd.common_name):
                return bnd.name
    return None


def image_presets(inp: InputInfo) -> Dict[str, List[str]]:
    """Band combinations that the input supports (by band name)."""
    combos = {
        "True colour": ("red", "green", "blue"),
        "SWIR/NIR/Red": (("swir1", "swir16"), "nir", "red"),
        "NIR/Red/Green": ("nir", "red", "green"),
        "NIR/SWIR/Red": ("nir", ("swir1", "swir16"), "red"),
    }
    out: Dict[str, List[str]] = {}
    for name, combo in combos.items():
        bands = []
        for want in combo:
            wants = want if isinstance(want, tuple) else (want,)
            found = _find_band(inp, *wants)
            if found is None:
                break
            bands.append(found)
        if len(bands) == 3:
            out[name] = bands
    if not out:
        names = [b.name for b in inp.bands]
        if len(names) >= 3:
            out["Bands 1/2/3"] = names[:3]
        elif names:
            out[f"{names[0]} (grey)"] = [names[0]]
    return out


def _image_input(ds: ChipDataset) -> Optional[InputInfo]:
    for inp in ds.inputs.values():
        if len(inp.bands) >= 3:
            return inp
    return next(iter(ds.inputs.values()), None)


def default_config(ds: ChipDataset) -> Dict[str, Any]:
    """Settings guessed from ``dataset.json``."""
    inp = _image_input(ds)
    presets: Dict[str, Dict[str, Any]] = {}
    image: Dict[str, Any] = {"input": None, "step": None, "bands": [],
                             "stretch": {"mode": "dataset", "low": 2.0, "high": 98.0,
                                         "min": None, "max": None},
                             "gamma": 1.0, "brightness": 0, "contrast": 0}
    if inp is not None:
        for name, bands in image_presets(inp).items():
            pre = copy.deepcopy(image)
            pre["input"] = inp.name
            pre["bands"] = bands
            presets[name] = pre
        first = next(iter(presets))
        image = copy.deepcopy(presets[first])
    active = next(iter(presets), None)

    overlays = []
    for name, other in ds.inputs.items():
        if inp is not None and name == inp.name:
            continue
        for bnd in other.bands:
            integer = other.dtype.startswith(("uint", "int"))
            overlays.append({"input": name, "band": bnd.name,
                             "style": "paletted" if integer and bnd.index == 1 else "grey",
                             "palette": {}, "visible": bnd.index == 1 and integer,
                             "opacity": 0.6, "min": None, "max": None})

    target = None
    reviewable = ds.reviewable_targets()
    if len(reviewable) == 1:
        target = reviewable[0]

    return {
        "version": CONFIG_VERSION,
        "target": target,
        "image": image,
        "presets": presets,
        "active_preset": active,
        "overlays": overlays,
        "dataset_stats": {},
        "label_opacity": 0.6,
        # Classes not drawn on the label layers, so the image shows through
        # (class 0 is usually background / no change).
        "label_transparent_classes": [0] if any(
            c.value == 0 for t in ds.targets.values() for c in t.classes) else [],
        "show_auto_label": False,
        "show_current_label": False,
        "show_preview": True,
        "show_chip_boundary": True,
        "basemap": {"enabled": False, "name": "Esri World Imagery", "url": DEFAULT_BASEMAP,
                    "zmax": 19},
        "zoom_margin": 0.05,
        "edit_mask": {"enabled": False, "input": None, "band": None, "rules": [],
                      "other_classes": [], "require_values": []},
        "patch_source": {"kind": "auto_label", "input": None, "band": None},
        "connectivity": 8,
        "auto_advance": True,
        "unlabelled_accept": "warn",
        "unlabelled_colour": "#ff00ff",
        "quick_notes": ["cloud", "misregistration", "not change", "ambiguous"],
        "exclude_reasons": ["cloud", "bad data", "misregistration", "duplicate"],
        "filters": {"status": "all", "active_only": True, "sql": ""},
    }


def _merge(base: Dict[str, Any], over: Dict[str, Any]) -> Dict[str, Any]:
    out = copy.deepcopy(base)
    for key, val in over.items():
        if isinstance(val, dict) and isinstance(out.get(key), dict) and key not in (
                "presets", "dataset_stats", "palette"):
            out[key] = _merge(out[key], val)
        else:
            out[key] = copy.deepcopy(val)
    return out


def load_config(ds: ChipDataset) -> Dict[str, Any]:
    """The saved settings merged over the defaults (defaults if no file)."""
    cfg = default_config(ds)
    path = config_path(ds)
    if os.path.isfile(path):
        with open(path, encoding="utf-8") as fh:
            saved = json.load(fh)
        if isinstance(saved, dict):
            cfg = _merge(cfg, saved)
    return cfg


def save_config(ds: ChipDataset, cfg: Dict[str, Any]) -> str:
    """Write the settings (atomically) and return the file path."""
    path = config_path(ds)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, indent=2, sort_keys=False)
        fh.write("\n")
    os.replace(tmp, path)
    return path


def palette_for(values: List[int], palette: Dict[str, str]) -> Dict[int, str]:
    """Colours for integer values: the saved palette, else qualitative colours."""
    out = {}
    for i, val in enumerate(sorted(values)):
        out[val] = palette.get(str(val)) or QUALITATIVE[i % len(QUALITATIVE)]
    return out


def mask_rule_summary(mask: Dict[str, Any]) -> str:
    if not mask.get("enabled"):
        return "off"
    parts = []
    for rule in mask.get("rules", []):
        parts.append(f"{rule.get('values')} -> classes {rule.get('classes')}")
    if mask.get("other_classes"):
        parts.append(f"elsewhere -> classes {mask['other_classes']}")
    return f"{mask.get('input')}.{mask.get('band')}: " + "; ".join(parts)
