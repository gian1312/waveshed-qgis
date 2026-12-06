"""Save and load the 360° tab's sites (no GUI imports).

The pure part — field aliases, unit and height-reference conversion, the
per-row validation (the same limits the sites table's spin boxes enforce),
record building, the saved-file schema, the CSV sniffing a delimited-text
source needs — is plain Python, so the stub tests drive it directly.

The QGIS part (:func:`open_source_layer`, :func:`read_layer_sites`,
:func:`feature_points`) reads every source through QGIS
(``QgsVectorLayer`` + feature iteration): OGR files as they are, CSV / TXT
through the delimited-text provider. :func:`write_sites` writes a
GeoPackage through OGR or a CSV through the ``csv`` module.

Saved schema (``SCHEMA_VERSION`` 1), one point per located row, EPSG:4326:
``name`` (str), ``use`` (int 0/1), ``height_m``, ``height_ref``
('AGL'/'AMSL'), ``asset`` (str, '' = none), ``az_rotation_deg``,
``az_start_deg``, ``az_end_deg``, ``range_km`` and ``waveshed_sites`` (int,
the schema version) — a CSV carries ``lat`` / ``lon`` first.
"""

from __future__ import annotations

import csv
import dataclasses
import io
import json
import math
import os
import re
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from .hashes import md5
from .job_builder import height_floor_error, whole_degrees

#: Version of the saved-sites schema (the ``waveshed_sites`` field).
SCHEMA_VERSION = 1
SCHEMA_FIELD = "waveshed_sites"
#: Layer name inside a saved GeoPackage.
GPKG_LAYER_NAME = "waveshed_sites"

# -- Limits: the sites table's spin boxes are built from these ---------------
LAT_RANGE = (-90.0, 90.0)
LON_RANGE = (-180.0, 180.0)
HEIGHT_MAX_M = 10000.0
HEIGHT_DECIMALS = 1
AZ_ROTATION_RANGE = (0.0, 359.0)   # whole degrees, wrapping
AZ_RANGE = (0.0, 360.0)
AZ_DECIMALS = 1
RANGE_KM_RANGE = (1, 500)          # whole kilometres (QSpinBox)

#: Above this many sites the load asks first (each site is a run job).
LARGE_LOAD = 200
#: Per-row reasons shown in a load report; the rest are counted.
REPORT_LINES = 20

# -- Targets -----------------------------------------------------------------
TARGETS = ("name", "use", "height", "height_ref", "asset",
           "az_rotation", "az_start", "az_end", "range")

TARGET_LABELS = {
    "name": "Name",
    "use": "Use",
    "height": "Height",
    "height_ref": "Height reference",
    "asset": "Asset",
    "az_rotation": "AZ rotation (deg)",
    "az_start": "AZ start (deg)",
    "az_end": "AZ end (deg)",
    "range": "Range",
}

#: The saved file's field per target.
FIELD_NAMES = {
    "name": "name",
    "use": "use",
    "height": "height_m",
    "height_ref": "height_ref",
    "asset": "asset",
    "az_rotation": "az_rotation_deg",
    "az_start": "az_start_deg",
    "az_end": "az_end_deg",
    "range": "range_km",
}

#: OGR-ish type per saved field: "str", "int" or "real".
FIELD_TYPES = {
    "name": "str", "use": "int", "height_m": "real", "height_ref": "str",
    "asset": "str", "az_rotation_deg": "real", "az_start_deg": "real",
    "az_end_deg": "real", "range_km": "real", SCHEMA_FIELD: "int",
}

#: A new table row's values (``_add_site_row_internal``).
DEFAULTS: Dict[str, Any] = {
    "name": "",
    "use": True,
    "height": 30.0,
    "height_ref": "AGL",
    "asset": "",
    "az_rotation": 0.0,
    "az_start": 0.0,
    "az_end": 360.0,
    "range": 50,
}

#: Source field names auto-matched per target, best first (compared after
#: :func:`normalize_field_name`). The saved schema's own name leads.
ALIASES: Dict[str, Tuple[str, ...]] = {
    "name": ("name", "site_name", "sitename", "site", "label", "title", "id",
             "site_id", "fid_name"),
    "use": ("use", "enabled", "enable", "active", "include", "checked",
            "selected", "compute"),
    "height": ("height_m", "height", "antenna_height", "antenna_height_m",
               "ant_height", "tx_height", "h", "hgt", "agl", "alt",
               "altitude", "height_ft", "alt_m", "altitude_m"),
    "height_ref": ("height_ref", "height_mode", "height_reference", "ref",
                   "reference", "mode", "alt_ref", "altitude_ref",
                   "vertical_ref"),
    "asset": ("asset", "asset_name", "antenna", "equipment", "radio",
              "device", "emitter"),
    "az_rotation": ("az_rotation_deg", "az_rotation", "rotation", "azimuth",
                    "az", "bearing", "orientation", "direction", "heading",
                    "azimuth_deg", "az_deg"),
    "az_start": ("az_start_deg", "az_start", "sector_start", "start_az",
                 "azimuth_start", "start_azimuth", "az_from", "from_az",
                 "start_deg", "start"),
    "az_end": ("az_end_deg", "az_end", "sector_end", "end_az", "azimuth_end",
               "end_azimuth", "az_to", "to_az", "end_deg", "end"),
    "range": ("range_km", "range", "radius", "radius_km", "max_range",
              "max_range_km", "dist", "distance", "range_m", "radius_m"),
}

#: Coordinate column names a delimited-text file is searched for.
LAT_ALIASES = ("lat", "latitude", "lat_deg", "y_lat", "breite")
LON_ALIASES = ("lon", "lng", "long", "longitude", "lon_deg", "x_lon", "laenge")
Y_ALIASES = ("y", "northing", "north", "n")
X_ALIASES = ("x", "easting", "east", "e")

# Mapping kinds.
KIND_FIELD = "field"
KIND_FIXED = "fixed"
KIND_DEFAULT = "default"
KIND_Z = "z"          # height from the geometry's Z

HEIGHT_UNITS = {"m": 1.0, "ft": 0.3048}
RANGE_UNITS = {"km": 1.0, "m": 0.001, "mi": 1.609344}

_AGL_WORDS = {"agl", "gnd", "ground", "above_ground", "above_ground_level",
              "a", "rel", "relative"}
_AMSL_WORDS = {"amsl", "msl", "asl", "sea", "above_sea_level",
               "above_mean_sea_level", "abs", "absolute"}
_TRUE_WORDS = {"1", "true", "t", "yes", "y", "on", "x", "checked", "ja"}
_FALSE_WORDS = {"0", "false", "f", "no", "n", "off", "unchecked", "nein"}


# ---------------------------------------------------------------------------
# Records and mappings
# ---------------------------------------------------------------------------

@dataclasses.dataclass
class SiteRecord:
    """One site as the table holds it (WGS84, metres, kilometres)."""

    lat: float
    lon: float
    name: str = ""
    use: bool = True
    height: float = 30.0
    height_ref: str = "AGL"
    asset: str = ""
    az_rotation: float = 0.0
    az_start: float = 0.0
    az_end: float = 360.0
    range_km: int = 50


@dataclasses.dataclass
class SiteMapping:
    """Where each target's value comes from.

    ``targets[t]`` is ``(kind, value)``: ``(KIND_FIELD, "<field>")``,
    ``(KIND_FIXED, "<text>")``, ``(KIND_DEFAULT, "")`` or, for the height
    only, ``(KIND_Z, "")``."""

    targets: Dict[str, Tuple[str, str]] = dataclasses.field(default_factory=dict)
    height_unit: str = "m"
    range_unit: str = "km"

    def source(self, target: str) -> Tuple[str, str]:
        return self.targets.get(target, (KIND_DEFAULT, ""))

    def to_json(self) -> str:
        return json.dumps({
            "targets": {t: list(v) for t, v in self.targets.items()},
            "height_unit": self.height_unit,
            "range_unit": self.range_unit,
        }, sort_keys=True)

    @classmethod
    def from_json(cls, text: str) -> Optional["SiteMapping"]:
        """The mapping stored by :meth:`to_json`, or None when unreadable."""
        try:
            data = json.loads(text)
            targets = {}
            for t, v in (data.get("targets") or {}).items():
                if t in TARGETS and isinstance(v, (list, tuple)) and len(v) == 2:
                    kind, value = str(v[0]), str(v[1])
                    if kind in (KIND_FIELD, KIND_FIXED, KIND_DEFAULT, KIND_Z):
                        targets[t] = (kind, value)
            hu = data.get("height_unit", "m")
            ru = data.get("range_unit", "km")
            return cls(targets=targets,
                       height_unit=hu if hu in HEIGHT_UNITS else "m",
                       range_unit=ru if ru in RANGE_UNITS else "km")
        except (ValueError, TypeError, AttributeError):
            return None

    def restricted_to(self, field_names: Sequence[str],
                      has_z: bool = False) -> "SiteMapping":
        """A copy without field / Z sources the layer no longer has."""
        names = set(field_names)
        targets = {}
        for t, (kind, value) in self.targets.items():
            if kind == KIND_FIELD and value not in names:
                continue
            if kind == KIND_Z and (t != "height" or not has_z):
                continue
            targets[t] = (kind, value)
        return SiteMapping(targets, self.height_unit, self.range_unit)


def normalize_field_name(name: str) -> str:
    """Lower case, every run of non-alphanumerics → ``_``, trimmed:
    ``"Height (m)"`` → ``"height_m"``, ``"\\ufeffLat"`` → ``"lat"``."""
    text = (name or "").replace("\ufeff", "").strip().lower()
    return re.sub(r"[^0-9a-z]+", "_", text).strip("_")


def _find_alias(field_names: Sequence[str], aliases: Iterable[str],
                taken: Iterable[str] = ()) -> Optional[str]:
    by_norm: Dict[str, str] = {}
    by_stem: Dict[str, str] = {}
    for f in field_names:
        if f in taken:
            continue
        norm = normalize_field_name(f)
        by_norm.setdefault(norm, f)
        # "hgt_ft", "radius_m": the alias with a unit suffix.
        by_stem.setdefault(_UNIT_SUFFIX.sub("", norm), f)
    for alias in aliases:
        if alias in by_norm:
            return by_norm[alias]
    for alias in aliases:
        if alias in by_stem:
            return by_stem[alias]
    return None


_UNIT_SUFFIX = re.compile(r"_(m|ft|feet|meters?|metres?|km|mi|miles?|deg|degrees?)$")


def auto_match(field_names: Sequence[str]) -> Dict[str, Optional[str]]:
    """Source field per target by :data:`ALIASES`, case-insensitively; each
    source field serves one target at most. The schema field and the
    coordinate columns never match a target."""
    reserved = {f for f in field_names
                if normalize_field_name(f) in
                (SCHEMA_FIELD,) + LAT_ALIASES + LON_ALIASES}
    taken = set(reserved)
    out: Dict[str, Optional[str]] = {}
    # Specific targets first: "az_start_deg" must not be eaten by a
    # looser alias of another target.
    for target in ("height", "height_ref", "az_start", "az_end",
                   "az_rotation", "range", "asset", "use", "name"):
        hit = _find_alias(field_names, ALIASES[target], taken)
        out[target] = hit
        if hit is not None:
            taken.add(hit)
    return {t: out.get(t) for t in TARGETS}


def auto_mapping(field_names: Sequence[str]) -> SiteMapping:
    """A :class:`SiteMapping` from :func:`auto_match`; unit guesses from
    the matched names (``*_ft`` → feet, ``*_m`` range → metres)."""
    matched = auto_match(field_names)
    targets = {t: ((KIND_FIELD, f) if f else (KIND_DEFAULT, ""))
               for t, f in matched.items()}
    mapping = SiteMapping(targets)
    h = matched.get("height")
    if h and normalize_field_name(h).endswith("_ft"):
        mapping.height_unit = "ft"
    r = matched.get("range")
    if r:
        rn = normalize_field_name(r)
        if rn.endswith("_mi"):
            mapping.range_unit = "mi"
        elif rn.endswith("_m") and not rn.endswith("_km"):
            mapping.range_unit = "m"
    return mapping


def mapping_settings_key(provider: str, source: str) -> str:
    """QgsSettings key the mapping of one source is remembered under."""
    sig = f"{provider or ''}|{source or ''}".encode("utf-8")
    return "waveshed/site_io/mapping/" + md5(sig).hexdigest()


# ---------------------------------------------------------------------------
# Value parsing
# ---------------------------------------------------------------------------

def is_null(value: Any) -> bool:
    """None, a QGIS NULL attribute (anything with a true ``isNull()``), NaN or
    blank text."""
    if value is None:
        return True
    is_null_fn = getattr(value, "isNull", None)
    if callable(is_null_fn):
        try:
            if is_null_fn():
                return True
        except TypeError:
            pass
    if isinstance(value, float) and math.isnan(value):
        return True
    if isinstance(value, str) and not value.strip():
        return True
    return False


def parse_number(value: Any) -> float:
    """A float from a number or text (``"12,5"`` decimal comma, spaces and
    a trailing unit word ignored). Raises ValueError."""
    if isinstance(value, bool):
        return float(value)
    if isinstance(value, (int, float)):
        v = float(value)
    else:
        text = str(value).strip().replace(" ", "").replace(" ", "")
        text = re.sub(r"[a-zA-Z°]+$", "", text)
        if text.count(",") == 1 and "." not in text:
            text = text.replace(",", ".")
        v = float(text)
    if math.isnan(v) or math.isinf(v):
        raise ValueError(f"{value!r} is not a number")
    return v


def parse_height_ref(value: Any) -> str:
    """'AGL' / 'AMSL' from agl, gnd, amsl, msl, asl … (any case).
    Raises ValueError."""
    word = normalize_field_name(str(value))
    if word in _AGL_WORDS:
        return "AGL"
    if word in _AMSL_WORDS:
        return "AMSL"
    raise ValueError(f'height reference "{value}" is neither AGL nor AMSL')


def parse_bool(value: Any) -> bool:
    """A Use flag from 1/0, true/false, yes/no, y/n, on/off. Raises
    ValueError."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    word = str(value).strip().lower()
    if word in _TRUE_WORDS:
        return True
    if word in _FALSE_WORDS:
        return False
    try:
        return parse_number(word) != 0
    except ValueError:
        raise ValueError(f'use "{value}" is not yes/no or 1/0') from None


def height_to_m(value: float, unit: str) -> float:
    return float(value) * HEIGHT_UNITS.get(unit, 1.0)


def range_to_km(value: float, unit: str) -> float:
    return float(value) * RANGE_UNITS.get(unit, 1.0)


# ---------------------------------------------------------------------------
# Validation and record building
# ---------------------------------------------------------------------------

def _fmt(v: float) -> str:
    return f"{v:g}"


def validate_location(lat: float, lon: float) -> Optional[str]:
    """Why (lat, lon) cannot be a site, or None."""
    if not (LAT_RANGE[0] <= lat <= LAT_RANGE[1]):
        return (f"latitude {_fmt(lat)} is outside {_fmt(LAT_RANGE[0])}"
                f"…{_fmt(LAT_RANGE[1])} (is the CRS right?)")
    if not (LON_RANGE[0] <= lon <= LON_RANGE[1]):
        return (f"longitude {_fmt(lon)} is outside {_fmt(LON_RANGE[0])}"
                f"…{_fmt(LON_RANGE[1])} (is the CRS right?)")
    if lat == 0.0 and lon == 0.0:
        return "location 0/0 means 'no location' in the sites table"
    return None


def validate_values(height: float, height_ref: str, az_rotation: float,
                    az_start: float, az_end: float,
                    range_km: float) -> Tuple[Dict[str, Any], List[str],
                                              List[str]]:
    """Check one row's values against the sites table's limits.

    Returns ``(values, errors, warnings)``; *values* holds what the table
    would show (height at 0.1 m, rotation whole degrees 0..359, sector at
    0.1°, range whole km)."""
    errors: List[str] = []
    warnings: List[str] = []
    ref = height_ref if height_ref in ("AGL", "AMSL") else "AGL"
    h = round(float(height), HEIGHT_DECIMALS)
    if h > HEIGHT_MAX_M:
        errors.append(f"height {_fmt(h)} m is above the {_fmt(HEIGHT_MAX_M)} m "
                      "maximum")
    else:
        floor = height_floor_error("Height", h, ref)
        if floor:
            errors.append(floor)
    rot = float(az_rotation)
    if not (0.0 <= rot <= 360.0):
        errors.append(f"AZ rotation {_fmt(rot)}° is outside 0…360°")
    else:
        rot = whole_degrees(rot)
    sector = {}
    for label, v in (("AZ start", az_start), ("AZ end", az_end)):
        v = round(float(v), AZ_DECIMALS)
        if not (AZ_RANGE[0] <= v <= AZ_RANGE[1]):
            errors.append(f"{label} {_fmt(v)}° is outside 0…360°")
        sector[label] = v
    r_raw = float(range_km)
    r = int(math.floor(r_raw + 0.5))
    if not (RANGE_KM_RANGE[0] <= r <= RANGE_KM_RANGE[1]):
        errors.append(f"range {_fmt(round(r_raw, 3))} km is outside "
                      f"{RANGE_KM_RANGE[0]}…{RANGE_KM_RANGE[1]} km")
    elif abs(r - r_raw) > 1e-6:
        warnings.append(f"range {_fmt(round(r_raw, 3))} km rounded to {r} km "
                        "(the table takes whole kilometres)")
    values = {"height": h, "height_ref": ref, "az_rotation": rot,
              "az_start": sector["AZ start"], "az_end": sector["AZ end"],
              "range_km": r}
    return values, errors, warnings


def build_record(attrs: Dict[str, Any], lat: float, lon: float,
                 mapping: SiteMapping, known_assets: Optional[Iterable[str]] = None,
                 z: Optional[float] = None,
                 ) -> Tuple[Optional[SiteRecord], List[str], List[str]]:
    """One site from a feature's attributes and its WGS84 point.

    *attrs* maps source field name → value. A NULL / blank source value
    takes the target's default. An asset not in *known_assets* (None =
    do not check) loads as no asset with a warning. Returns
    ``(record or None, errors, warnings)``; any error means the row is
    skipped."""
    errors: List[str] = []
    warnings: List[str] = []

    def raw(target: str) -> Any:
        kind, value = mapping.source(target)
        if kind == KIND_FIELD:
            v = attrs.get(value)
            return None if is_null(v) else v
        if kind == KIND_FIXED:
            return None if is_null(value) else value
        if kind == KIND_Z and target == "height":
            return None if z is None or is_null(z) else z
        return None

    def number(target: str, label: str) -> Optional[float]:
        v = raw(target)
        if v is None:
            return None
        try:
            return parse_number(v)
        except (ValueError, TypeError):
            errors.append(f'{label} "{v}" is not a number')
            return None

    loc = validate_location(lat, lon)
    if loc:
        errors.append(loc)

    name_v = raw("name")
    name = "" if name_v is None else from_spreadsheet_safe(str(name_v).strip())
    if isinstance(name_v, float) and name_v.is_integer():
        name = str(int(name_v))

    use = DEFAULTS["use"]
    use_v = raw("use")
    if use_v is not None:
        try:
            use = parse_bool(use_v)
        except ValueError as exc:
            errors.append(str(exc))

    ref = DEFAULTS["height_ref"]
    ref_v = raw("height_ref")
    if ref_v is not None:
        try:
            ref = parse_height_ref(ref_v)
        except ValueError as exc:
            errors.append(str(exc))

    h = number("height", "height")
    height = DEFAULTS["height"] if h is None else height_to_m(h, mapping.height_unit)
    rot = number("az_rotation", "AZ rotation")
    s = number("az_start", "AZ start")
    e = number("az_end", "AZ end")
    r = number("range", "range")
    range_km = DEFAULTS["range"] if r is None else range_to_km(r, mapping.range_unit)

    asset_v = raw("asset")
    asset = "" if asset_v is None else from_spreadsheet_safe(str(asset_v).strip())
    if asset and known_assets is not None and asset not in set(known_assets):
        warnings.append(f'asset "{asset}" is not in the assets folder — '
                        "loaded with no asset")
        asset = ""

    if errors:
        return None, errors, warnings
    values, verrs, vwarns = validate_values(
        height, ref,
        DEFAULTS["az_rotation"] if rot is None else rot,
        DEFAULTS["az_start"] if s is None else s,
        DEFAULTS["az_end"] if e is None else e,
        range_km)
    warnings.extend(vwarns)
    if verrs:
        return None, verrs, warnings
    return SiteRecord(lat=float(lat), lon=float(lon), name=name, use=bool(use),
                      height=values["height"], height_ref=values["height_ref"],
                      asset=asset, az_rotation=values["az_rotation"],
                      az_start=values["az_start"], az_end=values["az_end"],
                      range_km=values["range_km"]), [], warnings


# ---------------------------------------------------------------------------
# Geometry → points (pure)
# ---------------------------------------------------------------------------

GEOM_POINT = "point"
GEOM_LINE = "line"
GEOM_POLYGON = "polygon"
GEOM_NONE = "none"


def geometry_sites(kind: str, parts: Sequence[Tuple[float, float, Optional[float]]],
                   centroid: Optional[Tuple[float, float]] = None,
                   use_centroid: bool = False,
                   ) -> Tuple[List[Tuple[float, float, Optional[float]]], Optional[str]]:
    """Points one feature contributes: a point → itself, a multipoint →
    one per part, a line / polygon → its centroid only when asked.
    Returns ``(points, error)``."""
    if kind == GEOM_POINT:
        if not parts:
            return [], "empty geometry"
        return list(parts), None
    if kind in (GEOM_LINE, GEOM_POLYGON):
        if not use_centroid:
            return [], (f"is a {kind}, not a point (tick 'Use centroid of "
                        "lines / polygons' to load its centroid)")
        if centroid is None:
            return [], "empty geometry"
        return [(centroid[0], centroid[1], None)], None
    return [], "no geometry"


# ---------------------------------------------------------------------------
# Load result and report
# ---------------------------------------------------------------------------

@dataclasses.dataclass
class LoadResult:
    records: List[SiteRecord] = dataclasses.field(default_factory=list)
    #: (row label, reason) of each skipped row.
    skipped: List[Tuple[str, str]] = dataclasses.field(default_factory=list)
    #: (row label, message) of rows loaded with a change.
    warnings: List[Tuple[str, str]] = dataclasses.field(default_factory=list)
    #: Problems with the source as a whole (refuse the load).
    error: Optional[str] = None
    #: Rows the preview built, with their label and status (preview only).
    preview: List[Tuple[str, Optional[SiteRecord], str]] = dataclasses.field(
        default_factory=list)
    schema_version: Optional[int] = None


def format_report(result: LoadResult, max_lines: int = REPORT_LINES) -> str:
    """"N loaded, M skipped" plus the first *max_lines* reasons (skipped
    rows first, then warnings), the rest counted."""
    n, m = len(result.records), len(result.skipped)
    lines = [f"{n} site{'s' if n != 1 else ''} loaded, {m} skipped."]
    items = ([f"Skipped {label}: {reason}" for label, reason in result.skipped]
             + [f"{label}: {msg}" for label, msg in result.warnings])
    if items:
        lines.append("")
        lines.extend(items[:max_lines])
        if len(items) > max_lines:
            lines.append(f"… and {len(items) - max_lines} more.")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Save
# ---------------------------------------------------------------------------

def record_row(rec: SiteRecord) -> Dict[str, Any]:
    """The saved fields of one record (without geometry)."""
    return {
        "name": rec.name or "",
        "use": 1 if rec.use else 0,
        "height_m": float(rec.height),
        "height_ref": rec.height_ref,
        "asset": rec.asset or "",
        "az_rotation_deg": float(rec.az_rotation),
        "az_start_deg": float(rec.az_start),
        "az_end_deg": float(rec.az_end),
        "range_km": float(rec.range_km),
        SCHEMA_FIELD: SCHEMA_VERSION,
    }


SAVED_FIELDS = tuple(FIELD_NAMES[t] for t in TARGETS) + (SCHEMA_FIELD,)
CSV_HEADER = ("lat", "lon") + SAVED_FIELDS


def csv_text(records: Sequence[SiteRecord]) -> str:
    """The CSV a save writes: comma, ``lat``/``lon`` first, '.' decimals."""
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(CSV_HEADER)
    for rec in records:
        row = record_row(rec)
        w.writerow([repr(float(rec.lat)), repr(float(rec.lon))]
                   + [_csv_value(row[f]) for f in SAVED_FIELDS])
    return buf.getvalue()


#: A cell that starts with one of these is a FORMULA to Excel, LibreOffice and
#: Google Sheets (``=HYPERLINK(...)``, ``=cmd|' /C calc'!A0``, ``@SUM(...)``,
#: ``+1+1``): the spreadsheet evaluates it when the saved CSV is opened. Site
#: names and asset names come from files other people made.
FORMULA_STARTS = ("=", "+", "-", "@", "\t", "\r", "\n")


def spreadsheet_safe(text: str) -> str:
    """*text* as a CSV cell no spreadsheet takes for a formula: a leading
    apostrophe marks it as text (OWASP "CSV injection"). Only for TEXT cells:
    numbers are written by :func:`_csv_value` and keep their sign."""
    return "'" + text if text.startswith(FORMULA_STARTS) else text


def from_spreadsheet_safe(text: str) -> str:
    """Undo :func:`spreadsheet_safe` on load, so a saved name comes back as it
    was typed: one leading apostrophe is dropped when a formula character
    follows it."""
    if len(text) > 1 and text[0] == "'" and text[1:].startswith(FORMULA_STARTS):
        return text[1:]
    return text


def _csv_value(v: Any) -> str:
    if isinstance(v, float):
        return f"{v:g}" if abs(v) < 1e15 else repr(v)
    if isinstance(v, str):
        # A bare carriage return is written unquoted (the line terminator is
        # "\n") and breaks the row for every reader: it becomes a line feed,
        # which the writer quotes.
        return spreadsheet_safe(v.replace("\r\n", "\n").replace("\r", "\n"))
    return str(v)


def write_sites(path: str, records: Sequence[SiteRecord],
                fmt: Optional[str] = None) -> str:
    """Write *records* to *path* ("gpkg" or "csv", else by extension),
    replacing an existing file. Returns the path written."""
    fmt = (fmt or os.path.splitext(path)[1].lstrip(".")).lower()
    if fmt == "csv":
        with open(path, "w", encoding="utf-8", newline="") as fh:
            fh.write(csv_text(records))
        return path
    if fmt != "gpkg":
        raise ValueError(f"unsupported format: {fmt}")
    from osgeo import ogr, osr  # QGIS bundles GDAL

    if os.path.exists(path):
        os.remove(path)
    drv = ogr.GetDriverByName("GPKG")
    ds = drv.CreateDataSource(path)
    if ds is None:
        raise OSError(f"cannot create {path}")
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(4326)
    with_order = getattr(osr, "OAMS_TRADITIONAL_GIS_ORDER", None)
    if with_order is not None:
        srs.SetAxisMappingStrategy(with_order)
    lyr = ds.CreateLayer(GPKG_LAYER_NAME, srs, ogr.wkbPoint)
    types = {"str": ogr.OFTString, "int": ogr.OFTInteger, "real": ogr.OFTReal}
    for fname in SAVED_FIELDS:
        lyr.CreateField(ogr.FieldDefn(fname, types[FIELD_TYPES[fname]]))
    lyr.StartTransaction()
    for rec in records:
        feat = ogr.Feature(lyr.GetLayerDefn())
        for fname, value in record_row(rec).items():
            feat.SetField(fname, value)
        geom = ogr.Geometry(ogr.wkbPoint)
        geom.AddPoint_2D(float(rec.lon), float(rec.lat))
        feat.SetGeometry(geom)
        lyr.CreateFeature(feat)
    lyr.CommitTransaction()
    ds.FlushCache()
    ds = None  # close
    return path


# ---------------------------------------------------------------------------
# Delimited text (CSV / TXT) sniffing
# ---------------------------------------------------------------------------

DELIMITED_EXTENSIONS = (".csv", ".txt", ".tsv")


@dataclasses.dataclass
class DelimitedInfo:
    delimiter: str
    decimal_comma: bool
    x_field: Optional[str]
    y_field: Optional[str]
    #: "latlon" (degrees by name), "xy" (x/y, CRS to choose) or "" (none).
    kind: str
    fields: List[str]
    error: Optional[str] = None


def sniff_delimited(text: str) -> DelimitedInfo:
    """Delimiter (``,`` ``;`` tab), decimal comma and coordinate columns of
    a delimited file's first lines (*text*, BOM allowed)."""
    text = text.lstrip("\ufeff")
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
        return DelimitedInfo(",", False, None, None, "", [], "the file is empty")
    header = lines[0]
    counts = {d: header.count(d) for d in (";", "\t", ",")}
    delim = max(counts, key=lambda d: (counts[d], d != ","))
    if counts[delim] == 0:
        delim = ","
    rows = list(csv.reader(lines, delimiter=delim))
    fields = [f.strip() for f in rows[0]]
    y = _find_alias(fields, LAT_ALIASES)
    x = _find_alias(fields, LON_ALIASES)
    kind = "latlon" if (x and y) else ""
    if not kind:
        y = _find_alias(fields, Y_ALIASES)
        x = _find_alias(fields, X_ALIASES)
        kind = "xy" if (x and y) else ""
    decimal_comma = False
    if kind and delim != ",":
        xi, yi = fields.index(x), fields.index(y)
        for r in rows[1:50]:
            for i in (xi, yi):
                if i < len(r) and re.fullmatch(r"\s*-?\d+,\d+\s*", r[i]):
                    decimal_comma = True
    error = None
    if not kind:
        error = ("no coordinate columns found: name them lat / lon (or "
                 "latitude / longitude), or x / y — found "
                 + ", ".join(fields[:12]))
    return DelimitedInfo(delim, decimal_comma, x, y, kind, fields, error)


def delimited_uri(path: str, info: DelimitedInfo, crs_authid: str = "EPSG:4326") -> str:
    """The QGIS delimited-text provider URI for *path* as sniffed.

    Query values go in literally: the provider does not percent-decode them
    (measured, QGIS 3.22: ``delimiter=%3B`` gives an invalid layer and
    ``decimalPoint=%2C`` a layer with no features)."""
    from urllib.parse import quote

    url = "file:///" + quote(os.path.abspath(path).replace("\\", "/").lstrip("/"))
    delim = {"\t": "\\t", ";": ";", ",": ","}[info.delimiter]
    parts = [
        "type=csv",
        f"delimiter={delim}",
        "detectTypes=yes",
        "encoding=UTF-8",
        "geomType=point",
        f"xField={info.x_field or ''}",
        f"yField={info.y_field or ''}",
        f"crs={crs_authid}",
        "spatialIndex=no",
        "subsetIndex=no",
        "watchFile=no",
    ]
    if info.decimal_comma:
        parts.append("decimalPoint=,")
    return url + "?" + "&".join(parts)


# ---------------------------------------------------------------------------
# QGIS: open a source, read its features
# ---------------------------------------------------------------------------

def read_head(path: str, size: int = 65536) -> str:
    with open(path, "rb") as fh:
        data = fh.read(size)
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("latin-1")


def open_source_layer(path: str, xy_crs: str = "EPSG:4326"):
    """``(QgsVectorLayer or None, error or None, DelimitedInfo or None)``
    for a file. CSV / TXT go through the delimited-text provider (sniffed
    delimiter, decimal comma, lat/lon or x/y columns in *xy_crs*), every
    other file through OGR."""
    from qgis.core import QgsVectorLayer

    base = os.path.basename(path)
    if not os.path.isfile(path):
        return None, f"{path} does not exist.", None
    if os.path.splitext(path)[1].lower() in DELIMITED_EXTENSIONS:
        head = read_head(path)
        info = sniff_delimited(head)
        if info.error:
            return None, f"{base}: {info.error}.", info
        crs = "EPSG:4326" if info.kind == "latlon" else xy_crs
        layer = QgsVectorLayer(delimited_uri(path, info, crs), base, "delimitedtext")
    else:
        from . import gdal_guard
        hidden = gdal_guard.disguise(path, vector=True)
        if hidden:
            # An OGR virtual source saved as sites.gpkg: opening it would
            # open what it names (audit 2026-12-05, P-2).
            return None, f"{base} was not opened: {hidden}.", None
        layer = QgsVectorLayer(path, base, "ogr")
        info = None
    if not layer.isValid():
        return None, f"QGIS cannot open {base} as a vector layer.", info
    return layer, None, info


def geometry_kind(layer) -> str:
    from qgis.core import QgsWkbTypes

    gt = layer.geometryType()
    if gt == QgsWkbTypes.GeometryType.PointGeometry:
        return GEOM_POINT
    if gt == QgsWkbTypes.GeometryType.LineGeometry:
        return GEOM_LINE
    if gt == QgsWkbTypes.GeometryType.PolygonGeometry:
        return GEOM_POLYGON
    return GEOM_NONE


def layer_has_z(layer) -> bool:
    from qgis.core import QgsWkbTypes

    return bool(QgsWkbTypes.hasZ(layer.wkbType()))


def layer_problem(layer, use_centroid: bool = False) -> Optional[str]:
    """Why *layer* cannot be loaded as sites at all, or None."""
    if layer is None or not layer.isValid():
        return "The layer is not valid."
    kind = geometry_kind(layer)
    if kind == GEOM_NONE:
        return (f'"{layer.name()}" has no geometry. A table needs lat / lon '
                "(or x / y) columns — open it as a CSV file.")
    if kind in (GEOM_LINE, GEOM_POLYGON) and not use_centroid:
        return (f'"{layer.name()}" holds {kind}s, not points. Tick "Use '
                f'centroid of lines / polygons" to load one site per {kind} '
                "at its centroid.")
    crs = layer.crs()
    if not crs.isValid():
        return (f'"{layer.name()}" has no valid CRS, so its coordinates '
                "cannot be placed. Set the layer's CRS in QGIS first.")
    return None


def feature_points(geom, use_centroid: bool
                   ) -> Tuple[List[Tuple[float, float, Optional[float]]], Optional[str]]:
    """The points of one ``QgsGeometry`` (layer CRS), via :func:`geometry_sites`."""
    from qgis.core import QgsWkbTypes

    if geom is None or geom.isNull() or geom.isEmpty():
        return geometry_sites(GEOM_NONE, [])
    gt = geom.type()
    has_z = QgsWkbTypes.hasZ(geom.wkbType())
    if gt == QgsWkbTypes.GeometryType.PointGeometry:
        abstract = geom.constGet()
        pts = []
        n = abstract.numGeometries() if hasattr(abstract, "numGeometries") else 0
        singles = [abstract.geometryN(i) for i in range(n)] if n else [abstract]
        for p in singles:
            z = p.z() if has_z else None
            if z is not None and math.isnan(z):
                z = None
            pts.append((p.x(), p.y(), z))
        return geometry_sites(GEOM_POINT, pts)
    kind = GEOM_LINE if gt == QgsWkbTypes.GeometryType.LineGeometry else GEOM_POLYGON
    centroid = None
    if use_centroid:
        c = geom.centroid()
        if c is not None and not c.isNull():
            pt = c.asPoint()
            centroid = (pt.x(), pt.y())
    return geometry_sites(kind, [], centroid, use_centroid)


def _feature_label(fid: int, name: str, part: int, parts: int,
                   noun: str = "feature") -> str:
    label = f"{noun} {fid}"
    if parts > 1:
        label += f" part {part + 1}"
    if name:
        label += f' ("{name}")'
    return label


def read_layer_sites(layer, mapping: SiteMapping, *,
                     transform_context=None,
                     selected_only: bool = False,
                     use_centroid: bool = False,
                     known_assets: Optional[Iterable[str]] = None,
                     limit: Optional[int] = None) -> LoadResult:
    """Every site *layer* yields under *mapping*, in WGS84.

    *limit* stops after that many features (the preview, which also fills
    ``LoadResult.preview``)."""
    from qgis.core import (
        QgsCoordinateReferenceSystem,
        QgsCoordinateTransform,
        QgsCsException,
        QgsFeatureRequest,
        QgsPointXY,
    )

    result = LoadResult()
    problem = layer_problem(layer, use_centroid)
    if problem:
        result.error = problem
        return result
    wgs84 = QgsCoordinateReferenceSystem("EPSG:4326")
    if transform_context is None:
        xform = QgsCoordinateTransform(layer.crs(), wgs84,
                                       _project_instance())
    else:
        xform = QgsCoordinateTransform(layer.crs(), wgs84, transform_context)
    field_names = [f.name() for f in layer.fields()]
    if SCHEMA_FIELD in field_names:
        result.schema_version = _schema_version(layer)
    known = None if known_assets is None else set(known_assets)
    if selected_only:
        features = layer.getSelectedFeatures()
    else:
        req = QgsFeatureRequest()
        if limit is not None:
            req.setLimit(int(limit))
        features = layer.getFeatures(req)
    # A delimited-text feature id is the file's line number.
    noun = "line" if _provider(layer) == "delimitedtext" else "feature"
    count = 0
    for feat in features:
        if limit is not None and count >= limit:
            break
        count += 1
        attrs = {n: feat.attribute(n) for n in field_names}
        pts, err = feature_points(feat.geometry(), use_centroid)
        name_src = mapping.source("name")
        name = ""
        if name_src[0] == KIND_FIELD and not is_null(attrs.get(name_src[1])):
            name = from_spreadsheet_safe(str(attrs.get(name_src[1])).strip())
        if err:
            label = _feature_label(feat.id(), name, 0, 1, noun)
            result.skipped.append((label, err))
            if limit is not None:
                result.preview.append((label, None, "skipped: " + err))
            continue
        for k, (x, y, z) in enumerate(pts):
            label = _feature_label(feat.id(), name, k, len(pts), noun)
            try:
                ll = xform.transform(QgsPointXY(x, y))
            except QgsCsException as exc:
                msg = f"cannot be transformed to WGS84 ({exc})"
                result.skipped.append((label, msg))
                if limit is not None:
                    result.preview.append((label, None, "skipped: " + msg))
                continue
            rec, errors, warns = build_record(attrs, ll.y(), ll.x(), mapping,
                                              known, z=z)
            if rec is None:
                result.skipped.append((label, "; ".join(errors)))
                status = "skipped: " + "; ".join(errors)
            else:
                result.records.append(rec)
                status = "ok" if not warns else "; ".join(warns)
            for w in warns:
                result.warnings.append((label, w))
            if limit is not None:
                result.preview.append((label, rec, status))
    if (result.schema_version is not None
            and result.schema_version > SCHEMA_VERSION):
        result.warnings.insert(0, (
            "file", f"written by a newer Waveshed (sites schema "
                    f"{result.schema_version}, this one reads "
                    f"{SCHEMA_VERSION}); fields it does not know are ignored"))
    return result


def _provider(layer) -> str:
    try:
        return str(layer.providerType())
    except (AttributeError, RuntimeError):
        return ""


def _project_instance():
    from qgis.core import QgsProject

    return QgsProject.instance()


def _schema_version(layer) -> Optional[int]:
    from qgis.core import QgsFeatureRequest

    req = QgsFeatureRequest()
    req.setLimit(1)
    for feat in layer.getFeatures(req):
        v = feat.attribute(SCHEMA_FIELD)
        try:
            return None if is_null(v) else int(parse_number(v))
        except (ValueError, TypeError):
            return None
    return None


def source_signature(layer) -> Tuple[str, str]:
    """``(provider, source)`` a mapping is remembered by."""
    try:
        return layer.providerType(), layer.source()
    except (AttributeError, RuntimeError):
        return "", ""


__all__ = [
    "SCHEMA_VERSION", "SCHEMA_FIELD", "TARGETS", "TARGET_LABELS", "ALIASES",
    "DEFAULTS", "FIELD_NAMES", "SiteRecord", "SiteMapping", "LoadResult",
    "auto_match", "auto_mapping", "build_record", "validate_values",
    "validate_location", "parse_height_ref", "parse_number", "parse_bool",
    "geometry_sites", "format_report", "write_sites", "csv_text",
    "sniff_delimited", "delimited_uri", "open_source_layer",
    "read_layer_sites", "mapping_settings_key",
]
