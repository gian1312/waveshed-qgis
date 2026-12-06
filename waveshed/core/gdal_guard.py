"""A file is opened with GDAL / OGR only when it is what its name says.

GDAL picks the driver from a file's CONTENT, not from its name. Some drivers
hold no data of their own: they describe where data is — a virtual raster
(VRT), an OGR virtual source, a WMS / WMTS / WCS / WFS description, a tile
index. Opening one makes GDAL open whatever it names: a path on another
machine (on Windows the user's NTLM credentials go to that host), a URL. Such
a description saved as ``dem.tif`` in a terrain folder somebody else provided
was opened as soon as the folder was scanned, and one saved as
``buildings.gpkg`` as soon as it was picked (security audit 2026-12-05, P-2).

:func:`disguise` asks GDAL which driver the content selects
(``IdentifyDriverEx``: it reads the file's own first bytes and opens nothing
the file names) and answers with a reason when that driver is neither a
plain, self-contained format (:data:`PLAIN_RASTER`, :data:`PLAIN_VECTOR`) nor
one that claims the file's extension. So ``mosaic.vrt`` stays usable — its
name says what it is, and the user chose it — while a VRT called ``dem.tif``
is refused. A file no driver recognises is left to the open that follows,
which fails as it always did.

A genuine raster can still send GDAL elsewhere through what GDAL opens along
with it — measured, GDAL 3.6.2: not when the file is opened or read at full
size, but as soon as its overviews are consulted, which every ``gdal.Warp``
and ``gdal.Translate`` does:

* ``<file>.ovr`` (external overviews) and ``<file>.msk`` (external mask) are
  opened by content too, so either can be a description in disguise;
* the ``OVERVIEW_FILE`` entry of the ``OVERVIEWS`` metadata domain names the
  overview file by path — from the ``<file>.aux.xml`` next to the raster or
  from the raster's own metadata tag.

:func:`hidden_reference` finds those, and :func:`require` — what every site
calls before it hands a path to Warp / Translate — refuses both kinds.

Not covered: a netCDF / HDF5 file can link to other files from inside a
genuine container; GDAL offers no way to see that without opening it.
"""

from __future__ import annotations

import os
from typing import Any, Iterator, Optional

from osgeo import gdal

#: Raster drivers whose files hold their own pixels (at most a sidecar of the
#: same name next to them). A file one of these recognises is opened whatever
#: it is called: a GeoTIFF named ``.dem`` is a naming slip, not a disguise.
PLAIN_RASTER = frozenset((
    "GTiff", "COG", "AAIGrid", "HFA", "SRTMHGT", "USGSDEM", "DTED", "EHdr",
    "ENVI", "GenBin", "XYZ", "GSAG", "GSBG", "GS7BG", "BT", "Terragen",
    "RST", "SAGA", "KEA", "AIG", "ERS", "PCIDSK", "NITF", "GRIB",
    "JP2OpenJPEG", "JP2ECW", "JP2KAK", "JP2MrSID", "JPEG2000", "ECW",
    "MrSID", "PNG", "JPEG", "BMP", "GIF",
    "netCDF", "HDF4", "HDF5", "GPKG", "MBTiles",
))

#: The same for vector drivers.
PLAIN_VECTOR = frozenset((
    "ESRI Shapefile", "GPKG", "GeoJSON", "GeoJSONSeq", "ESRIJSON",
    "TopoJSON", "FlatGeobuf", "CSV", "GPX", "DXF", "SQLite",
    "MapInfo File", "OpenFileGDB", "Parquet", "Arrow",
))


#: What GDAL appends to a raster's name to find the files it opens along
#: with it, picking THEIR driver from content as well.
COMPANION_SUFFIXES = (".ovr", ".msk")

#: How long a chain of overview files is followed. A real one is one file
#: long; a longer one is refused instead of walked.
_MAX_CHAIN = 3

_ADVICE_DISGUISE = (
    "Opening it would make GDAL open the other files or addresses written "
    "in it. If it came from somebody else, do not use it. If it is your "
    "own, give it its real extension and add it again.")
_ADVICE_REFERENCE = (
    "Using the file would make GDAL open what is written there. If the "
    "file came from somebody else, do not use it. If it is your own, "
    "delete that companion file or entry: the raster is read without it.")


class DisguisedFile(RuntimeError):
    """A file whose content selects a driver its name does not announce, or
    a raster that sends GDAL elsewhere through a companion file."""


def _extensions(driver) -> list:
    """The file extensions *driver* claims, lower case, without the dot."""
    out = []
    for key in (gdal.DMD_EXTENSIONS, gdal.DMD_EXTENSION):
        with _quiet():
            value = driver.GetMetadataItem(key) or ""
        out += [e.lower().lstrip(".") for e in value.split() if e.strip(".")]
    return out


class _quiet:
    """GDAL's errors kept off the log for one call (a refused or unknown
    file is reported by the caller, in its own words)."""

    def __enter__(self):
        gdal.PushErrorHandler("CPLQuietErrorHandler")

    def __exit__(self, *exc):
        gdal.PopErrorHandler()
        return False


def _identify(path: str, vector: bool) -> Any:
    """The driver the content of *path* selects, or None (unknown, missing,
    no usable GDAL). Reads the file's own first bytes only."""
    try:
        with _quiet():
            return gdal.IdentifyDriverEx(
                path, gdal.OF_VECTOR if vector else gdal.OF_RASTER)
    except Exception:  # noqa: BLE001 — exceptions mode on in the host
        return None


def disguise(path: object, vector: bool = False) -> Optional[str]:
    """Why the file at *path* must not be opened, or None when it may.

    The reason is one sentence without its full stop, naming what the
    content really is (``GDAL reads it as "Virtual Raster" (VRT), which
    describes data kept elsewhere, and not as the data its name
    announces``). *vector*: the open that follows is an OGR one. Never
    raises; never opens what the file names.
    """
    if not _is_path(path):
        return None
    driver = _identify(path, vector)
    if driver is None:
        return None
    try:
        name = driver.ShortName
        if name in (PLAIN_VECTOR if vector else PLAIN_RASTER):
            return None
        lower = path.lower()
        claimed = _extensions(driver)
        if any(lower.endswith("." + ext) for ext in claimed):
            return None
        long_name = driver.LongName or name
    except Exception:  # noqa: BLE001 — a driver object we cannot read
        return None
    return (f'GDAL reads it as "{long_name}" ({name}), which describes data '
            "kept elsewhere, and not as the data its name announces")


def _exists(path: str) -> bool:
    """*path* exists, as GDAL sees it (``/vsizip/…`` names included)."""
    try:
        with _quiet():
            return gdal.VSIStatL(path, gdal.VSI_STAT_EXISTS_FLAG) is not None
    except Exception:  # noqa: BLE001 — exceptions mode on in the host
        return False


def _folder(path: str) -> str:
    """The folder of *path* as one comparable string (no file access)."""
    return os.path.normcase(os.path.dirname(os.path.abspath(path)))


def _companions(path: str) -> Iterator[str]:
    """The companion names GDAL tries for the raster at *path*: both
    spellings where the file system tells them apart."""
    seen = set()
    for suffix in COMPANION_SUFFIXES:
        for name in (path + suffix, path + suffix.upper()):
            key = os.path.normcase(name)
            if key not in seen:
                seen.add(key)
                yield name


def _declared_overview_file(path: str) -> Optional[str]:
    """The file the raster at *path* declares its overviews to be in, as GDAL
    would open it, or None. Opening the raster for this contacts nothing:
    GDAL follows the entry only when overviews are consulted."""
    try:
        with _quiet():
            ds = gdal.Open(path, gdal.GA_ReadOnly)
            value = (ds.GetMetadataItem("OVERVIEW_FILE", "OVERVIEWS")
                     if ds is not None else None)
            ds = None
    except Exception:  # noqa: BLE001 — unreadable: the caller's open says so
        return None
    if not isinstance(value, str) or not value.strip():
        return None
    if value[:10].upper() == ":::BASE:::":      # GDAL: relative to the raster
        return os.path.join(os.path.dirname(path), value[10:])
    return value


def _in_pam_proxy_dir(path: str) -> bool:
    """*path* is in the folder the user told GDAL to keep such files in
    (``GDAL_PAM_PROXY_DIR``): their own arrangement, not the file's."""
    try:
        proxy = gdal.GetConfigOption("GDAL_PAM_PROXY_DIR")
    except Exception:  # noqa: BLE001
        proxy = None
    return bool(proxy) and _folder(path) == os.path.normcase(
        os.path.abspath(proxy))


def _companion_problem(companion: str, depth: int) -> Optional[str]:
    """Why the file GDAL would open along with a raster must not be opened."""
    if not _exists(companion):
        return None
    driver = _identify(companion, False)
    if driver is None:
        return None                 # GDAL cannot open it either: ignored
    name = driver.ShortName
    if name not in PLAIN_RASTER:
        return (f'The file "{os.path.basename(companion)}" next to it, which '
                f'GDAL opens along with it, is read as "{driver.LongName or name}" '
                f"({name}), which describes data kept elsewhere")
    return _reference(companion, depth + 1)


def _reference(path: str, depth: int) -> Optional[str]:
    if depth > _MAX_CHAIN:
        return "Its overview files refer to one another without end"
    declared = _declared_overview_file(path)
    if declared is not None:
        if _folder(declared) != _folder(path) and not _in_pam_proxy_dir(declared):
            return ("Its overviews are declared to be kept in another place "
                    "(the OVERVIEW_FILE entry in its metadata or in the "
                    ".aux.xml file next to it)")
        problem = _companion_problem(declared, depth)
        if problem:
            return problem
    for companion in _companions(path):
        problem = _companion_problem(companion, depth)
        if problem:
            return problem
    return None


def hidden_reference(path: object) -> Optional[str]:
    """Why the raster at *path* — itself what its name says — must still not
    be handed to GDAL, or None when it may.

    A sentence without its full stop: a companion file GDAL opens along
    with it (``.ovr``, ``.msk``, the declared overview file) is a
    description in disguise, or the overviews are declared to be outside the
    raster's folder. Opens the raster and its existing companions read-only
    (which contacts nothing) and follows a chain of overview files at most
    :data:`_MAX_CHAIN` deep. None for a file that is itself a disguise
    (:func:`disguise` is the answer there; it is not opened). Never raises.
    """
    if not _is_path(path) or disguise(path) is not None:
        return None
    return _reference_or_none(path)


def _is_path(path: object) -> bool:
    return isinstance(path, str) and bool(path.strip())


def _reference_or_none(path: str) -> Optional[str]:
    """:func:`_reference` of a raster :func:`disguise` has passed."""
    try:
        return _reference(path, 0)
    except Exception:  # noqa: BLE001 — a guard never fails the honest file
        return None


def require(path: object, vector: bool = False) -> None:
    """Raise :class:`DisguisedFile` when *path* is a disguise
    (:func:`disguise`) or, for a raster, sends GDAL elsewhere through a
    companion (:func:`hidden_reference`); the message names the file and
    what to do. For every path handed to ``gdal.Warp`` / ``gdal.Translate``
    or read through overviews."""
    reason, advice = disguise(path, vector), _ADVICE_DISGUISE
    if reason is None and not vector and _is_path(path):
        reason, advice = _reference_or_none(path), _ADVICE_REFERENCE
    if reason is None:
        return
    raise DisguisedFile(
        f"This file was not opened:\n{path}\n\n{reason}. {advice}")


__all__ = ["COMPANION_SUFFIXES", "DisguisedFile", "PLAIN_RASTER",
           "PLAIN_VECTOR", "disguise", "hidden_reference", "require"]
