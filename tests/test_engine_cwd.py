"""Engine children run in a private working directory; every path they get
is absolute; our temp folders are per user, and so is the engines' own temp
folder (security audit 2026-12-05, findings P-6, C-11, P-7, E1).

An engine process used to inherit QGIS's current directory — on Windows the
folder a project was opened from — where it looks for programs it runs by
bare name (``reg``), DLLs (``vulkan-1.dll``), ``license.key``,
``data/cache_abt`` and ``config/gpu_profile.json``. Every launch now passes
``cwd=private_dirs.engine_cwd()``; a relative path the plugin hands over
(job fields, ``--job-file`` / ``--config``, ``aether_export`` arguments,
ingest-job fields) is resolved in the plugin first, so it still names what
it named in QGIS. A fixed folder under the system temp directory is used only
when it is ours (``private_dirs.user_temp_dir``). QGIS is stubbed by
conftest.py.
"""

import conftest  # noqa: F401 — installs QGIS/PyQt stubs into sys.modules

import ast
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from qgis.core import QgsSettings

import waveshed.core.binary_manager as bm
import waveshed.core.private_dirs as pd
import waveshed.core.terrain_adapter as ta
import waveshed.core.terrain_index as ti
import waveshed.gui.map_converter_tab as mct
import waveshed.gui.output_dir as od
import waveshed.gui.terrain_dirs as tdirs
from waveshed.core import job_builder as jb

_PLUGIN = Path(__file__).resolve().parent.parent / "waveshed"
_POSIX = sys.platform != "win32"


class _InDir:
    """chdir into a fresh temp folder (QGIS's current directory) and back."""

    def __enter__(self):
        self._old = os.getcwd()
        self.dir = os.path.realpath(tempfile.mkdtemp(prefix="qgis-cwd-"))
        os.chdir(self.dir)
        return self.dir

    def __exit__(self, *exc):
        os.chdir(self._old)
        shutil.rmtree(self.dir, ignore_errors=True)
        return False


class _Captured(Exception):
    """Raised by the fake launchers after recording a call."""


def _recorder(calls, result=None):
    """A ``subprocess.run`` / ``Popen`` stand-in recording ``(cmd, kwargs)``;
    returns *result* (or raises :class:`_Captured` when None)."""
    def fake(cmd, *args, **kwargs):
        calls.append((cmd, kwargs))
        if result is None:
            raise _Captured()
        return result
    return fake


# ---------------------------------------------------------------------------
# 1. Every engine launch site passes cwd = the private directory
# ---------------------------------------------------------------------------

#: The calls that start a SYSTEM tool, not an engine (left alone): the
#: Windows taskkill (absolute System32 path), macOS xattr, Linux vulkaninfo.
_SYSTEM_TOOL_MARKERS = ("taskkill", "xattr", "vulkaninfo")


def _subprocess_calls():
    """``(file, line, call node, first source line)`` of every
    ``subprocess.run`` / ``subprocess.Popen`` call in the plugin."""
    out = []
    for path in sorted(_PLUGIN.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        lines = text.splitlines()
        for node in ast.walk(ast.parse(text)):
            if (isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr in ("run", "Popen", "call",
                                           "check_call", "check_output")
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "subprocess"):
                first = lines[node.lineno - 1]
                block = "\n".join(lines[node.lineno - 1:node.lineno + 2])
                out.append((path.relative_to(_PLUGIN.parent), node.lineno,
                            node, first + "\n" + block))
    return out


class EveryEngineLaunchHasThePrivateCwd(unittest.TestCase):

    def test_source_scan_every_engine_call_passes_engine_cwd(self):
        calls = _subprocess_calls()
        engine = [c for c in calls
                  if not any(m in c[3] for m in _SYSTEM_TOOL_MARKERS)]
        # The eight launch sites the audit found (a new one must be added
        # here AND pass cwd=).
        self.assertEqual(len(engine), 8, [f"{f}:{n}" for f, n, _c, _s in engine])
        missing, no_env = [], []
        for f, n, node, _src in engine:
            kw = {k.arg: ast.unparse(k.value) for k in node.keywords}
            if kw.get("cwd") != "private_dirs.engine_cwd()":
                missing.append(f"{f}:{n}")
            if not kw.get("env", "").startswith("private_dirs.engine_env("):
                no_env.append(f"{f}:{n}")
        self.assertEqual(missing, [], "engine launches without "
                         "cwd=private_dirs.engine_cwd()")
        self.assertEqual(no_env, [], "engine launches without "
                         "env=private_dirs.engine_env(...)")
        system = [c for c in calls if c not in engine]
        self.assertEqual(len(system), 3)   # taskkill, xattr, vulkaninfo

    def _assert_private(self, kwargs):
        cwd = kwargs.get("cwd")
        self.assertEqual(cwd, pd.engine_cwd())
        self.assertNotEqual(os.path.realpath(cwd), os.path.realpath(os.getcwd()))
        self.assertTrue(os.path.isabs(cwd))
        self.assertTrue(os.path.isdir(cwd))

    def test_run_converter_streaming(self):
        calls = []

        class _Proc:
            def __init__(self, cmd, **kwargs):
                import io
                calls.append((cmd, kwargs))
                self.stdout = io.StringIO("")
                self.returncode = 0

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        with _InDir() as d:
            open(os.path.join(d, "job.json"), "w").close()
            with mock.patch.object(ta.subprocess, "Popen", _Proc):
                ta.run_converter_streaming("/bin/conv",
                                           ["ingest", "--job-file", "job.json"],
                                           lambda _l: None)
            self._assert_private(calls[0][1])

    def test_converter_probe(self):
        calls = []
        with _InDir(), mock.patch.object(ti.subprocess, "Popen",
                                         _recorder(calls)):
            run = ti.run_probe("/bin/conv", ["/data/a.tif"])
            self.assertIn("_Captured", run.error)
            self._assert_private(calls[0][1])

    def test_fingerprint_probe(self):
        calls = []
        done = subprocess.CompletedProcess([], 0, stdout="a" * 64, stderr="")
        with _InDir(), \
                mock.patch.object(bm, "find_binary", return_value="/x/aether_core"), \
                mock.patch.object(bm.subprocess, "run", _recorder(calls, done)):
            self.assertEqual(bm.read_machine_fingerprint(), "a" * 64)
            self._assert_private(calls[0][1])

    def test_staged_version_check(self):
        calls = []
        done = subprocess.CompletedProcess([], 0, stdout="aether_core 0.5.2\n",
                                           stderr="")
        with _InDir(), mock.patch.object(bm.subprocess, "run",
                                         _recorder(calls, done)):
            bm._verify_staged_version("staging", "0.5.2")
            self._assert_private(calls[0][1])
            # The staged program itself is named absolute.
            self.assertTrue(os.path.isabs(calls[0][0][0]))

    def test_version_probe(self):
        calls = []
        done = subprocess.CompletedProcess([], 0, stdout="aether_core 0.5.2\n",
                                           stderr="")
        with _InDir() as d, mock.patch.object(bm.subprocess, "run",
                                              _recorder(calls, done)):
            self.assertEqual(bm._probe_exe_version(
                os.path.join("bin", "aether_core"), "aether_core", "", 5.0),
                "0.5.2")
            self._assert_private(calls[0][1])
            self.assertEqual(calls[0][0][0],
                             os.path.join(d, "bin", "aether_core"))

    def test_map_converter_plan_check(self):
        calls = []
        with _InDir(), mock.patch.object(mct.subprocess, "run",
                                         _recorder(calls)):
            with self.assertRaises(_Captured):
                mct._run_plan("/bin/conv", {"south": 46.0, "north": 46.1,
                                            "west": 7.0, "east": 7.1}, [30])
            self._assert_private(calls[0][1])


class ThePrivateDirectory(unittest.TestCase):

    def test_is_made_again_when_deleted(self):
        first = pd.engine_cwd()
        self.assertEqual(pd.engine_cwd(), first)          # once per session
        self.assertTrue(os.path.basename(first).startswith("waveshed-engine-"))
        shutil.rmtree(first)
        second = pd.engine_cwd()
        self.assertTrue(os.path.isdir(second))
        self.assertNotEqual(second, first)
        self.assertEqual(os.listdir(second), [])

    def test_a_symlink_in_its_place_is_not_used(self):
        if not _POSIX:
            self.skipTest("POSIX symlink")
        first = pd.engine_cwd()
        target = tempfile.mkdtemp()
        try:
            os.rmdir(first)
            os.symlink(target, first)
            second = pd.engine_cwd()
            self.assertNotEqual(second, first)
            self.assertFalse(os.path.islink(second))
        finally:
            os.unlink(first)
            shutil.rmtree(target, ignore_errors=True)

    def test_a_directory_somebody_else_made_in_its_place_is_not_used(self):
        # A temp cleaner removed ours; its name was readable in the temp
        # directory, so another user can make that directory again.
        if not _POSIX:
            self.skipTest("POSIX ownership")
        first = pd.engine_cwd()
        with mock.patch.object(pd.os, "getuid", return_value=os.getuid() + 1):
            second = pd.engine_cwd()
        self.assertNotEqual(second, first)
        os.chmod(second, 0o777)                 # ours, but open to everybody
        third = pd.engine_cwd()
        self.assertNotIn(third, (first, second))
        self.assertEqual(stat.S_IMODE(os.lstat(third).st_mode) & 0o077, 0)

    def test_is_private_empty_and_never_the_engine_folder(self):
        with _InDir() as d:
            engine_dir = os.path.join(d, "bin")
            os.makedirs(engine_dir)
            with mock.patch.object(QgsSettings, "_store",
                                   {"waveshed/binary_dir": engine_dir}):
                cwd = pd.engine_cwd()
            self.assertNotEqual(os.path.realpath(cwd), os.path.realpath(engine_dir))
            self.assertNotEqual(os.path.realpath(cwd), os.path.realpath(d))
            self.assertEqual(os.listdir(cwd), [])
            if _POSIX:
                self.assertEqual(stat.S_IMODE(os.stat(cwd).st_mode) & 0o077, 0)

    def test_is_removed_at_exit(self):
        cwd = pd.engine_cwd()
        pd._remove_engine_cwds()
        self.assertFalse(os.path.exists(cwd))
        self.assertTrue(os.path.isdir(pd.engine_cwd()))   # made again


# ---------------------------------------------------------------------------
# 2. Relative paths reach the engine absolute, pointing where they pointed
# ---------------------------------------------------------------------------

class RelativePathsReachTheEngineAbsolute(unittest.TestCase):

    def _params(self, cls, **kw):
        base = dict(tx_lat=47.0, tx_lon=8.0, tx_height=10.0, freq_mhz=433.0,
                    erp_watts=1.0, model="LOS", resolution_m=30,
                    max_range_km=5, output_name="r")
        base.update(kw)
        return cls(**base)

    def test_coverage_job_file(self):
        with _InDir() as d:
            job = jb.build_coverage_job(
                self._params(jb.CoverageParams, az_pattern="pat/az.csv",
                             el_pattern="~/el.csv"),
                "terrain", "out")
            path = jb.write_job_file(job, "out", "r")
            with open(path, encoding="utf-8") as fh:
                written = json.load(fh)
        self.assertEqual(written["output"]["directory"], os.path.join(d, "out"))
        self.assertEqual(written["processing"]["terrain_dir"],
                         os.path.join(d, "terrain"))
        self.assertEqual(written["tx"]["az_pattern_file"],
                         os.path.join(d, "pat", "az.csv"))
        self.assertEqual(written["tx"]["el_pattern_file"],
                         os.path.expanduser("~/el.csv"))
        # The dict the caller built is not modified.
        self.assertEqual(job["output"]["directory"], "out")

    def test_p2p_job_file_with_batch(self):
        with _InDir() as d:
            job = jb.build_p2p_job(self._params(jb.P2PParams), "terrain",
                                   "out", batch_file="links.csv")
            path = jb.write_job_file(job, "out", "r")
            with open(path, encoding="utf-8") as fh:
                written = json.load(fh)
        self.assertEqual(written["analysis"]["batch_file"],
                         os.path.join(d, "links.csv"))
        self.assertEqual(written["output"]["directory"], os.path.join(d, "out"))
        self.assertEqual(written["processing"]["terrain_dir"],
                         os.path.join(d, "terrain"))

    def test_every_path_field_of_the_engine_job(self):
        # config.rs: analysis.path_file and the receiver's pattern files are
        # paths too, although no plugin code writes them today.
        with _InDir() as d:
            safe = jb.engine_safe_job({
                "tx": {"lat": 1.0},
                "rx": {"az_pattern_file": "rx/az.csv",
                       "el_pattern_file": os.path.join(d, "abs", "el.csv")},
                "analysis": {"max_range_km": 3, "path_file": "path.csv"},
                "output": {"directory": "out", "filename": "sub/name"},
            })
        self.assertEqual(safe["rx"]["az_pattern_file"],
                         os.path.join(d, "rx", "az.csv"))
        self.assertEqual(safe["rx"]["el_pattern_file"],
                         os.path.join(d, "abs", "el.csv"))
        self.assertEqual(safe["analysis"]["path_file"],
                         os.path.join(d, "path.csv"))
        # A file NAME is not a path of its own: the engine joins it to the
        # (now absolute) output directory.
        self.assertEqual(safe["output"]["filename"], "sub/name")

    def test_empty_values_and_absent_fields_pass_unchanged(self):
        job = {"output": {"directory": ""}, "processing": {"terrain_dir": None},
               "tx": {"lat": 1.0}, "analysis": {"max_range_km": 3}}
        self.assertEqual(jb.engine_safe_job(job), job)
        self.assertEqual(pd.abs_path(""), "")
        self.assertIsNone(pd.abs_path(None))
        self.assertEqual(pd.abs_path("https://x/{z}/{x}/{y}.png"),
                         "https://x/{z}/{x}/{y}.png")
        self.assertEqual(pd.abs_path("/vsizip/a.zip/b.tif"), "/vsizip/a.zip/b.tif")

    def test_job_file_argument_and_program(self):
        calls = []

        class _Proc:
            def __init__(self, cmd, **kwargs):
                import io
                calls.append((cmd, kwargs))
                self.stdout = io.StringIO("")
                self.returncode = 0

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        with _InDir() as d:
            os.makedirs("jobs")
            open(os.path.join("jobs", "j.json"), "w").close()
            with mock.patch.object(ta.subprocess, "Popen", _Proc):
                ta.run_converter_streaming(os.path.join("bin", "conv"),
                                           ["ingest", "--job-file",
                                            os.path.join("jobs", "j.json")],
                                           lambda _l: None)
                ta.run_converter_streaming("/bin/core",
                                           ["--config",
                                            os.path.join("jobs", "j.json")],
                                           lambda _l: None)
        self.assertEqual(calls[0][0], [os.path.join(d, "bin", "conv"), "ingest",
                                       "--job-file",
                                       os.path.join(d, "jobs", "j.json")])
        self.assertEqual(calls[1][0], ["/bin/core", "--config",
                                       os.path.join(d, "jobs", "j.json")])

    def test_relative_binary_dir_gives_an_absolute_program(self):
        with _InDir() as d:
            os.makedirs("eng")
            for name in bm.REQUIRED_BINARIES:
                p = os.path.join("eng", bm._binary_name(name))
                with open(p, "w") as fh:
                    fh.write("x")
                os.chmod(p, 0o755)
            with mock.patch.object(QgsSettings, "_store",
                                   {"waveshed/binary_dir": "eng"}):
                exe = bm.find_binary("aether_core")
        self.assertEqual(exe, os.path.join(d, "eng",
                                           bm._binary_name("aether_core")))

    def test_relative_cache_dir_setting(self):
        # Absolute since before this change (get_cache_dir); pinned here
        # because every pool, view and download job is built on it.
        with _InDir() as d, mock.patch.object(QgsSettings, "_store",
                                              {"waveshed/cache_dir": "cache"}):
            self.assertEqual(ta.get_cache_dir(), os.path.join(d, "cache"))
            self.assertEqual(ta.xyz_cache_dir(), os.path.join(d, "cache", "xyz"))

    def test_relative_terrain_folder_settings(self):
        with _InDir() as d:
            os.makedirs("dem")
            os.makedirs("picked")
            with mock.patch.object(QgsSettings, "_store", {
                    tdirs.SETTINGS_TERRAIN_DIR_KEY: "dem",
                    tdirs.RECENT_TERRAIN_DIRS_KEY: ["picked"]}):
                self.assertEqual(tdirs.combo_folders(),
                                 [os.path.join(d, "dem"),
                                  os.path.join(d, "picked")])

    def test_map_converter_ingest_job_paths(self):
        tile = {"filename": "t.abt", "ul_lat": 46.1, "ul_lon": 7.0,
                "exact_res_m": 30.0, "size_px": 100}
        with _InDir() as d:
            jobs, _temps = mct._build_tile_jobs(
                [(30, tile)], "out", True, [], "b.fgb", "scratch")
        self.assertEqual(jobs[0]["output_path"], os.path.join(d, "out", "t.abt"))
        self.assertEqual(jobs[0]["buildings_file"], os.path.join(d, "b.fgb"))

    def test_processing_p2p_output_folder(self):
        from test_algorithms_p2p import _FakeFeedback, _Run, _StubbedP2P
        import waveshed.algorithms.p2p as alg
        with _InDir() as d:
            os.makedirs("out")
            with _Run("out"), mock.patch.object(alg, "build_p2p_job",
                                                return_value={}) as build:
                open(os.path.join("out", "p2p_20260101_000000.csv"), "w").close()
                _StubbedP2P("out").processAlgorithm({}, mock.Mock(),
                                                    _FakeFeedback())
        self.assertEqual(build.call_args.args[2], os.path.join(d, "out"))


# ---------------------------------------------------------------------------
# 3. Our folders under the system temp directory are per user (P-7)
# ---------------------------------------------------------------------------

@unittest.skipUnless(_POSIX, "POSIX ownership and mode checks")
class PerUserTempFolders(unittest.TestCase):

    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="systmp-"))
        self._patch = mock.patch.object(tempfile, "tempdir", self.tmp)
        self._patch.start()
        pd._reset_for_tests()

    def tearDown(self):
        self._patch.stop()
        pd._reset_for_tests()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_absent_folder_is_created_private_and_used(self):
        path = pd.user_temp_dir("aether_output")
        self.assertEqual(path, os.path.join(self.tmp, "aether_output"))
        self.assertEqual(stat.S_IMODE(os.lstat(path).st_mode) & 0o077, 0)

    def test_own_older_folder_without_group_write_is_kept(self):
        os.mkdir(os.path.join(self.tmp, "aether_output"), 0o755)
        os.chmod(os.path.join(self.tmp, "aether_output"), 0o755)
        self.assertEqual(pd.user_temp_dir("aether_output"),
                         os.path.join(self.tmp, "aether_output"))

    def _assert_fresh(self, name):
        path = pd.user_temp_dir(name)
        self.assertNotEqual(path, os.path.join(self.tmp, name))
        self.assertTrue(os.path.basename(path).startswith(name + "-"))
        st = os.lstat(path)
        self.assertTrue(stat.S_ISDIR(st.st_mode))
        self.assertEqual(stat.S_IMODE(st.st_mode) & 0o077, 0)
        # Kept for the session.
        self.assertEqual(pd.user_temp_dir(name), path)
        return path

    def test_world_writable_folder_is_not_used(self):
        plain = os.path.join(self.tmp, "aether_tools")
        os.mkdir(plain)
        os.chmod(plain, 0o777)
        self._assert_fresh("aether_tools")

    def test_group_writable_folder_of_a_shared_group_is_not_used(self):
        plain = os.path.join(self.tmp, "aether_fgb")
        os.mkdir(plain)
        os.chmod(plain, 0o770)
        with mock.patch.object(pd, "_group_is_ours_alone", return_value=False):
            self._assert_fresh("aether_fgb")

    def test_group_writable_folder_of_the_users_own_group_is_kept(self):
        # umask 002 (Debian, Ubuntu, Fedora desktops): what plugins up to
        # 0.4.4 made with os.makedirs is 0775, group = the user's own.
        plain = os.path.join(self.tmp, "aether_output")
        os.mkdir(plain)
        os.chmod(plain, 0o775)
        with mock.patch.object(pd, "_group_is_ours_alone", return_value=True):
            self.assertEqual(pd.user_temp_dir("aether_output"), plain)
        # ... but never when others may write too.
        pd._reset_for_tests()
        os.chmod(plain, 0o777)
        with mock.patch.object(pd, "_group_is_ours_alone", return_value=True):
            self._assert_fresh("aether_output")

    def test_which_group_counts_as_the_users_own(self):
        import grp
        import pwd
        me = SimpleNamespace(pw_name="anna")

        def group(name, members=()):
            return SimpleNamespace(gr_name=name, gr_mem=list(members))

        cases = [(group("anna"), True),
                 (group("anna", ["anna"]), True),
                 (group("anna", ["anna", "ben"]), False),   # somebody was added
                 (group("users"), False),                   # a shared group
                 (group("staff", ["anna"]), False)]
        for g, expected in cases:
            with mock.patch.object(pwd, "getpwuid", return_value=me), \
                    mock.patch.object(grp, "getgrgid", return_value=g):
                self.assertEqual(pd._group_is_ours_alone(1000), expected, g)
        # A group or user the system cannot name is nobody's own.
        with mock.patch.object(pwd, "getpwuid", return_value=me), \
                mock.patch.object(grp, "getgrgid", side_effect=KeyError(1000)):
            self.assertFalse(pd._group_is_ours_alone(1000))
        with mock.patch.object(pwd, "getpwuid", side_effect=KeyError(1)):
            self.assertFalse(pd._group_is_ours_alone(1000))

    def test_symlink_is_not_used(self):
        target = os.path.join(self.tmp, "elsewhere")
        os.mkdir(target, 0o700)
        os.symlink(target, os.path.join(self.tmp, "waveshed"))
        self._assert_fresh("waveshed")

    def test_folder_owned_by_someone_else_is_not_used(self):
        os.mkdir(os.path.join(self.tmp, "aether_output"), 0o700)
        with mock.patch.object(pd.os, "getuid", return_value=os.getuid() + 1):
            path = pd.user_temp_dir("aether_output")
        self.assertNotEqual(path, os.path.join(self.tmp, "aether_output"))
        self.assertTrue(os.path.basename(path).startswith("aether_output-"))

    def test_a_file_in_its_place_is_not_used(self):
        open(os.path.join(self.tmp, "waveshed"), "w").close()
        self._assert_fresh("waveshed")

    def test_default_output_dir_and_the_old_saved_default(self):
        plain = os.path.join(self.tmp, "aether_output")
        self.assertEqual(od.default_output_dir(), plain)  # unchanged when ours
        pd._reset_for_tests()
        os.chmod(plain, 0o777)
        with mock.patch.object(QgsSettings, "_store",
                               {od.SITE_OUTPUT_DIR_KEY: plain}):
            loaded = od.load_output_dir(od.SITE_OUTPUT_DIR_KEY)
        self.assertNotEqual(loaded, plain)
        self.assertTrue(os.path.basename(loaded).startswith("aether_output-"))

    def test_a_saved_stand_in_folder_is_the_default_too(self):
        # A run saves the folder it used. A private stand-in
        # (aether_output-…) saved that way is, after a reboot, a name
        # somebody else may have made first: it goes through the check
        # again instead of being used as "the folder the user chose".
        plain = os.path.join(self.tmp, "aether_output")
        stale = os.path.join(self.tmp, "aether_output-k3x9_2ab")
        os.mkdir(stale)
        os.chmod(stale, 0o777)
        with mock.patch.object(QgsSettings, "_store",
                               {od.SITE_OUTPUT_DIR_KEY: stale,
                                od.P2P_OUTPUT_DIR_KEY: stale + os.sep}):
            self.assertEqual(od.load_output_dir(od.SITE_OUTPUT_DIR_KEY), plain)
            self.assertEqual(od.load_output_dir(od.P2P_OUTPUT_DIR_KEY), plain)
        # Folders the user chose are left alone: elsewhere, or in the temp
        # directory under a name of their own.
        elsewhere = os.path.join(self.tmp, "results", "aether_output")
        own_name = os.path.join(self.tmp, "aether_outputs")
        deeper = os.path.join(plain, "run1")
        for chosen in (elsewhere, own_name, deeper, "relative/aether_output"):
            with mock.patch.object(QgsSettings, "_store",
                                   {od.SITE_OUTPUT_DIR_KEY: chosen}):
                self.assertEqual(od.load_output_dir(od.SITE_OUTPUT_DIR_KEY),
                                 chosen)

    def test_scratch_files_go_into_the_per_user_folder(self):
        from waveshed.gui import p2p_tab
        path = p2p_tab._write_temp_batch_csv(47.0, 8.0, 10.0, "AGL",
                                             47.1, 8.1, 2.0, "AGL")
        self.assertEqual(os.path.dirname(path), os.path.join(self.tmp, "waveshed"))
        self.assertEqual(
            os.path.dirname(mct._inspect_output_path("/data/abt", [30])),
            os.path.join(self.tmp, "waveshed"))

    def test_buildings_and_tools_caches(self):
        import waveshed.core.buildings_source as bs
        self.assertEqual(bs.fgb_cache_dir(), os.path.join(self.tmp, "aether_fgb"))
        # Somebody else's (here: world-writable) folders are not used.
        pd._reset_for_tests()
        for name in ("aether_fgb", "aether_tools"):
            os.makedirs(os.path.join(self.tmp, name), exist_ok=True)
            os.chmod(os.path.join(self.tmp, name), 0o777)
        self.assertTrue(os.path.basename(bs.fgb_cache_dir())
                        .startswith("aether_fgb-"))
        # The dock's extra Qt/QGIS stubs, as tests/test_altitude_explorer.py
        # installs them.
        for mod, name in (("qgis.gui", "QgsColorButton"),
                          ("qgis.gui", "QgsDockWidget"),
                          ("qgis.PyQt.QtGui", "QPixmap")):
            if not hasattr(sys.modules[mod], name):
                setattr(sys.modules[mod], name, type(name, (), {
                    "__init__": lambda self, *a, **kw: None,
                    "fill": lambda self, *a: None}))
        from waveshed.gui.altitude_explorer import AltitudeExplorerDock
        self.assertTrue(os.path.basename(AltitudeExplorerDock._tools_output_dir())
                        .startswith("aether_tools-"))


# ---------------------------------------------------------------------------
# 4. The engines' own temp files go to a folder of ours (E1)
# ---------------------------------------------------------------------------

@unittest.skipUnless(_POSIX, "POSIX ownership and mode checks")
class EngineTempFolder(unittest.TestCase):
    """aether_core keeps ``aether_pipeline_cache/`` and ``gpu_probe.json``
    under the temp directory by fixed name and reads that directory from
    ``TMPDIR``: in a shared temp directory the children get ours."""

    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="systmp-"))
        self._patch = mock.patch.object(tempfile, "tempdir", self.tmp)
        self._patch.start()
        pd._reset_for_tests()

    def tearDown(self):
        self._patch.stop()
        pd._reset_for_tests()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _share(self):
        os.chmod(self.tmp, 0o1777)                # like /tmp

    def test_shared_temp_directory_gets_our_own_folder(self):
        self._share()
        env = pd.engine_env()
        own = os.path.join(self.tmp, "waveshed-engine-tmp")
        self.assertEqual(env["TMPDIR"], own)
        st = os.lstat(own)
        self.assertTrue(stat.S_ISDIR(st.st_mode))
        self.assertEqual(stat.S_IMODE(st.st_mode) & 0o077, 0)
        # Everything else is this process's environment, untouched.
        self.assertEqual({k: v for k, v in env.items() if k != "TMPDIR"},
                         {k: v for k, v in os.environ.items() if k != "TMPDIR"})
        # The same folder on the next call and in the next session: the
        # pipeline cache in it is found again.
        pd._reset_for_tests()
        self.assertEqual(pd.engine_env()["TMPDIR"], own)

    def test_a_given_environment_is_extended_not_modified(self):
        self._share()
        given = {"AETHER_LICENSE": "key", "TMPDIR": "/somewhere/shared"}
        env = pd.engine_env(given)
        self.assertEqual(env, {"AETHER_LICENSE": "key",
                               "TMPDIR": os.path.join(self.tmp,
                                                      "waveshed-engine-tmp")})
        self.assertEqual(given, {"AETHER_LICENSE": "key",
                                 "TMPDIR": "/somewhere/shared"})

    def test_a_folder_somebody_else_made_first_is_not_used(self):
        self._share()
        planted = os.path.join(self.tmp, "waveshed-engine-tmp")
        os.mkdir(planted)
        os.chmod(planted, 0o777)
        own = pd.engine_env()["TMPDIR"]
        self.assertNotEqual(own, planted)
        self.assertTrue(os.path.basename(own).startswith("waveshed-engine-tmp-"))
        self.assertEqual(stat.S_IMODE(os.lstat(own).st_mode) & 0o077, 0)

    def test_a_private_temp_directory_is_left_alone(self):
        # macOS (/var/folders/…/T), pam_tmpdir, a TMPDIR of the user's own.
        self.assertIsNone(pd.engine_env())
        given = {"A": "1"}
        self.assertIs(pd.engine_env(given), given)
        self.assertEqual(os.listdir(self.tmp), [])

    def test_windows_is_left_alone(self):
        self._share()
        given = {"A": "1"}
        with mock.patch.object(pd.sys, "platform", "win32"):
            self.assertIsNone(pd.engine_env())
            self.assertIs(pd.engine_env(given), given)
        self.assertEqual(os.listdir(self.tmp), [])

    def test_a_folder_that_cannot_be_made_does_not_stop_the_run(self):
        self._share()
        given = {"A": "1"}
        with mock.patch.object(pd, "user_temp_dir", side_effect=OSError("full")):
            self.assertIsNone(pd.engine_env())
            self.assertIs(pd.engine_env(given), given)

    def test_the_launches_pass_it(self):
        self._share()
        own = os.path.join(self.tmp, "waveshed-engine-tmp")
        calls = []

        class _Proc:
            def __init__(self, cmd, **kwargs):
                import io
                calls.append((cmd, kwargs))
                self.stdout = io.StringIO("")
                self.returncode = 0

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        with _InDir() as d:
            open(os.path.join(d, "job.json"), "w").close()
            with mock.patch.object(ta.subprocess, "Popen", _Proc):
                ta.run_converter_streaming(
                    "/bin/core", ["--config", "job.json"], lambda _l: None,
                    env={"AETHER_LICENSE": "key"})
        env = calls[0][1]["env"]
        self.assertEqual(env["TMPDIR"], own)
        self.assertEqual(env["AETHER_LICENSE"], "key")   # the caller's own stay

        runs = []
        done = subprocess.CompletedProcess([], 0, stdout="a" * 64, stderr="")
        with mock.patch.object(bm, "find_binary", return_value="/x/aether_core"), \
                mock.patch.object(bm.subprocess, "run", _recorder(runs, done)):
            bm.read_machine_fingerprint()
        self.assertEqual(runs[0][1]["env"]["TMPDIR"], own)
        self.assertEqual(runs[0][1]["env"].get("PATH"), os.environ.get("PATH"))


class WindowsKeepsThePlainPath(unittest.TestCase):

    def test_plain_path_on_windows(self):
        with mock.patch.object(pd.sys, "platform", "win32"):
            self.assertEqual(pd.user_temp_dir("aether_output"),
                             os.path.join(os.path.abspath(tempfile.gettempdir()),
                                          "aether_output"))


if __name__ == "__main__":
    unittest.main()
