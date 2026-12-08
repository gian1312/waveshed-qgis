"""Manage discovery, download, and verification of AETHER binaries.

Handles aether_core, aether_converter, and aether_export — the three
Rust CLI tools that perform all computation.  This module never imports
GUI code; progress feedback is delivered through plain callbacks.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import re
import platform
import shutil
import stat
import subprocess
import sys
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from qgis.core import Qgis, QgsMessageLog, QgsSettings

from . import private_dirs

# NOTE: QgsBlockingNetworkRequest and the Qt network classes are imported
# lazily inside the fetch/download functions so this module stays importable
# under the lightweight test stubs (which do not provide them).

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

TAG = "Waveshed"  # QgsMessageLog tag

REQUIRED_BINARIES = ("aether_core", "aether_converter", "aether_export")

_EXE_SUFFIX = ".exe" if platform.system() == "Windows" else ""

#: ``creationflags`` value that starts a console program without a console
#: window (Windows' CREATE_NO_WINDOW; the constant exists on Windows only).
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)


def _no_window_flags() -> int:
    """``creationflags`` of an engine launch from QGIS (a GUI process):
    CREATE_NO_WINDOW on Windows — else every ``--version`` probe flashes a
    console window — 0 elsewhere. Gated on ``sys.platform``, the plugin's
    Windows gate (``terrain_adapter._is_windows``)."""
    return _CREATE_NO_WINDOW if sys.platform == "win32" else 0


#: URL of the release manifest served by waveshed.io.
MANIFEST_URL = "https://waveshed.io/releases/latest.json"

#: Every engine archive must be served from here. The manifest is signed;
#: pinning the host as well is defence in depth, so no manifest can point the
#: download anywhere else.
RELEASES_URL_PREFIX = "https://releases.waveshed.io/"

#: Detached signature of the manifest for one engine version. Versioned (and
#: immutable) rather than ``manifests/latest.json.sig`` so a manifest and its
#: signature can never be fetched from two different releases mid-upload.
MANIFEST_SIG_URL = "https://releases.waveshed.io/manifests/v{version}/latest.json.sig"

#: Domain-separation prefix of the manifest signature: the signed message is
#: this prefix followed by the exact manifest bytes as served.
MANIFEST_SIG_CONTEXT = b"waveshed-manifest-v1\0"

# Every manifest must carry a valid signature; a missing one (HTTP 404) is
# refused like a bad one. A grace rule for the releases published before
# signing (<= 0.4.7) existed until 2026-12-05 and was removed: it took the
# version from the manifest itself, so anyone able to write the manifest could
# claim 0.4.7 and skip the signature. Do not reintroduce such a rule.

#: Maps (platform.system(), platform.machine()) to the engine
#: (platform, arch) pair used in the manifest's asset entries. Intel macOS
#: is intentionally absent — the engine ships for Apple Silicon only.
PLATFORM_MAP: dict[tuple[str, str], tuple[str, str]] = {
    ("Windows", "AMD64"):  ("windows", "x64"),
    ("Linux",   "x86_64"): ("linux",   "x64"),
    ("Darwin",  "arm64"):  ("macos",   "arm64"),
}

DEFAULT_INSTALL_DIR = os.path.join(Path.home(), ".aether", "bin")

#: Fallback plugin version used if metadata.txt cannot be parsed.
_FALLBACK_PLUGIN_VERSION = "0.1.0"

#: Callable[[int, int], None]  –  (bytes_received, bytes_total)
ProgressCallback = Callable[[int, int], None]


# ---------------------------------------------------------------------------
# Binary discovery
# ---------------------------------------------------------------------------

def _binary_name(name: str) -> str:
    """Return the platform-specific filename for a binary."""
    return name + _EXE_SUFFIX


def _dir_has_binary(directory: str, name: str) -> bool:
    """Return True if *directory* contains the named binary."""
    return os.path.isfile(os.path.join(directory, _binary_name(name)))


def _dir_has_all_binaries(directory: str) -> bool:
    """Return True if *directory* contains every required binary."""
    return all(_dir_has_binary(directory, b) for b in REQUIRED_BINARIES)


def _which(filename: str) -> Optional[str]:
    """Absolute path of the program *filename* on ``PATH``, or None.

    ``shutil.which`` minus the hits somebody else can plant. On Windows it
    searches the CURRENT directory before ``PATH``, and QGIS's current
    directory is wherever a project was opened from: a network share, an
    unzipped download. An empty, relative or ``.`` entry of ``PATH`` resolves
    against that same directory on every OS (on Windows so does one without a
    drive, against the current drive). An ``aether_core`` found that way is
    not an installed engine but whatever came with the project, and the plugin
    would run it (``--version``) as soon as it loads (security audit
    2026-12-05, A7). So only the fully qualified entries of ``PATH`` are
    searched: the directories the user or the system put there by name.

    *filename* is the complete file name (``_binary_name`` adds ``.exe``), so
    ``PATHEXT`` plays no part.
    """
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        entry = entry.strip().strip('"')
        if not entry or not os.path.isabs(entry):
            continue
        if os.name == "nt" and not os.path.splitdrive(entry)[0]:
            continue                      # "\\tools": on whatever drive is current
        candidate = os.path.join(entry, filename)
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return os.path.abspath(candidate)
    return None


def _search_path_for(name: str) -> Optional[str]:
    """Search the system PATH for *name* and return its directory, or None
    (:func:`_which`: never the current directory)."""
    exe = _which(_binary_name(name))
    if exe is not None:
        return os.path.dirname(exe)
    return None


def _plugin_bin_dir() -> str:
    """Return ``<plugin_dir>/bin/``."""
    plugin_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(plugin_dir, "bin")


#: Directories this session has already announced with "Binaries found in …"
#: (see :func:`discover_binary_dir`).
_announced_dirs: set = set()


def discover_binary_dir() -> Optional[str]:
    """Find the directory containing all AETHER binaries.

    The search order (first match wins):

    1. User-configured path in QgsSettings (``waveshed/binary_dir``).
    2. ``AETHER_BIN_DIR`` environment variable.
    3. System ``PATH`` (looks for ``aether_core``; fully qualified entries
       only, never the implicit current directory, see :func:`_which`).
    4. Default install location ``~/.aether/bin/``.
    5. Plugin install directory ``<plugin_dir>/bin/``.

    Returns the directory path, or ``None`` if no location has all three
    required binaries.
    """
    candidates: list[Optional[str]] = [
        # 1. Plugin settings
        QgsSettings().value("waveshed/binary_dir", None),
        # 2. Environment variable
        os.environ.get("AETHER_BIN_DIR"),
        # 3. PATH – locate via the primary binary
        _search_path_for("aether_core"),
        # 4. Default install directory
        DEFAULT_INSTALL_DIR,
        # 5. Plugin bin/ directory
        _plugin_bin_dir(),
    ]

    for candidate in candidates:
        if candidate and os.path.isdir(candidate) and _dir_has_all_binaries(candidate):
            # Once per directory and session: the lookup runs before every
            # engine launch and progress poll, and a line per call buried
            # the owner's log under sixty "Binaries found" lines in an hour.
            if candidate not in _announced_dirs:
                _announced_dirs.add(candidate)
                QgsMessageLog.logMessage(
                    f"Binaries found in {candidate}",
                    TAG,
                    Qgis.MessageLevel.Info,
                )
            return candidate

    return None


def install_steps(in_settings: bool = False) -> str:
    """The steps to install the engine, in the words every "not installed"
    message uses. Names the "Download Binaries" button (the key of
    :func:`engine_message_action`) and never says "update". *in_settings*:
    the reader is already on the Settings tab (no "Download engine" button).
    """
    first = ("Click \"Download Binaries\" above." if in_settings else
             "Click \"Download engine\" below, or open Waveshed \u2192 "
             "Settings and click \"Download Binaries\".")
    return (
        "How to install it (one time):\n"
        f"  1. {first}\n"
        "  2. Read and accept the engine licence (EULA).\n"
        "  3. Wait until Settings shows the engine as found, then run again.\n\n"
        "Already have the engine in another folder? Pick that folder under "
        "Settings \u2192 Binary directory."
    )


INSTALL_STEPS = install_steps()


#: Separates what the user needs (first) from the technical rest in every
#: run-error message. :func:`split_details` cuts there; the error dialog
#: (``gui.engine_notices.show_run_error``) shows the rest behind
#: "Show Details…", plain-text consumers (Processing) print it after.
DETAILS_HEADER = "Technical details:"
_DETAILS_SEP = "\n\n" + DETAILS_HEADER + "\n"


def with_details(summary: str, details: str = "") -> str:
    """*summary* (what happened, what to do), then *details* if any."""
    details = (details or "").strip("\n")
    summary = (summary or "").rstrip()
    return summary + (_DETAILS_SEP + details if details.strip() else "")


def split_details(message: str) -> Tuple[str, str]:
    """``(summary, details)`` of a :func:`with_details` message.

    A message without details (any older wording) is all summary.
    """
    head, sep, tail = (message or "").partition(_DETAILS_SEP)
    return head.rstrip(), (tail if sep else "")


#: ``[E:<reason>]`` — the engine's own one-line error.
_ENGINE_ERROR_RE = re.compile(r"\[E:\s*(.+?)\]\s*$")


def engine_error_text(output: str) -> str:
    """The engine's own reason (the last ``[E:…]``), else ``""``."""
    for line in reversed((output or "").splitlines()):
        m = _ENGINE_ERROR_RE.search(line.strip())
        if m:
            return m.group(1).strip()
    return ""


def engine_failure_message(program: str, returncode: Optional[int],
                           output: str, subject: str = "",
                           hint: str = "", log_path: str = "") -> str:
    """A failed engine run, the user's part first.

    Summary: which run failed, the engine's own reason (``[E:…]``) and
    *hint* (what to do, e.g. :func:`engine_error_hint`) — or, without one,
    where the full output is. Details: the program, its exit code, the log
    file and the last lines it printed.
    """
    what = f" for {subject}" if subject else ""
    summary = f"The Aether engine stopped with an error{what}."
    reason = engine_error_text(output)
    if reason:
        summary += f"\n\nReason: {reason}"
    hint = (hint or "").strip()
    if hint:
        summary += "\n\n" + hint
    else:
        summary += ("\n\nThe complete engine output is in QGIS \u2192 View "
                    "\u2192 Panels \u2192 Log Messages (Waveshed tab)"
                    + (" and in the engine log file below" if log_path else "")
                    + ". Please include it when you report the problem.")
    details = f"{program} exited with code {returncode}{what}."
    if log_path:
        details += f"\nEngine log: {log_path}"
    tail = (output or "").strip("\n")
    if tail.strip():
        details += "\n\nLast engine output:\n" + tail
    return with_details(summary, details)


def find_binary(name: str) -> str:
    """Return the full path to the binary *name*.

    Parameters
    ----------
    name:
        One of ``aether_core``, ``aether_converter``, or ``aether_export``
        (without the ``.exe`` suffix on Windows — it is appended
        automatically).

    Raises
    ------
    RuntimeError
        If the binary cannot be located on any of the searched paths.
    """
    binary_dir = discover_binary_dir()
    if binary_dir is not None:
        full_path = os.path.join(binary_dir, _binary_name(name))
        if os.path.isfile(full_path):
            # Absolute: engines run with their own working directory
            # (private_dirs.engine_cwd), where a relative program path
            # (a relative "Binary directory" setting) would name nothing.
            return os.path.abspath(full_path)

    # Fallback: try individual PATH lookup (never the current directory)
    exe = _which(_binary_name(name))
    if exe is not None:
        return exe

    raise RuntimeError(with_details(
        "The Aether engine is not installed, or Waveshed cannot find it.\n\n"
        + INSTALL_STEPS,
        f"Missing program: {_binary_name(name)}",
    ))


def missing_binaries(names: Sequence[str] = REQUIRED_BINARIES) -> List[str]:
    """Names from *names* that cannot be resolved, in the order given.

    Same resolution order as :func:`find_binary`, so a name absent here is one
    that a run would fail on.
    """
    absent = []
    for name in names:
        try:
            find_binary(name)
        except RuntimeError:
            absent.append(name)
    return absent


def _searched_locations() -> List[str]:
    """The places :func:`discover_binary_dir` looks, for a diagnostic message."""
    return [
        f"Settings → engine directory: {QgsSettings().value('waveshed/binary_dir', None) or '(not set)'}",
        f"AETHER_BIN_DIR: {os.environ.get('AETHER_BIN_DIR') or '(not set)'}",
        f"Default install: {DEFAULT_INSTALL_DIR}",
        f"Plugin bin/: {_plugin_bin_dir()}",
        "System PATH",
    ]


def binaries_warning(names: Sequence[str] = REQUIRED_BINARIES) -> Optional[str]:
    """A message naming the engine binaries that are missing, or None.

    Worth checking before a run starts rather than when a binary is first
    needed: terrain preparation silently falls back to the slow QGIS raster
    path when ``aether_converter`` cannot be found, so without this the user
    waits through the whole extract before anything mentions a missing engine.
    """
    absent = missing_binaries(names)
    if not absent:
        return None
    return with_details(
        "Waveshed needs the free Aether engine to compute anything, and it "
        "is not installed yet (or Waveshed cannot find it).\n\n"
        + INSTALL_STEPS,
        f"Missing: {', '.join(absent)}\n"
        "Searched:\n  " + "\n  ".join(_searched_locations()),
    )


#: What :func:`setup_problems` can report.
SETUP_ENGINE = "engine"
SETUP_KEY = "key"


def setup_problems(binaries: Sequence[str] = REQUIRED_BINARIES,
                   need_key: bool = True) -> List[str]:
    """What is not set up yet: :data:`SETUP_ENGINE` and/or :data:`SETUP_KEY`.

    File checks and the key's structural check only — no engine launch, so
    it is safe on the GUI thread (dialog open, Run click).
    """
    from . import api_key
    problems = []
    if missing_binaries(binaries):
        problems.append(SETUP_ENGINE)
    if need_key and api_key.key_problem() is not None:
        problems.append(SETUP_KEY)
    return problems


def setup_warning(binaries: Sequence[str] = REQUIRED_BINARIES,
                  need_key: bool = True) -> Optional[str]:
    """One message for everything a run still needs (engine, API key), or None.

    The user's part first — what is missing and the steps, each naming the
    button the error box adds (:func:`message_actions`) — the searched paths
    and the key validator's words after :data:`DETAILS_HEADER`.
    """
    from . import api_key
    problems = setup_problems(binaries, need_key)
    if not problems:
        return None
    key_issue = api_key.key_problem() if SETUP_KEY in problems else None
    if problems == [SETUP_ENGINE]:
        return binaries_warning(binaries)
    if problems == [SETUP_KEY]:
        summary, detail = key_issue
        return with_details(
            f"Waveshed needs an API key to run analyses. {summary}\n\n"
            + api_key.key_steps(), detail)
    engine = split_details(binaries_warning(binaries) or "")
    summary, detail = key_issue
    return with_details(
        "Before the first analysis, Waveshed needs two things that are not "
        "set up yet.\n\n"
        "1) The Aether engine \u2014 click \"Download engine\" below "
        "(Settings \u2192 Download Binaries), accept its licence (EULA); it "
        "downloads and installs by itself.\n\n"
        f"2) An API key \u2014 {summary} Click \"{api_key.ENTER_KEY_BUTTON}\" "
        "below (Settings \u2192 API Key). No key yet? \"Get API Key\" there "
        f"opens {api_key.GET_API_KEY_URL}. Paste it and click \"Save\".\n\n"
        "Then run again.",
        "\n\n".join(x for x in (engine[1], detail) if x))


def _fingerprint_error_message(returncode: int, stdout: str, stderr: str) -> str:
    """Classify a failed ``aether_core --fingerprint`` run into a user message.

    Pure (no subprocess or IO) so it can be unit-tested directly. It draws the
    important distinction between an engine that is *too old* to understand the
    ``--fingerprint`` flag and a genuine fingerprint *computation* failure:

    * Too old — the flag postdates this binary, so clap rejects it as an
      unknown argument (typically exit code 2, stderr like
      ``error: unexpected argument '--fingerprint' found``). The fix is to
      update the engine, so we say exactly that.
    * Compute failure — the current engine understands the flag but cannot
      build a fingerprint, reported as exit 1 with ``[E:...]`` on stderr. That
      message is already actionable, so we surface it verbatim rather than
      wrongly telling the user to update a binary that is not the problem.

    The ``--help`` heuristic is deliberately paired with a ``fingerprint``
    mention so it matches clap's "try '--help'" footer without also matching a
    compute error, whose text mentions "fingerprint" but never ``--help``.
    """
    detail = (stderr or stdout or "").strip()
    blob = f"{stdout}\n{stderr}".lower()

    engine_too_old = (
        returncode == 2
        or "unexpected argument" in blob
        or "unrecognized" in blob
        or "for more information, try" in blob
        or ("--help" in blob and "fingerprint" in blob)
        or ("error:" in blob and "argument" in blob)
    )
    if engine_too_old:
        return (
            "This Aether engine build does not support fingerprint reporting "
            "(needs engine v0.4.2 or newer). Update the engine binaries via "
            "Settings → Download binaries, then try again."
        )

    return (
        f"aether_core --fingerprint exited with code {returncode}"
        + (f": {detail}" if detail else ".")
    )


def engine_error_hint(output: str, returncode: Optional[int] = None) -> str:
    """Return an actionable hint for a known ``aether_core`` failure, or ``""``.

    Pure (no subprocess or IO) so it can be unit-tested directly. Appended to
    the engine's own ``[E:...]`` tail by every caller that runs a job, so the
    user learns *what to do* rather than only what the engine refused.

    Known case — ``[E:Unsupported resolution 90m. Allowed: [2.0, 5.0, 10.0,
    30.0]]``: engines up to v0.4.2 carried a hardcoded resolution list on the
    native GPU path that contradicted the engine contract (any positive value)
    and the plugin's own offer of 90 m / 250 m. The list is gone in newer
    builds, so the fix is an engine update, not a plugin setting.
    """
    if "unsupported resolution" in (output or "").lower():
        return (
            "\n\nThe installed Aether engine is too old for this resolution: "
            "it only accepts 2, 5, 10 and 30 m on the GPU path (fixed in "
            f"engine {COARSE_RESOLUTION_MIN_ENGINE}).\n\n"
            "What to do: Update the engine (Settings \u2192 Download "
            "binaries), or pick one of those resolutions for this run."
        )
    if macos_oom_kill(output, returncode):
        return (
            "\n\nmacOS most likely stopped the engine because the run ran out "
            "of memory (the engine was already running when it was killed). "
            "Reduce the range or use a coarser resolution, or lower the "
            "memory budget in Settings; Activity Monitor (Memory tab) shows "
            "the pressure."
        )
    return macos_launch_hint(output, force=returncode in _SIGKILL_CODES)


#: Exit codes of a SIGKILL'd child: -9 from ``subprocess``, 137 via a shell.
_SIGKILL_CODES = (-9, 137)

#: Fragments only Gatekeeper/quarantine produces (not a bare SIGKILL).
_MACOS_QUARANTINE_SIGNS = (
    "cannot be opened", "cannot be verified", "not verified",
    "malicious software", "quarantine", "operation not permitted",
)


def macos_oom_kill(output: str, returncode: Optional[int]) -> bool:
    """True when a macOS engine SIGKILL looks like memory pressure (jetsam).

    Gatekeeper kills at launch, before the engine prints anything; an engine
    that produced output was already running, so a SIGKILL is most likely the
    system reclaiming memory. A quarantine-specific message overrides this.
    """
    if platform.system() != "Darwin" or returncode not in _SIGKILL_CODES:
        return False
    text = (output or "").lower()
    if any(sign in text for sign in _MACOS_QUARANTINE_SIGNS):
        return False
    return any(
        line.strip() and "killed" not in line for line in text.splitlines()
    )


#: Output fragments of a macOS launch that Gatekeeper (quarantine) blocked or
#: killed: the shell's "Killed: 9", the system dialog text, a SIGKILL'd child.
_MACOS_BLOCKED_SIGNS = (
    "killed: 9", "sigkill", "signal 9", "cannot be opened",
    "operation not permitted", "cannot be verified", "not verified",
    "malicious software", "quarantine",
)


def macos_launch_hint(output: str, binary_dir: Optional[str] = None,
                      force: bool = False) -> str:
    """The manual quarantine fix, when a macOS engine launch looks blocked.

    Waveshed ships no notarized engine (by decision); quarantine clearing is
    what makes it run (:func:`prepare_engine_dir`). Should that not have
    worked, the user gets the one command that fixes it. *force* skips the
    output match (a launch killed by a signal has no output to match).
    Returns ``""`` off macOS or when nothing points at Gatekeeper.
    """
    if platform.system() != "Darwin":
        return ""
    text = (output or "").lower()
    if not force and not any(sign in text for sign in _MACOS_BLOCKED_SIGNS):
        return ""
    directory = binary_dir or discover_binary_dir() or DEFAULT_INSTALL_DIR
    return (
        "\n\nmacOS may have blocked the Aether engine (download quarantine). "
        "Open Terminal and run:\n"
        f'    xattr -cr "{directory}"\n'
        "then try again."
    )


def engine_message_action(message: str) -> Optional[str]:
    """What a user-facing engine message asks the user to do, for a button.

    ``"update"`` when it tells them to update the engine (too old, unsupported
    resolution, no ``--fingerprint``), ``"install"`` when the engine is missing,
    else ``None``. Every such message names the Settings "Download binaries"
    step, which is what this keys on.
    """
    text = split_details(message or "")[0].lower()
    if "download binaries" not in text:
        return None
    return "update" if "update" in text else "install"


def message_actions(message: str) -> List[str]:
    """Every button a run-error message asks for, in order: the engine one
    (:func:`engine_message_action`) and ``"key"`` when its summary names the
    "Enter API key" button (``api_key.ENTER_KEY_BUTTON``)."""
    from . import api_key
    actions = []
    engine = engine_message_action(message)
    if engine:
        actions.append(engine)
    summary = split_details(message or "")[0].lower()
    if f'"{api_key.ENTER_KEY_BUTTON.lower()}"' in summary:
        actions.append("key")
    return actions


def read_machine_fingerprint(timeout: float = 10.0) -> str:
    """Return this machine's Aether engine fingerprint (64-char lowercase hex).

    Locates ``aether_core`` via :func:`find_binary` and runs
    ``aether_core --fingerprint`` — a probe that prints the hardware
    fingerprint and exits 0 without needing a license. The fingerprint is what
    a user sends to request a machine-locked (node-locked) license key.

    Parameters
    ----------
    timeout:
        Seconds to wait for the probe before giving up (default 10).

    Raises
    ------
    RuntimeError
        If the binary cannot be located, the process exits non-zero or times
        out, or stdout is not a 64-character lowercase-hex string.
    """
    exe = find_binary("aether_core")
    try:
        result = subprocess.run(  # nosec B603 — engine binary from binary_manager, args are our own
            [exe, "--fingerprint"],
            capture_output=True, text=True, timeout=timeout, check=False,
            stdin=subprocess.DEVNULL, cwd=private_dirs.engine_cwd(),
            env=private_dirs.engine_env(),
            creationflags=_no_window_flags(),
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            f"aether_core --fingerprint timed out after {timeout:g}s."
        ) from exc
    except OSError as exc:
        raise RuntimeError(
            f"Could not run aether_core --fingerprint: {exc}"
        ) from exc

    if result.returncode != 0:
        message = _fingerprint_error_message(
            result.returncode, result.stdout or "", result.stderr or ""
        )
        QgsMessageLog.logMessage(message, TAG, Qgis.MessageLevel.Warning)
        raise RuntimeError(message)

    fingerprint = (result.stdout or "").strip()
    if len(fingerprint) != 64 or any(c not in "0123456789abcdef" for c in fingerprint):
        raise RuntimeError(
            "aether_core --fingerprint did not return a valid 64-character "
            f"hex fingerprint (got {fingerprint!r})."
        )

    QgsMessageLog.logMessage(
        f"Machine fingerprint: {fingerprint}", TAG, Qgis.MessageLevel.Info
    )
    return fingerprint


# ---------------------------------------------------------------------------
# Plugin version (for manifest min_plugin_version checks)
# ---------------------------------------------------------------------------

def _read_plugin_version() -> str:
    """Return the plugin version from metadata.txt (fallback constant on error)."""
    meta = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "metadata.txt",
    )
    try:
        with open(meta, encoding="utf-8") as fh:
            for line in fh:
                if line.strip().startswith("version="):
                    return line.split("=", 1)[1].strip()
    except OSError:
        pass
    return _FALLBACK_PLUGIN_VERSION


def _version_tuple(version: str) -> tuple[int, ...]:
    """Parse a dotted version into an int tuple; non-numeric parts become 0."""
    parts: list[int] = []
    for chunk in str(version).strip().split("."):
        digits = "".join(c for c in chunk if c.isdigit())
        parts.append(int(digits) if digits else 0)
    return tuple(parts)


def compare_versions(a: str, b: str) -> int:
    """Return -1, 0 or 1 for ``a`` <, ==, > ``b`` (dotted numeric versions)."""
    ta, tb = _version_tuple(a), _version_tuple(b)
    length = max(len(ta), len(tb))
    ta = ta + (0,) * (length - len(ta))
    tb = tb + (0,) * (length - len(tb))
    return (ta > tb) - (ta < tb)


def is_plugin_outdated(min_plugin_version: Optional[str]) -> bool:
    """True if *min_plugin_version* is newer than the installed plugin."""
    if not min_plugin_version:
        return False
    return compare_versions(_read_plugin_version(), min_plugin_version) < 0


# ---------------------------------------------------------------------------
# Manifest fetch & asset selection
# ---------------------------------------------------------------------------

def detect_platform() -> tuple[str, str]:
    """Return the engine ``(platform, arch)`` pair for the running system.

    Raises
    ------
    RuntimeError
        If the platform is unsupported. Intel macOS gets a dedicated message
        because the Aether engine ships for Apple Silicon (arm64) only.
    """
    system = platform.system()
    machine = platform.machine()
    if system == "Darwin" and machine != "arm64":
        raise RuntimeError(
            "Intel macOS is not supported. The Aether engine is available "
            "for macOS on Apple Silicon (arm64) only."
        )
    pair = PLATFORM_MAP.get((system, machine))
    if pair is None:
        raise RuntimeError(
            f"Unsupported platform: {system} {machine}. Supported platforms: "
            f"Windows x64, Linux x64, macOS arm64."
        )
    return pair


def validate_manifest(data: object) -> dict:
    """Validate the parsed manifest and return it.

    Raises
    ------
    RuntimeError
        If the manifest is malformed or an unsupported schema version.
    """
    if not isinstance(data, dict):
        raise RuntimeError("Malformed release manifest (expected a JSON object).")
    schema = data.get("schema_version")
    if schema is not None and schema != 1:
        raise RuntimeError(
            f"Unsupported manifest schema_version {schema!r} (expected 1). "
            f"Please update the Waveshed plugin."
        )
    if not data.get("version"):
        raise RuntimeError("Release manifest is missing the 'version' field.")
    assets = data.get("assets")
    if not isinstance(assets, list) or not assets:
        raise RuntimeError("Release manifest contains no assets.")
    if "sequence" in data and _manifest_sequence(data["sequence"]) is None:
        raise RuntimeError(
            f"Malformed release manifest (sequence {data['sequence']!r} is not "
            f"a whole number from 1 to {MAX_MANIFEST_SEQUENCE})."
        )
    return data


def select_asset(
    manifest: dict, plat_arch: Optional[tuple[str, str]] = None
) -> dict:
    """Return the manifest asset for the current (or given) platform.

    Parameters
    ----------
    manifest:
        A validated manifest dict.
    plat_arch:
        Optional ``(platform, arch)`` override, mainly for tests. When
        omitted it is resolved with :func:`detect_platform`.

    Raises
    ------
    RuntimeError
        If no asset matches the platform.
    """
    plat, arch = plat_arch if plat_arch is not None else detect_platform()
    for asset in manifest.get("assets", []):
        if asset.get("platform") == plat and asset.get("arch") == arch:
            return asset
    raise RuntimeError(
        f"The release manifest has no Aether engine build for {plat}/{arch}."
    )


#: Callable[[str], tuple[Optional[int], bytes, str]] — (HTTP status or None,
#: body, error message or "") — the seam the signature check fetches through.
HttpGet = Callable[[str], "tuple[Optional[int], bytes, str]"]


def _http_get(url: str) -> tuple[Optional[int], bytes, str]:
    """GET *url* through the QGIS network stack (proxy settings honoured).

    Returns ``(status, body, error)``: *status* is the HTTP status code (None
    when no response arrived), *error* is empty on success. Never raises for
    network or HTTP failures — callers decide what a 404 means.
    """
    from qgis.core import QgsBlockingNetworkRequest
    from qgis.PyQt.QtCore import QUrl
    from qgis.PyQt.QtNetwork import QNetworkRequest

    request = QgsBlockingNetworkRequest()
    err = request.get(QNetworkRequest(QUrl(url)))
    reply = request.reply()
    status = None
    try:
        code = reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute)
        status = int(code) if code is not None else None
    except (TypeError, ValueError, AttributeError):
        status = None
    body = bytes(reply.content())
    if err != QgsBlockingNetworkRequest.ErrorCode.NoError:
        return status, body, request.errorMessage() or f"HTTP {status}"
    return status, body, ""


_SEMVER_RE = re.compile(r"\d+\.\d+\.\d+")


def verify_manifest_signature(
    raw: bytes,
    manifest: dict,
    trusted_keys: Optional[Sequence[str]] = None,
    fetch: Optional[HttpGet] = None,
) -> str:
    """Check the detached Ed25519 signature of the manifest bytes *raw*.

    The signature lives at :data:`MANIFEST_SIG_URL` for the manifest's own
    version and covers ``MANIFEST_SIG_CONTEXT + raw``. Rules:

    * valid signature by a key in *trusted_keys* (default
      :data:`release_keys.MANIFEST_PUBLIC_KEYS`) → accepted;
    * bad signature, untrusted key or malformed signature file → refused;
    * no signature (HTTP 404) → refused, whatever version the manifest names;
    * any other failure to fetch the signature → refused ("try again").

    Returns ``"signed"``. Raises :class:`RuntimeError` when the manifest must
    not be used.
    """
    from . import ed25519, release_keys

    if trusted_keys is None:
        trusted_keys = release_keys.MANIFEST_PUBLIC_KEYS
    fetch = fetch or _http_get

    version = str(manifest.get("version", "")).strip()
    if not _SEMVER_RE.fullmatch(version):
        raise RuntimeError(
            f"Refusing the release manifest: version {version!r} is not a "
            "plain X.Y.Z version."
        )
    sig_url = MANIFEST_SIG_URL.format(version=version)
    status, body, error = fetch(sig_url)

    if status == 404:
        raise RuntimeError(
            f"Refusing the release manifest for engine {version}: it has no "
            "signature, and every release must be signed. If a release is "
            "being published right now, try again in a few minutes."
        )
    if error:
        raise RuntimeError(
            f"Could not fetch the release manifest signature ({sig_url}): "
            f"{error}. The manifest was not used; please try again later."
        )

    try:
        doc = json.loads(body.decode("utf-8"))
        if not isinstance(doc, dict):
            raise ValueError("not a JSON object")
        if doc.get("alg") != "ed25519" or doc.get("context") != "waveshed-manifest-v1":
            raise ValueError("unsupported algorithm or context")
        public_key = bytes.fromhex(str(doc.get("public_key", "")))
        signature = base64.b64decode(str(doc.get("signature", "")), validate=True)
        if len(public_key) != 32 or len(signature) != 64:
            raise ValueError("wrong key or signature length")
    except (ValueError, UnicodeDecodeError, binascii.Error) as exc:
        raise RuntimeError(
            f"Refusing the release manifest: its signature file is malformed ({exc})."
        ) from exc

    trusted = {k.strip().lower() for k in trusted_keys}
    if public_key.hex() not in trusted:
        raise RuntimeError(
            "Refusing the release manifest: it is signed by a key this plugin "
            "does not trust. Update the Waveshed plugin, or contact "
            "info@waveshed.io if this persists."
        )
    if not ed25519.verify(public_key, MANIFEST_SIG_CONTEXT + raw, signature):
        raise RuntimeError(
            "Refusing the release manifest: its signature does not match. The "
            "manifest may have been altered in transit; nothing was downloaded."
        )
    QgsMessageLog.logMessage(
        f"Release manifest {version} signature verified (key {public_key.hex()[:16]}…).",
        TAG, Qgis.MessageLevel.Info,
    )
    return "signed"


def parse_manifest_bytes(raw: bytes) -> dict:
    """Parse and structurally validate manifest bytes (no signature check)."""
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise RuntimeError(f"Release manifest is not valid JSON: {exc}") from exc
    return validate_manifest(data)


def fetch_manifest(url: str = MANIFEST_URL, fetch: Optional[HttpGet] = None) -> dict:
    """Fetch, validate and signature-check the release manifest from waveshed.io.

    The single entry point for every manifest consumer (Download, the startup
    update check, Settings → Check for updates), so none of them can use an
    unverified manifest. Uses :class:`QgsBlockingNetworkRequest` so the QGIS
    network stack (and the user's proxy configuration) is honoured. Safe to
    call from a worker thread.

    Raises
    ------
    RuntimeError
        On network error, a malformed manifest, a failed signature check
        (see :func:`verify_manifest_signature`), or a manifest older than one
        this profile accepted before (see :func:`check_manifest_sequence`).
    """
    fetch = fetch or _http_get
    QgsMessageLog.logMessage(
        f"Fetching engine manifest {url}", TAG, Qgis.MessageLevel.Info
    )
    status, raw, error = fetch(url)
    if error:
        raise RuntimeError(
            f"Failed to fetch the release manifest from {url}: {error}"
        )
    data = parse_manifest_bytes(raw)
    verify_manifest_signature(raw, data, fetch=fetch)
    # Only now: an unsigned or wrongly signed manifest must not reach this.
    check_manifest_sequence(data)
    return data


# ---------------------------------------------------------------------------
# SHA-256 verification (mandatory, fail-closed)
# ---------------------------------------------------------------------------

def _is_hex_sha256(value: object) -> bool:
    """True if *value* is a 64-character hexadecimal string."""
    if not isinstance(value, str) or len(value) != 64:
        return False
    try:
        int(value, 16)
    except ValueError:
        return False
    return True


def verify_sha256(file_path: str, expected: object) -> None:
    """Verify *file_path* against the expected SHA-256 digest.

    Fail-closed: a missing, non-hexadecimal (e.g. placeholder), or mismatched
    digest raises :class:`RuntimeError`. Callers delete the file on failure.
    """
    if not _is_hex_sha256(expected):
        raise RuntimeError(
            "Refusing to install: the release manifest does not provide a "
            "valid SHA-256 checksum for this asset (missing or placeholder). "
            "Please try again later or contact waveshed.io."
        )

    digest = hashlib.sha256()
    with open(file_path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    actual = digest.hexdigest()

    if actual.lower() != expected.lower():
        raise RuntimeError(
            "SHA-256 verification failed for the downloaded engine archive "
            f"(expected {expected.lower()}, got {actual}). The download was "
            "aborted."
        )


# ---------------------------------------------------------------------------
# Download & install
# ---------------------------------------------------------------------------

def _download_to_file(
    url: str, dest_path: str, progress_cb: Optional[ProgressCallback] = None
) -> None:
    """Download *url* to *dest_path* via QgsBlockingNetworkRequest."""
    from qgis.core import QgsBlockingNetworkRequest
    from qgis.PyQt.QtCore import QUrl
    from qgis.PyQt.QtNetwork import QNetworkRequest

    request = QgsBlockingNetworkRequest()
    if progress_cb is not None:
        request.downloadProgress.connect(
            lambda received, total: progress_cb(int(received), int(total))
        )
    err = request.get(QNetworkRequest(QUrl(url)))
    if err != QgsBlockingNetworkRequest.ErrorCode.NoError:
        raise RuntimeError(
            f"Failed to download the Aether engine from {url}: "
            f"{request.errorMessage()}"
        )
    with open(dest_path, "wb") as fh:
        fh.write(bytes(request.reply().content()))


def download_engine(
    manifest: dict,
    asset: dict,
    target_dir: str = DEFAULT_INSTALL_DIR,
    progress_cb: Optional[ProgressCallback] = None,
) -> str:
    """Download, verify, and install the Aether engine described by *asset*.

    This performs the download only. Callers MUST obtain the user's consent to
    the engine EULA first (handled by the Settings dialog), and must pass a
    manifest that came through :func:`fetch_manifest` (signature-checked).

    Pipeline: host pin -> download -> size check (warn-only) -> SHA-256
    (fail-closed) -> extract into a staging dir inside *target_dir* -> all
    binaries present -> chmod +x -> clear OS download quarantine ->
    ``revocation.bin`` (fail-soft) -> ``aether_core --version`` must report the
    manifest's version -> swap the staged files into place -> persist settings
    -> prerequisites (logged).

    The swap is all-or-nothing (:func:`_install_staged`): a failure at any
    step leaves the previous install exactly as it was, so an update can never
    leave a mix of old and new binaries behind.

    Returns the install directory. Raises :class:`RuntimeError` on any hard
    failure (the downloaded archive and the staging dir are always removed).
    """
    target_dir = os.path.expanduser(target_dir)
    os.makedirs(target_dir, exist_ok=True)
    _cleanup_stale_backups(target_dir)

    url = asset.get("url")
    if not url:
        raise RuntimeError("Selected manifest asset has no download URL.")
    if not str(url).startswith(RELEASES_URL_PREFIX):
        raise RuntimeError(
            f"Refusing to download the engine from {url}: engine archives are "
            f"only accepted from {RELEASES_URL_PREFIX}."
        )
    version = manifest.get("version", "?")

    # Nothing in the manifest is allowed to choose a filesystem path (defence
    # in depth behind the signature). Joining asset["filename"] onto the temp
    # dir let a value like "../../home/<user>/.bashrc" resolve outside it, and
    # the response body is written there BEFORE verify_sha256 runs, with the
    # `finally` below then deleting it: an arbitrary file clobber-and-delete
    # driven by a network response. Sanitise it to a basename for the log, and
    # download to a name we generate. mkstemp also creates the file
    # exclusively, so the temp path cannot be pre-created as a symlink to
    # somewhere else.
    asset_name = os.path.basename(str(asset.get("filename") or "")).strip()
    handle, zip_path = tempfile.mkstemp(prefix="aether-engine-", suffix=".zip")
    os.close(handle)

    QgsMessageLog.logMessage(
        f"Downloading Aether engine {version} "
        f"({asset_name or 'engine archive'}) from {url}",
        TAG, Qgis.MessageLevel.Info,
    )

    # 1. Download (remove the temp file on any failure)
    try:
        _download_to_file(url, zip_path, progress_cb)
    except Exception:
        if os.path.exists(zip_path):
            os.remove(zip_path)
        raise

    # Staged inside the target so the final moves stay on one filesystem
    # (os.replace is then a rename, never a copy) and need no write access to
    # the target's parent.
    staging = tempfile.mkdtemp(prefix=STAGING_PREFIX, dir=target_dir)
    try:
        try:
            # 2. Size check (warn-only)
            expected_size = asset.get("size_bytes")
            if isinstance(expected_size, int) and expected_size > 0:
                actual_size = os.path.getsize(zip_path)
                if actual_size != expected_size:
                    QgsMessageLog.logMessage(
                        f"Downloaded size {actual_size} != manifest size_bytes "
                        f"{expected_size} (continuing).",
                        TAG, Qgis.MessageLevel.Warning,
                    )

            # 3. SHA-256 (mandatory, fail-closed)
            verify_sha256(zip_path, asset.get("sha256"))

            # Windows: clear any Mark-of-the-Web on the downloaded zip *before*
            # extracting, so the extracted files cannot inherit it. No-op
            # elsewhere and when the stream is absent.
            if platform.system() == "Windows":
                _clear_quarantine(staging, [zip_path])

            # 4. Extract into the staging dir
            try:
                with zipfile.ZipFile(zip_path, "r") as zf:
                    zf.extractall(staging)
                    extracted_files = [
                        os.path.join(staging, name)
                        for name in zf.namelist()
                        if not name.endswith("/")
                    ]
            except zipfile.BadZipFile as exc:
                raise RuntimeError(
                    f"Downloaded file is not a valid ZIP archive: {exc}"
                ) from exc
        finally:
            if os.path.exists(zip_path):
                os.remove(zip_path)

        # 5. The archive must hold the whole engine
        missing = [b for b in REQUIRED_BINARIES if not _dir_has_binary(staging, b)]
        if missing:
            raise RuntimeError(
                "The downloaded engine archive is incomplete (missing: "
                f"{', '.join(missing)}). Nothing was installed."
            )

        # 6. Executable bit + OS download quarantine (macOS xattr / Windows
        #    Mark-of-the-Web; a no-op on Linux).
        _make_executable(staging)
        _clear_quarantine(staging, extracted_files)

        # 7. Signed licence revocation list from the manifest -> revocation.bin
        #    (fail-soft: absent/malformed is logged, never fatal). Written into
        #    the staging dir so it is swapped in together with the binaries.
        write_revocation_file(manifest, staging)

        # 8. The staged engine must run and be the version we were promised.
        _verify_staged_version(staging, str(version))

        # 9. Swap into place (all-or-nothing)
        _install_staged(staging, target_dir)
    finally:
        shutil.rmtree(staging, ignore_errors=True)

    # 10. Persist install location and engine version
    settings = QgsSettings()
    settings.setValue("waveshed/binary_dir", target_dir)
    settings.setValue("waveshed/installed_engine_version", version)

    QgsMessageLog.logMessage(
        f"Aether engine {version} installed to {target_dir}",
        TAG, Qgis.MessageLevel.Info,
    )

    # 11. Prerequisites (GPU drivers etc.) — reported, the install stands.
    check_prerequisites(target_dir)

    return target_dir


#: Prefix of the staging dir an engine archive is extracted into.
STAGING_PREFIX = ".waveshed-staging-"

#: Infix of the backup name a replaced file gets during the swap.
BACKUP_INFIX = ".waveshed-old-"


def _make_executable(directory: str) -> None:
    """Set the executable bit on every required binary in *directory* (POSIX).

    Archives that went through a browser or a non-POSIX unzip can lose the
    bit; MPT_SIGMA's KADAS plugin does the same on every load.
    """
    if platform.system() == "Windows":
        return
    for name in REQUIRED_BINARIES:
        path = os.path.join(directory, name)
        try:
            if os.path.isfile(path):
                current = os.stat(path).st_mode
                os.chmod(path, current | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        except OSError as exc:
            QgsMessageLog.logMessage(
                f"Could not make {path} executable: {exc}",
                TAG, Qgis.MessageLevel.Warning,
            )


def prepare_engine_dir(binary_dir: Optional[str]) -> None:
    """Make an engine directory runnable on macOS: ``chmod +x`` + clear quarantine.

    Waveshed ships the engine ad-hoc signed and NOT notarized (a deliberate
    decision), so a copy that reached the disk through a browser carries the
    ``com.apple.quarantine`` attribute and Gatekeeper refuses to launch it.
    Our own download clears it, but a user who unzipped a browser download and
    pointed Settings at it (Browse, Auto-detect, ``AETHER_BIN_DIR``) would be
    stuck — so, like MPT_SIGMA, this runs at plugin load, after Browse /
    Auto-detect, and before every ``--version`` probe. Best effort, never
    raises; a no-op on Windows and Linux (Linux needs only the executable bit,
    which a ZIP extract by us already sets).
    """
    if not binary_dir or platform.system() != "Darwin":
        return
    try:
        # Only a folder that holds the engine: ``xattr -cr`` is recursive, and
        # Browse hands over whatever folder was picked (a slip to ~/Downloads
        # would strip the quarantine mark off every download in it; A8).
        if not os.path.isdir(binary_dir) or not _dir_has_all_binaries(binary_dir):
            return
        _make_executable(binary_dir)
        _clear_quarantine(binary_dir, [])
    except Exception as exc:  # noqa: BLE001 — must never break a caller
        QgsMessageLog.logMessage(
            f"Could not prepare the engine directory {binary_dir}: {exc}",
            TAG, Qgis.MessageLevel.Warning,
        )


def _verify_staged_version(staging: str, expected: str) -> None:
    """``aether_core --version`` from *staging* must name *expected*.

    A staged engine that cannot run at all, or reports another version than
    the manifest promised, is never swapped in.
    """
    exe = os.path.abspath(os.path.join(staging, _binary_name("aether_core")))
    try:
        result = subprocess.run(  # nosec B603 — staged engine binary, args are our own
            [exe, "--version"], capture_output=True, text=True,
            timeout=15, check=False,
            stdin=subprocess.DEVNULL, cwd=private_dirs.engine_cwd(),
            env=private_dirs.engine_env(),
            creationflags=_no_window_flags(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(
            f"The downloaded engine could not be started ({exc}). Nothing was "
            "installed." + macos_launch_hint(str(exc), staging, force=True)
        ) from exc
    found = parse_engine_version(result.stdout) if result.returncode == 0 else None
    if found is None:
        detail = (result.stderr or result.stdout or "").strip()
        raise RuntimeError(
            f"The downloaded engine did not answer --version (exit "
            f"{result.returncode}{': ' + detail if detail else ''}). Nothing "
            "was installed." + macos_launch_hint(
                detail, staging, force=result.returncode < 0)
        )
    if _SEMVER_RE.fullmatch(expected) and compare_versions(found, expected) != 0:
        raise RuntimeError(
            f"The downloaded engine reports version {found}, but the release "
            f"manifest promised {expected}. Nothing was installed."
        )
    QgsMessageLog.logMessage(
        f"Staged engine answers aether_core {found}", TAG, Qgis.MessageLevel.Info,
    )


def _staged_files(staging: str) -> list[str]:
    """Every file below *staging*, as paths relative to it."""
    out = []
    for root, _dirs, files in os.walk(staging):
        for name in files:
            out.append(os.path.relpath(os.path.join(root, name), staging))
    return sorted(out)


def _assert_not_in_use(target_dir: str, rel_files: Sequence[str]) -> None:
    """Windows: refuse up front when a file to be replaced is locked.

    A running ``aether_core.exe`` (or a DLL it loaded) cannot be opened for
    writing, so it is detected here before anything is touched. POSIX can
    replace a running binary safely, so this is Windows-only.
    """
    if platform.system() != "Windows":
        return
    for rel in rel_files:
        path = os.path.join(target_dir, rel)
        if not os.path.isfile(path):
            continue
        try:
            with open(path, "r+b"):
                pass
        except OSError as exc:
            raise RuntimeError(
                f"Cannot update the engine: {path} is in use or read-only "
                f"({exc}). Wait for running analyses to finish (or close "
                "them), then try again. The current engine was left as it was."
            ) from exc


def _install_staged(staging: str, target_dir: str) -> None:
    """Move every staged file into *target_dir*, all-or-nothing.

    Phase 1 renames each file that will be replaced to a backup name, phase 2
    moves the staged files in. Any failure rolls both phases back, so the
    previous install is left exactly as it was. Files in *target_dir* the
    archive does not contain (a ``license.key`` next to ``aether_core``, a
    previous ``revocation.bin``) are never touched. Backups are deleted at the
    end; one that cannot be deleted yet (Windows keeps a renamed running
    binary locked) is removed by the next install (:func:`_cleanup_stale_backups`).
    """
    rel_files = _staged_files(staging)
    _assert_not_in_use(target_dir, rel_files)

    token = os.urandom(4).hex()
    backups: list[tuple[str, str]] = []
    moved: list[str] = []
    try:
        for rel in rel_files:
            dst = os.path.join(target_dir, rel)
            if os.path.lexists(dst):
                bak = dst + BACKUP_INFIX + token
                os.rename(dst, bak)
                backups.append((dst, bak))
        for rel in rel_files:
            dst = os.path.join(target_dir, rel)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            os.replace(os.path.join(staging, rel), dst)
            moved.append(dst)
    except OSError as exc:
        for dst in moved:
            try:
                os.remove(dst)
            except OSError:
                pass
        for dst, bak in reversed(backups):
            try:
                os.replace(bak, dst)
            except OSError as restore_exc:
                QgsMessageLog.logMessage(
                    f"Could not restore {dst} from {bak}: {restore_exc}",
                    TAG, Qgis.MessageLevel.Critical,
                )
        raise RuntimeError(
            f"Installing the engine into {target_dir} failed ({exc}). The "
            "previous engine was restored. If an analysis is running, wait for "
            "it to finish and try again."
        ) from exc

    for _dst, bak in backups:
        try:
            os.remove(bak)
        except OSError:
            QgsMessageLog.logMessage(
                f"Old engine file {bak} is still in use; it is removed by the "
                "next install.", TAG, Qgis.MessageLevel.Info,
            )


def _cleanup_stale_backups(target_dir: str) -> None:
    """Remove leftovers of earlier installs: backups and staging dirs."""
    try:
        for root, dirs, files in os.walk(target_dir):
            for name in list(dirs):
                if name.startswith(STAGING_PREFIX):
                    shutil.rmtree(os.path.join(root, name), ignore_errors=True)
                    dirs.remove(name)
            for name in files:
                if BACKUP_INFIX in name:
                    try:
                        os.remove(os.path.join(root, name))
                    except OSError:
                        pass
    except OSError:
        pass


#: File the engine reads the signed licence revocation list from (next to
#: ``aether_core``; licence format v3, AETHER ``Design Documents/License-v3.md``).
REVOCATION_FILE = "revocation.bin"


def write_revocation_file(manifest: dict, target_dir: str) -> Optional[str]:
    """Write the manifest's signed ``revocation`` list as ``revocation.bin``.

    The manifest carries ``"revocation": {"key_id", "seq", "blob"}`` with
    ``blob`` = base64 of ``key_id u8 || seq u32 || count u16 ||
    licence_id[16 * count] || Ed25519 signature``. Only the layout is checked
    here -- the engine verifies the signature and ignores a list older than
    one it has already seen -- so writing it cannot weaken anything.

    Fail-soft: an absent or malformed field is logged and the install goes on
    (any existing ``revocation.bin`` is left alone). Returns the written path,
    or ``None``.
    """
    rev = manifest.get("revocation") if isinstance(manifest, dict) else None
    if rev is None:
        QgsMessageLog.logMessage(
            "Release manifest has no licence revocation list (nothing to write).",
            TAG, Qgis.MessageLevel.Info,
        )
        return None
    try:
        if not isinstance(rev, dict) or not isinstance(rev.get("blob"), str):
            raise ValueError("no base64 'blob' string")
        blob = base64.b64decode(rev["blob"], validate=True)
        if len(blob) < 71:
            raise ValueError(f"{len(blob)} bytes is too short")
        seq = int.from_bytes(blob[1:5], "big")
        count = int.from_bytes(blob[5:7], "big")
        if len(blob) != 7 + 16 * count + 64:
            raise ValueError("length does not match its entry count")
        if rev.get("key_id") is not None and rev.get("key_id") != blob[0]:
            raise ValueError("key_id does not match the blob")
        if rev.get("seq") is not None and rev.get("seq") != seq:
            raise ValueError("seq does not match the blob")
        path = os.path.join(target_dir, REVOCATION_FILE)
        tmp = path + ".tmp"
        with open(tmp, "wb") as fh:
            fh.write(blob)
        os.replace(tmp, path)
    except (ValueError, binascii.Error, OSError) as exc:
        QgsMessageLog.logMessage(
            f"Skipping the licence revocation list from the manifest: {exc}",
            TAG, Qgis.MessageLevel.Warning,
        )
        return None
    QgsMessageLog.logMessage(
        f"Wrote licence revocation list (seq {seq}, {count} entries) to {path}",
        TAG, Qgis.MessageLevel.Info,
    )
    return path


#: macOS ``xattr`` by its absolute path: a bare name is looked up on ``PATH``,
#: and what runs here un-quarantines executables.
_XATTR = "/usr/bin/xattr"


def _clear_quarantine(target_dir: str, files: list) -> None:
    """Clear OS download-quarantine marks so freshly downloaded binaries run.

    Strictly best-effort and platform-specific: every failure is logged and
    swallowed so it can never fail an otherwise-successful install.

    macOS
        Browsers and Gatekeeper tag downloaded files with a
        ``com.apple.quarantine`` extended attribute, and a quarantined binary
        refuses to launch until it is cleared. The Aether Rust binaries are
        ad-hoc signed, so clearing quarantine is the only blocker between the
        download and a working engine. ``xattr -cr`` clears it recursively.
    Windows
        Strip the Mark-of-the-Web (the NTFS ``Zone.Identifier`` alternate data
        stream) from each path in *files*; deleting the stream is a no-op when
        it is absent. Our own download path never sets MotW, but this covers a
        zip a user fetched via a browser and pointed the plugin at, and costs
        nothing.
    Linux
        Nothing to do beyond the executable bit already set by the caller.
    """
    system = platform.system()

    if system == "Darwin":
        try:
            result = subprocess.run(  # nosec B603 B607 — macOS system xattr, fixed args
                [_XATTR, "-cr", str(target_dir)],
                capture_output=True, text=True, timeout=10, check=False,
            )
        except Exception as exc:  # noqa: BLE001 - must never fail the install
            QgsMessageLog.logMessage(
                f"Could not clear macOS quarantine on {target_dir}: {exc} "
                f"(run 'xattr -cr' manually if the engine will not launch).",
                TAG, Qgis.MessageLevel.Warning,
            )
            return
        if result.returncode == 0:
            QgsMessageLog.logMessage(
                f"Cleared macOS quarantine attribute on {target_dir}",
                TAG, Qgis.MessageLevel.Info,
            )
        else:
            QgsMessageLog.logMessage(
                f"xattr -cr exited {result.returncode} on {target_dir}: "
                f"{(result.stderr or '').strip()} "
                f"(run 'xattr -cr' manually if the engine will not launch).",
                TAG, Qgis.MessageLevel.Warning,
            )

    elif system == "Windows":
        for path in files:
            try:
                os.remove(f"{path}:Zone.Identifier")
            except (FileNotFoundError, OSError):
                # No Mark-of-the-Web stream present (the normal case) — no-op.
                pass

    # Linux: nothing to do — the executable bit set after extraction suffices.


#: First aether_core that solves resolutions outside the legacy GPU list.
#: Engines up to 0.4.2 carried a hardcoded ``[2, 5, 10, 30]`` on the native
#: GPU path (aether-tools docs/CONTRACT.md §1.5, capability gates).
COARSE_RESOLUTION_MIN_ENGINE = "0.4.3"

#: First aether_core that reads inline antenna patterns (``tx.az_pattern_data``
#: / ``tx.el_pattern_data``; AETHER 6975e4e, first tag v0.4.3). Older engines
#: have no ``deny_unknown_fields``: they drop both keys and run isotropic with
#: exit code 0 and no warning — so a run carrying a pattern is refused there.
PATTERN_DATA_MIN_ENGINE = "0.4.3"

#: First aether_core that applies ``propagation.earth_radius_mode: "REAL"``
#: (k = 1) in LOS, Minimum Visible Height, SIMPLE_LOSS and ITM, on GPU and CPU. Older
#: engines run REAL as 4/3 without a warning, so the tabs grey Real out there
#: (``gui/itm_params.earth_radius_unavailable``) and select 4/3.
EARTH_REAL_MIN_ENGINE = "0.5.2"

#: First aether_converter whose download job accepts ``repair_source_tiles``
#: (patch only the listed source tiles into the EXISTING output .abt files).
#: The field is additive: an older converter parses the job, ignores it and
#: re-downloads every listed output tile whole, so the plugin gates on the
#: binary's own ``--version`` instead of sending it blind.
CONVERTER_REPAIR_MIN_VERSION = "0.2.6"

#: First aether_converter with the ``probe`` subcommand (``aether-probe/1``,
#: CONTRACT §1.2a): the folder index reads new/changed GeoTIFF headers through
#: it (``terrain_index.probe_converter``); older or unknown → in-process probes.
CONVERTER_PROBE_MIN_VERSION = "0.2.7"

#: First aether_converter whose download job takes ``buildings_pbf_ready`` /
#: ``buildings_pbf_wait_s`` (toolkit CONTRACT changelog 45, §9b): it reads
#: ``buildings_pbf_dir`` only at its buildings post-pass, after waiting for a
#: marker file there, so Site Analysis fetches the building tiles WHILE the
#: terrain downloads. An older build ignores both fields and burns whatever
#: the directory holds when its terrain is done — gate, never send blind.
CONVERTER_BUILDINGS_READY_MIN_VERSION = "0.2.10"

#: First aether_converter that prints ``[Tile] <name> voids=<n>`` for every
#: tile it writes (toolkit CONTRACT changelog 46; <n> = samples at or below
#: the -5000-count validity floor): a download's non-repair pass after its
#: building burn, an ingest after its void fill. The plugin
#: records the count per pool tile (``terrain_adapter``, the pool's
#: ``voids`` records) instead of reading every tile for voids when it builds
#: a Site Analysis view; an older build prints no such line — the counts
#: stay unknown and the view scans as before.
CONVERTER_TILE_VOIDS_MIN_VERSION = "0.2.11"

#: First aether_converter whose INGEST job takes ``buildings_pbf_ready`` /
#: ``buildings_pbf_wait_s`` (toolkit CONTRACT item 48): it starts its terrain
#: work at once and decodes ``buildings_pbf_dir`` when the marker file
#: appears there, holding finished tiles in memory until then, so Site
#: Analysis's file / folder / rendered routes and the Map Converter's ingest
#: batches launch WHILE the building tiles are fetched. An older build
#: ignores both fields and decodes the directory when it starts — half
#: filled — so gate, never send blind.
CONVERTER_INGEST_BUILDINGS_READY_MIN_VERSION = "0.2.12"

#: First aether_converter that takes ``buildings_pbf_list`` (toolkit CONTRACT
#: changelog 51) on a download job and an ingest BATCH job: the absolute
#: path of a text file naming the building tiles, one ``{z}_{x}_{y}.pbf``
#: per line, read straight from ``buildings_pbf_dir`` (THE store) — so no
#: per-batch view is linked (the owner's run of 2026-11-05: 23.8 s and
#: 24.7 s linking 21,012 and 20,703 tiles on NTFS). The file is the ready
#: signal too (waited for like the marker). An older build does not know
#: the field — gate, never send blind.
CONVERTER_BUILDINGS_LIST_MIN_VERSION = "0.2.14"

#: What an engine older than :data:`COARSE_RESOLUTION_MIN_ENGINE` accepts.
LEGACY_ENGINE_RESOLUTIONS = (2, 5, 10, 30)


class EngineTooOldError(RuntimeError):
    """The installed engine cannot run this job; the message says what to do."""


def parse_engine_version(output: str, name: str = "aether_core") -> Optional[str]:
    """Extract the semver from ``<name> --version`` output, else ``None``.

    The contract line is ``<name> <semver>`` (aether-tools CONTRACT §1.5; every
    binary answers it). Anything else — clap's "unexpected argument" from a
    build too old to know the flag, an empty stdout, a crash banner — reads as
    *unknown*, which callers must treat as the oldest known build, never as
    the newest.
    """
    for line in (output or "").splitlines():
        parts = line.strip().split()
        if len(parts) == 2 and parts[0] == name:
            candidate = parts[1].lstrip("v")
            if re.fullmatch(r"\d+(\.\d+)+", candidate):
                return candidate
    return None


def read_engine_version(timeout: float = 5.0) -> Optional[str]:
    """Return the installed ``aether_core`` version, or ``None`` if unknown.

    Runs ``aether_core --version`` (no license, no GPU). Never raises: a
    missing binary or an engine too old for the flag both yield ``None``.
    """
    try:
        exe = find_binary("aether_core")
    except Exception:  # noqa: BLE001 — a probe must never take the run down
        return None
    return probe_engine_version(os.path.dirname(exe), timeout=timeout)


#: Session cache of successful ``--version`` answers, keyed by the engine
#: binary's identity (path, size, mtime) — a replaced binary (a download, a
#: rebuild, another directory) misses by itself. Each probe launches the engine,
#: which on Windows means an antivirus scan of a ~10 MB exe: the Settings tab used
#: to pay that on every dialog open AND close. Failures are never cached (a fresh
#: .exe still being scanned can time out once and answer the next time).
_VERSION_CACHE: Dict[Tuple[str, int, int], str] = {}


def _exe_identity(exe: str) -> Optional[Tuple[str, int, int]]:
    try:
        st = os.stat(exe)
    except OSError:
        return None
    return (os.path.normcase(os.path.abspath(exe)), st.st_size, st.st_mtime_ns)


def probe_engine_version(binary_dir: str, timeout: float = 5.0) -> Optional[str]:
    """``aether_core --version`` of the engine in *binary_dir*, or ``None``.

    On macOS the engine directory (:func:`discover_binary_dir`) is prepared
    first (:func:`prepare_engine_dir`), so a quarantined copy is fixed before
    it is launched; any other directory is left as it is (see
    :func:`_probe_exe_version`). Never raises. A binary that already
    answered this session is not launched again (:data:`_VERSION_CACHE`).
    """
    exe = os.path.join(binary_dir, _binary_name("aether_core"))
    return _probe_exe_version(exe, "aether_core", binary_dir, timeout)


def probe_converter_version(exe: str, timeout: float = 5.0) -> Optional[str]:
    """``aether_converter --version`` of the binary at *exe*, or ``None``.

    Same probe and session cache as :func:`probe_engine_version` (keyed by the
    binary's identity, failures not cached) — and the same rule: only the
    engine directory is prepared, never the directory a converter found on
    PATH lives in. Never raises.
    """
    return _probe_exe_version(exe, "aether_converter",
                              os.path.dirname(exe), timeout)


def _is_engine_dir(directory: str) -> bool:
    """True when *directory* is THE engine directory, the one
    :func:`discover_binary_dir` resolves (Settings, ``AETHER_BIN_DIR``, …) —
    the only directory a probe prepares."""
    engine = discover_binary_dir()
    return bool(directory and engine and _same_dir(directory, engine))


def converter_supports_repair(exe: str) -> bool:
    """Whether the converter at *exe* honours ``repair_source_tiles``.

    Unknown (no answer, unparsable) is treated as the oldest build: False.
    """
    version = probe_converter_version(exe)
    return (version is not None
            and compare_versions(version, CONVERTER_REPAIR_MIN_VERSION) >= 0)


def converter_supports_buildings_ready(exe: str) -> bool:
    """Whether the converter at *exe* waits for ``buildings_pbf_ready``
    (``--version`` >= :data:`CONVERTER_BUILDINGS_READY_MIN_VERSION`, the
    cached probe). Unknown is the oldest build: False."""
    version = probe_converter_version(exe)
    return (version is not None
            and compare_versions(
                version, CONVERTER_BUILDINGS_READY_MIN_VERSION) >= 0)


def converter_supports_ingest_buildings_ready(exe: str) -> bool:
    """Whether the converter at *exe* waits for ``buildings_pbf_ready`` in
    an INGEST job (``--version`` >=
    :data:`CONVERTER_INGEST_BUILDINGS_READY_MIN_VERSION`, the cached probe).
    Unknown is the oldest build: False."""
    version = probe_converter_version(exe)
    return (version is not None
            and compare_versions(
                version, CONVERTER_INGEST_BUILDINGS_READY_MIN_VERSION) >= 0)


def converter_supports_buildings_list(exe: str) -> bool:
    """Whether the converter at *exe* reads ``buildings_pbf_list``
    (``--version`` >= :data:`CONVERTER_BUILDINGS_LIST_MIN_VERSION`, the
    cached probe). Unknown is the oldest build: False."""
    version = probe_converter_version(exe)
    return (version is not None
            and compare_versions(
                version, CONVERTER_BUILDINGS_LIST_MIN_VERSION) >= 0)


def converter_supports_tile_voids(exe: str) -> bool:
    """Whether the converter at *exe* prints ``[Tile] <name> voids=<n>``
    per written tile (``--version`` >=
    :data:`CONVERTER_TILE_VOIDS_MIN_VERSION`, the cached probe). Unknown is
    the oldest build: False."""
    version = probe_converter_version(exe)
    return (version is not None
            and compare_versions(
                version, CONVERTER_TILE_VOIDS_MIN_VERSION) >= 0)


def _probe_exe_version(exe: str, name: str, binary_dir: str,
                       timeout: float) -> Optional[str]:
    if os.path.dirname(exe):
        # A path, not a bare name: absolute, because the probe runs in
        # private_dirs.engine_cwd(), not in QGIS's current directory.
        exe = os.path.abspath(exe)
    identity = _exe_identity(exe)
    if identity is not None and identity in _VERSION_CACHE:
        return _VERSION_CACHE[identity]
    # macOS: clear the quarantine of the ENGINE directory only. A binary
    # found elsewhere (PATH: Homebrew, a cargo target dir) is launched as
    # it is — `xattr -cr` would strip every file there of its attributes.
    if (binary_dir and platform.system() == "Darwin"
            and _is_engine_dir(binary_dir)):
        prepare_engine_dir(binary_dir)
    try:
        result = subprocess.run(  # nosec B603 — engine binary from binary_manager, args are our own
            [exe, "--version"],
            capture_output=True, text=True, timeout=timeout, check=False,
            stdin=subprocess.DEVNULL, cwd=private_dirs.engine_cwd(),
            env=private_dirs.engine_env(),
            creationflags=_no_window_flags(),
        )
    except subprocess.TimeoutExpired:
        # A fresh .exe is often still being scanned by antivirus on its first
        # launches; say so instead of silently reporting "unknown".
        QgsMessageLog.logMessage(
            f"{name} --version did not answer within {timeout:g} s ({exe}); "
            "the version is reported as unknown for now.",
            TAG, Qgis.MessageLevel.Warning,
        )
        return None
    except Exception as exc:  # noqa: BLE001 — a probe must never take the run down
        QgsMessageLog.logMessage(
            f"{name} --version could not be started ({exe}): {exc}",
            TAG, Qgis.MessageLevel.Warning,
        )
        return None
    if result.returncode != 0:
        hint = macos_launch_hint(result.stderr or "", binary_dir,
                                 force=result.returncode < 0)
        detail = (result.stderr or result.stdout or "").strip()[:300]
        QgsMessageLog.logMessage(
            f"{name} --version failed (exit {result.returncode})"
            f"{': ' + detail if detail else ''}.{hint}",
            TAG, Qgis.MessageLevel.Warning,
        )
        return None
    version = parse_engine_version(result.stdout, name)
    if version is None:
        QgsMessageLog.logMessage(
            f"{name} --version gave no version line: {(result.stdout or '').strip()[:200]!r}",
            TAG, Qgis.MessageLevel.Warning,
        )
    elif identity is not None:
        _VERSION_CACHE[identity] = version
    return version


def installed_engine_version(binary_dir: Optional[str]) -> Optional[str]:
    """Version of the engine in *binary_dir*: its own ``--version`` answer,
    else the version recorded when Waveshed installed it into that same dir.

    The recorded value is only trusted for the directory it was recorded for
    (a hand-picked other directory may hold anything). It covers a probe that
    timed out -- a freshly downloaded .exe being scanned by antivirus -- right
    after an install whose version was already verified in staging.
    """
    if not binary_dir:
        return None
    probed = probe_engine_version(binary_dir)
    if probed:
        return probed
    settings = QgsSettings()
    recorded_dir = str(settings.value("waveshed/binary_dir", "") or "")
    recorded = str(settings.value("waveshed/installed_engine_version", "") or "") or None
    if recorded and recorded_dir and _same_dir(recorded_dir, binary_dir):
        return recorded
    return None


def _same_dir(a: str, b: str) -> bool:
    norm = lambda p: os.path.normcase(os.path.realpath(os.path.expanduser(p)))  # noqa: E731
    return norm(a) == norm(b)


def engine_supports_resolution(
    engine_version: Optional[str], resolution_m: float,
) -> bool:
    """True if an engine of *engine_version* solves *resolution_m*.

    ``None`` (unknown / pre-``--version`` build) is the oldest known engine.
    """
    if engine_version and compare_versions(
        engine_version, COARSE_RESOLUTION_MIN_ENGINE,
    ) >= 0:
        return True
    return float(resolution_m) in {float(r) for r in LEGACY_ENGINE_RESOLUTIONS}


def engine_supports_real_earth(version: Optional[str]) -> bool:
    """Whether aether_core *version* applies Earth Radius Mode REAL
    (>= :data:`EARTH_REAL_MIN_ENGINE`). Unknown (``None``) is the oldest
    build: False."""
    return (bool(version)
            and compare_versions(version, EARTH_REAL_MIN_ENGINE) >= 0)


def earth_radius_for_engine(value: str, version: Optional[str]) -> Tuple[str, str]:
    """``(value to send, warning)``: REAL on an engine older than
    :data:`EARTH_REAL_MIN_ENGINE` (or unknown) becomes FOUR_THIRDS — that
    engine would run REAL as 4/3 without a word — with a warning naming the
    needed version; anything else goes unchanged with an empty warning."""
    if value != "REAL" or engine_supports_real_earth(version):
        return value, ""
    return "FOUR_THIRDS", (
        f"Earth radius Real (k = 1) needs aether_core {EARTH_REAL_MIN_ENGINE} "
        f"or newer (installed: {version or 'unknown'}); this run uses the "
        "4/3 earth. Update the engine in Waveshed → Settings → Download "
        "binaries.")


def check_engine_for_job(
    resolution_m: float, range_profile: bool = False, pattern_data: bool = False,
) -> str:
    """Pre-flight before any terrain is fetched: log the engine, gate the job.

    Logs the engine path and version on every run (so a stale local deploy
    is visible in the Log Messages panel), and raises
    :class:`EngineTooOldError` when the installed engine cannot solve
    *resolution_m* — BEFORE the terrain download, which for a 90 m / 250 m
    run is the expensive part of a job the engine would then refuse anyway.

    With *range_profile* (an adaptive / custom resolution run) it also
    requires :data:`range_profile.RANGE_PROFILE_MIN_ENGINE`: an older engine
    ignores the profile and would compute the whole range at the coarse step.

    With *pattern_data* (the job carries an asset's antenna pattern) it
    requires :data:`PATTERN_DATA_MIN_ENGINE`: an older or unknown engine drops
    the pattern silently and computes an omnidirectional antenna.

    Returns the version string that was logged (``"unknown"`` if the engine
    predates ``--version``), for callers that want to show it.
    """
    try:
        exe = find_binary("aether_core")
    except Exception:  # noqa: BLE001 — the run's own find_binary reports it
        exe = "aether_core"
    version = read_engine_version()
    shown = version or "unknown (build predates --version)"
    QgsMessageLog.logMessage(
        f"Engine: {exe} — aether_core {shown}", TAG, Qgis.MessageLevel.Info,
    )
    if not engine_supports_resolution(version, resolution_m):
        allowed = ", ".join(str(r) for r in LEGACY_ENGINE_RESOLUTIONS)
        raise EngineTooOldError(with_details(
            f"This {resolution_m:g} m analysis needs a newer Aether engine. "
            "Nothing was downloaded.\n\n"
            "What to do: click \"Update engine\" below (Settings \u2192 "
            f"Download binaries), or pick {allowed} m for this run.",
            f"Installed: aether_core {shown} \u2014 it cannot run a "
            f"{resolution_m:g} m analysis: it accepts only {allowed} m on the "
            f"GPU path. Engine {COARSE_RESOLUTION_MIN_ENGINE} or newer is "
            f"required.\nEngine: {exe}",
        ))
    if range_profile:
        from .range_profile import RANGE_PROFILE_MIN_ENGINE
        if not version or compare_versions(version, RANGE_PROFILE_MIN_ENGINE) < 0:
            raise EngineTooOldError(with_details(
                "Adaptive / Custom resolution needs a newer Aether engine. "
                "Nothing was downloaded.\n\n"
                "What to do: click \"Update engine\" below (Settings \u2192 "
                "Download binaries), or choose Fixed resolution.",
                f"Installed: aether_core {shown} \u2014 it does not support "
                f"adaptive / custom resolution; engine "
                f"{RANGE_PROFILE_MIN_ENGINE} or newer is required.\n"
                f"Engine: {exe}",
            ))
    if pattern_data and (
        not version or compare_versions(version, PATTERN_DATA_MIN_ENGINE) < 0
    ):
        raise EngineTooOldError(with_details(
            "This asset's antenna pattern needs a newer Aether engine. "
            "Nothing was downloaded.\n\n"
            "What to do: click \"Update engine\" below (Settings → "
            "Download binaries), or pick an asset without an antenna pattern.",
            f"Installed: aether_core {shown} — it does not read inline "
            f"antenna patterns and would compute an omnidirectional antenna "
            f"without a warning; engine {PATTERN_DATA_MIN_ENGINE} or newer is "
            f"required.\nEngine: {exe}",
        ))
    return shown


# ---------------------------------------------------------------------------
# Engine update check
# ---------------------------------------------------------------------------

#: QgsSettings switch for the once-per-session startup update check (default on).
UPDATE_CHECK_KEY = "waveshed/engine_update_check"

#: QgsSettings: the engine version the user was last told about, so each new
#: release produces exactly one startup notice.
UPDATE_NOTIFIED_KEY = "waveshed/engine_update_notified_version"

#: QgsSettings: the highest engine version a verified manifest has offered
#: this QGIS profile, see :func:`engine_rollback_from`.
ENGINE_VERSION_SEEN_KEY = "waveshed/engine_version_seen"

#: QgsSettings: the highest "sequence" of a verified manifest this QGIS
#: profile has accepted, see :func:`check_manifest_sequence`.
MANIFEST_SEQUENCE_SEEN_KEY = "waveshed/manifest_sequence_seen"

#: The largest "sequence" accepted: the largest integer a JSON reader that
#: uses doubles (JavaScript) still reads exactly.
MAX_MANIFEST_SEQUENCE = 2 ** 53 - 1

_PLAIN_VERSION_RE = re.compile(r"\d+(\.\d+)+")


def _plain_version(version: object) -> Optional[str]:
    """*version* as a dotted number (``0.5.2``), or None for anything else."""
    text = str(version or "").strip()
    if text[:1] in ("v", "V"):
        text = text[1:]
    return text if _PLAIN_VERSION_RE.fullmatch(text) else None


def remember_offered_engine_version(version: object) -> None:
    """Remember the engine *version* a verified manifest offers, when it is
    higher than every version remembered before. Anything that is not a
    dotted number is ignored. GUI thread (it writes settings)."""
    offered = _plain_version(version)
    if offered is None:
        return
    settings = QgsSettings()
    seen = _plain_version(settings.value(ENGINE_VERSION_SEEN_KEY, ""))
    if seen is None or compare_versions(offered, seen) > 0:
        settings.setValue(ENGINE_VERSION_SEEN_KEY, offered)


def _manifest_sequence(value: object) -> Optional[int]:
    """*value* as a manifest sequence, or None when it is not one: an int
    (not a bool) from 1 to :data:`MAX_MANIFEST_SEQUENCE`."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if 1 <= value <= MAX_MANIFEST_SEQUENCE else None


def _seen_manifest_sequence() -> Optional[int]:
    """The remembered manifest sequence, or None when nothing usable is
    remembered. QgsSettings may hand the number back as text; anything that
    is not a positive whole number counts as nothing remembered."""
    value = QgsSettings().value(MANIFEST_SEQUENCE_SEEN_KEY, None)
    if isinstance(value, str):
        text = value.strip()
        value = int(text) if text.isascii() and text.isdigit() else None
    return _manifest_sequence(value)


def check_manifest_sequence(manifest: dict) -> None:
    """Refuse a manifest older than one this QGIS profile already accepted.

    A signed manifest stays valid for ever, so whoever controls the server
    can serve an old one, and with it an old engine. Manifests published
    after engine 0.5.2 carry "sequence" (UTC seconds when it was signed). A
    lower number than the one remembered, or none at all once a number is
    remembered, is refused. Nothing remembered (a fresh profile, or every
    manifest so far without the field) accepts the manifest as before.

    Call only AFTER :func:`verify_manifest_signature` succeeded. It only
    reads the setting, so it is safe on a worker thread.
    """
    seen = _seen_manifest_sequence()
    if seen is None:
        return
    offered = _manifest_sequence(manifest.get("sequence"))
    tail = (
        " The download server may be serving an outdated copy. Nothing was "
        "downloaded and the installed engine is unchanged. Try again later; "
        "if it keeps happening, write to info@waveshed.io."
    )
    if offered is None:
        raise RuntimeError(
            "Refusing the release manifest: it has no number, while the one "
            f"this QGIS profile has already seen had number {seen}." + tail
        )
    if offered < seen:
        raise RuntimeError(
            "Refusing the release manifest: it is older than the one this "
            "QGIS profile has already seen (number "
            f"{offered} after {seen})." + tail
        )


def remember_manifest_sequence(manifest: object) -> None:
    """Remember the "sequence" of a manifest that passed the signature and
    sequence checks, when it is higher than the one remembered. Never
    lowers it. GUI thread (it writes settings)."""
    if not isinstance(manifest, dict):
        return
    offered = _manifest_sequence(manifest.get("sequence"))
    if offered is None:
        return
    seen = _seen_manifest_sequence()
    if seen is None or offered > seen:
        QgsSettings().setValue(MANIFEST_SEQUENCE_SEEN_KEY, str(offered))


def engine_rollback_from(offered: object,
                         binary_dir: Optional[str]) -> Optional[str]:
    """The newer engine version that installing *offered* would step back
    from, or None when *offered* is no step back.

    A signed manifest stays valid for ever: whoever can replace the
    published one can put an OLD release back, and with it an engine whose
    faults are known (security audit 2026-12-05, A2 / P-8). The plugin
    cannot tell that from a release the vendor withdrew, so it does not
    refuse: the Settings dialog asks before installing it
    (``SettingsDialog._confirm_older_engine``). *offered* is compared with
    the engine installed in *binary_dir* and with the highest version a
    manifest has offered this profile
    (:func:`remember_offered_engine_version`).
    """
    new = _plain_version(offered)
    if new is None:
        return None
    known = [_plain_version(QgsSettings().value(ENGINE_VERSION_SEEN_KEY, ""))]
    if (binary_dir and os.path.isdir(binary_dir)
            and _dir_has_binary(binary_dir, "aether_core")):
        known.append(_plain_version(installed_engine_version(binary_dir)))
    newest: Optional[str] = None
    for version in known:
        if version and (newest is None
                        or compare_versions(version, newest) > 0):
            newest = version
    if newest is not None and compare_versions(new, newest) < 0:
        return newest
    return None


def auto_update_check_enabled() -> bool:
    """True unless the user switched the startup update check off."""
    value = QgsSettings().value(UPDATE_CHECK_KEY, True)
    if isinstance(value, str):
        return value.strip().lower() not in ("false", "0", "no", "off", "")
    return bool(value)


@dataclass
class EngineUpdateInfo:
    """Installed vs. published engine version."""

    installed: Optional[str]
    available: str
    update_available: bool
    manifest: dict


def check_for_engine_update(fetch: Optional[HttpGet] = None) -> Optional[EngineUpdateInfo]:
    """Compare the installed engine with the (signature-checked) manifest.

    Returns ``None`` when no engine is installed (the first-run notice covers
    that case). The installed version is what the engine itself answers to
    ``--version`` — the directory may have been replaced since our last
    download — falling back to the version recorded at download time. An
    engine whose version cannot be determined predates ``--version`` and is
    reported as updatable. Raises :class:`RuntimeError` on a network or
    signature failure; safe to call from a worker thread.
    """
    binary_dir = discover_binary_dir()
    if binary_dir is None:
        return None
    installed = installed_engine_version(binary_dir)
    manifest = fetch_manifest(fetch=fetch)
    available = str(manifest["version"])
    newer = installed is None or compare_versions(available, installed) > 0
    return EngineUpdateInfo(installed, available, newer, manifest)


def should_notify_update(info: Optional[EngineUpdateInfo]) -> bool:
    """True when *info* is an update the user has not been told about yet."""
    if info is None or not info.update_available:
        return False
    return str(QgsSettings().value(UPDATE_NOTIFIED_KEY, "") or "") != info.available


def mark_update_notified(version: str) -> None:
    """Remember that the notice for *version* was shown."""
    QgsSettings().setValue(UPDATE_NOTIFIED_KEY, version)


# ---------------------------------------------------------------------------
# Prerequisites check
# ---------------------------------------------------------------------------

#: ``vulkaninfo`` answer for this session: installed Vulkan drivers do not change
#: while QGIS runs, and the probe loads every driver and layer (~0.5 s and up).
#: ``_VULKAN_UNCHECKED`` until the first check.
_VULKAN_UNCHECKED = object()
_VULKAN_ISSUE: object = _VULKAN_UNCHECKED


def _vulkan_issue() -> Optional[str]:
    """Why Vulkan looks unusable on this Linux machine, or None (cached)."""
    global _VULKAN_ISSUE
    if _VULKAN_ISSUE is _VULKAN_UNCHECKED:
        issue: Optional[str] = None
        try:
            subprocess.run(  # nosec B603 B607 — vulkaninfo probe, fixed args
                ["vulkaninfo", "--summary"],
                capture_output=True,
                timeout=5,
                check=False,
            )
        except FileNotFoundError:
            issue = ("Vulkan drivers not detected (vulkaninfo not found). "
                     "GPU mode may not work. "
                     "Install: apt install libvulkan1 mesa-vulkan-drivers")
        except subprocess.TimeoutExpired:
            issue = "vulkaninfo timed out — Vulkan driver may be misconfigured"
        _VULKAN_ISSUE = issue
    return _VULKAN_ISSUE  # type: ignore[return-value]


#: aether_core's own success line after it ran aether_export itself
#: (engines/coverage.rs, single-site CLI runs).
ENGINE_TIF_DONE = "[Core] GeoTIFF export complete"


def engine_exported_tif(engine_lines: List[str], tif_path: str,
                        raster_path: str) -> bool:
    """True when aether_core already wrote *tif_path* from *raster_path*.

    A CLI coverage run exports the GeoTIFF itself (next to the .bit, same name)
    when aether_export sits beside it; running aether_export again rewrote the
    same file — 44 s and ~4 GB of I/O for a 500 km run. Trust it only when the
    engine said so AND the file is there and not older than the raster, so an
    engine without the step, a failed export, or a stale .tif from an earlier
    run still gets exported by the plugin.
    """
    if not any(ENGINE_TIF_DONE in line for line in engine_lines):
        return False
    try:
        tif = os.stat(tif_path)
        raster = os.stat(raster_path)
    except OSError:
        return False
    return tif.st_size > 0 and tif.st_mtime >= raster.st_mtime


def check_prerequisites(binary_dir: str) -> List[str]:
    """Check that all runtime dependencies are satisfied.

    Parameters
    ----------
    binary_dir:
        Directory that should contain the AETHER binaries.

    Returns
    -------
    list[str]
        Human-readable issues.  An empty list means everything is OK.
    """
    issues: list[str] = []

    # --- Required binaries ---------------------------------------------------
    for name in REQUIRED_BINARIES:
        exe = _binary_name(name)
        path = os.path.join(binary_dir, exe)
        if not os.path.isfile(path):
            issues.append(f"Binary not found: {path}")

    # --- Platform-specific runtime deps --------------------------------------
    system = platform.system()

    if system == "Windows":
        dxc = os.path.join(binary_dir, "dxcompiler.dll")
        if not os.path.isfile(dxc):
            # Optional — GPU still works via Vulkan backend without it.
            # Only log, don't report as an issue.
            QgsMessageLog.logMessage(
                "dxcompiler.dll not found — DirectX shader compilation "
                "unavailable, GPU will use Vulkan backend instead",
                TAG,
                Qgis.MessageLevel.Info,
            )

    if system == "Linux":
        issue = _vulkan_issue()
        if issue:
            issues.append(issue)

    if issues:
        for issue in issues:
            QgsMessageLog.logMessage(issue, TAG, Qgis.MessageLevel.Warning)

    return issues
