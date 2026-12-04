"""Sites save / load against real PyQGIS + GDAL (skipped without them).

The pytest session has QGIS stubbed (conftest), so the checks run in a
subprocess: tests/_site_io_real_check.py — GeoPackage and CSV round trips
(identity), a ``;`` + decimal-comma + BOM CSV, a tab-separated x/y file,
CRS transforms from EPSG:2056 and EPSG:3857, multipoint split, Z only when
mapped, polygon refusal / centroid, an invalid CRS refused, selected
features only, and an offscreen smoke of the Load sites mapping dialog on a
GeoPackage in EPSG:2056 (auto-mapping, units, preview, fixed value, accept,
mapping remembered, polygon gate) plus the Save dialog / add-to-project.
"""

from __future__ import annotations

import os
import subprocess  # nosec B404 — runs the repo's own check script
import sys

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
_SCRIPT = os.path.join(_HERE, "_site_io_real_check.py")

CHECKS = [
    "roundtrip_gpkg", "roundtrip_csv", "csv_semicolon_decimal_comma_bom",
    "csv_tab_xy_projected", "crs_2056", "crs_3857",
    "multipoint_one_site_per_part", "point_z_only_when_mapped",
    "polygon_refused_or_centroid", "invalid_crs_refused",
    "selected_features_only", "mapping_dialog_projected_gpkg",
    "save_dialog_and_add_to_project",
]


def _env():
    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "offscreen"
    return env


def _have_pyqgis() -> bool:
    try:
        probe = subprocess.run(  # nosec B603 — fixed interpreter + args
            [sys.executable, "-c", "import qgis.core, osgeo.ogr"],
            capture_output=True, timeout=60, env=_env())
    except (OSError, subprocess.TimeoutExpired):
        return False
    return probe.returncode == 0


@pytest.fixture(scope="module")
def real_output(tmp_path_factory):
    if not _have_pyqgis():
        pytest.skip("PyQGIS / GDAL not importable in a subprocess")
    out = tmp_path_factory.mktemp("site_io_real")
    proc = subprocess.run(  # nosec B603 — fixed interpreter + repo script
        [sys.executable, _SCRIPT, str(out)],
        capture_output=True, text=True, timeout=600, env=_env())
    text = proc.stdout + proc.stderr
    if "DONE" not in proc.stdout:
        pytest.fail(f"real check script did not finish:\n{text[-4000:]}")
    return text


@pytest.mark.parametrize("name", CHECKS)
def test_real_site_io(real_output, name):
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
