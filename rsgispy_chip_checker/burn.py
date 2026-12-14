"""
Raster helpers built on numpy and GDAL/OGR only (no QGIS), so they can be
unit tested outside QGIS.

The preview burn follows :func:`rsgispy.ml.chips.apply_label_edits`: the
edits that apply to a label are burnt into its automated label in
``created`` order (edits without ``created`` first, then ``edit_id``), so
later edits win; a pixel is burnt when its centre is inside the edit.
"""

import hashlib
from collections import deque
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import numpy as np
from osgeo import gdal, ogr, osr

gdal.UseExceptions()
ogr.UseExceptions()

GeoTransform = Tuple[float, float, float, float, float, float]


class RasterChip:
    """All bands of a small raster, with its grid."""

    def __init__(self, path: str):
        dset = gdal.Open(path, gdal.GA_ReadOnly)
        if dset is None:
            raise IOError(f"Cannot open '{path}'.")
        self.path = path
        self.data = dset.ReadAsArray()
        if self.data.ndim == 2:
            self.data = self.data[np.newaxis, ...]
        self.transform: GeoTransform = tuple(dset.GetGeoTransform())
        self.wkt = dset.GetProjection()
        self.nodata = [dset.GetRasterBand(i + 1).GetNoDataValue() for i in range(dset.RasterCount)]
        self.descriptions = [dset.GetRasterBand(i + 1).GetDescription()
                             for i in range(dset.RasterCount)]
        dset = None

    @property
    def shape(self) -> Tuple[int, int]:
        return int(self.data.shape[1]), int(self.data.shape[2])

    def band(self, index: int) -> np.ndarray:
        """A band by 1-based index."""
        return self.data[index - 1]


def array_sha256(arr: Any) -> str:
    """The rsgispy array hash (``<dtype>;<shape>;`` + little-endian C-order values)."""
    arr = np.asarray(arr)
    little = np.ascontiguousarray(arr, dtype=arr.dtype.newbyteorder("<"))
    shape = ",".join(str(int(dim)) for dim in arr.shape)
    hasher = hashlib.sha256(f"{arr.dtype.name};{shape};".encode("ascii"))
    hasher.update(little.tobytes(order="C"))
    return hasher.hexdigest()


def pixel_of(transform: GeoTransform, x: float, y: float) -> Tuple[int, int]:
    """(row, col) of the pixel containing a point (north-up grids)."""
    col = int(np.floor((x - transform[0]) / transform[1]))
    row = int(np.floor((y - transform[3]) / transform[5]))
    return row, col


def _mem_vector():
    """An in-memory OGR data source ("MEM" from GDAL 3.11, else "Memory")."""
    drv = ogr.GetDriverByName("MEM")
    if drv is None or not drv.GetMetadataItem("DCAP_VECTOR"):
        drv = ogr.GetDriverByName("Memory")
    return drv.CreateDataSource("")


def _mem_raster(shape: Tuple[int, int], transform: GeoTransform, wkt: str = "",
                dtype: int = gdal.GDT_Byte, bands: int = 1):
    drv = gdal.GetDriverByName("MEM")
    dset = drv.Create("", int(shape[1]), int(shape[0]), bands, dtype)
    dset.SetGeoTransform(transform)
    if wkt:
        dset.SetProjection(wkt)
    return dset


def rasterize_wkb(wkbs: Sequence[bytes], shape: Tuple[int, int], transform: GeoTransform
                  ) -> np.ndarray:
    """Boolean mask of the pixels whose centre is inside any of the geometries."""
    mask = np.zeros(shape, dtype=bool)
    if not wkbs:
        return mask
    dset = _mem_raster(shape, transform)
    src = _mem_vector()
    lyr = src.CreateLayer("g", geom_type=ogr.wkbUnknown)
    for wkb in wkbs:
        geom = ogr.CreateGeometryFromWkb(bytes(wkb))
        if geom is None or geom.IsEmpty():
            continue
        feat = ogr.Feature(lyr.GetLayerDefn())
        feat.SetGeometry(geom)
        lyr.CreateFeature(feat)
    gdal.RasterizeLayer(dset, [1], lyr, burn_values=[1])
    mask = dset.GetRasterBand(1).ReadAsArray().astype(bool)
    dset = None
    src = None
    return mask


def edit_sort_key(edit: Dict[str, Any]) -> Tuple[int, str, int]:
    created = edit.get("created")
    return (0 if not created else 1, str(created or ""), int(edit.get("edit_id") or 0))


def edit_applies(edit: Dict[str, Any], label_id: str, valid_start: Optional[str],
                 valid_end: Optional[str]) -> bool:
    """Whether an edit's scope covers a label (label id, period or neither)."""
    if edit.get("label_id"):
        return str(edit["label_id"]) == label_id
    start, end = edit.get("valid_start"), edit.get("valid_end")
    if not start and not end:
        return True
    start = str(start) if start else "0000-01-01"
    end = str(end) if end else "9999-12-31"
    return start <= (valid_end or "9999-12-31") and (valid_start or "0000-01-01") <= end


def burn_edits(auto: np.ndarray, transform: GeoTransform, edits: Iterable[Dict[str, Any]]
               ) -> Tuple[np.ndarray, np.ndarray]:
    """
    Burn edits into a copy of an automated label.

    :param auto: The automated label, ``(bands, height, width)`` or 2D.
    :param transform: Its geotransform.
    :param edits: Dicts with ``value``, ``wkb`` (in the label's CRS) and
                  optionally ``created`` and ``edit_id``.
    :return: The burnt label and a mask of the pixels covered by any edit.
    """
    arr = np.array(auto, copy=True)
    shape = arr.shape[-2:]
    covered = np.zeros(shape, dtype=bool)
    for edit in sorted(edits, key=edit_sort_key):
        if edit.get("value") is None:
            continue
        mask = rasterize_wkb([edit["wkb"]], shape, transform)
        if not mask.any():
            continue
        val = float(edit["value"])
        if np.issubdtype(arr.dtype, np.integer):
            val = arr.dtype.type(int(round(val)))
        else:
            val = arr.dtype.type(val)
        if arr.ndim == 3:
            arr[:, mask] = val
        else:
            arr[mask] = val
        covered |= mask
    return arr, covered


def connected_patch(band: np.ndarray, row: int, col: int, connectivity: int = 8,
                    valid: Optional[np.ndarray] = None) -> np.ndarray:
    """
    Boolean mask of the connected region of pixels with the same value as
    ``band[row, col]`` (4- or 8-connectivity), optionally limited to
    ``valid`` pixels.
    """
    height, width = band.shape
    out = np.zeros(band.shape, dtype=bool)
    if not (0 <= row < height and 0 <= col < width):
        return out
    same = band == band[row, col]
    if np.issubdtype(band.dtype, np.floating) and np.isnan(band[row, col]):
        same = np.isnan(band)
    if valid is not None:
        same &= valid
    if not same[row, col]:
        return out
    if connectivity == 4:
        offs = ((-1, 0), (1, 0), (0, -1), (0, 1))
    else:
        offs = ((-1, -1), (-1, 0), (-1, 1), (0, -1), (0, 1), (1, -1), (1, 0), (1, 1))
    out[row, col] = True
    queue = deque([(row, col)])
    while queue:
        r_0, c_0 = queue.popleft()
        for d_r, d_c in offs:
            r_1, c_1 = r_0 + d_r, c_0 + d_c
            if 0 <= r_1 < height and 0 <= c_1 < width and same[r_1, c_1] and not out[r_1, c_1]:
                out[r_1, c_1] = True
                queue.append((r_1, c_1))
    return out


def polygonize_mask(mask: np.ndarray, transform: GeoTransform, wkt: str = "",
                    densify: Optional[float] = None) -> Optional[bytes]:
    """
    The pixels of a boolean mask as one (multi)polygon, WKB in the grid's
    CRS; ``None`` when the mask is empty. Densified to ``densify`` map
    units so reprojection keeps edges in place.
    """
    if not mask.any():
        return None
    dset = _mem_raster(mask.shape, transform, wkt)
    band = dset.GetRasterBand(1)
    band.WriteArray(mask.astype(np.uint8))
    src = _mem_vector()
    lyr = src.CreateLayer("p", geom_type=ogr.wkbPolygon)
    lyr.CreateField(ogr.FieldDefn("v", ogr.OFTInteger))
    gdal.Polygonize(band, band, lyr, 0, ["8CONNECTED=8"])
    union = ogr.Geometry(ogr.wkbMultiPolygon)
    for feat in lyr:
        geom = feat.GetGeometryRef()
        if geom is None:
            continue
        if geom.GetGeometryType() in (ogr.wkbPolygon, ogr.wkbPolygon25D):
            union.AddGeometry(geom.Clone())
        else:
            for i in range(geom.GetGeometryCount()):
                union.AddGeometry(geom.GetGeometryRef(i).Clone())
    dset = None
    src = None
    if union.GetGeometryCount() == 0:
        return None
    if densify:
        union.Segmentize(densify)
    return bytes(union.ExportToWkb())


def mask_geometry(wkb: bytes, mask: np.ndarray, transform: GeoTransform,
                  densify: Optional[float] = None) -> Optional[bytes]:
    """
    Clip a drawn geometry to a pixel mask: the pixels whose centre is inside
    the geometry and that are in ``mask``, as a polygon.
    """
    inside = rasterize_wkb([wkb], mask.shape, transform)
    return polygonize_mask(inside & mask, transform, densify=densify)


# ----------------------------------------------------------------------
# Valid edit mask
# ----------------------------------------------------------------------
def _values_mask(band: np.ndarray, values: Iterable[Any]) -> np.ndarray:
    vals = [float(v) for v in values]
    if not vals:
        return np.zeros(band.shape, dtype=bool)
    return np.isin(band.astype(np.float64), vals)


def allowed_mask(band: Optional[np.ndarray], rule: Dict[str, Any], value: float,
                 special: Sequence[int] = ()) -> Optional[np.ndarray]:
    """
    Pixels where class ``value`` may be drawn under the edit-mask rule
    (``None`` = anywhere). The target's ignore/nodata values may be drawn
    anywhere.
    """
    if band is None or not rule.get("enabled"):
        return None
    if int(value) in [int(s) for s in special]:
        return None
    rules = rule.get("rules") or []
    allowed = np.zeros(band.shape, dtype=bool)
    in_rules = np.zeros(band.shape, dtype=bool)
    for item in rules:
        vmask = _values_mask(band, item.get("values") or [])
        in_rules |= vmask
        if int(value) in [int(c) for c in item.get("classes") or []]:
            allowed |= vmask
    if int(value) in [int(c) for c in rule.get("other_classes") or []]:
        allowed |= ~in_rules
    return allowed


def required_mask(band: Optional[np.ndarray], rule: Dict[str, Any]) -> Optional[np.ndarray]:
    """Pixels that must end up with a class (``None`` without a rule)."""
    if band is None or not rule.get("enabled"):
        return None
    req = rule.get("require_values")
    if not req:
        req = [v for item in rule.get("rules") or [] for v in item.get("values") or []]
    return _values_mask(band, req)


def classes_at(band: Optional[np.ndarray], rule: Dict[str, Any], row: int, col: int,
               class_values: Sequence[int]) -> Optional[List[int]]:
    """Classes allowed at a pixel (``None`` = all)."""
    if band is None or not rule.get("enabled"):
        return None
    val = float(band[row, col])
    hit = False
    out: List[int] = []
    for item in rule.get("rules") or []:
        if val in [float(v) for v in item.get("values") or []]:
            hit = True
            out.extend(int(c) for c in item.get("classes") or [])
    if not hit:
        out.extend(int(c) for c in rule.get("other_classes") or [])
    return [c for c in class_values if c in out]


def unlabelled_mask(label: np.ndarray, covered: np.ndarray, required: Optional[np.ndarray],
                    special: Sequence[float]) -> np.ndarray:
    """
    Pixels still without a class: label nodata/ignore and not drawn over by
    an edit (an edit can blank out pixels on purpose), within ``required``
    if given.
    """
    band = label[0] if label.ndim == 3 else label
    blank = np.zeros(band.shape, dtype=bool)
    for val in special:
        if val is not None:
            blank |= band == val
    blank &= ~covered
    if required is not None:
        blank &= required
    return blank


def class_counts(label: np.ndarray, values: Sequence[int]) -> Dict[int, int]:
    band = label[0] if label.ndim == 3 else label
    uniq, counts = np.unique(band, return_counts=True)
    lookup = {int(u): int(c) for u, c in zip(uniq, counts)}
    return {int(v): lookup.get(int(v), 0) for v in values}


def percentile_range(arr: np.ndarray, nodata: Optional[float], low: float, high: float
                     ) -> Tuple[float, float]:
    """Percentiles of the valid values (min/max fall back to 0/1)."""
    vals = arr.astype(np.float64).ravel()
    vals = vals[np.isfinite(vals)]
    if nodata is not None:
        vals = vals[vals != nodata]
    if vals.size == 0:
        return 0.0, 1.0
    lo_v, hi_v = np.percentile(vals, [low, high])
    if hi_v <= lo_v:
        hi_v = lo_v + 1.0
    return float(lo_v), float(hi_v)


def sample_percentiles(paths: Sequence[str], bands: Sequence[int], nodata: Optional[float],
                       low: float, high: float, max_px: int = 2_000_000
                       ) -> Dict[int, Tuple[float, float]]:
    """Percentiles per band over the valid pixels of several chips."""
    pools: Dict[int, List[np.ndarray]] = {b: [] for b in bands}
    for path in paths:
        try:
            chip = RasterChip(path)
        except (IOError, RuntimeError):
            continue
        for bnd in bands:
            if bnd <= chip.data.shape[0]:
                vals = chip.band(bnd).astype(np.float64).ravel()
                vals = vals[np.isfinite(vals)]
                if nodata is not None:
                    vals = vals[vals != nodata]
                pools[bnd].append(vals)
    out = {}
    rng = np.random.default_rng(42)
    for bnd, parts in pools.items():
        vals = np.concatenate(parts) if parts else np.array([], dtype=np.float64)
        if vals.size > max_px:
            vals = rng.choice(vals, max_px, replace=False)
        out[bnd] = percentile_range(vals, None, low, high)
    return out


def write_geotiff(path: str, arr: np.ndarray, transform: GeoTransform, wkt: str,
                  nodata: Optional[float] = None) -> None:
    """Write a small array (2D or bands-first) as a GeoTIFF."""
    if arr.ndim == 2:
        arr = arr[np.newaxis, ...]
    dtypes = {np.dtype("uint8"): gdal.GDT_Byte, np.dtype("uint16"): gdal.GDT_UInt16,
              np.dtype("int16"): gdal.GDT_Int16, np.dtype("uint32"): gdal.GDT_UInt32,
              np.dtype("int32"): gdal.GDT_Int32, np.dtype("float32"): gdal.GDT_Float32,
              np.dtype("float64"): gdal.GDT_Float64}
    gtype = dtypes.get(arr.dtype, gdal.GDT_Float32)
    drv = gdal.GetDriverByName("GTiff")
    dset = drv.Create(path, int(arr.shape[2]), int(arr.shape[1]), int(arr.shape[0]), gtype)
    dset.SetGeoTransform(transform)
    if wkt:
        dset.SetProjection(wkt)
    for i in range(arr.shape[0]):
        band = dset.GetRasterBand(i + 1)
        band.WriteArray(arr[i])
        if nodata is not None:
            band.SetNoDataValue(float(nodata))
    dset.FlushCache()
    dset = None


def srs_wkt(code: str) -> str:
    srs = osr.SpatialReference()
    srs.SetFromUserInput(code)
    return srs.ExportToWkt()
