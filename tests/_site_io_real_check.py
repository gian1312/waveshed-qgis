"""Real-PyQGIS checks of the sites save / load path (core/site_io and the
Load sites dialog), run by tests/test_site_io_real.py in a subprocess —
the pytest session itself has QGIS stubbed (conftest).

Usage: python3 _site_io_real_check.py <scratch dir>
Prints one ``OK <name>`` line per check, ``FAIL <name>: <why>`` otherwise,
and exits non-zero on any failure.
"""

import math
import os
import sys
import traceback

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from qgis.core import QgsApplication, QgsProject, QgsVectorLayer  # noqa: E402

APP = QgsApplication([], True)
APP.initQgis()

from osgeo import ogr, osr  # noqa: E402

from waveshed.core import site_io as s  # noqa: E402

OUT = sys.argv[1]
os.makedirs(OUT, exist_ok=True)
FAILED = []


def check(name):
    def deco(fn):
        try:
            fn()
            print(f"OK {name}")
        except Exception:  # noqa: BLE001 — report every failure
            FAILED.append(name)
            print(f"FAIL {name}: {traceback.format_exc()}")
        return fn
    return deco


def load(path, mapping=None, **kw):
    layer, err, _info = s.open_source_layer(path, **{k: v for k, v in kw.items()
                                                    if k == "xy_crs"})
    assert layer is not None, err
    if mapping is None:
        mapping = s.auto_mapping([f.name() for f in layer.fields()])
    kw.pop("xy_crs", None)
    return layer, s.read_layer_sites(layer, mapping, **kw)


def ogr_layer(path, epsg, gtype, features, fields=(("name", ogr.OFTString),)):
    if os.path.exists(path):
        os.remove(path)
    drv = ogr.GetDriverByName(
        "GPKG" if path.endswith(".gpkg") else "ESRI Shapefile")
    ds = drv.CreateDataSource(path)
    srs = None
    if epsg:
        srs = osr.SpatialReference()
        srs.ImportFromEPSG(epsg)
    lyr = ds.CreateLayer("sites", srs, gtype)
    for fname, ftype in fields:
        lyr.CreateField(ogr.FieldDefn(fname, ftype))
    for wkt, attrs in features:
        f = ogr.Feature(lyr.GetLayerDefn())
        for k, v in attrs.items():
            f.SetField(k, v)
        f.SetGeometry(ogr.CreateGeometryFromWkt(wkt))
        lyr.CreateFeature(f)
    ds = None
    return path


RECS = [
    s.SiteRecord(47.123456, 8.654321, name="Zürich Höhe", use=True, height=35.5,
                 height_ref="AGL", asset="", az_rotation=90.0, az_start=350.0,
                 az_end=20.0, range_km=25),
    s.SiteRecord(-33.9, 151.2, name="", use=False, height=-12.0,
                 height_ref="AMSL", asset="Radio A", az_rotation=0.0,
                 az_start=0.0, az_end=360.0, range_km=500),
]


@check("roundtrip_gpkg")
def _():
    p = s.write_sites(os.path.join(OUT, "rt.gpkg"), RECS)
    layer, res = load(p, known_assets=["Radio A"])
    assert layer.crs().authid() == "EPSG:4326", layer.crs().authid()
    assert res.error is None and not res.skipped and not res.warnings, res
    assert res.schema_version == 1
    assert res.records == RECS, (res.records, RECS)


@check("roundtrip_csv")
def _():
    p = s.write_sites(os.path.join(OUT, "rt.csv"), RECS)
    with open(p, "rb") as fh:
        head = fh.read(3)
    assert head != b"\xef\xbb\xbf"  # plain UTF-8
    layer, res = load(p, known_assets=["Radio A"])
    assert layer.providerType() == "delimitedtext"
    assert not res.skipped and not res.warnings, res
    assert res.records == RECS, (res.records, RECS)


@check("csv_semicolon_decimal_comma_bom")
def _():
    p = os.path.join(OUT, "semi.csv")
    with open(p, "w", encoding="utf-8-sig") as fh:
        fh.write("Latitude;Longitude;Site;Antenna_Height;Ref;Radius\n"
                 "47,5;8,25;A;30,5;amsl;12\n"
                 "46,1;7,2;B;12;gnd;7,6\n"
                 "46,2;7,3;C;0,2;agl;10\n")
    layer, res = load(p, known_assets=[])
    assert [f.name() for f in layer.fields()][0] == "Latitude"  # BOM gone
    assert [r.name for r in res.records] == ["A", "B"], res
    a, b = res.records
    assert (a.lat, a.lon, a.height, a.height_ref, a.range_km) == (47.5, 8.25, 30.5, "AMSL", 12)
    assert (b.height_ref, b.range_km) == ("AGL", 8)
    assert len(res.skipped) == 1 and res.skipped[0][0].startswith("line"), res.skipped
    assert any("rounded" in w for _l, w in res.warnings)


@check("csv_tab_xy_projected")
def _():
    p = os.path.join(OUT, "xy.txt")
    with open(p, "w", encoding="utf-8") as fh:
        fh.write("x\ty\tname\n2683000\t1248000\tA\n")
    _layer, res = load(p, xy_crs="EPSG:2056")
    r = res.records[0]
    assert abs(r.lat - 47.3776) < 1e-3 and abs(r.lon - 8.5377) < 1e-3, r


@check("crs_2056")
def _():
    p = ogr_layer(os.path.join(OUT, "lv95.gpkg"), 2056, ogr.wkbPoint,
                  [("POINT (2600000 1200000)", {"name": "Bern"})])
    _layer, res = load(p)
    r = res.records[0]
    # LV95 origin (old Bern observatory): 46.95108 N, 7.43864 E.
    assert abs(r.lat - 46.9510827) < 1e-4 and abs(r.lon - 7.4386372) < 1e-4, r
    assert r.name == "Bern"


@check("crs_3857")
def _():
    lat, lon = 47.0, 8.5
    rr = 6378137.0
    x = math.radians(lon) * rr
    y = rr * math.log(math.tan(math.pi / 4 + math.radians(lat) / 2))
    p = ogr_layer(os.path.join(OUT, "merc.gpkg"), 3857, ogr.wkbPoint,
                  [(f"POINT ({x} {y})", {"name": "M"})])
    _layer, res = load(p)
    r = res.records[0]
    assert abs(r.lat - lat) < 1e-7 and abs(r.lon - lon) < 1e-7, r


@check("multipoint_one_site_per_part")
def _():
    p = ogr_layer(os.path.join(OUT, "multi.gpkg"), 4326, ogr.wkbMultiPoint,
                  [("MULTIPOINT ((8 47),(9 46),(10 45))", {"name": "M"})])
    _layer, res = load(p)
    assert [(r.lat, r.lon) for r in res.records] == [(47, 8), (46, 9), (45, 10)], res


@check("point_z_only_when_mapped")
def _():
    p = ogr_layer(os.path.join(OUT, "z.gpkg"), 4326, ogr.wkbPoint25D,
                  [("POINT Z (8 47 55)", {"name": "Z"})])
    layer, res = load(p)
    assert s.layer_has_z(layer)
    assert res.records[0].height == 30.0  # Z ignored by default
    m = s.auto_mapping(["name"])
    m.targets["height"] = (s.KIND_Z, "")
    _layer, res = load(p, mapping=m)
    assert res.records[0].height == 55.0, res


@check("polygon_refused_or_centroid")
def _():
    p = ogr_layer(os.path.join(OUT, "poly.gpkg"), 4326, ogr.wkbPolygon,
                  [("POLYGON ((8 47,10 47,10 49,8 49,8 47))", {"name": "P"})])
    _layer, res = load(p)
    assert res.error and "centroid" in res.error and not res.records, res
    _layer, res = load(p, use_centroid=True)
    r = res.records[0]
    assert abs(r.lat - 48) < 1e-9 and abs(r.lon - 9) < 1e-9, r


@check("invalid_crs_refused")
def _():
    p = ogr_layer(os.path.join(OUT, "nocrs.shp"), None, ogr.wkbPoint,
                  [("POINT (8 47)", {"name": "N"})])
    layer, res = load(p)
    assert not layer.crs().isValid()
    assert res.error and "CRS" in res.error, res


@check("selected_features_only")
def _():
    p = ogr_layer(os.path.join(OUT, "sel.gpkg"), 4326, ogr.wkbPoint,
                  [("POINT (8 47)", {"name": "a"}), ("POINT (9 47)", {"name": "b"})])
    layer = QgsVectorLayer(p, "sel", "ogr")
    ids = [f.id() for f in layer.getFeatures() if f["name"] == "b"]
    layer.selectByIds(ids)
    res = s.read_layer_sites(layer, s.auto_mapping(["name"]), selected_only=True)
    assert [r.name for r in res.records] == ["b"], res


@check("mapping_dialog_projected_gpkg")
def _():
    from qgis.PyQt.QtWidgets import QMessageBox
    from qgis.core import QgsSettings
    from unittest import mock
    from waveshed.gui import site_io_dialog as sid

    p = ogr_layer(os.path.join(OUT, "dlg.gpkg"), 2056, ogr.wkbPoint,
                  [(f"POINT ({2600000 + 1000 * i} 1200000)",
                    {"Label": f"S{i}", "HGT_FT": 100.0, "Mode": "msl",
                     "Antenna": "Radio A" if i % 2 else "Nope",
                     "Radius_m": 15000.0})
                   for i in range(15)],
                  fields=(("Label", ogr.OFTString), ("HGT_FT", ogr.OFTReal),
                          ("Mode", ogr.OFTString), ("Antenna", ogr.OFTString),
                          ("Radius_m", ogr.OFTReal)))
    layer = QgsVectorLayer(p, "dlg", "ogr")
    QgsProject.instance().addMapLayer(layer)
    key = s.mapping_settings_key(*s.source_signature(layer))
    QgsSettings().remove(key)
    iface = mock.MagicMock()
    dlg = sid.LoadSitesDialog(iface, ["Radio A"])
    dlg.combo_layer.setLayer(layer)
    APP.processEvents()
    assert dlg.radio_layer.isChecked()
    m = dlg.mapping()
    assert m.targets["name"] == (s.KIND_FIELD, "Label"), m
    assert m.targets["height"] == (s.KIND_FIELD, "HGT_FT"), m
    assert m.height_unit == "ft" and m.range_unit == "m", m
    assert dlg.preview.rowCount() == sid.PREVIEW_ROWS, dlg.preview.rowCount()
    first = [dlg.preview.item(0, c).text() for c in range(dlg.preview.columnCount())]
    assert first[1].startswith("46.951") and first[2].startswith("7.438"), first
    assert first[5] == "30.5" and first[6] == "AMSL" and first[11] == "15", first
    assert "not in the assets folder" in first[-1], first
    # A fixed value for the height reference.
    combo = dlg.combos["height_ref"]
    combo.setCurrentIndex(combo.findData(sid._encode(s.KIND_FIXED)))
    dlg.fixed["height_ref"].setText("agl")
    dlg.fixed["height_ref"].editingFinished.emit()
    assert dlg.preview.item(0, 6).text() == "AGL"
    with mock.patch.object(QMessageBox, "question",
                           return_value=QMessageBox.StandardButton.Yes):
        dlg._on_accept()
    res = dlg.load_result
    assert res is not None and len(res.records) == 15, res
    assert sum(1 for r in res.records if r.asset == "Radio A") == 7
    assert len(res.warnings) == 8
    assert dlg.replace()
    # The mapping is remembered for this source.
    stored = s.SiteMapping.from_json(QgsSettings().value(key, ""))
    assert stored.targets["height_ref"] == (s.KIND_FIXED, "agl"), stored
    dlg2 = sid.LoadSitesDialog(iface, ["Radio A"])
    dlg2.combo_layer.setLayer(layer)
    APP.processEvents()
    assert dlg2.mapping().targets["height_ref"] == (s.KIND_FIXED, "agl")
    # A polygon layer: Load disabled until "Use centroid" is ticked.
    pp = ogr_layer(os.path.join(OUT, "dlgpoly.gpkg"), 4326, ogr.wkbPolygon,
                   [("POLYGON ((8 47,10 47,10 49,8 49,8 47))", {"name": "P"})])
    poly = QgsVectorLayer(pp, "poly", "ogr")
    QgsProject.instance().addMapLayer(poly)
    dlg2.combo_layer.setLayer(poly)
    APP.processEvents()
    ok = dlg2.buttons.button(dlg2.buttons.StandardButton.Ok)
    assert not ok.isEnabled() and "centroid" in dlg2.lbl_source.text()
    dlg2.chk_centroid.setChecked(True)
    assert ok.isEnabled() and dlg2.preview.item(0, 1).text().startswith("48.0")
    QgsSettings().remove(key)


@check("save_dialog_and_add_to_project")
def _():
    from waveshed.gui import site_io_dialog as sid
    p = s.write_sites(os.path.join(OUT, "added.gpkg"), RECS)
    assert sid.add_saved_layer(p) is None
    layers = QgsProject.instance().mapLayersByName("added")
    assert layers and layers[0].featureCount() == 2
    p = s.write_sites(os.path.join(OUT, "added.csv"), RECS)
    assert sid.add_saved_layer(p) is None
    dlg = sid.SaveSitesDialog(None, located=2, unlocated=1)
    dlg.combo_format.setCurrentIndex(dlg.combo_format.findData("csv"))
    assert dlg.path().endswith(".csv")


QgsProject.instance().clear()
APP.exitQgis()
print("DONE", "FAILED=" + ",".join(FAILED))
sys.exit(1 if FAILED else 0)
