"""A signed manifest OLDER than one already accepted is refused.

A signed manifest stays valid for ever, so whoever controls the download
server can serve an old one, and with it an old engine. Newer manifests carry
a signed top-level integer "sequence" (UTC seconds when it was signed). The
plugin remembers the highest one it accepted in this QGIS profile
(``waveshed/manifest_sequence_seen``) and ``fetch_manifest`` refuses a lower
or missing one, but only after the signature check. Nothing remembered (a
fresh profile, or only manifests without the field so far): accepted as
before. QGIS is stubbed by conftest.py.
"""

import conftest  # noqa: F401 — installs QGIS/PyQt stubs into sys.modules

import unittest
from types import SimpleNamespace
from unittest import mock

from qgis.core import QgsSettings

import waveshed.gui.engine_notices as en
import waveshed.gui.settings_dialog as sd
from waveshed.core import binary_manager as bm
from waveshed.gui.settings_dialog import SettingsDialog

from test_engine_distribution import (
    OTHER_SEED, PUB_HEX, _Fetch, _manifest, _raw, _sig_doc, _sig_url,
)

SEEN = 1_800_000_000
TOP = 2 ** 53 - 1


def _with_sequence(sequence, version="0.4.8"):
    m = _manifest(version)
    if sequence is not None:
        m["sequence"] = sequence
    return m


def _routes(m, signature="good"):
    """Fake HTTP for manifest *m*: its signature good, by another key,
    over other bytes, or missing (404)."""
    raw = _raw(m)
    sig_url = _sig_url(m["version"])
    sig = {
        "good": (200, _sig_doc(raw), ""),
        "untrusted": (200, _sig_doc(raw, OTHER_SEED), ""),
        "wrong": (200, _sig_doc(raw + b" "), ""),
        "missing": (404, b"", "Not Found"),
    }[signature]
    return {bm.MANIFEST_URL: (200, raw, ""), sig_url: sig}


class _Base(unittest.TestCase):

    def setUp(self):
        p = mock.patch.object(QgsSettings, "_store", {})
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch("waveshed.core.release_keys.MANIFEST_PUBLIC_KEYS",
                       (PUB_HEX,))
        p.start()
        self.addCleanup(p.stop)

    def seen(self):
        return QgsSettings().value(bm.MANIFEST_SEQUENCE_SEEN_KEY)

    def set_seen(self, value):
        QgsSettings().setValue(bm.MANIFEST_SEQUENCE_SEEN_KEY, value)

    def fetch(self, m, signature="good"):
        return bm.fetch_manifest(fetch=_Fetch(_routes(m, signature)))


class TheFieldItself(_Base):

    def test_absent_is_valid(self):
        self.assertNotIn("sequence", bm.validate_manifest(_manifest()))

    def test_whole_numbers_from_1_to_2_53_minus_1_are_valid(self):
        for good in (1, SEEN, TOP):
            m = _with_sequence(good)
            self.assertEqual(bm.validate_manifest(m)["sequence"], good)

    def test_anything_else_is_malformed(self):
        for bad in (True, False, 1.5, 1.0, "5", 0, -1, 2 ** 53, None, [5]):
            m = _manifest()
            m["sequence"] = bad
            with self.assertRaisesRegex(RuntimeError,
                                        "Malformed release manifest",
                                        msg=repr(bad)):
                bm.validate_manifest(m)


class FetchManifestComparesWithTheRememberedNumber(_Base):

    def test_lower_is_refused(self):
        self.set_seen(str(SEEN))
        with self.assertRaises(RuntimeError) as ctx:
            self.fetch(_with_sequence(SEEN - 1))
        text = str(ctx.exception)
        self.assertIn("older than the one this QGIS profile has already seen",
                      text)
        self.assertIn(f"number {SEEN - 1} after {SEEN}", text)
        self.assertIn("Nothing was downloaded", text)
        self.assertIn("info@waveshed.io", text)
        self.assertEqual(self.seen(), str(SEEN))

    def test_equal_is_accepted(self):
        self.set_seen(str(SEEN))
        self.assertEqual(self.fetch(_with_sequence(SEEN))["sequence"], SEEN)

    def test_higher_is_accepted_and_fetch_itself_does_not_remember(self):
        self.set_seen(str(SEEN))
        self.assertEqual(self.fetch(_with_sequence(SEEN + 1))["sequence"],
                         SEEN + 1)
        # Remembering is the GUI thread's job, never the worker's.
        self.assertEqual(self.seen(), str(SEEN))

    def test_missing_is_refused_once_a_number_is_remembered(self):
        self.set_seen(str(SEEN))
        with self.assertRaisesRegex(RuntimeError,
                                    f"has no number.*had number {SEEN}"):
            self.fetch(_manifest())

    def test_a_number_stored_as_an_int_counts_too(self):
        self.set_seen(SEEN)
        with self.assertRaisesRegex(RuntimeError, "older than"):
            self.fetch(_with_sequence(SEEN - 1))

    def test_nothing_remembered_accepts_with_or_without_the_field(self):
        self.assertEqual(self.fetch(_manifest())["version"], "0.4.8")
        self.assertEqual(self.fetch(_with_sequence(1))["sequence"], 1)
        self.assertIsNone(self.seen())

    def test_a_damaged_remembered_value_counts_as_nothing(self):
        for junk in ("", "abc", "-5", "0", "1.5", " ", "12x", "²",
                     str(2 ** 53), 1.5, True, [SEEN], 0, -3):
            self.set_seen(junk)
            self.assertEqual(self.fetch(_manifest())["version"], "0.4.8",
                             repr(junk))


class TheSignatureIsCheckedFirst(_Base):
    """An unsigned or wrongly signed manifest must not influence anything,
    not even which error the user sees."""

    SIGNATURE_ERRORS = {
        "missing": "no signature",
        "untrusted": "does not trust",
        "wrong": "does not match",
    }

    def test_a_bad_signature_wins_over_any_number(self):
        reads = []
        real_value = QgsSettings.value

        def spy(settings, key, *args, **kwargs):
            reads.append(key)
            return real_value(settings, key, *args, **kwargs)

        self.set_seen(str(SEEN))
        with mock.patch.object(QgsSettings, "value", spy):
            for signature, message in self.SIGNATURE_ERRORS.items():
                # Huge, lower and missing numbers alike: the signature error,
                # never the age check.
                for sequence in (TOP, SEEN - 1, None):
                    m = _with_sequence(sequence)
                    with self.assertRaisesRegex(
                            RuntimeError, message,
                            msg=f"{signature} / {sequence}"):
                        self.fetch(m, signature)
        # The remembered number was not even read, let alone changed.
        self.assertNotIn(bm.MANIFEST_SEQUENCE_SEEN_KEY, reads)
        self.assertEqual(self.seen(), str(SEEN))


class RememberingOnlyGoesUp(_Base):

    def test_never_lowers(self):
        bm.remember_manifest_sequence(_with_sequence(SEEN))
        self.assertEqual(self.seen(), str(SEEN))
        for lower_or_junk in (SEEN - 1, SEEN, 1, None, True, "9" * 12,
                              2 ** 53, 0, -1):
            bm.remember_manifest_sequence(_with_sequence(lower_or_junk))
            self.assertEqual(self.seen(), str(SEEN), repr(lower_or_junk))
        for not_a_manifest in (None, "x", [SEEN]):
            bm.remember_manifest_sequence(not_a_manifest)
        self.assertEqual(self.seen(), str(SEEN))
        bm.remember_manifest_sequence(_with_sequence(SEEN + 1))
        self.assertEqual(self.seen(), str(SEEN + 1))

    def test_a_manifest_without_the_field_remembers_nothing(self):
        bm.remember_manifest_sequence(_manifest())
        self.assertIsNone(self.seen())

    def test_a_damaged_remembered_value_is_replaced(self):
        self.set_seen("not a number")
        bm.remember_manifest_sequence(_with_sequence(5))
        self.assertEqual(self.seen(), "5")


class _Button:
    def __init__(self):
        self.enabled = False

    def setEnabled(self, value):
        self.enabled = value


class _Label:
    def setText(self, *_):
        pass

    def setStyleSheet(self, *_):
        pass


def _dialog():
    dlg = SettingsDialog.__new__(SettingsDialog)
    dlg._binary_dir_edit = SimpleNamespace(text=lambda: "")
    dlg._btn_download = _Button()
    dlg._btn_check_update = _Button()
    dlg._available_version = None
    dlg._refresh_binary_status = mock.Mock()
    dlg._refresh_engine_version = mock.Mock()
    dlg._download_progress = SimpleNamespace(setVisible=lambda *_: None)
    dlg._confirm_engine_download = mock.Mock(return_value=False)
    return dlg


class EachConsumerRemembers(_Base):

    def test_the_startup_update_check(self):
        notices = en.EngineNotices.__new__(en.EngineNotices)
        info = bm.EngineUpdateInfo("0.4.8", "0.4.8", False,
                                   _with_sequence(SEEN))
        notices.on_update_info(info)
        self.assertEqual(self.seen(), str(SEEN))
        notices.on_update_info(None)                       # offline: nothing
        self.assertEqual(self.seen(), str(SEEN))

    def test_check_for_updates(self):
        dlg = _dialog()
        dlg._on_update_info(_with_sequence(SEEN), {}, "")
        self.assertEqual(self.seen(), str(SEEN))

    def test_download_binaries(self):
        dlg = _dialog()
        with mock.patch.object(bm, "engine_rollback_from", return_value=None):
            dlg._on_manifest_ready(_with_sequence(SEEN), {}, "")
        self.assertEqual(self.seen(), str(SEEN))

    def test_download_binaries_declined_older_version_remembers_nothing(self):
        dlg = _dialog()
        with mock.patch.object(bm, "engine_rollback_from",
                               return_value="0.5.2"), \
                mock.patch.object(sd.plain_text, "question",
                                  return_value=sd.QMessageBox.StandardButton.No):
            dlg._on_manifest_ready(_with_sequence(SEEN), {}, "")
        self.assertIsNone(self.seen())


class EachConsumerShowsTheRefusal(_Base):
    """The refusal travels the same path as a failed signature."""

    def setUp(self):
        super().setUp()
        self.set_seen(str(SEEN))
        old = _with_sequence(SEEN - 1)
        p = mock.patch.object(bm, "_http_get", _Fetch(_routes(old)))
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(bm, "detect_platform",
                              return_value=("linux", "x64"))
        p.start()
        self.addCleanup(p.stop)

    def test_download_binaries_shows_a_dialog(self):
        dlg = _dialog()
        thread = sd._ManifestThread(fetch_eula=True)
        thread.ready.connect(dlg._on_manifest_ready)
        thread.error.connect(dlg._on_download_err)
        with mock.patch.object(sd.plain_text, "critical") as critical:
            thread.run()
        critical.assert_called_once()
        self.assertEqual(critical.call_args.args[1], "Download Failed")
        self.assertIn("older than the one this QGIS profile",
                      critical.call_args.args[2])
        dlg._confirm_engine_download.assert_not_called()
        self.assertTrue(dlg._btn_download.enabled)

    def test_check_for_updates_shows_a_dialog(self):
        dlg = _dialog()
        thread = sd._ManifestThread(fetch_eula=False)
        thread.ready.connect(dlg._on_update_info)
        thread.error.connect(dlg._on_update_err)
        with mock.patch.object(sd.plain_text, "warning") as warning:
            thread.run()
        warning.assert_called_once()
        self.assertEqual(warning.call_args.args[1], "Update check failed")
        self.assertIn("older than the one this QGIS profile",
                      warning.call_args.args[2])
        self.assertEqual(self.seen(), str(SEEN))

    def test_the_startup_check_logs_it_and_shows_nothing(self):
        logged = []
        thread = en._UpdateCheckThread()
        results = []
        thread.result.connect(results.append)
        with mock.patch.object(bm, "discover_binary_dir", return_value="/e"), \
                mock.patch.object(bm, "installed_engine_version",
                                  return_value="0.4.7"), \
                mock.patch.object(en.QgsMessageLog, "logMessage",
                                  lambda text, *a, **k: logged.append(text)):
            thread.run()
        self.assertEqual(results, [None])
        self.assertIn("Engine update check skipped: Refusing the release "
                      "manifest: it is older", logged[-1])


if __name__ == "__main__":
    unittest.main()
