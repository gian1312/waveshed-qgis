"""A file is opened with GDAL / OGR only when it is what its name says
(security audit 2026-12-05, P-2).

GDAL picks the driver from a file's content. A virtual raster (VRT), an OGR
virtual source or a WMS / WFS description saved as ``dem.tif`` or
``buildings.gpkg`` made GDAL open whatever it names — a UNC path (NTLM
credentials on Windows), a URL — as soon as a terrain folder was scanned or
the file was picked. ``core/gdal_guard.py`` identifies the driver first
(nothing the file names is opened for that) and refuses the disguise.

A genuine raster can send GDAL elsewhere too, through what GDAL opens along
with it once overviews are consulted (every Warp / Translate): a ``.ovr`` or
``.msk`` companion that is a description in disguise, or an ``OVERVIEW_FILE``
entry (in the ``.aux.xml`` next to it or in its own metadata tag) naming
another place. ``gdal_guard.require`` refuses those before the path reaches
Warp / Translate; real overviews and masks pass.

Measured here with the real GDAL against a local web server: the unguarded
open + read contacts it, every guarded entry point of the plugin does not.
QGIS is stubbed by conftest.py.
"""

import conftest  # noqa: F401 — installs QGIS/PyQt stubs into sys.modules

import ast
import contextlib
import http.server
import os
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from _real_gdal import GDAL, HAVE_GDAL, real_gdal, write_tif

import waveshed.core.buildings_source as bs
import waveshed.core.gdal_guard as gg
import waveshed.core.raster_tools as rt
import waveshed.core.site_io as site_io
import waveshed.core.terrain_adapter as ta
import waveshed.core.terrain_index as ti
import waveshed.gui.map_converter_tab as mct

_PLUGIN = Path(__file__).resolve().parent.parent / "waveshed"
BOUNDS = {"west": 7.0, "east": 7.1, "south": 46.0, "north": 46.1}

VRT = ('<VRTDataset rasterXSize="4" rasterYSize="4">'
       '<VRTRasterBand dataType="Int16" band="1"><SimpleSource>'
       '<SourceFilename relativeToVRT="0">{source}</SourceFilename>'
       '<SourceBand>1</SourceBand></SimpleSource></VRTRasterBand>'
       '</VRTDataset>')
#: A VRT GDAL accepts as the external mask of a 20 x 20 raster (the size
#: write_tif makes): same size, and the flags entry a real .msk carries.
MASK_VRT = ('<VRTDataset rasterXSize="20" rasterYSize="20"><Metadata>'
            '<MDI key="INTERNAL_MASK_FLAGS_1">2</MDI></Metadata>'
            '<VRTRasterBand dataType="Byte" band="1"><SimpleSource>'
            '<SourceFilename relativeToVRT="0">{source}</SourceFilename>'
            '<SourceBand>1</SourceBand><SourceProperties RasterXSize="20" '
            'RasterYSize="20" DataType="Byte" BlockXSize="20" BlockYSize="1"/>'
            '</SimpleSource></VRTRasterBand></VRTDataset>')
OGR_VRT = ('<OGRVRTDataSource><OGRVRTLayer name="x">'
           '<SrcDataSource>{source}</SrcDataSource>'
           '</OGRVRTLayer></OGRVRTDataSource>')
WMS = ('<GDAL_WMS><Service name="TMS"><ServerUrl>{source}/${{z}}/${{x}}/${{y}}.png'
       '</ServerUrl></Service><DataWindow><UpperLeftX>-180</UpperLeftX>'
       '<UpperLeftY>90</UpperLeftY><LowerRightX>180</LowerRightX>'
       '<LowerRightY>-90</LowerRightY><TileLevel>3</TileLevel>'
       '<TileCountX>2</TileCountX><TileCountY>1</TileCountY></DataWindow>'
       '<Projection>EPSG:4326</Projection></GDAL_WMS>')
WFS = '<OGRWFSDataSource><URL>{source}/wfs</URL></OGRWFSDataSource>'
GEOJSON = ('{"type":"FeatureCollection","features":[{"type":"Feature",'
           '"properties":{"height":3},"geometry":{"type":"Point",'
           '"coordinates":[7.05,46.05]}}]}')


class _Seen(http.server.BaseHTTPRequestHandler):
    """Records every request and answers 404."""
    requests = []

    def _note(self):
        type(self).requests.append((self.command, self.path))
        self.send_response(404)
        self.end_headers()

    do_GET = do_HEAD = _note

    def log_message(self, *args):
        pass


@unittest.skipUnless(HAVE_GDAL, "needs the real GDAL")
class _Case(unittest.TestCase):

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="guard-")
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        _Seen.requests = []
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Seen)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.host = f"http://127.0.0.1:{self.server.server_address[1]}"
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(real_gdal())
        GDAL.PushErrorHandler("CPLQuietErrorHandler")
        self.addCleanup(GDAL.PopErrorHandler)

    def requests(self):
        return list(_Seen.requests)

    def path(self, name):
        return os.path.join(self.dir, name)

    def write(self, name, text):
        with open(self.path(name), "w", encoding="utf-8") as fh:
            fh.write(text)
        return self.path(name)

    def tif(self, name="real.tif"):
        return write_tif(self.path(name), BOUNDS)

    def hidden_raster(self, name="dem.tif"):
        """A VRT naming a file on our web server, saved under a raster name."""
        return self.write(name, VRT.format(
            source=f"/vsicurl/{self.host}/beacon.tif"))

    def hidden_vector(self, name="buildings.gpkg"):
        return self.write(name, OGR_VRT.format(
            source=f"/vsicurl/{self.host}/beacon.geojson"))

    # -- a genuine raster with a companion that leads elsewhere ----------

    def elsewhere(self, name="far.ovr"):
        return f"/vsicurl/{self.host}/{name}"

    def with_sidecar(self, tif, value):
        """*tif* with a ``.aux.xml`` that names its overview file."""
        with open(tif + ".aux.xml", "w", encoding="utf-8") as fh:
            fh.write('<PAMDataset><Metadata domain="OVERVIEWS">'
                     f'<MDI key="OVERVIEW_FILE">{value}</MDI>'
                     '</Metadata></PAMDataset>')
        return tif

    def with_tag(self, tif, value):
        """*tif* with the same entry in its own metadata tag (no sidecar)."""
        ds = GDAL.Open(tif, GDAL.GA_Update)
        ds.SetMetadataItem("OVERVIEW_FILE", value, "OVERVIEWS")
        ds.FlushCache()
        ds = None
        if os.path.exists(tif + ".aux.xml"):
            os.remove(tif + ".aux.xml")
        return tif

    def with_companion(self, tif, suffix):
        """*tif* with a VRT saved as its ``.ovr`` / ``.msk`` companion."""
        base = os.path.basename(tif)
        self.write(base + suffix, (MASK_VRT if suffix == ".msk" else VRT).format(
            source=self.elsewhere(f"{base}{suffix}.tif")))
        return tif

    def hostile_rasters(self):
        """One genuine GeoTIFF per companion route, each naming an address
        of its own (GDAL remembers an address that answered 404)."""
        return [
            self.with_companion(self.tif("route0.tif"), ".ovr"),
            self.with_companion(self.tif("route1.tif"), ".msk"),
            self.with_sidecar(self.tif("route2.tif"), self.elsewhere("far2.ovr")),
            self.with_tag(self.tif("route3.tif"), self.elsewhere("far3.ovr")),
        ]


class WhatIsADisguise(_Case):

    def test_real_files_pass_whatever_they_are_called(self):
        real = self.tif()
        for name in ("real.tif", "srtm.dem", "copy.img", "odd.xyz"):
            if name != "real.tif":
                shutil.copy(real, self.path(name))
            self.assertIsNone(gg.disguise(self.path(name)), name)
        grid = self.write("grid.asc", "ncols 2\nnrows 2\nxllcorner 7\n"
                          "yllcorner 46\ncellsize 0.01\nNODATA_value -9999\n"
                          "1 2\n3 4\n")
        self.assertIsNone(gg.disguise(grid))
        self.assertIsNone(gg.disguise(self.write("b.geojson", GEOJSON),
                                      vector=True))

    def test_a_description_under_a_data_name_is_one(self):
        cases = [
            (self.hidden_raster("dem.tif"), False, '"Virtual Raster" (VRT)'),
            (self.hidden_raster("dem.img"), False, '"Virtual Raster" (VRT)'),
            (self.hidden_raster("dem.nc"), False, '"Virtual Raster" (VRT)'),
            (self.write("tiles.tif", WMS.format(source=self.host)), False,
             "(WMS)"),
            (self.hidden_vector("b.gpkg"), True, "(OGR_VRT)"),
            (self.hidden_vector("b.geojson"), True, "(OGR_VRT)"),
            (self.hidden_vector("b.shp"), True, "(OGR_VRT)"),
            (self.write("b.fgb", WFS.format(source=self.host)), True, "(WFS)"),
        ]
        for path, vector, marker in cases:
            reason = gg.disguise(path, vector=vector)
            self.assertIsNotNone(reason, path)
            self.assertIn(marker, reason)
            self.assertIn("describes data kept elsewhere", reason)
            with self.assertRaises(gg.DisguisedFile) as raised:
                gg.require(path, vector=vector)
            self.assertIsInstance(raised.exception, RuntimeError)
            self.assertIn(path, str(raised.exception))
            self.assertIn("was not opened", str(raised.exception))
        self.assertEqual(self.requests(), [], "identifying contacted the host")

    def test_a_description_under_its_own_name_is_the_users_choice(self):
        self.tif()
        honest = self.write("mosaic.vrt", VRT.format(source=self.path("real.tif")))
        self.assertIsNone(gg.disguise(honest))
        gg.require(honest)
        honest_v = self.write("sources.vrt", OGR_VRT.format(
            source=self.write("b.geojson", GEOJSON)))
        self.assertIsNone(gg.disguise(honest_v, vector=True))

    def test_what_gdal_does_not_know_is_left_to_the_open_that_follows(self):
        for path in (self.write("junk.tif", "not a raster at all"),
                     self.path("missing.tif"), "", "   ", None, 5):
            self.assertIsNone(gg.disguise(path), repr(path))
            self.assertIsNone(gg.disguise(path, vector=True), repr(path))

    def test_never_raises_without_a_usable_gdal(self):
        hidden = self.hidden_raster()
        with mock.patch.object(gg, "gdal", object()):      # the test stub
            self.assertIsNone(gg.disguise(hidden))
            gg.require(hidden)
        broken = mock.Mock()
        broken.IdentifyDriverEx.side_effect = RuntimeError("boom")
        with mock.patch.object(gg, "gdal", broken):
            self.assertIsNone(gg.disguise(hidden))


class NothingTheFileNamesIsContacted(_Case):

    def test_the_hazard_is_real_an_unguarded_read_contacts_the_host(self):
        ds = GDAL.Open(self.hidden_raster())
        with contextlib.suppress(Exception):
            ds.GetRasterBand(1).ReadAsArray()
        if not self.requests():
            self.skipTest("this GDAL build has no /vsicurl/")
        self.assertIn("/beacon.tif", {p for _m, p in self.requests()})

    def test_folder_probe(self):
        hidden = self.hidden_raster()
        entry = ti.probe_file(hidden)
        self.assertFalse(entry["readable"])
        self.assertIn('"Virtual Raster" (VRT)', entry["reason"])
        self.assertTrue(entry["reason"].endswith("not opened"))
        self.assertEqual(ti._first_band(hidden), (None, None))
        self.assertEqual(self.requests(), [])

    def test_terrain_source_info_and_window_copy(self):
        hidden = self.hidden_raster()
        dest = self.path("out.tif")
        with self.assertRaises(gg.DisguisedFile):
            ta.source_file_info(hidden)
        for kwargs in ({}, {"unscale": True}, {"rotated": True}):
            with self.assertRaises(gg.DisguisedFile):
                ta.materialize_for_converter(hidden, dest, **kwargs)
        self.assertFalse(os.path.exists(dest))
        self.assertEqual(self.requests(), [])

    def test_raster_tools(self):
        hidden = self.hidden_raster()
        with self.assertRaises(gg.DisguisedFile):
            rt._open(hidden)
        self.assertIsNone(rt.amsl_terrain_of(hidden))
        self.assertEqual(self.requests(), [])

    def test_the_vector_hazard_is_real_too(self):
        from osgeo import ogr
        ds = ogr.Open(self.hidden_vector())
        with contextlib.suppress(Exception):
            ds.GetLayer(0).GetFeatureCount()
        if not self.requests():
            self.skipTest("this GDAL build has no /vsicurl/")
        self.assertIn("/beacon.geojson", {p for _m, p in self.requests()})

    def test_buildings_file(self):
        hidden = self.hidden_vector()
        logs = []
        self.assertEqual(bs._open_layer(hidden), (None, None))
        with mock.patch.object(bs, "_log", logs.append):
            self.assertIsNone(bs._convert_to_fgb(hidden, self.dir))
        self.assertEqual(len(logs), 1)
        self.assertIn("This file was not opened", logs[0])
        self.assertIn("(OGR_VRT)", logs[0])
        self.assertEqual([n for n in os.listdir(self.dir) if n.endswith(".fgb")],
                         [])
        with mock.patch.object(mct, "QgsVectorLayer") as layer:
            self.assertIsNone(
                mct.MapConverterTab._detect_vector_crs(None, hidden))
        layer.assert_not_called()
        self.assertEqual(self.requests(), [])

    def test_site_import(self):
        hidden = self.hidden_vector("sites.gpkg")
        import qgis.core
        with mock.patch.object(qgis.core, "QgsVectorLayer",
                               create=True) as layer:
            got, error, info = site_io.open_source_layer(hidden)
        layer.assert_not_called()
        self.assertIsNone(got)
        self.assertIsNone(info)
        self.assertTrue(error.startswith("sites.gpkg was not opened: GDAL reads "
                                         'it as "VRT - Virtual Datasource"'))
        self.assertEqual(self.requests(), [])


class CompanionsThatLeadElsewhere(_Case):
    """``hidden_reference`` / ``require``: the raster is what its name says,
    what GDAL opens along with it is not."""

    def _refused(self, tif, *words):
        reason = gg.hidden_reference(tif)
        self.assertIsNotNone(reason, tif)
        for word in words:
            self.assertIn(word, reason)
        self.assertIsNone(gg.disguise(tif), "the raster itself is genuine")
        with self.assertRaises(gg.DisguisedFile) as raised:
            gg.require(tif)
        text = str(raised.exception)
        self.assertIn(f"This file was not opened:\n{tif}\n\n{reason}. ", text)
        self.assertIn("delete that companion file or entry", text)
        return reason

    def test_the_hazard_is_real_a_warp_follows_each_of_them(self):
        for tif in self.hostile_rasters():   # .ovr, .msk, sidecar, own tag
            before = len(self.requests())
            with contextlib.suppress(Exception):
                GDAL.Warp("", tif, format="MEM", width=4, height=4)
            if not self.requests():
                self.skipTest("this GDAL build has no /vsicurl/")
            self.assertGreater(len(self.requests()), before, tif)

    def test_a_description_as_the_overview_or_mask_file(self):
        for suffix in (".ovr", ".msk"):
            tif = self.with_companion(self.tif(f"a{suffix[1:]}.tif"), suffix)
            self._refused(tif, f'The file "{os.path.basename(tif)}{suffix}" next to it',
                          '"Virtual Raster" (VRT)')
        if os.path.normcase("A") != "a":       # the file system tells them apart
            upper = self.tif("upper.tif")
            self.write("upper.tif.OVR", VRT.format(source=self.elsewhere()))
            self._refused(upper, '"upper.tif.OVR"')
        self.assertEqual(self.requests(), [])

    def test_overviews_declared_in_another_place(self):
        outside = os.path.join(os.path.dirname(self.dir), "x.ovr")
        values = (self.elsewhere(), "//127.0.0.1/share/x.ovr",
                  "\\\\127.0.0.1\\share\\x.ovr", outside, "x.ovr",
                  ":::BASE:::../x.ovr", ":::base:::sub/x.ovr")
        for i, value in enumerate(values):
            for how in (self.with_sidecar, self.with_tag):
                tif = how(self.tif(f"d{i}{how.__name__}.tif"), value)
                reason = self._refused(tif, "declared to be kept in another place")
                self.assertNotIn("127.0.0.1", reason, "the entry is not repeated")
        self.assertEqual(self.requests(), [])

    def test_a_declared_file_in_the_folder_must_be_a_raster_too(self):
        self.write("near.ovr", VRT.format(source=self.elsewhere()))
        for i, value in enumerate((":::BASE:::near.ovr", self.path("near.ovr"))):
            tif = self.with_sidecar(self.tif(f"near{i}.tif"), value)
            self._refused(tif, 'The file "near.ovr" next to it',
                          '"Virtual Raster" (VRT)')
        self.assertEqual(self.requests(), [])

    def test_a_real_overview_file_that_points_on_is_followed(self):
        tif = self.tif("chain.tif")
        ds = GDAL.Open(tif, GDAL.GA_ReadOnly)
        ds.BuildOverviews("AVERAGE", [2])
        ds = None
        self.assertTrue(os.path.isfile(tif + ".ovr"))
        self.assertIsNone(gg.hidden_reference(tif))
        self.with_tag(tif + ".ovr", self.elsewhere())
        self._refused(tif, "declared to be kept in another place")
        self.assertEqual(self.requests(), [])

    def test_a_chain_without_end_is_refused_not_walked(self):
        names = [f"ring{i}.tif" for i in range(3)]
        for i, name in enumerate(names):
            self.with_tag(self.tif(name),
                          ":::BASE:::" + names[(i + 1) % len(names)])
        with mock.patch.object(gg, "_declared_overview_file",
                               wraps=gg._declared_overview_file) as looked:
            self._refused(self.path(names[0]), "refer to one another without end")
        self.assertLessEqual(looked.call_count, 2 * (gg._MAX_CHAIN + 1))

    def test_real_overviews_a_real_mask_and_statistics_pass(self):
        tif = self.tif("full.tif")
        ds = GDAL.Open(tif, GDAL.GA_ReadOnly)
        ds.BuildOverviews("AVERAGE", [2, 4])
        ds.GetRasterBand(1).ComputeStatistics(False)       # writes .aux.xml
        ds = None
        GDAL.SetConfigOption("GDAL_TIFF_INTERNAL_MASK", "NO")
        self.addCleanup(GDAL.SetConfigOption, "GDAL_TIFF_INTERNAL_MASK", None)
        ds = GDAL.Open(tif, GDAL.GA_Update)
        ds.CreateMaskBand(GDAL.GMF_PER_DATASET)
        ds = None
        for companion in (".ovr", ".msk", ".aux.xml"):
            self.assertTrue(os.path.isfile(tif + companion), companion)
        self.assertIsNone(gg.hidden_reference(tif))
        gg.require(tif)
        dest = self.path("full-copy.tif")
        self.assertEqual(ta.materialize_for_converter(tif, dest), dest)
        self.assertTrue(os.path.isfile(dest))
        # Overviews GDAL itself declared relative to the raster.
        os.rename(tif + ".ovr", self.path("kept.ovr"))
        for spelling in (":::BASE:::kept.ovr", ":::base:::kept.ovr"):
            self.with_sidecar(tif, spelling)
            self.assertIsNone(gg.hidden_reference(tif), spelling)
            ds = GDAL.Open(tif)
            self.assertEqual(ds.GetRasterBand(1).GetOverviewCount(), 2, spelling)
            ds = None

    def test_the_folder_the_user_gave_gdal_for_such_files_is_theirs(self):
        proxy = tempfile.mkdtemp(prefix="guard-proxy-")
        self.addCleanup(shutil.rmtree, proxy, ignore_errors=True)
        tif = self.with_sidecar(self.tif("proxied.tif"),
                                os.path.join(proxy, "proxied.ovr"))
        self.assertIsNotNone(gg.hidden_reference(tif))
        GDAL.SetConfigOption("GDAL_PAM_PROXY_DIR", proxy)
        self.addCleanup(GDAL.SetConfigOption, "GDAL_PAM_PROXY_DIR", None)
        self.assertIsNone(gg.hidden_reference(tif))

    def test_only_rasters_and_never_raises(self):
        for path in (self.path("missing.tif"), "", None, 7,
                     self.write("junk.tif", "not a raster")):
            self.assertIsNone(gg.hidden_reference(path), repr(path))
        vector = self.write("b.geojson", GEOJSON)
        self.write("b.geojson.ovr", VRT.format(source=self.elsewhere()))
        with mock.patch.object(gg, "_reference") as looked:
            gg.require(vector, vector=True)
        looked.assert_not_called()
        with mock.patch.object(gg, "_reference", side_effect=RuntimeError("boom")):
            self.assertIsNone(gg.hidden_reference(self.tif()))
            gg.require(self.path("real.tif"))

    def test_a_disguise_is_never_opened_to_look_for_companions(self):
        hidden = self.hidden_raster()
        with mock.patch.object(gg, "_reference") as looked:
            self.assertIsNone(gg.hidden_reference(hidden))
            with self.assertRaises(gg.DisguisedFile) as raised:
                gg.require(hidden)
        looked.assert_not_called()
        self.assertIn("give it its real extension", str(raised.exception))

    def test_no_entry_point_follows_them(self):
        for tif in self.hostile_rasters():
            dest = tif + ".out.tif"
            for call in (lambda: ta.source_file_info(tif),
                         lambda: ta.materialize_for_converter(tif, dest),
                         lambda: ta.materialize_for_converter(tif, dest, unscale=True),
                         lambda: ta.materialize_for_converter(tif, dest, rotated=True),
                         lambda: rt._open(tif)):
                with self.assertRaises(gg.DisguisedFile):
                    call()
            self.assertFalse(os.path.exists(dest))
            # The folder scan reads such a raster as before (it consults no
            # overviews: nothing is followed) and the Rust converter, which
            # gets a plain GeoTIFF directly, never reads companions.
            with mock.patch.object(ti, "probe_geotiff_fast", return_value=None):
                self.assertTrue(ti.probe_file(tif)["readable"])
            self.assertIsNotNone(ti.scan_voids(tif))
        self.assertEqual(self.requests(), [])


class HonestFilesAreReadAsBefore(_Case):

    def _slow(self, path):
        """probe_file through GDAL (the converter's own fast reader off)."""
        with mock.patch.object(ti, "probe_geotiff_fast", return_value=None):
            return ti.probe_file(path)

    def test_a_geotiff_under_any_raster_name(self):
        real = self.tif()
        shutil.copy(real, self.path("srtm.dem"))
        for name in ("real.tif", "srtm.dem"):
            entry = self._slow(self.path(name))
            self.assertTrue(entry["readable"], entry)
            self.assertEqual(entry["driver"], "GTiff")

    def test_a_vrt_the_user_added_by_its_own_name(self):
        self.tif()
        honest = self.write("mosaic.vrt", GDAL.BuildVRT(
            "", [self.path("real.tif")]).GetMetadata("xml:VRT")[0])
        entry = self._slow(honest)
        self.assertTrue(entry["readable"], entry)
        self.assertEqual(entry["driver"], "VRT")
        self.assertEqual(self.requests(), [])

    def test_window_copy_of_a_real_file(self):
        real = self.tif()
        dest = self.path("copy.tif")
        self.assertEqual(ta.materialize_for_converter(real, dest), dest)
        self.assertTrue(os.path.isfile(dest))


class EveryOpenOfAUsersFileIsGuarded(unittest.TestCase):
    """A new GDAL / OGR open of a path must go through the guard, or be
    listed here with the reason it needs none."""

    CALLS = {("gdal", "Open"), ("gdal", "OpenEx"), ("ogr", "Open"),
             ("gdal", "VectorTranslate"), ("gdal", "Warp"),
             ("gdal", "Translate"), ("gdal", "Info"), ("gdal", "BuildVRT")}

    #: (file, function): why no guard.
    NOT_A_USERS_FILE = {
        ("core/gdal_guard.py", "_declared_overview_file"):
            "the guard itself: a file it has identified as a plain raster "
            "or disguise() has passed",
        ("core/raster_tools.py", "_contour_grid"):
            "warps a dataset _open() returned",
        ("core/result_loader.py", "_compute_dbm_range"):
            "the engine's own result raster",
        ("core/result_loader.py", "_contour_gpkg_layer"):
            "the GeoPackage this module has just written",
        ("core/result_loader.py", "load_contour_result"):
            "the GeoPackage this module has just written",
        ("core/terrain_adapter.py", "_dataset_wgs84_bbox"):
            "gdal.Info of a dataset that is already open",
        ("core/terrain_adapter.py", "_nodata_fraction"):
            "the tile this module has just rendered",
        ("gui/site_io_dialog.py", "add_saved_layer"):
            "the sites file this dialog has just saved",
    }

    def _opening_functions(self):
        found = {}
        for path in sorted(_PLUGIN.rglob("*.py")):
            text = path.read_text(encoding="utf-8")
            rel = path.relative_to(_PLUGIN).as_posix()
            for fn in ast.walk(ast.parse(text)):
                if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                for node in ast.walk(fn):
                    if not isinstance(node, ast.Call):
                        continue
                    f = node.func
                    opens = (isinstance(f, ast.Attribute)
                             and isinstance(f.value, ast.Name)
                             and (f.value.id, f.attr) in self.CALLS)
                    ogr_layer = (isinstance(f, ast.Name)
                                 and f.id == "QgsVectorLayer"
                                 and len(node.args) >= 3
                                 and isinstance(node.args[2], ast.Constant)
                                 and node.args[2].value == "ogr")
                    if opens or ogr_layer:
                        found[(rel, fn.name)] = (
                            "gdal_guard." in (ast.get_source_segment(text, fn)
                                              or ""))
        return found

    def test_every_function_that_opens_a_path(self):
        found = self._opening_functions()
        unguarded = sorted(k for k, guarded in found.items()
                           if not guarded and k not in self.NOT_A_USERS_FILE)
        self.assertEqual(unguarded, [], "GDAL/OGR opens without gdal_guard")
        # The list above stays honest: no entry for a function that is gone
        # or guarded meanwhile.
        stale = sorted(k for k in self.NOT_A_USERS_FILE
                       if k not in found or found[k])
        self.assertEqual(stale, [])
        guarded = sorted(k for k, g in found.items() if g)
        self.assertEqual(guarded, [
            ("core/buildings_source.py", "_convert_to_fgb"),
            ("core/buildings_source.py", "_open_layer"),
            ("core/raster_tools.py", "_open"),
            ("core/raster_tools.py", "amsl_terrain_of"),
            ("core/raster_tools.py", "build_amsl_raster"),
            ("core/raster_tools.py", "merge_best_site"),
            ("core/site_io.py", "open_source_layer"),
            ("core/terrain_adapter.py", "materialize_for_converter"),
            ("core/terrain_adapter.py", "source_file_info"),
            ("core/terrain_index.py", "_first_band"),
            ("core/terrain_index.py", "probe_file"),
            ("gui/map_converter_tab.py", "_detect_vector_crs"),
        ])


if __name__ == "__main__":
    unittest.main()
