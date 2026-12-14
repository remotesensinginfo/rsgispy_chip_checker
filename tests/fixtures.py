"""
Test data: a small copy of an rsgispy chip dataset.

The tests use a real rsgispy dataset (the index's triggers matter), copied
to a temporary folder with only the first few chips' files. Set
``CHIP_CHECKER_TEST_DATASET`` to its folder; tests that need it are
skipped when it is missing.
"""

import os
import shutil
import sqlite3
import tempfile

DEFAULT_DATASET = "/Users/pfb/Temp/gmw_v4_chng_driver_chips/gmw_chng_driver_chips"


def source_dataset():
    path = os.environ.get("CHIP_CHECKER_TEST_DATASET", DEFAULT_DATASET)
    if os.path.isfile(os.path.join(path, "dataset.json")):
        return path
    return None


def copy_dataset(n_chips: int = 6) -> str:
    """Copy the index, spec and the files of the first ``n_chips`` chips to a temp folder."""
    src = source_dataset()
    dst = os.path.join(tempfile.mkdtemp(prefix="chip_checker_test_"), "ds")
    os.makedirs(dst)
    for name in ("dataset.json", "chips.gpkg"):
        shutil.copy2(os.path.join(src, name), os.path.join(dst, name))
    con = sqlite3.connect(f"file:{os.path.join(src, 'chips.gpkg')}?mode=ro", uri=True)
    try:
        tables = [r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'target_%'")]
        chips = [r[0] for r in con.execute(
            "SELECT chip_id FROM chips ORDER BY chip_id LIMIT ?", (n_chips,))]
        marks = ",".join("?" * len(chips))
        paths = [r[0] for r in con.execute(
            f"SELECT path FROM chip_inputs WHERE chip_id IN ({marks})", chips)]
        for table in tables:
            for row in con.execute(
                    f'SELECT auto_label_path, label_path FROM "{table}" WHERE chip_id IN ({marks})',
                    chips):
                paths.extend(p for p in row if p)
    finally:
        con.close()
    for rel in set(paths):
        full = os.path.join(src, rel)
        if os.path.isfile(full):
            out = os.path.join(dst, rel)
            os.makedirs(os.path.dirname(out), exist_ok=True)
            shutil.copy2(full, out)
    return dst


def remove_dataset(path: str) -> None:
    shutil.rmtree(os.path.dirname(path), ignore_errors=True)
