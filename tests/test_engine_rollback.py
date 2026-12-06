"""An OLDER engine release is asked about, never installed silently
(security audit 2026-12-05, A2 / P-8).

A signed manifest stays valid for ever, so whoever can replace the published
manifest can put an old one back and with it an engine with known faults.
The plugin compares what a manifest offers with the engine installed in the
target folder and with the highest version a verified manifest has offered
this QGIS profile before (``binary_manager.engine_rollback_from``); the
Settings dialog asks, No by default, before it goes on to the EULA and the
download. QGIS is stubbed by conftest.py.
"""

import conftest  # noqa: F401 — installs QGIS/PyQt stubs into sys.modules

import os
import shutil
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from qgis.core import QgsSettings

import waveshed.gui.engine_notices as en
import waveshed.gui.settings_dialog as sd
from waveshed.core import binary_manager as bm
from waveshed.gui.settings_dialog import SettingsDialog

YES = sd.QMessageBox.StandardButton.Yes
NO = sd.QMessageBox.StandardButton.No


class _Base(unittest.TestCase):

    def setUp(self):
        self._store = mock.patch.object(QgsSettings, "_store", {})
        self._store.start()
        self.dir = tempfile.mkdtemp(prefix="engine-")

    def tearDown(self):
        self._store.stop()
        shutil.rmtree(self.dir, ignore_errors=True)

    def install(self, version):
        """An engine binary in ``self.dir`` answering *version*."""
        open(os.path.join(self.dir, bm._binary_name("aether_core")), "w").close()
        patch = mock.patch.object(bm, "installed_engine_version",
                                  return_value=version)
        self.addCleanup(patch.stop)
        return patch.start()

    def seen(self):
        return QgsSettings().value(bm.ENGINE_VERSION_SEEN_KEY, "")


class WhatCountsAsAVersion(_Base):

    def test_dotted_numbers_only(self):
        self.assertEqual(bm._plain_version("0.5.2"), "0.5.2")
        self.assertEqual(bm._plain_version(" v0.5.2 "), "0.5.2")
        self.assertEqual(bm._plain_version("10.0"), "10.0")
        for junk in (None, "", "?", "1", "0.5.2-rc1", "0.5.x", "0..5",
                     "0.5.2\n9.9.9", "<b>0.5.2</b>", 5, "vv0.5.2"):
            self.assertIsNone(bm._plain_version(junk), repr(junk))


class TheHighestVersionOffered(_Base):

    def test_only_ever_goes_up(self):
        bm.remember_offered_engine_version("0.4.8")
        self.assertEqual(self.seen(), "0.4.8")
        bm.remember_offered_engine_version("0.5.2")
        self.assertEqual(self.seen(), "0.5.2")
        for lower_or_junk in ("0.5.1", "0.4.9", "0.5.2", "", None, "?",
                              "latest", "0.5.2-rc1"):
            bm.remember_offered_engine_version(lower_or_junk)
            self.assertEqual(self.seen(), "0.5.2", repr(lower_or_junk))
        bm.remember_offered_engine_version("0.10.0")      # numeric, not text
        self.assertEqual(self.seen(), "0.10.0")

    def test_a_damaged_remembered_value_is_replaced(self):
        QgsSettings().setValue(bm.ENGINE_VERSION_SEEN_KEY, "not a version")
        self.assertIsNone(bm.engine_rollback_from("0.1.0", self.dir))
        bm.remember_offered_engine_version("0.4.8")
        self.assertEqual(self.seen(), "0.4.8")

    def test_the_startup_update_check_remembers_too(self):
        notices = en.EngineNotices.__new__(en.EngineNotices)
        info = SimpleNamespace(installed="0.5.2", available="0.5.2",
                               update_available=False, manifest={})
        notices.on_update_info(info)
        self.assertEqual(self.seen(), "0.5.2")
        notices.on_update_info(None)                       # offline: nothing
        self.assertEqual(self.seen(), "0.5.2")


class IsItAStepBack(_Base):

    def test_nothing_known_is_no_step_back(self):
        self.assertIsNone(bm.engine_rollback_from("0.4.8", self.dir))
        self.assertIsNone(bm.engine_rollback_from("0.4.8", None))
        self.assertIsNone(bm.engine_rollback_from("0.4.8", ""))

    def test_older_than_the_installed_engine(self):
        probe = self.install("0.5.2")
        self.assertEqual(bm.engine_rollback_from("0.4.8", self.dir), "0.5.2")
        self.assertEqual(bm.engine_rollback_from("0.5.1", self.dir), "0.5.2")
        self.assertIsNone(bm.engine_rollback_from("0.5.2", self.dir))   # reinstall
        self.assertIsNone(bm.engine_rollback_from("0.5.3", self.dir))   # update
        self.assertIsNone(bm.engine_rollback_from("0.10.0", self.dir))
        probe.assert_called_with(self.dir)

    def test_older_than_what_was_offered_before(self):
        # A fresh engine folder (or a new machine profile-synced): nothing
        # is installed, but 0.5.2 was offered once.
        bm.remember_offered_engine_version("0.5.2")
        self.assertEqual(bm.engine_rollback_from("0.4.8", self.dir), "0.5.2")
        self.assertIsNone(bm.engine_rollback_from("0.5.2", self.dir))

    def test_the_higher_of_the_two_counts(self):
        self.install("0.4.8")
        bm.remember_offered_engine_version("0.5.2")
        self.assertEqual(bm.engine_rollback_from("0.5.0", self.dir), "0.5.2")
        self.install("0.6.0")
        self.assertEqual(bm.engine_rollback_from("0.5.5", self.dir), "0.6.0")

    def test_an_engine_that_cannot_say_its_version(self):
        self.install(None)                 # older than --version, or a timeout
        self.assertIsNone(bm.engine_rollback_from("0.4.8", self.dir))
        bm.remember_offered_engine_version("0.5.2")
        self.assertEqual(bm.engine_rollback_from("0.4.8", self.dir), "0.5.2")

    def test_no_engine_in_the_folder_is_not_probed(self):
        with mock.patch.object(bm, "installed_engine_version") as probe:
            self.assertIsNone(bm.engine_rollback_from("0.4.8", self.dir))
            self.assertIsNone(bm.engine_rollback_from(
                "0.4.8", os.path.join(self.dir, "missing")))
        probe.assert_not_called()

    def test_an_offer_that_is_not_a_version_is_left_to_the_other_checks(self):
        self.install("0.5.2")
        for junk in (None, "", "?", "newest"):
            self.assertIsNone(bm.engine_rollback_from(junk, self.dir))


class _Label:
    def __init__(self):
        self.text = self.style = None

    def setText(self, text):
        self.text = text

    def setStyleSheet(self, style):
        self.style = style


class _Button:
    def __init__(self):
        self.enabled = False

    def setEnabled(self, value):
        self.enabled = value


class TheSettingsDialogAsks(_Base):

    def dialog(self):
        dlg = SettingsDialog.__new__(SettingsDialog)
        dlg._binary_dir_edit = SimpleNamespace(text=lambda: self.dir)
        dlg._btn_download = _Button()
        dlg._available_version = None
        dlg._refresh_binary_status = mock.Mock()
        # Consent refused: the flow ends before a download thread is made.
        dlg._confirm_engine_download = mock.Mock(return_value=False)
        return dlg

    def offer(self, dlg, version, answer=None):
        """Run ``_on_manifest_ready`` for *version*; returns the question
        mock (answering *answer*)."""
        with mock.patch.object(sd.plain_text, "question",
                               return_value=answer) as question, \
                mock.patch.object(sd.plain_text, "warning"):
            dlg._on_manifest_ready({"version": version}, {}, "")
        return question

    def test_no_keeps_the_installed_engine(self):
        self.install("0.5.2")
        dlg = self.dialog()
        question = self.offer(dlg, "0.4.8", answer=NO)
        question.assert_called_once()
        args, kwargs = question.call_args
        self.assertEqual(args[1], "Older engine release")
        self.assertIn("offers Aether engine 0.4.8", args[2])
        self.assertIn("older than version 0.5.2", args[2])
        self.assertIn("Install the older version 0.4.8?", args[2])
        self.assertEqual(kwargs.get("default"), NO)
        # Nothing went on: no EULA dialog, no download; the button is back.
        dlg._confirm_engine_download.assert_not_called()
        self.assertTrue(dlg._btn_download.enabled)
        dlg._refresh_binary_status.assert_called_once()
        # An old offer never lowers what is remembered.
        self.assertEqual(self.seen(), "")

    def test_a_closed_dialog_is_a_no(self):
        self.install("0.5.2")
        dlg = self.dialog()
        # Escape / the window's close button: whatever is not Yes.
        self.offer(dlg, "0.4.8", answer=object())
        dlg._confirm_engine_download.assert_not_called()
        self.assertTrue(dlg._btn_download.enabled)

    def test_yes_goes_on_to_the_licence_consent(self):
        self.install("0.5.2")
        dlg = self.dialog()
        self.offer(dlg, "0.4.8", answer=YES)
        dlg._confirm_engine_download.assert_called_once()
        self.assertEqual(dlg._confirm_engine_download.call_args.args[0], "0.4.8")

    def test_an_update_or_a_reinstall_is_not_asked_about(self):
        self.install("0.5.2")
        for version in ("0.5.2", "0.5.3"):
            dlg = self.dialog()
            question = self.offer(dlg, version)
            question.assert_not_called()
            dlg._confirm_engine_download.assert_called_once()
            self.assertEqual(self.seen(), version)

    def test_a_first_install_is_not_asked_about(self):
        dlg = self.dialog()
        question = self.offer(dlg, "0.5.2")
        question.assert_not_called()
        dlg._confirm_engine_download.assert_called_once()
        self.assertEqual(self.seen(), "0.5.2")

    def test_an_old_offer_after_a_newer_one_into_an_empty_folder(self):
        dlg = self.dialog()
        self.offer(dlg, "0.5.2")
        dlg = self.dialog()
        question = self.offer(dlg, "0.4.8", answer=NO)
        question.assert_called_once()
        self.assertIn("older than version 0.5.2", question.call_args.args[2])
        dlg._confirm_engine_download.assert_not_called()
        self.assertEqual(self.seen(), "0.5.2")

    def test_the_real_question_is_plain_text_with_no_as_default(self):
        dlg = self.dialog()
        boxes = []

        def fake_box(parent, icon, title, text, buttons, default):
            boxes.append((icon, title, text, buttons, default))
            return NO

        with mock.patch.object(sd.plain_text, "_box", fake_box):
            self.assertFalse(dlg._confirm_older_engine("0.4.8", "<b>0.5.2</b>"))
        icon, title, text, buttons, default = boxes[0]
        self.assertEqual(icon, sd.QMessageBox.Icon.Question)
        self.assertEqual(default, NO)
        self.assertEqual(buttons, YES | NO)
        self.assertIn("<b>0.5.2</b>", text)        # shown as typed, not as HTML

    def test_check_for_updates_says_when_the_release_is_older(self):
        open(os.path.join(self.dir, bm._binary_name("aether_core")), "w").close()
        dlg = self.dialog()
        dlg._btn_check_update = _Button()
        dlg._engine_version_label = _Label()
        with mock.patch.object(bm, "installed_engine_version",
                               return_value="0.5.2"):
            dlg._on_update_info({"version": "0.4.8"}, {}, "")
            self.assertEqual(
                dlg._engine_version_label.text,
                "Installed engine: 0.5.2  /  Latest release: 0.4.8"
                "  — older than the installed engine")
            self.assertEqual(self.seen(), "0.4.8")   # first offer ever seen
            dlg._on_update_info({"version": "0.5.2"}, {}, "")
            self.assertEqual(dlg._engine_version_label.text,
                             "Installed engine: 0.5.2  /  Latest release: 0.5.2")
            dlg._on_update_info({"version": "0.6.0"}, {}, "")
            self.assertIn("update available", dlg._engine_version_label.text)
        self.assertEqual(self.seen(), "0.6.0")


if __name__ == "__main__":
    unittest.main()
