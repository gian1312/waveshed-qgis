"""Engine distribution: manifest signature, host pin, staged install, macOS prep,
update check and the notices that point the user at Settings.

The signing helper below is test-only (the plugin verifies, never signs); it is
itself pinned against RFC 8032 test vector 1, so a broken helper cannot make the
signature tests pass by construction.
"""

import conftest  # noqa: F401 — installs QGIS/PyQt stubs into sys.modules

import base64
import hashlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
import zipfile
from unittest import mock

from qgis.core import QgsSettings

from waveshed.core import binary_manager as bm
from waveshed.core import ed25519

# --------------------------------------------------------------------------
# Test-only Ed25519 signer (RFC 8032), checked against vector 1 below.
# --------------------------------------------------------------------------

RFC1_SECRET = bytes.fromhex(
    "9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60")
RFC1_PUBLIC = bytes.fromhex(
    "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a")
RFC1_SIG = bytes.fromhex(
    "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e065224901555"
    "fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b")


def _compress(p):
    zinv = pow(p[2], ed25519._P - 2, ed25519._P)
    x, y = p[0] * zinv % ed25519._P, p[1] * zinv % ed25519._P
    return int.to_bytes(y | ((x & 1) << 255), 32, "little")


def _expand(seed):
    h = hashlib.sha512(seed).digest()
    a = int.from_bytes(h[:32], "little")
    a &= (1 << 254) - 8
    a |= 1 << 254
    return a, h[32:]


def _public(seed):
    return _compress(ed25519._pt_mul(_expand(seed)[0], ed25519._G))


def _sign(seed, msg):
    a, prefix = _expand(seed)
    pub = _compress(ed25519._pt_mul(a, ed25519._G))
    r = ed25519._h_modq(prefix + msg)
    rs = _compress(ed25519._pt_mul(r, ed25519._G))
    s = (r + ed25519._h_modq(rs + pub + msg) * a) % ed25519._Q
    return rs + int.to_bytes(s, 32, "little")


SEED = hashlib.sha256(b"waveshed test manifest key").digest()
PUB_HEX = _public(SEED).hex()
OTHER_SEED = hashlib.sha256(b"someone else").digest()


class TestEd25519(unittest.TestCase):
    def test_rfc8032_vector_1_verifies(self):
        self.assertTrue(ed25519.verify(RFC1_PUBLIC, b"", RFC1_SIG))

    def test_test_signer_reproduces_vector_1(self):
        self.assertEqual(_public(RFC1_SECRET), RFC1_PUBLIC)
        self.assertEqual(_sign(RFC1_SECRET, b""), RFC1_SIG)

    def test_tampered_message_signature_and_key_fail(self):
        self.assertFalse(ed25519.verify(RFC1_PUBLIC, b"x", RFC1_SIG))
        bad = bytearray(RFC1_SIG)
        bad[5] ^= 1
        self.assertFalse(ed25519.verify(RFC1_PUBLIC, b"", bytes(bad)))
        self.assertFalse(ed25519.verify(_public(SEED), b"", RFC1_SIG))

    def test_wrong_lengths_and_non_canonical_s_fail(self):
        self.assertFalse(ed25519.verify(RFC1_PUBLIC[:31], b"", RFC1_SIG))
        self.assertFalse(ed25519.verify(RFC1_PUBLIC, b"", RFC1_SIG[:63]))
        s_too_big = RFC1_SIG[:32] + int.to_bytes(ed25519._Q, 32, "little")
        self.assertFalse(ed25519.verify(RFC1_PUBLIC, b"", s_too_big))


# --------------------------------------------------------------------------
# Manifest signature
# --------------------------------------------------------------------------

def _manifest(version="0.4.8"):
    return {
        "schema_version": 1, "version": version,
        "assets": [{"platform": "linux", "arch": "x64",
                    "url": f"https://releases.waveshed.io/v{version}/a.zip",
                    "sha256": "ab" * 32, "size_bytes": 1}],
    }


def _raw(manifest):
    return (json.dumps(manifest, indent=2) + "\n").encode("utf-8")


def _sig_doc(raw, seed=SEED, context="waveshed-manifest-v1"):
    sig = _sign(seed, bm.MANIFEST_SIG_CONTEXT + raw)
    return json.dumps({"alg": "ed25519", "context": context,
                       "public_key": _public(seed).hex(),
                       "signature": base64.b64encode(sig).decode()}).encode()


class _Fetch:
    """Fake HTTP: url -> (status, body, error)."""

    def __init__(self, routes):
        self.routes = routes
        self.urls = []

    def __call__(self, url):
        self.urls.append(url)
        return self.routes.get(url, (None, b"", "connection refused"))


def _sig_url(version):
    return bm.MANIFEST_SIG_URL.format(version=version)


class TestManifestSignature(unittest.TestCase):
    def test_valid_signature_by_trusted_key_is_accepted(self):
        m = _manifest()
        raw = _raw(m)
        fetch = _Fetch({_sig_url("0.4.8"): (200, _sig_doc(raw), "")})
        self.assertEqual(bm.verify_manifest_signature(raw, m, [PUB_HEX], fetch), "signed")
        self.assertEqual(fetch.urls,
                         ["https://releases.waveshed.io/manifests/v0.4.8/latest.json.sig"])

    def test_a_single_changed_byte_is_refused(self):
        m = _manifest()
        raw = _raw(m)
        fetch = _Fetch({_sig_url("0.4.8"): (200, _sig_doc(raw), "")})
        with self.assertRaisesRegex(RuntimeError, "does not match"):
            bm.verify_manifest_signature(raw + b" ", m, [PUB_HEX], fetch)

    def test_untrusted_key_is_refused(self):
        m = _manifest()
        raw = _raw(m)
        fetch = _Fetch({_sig_url("0.4.8"): (200, _sig_doc(raw, OTHER_SEED), "")})
        with self.assertRaisesRegex(RuntimeError, "does not trust"):
            bm.verify_manifest_signature(raw, m, [PUB_HEX], fetch)

    def test_no_trusted_keys_refuses_every_signed_manifest(self):
        m = _manifest()
        raw = _raw(m)
        fetch = _Fetch({_sig_url("0.4.8"): (200, _sig_doc(raw), "")})
        with self.assertRaisesRegex(RuntimeError, "does not trust"):
            bm.verify_manifest_signature(raw, m, [], fetch)

    def test_malformed_signature_files_are_refused(self):
        m = _manifest()
        raw = _raw(m)
        bodies = [b"not json", b"[]", _sig_doc(raw, context="other"),
                  json.dumps({"alg": "ed25519", "context": "waveshed-manifest-v1",
                              "public_key": PUB_HEX, "signature": "@@"}).encode()]
        for body in bodies:
            fetch = _Fetch({_sig_url("0.4.8"): (200, body, "")})
            with self.assertRaisesRegex(RuntimeError, "malformed"):
                bm.verify_manifest_signature(raw, m, [PUB_HEX], fetch)

    def test_missing_signature_is_refused_whatever_version_the_manifest_names(self):
        # The pre-signing grace rule (<= 0.4.7, removed 2026-12-05) read the
        # version from the manifest itself: whoever could write the manifest
        # named 0.4.7, served no .sig and chose the archive and its SHA-256.
        for version in ("0.0.1", "0.4.7", "0.4.8", "9.9.9"):
            m = _manifest(version)
            fetch = _Fetch({_sig_url(version): (404, b"", "Not Found")})
            with self.assertRaisesRegex(RuntimeError, "no signature"):
                bm.verify_manifest_signature(_raw(m), m, [PUB_HEX], fetch)
            self.assertEqual(fetch.urls, [_sig_url(version)])

    def test_fetch_manifest_refuses_an_unsigned_old_version(self):
        m = _manifest("0.4.7")
        routes = {bm.MANIFEST_URL: (200, _raw(m), ""),
                  _sig_url("0.4.7"): (404, b"", "Not Found")}
        with mock.patch("waveshed.core.release_keys.MANIFEST_PUBLIC_KEYS", (PUB_HEX,)):
            with self.assertRaisesRegex(RuntimeError, "no signature"):
                bm.fetch_manifest(fetch=_Fetch(routes))

    def test_network_error_on_the_signature_refuses_with_try_again(self):
        m = _manifest()
        with self.assertRaisesRegex(RuntimeError, "try again"):
            bm.verify_manifest_signature(_raw(m), m, [PUB_HEX], _Fetch({}))

    def test_a_non_semver_version_never_reaches_the_network(self):
        for version in ("0.4.8/../../x", "latest", "", "1.2"):
            m = _manifest()
            m["version"] = version
            fetch = _Fetch({})
            with self.assertRaisesRegex(RuntimeError, "X.Y.Z"):
                bm.verify_manifest_signature(_raw(m), m, [PUB_HEX], fetch)
            self.assertEqual(fetch.urls, [])

    def test_fetch_manifest_checks_the_exact_bytes_it_received(self):
        m = _manifest()
        raw = _raw(m)
        routes = {bm.MANIFEST_URL: (200, raw, ""),
                  _sig_url("0.4.8"): (200, _sig_doc(raw), "")}
        with mock.patch("waveshed.core.release_keys.MANIFEST_PUBLIC_KEYS", (PUB_HEX,)):
            self.assertEqual(bm.fetch_manifest(fetch=_Fetch(routes))["version"], "0.4.8")
            # Same JSON, different bytes (re-serialised): the signature no longer holds.
            routes[bm.MANIFEST_URL] = (200, json.dumps(m).encode(), "")
            with self.assertRaisesRegex(RuntimeError, "does not match"):
                bm.fetch_manifest(fetch=_Fetch(routes))

    def test_fetch_manifest_network_failure(self):
        with self.assertRaisesRegex(RuntimeError, "Failed to fetch"):
            bm.fetch_manifest(fetch=_Fetch({}))


# --------------------------------------------------------------------------
# Staged install
# --------------------------------------------------------------------------

def _engine_zip(path, version="0.4.8", names=bm.REQUIRED_BINARIES, extra=None):
    script = f"#!/bin/sh\necho 'aether_core {version}'\n"
    with zipfile.ZipFile(path, "w") as zf:
        for name in names:
            body = script if name == "aether_core" else f"#!/bin/sh\necho '{name} 1.0.0'\n"
            zf.writestr(name + bm._EXE_SUFFIX, body)
        for arc, body in (extra or {}).items():
            zf.writestr(arc, body)
    with open(path, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


@unittest.skipIf(os.name == "nt", "fake engines are POSIX shell scripts")
class TestStagedInstall(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.target = os.path.join(self.tmp, "bin")
        os.makedirs(self.target)
        self.zip = os.path.join(self.tmp, "src.zip")
        p = mock.patch.object(QgsSettings, "_store", {})
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(bm, "check_prerequisites", return_value=[])
        p.start()
        self.addCleanup(p.stop)

    def _old_install(self):
        for name in bm.REQUIRED_BINARIES:
            with open(os.path.join(self.target, name), "w") as fh:
                fh.write("OLD " + name)
        with open(os.path.join(self.target, "license.key"), "w") as fh:
            fh.write("KEY")

    def _snapshot(self):
        out = {}
        for root, _d, files in os.walk(self.target):
            for f in files:
                p = os.path.join(root, f)
                with open(p, "rb") as fh:
                    out[os.path.relpath(p, self.target)] = fh.read()
        return out

    def _install(self, sha, version="0.4.8", url=None):
        def fake_download(u, dest, progress_cb=None):
            shutil.copyfile(self.zip, dest)
        asset = {"url": url or f"https://releases.waveshed.io/v{version}/a.zip",
                 "sha256": sha}
        with mock.patch.object(bm, "_download_to_file", side_effect=fake_download):
            return bm.download_engine({"version": version}, asset, target_dir=self.target)

    def test_update_swaps_in_new_binaries_and_keeps_other_files(self):
        self._old_install()
        sha = _engine_zip(self.zip, extra={"THIRD_PARTY/NOTICE.txt": "n"})
        self.assertEqual(self._install(sha), self.target)
        snap = self._snapshot()
        self.assertIn(b"aether_core 0.4.8", snap["aether_core"])
        self.assertEqual(snap["license.key"], b"KEY")
        self.assertIn(os.path.join("THIRD_PARTY", "NOTICE.txt"), snap)
        self.assertTrue(os.stat(os.path.join(self.target, "aether_core")).st_mode & stat.S_IXUSR)
        leftovers = [f for f in os.listdir(self.target)
                     if f.startswith(bm.STAGING_PREFIX) or bm.BACKUP_INFIX in f]
        self.assertEqual(leftovers, [])
        self.assertEqual(QgsSettings().value("waveshed/installed_engine_version"), "0.4.8")
        self.assertEqual(QgsSettings().value("waveshed/binary_dir"), self.target)

    def _assert_untouched(self, before):
        self.assertEqual(self._snapshot(), before)
        self.assertEqual(os.listdir(self.target).__len__(), len(before))
        self.assertIsNone(QgsSettings().value("waveshed/installed_engine_version"))

    def test_version_mismatch_leaves_the_old_install_intact(self):
        self._old_install()
        before = self._snapshot()
        sha = _engine_zip(self.zip, version="0.4.6")
        with self.assertRaisesRegex(RuntimeError, "promised 0.4.8"):
            self._install(sha)
        self._assert_untouched(before)

    def test_incomplete_archive_leaves_the_old_install_intact(self):
        self._old_install()
        before = self._snapshot()
        sha = _engine_zip(self.zip, names=("aether_core", "aether_export"))
        with self.assertRaisesRegex(RuntimeError, "aether_converter"):
            self._install(sha)
        self._assert_untouched(before)

    def test_engine_that_cannot_run_is_not_installed(self):
        self._old_install()
        before = self._snapshot()
        with zipfile.ZipFile(self.zip, "w") as zf:
            for name in bm.REQUIRED_BINARIES:
                zf.writestr(name, "#!/bin/sh\nexit 3\n")
        with open(self.zip, "rb") as fh:
            sha = hashlib.sha256(fh.read()).hexdigest()
        with self.assertRaisesRegex(RuntimeError, "did not answer --version"):
            self._install(sha)
        self._assert_untouched(before)

    def test_failure_during_the_swap_rolls_back(self):
        self._old_install()
        before = self._snapshot()
        sha = _engine_zip(self.zip)
        real_replace = os.replace
        calls = {"n": 0}

        def flaky_replace(src, dst):
            if bm.STAGING_PREFIX in str(src):
                calls["n"] += 1
                if calls["n"] == 2:
                    raise PermissionError("simulated lock")
            return real_replace(src, dst)

        with mock.patch.object(bm.os, "replace", side_effect=flaky_replace):
            with self.assertRaisesRegex(RuntimeError, "previous engine was restored"):
                self._install(sha)
        self._assert_untouched(before)

    def test_archive_from_another_host_is_refused_before_download(self):
        sha = _engine_zip(self.zip)
        with mock.patch.object(bm, "_download_to_file") as dl:
            with self.assertRaisesRegex(RuntimeError, "only accepted from"):
                bm.download_engine({"version": "0.4.8"},
                                   {"url": "https://evil.example/a.zip", "sha256": sha},
                                   target_dir=self.target)
            dl.assert_not_called()

    def test_windows_locked_binary_is_refused_untouched(self):
        self._old_install()
        before = self._snapshot()
        staging = tempfile.mkdtemp(dir=self.target, prefix=bm.STAGING_PREFIX)
        with open(os.path.join(staging, "aether_core"), "w") as fh:
            fh.write("NEW")
        real_open = open

        def locked_open(path, mode="r", *a, **kw):
            if mode == "r+b" and str(path).endswith("aether_core"):
                raise PermissionError(32, "being used by another process")
            return real_open(path, mode, *a, **kw)

        with mock.patch.object(bm.platform, "system", return_value="Windows"), \
                mock.patch("builtins.open", side_effect=locked_open):
            with self.assertRaisesRegex(RuntimeError, "in use"):
                bm._install_staged(staging, self.target)
        shutil.rmtree(staging)
        self.assertEqual(self._snapshot(), before)

    def test_stale_backups_and_staging_dirs_are_cleaned_up(self):
        os.makedirs(os.path.join(self.target, bm.STAGING_PREFIX + "x"))
        stale = os.path.join(self.target, "aether_core" + bm.BACKUP_INFIX + "dead")
        with open(stale, "w") as fh:
            fh.write("x")
        bm._cleanup_stale_backups(self.target)
        self.assertEqual(os.listdir(self.target), [])


# --------------------------------------------------------------------------
# macOS preparation and hints
# --------------------------------------------------------------------------

class TestMacosPreparation(unittest.TestCase):
    def test_darwin_sets_exec_bit_and_clears_quarantine(self):
        with tempfile.TemporaryDirectory() as d:
            for name in bm.REQUIRED_BINARIES:
                with open(os.path.join(d, name), "w") as fh:
                    fh.write("x")
                os.chmod(os.path.join(d, name), 0o644)
            path = os.path.join(d, "aether_core")
            with mock.patch.object(bm.platform, "system", return_value="Darwin"), \
                    mock.patch.object(bm, "_EXE_SUFFIX", ""), \
                    mock.patch.object(bm.subprocess, "run") as run:
                bm.prepare_engine_dir(d)
            run.assert_called_once()
            self.assertEqual(run.call_args.args[0], ["/usr/bin/xattr", "-cr", d])
            self.assertTrue(os.stat(path).st_mode & stat.S_IXUSR)

    def test_darwin_leaves_a_folder_that_is_not_an_engine_alone(self):
        """Audit A8: Browse hands over whatever folder was picked, and
        ``xattr -cr`` is recursive. A folder without the whole engine (a slip
        to Downloads, a half-unpacked archive) is not touched at all."""
        with tempfile.TemporaryDirectory() as d:
            other = os.path.join(d, "installer.dmg")
            partial = os.path.join(d, "aether_core")
            for path in (other, partial):
                with open(path, "w") as fh:
                    fh.write("x")
                os.chmod(path, 0o644)
            with mock.patch.object(bm.platform, "system", return_value="Darwin"), \
                    mock.patch.object(bm, "_EXE_SUFFIX", ""), \
                    mock.patch.object(bm.subprocess, "run") as run:
                bm.prepare_engine_dir(d)
            run.assert_not_called()
            self.assertFalse(os.stat(partial).st_mode & stat.S_IXUSR)

    def test_other_platforms_and_missing_dirs_do_nothing(self):
        with mock.patch.object(bm.subprocess, "run") as run:
            with mock.patch.object(bm.platform, "system", return_value="Linux"):
                bm.prepare_engine_dir("/tmp")
            with mock.patch.object(bm.platform, "system", return_value="Darwin"):
                bm.prepare_engine_dir("/no/such/dir")
                bm.prepare_engine_dir(None)
        run.assert_not_called()

    def test_probe_prepares_the_dir_before_launching(self):
        order = []
        with mock.patch.object(bm.platform, "system", return_value="Darwin"), \
                mock.patch.object(bm, "discover_binary_dir", return_value="/x"), \
                mock.patch.object(bm, "prepare_engine_dir",
                                  side_effect=lambda d: order.append(("prep", d))), \
                mock.patch.object(bm.subprocess, "run",
                                  side_effect=lambda *a, **k: order.append("run") or
                                  mock.Mock(returncode=0, stdout="aether_core 0.4.8\n")):
            self.assertEqual(bm.probe_engine_version("/x"), "0.4.8")
        self.assertEqual(order, [("prep", "/x"), "run"])

    def test_a_binary_outside_the_engine_dir_is_probed_as_it_is(self):
        """macOS: only THE engine directory (discover_binary_dir) is prepared.
        A converter found on PATH — Homebrew, a cargo target dir — is probed
        untouched: `xattr -cr` would run over that whole directory."""
        bm._VERSION_CACHE.clear()
        self.addCleanup(bm._VERSION_CACHE.clear)
        ok = mock.Mock(returncode=0, stdout="aether_converter 0.2.7\n", stderr="")
        with tempfile.TemporaryDirectory() as root:
            engine = os.path.join(root, "engine")
            brew = os.path.join(root, "homebrew", "bin")
            exes = {}
            for d in (engine, brew):
                os.makedirs(d)
                exes[d] = os.path.join(d, "aether_converter")
                with open(exes[d], "w") as fh:
                    fh.write("x")
            for engine_dir in (engine, None):
                with self.subTest(engine_dir=engine_dir):
                    bm._VERSION_CACHE.clear()
                    with mock.patch.object(bm.platform, "system", return_value="Darwin"), \
                            mock.patch.object(bm, "discover_binary_dir",
                                              return_value=engine_dir), \
                            mock.patch.object(bm, "prepare_engine_dir") as prep, \
                            mock.patch.object(bm.subprocess, "run", return_value=ok) as run:
                        self.assertEqual(bm.probe_converter_version(exes[brew]), "0.2.7")
                        bm.probe_engine_version(brew)
                    prep.assert_not_called()
                    self.assertEqual(run.call_args_list[0].args[0],
                                     [exes[brew], "--version"], "probed all the same")
            # The engine directory itself still is prepared (also as a path
            # spelled differently).
            with mock.patch.object(bm.platform, "system", return_value="Darwin"), \
                    mock.patch.object(bm, "discover_binary_dir", return_value=engine),\
                    mock.patch.object(bm, "prepare_engine_dir") as prep, \
                    mock.patch.object(bm.subprocess, "run", return_value=ok):
                bm.probe_converter_version(
                    os.path.join(root, "engine", ".", "aether_converter"))
            prep.assert_called_once()
            self.assertTrue(bm._same_dir(prep.call_args.args[0], engine))

    def test_engine_launches_open_no_console_window_on_windows(self):
        """QGIS is a GUI process: a console program it starts gets a console
        window of its own unless told not to — every ``--version`` probe
        flashed one. All binary_manager launches (the probe, the staged
        engine's ``--version``, ``--fingerprint``) pass CREATE_NO_WINDOW on
        Windows (``sys.platform``) and close stdin; 0 elsewhere."""
        bm._VERSION_CACHE.clear()
        self.addCleanup(bm._VERSION_CACHE.clear)
        def run(argv, **kw):
            name = os.path.basename(argv[0])
            out = ("ab" * 32 if argv[-1] == "--fingerprint"
                   else f"{name} {'0.2.7' if name == 'aether_converter' else '0.4.8'}")
            return mock.Mock(returncode=0, stdout=out + "\n", stderr="")
        for plat, flags in (("win32", 0x08000000), ("linux", 0), ("darwin", 0)):
            with self.subTest(plat), tempfile.TemporaryDirectory() as d:
                bm._VERSION_CACHE.clear()
                with mock.patch.object(sys, "platform", plat), \
                        mock.patch.object(bm.platform, "system", return_value="Linux"), \
                        mock.patch.object(bm, "find_binary",
                                          return_value=os.path.join(d, "aether_core")), \
                        mock.patch.object(bm.subprocess, "run", side_effect=run) as spy:
                    self.assertEqual(bm.probe_converter_version(
                        os.path.join(d, "aether_converter")), "0.2.7")
                    bm._verify_staged_version(d, "0.4.8")
                    self.assertEqual(bm.read_machine_fingerprint(), "ab" * 32)
                self.assertEqual(len(spy.call_args_list), 3)
                for call in spy.call_args_list:
                    self.assertEqual(call.kwargs.get("creationflags"), flags, call)
                    self.assertIs(call.kwargs.get("stdin"), subprocess.DEVNULL, call)

    def test_probe_failures_are_logged_not_silent(self):
        cases = [
            (subprocess.TimeoutExpired(["aether_core"], 5), "did not answer within 5 s"),
            (OSError("Access is denied"), "could not be started"),
            (mock.Mock(returncode=3, stdout="", stderr="licence trouble"), "exit 3): licence trouble"),
            (mock.Mock(returncode=0, stdout="banner only\n", stderr=""), "no version line"),
        ]
        for outcome, needle in cases:
            logged = []
            run = {"side_effect": outcome} if isinstance(outcome, BaseException) else {"return_value": outcome}
            with mock.patch.object(bm, "prepare_engine_dir"), \
                    mock.patch.object(bm.subprocess, "run", **run), \
                    mock.patch.object(bm.QgsMessageLog, "logMessage",
                                      side_effect=lambda m, *a, **k: logged.append(m)):
                self.assertIsNone(bm.probe_engine_version("/x"))
            self.assertTrue(any(needle in m for m in logged), (needle, logged))

    def test_gatekeeper_kill_gets_the_xattr_command(self):
        with mock.patch.object(bm.platform, "system", return_value="Darwin"):
            hint = bm.engine_error_hint("zsh: killed: 9  aether_core")
            self.assertIn('xattr -cr "', hint)
            self.assertEqual(bm.macos_launch_hint("ordinary failure", "/b"), "")
            self.assertIn('xattr -cr "/b"', bm.macos_launch_hint("", "/b", force=True))
    def test_sigkill_after_output_is_memory_not_gatekeeper(self):
        ran = "[Core] tile grid\n[P:40] Wedge 3/8"
        with mock.patch.object(bm.platform, "system", return_value="Darwin"):
            for rc in (-9, 137):
                hint = bm.engine_error_hint(ran, rc)
                self.assertIn("out of memory", hint)
                self.assertIn("Activity Monitor", hint)
                self.assertNotIn("xattr", hint)
            # killed at launch, no engine output -> still Gatekeeper
            self.assertIn("xattr", bm.engine_error_hint("zsh: killed: 9  aether_core", -9))
            self.assertIn("xattr", bm.engine_error_hint("", -9))
            # quarantine text wins even after output
            self.assertIn("xattr", bm.engine_error_hint(ran + "\nquarantine", -9))
            # an ordinary failure is neither
            self.assertEqual(bm.engine_error_hint(ran, 1), "")
        with mock.patch.object(bm.platform, "system", return_value="Linux"):
            self.assertEqual(bm.engine_error_hint(ran, -9), "")

    def test_gatekeeper_kill_linux_is_silent(self):
        with mock.patch.object(bm.platform, "system", return_value="Linux"):
            self.assertEqual(bm.macos_launch_hint("killed: 9", "/b", force=True), "")


class TestEngineMessageAction(unittest.TestCase):
    def test_existing_messages_map_to_the_right_button(self):
        with mock.patch.object(bm, "read_engine_version", return_value="0.4.2"), \
                mock.patch.object(bm, "find_binary", return_value="/x/aether_core"):
            with self.assertRaises(bm.EngineTooOldError) as ctx:
                bm.check_engine_for_job(90)
        self.assertEqual(bm.engine_message_action(str(ctx.exception)), "update")
        self.assertEqual(bm.engine_message_action(
            bm.engine_error_hint("[E:Unsupported resolution 90m]")), "update")
        with mock.patch.object(bm, "missing_binaries", return_value=["aether_core"]):
            self.assertEqual(bm.engine_message_action(bm.binaries_warning()), "install")
        self.assertIsNone(bm.engine_message_action("Terrain download failed"))


# --------------------------------------------------------------------------
# Update check
# --------------------------------------------------------------------------

class TestUpdateCheck(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(QgsSettings, "_store", {})
        p.start()
        self.addCleanup(p.stop)

    def _check(self, installed, available="0.4.8"):
        with mock.patch.object(bm, "discover_binary_dir", return_value="/e"), \
                mock.patch.object(bm, "probe_engine_version", return_value=installed), \
                mock.patch.object(bm, "fetch_manifest", return_value=_manifest(available)):
            return bm.check_for_engine_update()

    def test_newer_release_is_reported_once(self):
        info = self._check("0.4.7")
        self.assertTrue(info.update_available)
        self.assertTrue(bm.should_notify_update(info))
        bm.mark_update_notified(info.available)
        self.assertFalse(bm.should_notify_update(info))
        self.assertTrue(bm.should_notify_update(self._check("0.4.7", "0.4.9")))

    def test_same_or_older_release_is_not_an_update(self):
        self.assertFalse(self._check("0.4.8").update_available)
        self.assertFalse(self._check("0.5.0").update_available)

    def test_unknown_installed_version_falls_back_then_counts_as_old(self):
        QgsSettings().setValue("waveshed/installed_engine_version", "0.4.8")
        QgsSettings().setValue("waveshed/binary_dir", "/elsewhere")
        # Recorded for another directory: not evidence about /e.
        self.assertTrue(self._check(None).update_available)
        QgsSettings().setValue("waveshed/binary_dir", "/e")
        self.assertFalse(self._check(None).update_available)
        QgsSettings._store.clear()
        info = self._check(None)
        self.assertIsNone(info.installed)
        self.assertTrue(info.update_available)

    def test_no_engine_means_no_update_check(self):
        with mock.patch.object(bm, "discover_binary_dir", return_value=None), \
                mock.patch.object(bm, "fetch_manifest") as fm:
            self.assertIsNone(bm.check_for_engine_update())
        fm.assert_not_called()

    def test_auto_check_setting(self):
        self.assertTrue(bm.auto_update_check_enabled())
        for off in (False, "false", "0"):
            QgsSettings().setValue(bm.UPDATE_CHECK_KEY, off)
            self.assertFalse(bm.auto_update_check_enabled())
        QgsSettings().setValue(bm.UPDATE_CHECK_KEY, "true")
        self.assertTrue(bm.auto_update_check_enabled())


# --------------------------------------------------------------------------
# Notices (first run, update, run errors)
# --------------------------------------------------------------------------

from waveshed.gui import engine_notices as en  # noqa: E402


class _Bar:
    def __init__(self):
        self.pushed = []

    def createMessage(self, title, text):
        widget = mock.Mock()
        widget.text = text
        return widget

    def pushWidget(self, widget, level, duration):
        self.pushed.append(widget)


class _Button:
    instances = []

    def __init__(self, parent=None):
        self.text = None
        self.slots = []
        self.clicked = mock.Mock()
        self.clicked.connect.side_effect = self.slots.append
        _Button.instances.append(self)

    def setText(self, t):
        self.text = t


class TestEngineNotices(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(QgsSettings, "_store", {})
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(en, "QPushButton", _Button)
        p.start()
        self.addCleanup(p.stop)
        _Button.instances.clear()
        self.bar = _Bar()
        self.iface = mock.Mock()
        self.iface.messageBar.return_value = self.bar
        self.opened = []
        self.notices = en.EngineNotices(self.iface, self.opened.append)

    def test_first_run_without_engine_points_at_settings_and_downloads_nothing(self):
        with mock.patch.object(bm, "discover_binary_dir", return_value=None), \
                mock.patch.object(bm, "download_engine") as dl, \
                mock.patch.object(en, "_UpdateCheckThread") as thread:
            self.notices.run_startup_checks()
        self.assertEqual(len(self.bar.pushed), 1)
        self.assertIn("needs the free Aether engine", self.bar.pushed[0].text)
        self.assertIn("Download Binaries", self.bar.pushed[0].text)
        self.assertEqual(_Button.instances[0].text, "Download engine")
        _Button.instances[0].slots[0]()
        # Settings + the download flow, which asks for EULA consent itself.
        self.assertEqual(self.opened, [True])
        dl.assert_not_called()
        thread.assert_not_called()

    def test_installed_engine_starts_the_update_check_unless_disabled(self):
        with mock.patch.object(bm, "discover_binary_dir", return_value="/e"), \
                mock.patch.object(en.api_key, "key_problem", return_value=None), \
                mock.patch.object(en.threading, "Thread"), \
                mock.patch.object(en, "_UpdateCheckThread") as thread:
            self.notices.run_startup_checks()
            thread.return_value.start.assert_called_once()
            thread.reset_mock()
            QgsSettings().setValue(bm.UPDATE_CHECK_KEY, False)
            self.notices.run_startup_checks()
            thread.assert_not_called()
        self.assertEqual(self.bar.pushed, [])

    def test_start_schedules_once_and_never_runs_inline(self):
        with mock.patch.object(en, "QTimer") as timer, \
                mock.patch.object(self.notices, "run_startup_checks") as run:
            self.notices.start()
            self.notices.start()
        timer.singleShot.assert_called_once()
        run.assert_not_called()

    def test_update_notice_once_per_release_and_button_starts_download_flow(self):
        info = bm.EngineUpdateInfo("0.4.7", "0.4.8", True, {})
        self.notices.on_update_info(info)
        self.notices.on_update_info(info)
        self.assertEqual(len(self.bar.pushed), 1)
        self.assertIn("0.4.8 is available", self.bar.pushed[0].text)
        self.assertEqual(_Button.instances[0].text, "Update")
        _Button.instances[0].slots[0]()
        self.assertEqual(self.opened, [True])
        self.notices.on_update_info(None)
        self.notices.on_update_info(bm.EngineUpdateInfo("0.4.8", "0.4.8", False, {}))
        self.assertEqual(len(self.bar.pushed), 1)


class _Host:
    def __init__(self):
        self.calls = []

    def parent(self):
        return None

    def show_engine_settings(self, start_download=False):
        self.calls.append(start_download)


class _Child:
    def __init__(self, parent):
        self._parent = parent

    def parent(self):
        return self._parent


class TestShowRunError(unittest.TestCase):
    def _run(self, message, click_go=True, host=True):
        h = _Host()
        widget = _Child(_Child(h) if host else None)
        box = mock.Mock()
        go = object()
        box.addButton.side_effect = lambda *a: go if isinstance(a[0], str) else object()
        box.clickedButton.return_value = go if click_go else None
        with mock.patch.object(en, "QMessageBox") as mb:
            mb.return_value = box
            en.show_run_error(widget, "Analysis Failed", message)
        return h, box, mb

    def test_too_old_engine_offers_update_that_starts_the_download_flow(self):
        h, box, mb = self._run("... Update it via Settings → Download binaries ...")
        self.assertEqual(box.addButton.call_args_list[0].args[0], "Update engine")
        self.assertEqual(h.calls, [True])

    def test_missing_engine_offers_the_download(self):
        h, box, _ = self._run('Open Settings and use "Download Binaries".')
        self.assertEqual(box.addButton.call_args_list[0].args[0], "Download engine")
        self.assertEqual(h.calls, [True])

    def test_summary_first_details_behind_show_details(self):
        msg = bm.with_details("What happened. What to do: Settings \u2192 "
                              "Download binaries, update.",
                              "aether_core exited with code 3\nlast line")
        h, box, _ = self._run(msg)
        box.setText.assert_called_once_with(
            "What happened. What to do: Settings \u2192 Download binaries, update.")
        box.setDetailedText.assert_called_once_with(
            "aether_core exited with code 3\nlast line")

    def test_no_details_no_details_section(self):
        h, box, _ = self._run("Terrain download failed")
        box.setDetailedText.assert_not_called()

    def test_close_does_nothing(self):
        h, _, _ = self._run("Update via Settings → Download binaries", click_go=False)
        self.assertEqual(h.calls, [])

    def test_other_errors_and_hostless_widgets_get_a_plain_box(self):
        for message, host in (("Terrain download failed", True),
                              ("Update via Settings → Download binaries", False)):
            h, box, mb = self._run(message, host=host)
            labels = [c.args[0] for c in box.addButton.call_args_list]
            self.assertFalse(any(isinstance(x, str) for x in labels), labels)
            box.exec.assert_called_once()
            self.assertEqual(h.calls, [])


# --------------------------------------------------------------------------
# Settings dialog / main dialog / plugin wiring
# --------------------------------------------------------------------------

from waveshed.gui.settings_dialog import SettingsDialog  # noqa: E402
from waveshed.gui.main_dialog import AetherMainDialog  # noqa: E402
import qgis.core as _qgis_core  # noqa: E402

if not hasattr(_qgis_core, "QgsApplication"):  # plugin.py imports it; stubs lack it
    _qgis_core.QgsApplication = mock.MagicMock()
import qgis.PyQt.QtWidgets as _qtw  # noqa: E402

if not hasattr(_qtw, "QAction"):  # Qt5 location; the stubs have neither
    _qtw.QAction = mock.MagicMock()
from waveshed.plugin import AetherPlugin  # noqa: E402


class _Label:
    def __init__(self):
        self.text_value = ""
        self.style = ""

    def setText(self, t):
        self.text_value = t

    def setStyleSheet(self, s):
        self.style = s


class _Edit:
    def __init__(self, t=""):
        self.t = t

    def text(self):
        return self.t

    def setText(self, t):
        self.t = t


class TestSettingsDialogEngineVersion(unittest.TestCase):
    def _dlg(self, binary_dir):
        dlg = SettingsDialog.__new__(SettingsDialog)
        dlg._binary_dir_edit = _Edit(binary_dir)
        dlg._engine_version_label = _Label()
        dlg._available_version = None
        dlg._btn_check_update = mock.Mock()
        return dlg

    def test_label_shows_installed_and_latest(self):
        with tempfile.TemporaryDirectory() as d:
            open(os.path.join(d, "aether_core" + bm._EXE_SUFFIX), "w").close()
            dlg = self._dlg(d)
            with mock.patch.object(bm, "probe_engine_version", return_value="0.4.7"):
                dlg._refresh_engine_version()
                self.assertIn("Installed engine: 0.4.7", dlg._engine_version_label.text_value)
                self.assertIn("not checked", dlg._engine_version_label.text_value)
                dlg._on_update_info(_manifest("0.4.8"), {}, "")
                self.assertIn("Latest release: 0.4.8", dlg._engine_version_label.text_value)
                self.assertIn("update available", dlg._engine_version_label.text_value)
                dlg._available_version = "0.4.7"
                dlg._refresh_engine_version()
                self.assertNotIn("update available", dlg._engine_version_label.text_value)

    def test_just_installed_engine_is_not_unknown_when_its_probe_times_out(self):
        """2026-10-06 (Windows): right after Download Binaries the label read
        "Installed engine: unknown / Latest release: 0.4.8 -- update available"."""
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(QgsSettings, "_store", {}):
            open(os.path.join(d, "aether_core" + bm._EXE_SUFFIX), "w").close()
            QgsSettings().setValue("waveshed/binary_dir", d)
            QgsSettings().setValue("waveshed/installed_engine_version", "0.4.8")
            dlg = self._dlg(d)
            dlg._available_version = "0.4.8"
            timeout = subprocess.TimeoutExpired(["aether_core", "--version"], 5)
            with mock.patch.object(bm.subprocess, "run", side_effect=timeout):
                dlg._refresh_engine_version()
            self.assertIn("Installed engine: 0.4.8", dlg._engine_version_label.text_value)
            self.assertNotIn("update available", dlg._engine_version_label.text_value)
            # A directory Waveshed did not install into stays honest.
            with tempfile.TemporaryDirectory() as other:
                open(os.path.join(other, "aether_core" + bm._EXE_SUFFIX), "w").close()
                dlg._binary_dir_edit = _Edit(other)
                with mock.patch.object(bm.subprocess, "run", side_effect=timeout):
                    dlg._refresh_engine_version()
                self.assertIn("Installed engine: unknown", dlg._engine_version_label.text_value)

    def test_start_engine_download_runs_the_consent_flow(self):
        dlg = self._dlg("")
        with mock.patch.object(SettingsDialog, "_download_binaries") as flow:
            dlg.start_engine_download()
        flow.assert_called_once_with()

    def test_browse_and_auto_detect_prepare_the_dir(self):
        dlg = self._dlg("")
        dlg._refresh_binary_status = lambda: None
        with mock.patch.object(bm, "prepare_engine_dir") as prep, \
                mock.patch("waveshed.gui.settings_dialog.QFileDialog") as fd, \
                mock.patch.object(bm, "discover_binary_dir", return_value="/auto"):
            fd.getExistingDirectory.return_value = "/picked"
            dlg._browse_binary_dir()
            dlg._auto_detect_binaries()
        self.assertEqual([c.args[0] for c in prep.call_args_list], ["/picked", "/auto"])


class TestMainDialogAndPluginWiring(unittest.TestCase):
    def test_show_engine_settings_selects_tab_and_optionally_downloads(self):
        dlg = AetherMainDialog.__new__(AetherMainDialog)
        dlg.tabs = mock.Mock()
        dlg.settings_tab = object()
        dlg._settings_widget = mock.Mock()
        dlg.show_engine_settings()
        dlg.tabs.setCurrentWidget.assert_called_with(dlg.settings_tab)
        dlg._settings_widget.start_engine_download.assert_not_called()
        dlg.show_engine_settings(start_download=True)
        dlg._settings_widget.start_engine_download.assert_called_once_with()

    def test_plugin_opens_the_dialog_then_the_settings(self):
        plugin = AetherPlugin(mock.Mock())
        dialog = mock.Mock()

        opened = []

        def fake_open(check_setup=True):
            opened.append(check_setup)
            plugin._main_dialog = dialog

        with mock.patch.object(plugin, "_open_main_dialog", side_effect=fake_open):
            plugin.open_engine_settings(start_download=True)
            plugin.open_key_settings()
        dialog.show_engine_settings.assert_called_once_with(start_download=True)
        dialog.show_key_settings.assert_called_once_with()
        # Already on the way to Settings: no setup dialog on top.
        self.assertEqual(opened, [False, False])



class TestEngineProbeCostIsPaidOnce(unittest.TestCase):
    """Opening and closing the dialog used to launch ``aether_core --version``
    each time on the GUI thread (an antivirus-scanned exe on Windows: 2-3 s of
    freeze per open/close)."""

    def setUp(self):
        bm._VERSION_CACHE.clear()
        self.addCleanup(bm._VERSION_CACHE.clear)

    def _engine_dir(self, d):
        exe = os.path.join(d, "aether_core" + bm._EXE_SUFFIX)
        with open(exe, "w") as fh:
            fh.write("x")
        return exe

    def test_a_binary_that_answered_is_not_launched_again(self):
        with tempfile.TemporaryDirectory() as d:
            self._engine_dir(d)
            ok = mock.Mock(returncode=0, stdout="aether_core 0.4.9\n", stderr="")
            with mock.patch.object(bm, "prepare_engine_dir"), \
                    mock.patch.object(bm.subprocess, "run", return_value=ok) as run:
                self.assertEqual(bm.probe_engine_version(d), "0.4.9")
                self.assertEqual(bm.probe_engine_version(d), "0.4.9")
            self.assertEqual(run.call_count, 1)

    def test_a_replaced_binary_is_probed_again(self):
        with tempfile.TemporaryDirectory() as d:
            exe = self._engine_dir(d)
            answers = [mock.Mock(returncode=0, stdout=f"aether_core {v}\n", stderr="")
                       for v in ("0.4.8", "0.4.9")]
            with mock.patch.object(bm, "prepare_engine_dir"), \
                    mock.patch.object(bm.subprocess, "run", side_effect=answers) as run:
                self.assertEqual(bm.probe_engine_version(d), "0.4.8")
                with open(exe, "w") as fh:   # a download replaces the exe
                    fh.write("new engine")
                self.assertEqual(bm.probe_engine_version(d), "0.4.9")
            self.assertEqual(run.call_count, 2)

    def test_a_failed_probe_is_retried(self):
        with tempfile.TemporaryDirectory() as d:
            self._engine_dir(d)
            timeout = subprocess.TimeoutExpired(["aether_core"], 5)
            ok = mock.Mock(returncode=0, stdout="aether_core 0.4.9\n", stderr="")
            with mock.patch.object(bm, "prepare_engine_dir"), \
                    mock.patch.object(bm.subprocess, "run", side_effect=[timeout, ok]):
                self.assertIsNone(bm.probe_engine_version(d))
                self.assertEqual(bm.probe_engine_version(d), "0.4.9")

    def test_vulkaninfo_runs_once_per_session(self):
        old = bm._VULKAN_ISSUE
        self.addCleanup(setattr, bm, "_VULKAN_ISSUE", old)
        bm._VULKAN_ISSUE = bm._VULKAN_UNCHECKED
        with mock.patch.object(bm.subprocess, "run", side_effect=FileNotFoundError) as run:
            first = bm._vulkan_issue()
            second = bm._vulkan_issue()
        self.assertIn("vulkaninfo not found", first)
        self.assertEqual(first, second)
        self.assertEqual(run.call_count, 1)


class TestSettingsProbesOffTheGuiThread(unittest.TestCase):
    def _dlg(self, binary_dir):
        dlg = SettingsDialog.__new__(SettingsDialog)
        dlg._binary_dir_edit = _Edit(binary_dir)
        dlg._engine_version_label = _Label()
        dlg._binary_status_label = _Label()
        dlg._prereq_label = _Label()
        dlg._available_version = None
        return dlg

    def test_background_refresh_does_not_probe_on_the_calling_thread(self):
        from waveshed.gui import settings_dialog as sd
        with tempfile.TemporaryDirectory() as d:
            dlg = self._dlg(d)
            started = []
            with mock.patch.object(bm, "installed_engine_version") as probe, \
                    mock.patch.object(bm, "check_prerequisites") as prereq, \
                    mock.patch.object(sd._EngineProbeThread, "start",
                                      lambda self: started.append(self)):
                dlg._refresh_binary_status(background=True)
            probe.assert_not_called()
            prereq.assert_not_called()
            self.assertEqual(len(started), 1)
            self.assertIn("checking", dlg._engine_version_label.text_value)
            self.assertIn("Binaries:", dlg._binary_status_label.text_value)  # cheap part is immediate
            sd._LIVE_PROBES.clear()

    def test_probe_result_fills_the_labels(self):
        with tempfile.TemporaryDirectory() as d:
            dlg = self._dlg(d)
            dlg._on_engine_probed(d, "0.4.9", ["Vulkan drivers not detected"])
            self.assertIn("Installed engine: 0.4.9", dlg._engine_version_label.text_value)
            self.assertIn("Vulkan", dlg._prereq_label.text_value)

    def test_a_stale_result_is_dropped(self):
        with tempfile.TemporaryDirectory() as d:
            dlg = self._dlg(d)
            dlg._engine_version_label.setText("Installed engine: checking…")
            dlg._on_engine_probed("/an/older/choice", "0.1.0", ["old"])
            self.assertIn("checking", dlg._engine_version_label.text_value)
            self.assertEqual(dlg._prereq_label.text_value, "")

    def test_the_probe_thread_reports_version_and_issues(self):
        from waveshed.gui import settings_dialog as sd
        with tempfile.TemporaryDirectory() as d:
            open(os.path.join(d, "aether_core" + bm._EXE_SUFFIX), "w").close()
            got = []
            t = sd._EngineProbeThread(d)
            t.probed.connect(lambda *a: got.append(a))
            with mock.patch.object(bm, "installed_engine_version", return_value="0.4.9"), \
                    mock.patch.object(bm, "check_prerequisites", return_value=[]):
                t.run()
            self.assertEqual(got, [(d, "0.4.9", [])])

    def _closing(self, unsaved, answer_name=None):
        from waveshed.gui import main_dialog as md
        dlg = AetherMainDialog.__new__(AetherMainDialog)
        dlg._save_geometry = mock.Mock()
        dlg._settings_widget = mock.Mock()
        dlg._settings_widget.unsaved_changes.return_value = unsaved
        for name in ("site_tab", "p2p_tab", "converter_tab"):
            setattr(dlg, name, mock.Mock())
        box = mock.MagicMock()
        if answer_name:
            box.warning.return_value = getattr(box.StandardButton, answer_name)
        with mock.patch("qgis.PyQt.QtWidgets.QMessageBox", box, create=True), \
                mock.patch.object(md.QDialog, "reject", create=True) as base_reject:
            dlg.reject()
        return dlg, box, base_reject

    def test_closing_with_unsaved_settings_asks_and_saves_without_probing(self):
        dlg, box, base_reject = self._closing(["waveshed/terrain_dir"], "Save")
        box.warning.assert_called_once()
        dlg._settings_widget.save_settings.assert_called_once_with(revalidate=False)
        base_reject.assert_called_once()

    def test_closing_without_changes_neither_asks_nor_saves(self):
        dlg, box, base_reject = self._closing([])
        box.warning.assert_not_called()
        dlg._settings_widget.save_settings.assert_not_called()
        base_reject.assert_called_once()

    def test_cancel_keeps_the_dialog_open(self):
        dlg, box, base_reject = self._closing(["waveshed/cache_dir"], "Cancel")
        dlg._settings_widget.save_settings.assert_not_called()
        base_reject.assert_not_called()

    def test_discard_reloads_the_form(self):
        dlg, box, base_reject = self._closing(["waveshed/cache_dir"], "Discard")
        dlg._settings_widget.discard_changes.assert_called_once()
        dlg._settings_widget.save_settings.assert_not_called()
        base_reject.assert_called_once()


if __name__ == "__main__":
    unittest.main()


class TestMapConverterRefusesWithoutEngine(unittest.TestCase):
    """Convert names a missing converter before any layer work starts."""

    def test_convert_shows_the_install_message_and_stops(self):
        from waveshed.gui import map_converter_tab as mct
        tab = mock.Mock()
        with mock.patch.object(mct, "binaries_warning",
                               return_value="not installed") as warn, \
                mock.patch.object(mct, "show_run_error") as shown:
            mct.MapConverterTab._on_run(tab)
        warn.assert_called_once_with(("aether_converter",))
        shown.assert_called_once_with(tab, "Aether engine not found",
                                      "not installed")
        tab._set_running.assert_not_called()


# --------------------------------------------------------------------------
# Engine + API key: one setup check (run, plugin open, QGIS start)
# --------------------------------------------------------------------------

from waveshed.core import api_key as ak  # noqa: E402

_GOOD = None                             # key_problem() of a usable key
_NO_KEY = ("No API key is entered yet.", "")


class TestKeyProblem(unittest.TestCase):
    def test_missing_invalid_and_valid(self):
        with mock.patch.object(ak, "get_stored_key", return_value=""):
            self.assertEqual(ak.key_problem(), _NO_KEY)
        with mock.patch.object(ak, "get_stored_key", return_value="0OIl"), \
                mock.patch.object(ak, "validate_api_key",
                                  return_value=(False, "Invalid API key", None)):
            self.assertEqual(ak.key_problem(),
                             ("The API key in Settings is not valid.",
                              "Invalid API key"))
        with mock.patch.object(ak, "get_stored_key", return_value="k"), \
                mock.patch.object(ak, "validate_api_key",
                                  return_value=(True, "ok", None)):
            self.assertIsNone(ak.key_problem())

    def test_missing_key_at_run_time_names_the_button(self):
        with mock.patch.object(ak, "get_stored_key", return_value=""):
            with self.assertRaises(ak.ApiKeyError) as ctx:
                ak.check_key_or_raise()
        self.assertEqual(bm.message_actions(str(ctx.exception)), ["key"])


class TestSetupWarning(unittest.TestCase):
    def _warn(self, missing, key):
        with mock.patch.object(bm, "missing_binaries", return_value=missing), \
                mock.patch.object(ak, "key_problem", return_value=key):
            return bm.setup_warning()

    def test_all_set_is_silent(self):
        self.assertIsNone(self._warn([], _GOOD))

    def test_engine_only_is_the_install_message(self):
        msg = self._warn(["aether_core"], _GOOD)
        self.assertEqual(bm.message_actions(msg), ["install"])
        self.assertEqual(en.setup_title(msg), "Aether engine not found")

    def test_key_only(self):
        msg = self._warn([], _NO_KEY)
        summary, _ = bm.split_details(msg)
        self.assertIn("needs an API key", summary)
        self.assertIn(ak.GET_API_KEY_URL, summary)
        self.assertEqual(bm.message_actions(msg), ["key"])
        self.assertEqual(en.setup_title(msg), "API key needed")

    def test_invalid_key_reason_is_a_detail(self):
        msg = self._warn([], ("Your API key expired on 2026-01-02.",
                              "API key expired on 2026-01-02. Get a key at …"))
        summary, details = bm.split_details(msg)
        self.assertIn("expired on 2026-01-02", summary)
        self.assertIn("Get a key at", details)

    def test_both_in_one_message_with_two_buttons(self):
        msg = self._warn(["aether_core"], _NO_KEY)
        summary, details = bm.split_details(msg)
        self.assertIn("two things", summary)
        self.assertEqual(bm.message_actions(msg), ["install", "key"])
        self.assertIn("AETHER_BIN_DIR", details)
        self.assertEqual(en.setup_title(msg), "Waveshed is not set up yet")


class _KeyHost(_Host):
    def show_key_settings(self):
        self.calls.append("key")


class TestSetupButtons(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(QgsSettings, "_store", {})
        p.start()
        self.addCleanup(p.stop)

    def _box(self, pick):
        box = mock.Mock()
        made = {}

        def add(label, *_a):
            made[label] = object()
            return made[label]
        box.addButton.side_effect = add
        box.clickedButton.side_effect = lambda: made.get(pick)
        return box

    def test_run_error_key_button_opens_the_key_field(self):
        host = _KeyHost()
        with mock.patch.object(ak, "get_stored_key", return_value=""):
            with self.assertRaises(ak.ApiKeyError) as ctx:
                ak.check_key_or_raise()
        msg = str(ctx.exception)
        box = self._box("Enter API key")
        with mock.patch.object(en, "QMessageBox") as mb:
            mb.return_value = box
            en.show_run_error(_Child(host), "API key needed", msg)
        self.assertEqual(host.calls, ["key"])

    def test_setup_dialog_on_open_offers_both_fixes(self):
        host = _KeyHost()
        box = self._box("Download engine")
        with mock.patch.object(bm, "missing_binaries", return_value=["x"]), \
                mock.patch.object(ak, "key_problem", return_value=_NO_KEY), \
                mock.patch.object(en, "QCheckBox"), \
                mock.patch.object(en, "QMessageBox") as mb:
            mb.return_value = box
            self.assertTrue(en.show_setup_dialog(_Child(host)))
        labels = [c.args[0] for c in box.addButton.call_args_list]
        self.assertEqual(labels, ["Download engine", "Enter API key", "Later"])
        self.assertEqual(host.calls, [True])          # the download flow
        self.assertNotIn("run again", box.setText.call_args.args[0])

    def test_setup_dialog_is_silent_when_all_is_set(self):
        with mock.patch.object(bm, "missing_binaries", return_value=[]), \
                mock.patch.object(ak, "key_problem", return_value=None), \
                mock.patch.object(en, "QMessageBox") as mb:
            self.assertFalse(en.show_setup_dialog(mock.Mock()))
        mb.assert_not_called()


class TestStartupBarNamesTheKey(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(en, "QPushButton", _Button)
        p.start()
        self.addCleanup(p.stop)
        _Button.instances.clear()
        self.bar = _Bar()
        iface = mock.Mock()
        iface.messageBar.return_value = self.bar
        self.engine, self.key = [], []
        self.notices = en.EngineNotices(iface, self.engine.append,
                                        lambda: self.key.append(1))

    def test_engine_present_key_missing(self):
        with mock.patch.object(bm, "discover_binary_dir", return_value="/e"), \
                mock.patch.object(en.threading, "Thread"), \
                mock.patch.object(en, "_UpdateCheckThread"), \
                mock.patch.object(ak, "key_problem", return_value=_NO_KEY):
            self.notices.run_startup_checks()
        self.assertEqual(len(self.bar.pushed), 1)
        self.assertEqual([b.text for b in _Button.instances], ["Enter API key"])
        _Button.instances[0].slots[0]()
        self.assertEqual(self.key, [1])

    def test_both_missing_two_buttons_one_bar(self):
        with mock.patch.object(bm, "discover_binary_dir", return_value=None), \
                mock.patch.object(ak, "key_problem", return_value=_NO_KEY):
            self.notices.run_startup_checks()
        self.assertEqual(len(self.bar.pushed), 1)
        self.assertEqual([b.text for b in _Button.instances],
                         ["Download engine", "Enter API key"])


class TestMainDialogKeyJump(unittest.TestCase):
    def test_show_key_settings_focuses_the_field(self):
        dlg = AetherMainDialog.__new__(AetherMainDialog)
        dlg.tabs = mock.Mock()
        dlg.settings_tab = object()
        dlg._settings_widget = mock.Mock()
        dlg.show_key_settings()
        dlg.tabs.setCurrentWidget.assert_called_with(dlg.settings_tab)
        dlg._settings_widget.focus_api_key.assert_called_once_with()

    def test_focus_api_key_highlights_and_focuses(self):
        dlg = SettingsDialog.__new__(SettingsDialog)
        dlg._api_key_group = mock.Mock()
        dlg._api_key_edit = mock.Mock()
        dlg.focus_api_key()
        dlg._api_key_group.setStyleSheet.assert_called_once()
        dlg._api_key_edit.setFocus.assert_called_once_with()


class TestSetupDialogDontShowAgain(unittest.TestCase):
    """The tick silences the dialog on opening until the setup is complete
    once; a later problem is shown again."""

    def setUp(self):
        p = mock.patch.object(QgsSettings, "_store", {})
        p.start()
        self.addCleanup(p.stop)

    def _open(self, problems, tick=False):
        box = mock.Mock()
        box.clickedButton.return_value = None
        checkbox = mock.Mock()
        checkbox.isChecked.return_value = tick
        missing, key = problems
        with mock.patch.object(bm, "missing_binaries", return_value=missing), \
                mock.patch.object(ak, "key_problem", return_value=key), \
                mock.patch.object(en, "QCheckBox", return_value=checkbox), \
                mock.patch.object(en, "QMessageBox") as mb:
            mb.return_value = box
            shown = en.show_setup_dialog(mock.Mock())
        return shown, box

    def test_untouched_box_keeps_asking(self):
        self.assertTrue(self._open(([], _NO_KEY))[0])
        self.assertTrue(self._open(([], _NO_KEY))[0])

    def test_ticked_box_silences_until_the_setup_is_complete(self):
        shown, box = self._open(([], _NO_KEY), tick=True)
        self.assertTrue(shown)
        box.setCheckBox.assert_called_once()
        self.assertFalse(self._open(([], _NO_KEY))[0])
        self.assertFalse(self._open((["aether_core"], _NO_KEY))[0])
        # Complete once (nothing shown) — the next problem is shown again.
        self.assertFalse(self._open(([], None))[0])
        self.assertTrue(self._open(([], _NO_KEY))[0])

    def test_the_run_check_is_not_silenced(self):
        self._open(([], _NO_KEY), tick=True)
        with mock.patch.object(bm, "missing_binaries", return_value=[]), \
                mock.patch.object(ak, "key_problem", return_value=_NO_KEY):
            self.assertIsNotNone(bm.setup_warning())
