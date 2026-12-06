"""Directories of our own: the engine children's working directory and the
plugin's folders under the system temp directory (security audit 2026-12-05,
findings P-6, C-11, P-7).

Standard library only (no QGIS import), so every module that starts an engine
or writes a temp file can import it at module level without a cycle.

:func:`engine_cwd` — every engine process (aether_core, aether_converter,
aether_export) is started with ``cwd=engine_cwd()``. A child otherwise
inherits QGIS's current directory, on Windows the folder a project was opened
from (a network share, an unzipped download), and the engine looks there for
programs it runs by bare name (``reg`` / ``ioreg`` for the machine
fingerprint), for DLLs (``vulkan-1.dll`` when the Vulkan runtime is missing),
for ``license.key`` / ``revocation.bin`` after its own folder, for
``data/cache_abt`` and for ``config/gpu_profile.json``. The directory is a
fresh ``mkdtemp``, empty, private, never the engine's own folder (the
``gpu_profile.json`` persistence would start there) and never QGIS's current
directory. Because the child no longer shares the plugin's current directory,
every path handed to an engine must be absolute (:func:`abs_path`).

:func:`user_temp_dir` — "a folder of ours under the system temp directory".
On a multi-user POSIX machine anybody can create ``/tmp/<name>`` (or a
symlink of that name) first and receive or replace what the plugin writes
there; a folder is therefore used only when it is a real directory owned by
the current user and not writable by group or others, else a fresh
``mkdtemp`` folder is used for the rest of the session. On Windows ``%TEMP%``
is per user and the plain path is returned.

:func:`engine_env` — the engine keeps files of its own under the temp
directory by fixed name (its GPU pipeline cache and probe record). Where that
directory is shared with other users, the children get ``TMPDIR`` pointing
at a folder of ours instead (audit finding E1).
"""

from __future__ import annotations

import atexit
import contextlib
import os
import shutil
import stat
import sys
import tempfile
import threading
from typing import Dict, List, Mapping, Optional, Tuple

#: Prefix of the engine working directory (``tempfile.mkdtemp``).
ENGINE_CWD_PREFIX = "waveshed-engine-"

#: Our folder (under the system temp directory) for the engines' own temp
#: files, see :func:`engine_env`. Not below :data:`ENGINE_CWD_PREFIX`: it is
#: kept between sessions, the working directory is not.
ENGINE_TMP_DIRNAME = "waveshed-engine-tmp"

#: The plugin's own per-user scratch folder for single temp files (job files,
#: batch CSVs, rendered tiles), under the system temp directory.
SCRATCH_DIRNAME = "waveshed"

_LOCK = threading.Lock()
_engine_cwd: Optional[str] = None
#: Every engine directory this session made (the current one last): all are
#: removed at interpreter exit.
_engine_cwds: List[str] = []
_atexit_registered = False
#: (temp directory, name) -> the folder :func:`user_temp_dir` settled on
#: this session.
_temp_dirs: Dict[Tuple[str, str], str] = {}


def _is_windows() -> bool:
    return sys.platform == "win32"


def _remove_engine_cwds() -> None:
    """atexit: remove every engine directory of this session. Never raises."""
    for path in list(_engine_cwds):
        shutil.rmtree(path, ignore_errors=True)


def _usable_engine_cwd(path: Optional[str]) -> bool:
    """*path* is still the directory we made: there, a directory, no link —
    and on POSIX still ours alone. A temp cleaner may remove it mid-session,
    and its name was readable in the temp directory all along: somebody else
    could make a directory of that name again."""
    if not path:
        return False
    if not _is_windows():
        return _private_dir_ok(path)
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISDIR(st.st_mode)


def engine_cwd() -> str:
    """The working directory of every engine child: absolute, private, empty.

    Made with ``tempfile.mkdtemp(prefix="waveshed-engine-")`` on first use,
    kept for the QGIS session, made again when it has disappeared (a temp
    cleaner), removed at interpreter exit. Nothing of the plugin's is ever
    written into it. Thread-safe.
    """
    global _engine_cwd, _atexit_registered
    with _LOCK:
        if not _usable_engine_cwd(_engine_cwd):
            path = os.path.abspath(tempfile.mkdtemp(prefix=ENGINE_CWD_PREFIX))
            _engine_cwd = path
            _engine_cwds.append(path)
            if not _atexit_registered:
                atexit.register(_remove_engine_cwds)
                _atexit_registered = True
        return _engine_cwd  # type: ignore[return-value]


def abs_path(path: Optional[str]) -> Optional[str]:
    """*path* made absolute for an engine: ``abspath(expanduser(path))``,
    resolved against THIS process's current directory, so a relative path
    the user typed keeps the meaning it has in QGIS. None, "" and a
    whitespace-only value are returned unchanged (the job's "not set"); a
    URL or a GDAL virtual path (``/vsi…``) is not a file path and passes
    unchanged too."""
    if path is None or not isinstance(path, str) or not path.strip():
        return path
    if "://" in path or path.startswith("/vsi"):
        return path
    return os.path.abspath(os.path.expanduser(path))


def _group_is_ours_alone(gid: int) -> bool:
    """POSIX: group *gid* is the current user's private group — it carries
    the user's name and lists no other member.

    Debian, Ubuntu and Fedora give a user with such a group a umask of 002
    (pam_umask ``usergroups`` applies this same name test), so every folder
    the plugin made there with ``os.makedirs`` is group-writable without
    being shared with anybody. Refusing those would move each upgraded
    user's default output folder for no gain."""
    try:
        import grp
        import pwd
        user = pwd.getpwuid(os.getuid()).pw_name
        group = grp.getgrgid(gid)
    except (ImportError, KeyError, OSError):
        return False
    return group.gr_name == user and all(m == user for m in group.gr_mem)


def _private_dir_ok(path: str) -> bool:
    """POSIX: *path* is a real directory (not a symlink) owned by the current
    user and writable by nobody else: not by others, and by its group only
    when that is the user's own private group (:func:`_group_is_ours_alone`).
    """
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if not stat.S_ISDIR(st.st_mode):
        return False                     # a symlink, a file, …
    if st.st_uid != os.getuid():
        return False
    if st.st_mode & stat.S_IWOTH:
        return False
    if st.st_mode & stat.S_IWGRP:
        return _group_is_ours_alone(st.st_gid)
    return True


def user_temp_dir(name: str) -> str:
    """Our folder *name* under the system temp directory, safe to write into.

    Windows: ``%TEMP%\\<name>`` as it is (``%TEMP%`` is per user), not
    created here. POSIX: ``<tmp>/<name>`` is created with mode 0700 when
    absent and used only when it is a directory, not a symlink, owned by the
    current user and not writable by others or by a group other users are in
    (:func:`_private_dir_ok`); otherwise a fresh
    ``tempfile.mkdtemp(prefix="<name>-")`` is used, and kept for the rest of
    the session. The answer is remembered per *name* (re-checked on every
    call, so a folder deleted meanwhile is made again; per temp directory,
    so a changed ``tempfile.tempdir`` is honoured). Returns an absolute
    path; the folder exists on POSIX.
    """
    base = os.path.abspath(tempfile.gettempdir())
    plain = os.path.join(base, name)
    if _is_windows():
        return plain
    with _LOCK:
        key = (base, name)
        chosen = _temp_dirs.get(key)
        if chosen is not None and _private_dir_ok(chosen):
            return chosen
        if chosen is not None and chosen != plain:
            # Our mkdtemp folder vanished: a new one, never the plain name
            # we already turned down.
            path = tempfile.mkdtemp(prefix=name + "-", dir=base)
            _temp_dirs[key] = path
            return path
        with contextlib.suppress(OSError):  # exists / not creatable: checked below
            os.mkdir(plain, 0o700)
        if _private_dir_ok(plain):
            path = plain
        else:
            path = tempfile.mkdtemp(prefix=name + "-", dir=base)
        _temp_dirs[key] = path
        return path


def scratch_dir() -> str:
    """:func:`user_temp_dir` of :data:`SCRATCH_DIRNAME`: where single temp
    files with a predictable name go (instead of the temp directory itself),
    created on Windows too."""
    path = user_temp_dir(SCRATCH_DIRNAME)
    os.makedirs(path, exist_ok=True)
    return path


def engine_env(env: Optional[Mapping[str, str]] = None) -> Optional[Mapping[str, str]]:
    """The environment for an engine child: *env* (None: this process's own),
    with ``TMPDIR`` set to a folder of ours where the temp directory is
    shared with other users.

    aether_core keeps its GPU pipeline cache (``aether_pipeline_cache/``) and
    its GPU probe record (``gpu_probe.json``) directly under the temp
    directory, by fixed name. In a shared ``/tmp`` another user can create
    either one first: the engine then hands that user's bytes to the GPU
    driver as a pipeline cache, or writes through a link that user placed
    (audit 2026-12-05, E1). The engine takes the temp directory from
    ``TMPDIR``, so the children get :func:`user_temp_dir` of
    :data:`ENGINE_TMP_DIRNAME` — kept between sessions, like the cache it
    holds.

    Nothing is changed (*env* is returned as it is, None stays None) on
    Windows, where the temp directory is per user, and wherever it already
    is ours alone: macOS, a private ``TMPDIR``. Nor when our folder cannot
    be made: a missing mitigation must not stop a run.
    """
    if _is_windows() or _private_dir_ok(os.path.abspath(tempfile.gettempdir())):
        return env
    try:
        own = user_temp_dir(ENGINE_TMP_DIRNAME)
    except OSError:
        return env
    out = dict(os.environ if env is None else env)
    out["TMPDIR"] = own
    return out


def _reset_for_tests() -> None:
    """Forget the session's choices (tests only)."""
    global _engine_cwd
    with _LOCK:
        _engine_cwd = None
        _temp_dirs.clear()


__all__ = ["ENGINE_CWD_PREFIX", "ENGINE_TMP_DIRNAME", "SCRATCH_DIRNAME",
           "abs_path", "engine_cwd", "engine_env", "scratch_dir",
           "user_temp_dir"]
