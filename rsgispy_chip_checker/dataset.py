"""
Read-only model of an rsgispy chip dataset: ``dataset.json`` and the
``chips.gpkg`` index (read with :mod:`sqlite3`, opened read-only).

Nothing in this module imports QGIS so it can be unit tested on its own.
Writes to the index go through QGIS/OGR (see :mod:`.session`) so that the
GeoPackage triggers (R-tree, review log) run.
"""

import json
import os
import re
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

DATASET_TYPE = "rsgispy_chip_dataset"
STATUSES = ("unchecked", "confirmed", "corrected", "uncertain", "rejected")
REVIEWED_STATUSES = ("confirmed", "corrected", "uncertain", "rejected")

STATUS_COLOURS = {
    "unchecked": "#9e9e9e",
    "confirmed": "#2e7d32",
    "corrected": "#1565c0",
    "uncertain": "#ef6c00",
    "rejected": "#c62828",
}


class ChipDatasetError(Exception):
    """Raised when a folder is not a usable rsgispy chip dataset."""


@dataclass
class ClassInfo:
    value: int
    name: str
    colour: str
    description: str = ""


@dataclass
class BandInfo:
    index: int  # 1-based band number in the chip file
    name: str
    common_name: Optional[str] = None
    scale: Optional[float] = None
    offset: Optional[float] = None


def _parse_steps(raw: Any) -> Tuple[int, List[str]]:
    """Parse ``dataset.json`` input ``steps`` (an int count or list of step names)."""
    if isinstance(raw, (list, tuple)):
        names = [str(s) for s in raw]
        return (len(names), names) if names else (1, ["0"])
    if raw is None or isinstance(raw, bool) or raw == "" or raw == 0:
        n_steps = 1
    else:
        n_steps = max(1, int(raw))
    return n_steps, [str(i) for i in range(n_steps)]


@dataclass
class InputInfo:
    name: str
    description: str
    dtype: str
    nodata: Optional[float]
    steps: int
    bands: List[BandInfo]
    step_names: List[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not self.step_names:
            self.step_names = [str(i) for i in range(max(1, int(self.steps)))]

    def step_index(self, step: Any) -> Optional[int]:
        """0-based step index from a step name or number (``None`` -> ``None``)."""
        if step is None:
            return None
        if isinstance(step, int) and not isinstance(step, bool):
            if 0 <= step < self.steps:
                return step
            raise ChipDatasetError(f"Input '{self.name}' has no step '{step}'.")
        text = str(step)
        if text in self.step_names:
            return self.step_names.index(text)
        if text.isdigit():
            idx = int(text)
            if 0 <= idx < self.steps:
                return idx
        raise ChipDatasetError(f"Input '{self.name}' has no step '{step}'.")

    def step_name(self, index: int) -> str:
        if 0 <= index < len(self.step_names):
            return self.step_names[index]
        return str(index)

    def step_label(self, index: int) -> str:
        """Display label for a step (``name (step i)`` when named, else ``i``)."""
        name = self.step_name(index)
        return str(index) if name == str(index) else f"{name} (step {index})"

    def band_index(self, band: Any) -> int:
        """1-based band index from a band name, common name or number."""
        if isinstance(band, int):
            return band
        if isinstance(band, str) and band.isdigit():
            return int(band)
        for bnd in self.bands:
            if band in (bnd.name, bnd.common_name):
                return bnd.index
        raise ChipDatasetError(f"Input '{self.name}' has no band '{band}'.")

    def band_name(self, index: int) -> str:
        for bnd in self.bands:
            if bnd.index == index:
                return bnd.name
        return f"band {index}"


@dataclass
class TargetInfo:
    name: str
    task: str
    description: str
    nodata: Optional[float]
    ignore_value: Optional[float]
    classes: List[ClassInfo]
    derived_from: Optional[str] = None

    @property
    def is_pixel(self) -> bool:
        return self.task in ("segmentation", "pixel_regression")

    @property
    def is_editable(self) -> bool:
        """Whether label_edits polygons with class values apply (segmentation)."""
        return self.task == "segmentation"

    @property
    def layer_name(self) -> str:
        return f"target_{self.name}"

    def class_by_value(self, value: Any) -> Optional[ClassInfo]:
        for cls in self.classes:
            if cls.value == value:
                return cls
        return None

    @property
    def special_values(self) -> List[int]:
        vals = []
        for val in (self.ignore_value, self.nodata):
            if val is not None and int(val) not in vals:
                vals.append(int(val))
        return vals


@dataclass
class LabelRecord:
    """One row of a ``target_<name>`` layer, joined with its chip."""

    fid: int
    label_id: str
    chip_id: str
    status: str
    valid_start: Optional[str]
    valid_end: Optional[str]
    priority: Optional[float]
    label_path: Optional[str]
    auto_label_path: Optional[str]
    reviewer: Optional[str] = None
    reviewed_at: Optional[str] = None
    review_notes: Optional[str] = None
    reviewed_sha256: Optional[str] = None
    edit_ids: Optional[str] = None
    agreement: Optional[float] = None
    class_counts: Optional[str] = None
    method: Optional[str] = None
    active: Optional[int] = 1
    extra: Dict[str, Any] = field(default_factory=dict)


@dataclass
class ChipInfo:
    fid: int
    chip_id: str
    proj_code: str
    xmin: float
    ymin: float
    xmax: float
    ymax: float
    width: int
    height: int
    active: Optional[int]
    exclude_reason: Optional[str]
    attrs: Dict[str, Any]

    @property
    def res_x(self) -> float:
        return (self.xmax - self.xmin) / self.width

    @property
    def res_y(self) -> float:
        return (self.ymax - self.ymin) / self.height

    @property
    def centre(self) -> Tuple[float, float]:
        return ((self.xmin + self.xmax) / 2.0, (self.ymin + self.ymax) / 2.0)


def find_dataset_root(path: str) -> str:
    """
    The dataset folder containing ``path``: ``path`` itself or the first
    parent with an rsgispy ``dataset.json``.
    """
    cur = os.path.abspath(path)
    if os.path.isfile(cur):
        cur = os.path.dirname(cur)
    while True:
        spec = os.path.join(cur, "dataset.json")
        if os.path.isfile(spec):
            try:
                with open(spec, encoding="utf-8") as fh:
                    doc = json.load(fh)
            except (OSError, ValueError):
                doc = {}
            if isinstance(doc, dict) and doc.get("type") == DATASET_TYPE:
                return cur
        parent = os.path.dirname(cur)
        if parent == cur:
            raise ChipDatasetError(
                f"No rsgispy chip dataset (dataset.json with type '{DATASET_TYPE}') "
                f"found in or above '{path}'."
            )
        cur = parent


_NUM_RE = re.compile(r"(\d+)")


def chip_number(chip_id: str) -> Optional[int]:
    """The last run of digits in a chip id (``gmwchng_00042`` -> 42)."""
    nums = _NUM_RE.findall(chip_id or "")
    return int(nums[-1]) if nums else None


def match_chip_text(text: str, chip_ids: Sequence[str]) -> Optional[str]:
    """
    The chip id the user means by ``text``: an exact id, a unique id
    ending with the text, or a chip whose number equals the number typed
    (``42``, ``00042``).
    """
    text = (text or "").strip()
    if not text:
        return None
    if text in chip_ids:
        return text
    low = text.lower()
    for cid in chip_ids:
        if cid.lower() == low:
            return cid
    if text.isdigit():
        num = int(text)
        hits = [cid for cid in chip_ids if chip_number(cid) == num]
        if len(hits) >= 1:
            return hits[0]
    ends = [cid for cid in chip_ids if cid.lower().endswith(low)]
    if len(ends) == 1:
        return ends[0]
    return None


def _to_float(val: Any) -> Optional[float]:
    if val is None:
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


class ChipDataset:
    """An rsgispy chip dataset folder."""

    def __init__(self, path: str):
        self.root = find_dataset_root(path)
        with open(os.path.join(self.root, "dataset.json"), encoding="utf-8") as fh:
            self.spec: Dict[str, Any] = json.load(fh)
        self.id = self.spec.get("id") or os.path.basename(self.root)
        self.title = self.spec.get("title") or self.id
        self.index_path = os.path.join(self.root, self.spec.get("index", "chips.gpkg"))
        if not os.path.isfile(self.index_path):
            raise ChipDatasetError(f"The index '{self.index_path}' does not exist.")
        self.index_crs = self.spec.get("index_crs", "EPSG:4326")
        self.accepted_statuses = list(self.spec.get("accepted_statuses", ["confirmed", "corrected"]))
        self.inputs: Dict[str, InputInfo] = {}
        for name, ispec in (self.spec.get("inputs") or {}).items():
            bands = []
            for i, bnd in enumerate(ispec.get("bands") or [], start=1):
                if isinstance(bnd, str):
                    bnd = {"name": bnd}
                bands.append(BandInfo(index=i, name=bnd.get("name", f"b{i}"),
                                      common_name=bnd.get("common_name"),
                                      scale=_to_float(bnd.get("scale")),
                                      offset=_to_float(bnd.get("offset"))))
            n_steps, step_names = _parse_steps(ispec.get("steps", 1))
            self.inputs[name] = InputInfo(name=name, description=ispec.get("description", ""),
                                          dtype=ispec.get("dtype", ""),
                                          nodata=_to_float(ispec.get("nodata")),
                                          steps=n_steps, bands=bands, step_names=step_names)
        self.targets: Dict[str, TargetInfo] = {}
        for name, tspec in (self.spec.get("targets") or {}).items():
            classes = [ClassInfo(value=int(c["value"]), name=str(c.get("name", c["value"])),
                                 colour=str(c.get("colour") or c.get("color") or "#888888"),
                                 description=str(c.get("description", "")))
                       for c in (tspec.get("classes") or [])]
            self.targets[name] = TargetInfo(
                name=name, task=str(tspec.get("task", "")),
                description=str(tspec.get("description", "")),
                nodata=_to_float(tspec.get("nodata")),
                ignore_value=_to_float(tspec.get("ignore_value")),
                classes=classes, derived_from=tspec.get("derived_from"))
        self.review_dir = os.path.join(self.root, "review")
        self._con: Optional[sqlite3.Connection] = None
        self._chip_cols: Optional[List[str]] = None
        self._label_cols: Dict[str, List[str]] = {}

    # ------------------------------------------------------------------
    # Paths and connections
    # ------------------------------------------------------------------
    def resolve(self, path: Optional[str]) -> Optional[str]:
        if not path:
            return None
        if os.path.isabs(path) or "://" in path or path.startswith("/vsi"):
            return path
        return os.path.normpath(os.path.join(self.root, path))

    @contextmanager
    def connect(self):
        """
        The connection used to read the index (``PRAGMA query_only``: it
        cannot write). It is kept open until :meth:`close`, and not opened
        with ``mode=ro``: in a WAL GeoPackage, read-only and short-lived
        connections break the reads of QGIS/OGR in the same process (e.g.
        when the ``-wal``/``-shm`` files do not exist yet).
        """
        if self._con is None:
            self._con = sqlite3.connect(self.index_path, timeout=10)
            self._con.execute("PRAGMA query_only = ON")
        yield self._con

    def close(self) -> None:
        if self._con is not None:
            self._con.close()
            self._con = None

    def __del__(self):
        try:
            self.close()
        except Exception:  # pylint: disable=broad-except
            pass

    def reviewable_targets(self) -> List[str]:
        """Pixel targets that are reviewed (not derived from another target)."""
        return [n for n, t in self.targets.items() if t.derived_from is None]

    def table_columns(self, table: str) -> List[str]:
        with self.connect() as con:
            return [r[1] for r in con.execute(f'PRAGMA table_info("{table}")')]

    def has_table(self, table: str) -> bool:
        with self.connect() as con:
            row = con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                              (table,)).fetchone()
        return row is not None

    # ------------------------------------------------------------------
    # Chips and labels
    # ------------------------------------------------------------------
    def chip_columns(self) -> List[str]:
        if self._chip_cols is None:
            self._chip_cols = self.table_columns("chips")
        return self._chip_cols

    def user_columns(self) -> List[str]:
        return [c for c in self.chip_columns() if c.startswith("user_")]

    def chip(self, chip_id: str) -> Optional[ChipInfo]:
        cols = [c for c in self.chip_columns() if c != "geom"]
        sel = ", ".join(f'"{c}"' for c in cols)
        with self.connect() as con:
            row = con.execute(f'SELECT {sel} FROM chips WHERE chip_id = ?', (chip_id,)).fetchone()
        if row is None:
            return None
        rec = dict(zip(cols, row))
        return ChipInfo(fid=int(rec["fid"]), chip_id=rec["chip_id"], proj_code=rec["proj_code"],
                        xmin=float(rec["proj_xmin"]), ymin=float(rec["proj_ymin"]),
                        xmax=float(rec["proj_xmax"]), ymax=float(rec["proj_ymax"]),
                        width=int(rec["width"]), height=int(rec["height"]),
                        active=rec.get("active"), exclude_reason=rec.get("exclude_reason"),
                        attrs=rec)

    def label_columns(self, target: str) -> List[str]:
        if target not in self._label_cols:
            self._label_cols[target] = self.table_columns(f"target_{target}")
        return self._label_cols[target]

    _LABEL_FIELDS = ("label_id", "chip_id", "status", "valid_start", "valid_end", "priority",
                     "label_path", "auto_label_path", "reviewer", "reviewed_at", "review_notes",
                     "reviewed_sha256", "edit_ids", "agreement", "class_counts", "method")

    def labels(self, target: str, where: Optional[str] = None,
               params: Sequence[Any] = ()) -> List[LabelRecord]:
        """
        Labels of a target in review order: ``priority`` (highest first,
        missing last), then ``chip_id`` and ``valid_start``. ``where`` is an
        extra SQL condition on the label (``l``) and chip (``c``) columns.
        """
        have = set(self.label_columns(target))
        sel = []
        for col in self._LABEL_FIELDS:
            sel.append(f'l."{col}"' if col in have else f"NULL AS {col}")
        sel.append('c."active"' if "active" in self.chip_columns() else "1 AS active")
        sql = (f'SELECT l.fid, {", ".join(sel)} FROM "target_{target}" AS l '
               f'LEFT JOIN chips AS c ON c.chip_id = l.chip_id')
        if where:
            sql += f" WHERE ({where})"
        sql += (" ORDER BY (l.priority IS NULL), l.priority DESC, l.chip_id, l.valid_start")
        with self.connect() as con:
            rows = con.execute(sql, tuple(params)).fetchall()
        out = []
        for row in rows:
            rec = dict(zip(("fid",) + self._LABEL_FIELDS + ("active",), row))
            out.append(LabelRecord(**rec))
        return out

    def label(self, target: str, label_id: str) -> Optional[LabelRecord]:
        recs = self.labels(target, "l.label_id = ?", (label_id,))
        return recs[0] if recs else None

    def status_counts(self, target: str) -> Dict[str, int]:
        with self.connect() as con:
            rows = con.execute(f'SELECT status, count(*) FROM "target_{target}" GROUP BY status'
                               ).fetchall()
        return {str(s): int(n) for s, n in rows}

    def chip_input_paths(self, chip_id: str, input_name: str) -> List[Dict[str, Any]]:
        """Rows of ``chip_inputs`` for a chip and input, ordered by step and variant."""
        cols = self.table_columns("chip_inputs")
        want = [c for c in ("step", "variant", "acq_start", "acq_end", "path", "valid_frac",
                            "cloud_frac") if c in cols]
        with self.connect() as con:
            rows = con.execute(
                f'SELECT {", ".join(want)} FROM chip_inputs WHERE chip_id = ? AND input = ? '
                f'ORDER BY step, variant', (chip_id, input_name)).fetchall()
        return [dict(zip(want, r)) for r in rows]

    def input_row(self, chip_id: str, input_name: str, step: Optional[Any] = None,
                  valid_start: Optional[str] = None,
                  valid_end: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """
        The ``chip_inputs`` row selected for an input chip. With several
        steps/variants: the step given, else the variant whose acquisition
        overlaps the label period (closest to its middle), else the first.
        """
        rows = [r for r in self.chip_input_paths(chip_id, input_name) if r.get("path")]
        if not rows:
            return None
        if step is not None:
            inp = self.inputs.get(input_name)
            step_idx = inp.step_index(step) if inp is not None else int(step)
            sel = [r for r in rows if r.get("step") == step_idx]
            rows = sel or rows
        if len(rows) > 1 and valid_start and valid_end:
            def _gap(r):
                start = r.get("acq_start") or ""
                end = r.get("acq_end") or start
                if start and start <= valid_end and valid_start <= (end or start):
                    return 0
                return 1
            rows = sorted(rows, key=_gap)
        return rows[0]

    def input_path(self, chip_id: str, input_name: str, step: Optional[Any] = None,
                   valid_start: Optional[str] = None,
                   valid_end: Optional[str] = None) -> Optional[str]:
        """
        The file of an input chip. With several steps/variants: the step
        given, else the variant whose acquisition overlaps the label period
        (closest to its middle), else the first.
        """
        row = self.input_row(chip_id, input_name, step, valid_start, valid_end)
        return self.resolve(row["path"]) if row else None

    def review_history(self, target: str, label_id: str) -> List[Dict[str, Any]]:
        if not self.has_table("review_log"):
            return []
        with self.connect() as con:
            rows = con.execute(
                "SELECT logged_at, old_status, new_status, reviewer, notes FROM review_log "
                "WHERE target = ? AND label_id = ? ORDER BY log_id", (target, label_id)).fetchall()
        return [dict(zip(("logged_at", "old_status", "new_status", "reviewer", "notes"), r))
                for r in rows]

    def distinct_values(self, table: str, column: str, limit: int = 200) -> List[Any]:
        with self.connect() as con:
            rows = con.execute(f'SELECT DISTINCT "{column}" FROM "{table}" '
                               f'WHERE "{column}" IS NOT NULL ORDER BY 1 LIMIT {int(limit)}'
                               ).fetchall()
        return [r[0] for r in rows]


def first_unchecked(records: Iterable[LabelRecord]) -> int:
    """Index of the first unchecked label (0 when every label is reviewed)."""
    for i, rec in enumerate(records):
        if rec.status == "unchecked":
            return i
    return 0


def next_with_status(records: Sequence[LabelRecord], start: int, status: str = "unchecked",
                     step: int = 1) -> Optional[int]:
    """Next index after ``start`` (wrapping) whose label has ``status``."""
    n_recs = len(records)
    for k in range(1, n_recs + 1):
        i = (start + k * step) % n_recs
        if records[i].status == status:
            return i
    return None


def read_id_list(path: str) -> List[str]:
    """
    Label or chip ids from a text/CSV file: the ``label_id`` (or
    ``chip_id``) column of a CSV with a header, else the first field of
    each line.
    """
    import csv  # pylint: disable=import-outside-toplevel

    with open(path, newline="", encoding="utf-8-sig") as fh:
        text = fh.read()
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
        return []
    header = next(csv.reader([lines[0]]))
    for key in ("label_id", "chip_id"):
        if key in header:
            idx = header.index(key)
            return [row[idx].strip() for row in csv.reader(lines[1:]) if len(row) > idx
                    and row[idx].strip()]
    return [next(csv.reader([ln]))[0].strip() for ln in lines]
