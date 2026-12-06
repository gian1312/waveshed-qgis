"""URLs and text from outside the user's own typing (security audit C-1,
C-2, C-2b, 2026-12-05): ``core/untrusted.py`` and its call sites.

On Windows a ``file://host/share`` URL or an ``<img src="//host/share/…">``
in Qt rich text makes the OS connect over SMB and send the user's NTLM
credentials. Pinned here without Qt: the https-only rule, the OpenFreeMap
TileJSON template (C-1: a ``file:`` template never reaches urllib), the
EULA fetch, and the escaping helper. The widget side (plain text, the EULA
browser) is measured with real Qt in tests/test_untrusted_text_real.py.

QGIS stubs provided by conftest.py.
"""

import conftest  # noqa: F401 — installs QGIS/PyQt stubs into sys.modules

import os
import sys
import tempfile
import unittest
from unittest import mock

from waveshed.core import eula
from waveshed.core import openfreemap as ofm
from waveshed.core import untrusted as ut
from _ofm_server import OfmServer, building_tile

#: Templates a hostile TileJSON could name: every one must be refused.
HOSTILE_TEMPLATES = (
    "file://127.0.0.1/share/{z}/{x}/{y}.pbf",
    "file:////127.0.0.1/share/{z}/{x}/{y}.pbf",
    "//127.0.0.1/share/{z}/{x}/{y}.pbf",
    "\\\\127.0.0.1\\share\\{z}\\{x}\\{y}.pbf",
    "ftp://127.0.0.1/{z}/{x}/{y}.pbf",
    "FILE://127.0.0.1/share/{z}/{x}/{y}.pbf",
    "<URL:file://127.0.0.1/share/{z}/{x}/{y}.pbf>",
)


class HttpsOnly(unittest.TestCase):

    def test_https_urls_pass(self):
        for url in ("https://tiles.openfreemap.org/planet/x/{z}/{x}/{y}.pbf",
                    "HTTPS://waveshed.io/legal/aether-engine-eula.md",
                    eula.EULA_URL, ofm.TILEJSON_URL):
            with self.subTest(url):
                self.assertTrue(ut.is_https_url(url))
                self.assertEqual(ut.require_https(url, "x"), url)

    def test_everything_else_is_refused(self):
        for url in HOSTILE_TEMPLATES + (
                "http://waveshed.io/", "https:///no-host", "https:",
                "", None, 42, "waveshed.io/x", "C:\\share\\x",
                "https://[::1/broken"):
            with self.subTest(url):
                self.assertFalse(ut.is_https_url(url))
                with self.assertRaises(ValueError):
                    ut.require_https(url, "The thing")

    def test_html_text_escapes_markup(self):
        self.assertEqual(ut.html_text('<img src="//h/s/x.png">'),
                         "&lt;img src=&quot;//h/s/x.png&quot;&gt;")
        self.assertEqual(ut.html_text("a & b's"), "a &amp; b&#x27;s")


class TileJsonTemplate(unittest.TestCase):
    """C-1: the TileJSON ``tiles`` template is remote data."""

    def test_a_non_https_template_is_refused_before_any_tile_fetch(self):
        for template in HOSTILE_TEMPLATES:
            with self.subTest(template), \
                    OfmServer(tilejson_tiles=[template]) as srv, \
                    mock.patch.object(ofm, "TILEJSON_URL", srv.tilejson_url), \
                    mock.patch.object(ofm.urllib.request, "urlopen",
                                      wraps=ofm.urllib.request.urlopen) as op:
                with self.assertRaises(ofm.FetchFailed) as cm:
                    ofm.resolve_tile_template_strict(attempts=3)
                self.assertIn("not an https:// URL", str(cm.exception))
                # One TileJSON read (not retried), nothing else opened.
                self.assertEqual(srv.tilejson_requests, 1)
                self.assertEqual([c.args[0].full_url for c in op.call_args_list],
                                 [srv.tilejson_url])
                self.assertEqual(srv.requests, [])

    def test_the_tile_fetch_refuses_a_non_https_template(self):
        with tempfile.TemporaryDirectory() as d:
            for template in HOSTILE_TEMPLATES:
                with self.subTest(template), \
                        mock.patch.object(ofm.urllib.request,
                                          "urlopen") as op, \
                        mock.patch.object(ofm.http.client,
                                          "HTTPConnection") as conn, \
                        mock.patch.object(ofm.http.client,
                                          "HTTPSConnection") as tls:
                    with self.assertRaises(ofm.FetchFailed) as cm:
                        ofm.fetch_building_tiles(
                            [(14, 8500, 5700)], os.path.join(d, "store"),
                            template, attempts=1)
                    self.assertIn("not an https:// URL", cm.exception.cause)
                    op.assert_not_called()
                    conn.assert_not_called()
                    tls.assert_not_called()

    def test_the_urllib_path_refuses_a_file_url(self):
        with mock.patch.object(ofm.urllib.request, "urlopen") as op:
            with self.assertRaises(ValueError):
                ofm._http_get("file://127.0.0.1/share/14/1/2.pbf", 1.0, 1.0)
        op.assert_not_called()

    def test_the_real_template_shape_still_fetches(self):
        # The stand-in serves plain http on 127.0.0.1 (allowed while it
        # runs); the template it names is fetched exactly as before.
        tile = building_tile([(1000, 1000, 3000, 3000, 12.0)])
        with tempfile.TemporaryDirectory() as d, \
                OfmServer(tiles={(8500, 5700): tile}) as srv, \
                mock.patch.object(ofm, "TILEJSON_URL", srv.tilejson_url):
            template = ofm.resolve_tile_template_strict()
            self.assertEqual(template, srv.template)
            res = ofm.fetch_building_tiles([(14, 8500, 5700)],
                                           os.path.join(d, "store"), template)
        self.assertEqual(res.fetched, 1)

    def test_only_https_outside_the_stand_in(self):
        self.assertEqual(ofm.TILE_URL_SCHEMES, ("https",))
        self.assertIsNone(ofm._tile_url_problem(
            "https://tiles.openfreemap.org/planet/20261018_080001_pt/"
            "{z}/{x}/{y}.pbf"))
        self.assertIsNotNone(ofm._tile_url_problem(
            "http://tiles.openfreemap.org/planet/x/{z}/{x}/{y}.pbf"))


class EulaFetch(unittest.TestCase):
    """C-2b: the manifest's ``eula_url`` is fetched only over https."""

    def _request(self):
        req = mock.MagicMock()
        req.get.return_value = "NoError"
        return req

    def test_a_non_https_eula_url_is_never_requested(self):
        core = sys.modules["qgis.core"]
        cls = mock.MagicMock()
        with mock.patch.object(core, "QgsBlockingNetworkRequest", cls,
                               create=True):
            for url in ("file://127.0.0.1/share/eula.md",
                        "//127.0.0.1/share/eula.md",
                        "\\\\127.0.0.1\\share\\eula.md",
                        "http://waveshed.io/legal/aether-engine-eula.md"):
                with self.subTest(url):
                    with self.assertRaises(RuntimeError) as cm:
                        eula.fetch_eula_text(url)
                    self.assertIn("not an https:// URL", str(cm.exception))
        cls.assert_not_called()


class TooltipsShowTextAsTyped(unittest.TestCase):
    """A tooltip renders rich text as soon as its text looks like HTML. Two
    tooltips took text from outside as it came (audit 2026-12-05, P-3 and
    P-4): hovering fetched the image it named. Both are escaped now; the
    fetch itself is measured with real Qt for the helper they use
    (tests/test_untrusted_text_real.py)."""

    HOSTILE = 'DEM<img src="//127.0.0.1/share/x.png">'

    def _assert_escaped(self, tip):
        self.assertTrue(tip.startswith("<qt>") and tip.endswith("</qt>"), tip)
        self.assertNotIn("<img", tip)
        self.assertIn("&lt;img src=&quot;//127.0.0.1/share/x.png&quot;&gt;", tip)

    def test_map_converter_source_cell(self):
        # The tooltip is the layer's source: text from the project file.
        import waveshed.gui.map_converter_tab as mct
        tab = mock.Mock()
        source = "type=xyz&url=https://tiles.example/{z}/{x}/{y}.png?" + self.HOSTILE
        with mock.patch.object(mct, "QTableWidgetItem") as item_cls:
            mct.MapConverterTab._set_cell(tab, 0, 1, "tiles", source)
            self._assert_escaped(item_cls.return_value.setToolTip.call_args.args[0])
            self.assertIn("https://tiles.example/{z}/{x}/{y}.png?DEM",
                          item_cls.return_value.setToolTip.call_args.args[0])
            item_cls.reset_mock()
            mct.MapConverterTab._set_cell(tab, 0, 2, "EPSG:4326")
            item_cls.return_value.setToolTip.assert_not_called()

    def test_p2p_az_rotation_tip_names_the_asset(self):
        # The tip carries the asset's name: text from a file in the assets
        # folder, which a team may share.
        import waveshed.gui.p2p_tab as p2p
        for asset in ({"name": self.HOSTILE}, None):   # no pattern / missing
            spin, combo = mock.Mock(), mock.Mock()
            combo.currentText.return_value = self.HOSTILE
            tab = mock.Mock(spin_az_rotation=spin, combo_asset=combo)
            tab._lookup_asset.return_value = asset
            p2p.P2PTab._update_az_rotation(tab)
            spin.setEnabled.assert_called_once_with(False)
            self._assert_escaped(spin.setToolTip.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
