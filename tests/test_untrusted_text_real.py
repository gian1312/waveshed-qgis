"""Untrusted text in Qt widgets opens nothing — real Qt (security audit
C-2 / C-2b, 2026-12-05; skipped without PyQGIS or off Linux).

The pytest session has Qt stubbed (conftest), so the checks run in a
subprocess: tests/_untrusted_text_real_check.py. Each counts, with Linux
inotify, the opens of a probe image named by ``<img src="//…/probe.png">``
— on Windows that open is the SMB connection that leaks NTLM credentials.
Two control checks prove the probe sees the open of an unprotected widget;
the rest pin the plain-text helpers, the EULA browser, the run-error box,
the Load sites dialog with a hostile CSV header and the layer-picker notice.
"""

from __future__ import annotations

import os
import subprocess  # nosec B404 — runs the repo's own check script
import sys

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
_SCRIPT = os.path.join(_HERE, "_untrusted_text_real_check.py")

CHECKS = [
    "mechanism_autotext_label_opens_the_image",
    "mechanism_markdown_browser_opens_the_image",
    "plain_widgets_open_nothing",
    "message_helpers_plain_and_return_the_button",
    "safe_text_browser_loads_nothing_and_opens_only_https",
    "safe_text_browser_keeps_no_image_object",
    "progress_dialog_label_is_plain_and_keeps_alignment",
    "run_error_box_is_plain",
    "eula_consent_dialog_loads_nothing",
    "load_sites_dialog_csv_header_opens_nothing",
    "layer_picker_notice_is_escaped",
]


def _env():
    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "offscreen"
    return env


def _have_pyqgis() -> bool:
    try:
        probe = subprocess.run(  # nosec B603 — fixed interpreter + args
            [sys.executable, "-c", "import qgis.core, qgis.PyQt.QtWidgets"],
            capture_output=True, timeout=60, env=_env())
    except (OSError, subprocess.TimeoutExpired):
        return False
    return probe.returncode == 0


@pytest.fixture(scope="module")
def real_output(tmp_path_factory):
    if not sys.platform.startswith("linux"):
        pytest.skip("the open counter is Linux inotify")
    if not _have_pyqgis():
        pytest.skip("PyQGIS not importable in a subprocess")
    out = tmp_path_factory.mktemp("untrusted_text_real")
    proc = subprocess.run(  # nosec B603 — fixed interpreter + repo script
        [sys.executable, _SCRIPT, str(out)],
        capture_output=True, text=True, timeout=600, env=_env())
    text = proc.stdout + proc.stderr
    if "DONE" not in proc.stdout:
        pytest.fail(f"real check script did not finish:\n{text[-4000:]}")
    return text


@pytest.mark.parametrize("name", CHECKS)
def test_real_untrusted_text(real_output, name):
    lines = real_output.splitlines()
    start = real_output.find(f"FAIL {name}:")
    detail = real_output[start:start + 3000] if start >= 0 else real_output[-3000:]
    assert f"OK {name}" in lines, f"{name} did not pass:\n{detail}"


def test_every_check_is_listed(real_output):
    """A check added to the script without listing it here would never be
    asserted (a green run that skipped it)."""
    ran = {ln.split()[1].rstrip(":") for ln in real_output.splitlines()
           if ln.startswith(("OK ", "FAIL "))}
    assert ran == set(CHECKS), ran ^ set(CHECKS)
