"""Iso-altitude output as Lines or Filled bands.

`raster_tools.generate_contours(polygons=True)` fills the steps between the
levels (GDAL ``POLYGONIZE``); the real-GDAL tests pin what the product
promises: every band is one interval step inside the legend's levels, bands
never cover no-data, they tile the valid pixels exactly, a cancelled run
leaves no file, and the lines path is unchanged. The pure parts (level
bracket, legend classes, dialog settings, worker wiring) run without GDAL.
"""

import conftest  # noqa: F401 — installs QGIS/PyQt stubs into sys.modules

import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

_stub_gui = sys.modules["qgis.gui"]
_stub_qtgui = sys.modules["qgis.PyQt.QtGui"]
for _name in ("QgsColorButton", "QgsDockWidget"):
    if not hasattr(_stub_gui, _name):
        setattr(_stub_gui, _name,
                type(_name, (), {"__init__": lambda self, *a, **kw: None}))
if not hasattr(_stub_qtgui, "QPixmap"):
    _stub_qtgui.QPixmap = type("QPixmap", (), {
        "__init__": lambda self, *a, **kw: None,
        "fill": lambda self, *a: None,
    })

from _real_gdal import GDAL, HAVE_GDAL, OSR, real_gdal  # noqa: E402

from waveshed.core import min_alt as ma  # noqa: E402
from waveshed.core import raster_tools as rt  # noqa: E402
from waveshed.core import result_loader as rl  # noqa: E402
from waveshed.gui import altitude_explorer as ae  # noqa: E402

try:
    import numpy as np
    _HAVE_NUMPY = True
except ImportError:  # pragma: no cover
    _HAVE_NUMPY = False

SENTINEL = 65535
#: 40 × 10 pixels, raw = 10 + 10·column (5 … 175 m), columns 35+ and a
#: 5 × 3 block top-left are the sentinel: 335 valid pixels of 1 m².
W, H = 40, 10
VALID_PIXELS = W * H - 5 * 10 - 5 * 3


def _ramp_tif(path, top_raw=None):
    with real_gdal():  # WriteArray imports osgeo.gdal_array at call time
        return _write_ramp(path, top_raw)


def _write_ramp(path, top_raw):
    arr = np.zeros((H, W), dtype=np.uint16)
    for x in range(W):
        arr[:, x] = 10 + 10 * x
    if top_raw is not None:
        arr = np.minimum(arr, top_raw).astype(np.uint16)
    arr[:, 35:] = SENTINEL
    arr[0:3, 0:5] = SENTINEL
    ds = GDAL.GetDriverByName("GTiff").Create(path, W, H, 1, GDAL.GDT_UInt16)
    ds.SetGeoTransform((0.0, 1.0, 0.0, float(H), 0.0, -1.0))
    srs = OSR.SpatialReference()
    srs.ImportFromEPSG(3857)
    ds.SetProjection(srs.ExportToWkt())
    band = ds.GetRasterBand(1)
    band.WriteArray(arr)
    band.SetNoDataValue(SENTINEL)
    ds = None
    return path


def _features(gpkg, layer_name):
    from osgeo import ogr
    ds = ogr.Open(gpkg)
    layer = ds.GetLayerByName(layer_name)
    rows = []
    for f in layer:
        g = f.GetGeometryRef()
        rows.append({
            "fields": {layer.GetLayerDefn().GetFieldDefn(i).GetName(): f.GetField(i)
                       for i in range(f.GetFieldCount())},
            "geom": g.GetGeometryName(),
            "area": g.GetArea(),
            "env": g.GetEnvelope(),
        })
    geom_type = ogr.GeometryTypeToName(layer.GetGeomType())
    names = [ds.GetLayer(i).GetName() for i in range(ds.GetLayerCount())]
    ds = None
    return rows, geom_type, names


class _TmpDir(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="waveshed_bands_")
        self.addCleanup(shutil.rmtree, self.tmp, True)


# ---------------------------------------------------------------------------
# Real GDAL
# ---------------------------------------------------------------------------

@unittest.skipUnless(HAVE_GDAL and _HAVE_NUMPY, "needs the real GDAL + numpy")
class RealGdalBands(_TmpDir):

    def _bands(self, top_raw=None, interval_m=25.0, **kw):
        src = _ramp_tif(os.path.join(self.tmp, "ma.tif"), top_raw)
        out = os.path.join(self.tmp, "bands.gpkg")
        with real_gdal():
            result = rt.generate_contours(src, out, interval_m, polygons=True,
                                          **kw)
            rows, geom_type, names = _features(out, rt.BANDS_LAYER)
        return result, rows, geom_type, names

    def test_polygons_are_written_to_the_bands_layer(self):
        result, rows, geom_type, names = self._bands()
        self.assertTrue(result.polygons)
        self.assertEqual(result.layer_name, "bands")
        self.assertEqual(names, ["bands"])
        self.assertEqual(geom_type, "Multi Polygon")
        self.assertEqual(result.feature_count, len(rows))
        self.assertGreater(len(rows), 0)
        for row in rows:
            self.assertEqual(row["geom"], "MULTIPOLYGON")

    def test_band_fields_are_one_step_in_metres(self):
        result, rows, _, _ = self._bands()
        # Data 5 … 175 m (raw 10 … 350): bracket 0 m … 200 m (175 is ON the
        # grid, so the last level is the next one up).
        self.assertEqual(result.levels_m,
                         [float(m) for m in range(0, 201, 25)])
        seen = set()
        for row in rows:
            f = row["fields"]
            with self.subTest(band=f):
                self.assertAlmostEqual(f["alt_max_m"] - f["alt_min_m"], 25.0)
                self.assertAlmostEqual(f["alt_min_m"],
                                       f["elev_min_raw"] * ma.MIN_ALT_STEP_M)
                self.assertAlmostEqual(f["alt_max_m"],
                                       f["elev_max_raw"] * ma.MIN_ALT_STEP_M)
                self.assertIn(f["alt_min_m"], result.levels_m[:-1])
                seen.add(f["alt_min_m"])
        # One feature per step, every step present.
        self.assertEqual(sorted(seen), result.levels_m[:-1])
        self.assertEqual(len(rows), len(result.levels_m) - 1)

    def test_bands_tile_the_valid_pixels_and_skip_no_data(self):
        _, rows, _, _ = self._bands()
        self.assertAlmostEqual(sum(r["area"] for r in rows), VALID_PIXELS,
                               places=4)
        for row in rows:
            # Nothing reaches the no-data strip (x >= 35).
            self.assertLessEqual(row["env"][1], 35.0 + 1e-9)
        # The lowest band (0–25 m) runs from x = 0 to the 25 m line at
        # x = 4.5 (raw 50 at column 4's centre) over 10 rows, less the 5 × 3
        # hole's 4.5 × 3 inside it: 45 − 13.5 = 31.5 (GDAL 3.6.2: 31.4999993).
        lowest = min(rows, key=lambda r: r["fields"]["alt_min_m"])
        self.assertAlmostEqual(lowest["area"], 31.5, places=4)

    def test_no_band_outside_the_levels(self):
        result, rows, _, _ = self._bands(top_raw=340)  # max 170 m, off-grid
        lo, hi = result.levels_m[0], result.levels_m[-1]
        self.assertEqual((lo, hi), (0.0, 175.0))
        for row in rows:
            f = row["fields"]
            self.assertGreaterEqual(f["alt_min_m"], lo)
            self.assertLessEqual(f["alt_max_m"], hi)
            self.assertLess(f["elev_max_raw"], 4294967295.0)

    def test_open_bands_gdal_adds_are_dropped(self):
        # Without the bracket GDAL emits an open band below the first level
        # and one above the last (max = 4294967295 on GDAL 3.6). The guard
        # must keep every written band inside the levels it was given.
        interior = rt._contour_levels

        def _no_bracket(band, interval_m, base_m, bracket=False):
            return interior(band, interval_m, base_m, bracket=False)

        with mock.patch.object(rt, "_contour_levels", _no_bracket):
            result, rows, _, _ = self._bands()
        self.assertEqual(result.levels_m[0], 25.0)
        for row in rows:
            f = row["fields"]
            self.assertGreaterEqual(f["alt_min_m"], result.levels_m[0])
            self.assertLessEqual(f["alt_max_m"], result.levels_m[-1])
        self.assertEqual(result.feature_count, len(rows))

    def test_cancel_removes_the_file(self):
        src = _ramp_tif(os.path.join(self.tmp, "ma.tif"))
        out = os.path.join(self.tmp, "bands.gpkg")
        with real_gdal():
            with self.assertRaises(rt.ContourCanceled):
                rt.generate_contours(src, out, 25.0, polygons=True,
                                     should_cancel=lambda: True)
        self.assertFalse(os.path.exists(out))

    def test_too_many_levels_is_refused_like_lines(self):
        src = _ramp_tif(os.path.join(self.tmp, "ma.tif"))
        out = os.path.join(self.tmp, "bands.gpkg")
        with real_gdal(), \
                mock.patch.object(rt, "MAX_CONTOUR_LEVELS", 3):
            with self.assertRaises(ValueError):
                rt.generate_contours(src, out, 25.0, polygons=True)
        self.assertFalse(os.path.exists(out))

    def test_loader_detects_the_kind_from_the_file(self):
        result, _, _, _ = self._bands()
        lines = os.path.join(self.tmp, "lines.gpkg")
        with real_gdal():
            rt.generate_contours(os.path.join(self.tmp, "ma.tif"), lines, 25.0)
            self.assertEqual(rl._contour_gpkg_layer(result.path), "bands")
            self.assertEqual(rl._contour_gpkg_layer(lines), "contours")


@unittest.skipUnless(HAVE_GDAL and _HAVE_NUMPY, "needs the real GDAL + numpy")
class RealGdalLinesUnchanged(_TmpDir):

    def test_lines_path_is_unchanged(self):
        src = _ramp_tif(os.path.join(self.tmp, "ma.tif"))
        out = os.path.join(self.tmp, "contours.gpkg")
        with real_gdal():
            result = rt.generate_contours(src, out, 25.0)
            rows, geom_type, names = _features(out, rt.CONTOURS_LAYER)
        self.assertFalse(result.polygons)
        self.assertEqual(names, ["contours"])
        self.assertEqual(geom_type, "3D Line String")
        # Interior levels only, as before: 25 … 150 m for data 5 … 175 m.
        self.assertEqual(result.levels_m, [25.0, 50.0, 75.0, 100.0, 125.0, 150.0])
        self.assertEqual(sorted(r["fields"]["alt_m"] for r in rows),
                         result.levels_m)
        for row in rows:
            f = row["fields"]
            self.assertEqual(set(f), {"id", "elev_raw", "alt_m"})
            self.assertAlmostEqual(f["alt_m"], f["elev_raw"] * ma.MIN_ALT_STEP_M)

    def test_lines_cancel_still_removes_the_file(self):
        src = _ramp_tif(os.path.join(self.tmp, "ma.tif"))
        out = os.path.join(self.tmp, "contours.gpkg")
        with real_gdal():
            with self.assertRaises(rt.ContourCanceled):
                rt.generate_contours(src, out, 25.0, should_cancel=lambda: True)
        self.assertFalse(os.path.exists(out))


# ---------------------------------------------------------------------------
# Pure parts
# ---------------------------------------------------------------------------

class _FakeBand:
    def __init__(self, lo_raw, hi_raw):
        self._range = (lo_raw, hi_raw)

    def ComputeRasterMinMax(self, approx_ok):  # noqa: N802 — GDAL spelling
        return self._range


class BracketedLevels(unittest.TestCase):

    def _levels(self, lo_m, hi_m, interval_m=25.0, base_m=0.0):
        band = _FakeBand(lo_m / ma.MIN_ALT_STEP_M, hi_m / ma.MIN_ALT_STEP_M)
        return rt._contour_levels(band, interval_m, base_m, bracket=True)

    def test_bracket_encloses_the_data(self):
        raw, m = self._levels(12.0, 290.0)
        self.assertEqual(m, [float(v) for v in range(0, 301, 25)])
        self.assertEqual(raw, [v / ma.MIN_ALT_STEP_M for v in m])

    def test_top_on_the_grid_gets_the_next_level(self):
        # A value exactly on the last level would fall into an open band.
        _, m = self._levels(0.0, 300.0)
        self.assertEqual(m[0], 0.0)
        self.assertEqual(m[-1], 325.0)

    def test_same_refusals_as_lines(self):
        self.assertEqual(self._levels(10.0, 20.0), ([], []))
        with self.assertRaises(ValueError):
            self._levels(0.0, 3000.0, interval_m=1.0)


class BandClasses(unittest.TestCase):

    @staticmethod
    def _class_of(classes, value):
        for i, (lower, upper, _label, _color) in enumerate(classes):
            if lower <= value <= upper:
                return i
        return None

    def test_every_band_lower_bound_is_classed_and_labelled_by_range(self):
        edges = [float(v) for v in range(0, 301, 25)]  # 12 bands -> 8 classes
        classes = rl._band_classes(edges)
        self.assertLessEqual(len(classes), rl._MAX_CONTOUR_CLASSES)
        assigned = [self._class_of(classes, lo) for lo in edges[:-1]]
        self.assertNotIn(None, assigned)
        self.assertEqual(assigned, sorted(assigned))
        self.assertEqual(len(set(assigned)), len(classes))
        for lo in edges[:-1]:
            label = classes[self._class_of(classes, lo)][2]
            a, b = (float(p) for p in label[:-2].split("–"))
            with self.subTest(lower=lo, label=label):
                self.assertTrue(label.endswith(" m"))
                self.assertLessEqual(a, lo)
                self.assertGreaterEqual(b, lo + 25.0)
        self.assertEqual(classes[0][2].split("–")[0], "0")
        self.assertEqual(classes[-1][2], classes[-1][2].split("–")[0] + "–300 m")

    def test_single_band(self):
        classes = rl._band_classes([0.0, 25.0])
        self.assertEqual(len(classes), 1)
        self.assertEqual(classes[0][2], "0–25 m")
        self.assertEqual(self._class_of(classes, 0.0), 0)

    def test_colours_follow_the_min_alt_ramp(self):
        edges = [float(v) for v in range(0, 201, 25)]
        classes = rl._band_classes(edges)
        top = edges[-1]
        mid = (edges[0] + edges[1]) / 2.0
        self.assertEqual(classes[0][3], ma.altitude_color(mid, top))
        self.assertGreater(classes[-1][3][0], classes[0][3][0])

    def test_line_classes_unchanged(self):
        levels = [25.0, 50.0, 75.0]
        classes = rl._contour_classes(levels)
        self.assertEqual([c[2] for c in classes], ["25 m", "50 m", "75 m"])
        self.assertEqual(classes[1][3], ma.altitude_color(50.0, 75.0))


class ContourDialogSettings(unittest.TestCase):

    def setUp(self):
        from qgis.core import QgsSettings
        self._store = QgsSettings._store
        saved = dict(self._store)
        self.addCleanup(lambda: (self._store.clear(), self._store.update(saved)))
        self._store.pop(ae.CONTOUR_INTERVAL_KEY, None)
        self._store.pop(ae.CONTOUR_OUTPUT_KEY, None)

    def test_defaults_are_the_old_dialogs(self):
        self.assertEqual(ae.saved_contour_options(), (25, False))

    def test_round_trip(self):
        ae.save_contour_options(50, True)
        self.assertEqual(self._store[ae.CONTOUR_OUTPUT_KEY], "bands")
        self.assertEqual(ae.saved_contour_options(), (50, True))
        ae.save_contour_options(10, False)
        self.assertEqual(ae.saved_contour_options(), (10, False))

    def test_garbage_falls_back(self):
        self._store[ae.CONTOUR_INTERVAL_KEY] = "abc"
        self._store[ae.CONTOUR_OUTPUT_KEY] = "zebra"
        self.assertEqual(ae.saved_contour_options(), (25, False))
        self._store[ae.CONTOUR_INTERVAL_KEY] = "0"
        self.assertEqual(ae.saved_contour_options()[0], 25)
        self._store[ae.CONTOUR_INTERVAL_KEY] = "75"  # QSettings hands strings
        self.assertEqual(ae.saved_contour_options()[0], 75)

    def test_ask_presets_and_remembers_on_ok_only(self):
        from qgis.PyQt.QtWidgets import QDialog
        ae.save_contour_options(40, True)
        made = []

        class _Dialog:
            def __init__(self, parent, reference, interval_m, polygons):
                made.append((reference, interval_m, polygons))
                self.answer = QDialog.DialogCode.Accepted

            def exec(self):
                return self.answer

            def choice(self):
                return 100, False

        with mock.patch.object(ae, "_ContourOptionsDialog", _Dialog):
            self.assertEqual(ae._ask_contour_options(None, ma.REF_AGL),
                             (100, False))
        self.assertEqual(made, [(ma.REF_AGL, 40, True)])
        self.assertEqual(ae.saved_contour_options(), (100, False))

        class _Cancel(_Dialog):
            def exec(self):
                return QDialog.DialogCode.Rejected

        with mock.patch.object(ae, "_ContourOptionsDialog", _Cancel):
            self.assertIsNone(ae._ask_contour_options(None, ma.REF_AGL))
        self.assertEqual(ae.saved_contour_options(), (100, False))


class ContourWorkerWiring(unittest.TestCase):

    def _run(self, polygons):
        calls = []

        def _fake(path, out, interval_m, **kw):
            calls.append((path, out, interval_m, kw.get("polygons")))
            return rt.ContourResult(out, [0.0, 25.0], 1, 1.0, False,
                                    kw.get("polygons", False))

        worker = ae._ContourWorker([("/x/a.tif", "A")], 25, "/out", "STAMP",
                                   None, polygons=polygons)
        with mock.patch.object(rt, "generate_contours", _fake):
            worker.run()
        return calls

    def test_bands_get_their_own_file_and_the_switch(self):
        calls = self._run(True)
        self.assertEqual(calls, [("/x/a.tif",
                                  os.path.join("/out", "bands_1_STAMP.gpkg"),
                                  25, True)])

    def test_lines_keep_their_file_name(self):
        calls = self._run(False)
        self.assertEqual(calls, [("/x/a.tif",
                                  os.path.join("/out", "contours_1_STAMP.gpkg"),
                                  25, False)])


if __name__ == "__main__":
    unittest.main()
