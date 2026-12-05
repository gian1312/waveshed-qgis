"""Development test layers for the 360° tab's "Load sites…" (owner, 2026-12-05).

``deploy.py`` launches QGIS with ``--code tools/dev_test_layers.py``; QGIS runs
this file once at start-up and it adds in-memory layers (nothing is written to
disk, nothing ships with the plugin) to a "Waveshed test sites" group:

* masts LV95 — EPSG:2056 points whose field names the mapping dialog matches by
  alias (``antenna_height``, ``mode`` agl/AMSL/gnd, ``equipment``, ``bearing``,
  ``sector_start/end``, ``radius`` in METRES, ``active`` yes/1/Y/no/true); two
  invalid rows ("Bad height", "Bad range") must be skipped with their reason,
  Chasseral's asset is unknown, Säntis loads unchecked.
* masts German names — the same sites with ``Standort``, ``Hoehe_ft``,
  ``Bezug``, ``Reichweite_mi``: nothing matches by alias, map by hand (ft, mi).
* masts with Z — WGS84 PointZ, the antenna height only in Z ("Height from
  geometry Z").
* multipoint — one feature, three sites.
* polygons — refused until "Use centroid" is ticked.

It also WRITES test files for "Load sites… → File" (never loaded as layers)
into ``$WAVESHED_TEST_FILES_DIR`` (deploy.py sets it to ``<repo>/tmp/test_sites``,
gitignored), overwritten at every start:
``test_sites_lv95.gpkg`` (the LV95 masts), ``test_sites_semicolon_decimal_comma.csv``
(BOM, ``;``, decimal comma, German headers), ``test_sites_lv95_xy.txt`` (tab,
E/N in EPSG:2056 — pick that CRS), ``test_sites_multipoint.geojson``,
``test_sites_polygons.geojson``.

Asset names used: "Demo Omni", "Demo Yagi" (create them to see them match).
Also usable by hand from the QGIS Python console:
``exec(open(r"<repo>/tools/dev_test_layers.py").read())``.
"""

from qgis.core import (
    QgsFeature,
    QgsGeometry,
    QgsLayerTreeGroup,
    QgsPoint,
    QgsProject,
    QgsVectorLayer,
)
from qgis.PyQt.QtCore import QTimer

GROUP = "Waveshed test sites"

# name, lat, lon, height, mode, asset, bearing, start, end, radius_m, active
_SITES = [
    ("Rigi Kulm", 47.0565, 8.4851, 30, "agl", "Demo Omni", 0, 0, 360, "50000", "yes"),
    ("Pilatus", 46.9790, 8.2551, 15, "AGL", "Demo Yagi", 45, 0, 180, "40000", "1"),
    ("Uetliberg", 47.3497, 8.4918, 2000, "AMSL", "", 0, 0, 360, "30000", "Y"),
    ("Saentis", 47.2493, 9.3433, 10, "gnd", "Demo Omni", 0, 0, 360, "80000", "no"),
    ("Chasseral", 47.1330, 7.0590, 25, "agl", "Unknown Radio X", 0, 0, 360, "60000", "true"),
    ("Niesen", 46.6457, 7.6510, 5, "agl", "", 270, 180, 360, "25000", "1"),
    ("Bad height", 47.2000, 7.5000, -5, "agl", "", 0, 0, 360, "20000", "1"),
    ("Bad range", 47.4000, 7.9000, 10, "agl", "", 0, 0, 360, "far", "1"),
]


def _lv95(lat: float, lon: float):
    """WGS84 -> EPSG:2056 through QGIS (no hard-coded formula)."""
    from qgis.core import (QgsCoordinateReferenceSystem,
                           QgsCoordinateTransform, QgsPointXY)
    xform = QgsCoordinateTransform(
        QgsCoordinateReferenceSystem("EPSG:4326"),
        QgsCoordinateReferenceSystem("EPSG:2056"),
        QgsProject.instance())
    return xform.transform(QgsPointXY(lon, lat))


def _layer(uri: str, name: str, rows) -> QgsVectorLayer:
    layer = QgsVectorLayer(uri, name, "memory")
    feats = []
    for geom, attrs in rows:
        feat = QgsFeature(layer.fields())
        feat.setGeometry(geom)
        feat.setAttributes(attrs)
        feats.append(feat)
    layer.dataProvider().addFeatures(feats)
    layer.updateExtents()
    return layer


def build_layers() -> list:
    masts = _layer(
        "Point?crs=EPSG:2056&field=name:string&field=antenna_height:double"
        "&field=mode:string&field=equipment:string&field=bearing:double"
        "&field=sector_start:double&field=sector_end:double"
        "&field=radius:string&field=active:string",
        "masts LV95",
        [(QgsGeometry.fromPointXY(_lv95(lat, lon)),
          [n, h, mode, asset, brg, a0, a1, rad, act])
         for n, lat, lon, h, mode, asset, brg, a0, a1, rad, act in _SITES])
    german = _layer(
        "Point?crs=EPSG:4326&field=Standort:string&field=Hoehe_ft:double"
        "&field=Bezug:string&field=Reichweite_mi:double",
        "masts German names (ft, mi)",
        [(QgsGeometry(QgsPoint(lon, lat)),
          [n, round(h / 0.3048, 1), mode.upper(), 25.5])
         for n, lat, lon, h, mode, *_ in _SITES[:6]])
    with_z = _layer(
        "PointZ?crs=EPSG:4326&field=name:string",
        "masts with Z (height in Z)",
        [(QgsGeometry(QgsPoint(lon, lat, h)), [n])
         for n, lat, lon, h, *_ in _SITES[:4]])
    multi = _layer(
        "MultiPoint?crs=EPSG:4326&field=name:string&field=height:double",
        "multipoint (3 sites)",
        [(QgsGeometry.fromWkt(
            "MultiPoint ((8.30 47.05),(8.35 47.10),(8.40 47.15))"),
          ["Trio", 12.0])])
    polys = _layer(
        "Polygon?crs=EPSG:4326&field=name:string&field=height:double",
        "polygons (centroid)",
        [(QgsGeometry.fromWkt(
            "Polygon ((8.50 47.30, 8.56 47.30, 8.56 47.34, 8.50 47.34, "
            "8.50 47.30))"), ["Zurich block", 12.0]),
         (QgsGeometry.fromWkt(
             "Polygon ((7.40 46.90, 7.48 46.90, 7.48 46.96, 7.40 46.96, "
             "7.40 46.90))"), ["Bern block", 12.0])])
    return [masts, german, with_z, multi, polys]


def add_test_layers() -> QgsLayerTreeGroup:
    """(Re)create the group with fresh layers; the project stays clean."""
    project = QgsProject.instance()
    root = project.layerTreeRoot()
    old = root.findGroup(GROUP)
    if old is not None:
        project.removeMapLayers(old.findLayerIds())
        root.removeChildNode(old)
    group = root.insertGroup(0, GROUP)
    for layer in build_layers():
        project.addMapLayer(layer, False)
        group.addLayer(layer)
    # Memory layers only: no "save changes?" prompt on quit for them alone.
    project.setDirty(False)
    return group


def write_test_files(out_dir: str) -> list:
    """Write the file variants into *out_dir*; returns the paths. Layers are
    built fresh (memory) and written, never added to the project."""
    import csv
    import os

    from qgis.core import QgsCoordinateTransformContext, QgsVectorFileWriter

    os.makedirs(out_dir, exist_ok=True)
    masts, _german, _z, multi, polys = build_layers()
    written = []

    def ogr_write(layer, name, driver):
        path = os.path.join(out_dir, name)
        if os.path.exists(path):
            os.remove(path)
        opts = QgsVectorFileWriter.SaveVectorOptions()
        opts.driverName = driver
        opts.layerName = os.path.splitext(name)[0]
        result = QgsVectorFileWriter.writeAsVectorFormatV2(
            layer, path, QgsCoordinateTransformContext(), opts)
        if result[0] != QgsVectorFileWriter.WriterError.NoError:
            raise RuntimeError(f"{name}: {result[1]}")
        written.append(path)

    ogr_write(masts, "test_sites_lv95.gpkg", "GPKG")
    ogr_write(multi, "test_sites_multipoint.geojson", "GeoJSON")
    ogr_write(polys, "test_sites_polygons.geojson", "GeoJSON")

    # Excel style: UTF-8 BOM, ';', decimal comma, German headers.
    path = os.path.join(out_dir, "test_sites_semicolon_decimal_comma.csv")
    with open(path, "w", encoding="utf-8-sig", newline="") as fh:
        out = csv.writer(fh, delimiter=";")
        out.writerow(["Standort", "lat", "lon", "Hoehe_ft", "Bezug",
                      "Reichweite_mi"])
        for n, lat, lon, h, mode, *_ in _SITES[:6]:
            out.writerow([n, str(lat).replace(".", ","),
                          str(lon).replace(".", ","),
                          str(round(h / 0.3048, 1)).replace(".", ","),
                          mode.upper(), "25,5"])
    written.append(path)

    # Tab-separated E/N in EPSG:2056.
    path = os.path.join(out_dir, "test_sites_lv95_xy.txt")
    with open(path, "w", encoding="utf-8", newline="") as fh:
        fh.write("site\tE\tN\th\n")
        for n, lat, lon, h, *_ in _SITES[:4]:
            pt = _lv95(lat, lon)
            fh.write(f"{n}\t{pt.x():.2f}\t{pt.y():.2f}\t{h}\n")
    written.append(path)
    return written


def _start_up() -> None:
    import os

    from qgis.core import Qgis, QgsMessageLog

    add_test_layers()
    out_dir = os.environ.get("WAVESHED_TEST_FILES_DIR", "")
    if out_dir:
        try:
            paths = write_test_files(out_dir)
            QgsMessageLog.logMessage(
                f"Test files for Load sites: {len(paths)} written to {out_dir}",
                "Waveshed", Qgis.MessageLevel.Info)
        except Exception as exc:  # noqa: BLE001 — a dev helper, never fatal
            QgsMessageLog.logMessage(
                f"Test files for Load sites not written to {out_dir}: {exc}",
                "Waveshed", Qgis.MessageLevel.Warning)


# Deferred: --code runs while QGIS is still finishing its start-up.
QTimer.singleShot(0, _start_up)
