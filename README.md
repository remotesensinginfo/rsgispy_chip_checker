# RSGISPy Chip Checker

A QGIS plugin for checking and editing training data in the rsgispy chip
structure for classification model training. It steps you through the chips
of an rsgispy chip dataset so that you can accept, reject and correct the
automated labels as quickly as possible, with no manual layer loading or
styling.

It works directly on the dataset's `chips.gpkg` index and needs no rsgispy
installation inside QGIS. Statuses go into the `target_<name>` layer, where
the index's triggers log every change in `review_log`. Corrections go into the
`label_edits` layer, so rsgispy's own tools carry on from there.

## Install

Build the zip and install it with *Plugins ▸ Manage and Install Plugins ▸
Install from ZIP*:

```bash
./scripts/package.sh
```

For development, link the plugin folder into your QGIS profile instead (macOS
path shown):

```bash
ln -s "$PWD/rsgispy_chip_checker" "$HOME/Library/Application Support/QGIS/QGIS3/profiles/default/python/plugins/rsgispy_chip_checker"
```

## Use

1. Click **Open chips** on the *Chip checker* toolbar and pick the dataset
   folder or any folder inside it (e.g. `inputs/`). The dropdown lists
   recent datasets.
2. The first **unchecked** label opens, in review order: `priority`
   (highest first), then `chip_id`. The map is set to the chip's CRS and
   zoomed to the chip. The *Chip review* layer group shows the following, from
   top to bottom:
   * the chip boundary;
   * the label edits;
   * pixels still without a class;
   * the label preview (automated label + edits);
   * the automated label and current label (off by default);
   * the other inputs (overlays);
   * the image, using the saved band combination and stretch;
   * an optional basemap.
3. Decide with one key; the next unchecked label opens automatically.

### Keys (with the map focused)

| Key | Action |
|---|---|
| `A` / `R` / `U` | Accept (`confirmed`, or `corrected` when it has edits) / Reject / Uncertain |
| `S` | Skip (no status change) |
| `X` | Exclude the chip (`chips.active = 0` with a reason) / include it again |
| `Ctrl+Z` | Undo the last decision, edit or exclusion |
| `→`/`N`, `←`/`P` | Next / previous label |
| `Ctrl+→` | Next unchecked label |
| `G` | Type a chip number (`42`, `00042`) or id in the toolbar box |
| `0`–`9`, `Shift+0`… | Pick a class (class values 0–19 use their own digit; Shift adds 10) |
| `I` | Pick the ignore value ("blank out" ambiguous areas) |
| `F` | Patch tool: click a patch to give it the active class; `Shift`+click adds to the last edit |
| `Space` | Fill the patch under the cursor with the active class |
| `D` | Polygon tool: click vertices, right-click/Enter to finish, or drag to draw freehand |
| `E` | Delete-edit tool: click an edit to delete it |
| `Esc` | Cancel the polygon / back to panning |
| `L` | Switch between the preview, automated and current label |
| `T` | Hide/show all labels and overlays to see the image |
| `B` | Next band-combination preset |

### The panel

* **Decision**: the decision buttons, review notes and quick-note buttons.
* **Edit labels**: the class key, which is also the class picker. It shows
  each class's colour, key and pixel count in the preview. Classes that can't
  be drawn under the cursor are greyed out. A counter shows the pixels still
  without a class.
* **Other layers**: a key for the paletted overlays.
* **Display**: band presets, label opacity, and links that open the chip
  centre in Google Earth, Google Maps or Esri Wayback.
* **Chip information**: chip and label attributes, including the `user_*`
  columns, and the label's review history.
* **Progress**: counts by status and your reviews per hour.

### Settings

The **Settings** dialog stores the shared review settings in
`<dataset>/review/chipreview.json`, so everyone reviewing a dataset sees the
same display. Your reviewer name stays in your own QGIS settings. The
settings cover:

* **Display**: image input, R/G/B bands, presets, and stretch. The stretch can
  use dataset-wide percentiles from 50 random chips (computed once and
  cached), each chip's own percentiles, or fixed min/max. Also gamma,
  brightness and contrast; label opacity; classes drawn transparent (class 0
  by default, so the image shows through); chip boundary; zoom margin;
  basemap.
* **Overlays**: other input bands drawn over the image, either paletted
  (`value:colour` pairs, `none` = transparent) or grey.
* **Editing**:
  * Where patches come from: the automated label, the preview, or an input band.
  * Connectivity (4 or 8).
  * The **valid edit mask**: which classes may be drawn on which values of
    an input band. Edits are clipped to the allowed pixels.
  * What happens when you accept a label that still has unlabelled pixels:
    `allow`, `warn` or `block`.
* **Review**: auto-advance, quick notes, exclude reasons, active chips only,
  and an extra SQL filter on label (`l.`) and chip (`c.`) columns.

The toolbar's **Show** filter limits the queue by status. **ID list…** limits
it to the label or chip ids in a text/CSV file, in file order (e.g. a sample
from `select_review_sample`).

[examples/gmw_chng_driver_chipreview.json](examples/gmw_chng_driver_chipreview.json)
is a ready set of settings for the GMW change-driver chips:
* SWIR/NIR/Red bands with a dataset-wide stretch;
* the GMW change band as a red (loss) / blue (gain) overlay;
* patches taken from the change band;
* loss classes 1–7 allowed only on loss pixels and gain classes 8–11 only on
  gain pixels.

Copy it to `<dataset>/review/chipreview.json`.

## After reviewing

The plugin writes statuses and edit polygons; rsgispy writes the label files:

```python
from rsgispy.ml.chips import apply_label_edits, sync_reviews

apply_label_edits("my_chips", "chng_driver")  # burns label_edits into labels/<target>/final/
sync_reviews("my_chips")                      # records the reviewed_sha256 of QGIS reviews
```

The panel's live preview uses the same rule as `apply_label_edits`, so you see
the label it will write:
* edits are burnt in `created` order, so later edits win;
* a pixel is burnt when its centre is inside an edit.

The test suite checks that the two give identical labels.

## Tests

```bash
# QGIS-free parts, and the rsgispy compatibility check (needs rsgispy)
PYTHONPATH=.:tests python -m pytest tests
# Everything, with QGIS's Python (macOS example; the QGIS tests need a display or offscreen)
QT_QPA_PLATFORM=offscreen <qgis python> -m unittest discover tests
```

The tests copy a few chips of a real dataset. Set `CHIP_CHECKER_TEST_DATASET`
to a chip dataset folder (by default the GMW change-driver chips are used);
without one, those tests are skipped.
