"""Unit tests for waveshed.core.binary_manager — manifest flow & SHA-256.

Pure logic only: platform detection, asset selection, manifest validation,
and fail-closed checksum verification. No network (QgsBlockingNetworkRequest
is imported lazily and never exercised here).

QGIS stubs provided by conftest.py.
"""

import conftest  # noqa: F401 — installs QGIS/PyQt stubs into sys.modules

import hashlib
import os
import tempfile
import unittest
from unittest import mock

from waveshed.core import binary_manager as bm


MANIFEST = {
    "schema_version": 1,
    "version": "0.4.2",
    "eula_url": "https://waveshed.io/legal/aether-engine-eula.md",
    "min_plugin_version": "0.1.0",
    "assets": [
        {"platform": "windows", "arch": "x64",
         "filename": "aether-0.4.2-windows-x64.zip", "url": "u-win",
         "size_bytes": 0, "sha256": "ab" * 32},
        {"platform": "linux", "arch": "x64",
         "filename": "aether-0.4.2-linux-x64.zip", "url": "u-lin",
         "size_bytes": 0, "sha256": "cd" * 32},
        {"platform": "macos", "arch": "arm64",
         "filename": "aether-0.4.2-macos-arm64.zip", "url": "u-mac",
         "size_bytes": 0, "sha256": "ef" * 32},
    ],
}


class TestDetectPlatform(unittest.TestCase):
    def _patch(self, system: str, machine: str) -> None:
        p1 = mock.patch.object(bm.platform, "system", return_value=system)
        p2 = mock.patch.object(bm.platform, "machine", return_value=machine)
        p1.start()
        p2.start()
        self.addCleanup(p1.stop)
        self.addCleanup(p2.stop)

    def test_windows_x64(self):
        self._patch("Windows", "AMD64")
        self.assertEqual(bm.detect_platform(), ("windows", "x64"))

    def test_linux_x64(self):
        self._patch("Linux", "x86_64")
        self.assertEqual(bm.detect_platform(), ("linux", "x64"))

    def test_macos_arm64(self):
        self._patch("Darwin", "arm64")
        self.assertEqual(bm.detect_platform(), ("macos", "arm64"))

    def test_intel_macos_dedicated_error(self):
        self._patch("Darwin", "x86_64")
        with self.assertRaises(RuntimeError) as cm:
            bm.detect_platform()
        self.assertIn("Intel macOS is not supported", str(cm.exception))

    def test_unsupported_platform(self):
        self._patch("Linux", "aarch64")
        with self.assertRaises(RuntimeError) as cm:
            bm.detect_platform()
        self.assertIn("Unsupported platform", str(cm.exception))


class TestSelectAsset(unittest.TestCase):
    def test_select_per_platform(self):
        cases = [
            (("windows", "x64"), "aether-0.4.2-windows-x64.zip"),
            (("linux", "x64"), "aether-0.4.2-linux-x64.zip"),
            (("macos", "arm64"), "aether-0.4.2-macos-arm64.zip"),
        ]
        for plat_arch, filename in cases:
            asset = bm.select_asset(MANIFEST, plat_arch)
            self.assertEqual(asset["filename"], filename)

    def test_no_matching_asset_raises(self):
        with self.assertRaises(RuntimeError):
            bm.select_asset(MANIFEST, ("freebsd", "x64"))


class TestValidateManifest(unittest.TestCase):
    def test_valid(self):
        self.assertIs(bm.validate_manifest(MANIFEST), MANIFEST)

    def test_not_a_dict(self):
        with self.assertRaises(RuntimeError):
            bm.validate_manifest([1, 2, 3])

    def test_missing_version(self):
        with self.assertRaises(RuntimeError):
            bm.validate_manifest({"schema_version": 1, "assets": [{}]})

    def test_empty_assets(self):
        with self.assertRaises(RuntimeError):
            bm.validate_manifest({"version": "1", "assets": []})

    def test_unsupported_schema_version(self):
        with self.assertRaises(RuntimeError):
            bm.validate_manifest(
                {"schema_version": 2, "version": "1", "assets": [{}]}
            )


class TestSha256FailClosed(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(prefix="ws_engine_")
        with os.fdopen(fd, "wb") as fh:
            fh.write(b"aether-engine-archive-bytes")
        self.good = hashlib.sha256(b"aether-engine-archive-bytes").hexdigest()

    def tearDown(self):
        if os.path.exists(self.path):
            os.remove(self.path)

    def test_matching_digest_passes(self):
        bm.verify_sha256(self.path, self.good)  # must not raise

    def test_missing_or_placeholder_fails(self):
        # None, empty, placeholder text, wrong length, non-hex all fail-closed.
        for bad in (None, "", "PLACEHOLDER", "0" * 63, "z" * 64):
            with self.assertRaises(RuntimeError):
                bm.verify_sha256(self.path, bad)

    def test_mismatched_digest_fails(self):
        with self.assertRaises(RuntimeError):
            bm.verify_sha256(self.path, "0" * 64)

    def test_is_hex_sha256(self):
        self.assertTrue(bm._is_hex_sha256(self.good))
        self.assertFalse(bm._is_hex_sha256(self.good[:-1]))  # 63 chars
        self.assertFalse(bm._is_hex_sha256("z" * 64))
        self.assertFalse(bm._is_hex_sha256(None))


class TestVersionComparison(unittest.TestCase):
    def test_compare_versions(self):
        self.assertEqual(bm.compare_versions("0.1.0", "0.1.0"), 0)
        self.assertEqual(bm.compare_versions("0.1.0", "0.2.0"), -1)
        self.assertEqual(bm.compare_versions("1.0.0", "0.9.9"), 1)
        self.assertEqual(bm.compare_versions("0.1", "0.1.0"), 0)

    def test_is_plugin_outdated(self):
        self.assertFalse(bm.is_plugin_outdated(None))
        self.assertFalse(bm.is_plugin_outdated(""))
        self.assertFalse(bm.is_plugin_outdated("0.0.1"))
        self.assertTrue(bm.is_plugin_outdated("99.0.0"))


class TestClearQuarantine(unittest.TestCase):
    """Post-extraction un-quarantine step (best-effort, never fails install)."""

    def _patch_system(self, system: str) -> None:
        p = mock.patch.object(bm.platform, "system", return_value=system)
        p.start()
        self.addCleanup(p.stop)

    # --- macOS ---------------------------------------------------------------

    def test_macos_runs_xattr_cr_on_target_dir(self):
        self._patch_system("Darwin")
        with mock.patch.object(bm.subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0, stdout="", stderr="")
            bm._clear_quarantine("/install/dir", ["/install/dir/aether_core"])

        run.assert_called_once()
        argv, kwargs = run.call_args
        # By absolute path: a bare "xattr" would be looked up on PATH.
        self.assertEqual(argv[0], ["/usr/bin/xattr", "-cr", "/install/dir"])
        self.assertEqual(kwargs.get("timeout"), 10)

    def test_macos_missing_xattr_does_not_raise(self):
        self._patch_system("Darwin")
        # xattr binary absent -> subprocess.run raises FileNotFoundError.
        with mock.patch.object(
            bm.subprocess, "run", side_effect=FileNotFoundError("xattr")
        ):
            bm._clear_quarantine("/install/dir", [])  # must not raise

    def test_macos_nonzero_exit_does_not_raise(self):
        self._patch_system("Darwin")
        with mock.patch.object(bm.subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=1, stdout="", stderr="nope")
            bm._clear_quarantine("/install/dir", [])  # must not raise

    def test_macos_timeout_does_not_raise(self):
        self._patch_system("Darwin")
        with mock.patch.object(
            bm.subprocess,
            "run",
            side_effect=bm.subprocess.TimeoutExpired("xattr", 10),
        ):
            bm._clear_quarantine("/install/dir", [])  # must not raise

    # --- Windows -------------------------------------------------------------

    def test_windows_removes_ads_per_file(self):
        self._patch_system("Windows")
        files = [
            r"C:\bin\aether_core.exe",
            r"C:\bin\aether_converter.exe",
            r"C:\bin\aether_export.exe",
        ]
        with mock.patch.object(bm.subprocess, "run") as run, \
                mock.patch.object(bm.os, "remove") as remove:
            bm._clear_quarantine(r"C:\bin", files)

        self.assertEqual(remove.call_count, len(files))
        remove.assert_has_calls(
            [mock.call(f"{f}:Zone.Identifier") for f in files],
            any_order=True,
        )
        run.assert_not_called()  # Windows must not shell out to xattr

    def test_windows_swallows_filenotfound_and_oserror(self):
        self._patch_system("Windows")
        files = [r"C:\bin\aether_core.exe", r"C:\bin\aether_export.exe"]
        with mock.patch.object(
            bm.os, "remove", side_effect=FileNotFoundError
        ) as remove:
            bm._clear_quarantine(r"C:\bin", files)  # must not raise
        self.assertEqual(remove.call_count, len(files))  # continues past errors

        with mock.patch.object(bm.os, "remove", side_effect=OSError):
            bm._clear_quarantine(r"C:\bin", files)  # must not raise

    # --- Linux ---------------------------------------------------------------

    def test_linux_is_a_noop(self):
        self._patch_system("Linux")
        with mock.patch.object(bm.subprocess, "run") as run, \
                mock.patch.object(bm.os, "remove") as remove:
            bm._clear_quarantine("/opt/aether/bin", ["/opt/aether/bin/aether_core"])

        run.assert_not_called()
        remove.assert_not_called()


class TestReadMachineFingerprint(unittest.TestCase):
    """`aether_core --fingerprint` wrapper (subprocess factored out for tests)."""

    _FP = "ab" * 32  # 64-char lowercase hex

    def _run(self, **run_kwargs):
        """Patch find_binary + subprocess.run; return the patched run mock."""
        fb = mock.patch.object(bm, "find_binary", return_value="/bin/aether_core")
        run = mock.patch.object(bm.subprocess, "run", **run_kwargs)
        fb.start()
        r = run.start()
        self.addCleanup(fb.stop)
        self.addCleanup(run.stop)
        return r

    def test_success_returns_stripped_fingerprint(self):
        run = self._run()
        run.return_value = mock.Mock(returncode=0, stdout=self._FP + "\n", stderr="")

        result = bm.read_machine_fingerprint()

        self.assertEqual(result, self._FP)
        argv, kwargs = run.call_args
        self.assertEqual(argv[0], ["/bin/aether_core", "--fingerprint"])
        self.assertEqual(kwargs.get("timeout"), 10.0)
        self.assertTrue(kwargs.get("capture_output"))

    def test_custom_timeout_is_passed_through(self):
        run = self._run()
        run.return_value = mock.Mock(returncode=0, stdout=self._FP, stderr="")
        bm.read_machine_fingerprint(timeout=2.5)
        _argv, kwargs = run.call_args
        self.assertEqual(kwargs.get("timeout"), 2.5)

    def test_uppercase_hex_is_rejected(self):
        run = self._run()
        run.return_value = mock.Mock(returncode=0, stdout=self._FP.upper(), stderr="")
        with self.assertRaises(RuntimeError):
            bm.read_machine_fingerprint()

    def test_wrong_length_output_is_rejected(self):
        run = self._run()
        run.return_value = mock.Mock(returncode=0, stdout="deadbeef", stderr="")
        with self.assertRaises(RuntimeError):
            bm.read_machine_fingerprint()

    def test_nonzero_exit_raises_with_detail(self):
        run = self._run()
        run.return_value = mock.Mock(returncode=3, stdout="", stderr="kaboom")
        with self.assertRaises(RuntimeError) as cm:
            bm.read_machine_fingerprint()
        self.assertIn("kaboom", str(cm.exception))

    def test_timeout_raises_runtime_error(self):
        self._run(side_effect=bm.subprocess.TimeoutExpired("aether_core", 10))
        with self.assertRaises(RuntimeError) as cm:
            bm.read_machine_fingerprint()
        self.assertIn("timed out", str(cm.exception))

    def test_os_error_raises_runtime_error(self):
        self._run(side_effect=OSError("EACCES"))
        with self.assertRaises(RuntimeError) as cm:
            bm.read_machine_fingerprint()
        self.assertIn("Could not run", str(cm.exception))

    def test_binary_not_found_raises(self):
        # find_binary raises when the engine is not installed -> propagates.
        with mock.patch.object(
            bm, "find_binary", side_effect=RuntimeError("not found")
        ):
            with self.assertRaises(RuntimeError):
                bm.read_machine_fingerprint()

    def test_old_engine_missing_flag_suggests_update(self):
        # An engine built before --fingerprint existed: clap exits 2 and
        # complains about the unknown argument. The user needs to update, not
        # to read a raw "exited 2".
        run = self._run()
        run.return_value = mock.Mock(
            returncode=2,
            stdout="",
            stderr="error: unexpected argument '--fingerprint' found\n"
                   "For more information, try '--help'.",
        )
        with self.assertRaises(RuntimeError) as cm:
            bm.read_machine_fingerprint()
        msg = str(cm.exception)
        self.assertIn("v0.4.2", msg)
        self.assertIn("update", msg.lower())
        self.assertNotIn("exited with code", msg)  # not the raw generic error

    def test_compute_error_is_surfaced_not_reported_as_too_old(self):
        # The current engine understands --fingerprint but cannot compute one
        # (exit 1, [E:...] on stderr). Surface that message; do NOT tell the
        # user to update a binary that is not the problem.
        run = self._run()
        run.return_value = mock.Mock(
            returncode=1,
            stdout="",
            stderr="[E:could not compute machine fingerprint: no /etc/machine-id]",
        )
        with self.assertRaises(RuntimeError) as cm:
            bm.read_machine_fingerprint()
        msg = str(cm.exception)
        self.assertIn("could not compute machine fingerprint", msg)
        self.assertNotIn("v0.4.2", msg)
        self.assertNotIn("update", msg.lower())

    def test_happy_path_still_returns_hex(self):
        # Newest engine: 64-hex on stdout, a hint on stderr, exit 0.
        run = self._run()
        run.return_value = mock.Mock(
            returncode=0, stdout=self._FP + "\n", stderr="(send this to get a license)"
        )
        self.assertEqual(bm.read_machine_fingerprint(), self._FP)


class TestFingerprintErrorMessage(unittest.TestCase):
    """Direct unit tests for the pure classifier (no subprocess involved)."""

    _UPDATE = "v0.4.2"  # marker of the "engine too old" message

    def test_too_old_signatures_all_suggest_update(self):
        cases = [
            # (returncode, stdout, stderr)
            (2, "", "error: unexpected argument '--fingerprint' found"),
            (2, "", "For more information, try '--help'."),
            (1, "", "error: unexpected argument '--fingerprint' found"),
            (1, "", "error: Found argument '--fingerprint' which wasn't expected"),
            (1, "", "unrecognized option '--fingerprint'"),
            (1, "", "run with '--fingerprint --help' to see usage"),
        ]
        for rc, out, err in cases:
            with self.subTest(returncode=rc, stderr=err):
                msg = bm._fingerprint_error_message(rc, out, err)
                self.assertIn(self._UPDATE, msg)
                self.assertIn("update", msg.lower())

    def test_compute_error_is_not_classified_too_old(self):
        # Exit 1 [E:...] compute failure must keep its own surfaced message.
        msg = bm._fingerprint_error_message(
            1, "", "[E:could not compute machine fingerprint: no /etc/machine-id]"
        )
        self.assertIn("could not compute machine fingerprint", msg)
        self.assertNotIn(self._UPDATE, msg)
        self.assertNotIn("update", msg.lower())

    def test_generic_nonzero_preserves_detail(self):
        msg = bm._fingerprint_error_message(3, "", "kaboom")
        self.assertIn("exited with code 3", msg)
        self.assertIn("kaboom", msg)
        self.assertNotIn(self._UPDATE, msg)


class TestMissingBinaryWarning(unittest.TestCase):
    """A missing engine must be named up front, not discovered mid-run.

    Terrain preparation falls back to the slow QGIS raster path when
    aether_converter cannot be found, so an unannounced miss costs the user
    the whole extract before anything mentions the engine.
    """

    def test_all_present_is_silent(self):
        with mock.patch.object(bm, "find_binary", return_value="/bin/x"):
            self.assertEqual(bm.missing_binaries(), [])
            self.assertIsNone(bm.binaries_warning())

    def test_missing_names_are_reported_in_order(self):
        def fake(name):
            if name == "aether_converter":
                raise RuntimeError("nope")
            return "/bin/" + name

        with mock.patch.object(bm, "find_binary", side_effect=fake):
            self.assertEqual(bm.missing_binaries(), ["aether_converter"])

    def test_warning_names_the_binary_and_where_it_looked(self):
        with mock.patch.object(bm, "find_binary",
                               side_effect=RuntimeError("nope")):
            msg = bm.binaries_warning()
        self.assertIsNotNone(msg)
        for name in bm.REQUIRED_BINARIES:
            self.assertIn(name, msg)
        # The user needs to know where to point it, not just that it failed.
        self.assertIn("AETHER_BIN_DIR", msg)
        self.assertIn(bm.DEFAULT_INSTALL_DIR, msg)
        self.assertIn("Download Binaries", msg)

    def test_warning_puts_the_install_steps_first(self):
        with mock.patch.object(bm, "find_binary",
                               side_effect=RuntimeError("nope")):
            summary, details = bm.split_details(bm.binaries_warning())
        # What the user does comes first; where it looked is the detail.
        self.assertIn("Download Binaries", summary)
        self.assertIn("EULA", summary)
        self.assertNotIn("AETHER_BIN_DIR", summary)
        self.assertIn("AETHER_BIN_DIR", details)
        self.assertNotIn("update", summary.lower())  # install, not update

    def test_find_binary_error_is_an_install_message(self):
        with mock.patch.object(bm, "discover_binary_dir", return_value=None), \
                mock.patch.object(bm, "_which", return_value=None):
            with self.assertRaises(RuntimeError) as ctx:
                bm.find_binary("aether_export")
        msg = str(ctx.exception)
        self.assertEqual(bm.engine_message_action(msg), "install")
        self.assertIn("aether_export", bm.split_details(msg)[1])

    def test_subset_can_be_checked(self):
        with mock.patch.object(bm, "find_binary",
                               side_effect=RuntimeError("nope")):
            self.assertEqual(bm.missing_binaries(["aether_core"]),
                             ["aether_core"])


class TestManifestCannotChooseAPath(unittest.TestCase):
    """The release manifest is unsigned — only TLS protects it.

    ``asset["filename"]`` used to be joined straight onto the temp dir, so a
    value like "../../home/<user>/.bashrc" resolved outside it. The response
    body is written there BEFORE the SHA-256 check runs and the ``finally``
    then deletes it: an arbitrary file clobber-and-delete driven by a network
    response.
    """

    def _download_to(self, filename):
        captured = {}

        def fake_download(url, dest_path, progress_cb=None):
            captured["dest"] = dest_path
            captured["existed"] = os.path.exists(dest_path)
            raise RuntimeError("stop before the checksum")

        with tempfile.TemporaryDirectory() as target:
            with mock.patch.object(bm, "_download_to_file",
                                   side_effect=fake_download):
                with self.assertRaises(RuntimeError):
                    bm.download_engine(
                        {"version": "0.4.2"},
                        {"url": "https://releases.waveshed.io/a.zip",
                         "filename": filename},
                        target_dir=target,
                    )
        return captured

    def test_traversing_filename_never_reaches_the_filesystem(self):
        evil = os.path.join("..", "..", "home", "victim", ".bashrc")
        captured = self._download_to(evil)
        dest = captured["dest"]
        self.assertEqual(os.path.dirname(dest), tempfile.gettempdir())
        self.assertNotIn(".bashrc", os.path.basename(dest))
        self.assertNotIn("..", dest)
        self.assertFalse(os.path.exists(dest), "temp file was not cleaned up")

    def test_absolute_filename_never_reaches_the_filesystem(self):
        captured = self._download_to("/etc/cron.d/pwn")
        self.assertEqual(os.path.dirname(captured["dest"]),
                         tempfile.gettempdir())
        self.assertNotIn("pwn", os.path.basename(captured["dest"]))

    def test_download_target_is_created_by_us_not_opened_blind(self):
        # mkstemp creates it exclusively, so the path cannot have been
        # pre-planted as a symlink pointing somewhere else.
        captured = self._download_to("aether-0.4.2-linux-x64.zip")
        self.assertTrue(captured["existed"])
        self.assertTrue(os.path.basename(captured["dest"]).endswith(".zip"))

    def test_a_missing_filename_is_still_fine(self):
        captured = self._download_to("")
        self.assertEqual(os.path.dirname(captured["dest"]),
                         tempfile.gettempdir())


def _revocation_blob(key_id: int = 0, seq: int = 3, ids=(b"\x11" * 16,)) -> bytes:
    body = seq.to_bytes(4, "big") + len(ids).to_bytes(2, "big") + b"".join(ids)
    return bytes([key_id]) + body + b"\x5a" * 64


class TestWriteRevocationFile(unittest.TestCase):
    """manifest["revocation"] -> revocation.bin next to aether_core, fail-soft."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = self._tmp.name
        self.path = os.path.join(self.dir, bm.REVOCATION_FILE)

    def tearDown(self):
        self._tmp.cleanup()

    def _manifest(self, rev):
        m = dict(MANIFEST)
        if rev is not None:
            m["revocation"] = rev
        return m

    def test_writes_decoded_blob(self):
        import base64
        blob = _revocation_blob()
        rev = {"key_id": 0, "seq": 3, "blob": base64.b64encode(blob).decode()}
        self.assertEqual(bm.write_revocation_file(self._manifest(rev), self.dir), self.path)
        with open(self.path, "rb") as fh:
            self.assertEqual(fh.read(), blob)

    def test_absent_field_is_a_noop(self):
        self.assertIsNone(bm.write_revocation_file(self._manifest(None), self.dir))
        self.assertFalse(os.path.exists(self.path))

    def test_malformed_values_never_raise_and_keep_existing_file(self):
        import base64
        with open(self.path, "wb") as fh:
            fh.write(b"old")
        good = base64.b64encode(_revocation_blob()).decode()
        for rev in (
            "not a dict",
            {"seq": 3},                                       # no blob
            {"blob": "***not base64***"},
            {"blob": base64.b64encode(b"short").decode()},
            {"blob": base64.b64encode(_revocation_blob() + b"x").decode()},  # bad length
            {"key_id": 4, "seq": 3, "blob": good},            # key_id mismatch
            {"key_id": 0, "seq": 9, "blob": good},            # seq mismatch
        ):
            self.assertIsNone(bm.write_revocation_file(self._manifest(rev), self.dir), rev)
        with open(self.path, "rb") as fh:
            self.assertEqual(fh.read(), b"old")


class TestPathSearchNeverUsesTheCurrentDirectory(unittest.TestCase):
    """Security audit 2026-12-05 (A7): on Windows ``shutil.which`` looks in the
    CURRENT directory first, and QGIS's current directory is wherever a project
    was opened from. An engine lying there must never be discovered, let alone
    run; neither may one reached through an empty, relative or "." PATH entry.
    """

    def setUp(self):
        bm._announced_dirs.clear()
        self.addCleanup(bm._announced_dirs.clear)
        self._old_cwd = os.getcwd()
        self.addCleanup(os.chdir, self._old_cwd)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = os.path.realpath(tmp.name)
        self.project = os.path.join(root, "shared project")   # the hostile folder
        self.installed = os.path.join(root, "opt", "aether")  # a real PATH entry
        self.home = os.path.join(root, "home")                # nothing installed
        for d in (self.project, self.installed, self.home,
                  os.path.join(self.project, "sub")):
            os.makedirs(d)
        os.chdir(self.project)

    @staticmethod
    def _engine(directory, names=None):
        for name in names or bm.REQUIRED_BINARIES:
            path = os.path.join(directory, bm._binary_name(name))
            with open(path, "w") as fh:
                fh.write("#!/bin/sh\n")
            os.chmod(path, 0o755)

    def _discover(self, path_value):
        """``discover_binary_dir`` with nothing configured and no default or
        bundled engine: only PATH can answer. ``shutil.which`` must not be
        asked at all (it is the function that looks in the current directory)."""
        with mock.patch.dict(os.environ, {"PATH": path_value}), \
                mock.patch.object(bm, "QgsSettings") as settings, \
                mock.patch.object(bm, "DEFAULT_INSTALL_DIR", os.path.join(self.home, ".aether", "bin")), \
                mock.patch.object(bm, "_plugin_bin_dir", return_value=os.path.join(self.home, "plugin-bin")), \
                mock.patch.object(bm.shutil, "which",
                                  side_effect=AssertionError("shutil.which searches the current directory on Windows")):
            settings.return_value.value.return_value = None
            os.environ.pop("AETHER_BIN_DIR", None)
            return bm.discover_binary_dir()

    def test_an_engine_in_the_current_directory_is_not_found(self):
        self._engine(self.project)
        self._engine(os.path.join(self.project, "sub"))
        sep = os.pathsep
        for path_value in (
            "",                                   # nothing on PATH at all
            ".",                                  # the current directory, by name
            sep.join(["", "/usr/bin"]),           # an empty entry means "here"
            sep.join(["/usr/bin", ""]),
            sep.join(["/usr/bin", "."]),
            "." + os.sep,
            '"."',                                # quoted, as Windows PATHs sometimes are
            " . ",
            "sub",                                # relative: below the current directory
            "." + os.sep + "sub",
            "sub" + os.sep + "..",
            os.path.basename(self.project) + os.sep + ".." + os.sep + os.path.basename(self.project),
        ):
            with self.subTest(PATH=path_value):
                self.assertIsNone(self._discover(path_value))
                with mock.patch.dict(os.environ, {"PATH": path_value}):
                    self.assertIsNone(bm._which(bm._binary_name("aether_core")))
                    with mock.patch.object(bm, "discover_binary_dir", return_value=None):
                        with self.assertRaises(RuntimeError):
                            bm.find_binary("aether_core")

    def test_shutil_which_would_have_found_it(self):
        """The reason for the rule, shown on this OS: with "." on PATH the
        standard lookup returns the planted file (on Windows it does so with
        any PATH)."""
        self._engine(self.project)
        with mock.patch.dict(os.environ, {"PATH": "."}):
            self.assertIsNotNone(bm.shutil.which(bm._binary_name("aether_core")))
            self.assertIsNone(bm._which(bm._binary_name("aether_core")))

    def test_an_installed_engine_on_path_is_still_found(self):
        self._engine(self.installed)
        self.assertEqual(self._discover(self.installed), self.installed)
        with mock.patch.dict(os.environ, {"PATH": self.installed}):
            found = bm._which(bm._binary_name("aether_export"))
        self.assertEqual(found, os.path.join(self.installed, bm._binary_name("aether_export")))
        self.assertTrue(os.path.isabs(found))
        # Quoted, with a trailing separator, after other entries: still that folder.
        for path_value in ('"%s"' % self.installed, self.installed + os.sep,
                           os.pathsep.join(["/nonexistent/bin", self.installed])):
            with self.subTest(PATH=path_value):
                self.assertEqual(self._discover(path_value), self.installed)

    def test_a_planted_engine_does_not_hide_the_installed_one(self):
        self._engine(self.project)
        self._engine(self.installed)
        path_value = os.pathsep.join([".", "", "sub" + os.sep + "..", self.installed])
        self.assertEqual(self._discover(path_value), self.installed)
        with mock.patch.dict(os.environ, {"PATH": path_value}), \
                mock.patch.object(bm, "discover_binary_dir", return_value=None):
            self.assertEqual(
                bm.find_binary("aether_core"),
                os.path.join(self.installed, bm._binary_name("aether_core")))

    def test_a_folder_named_on_path_counts_even_when_it_is_the_current_one(self):
        """PATH entries written out in full are the user's (or the system's)
        choice: a developer who starts QGIS from the build folder that is on
        PATH still gets that engine. Only the implicit lookup is gone."""
        self._engine(self.installed)
        os.chdir(self.installed)
        self.assertEqual(self._discover(self.installed), self.installed)

    def test_windows_entry_without_a_drive_is_skipped(self):
        """``\\tools`` on Windows means "on the current drive", which is the
        share a project was opened from."""
        self._engine(self.installed)
        with mock.patch.object(bm.os, "name", "nt"), \
                mock.patch.dict(os.environ, {"PATH": self.installed}):
            # A POSIX path has no drive: under the Windows rule it is not fully qualified.
            self.assertIsNone(bm._which(bm._binary_name("aether_core")))
        with mock.patch.dict(os.environ, {"PATH": self.installed}):
            self.assertIsNotNone(bm._which(bm._binary_name("aether_core")))

    @unittest.skipIf(os.name == "nt", "the executable bit is a POSIX notion")
    def test_a_file_that_is_not_executable_is_skipped(self):
        self._engine(self.installed)
        os.chmod(os.path.join(self.installed, bm._binary_name("aether_core")), 0o644)
        with mock.patch.dict(os.environ, {"PATH": self.installed}):
            self.assertIsNone(bm._which(bm._binary_name("aether_core")))


if __name__ == "__main__":
    unittest.main()


class TestBinariesFoundAnnouncedOnce(unittest.TestCase):
    """``discover_binary_dir`` says "Binaries found in …" once per directory
    and session — the lookup runs before every engine launch and progress
    poll, and one line per call put sixty of them into an hour's log."""

    def setUp(self):
        bm._announced_dirs.clear()
        self.addCleanup(bm._announced_dirs.clear)

    def test_one_line_per_directory(self):
        with tempfile.TemporaryDirectory() as d:
            for name in bm.REQUIRED_BINARIES:
                path = os.path.join(d, bm._binary_name(name))
                with open(path, "w") as fh:
                    fh.write("")
                os.chmod(path, 0o755)
            logged = []
            with mock.patch.dict(os.environ, {"AETHER_BIN_DIR": d}), \
                    mock.patch.object(bm.QgsMessageLog, "logMessage",
                                      side_effect=lambda *a, **k: logged.append(a[0])), \
                    mock.patch.object(bm, "QgsSettings") as settings:
                settings.return_value.value.return_value = None
                self.assertEqual(bm.discover_binary_dir(), d)
                self.assertEqual(bm.discover_binary_dir(), d)
                self.assertEqual(
                    bm.find_binary("aether_core"),
                    os.path.join(d, bm._binary_name("aether_core")))
            self.assertEqual([m for m in logged if "Binaries found" in m],
                             [f"Binaries found in {d}"])


class TestErrorDetails(unittest.TestCase):
    """Run errors: what the user needs first, the technical rest after."""

    def test_round_trip(self):
        msg = bm.with_details("Summary.", "exit 3\nline")
        self.assertEqual(bm.split_details(msg), ("Summary.", "exit 3\nline"))
        self.assertTrue(msg.startswith("Summary."))

    def test_no_details(self):
        self.assertEqual(bm.with_details("Summary.", "  "), "Summary.")
        self.assertEqual(bm.split_details("Old style message"),
                         ("Old style message", ""))

    def test_engine_reason_is_the_last_error_line(self):
        out = "[I:start]\n[E:first]\nnoise\n[E:Out of GPU memory]\n"
        self.assertEqual(bm.engine_error_text(out), "Out of GPU memory")
        self.assertEqual(bm.engine_error_text("no error marker"), "")

    def test_failure_message_leads_with_reason_and_hint(self):
        tail = "[I:loading]\n[E:terrain tile missing]"
        msg = bm.engine_failure_message(
            "aether_core", 1, tail, subject="Site 1",
            hint="\n\nWhat to do: X.", log_path="/c/logs/aether_core.log")
        summary, details = bm.split_details(msg)
        self.assertIn("Site 1", summary)
        self.assertIn("Reason: terrain tile missing", summary)
        self.assertIn("What to do: X.", summary)
        self.assertNotIn("exited with code", summary)
        self.assertIn("aether_core exited with code 1 for Site 1", details)
        self.assertIn("/c/logs/aether_core.log", details)
        self.assertIn("[I:loading]", details)

    def test_failure_without_hint_says_where_the_output_is(self):
        summary, _ = bm.split_details(
            bm.engine_failure_message("aether_core", 1, ""))
        self.assertIn("Log Messages", summary)
        self.assertIsNone(bm.engine_message_action(summary))
