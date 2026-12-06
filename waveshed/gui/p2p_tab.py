"""P2P Link Analysis tab widget -- embedded in the main dialog.

QWidget providing P2P link analysis.  Supports LOS and LOSS modes with
dynamic label and field visibility.  "Links:" picks the input: a single link
(Site A / Site B — a temporary 2-line batch CSV is written from the two
endpoints) or the user's own batch CSV (every S row paired with every R row).
Either way the P2P pipeline (terrain_adapter -> job_builder -> aether_core)
runs as BATCH_P2P in a background QThread.

P2P mode in aether_core produces output files directly (no aether_export):
  - {output_name}.csv        -- Source_ID, Target_ID, Signal_dBm, Path_Loss_dB
  - p2p_report.txt           -- human-readable summary
  - terrain_profile.gp       -- terrain elevations vs distance
  - height_profile.gp        -- terrain with earth bulge
  - path_profile.gp          -- cumulative path loss at each distance
"""

from __future__ import annotations

import csv
import dataclasses
import math
import os
import re
import subprocess
from datetime import datetime
from typing import Any, List, Optional, Tuple

from qgis.PyQt.QtCore import QThread, pyqtSignal, Qt
from qgis.PyQt.QtGui import QColor
from qgis.PyQt.QtWidgets import (
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)
from qgis.core import (
    Qgis,
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsGeometry,
    QgsMessageLog,
    QgsPointXY,
    QgsProject,
    QgsRasterLayer,
    QgsSettings,
    QgsWkbTypes,
)
from qgis.gui import QgsRubberBand

from ..core.binary_manager import (
    setup_warning,
    engine_error_hint,
    engine_failure_message,
    find_binary,
    read_engine_version,
)
from ..core import api_key
from ..core import engine_log
from ..core import private_dirs
from ..core import terrain_adapter
from ..core.asset_manager import (
    compute_erp, get_assets_dir, list_assets, resolve_assets,
)
from ..core.job_builder import (
    INVALID,
    VALID_RESOLUTIONS,
    P2PParams,
    PatternDataError,
    asset_patterns,
    batch_max_range_km,
    batch_reference_source,
    build_p2p_job,
    format_model_warnings,
    has_pattern_data,
    height_floor_error,
    model_warnings,
    whole_degrees,
    write_engine_batch_csv,
    write_job_file,
)
from ..core.layer_utils import dem_layer_warning, hide_from_dem_picker
from ..core import terrain_index
from ..core.terrain_adapter import (
    analysis_bbox,
    is_abt_tile_dir,
    select_abt_tiles,
    terrain_coverage_warning,
    terrain_plan,
    terrain_size_warning,
)
from .engine_notices import setup_title, show_run_error
from .height_inputs import MIN_AMSL_M, bind_height_mode
from .itm_params import (
    ItmParamsGroup,
    apply_earth_radius_availability,
    earth_radius_value,
    setup_earth_radius_combo,
)
from .output_dir import P2P_OUTPUT_DIR_KEY, bind_output_dir, save_output_dir
from .map_tools import activate_point_capture
from .plotting import XYPlotWidget
from . import layer_picker, plain_text
from . import terrain_dirs
from . import terrain_folder_scan

TAG = "Waveshed"

#: What the prepared tiles of a link carry, per
#: ``terrain_adapter.prepared_buildings`` state (P2P has no buildings box:
#: the link runs over whatever its prepared tiles were built with).
_PREPARED_BUILDINGS_TEXT = {
    terrain_adapter.PREPARED_ALL: "carry buildings — the link is computed "
                                  "over them",
    terrain_adapter.PREPARED_NONE: "carry no buildings",
    terrain_adapter.PREPARED_MIXED: "carry buildings only in part — the "
                                    "link sees them where they are",
    terrain_adapter.PREPARED_UNKNOWN: "have no record of their buildings "
                                      "(not built by the Map Converter, or by "
                                      "an older version) — whatever is baked "
                                      "into them is used",
}


def _log_prepared_buildings(terrain_dir: str, selection: Any) -> None:
    """ONE log line: what the Map Converter recorded about the buildings of
    the prepared tiles this link uses (*selection*: its
    ``select_abt_tiles``) — the read Site Analysis's dialogs use
    (``terrain_adapter.prepared_buildings``)."""
    try:
        state = terrain_adapter.prepared_buildings(terrain_dir,
                                                   selection.paths)
    except Exception as exc:  # noqa: BLE001 — a note never stops a run
        QgsMessageLog.logMessage(f"P2P terrain: buildings check skipped: "
                                 f"{exc}", TAG, Qgis.MessageLevel.Warning)
        return
    QgsMessageLog.logMessage(
        f"P2P terrain: the prepared tiles of {terrain_dir} "
        f"{_PREPARED_BUILDINGS_TEXT[state.state]} ({state.counts()})",
        TAG, Qgis.MessageLevel.Info)


def _kill_proc(proc: subprocess.Popen) -> None:
    """Stop's kill, on the GUI thread — never blocks:
    ``terrain_adapter.kill_engine_process`` (POSIX SIGTERM; Windows
    TerminateProcess on the handle + a fire-and-forget ``taskkill /T`` for
    children)."""
    terrain_adapter.kill_engine_process(proc)


# ---------------------------------------------------------------------------
# GP file parser
# ---------------------------------------------------------------------------

#: Fraction of the first Fresnel radius that must stay clear for a path to
#: count as effectively unobstructed. Below roughly this much clearance,
#: diffraction loss starts to bite; above it, the path is within about a dB of
#: free space.
FRESNEL_CLEARANCE = 0.6


def fresnel_radius_m(d1_km: float, d2_km: float, freq_mhz: float) -> float:
    """First Fresnel zone radius, in metres, at a point on the path.

    *d1_km* and *d2_km* are the distances from that point to each endpoint;
    *freq_mhz* is the frequency in **megahertz**.

        F1 = 547.7 * sqrt(d1 * d2 / (f_MHz * D))      [d in km, F1 in m]

    The constant is frequency-unit specific: 547.7 pairs with MHz, and the
    equally common 17.32 pairs with GHz (547.7 = 17.32 * sqrt(1000)). Mixing
    them understates every radius by 31.6x — at 40 km and 100 MHz the midpath
    radius is 173 m, not 5.5 m.

    547.7 is the literature rounding of ``sqrt(c/1000) = 547.5331``, and is the
    value waveshed.io's profile chart uses; keeping both products on the same
    constant is worth more than the 0.03% it costs (5 cm at a 173 m radius).

    Returns 0.0 at either endpoint, where the zone closes to a point.
    """
    if d1_km <= 0 or d2_km <= 0 or freq_mhz <= 0:
        return 0.0
    total_km = d1_km + d2_km
    return 547.7 * math.sqrt(d1_km * d2_km / (freq_mhz * total_km))


def _parse_gp_file(filepath: str) -> Tuple[List[float], List[float]]:
    """Parse a .gp (gnuplot data) file into x and y value lists.

    Lines starting with ``#`` or blank lines are skipped.  Each data line
    is expected to have at least two whitespace-separated float columns.

    Returns (x_values, y_values).  Both lists are empty when the file
    does not exist or contains no valid data.
    """
    x_val: List[float] = []
    y_val: List[float] = []
    if not os.path.exists(filepath):
        return x_val, y_val
    with open(filepath, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            stripped = line.strip()
            if stripped.startswith("#") or not stripped:
                continue
            parts = stripped.split()
            if len(parts) >= 2:
                try:
                    x_val.append(float(parts[0]))
                    y_val.append(float(parts[1]))
                except ValueError:
                    continue
    return x_val, y_val


# ---------------------------------------------------------------------------
# Batch CSV helpers
# ---------------------------------------------------------------------------

def _parse_batch_csv(path: str) -> List[Tuple[str, str, float, float, float, str]]:
    """Parse an AETHER batch CSV into a list of (type, id, lat, lon, alt, mode) tuples.

    Raises ValueError on malformed rows.
    """
    entries: List[Tuple[str, str, float, float, float, str]] = []
    with open(path, "r", newline="", encoding="utf-8-sig") as fh:
        reader = csv.reader(fh)
        for line_no, row in enumerate(reader, start=1):
            if not row or row[0].startswith("#"):
                continue
            if len(row) < 6:
                raise ValueError(
                    f"Line {line_no}: expected 6 fields, got {len(row)}"
                )
            row_type = row[0].strip().upper()
            if row_type not in ("S", "R"):
                raise ValueError(
                    f"Line {line_no}: type must be 'S' or 'R', got '{row[0].strip()}'"
                )
            mode = row[5].strip().upper()
            if mode not in ("AGL", "AMSL"):
                raise ValueError(
                    f"Line {line_no}: mode must be AGL or AMSL, got '{row[5].strip()}'"
                )
            try:
                altitude = float(row[4].strip())
            except ValueError as exc:
                raise ValueError(
                    f"Line {line_no}: altitude is not a number, "
                    f"got '{row[4].strip()}'"
                ) from exc
            # A batch CSV bypasses every spinbox, so the floor has to be
            # enforced here too. AGL rows only — an AMSL row is an absolute
            # elevation and may legitimately be zero or negative.
            floor_error = height_floor_error(
                f"Line {line_no}: altitude", altitude, mode,
            )
            if floor_error is not None:
                raise ValueError(floor_error)
            coords = []
            for field, text in (("lat", row[2]), ("lon", row[3])):
                try:
                    coords.append(float(text.strip()))
                except ValueError:
                    raise ValueError(
                        f"Line {line_no}: {field} is not a number, "
                        f"got '{text.strip()}'"
                    ) from None
            entries.append((
                row_type,
                row[1].strip(),
                coords[0],
                coords[1],
                altitude,
                mode,
            ))
    return entries


#: QgsSettings key of the last batch CSV the P2P tab used.
P2P_BATCH_CSV_KEY = "waveshed/p2p_batch_csv"

#: The two "Links:" choices.
#: The tab's batch CSV input ("Links: Single link / Batch CSV"). Hidden and
#: disabled by the owner (2026-11-14: "disable and hide the p2p batch input");
#: the code, its checks and tests stay. True shows the row again.
BATCH_INPUT_ENABLED = False

INPUT_SINGLE = "Single link"
INPUT_BATCH = "Batch CSV"

#: The batch CSV format, as the tooltip of the field and its Browse button.
BATCH_FORMAT_TIP = (
    "A batch CSV, one site per line (no header; '#' lines are comments):\n"
    "  S|R, id, lat, lon, height_m, AGL|AMSL\n"
    "S = source (transmitter), R = receiver. Every S row is paired with "
    "every R row: 2 S × 3 R = 6 links.\n"
    "Example:\n"
    "  S, BERN, 46.948, 7.4474, 30, AGL\n"
    "  R, THUN, 46.758, 7.628, 2, AGL"
)

VIEW_PLOTS_BATCH_TIP = (
    "The plots show one link. A batch run computes many: its links are "
    "listed in the results and in the result CSV."
)

AZ_ROTATION_TIP = (
    "Bearing the asset's azimuth pattern is turned to, in whole degrees "
    "clockwise from north (the engine rounds to whole degrees). Sent only "
    "with an asset that has an antenna pattern."
)
AZ_ROTATION_OFF_BLANK = (
    "No asset selected: there is no antenna pattern to rotate (the link is "
    "computed for an omnidirectional antenna)."
)
AZ_ROTATION_OFF_NO_PATTERN = (
    'The asset "{name}" has no antenna pattern: there is nothing to rotate '
    "(the link is computed for an omnidirectional antenna)."
)
AZ_ROTATION_OFF_MISSING = (
    'The asset "{name}" is not in the assets folder (renamed or deleted).'
)


def asset_has_pattern(asset: Optional[dict]) -> bool:
    """True when *asset* carries azimuth or elevation pattern data — the
    rule ``_collect_params`` sends ``az_rotation`` by (no peak scaling, no
    log line: this runs on every asset change)."""
    if not asset:
        return False
    for key in ("azimuth_pattern", "elevation_pattern"):
        block = asset.get(key)
        if isinstance(block, dict) and block.get("data"):
            return True
    return False


def az_rotation_state(name: str, asset: Optional[dict]) -> Tuple[bool, str]:
    """``(enabled, tooltip)`` of AZ Rotation for the asset *name* (``asset``
    = what it resolves to, None when it does not)."""
    if not name:
        return False, AZ_ROTATION_OFF_BLANK
    if asset is None:
        return False, AZ_ROTATION_OFF_MISSING.format(name=name)
    if not asset_has_pattern(asset):
        return False, AZ_ROTATION_OFF_NO_PATTERN.format(name=name)
    return True, AZ_ROTATION_TIP


def read_batch_links(path: str) -> List[Tuple[str, str, float, float, float, str]]:
    """The user's batch CSV, checked before anything runs.

    Raises ValueError with a message for the user: no path, no file, a
    malformed line (``_parse_batch_csv``: "Line n: …"), or no link (no S or
    no R row — aether_core would stop with "No P2P links generated").
    """
    path = (path or "").strip()
    if not path:
        raise ValueError("Choose a batch CSV file (Links: Batch CSV).")
    if not os.path.isfile(path):
        raise ValueError(f"The batch CSV does not exist:\n{path}")
    try:
        entries = _parse_batch_csv(path)
    except UnicodeDecodeError as exc:
        raise ValueError(f"The batch CSV is not UTF-8 text: {exc}") from None
    n_src = sum(1 for e in entries if e[0] == "S")
    n_rx = len(entries) - n_src
    if not n_src or not n_rx:
        raise ValueError(
            f"The batch CSV has {n_src} source (S) and {n_rx} receiver (R) "
            "row(s): at least one of each is needed for a link.")
    return entries


def batch_link_count(entries: List[Tuple[str, str, float, float, float, str]]) -> int:
    """Links aether_core computes for *entries*: every S with every R."""
    n_src = sum(1 for e in entries if e[0] == "S")
    return n_src * (len(entries) - n_src)


def format_batch_results(rows: List[dict]) -> str:
    """The result area's list of a batch run: one line per link."""
    lines = ["", f"P2P Batch Results — {len(rows)} link(s)", "=" * 35,
             "Source_ID, Target_ID, Signal_dBm, Path_Loss_dB"]
    for row in rows:
        lines.append(", ".join(
            str(row.get(k, "")) for k in
            ("Source_ID", "Target_ID", "Signal_dBm", "Path_Loss_dB")))
    return "\n".join(lines)


def _compute_bbox_for_entries(
    entries: List[Tuple[str, str, float, float, float, str]],
) -> Tuple[float, float, float, float]:
    """Return (min_lat, max_lat, min_lon, max_lon) enclosing all CSV entries."""
    lats = [e[2] for e in entries]
    lons = [e[3] for e in entries]
    return min(lats), max(lats), min(lons), max(lons)


def _terrain_extent_for_batch(batch_file: str) -> Tuple[float, float, float]:
    """Return ``(centre_lat, centre_lon, terrain_radius_km)`` for a batch CSV.

    The centroid and a radius covering the full extent (plus margin) are what
    ``prepare_terrain`` is called with.  Shared by the worker and the pre-run
    size estimate so the two can never disagree about how much data a run
    will pull.

    This radius is a TERRAIN figure only. It is not the job's
    ``analysis.max_range_km``, which aether_core reads as the per-link
    distance cap — see :func:`job_range_for_batch`.
    """
    entries = _parse_batch_csv(batch_file)
    min_lat, max_lat, min_lon, max_lon = _compute_bbox_for_entries(entries)

    centre_lat = (min_lat + max_lat) / 2.0
    centre_lon = (min_lon + max_lon) / 2.0

    lat_span_km = (max_lat - min_lat) * 111.0
    cos_lat = math.cos(math.radians(centre_lat))
    if cos_lat < 1e-6:
        cos_lat = 1e-6
    lon_span_km = (max_lon - min_lon) * 111.0 * cos_lat
    half_diag_km = math.sqrt(lat_span_km**2 + lon_span_km**2) / 2.0
    return centre_lat, centre_lon, max(half_diag_km + 5.0, 10.0)


def job_range_for_batch(batch_file: str, terrain_radius_km: float) -> int:
    """``analysis.max_range_km`` for a BATCH_P2P run over *batch_file*.

    The terrain radius from :func:`_terrain_extent_for_batch` used to be
    written straight into the job, which made it the engine's per-link
    distance cap: every link longer than the radius of the terrain disc was
    silently answered 0 dB / 0 m instead of being computed (Bern -> Thun,
    25.2 km, against an 18 km radius). ``job_builder.batch_max_range_km``
    sizes the cap on the longest link in the batch instead.
    """
    return batch_max_range_km(_parse_batch_csv(batch_file), terrain_radius_km)


def _write_temp_batch_csv(
    tx_lat: float,
    tx_lon: float,
    tx_height: float,
    tx_mode: str,
    rx_lat: float,
    rx_lon: float,
    rx_height: float,
    rx_mode: str,
) -> str:
    """Write a temporary 2-line batch CSV for single-link analysis.

    Returns the path to the written file.
    """
    # In our own per-user scratch folder, never directly in the shared temp
    # directory under a predictable name (P-7).
    path = os.path.join(
        private_dirs.scratch_dir(),
        f"aether_p2p_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv",
    )
    with open(path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["S", "TX", f"{tx_lat:.6f}", f"{tx_lon:.6f}",
                         f"{tx_height:.1f}", tx_mode])
        writer.writerow(["R", "RX", f"{rx_lat:.6f}", f"{rx_lon:.6f}",
                         f"{rx_height:.1f}", rx_mode])
    return path


# ---------------------------------------------------------------------------
# P2P Result Viewer Dialog (QPainter plots, as in MPT SIGMA)
# ---------------------------------------------------------------------------

class _P2PResultViewer(QDialog):
    """Dialog showing the P2P result plots on :class:`XYPlotWidget`.

    The widgets are MPT SIGMA's (``gui/plotting``): scroll to zoom, drag to
    pan, double-click to reset, right-click to save the image.

    Tab 1 -- Terrain Profile: terrain (left axis) with the received signal
    strength on a second axis.

    Tab 2 -- Curved Earth Profile: terrain on the earth bulge, LOS line,
    first Fresnel zone and its 0.6 clearance band.
    """

    def __init__(
        self,
        output_dir: str,
        output_name: str,
        freq_mhz: float,
        tx_height: float,
        rx_height: float,
        tx_dbm: float,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("P2P Link Analysis Plots")
        self.setMinimumSize(800, 550)
        self.resize(1100, 750)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)

        self._output_dir = output_dir
        self._output_name = output_name
        self._freq_mhz = freq_mhz
        self._tx_height = tx_height
        self._rx_height = rx_height
        self._tx_dbm = tx_dbm

        layout = QVBoxLayout(self)
        self.tabs = QTabWidget()
        self.tabs.addTab(self._build_combined_tab(), "Terrain Profile")
        self.tabs.addTab(self._build_curved_earth_tab(), "Curved Earth Profile")
        layout.addWidget(self.tabs)

    # ---- Tab 1: Combined Link ---------------------------------------------

    def _build_combined_tab(self) -> XYPlotWidget:
        """Dual-axis plot: terrain profile (left) and signal strength (right)."""
        plot = XYPlotWidget()
        plot.set_title("Combined Link Profile")
        plot.set_x_label("Distance (km)")

        dist_terrain, elev = _parse_gp_file(
            os.path.join(self._output_dir, "terrain_profile.gp"))
        dist_path, path_loss = _parse_gp_file(
            os.path.join(self._output_dir, "path_profile.gp"))

        if not dist_terrain or not elev:
            plot.set_message("No terrain profile data")
            return plot

        plot.set_y_label("Elevation (m)", color="darkgreen")
        # Filled down to the lowest point, not to 0 m, so the relief keeps
        # its detail at altitude (MPT SIGMA does the same).
        plot.add_fill(dist_terrain, min(elev), elev, color="green", alpha=0.4,
                      label="Terrain")
        plot.add_line(dist_terrain, elev, color="darkgreen", width=1.0)

        if dist_path and path_loss:
            signal = [self._tx_dbm - pl for pl in path_loss]
            plot.set_y2_label("Signal Strength (dBm)", color="red")
            plot.add_line(dist_path, signal, color="red", width=1.5,
                          label="Signal (dBm)", axis="right")
        else:
            plot.set_title("Combined Link Profile\n"
                           "No signal data (path_profile.gp missing)")
        plot.set_legend(True, loc="upper right")
        return plot

    # ---- Tab 2: Curved Earth Profile --------------------------------------

    def _build_curved_earth_tab(self) -> XYPlotWidget:
        """Terrain on curved earth with LOS line and Fresnel zone."""
        plot = XYPlotWidget()
        plot.set_title("Curved Earth Profile (4/3 earth radius)")

        dist_km, elev = _parse_gp_file(
            os.path.join(self._output_dir, "terrain_profile.gp"))
        if not dist_km or not elev:
            plot.set_message("No terrain profile data")
            return plot

        total_dist_km = dist_km[-1] if dist_km else 1.0
        r_eff = 6371000.0 * (4.0 / 3.0)  # effective earth radius (m)

        # Earth bulge at each sample point
        h_bulge = []
        for d in dist_km:
            d1_m = d * 1000.0
            d2_m = (total_dist_km - d) * 1000.0
            h_bulge.append((d1_m * d2_m) / (2.0 * r_eff))

        terrain_curved = [e + b for e, b in zip(elev, h_bulge)]
        plot.add_fill(dist_km, h_bulge, terrain_curved, color="saddlebrown",
                      alpha=0.35, label="Terrain")
        plot.add_line(dist_km, terrain_curved, color="saddlebrown", width=0.8)
        plot.add_line(dist_km, h_bulge, color="blue", width=0.8, alpha=0.6,
                      label="Sea level (curved)")

        # Antenna tip heights (at endpoints the bulge is 0)
        tx_tip = elev[0] + self._tx_height + h_bulge[0]
        rx_tip = elev[-1] + self._rx_height + h_bulge[-1]

        plot.add_line([dist_km[0], dist_km[-1]], [tx_tip, rx_tip],
                      color="blue", width=1.2, style="dashed", label="LOS")

        # Fresnel zone: the full first zone (F1) as an outline, and the 0.6*F1
        # clearance envelope shaded inside it.
        #
        # 0.6*F1 is the criterion that matters: a path is treated as
        # effectively unobstructed once terrain stays outside 60% of the first
        # Fresnel radius, which is where diffraction loss returns to roughly
        # free-space. Shading the *full* F1 overstates the obstruction — terrain
        # inside F1 but outside 0.6*F1 costs almost nothing. Matches the
        # waveshed.io profile chart, which shades the same 0.6*F1 band.
        if self._freq_mhz > 0 and total_dist_km > 0:
            f1_upper, f1_lower = [], []
            c60_upper, c60_lower = [], []
            for d in dist_km:
                frac = d / total_dist_km
                los_h = tx_tip + frac * (rx_tip - tx_tip)
                f1 = fresnel_radius_m(d, total_dist_km - d, self._freq_mhz)
                f1_upper.append(los_h + f1)
                f1_lower.append(los_h - f1)
                c60_upper.append(los_h + FRESNEL_CLEARANCE * f1)
                c60_lower.append(los_h - FRESNEL_CLEARANCE * f1)

            plot.add_fill(dist_km, c60_lower, c60_upper, color="orange",
                          alpha=0.18, label=f"{FRESNEL_CLEARANCE:g} F1 clearance")
            plot.add_line(dist_km, f1_upper, color="orange", width=0.7,
                          style="dotted", label="F1")
            plot.add_line(dist_km, f1_lower, color="orange", width=0.7,
                          style="dotted")

        # Site markers
        plot.add_line([dist_km[0]], [tx_tip], color="red", width=3.0,
                      markers=True, label="TX")
        plot.add_line([dist_km[-1]], [rx_tip], color="blue", width=3.0,
                      markers=True, label="RX")

        plot.set_x_label("Distance (km)")
        plot.set_y_label("Height (m)")
        plot.set_legend(True, loc="upper right")
        return plot


# ---------------------------------------------------------------------------
# Worker thread
# ---------------------------------------------------------------------------

class _P2PWorker(QThread):
    """Run the P2P pipeline off the main thread.

    Pipeline: terrain_adapter -> job_builder -> aether_core.
    P2P mode does NOT use aether_export -- aether_core writes output
    files directly.

    The ``finished_ok`` signal emits the output directory path (not a
    single file) so the caller can locate the CSV and .gp files.
    """

    progress = pyqtSignal(int)           # 0-100
    status = pyqtSignal(str)             # human-readable step description
    finished_ok = pyqtSignal(str)        # output_dir
    finished_err = pyqtSignal(str)       # error message

    def __init__(
        self,
        params: P2PParams,
        dem_layer: Optional[QgsRasterLayer],
        output_dir: str,
        batch_file: str,
        parent: Optional[QWidget] = None,
        terrain_dir: str = "",
    ) -> None:
        super().__init__(parent)
        self.params = params
        self.dem_layer = dem_layer
        #: The local terrain folder ("Local: …" in the DEM list), else "".
        self.terrain_dir = terrain_dir
        self.output_dir = output_dir
        self.batch_file = batch_file
        self._canceled = False
        self._proc: Optional[subprocess.Popen] = None

    def cancel(self) -> None:
        self._canceled = True
        if self._proc is not None:
            _kill_proc(self._proc)

    def _register_proc(self, proc: subprocess.Popen) -> None:
        """Terrain on_start hook: expose each engine process to cancel().

        A cancel() that landed after the last poll but before this launch
        found no process to kill, so the process is killed here instead —
        otherwise it would run to the end behind a pressed Stop.
        """
        self._proc = proc
        if self._canceled:
            _kill_proc(proc)

    def _parse_p2p_progress(self, line: str) -> Optional[int]:
        """Extract percentage from P2P progress lines."""
        m = re.search(r"(\d+)/(\d+)", line)
        if m:
            current, total = int(m.group(1)), int(m.group(2))
            if total > 0:
                return int(current * 100 / total)
        return None

    def run(self) -> None:  # noqa: C901 -- sequential pipeline steps
        try:
            params = self.params
            output_dir = self.output_dir
            os.makedirs(output_dir, exist_ok=True)

            self.progress.emit(0)

            # ---- 1. Compute terrain bbox from batch CSV ----
            self.status.emit("Computing terrain extents...")
            self.progress.emit(5)

            (centre_lat, centre_lon,
             terrain_radius_km) = _terrain_extent_for_batch(self.batch_file)

            if self._canceled:
                return

            # ---- 2. Prepare terrain ----
            self.status.emit("Preparing terrain tiles...")
            self.progress.emit(10)

            from ..core import binary_manager as bm
            from ..core.terrain_adapter import prepare_terrain

            bm.check_engine_for_job(params.resolution_m,
                                    pattern_data=has_pattern_data(params))
            # Stop must reach the terrain step: the flag is polled per tile /
            # output line, and every engine process it starts (download,
            # ingest) is handed to cancel() to kill — the ingest prints
            # progress only every 10 tiles.
            try:
                abt_dir = prepare_terrain(
                    dem_layer=self.dem_layer,
                    tx_lat=centre_lat,
                    tx_lon=centre_lon,
                    max_range_km=terrain_radius_km,
                    resolution_m=params.resolution_m,
                    binary_manager=bm,
                    terrain_dir=self.terrain_dir or None,
                    should_cancel=lambda: self._canceled,
                    on_start=self._register_proc,
                )
            except terrain_adapter.ConverterCancelled:
                return
            finally:
                self._proc = None

            if self._canceled:
                return

            # ---- 3. Build job config ----
            self.status.emit("Building job configuration...")
            self.progress.emit(20)

            # The terrain radius above sized the tile disc. The JOB's
            # max_range_km is a different number: aether_core uses it as the
            # per-link distance CAP, so writing the terrain radius here
            # answered 0/0 for every link longer than it.
            params.max_range_km = job_range_for_batch(
                self.batch_file, terrain_radius_km)
            QgsMessageLog.logMessage(
                f"P2P batch: terrain radius {terrain_radius_km:.1f} km, "
                f"job max_range_km={params.max_range_km} (link cap)",
                TAG, Qgis.MessageLevel.Info)

            job_config = build_p2p_job(
                params, abt_dir, output_dir, batch_file=self.batch_file,
            )
            job_file = write_job_file(job_config, output_dir, params.output_name)

            if self._canceled:
                return

            # ---- 4. Run aether_core ----
            self.status.emit("Running aether_core...")
            self.progress.emit(25)

            core_exe = find_binary("aether_core")
            env = os.environ.copy()
            env["RUST_LOG"] = "info"
            # aether_core is licensed — inject the validated API key
            # (raises ApiKeyError -> surfaced by the worker on failure).
            api_key.apply_license_env(env)

            # Streams through the one shared subprocess runner
            # (terrain_adapter.run_converter_streaming). Every line of
            # aether_core's console goes to today's engine log file; the
            # QGIS Log Messages panel (AETHER tag) gets the ones a user
            # reads (engine_log.is_diagnostic).
            output_lines: list[str] = []
            elog = engine_log.EngineLog(
                "point-to-point",
                lambda text: QgsMessageLog.logMessage(
                    text, TAG, Qgis.MessageLevel.Info))

            def on_start(proc) -> None:
                self._proc = proc

            def on_line(line: str) -> None:
                if self._canceled:
                    raise terrain_adapter.ConverterCancelled()
                output_lines.append(line)
                elog.line(line)
                pct = self._parse_p2p_progress(line)
                if pct is not None:
                    self.progress.emit(25 + int(pct * 0.70))

            try:
                rc = terrain_adapter.run_converter_streaming(
                    core_exe, ["--config", job_file], on_line,
                    on_start=on_start, env=env)
            except terrain_adapter.ConverterCancelled:
                return
            finally:
                self._proc = None
                elog.close()
            if self._canceled:
                # cancel() killed the process directly — rc is the kill
                # signal, not an engine failure. End quietly.
                return
            if rc != 0:
                tail = "\n".join(output_lines[-20:])
                raise RuntimeError(engine_failure_message(
                    "aether_core", rc, tail, subject="the link analysis",
                    hint=engine_error_hint(tail, rc), log_path=elog.path))

            if self._canceled:
                return

            # ---- 5. Verify output files ----
            # P2P produces output directly -- no aether_export step.
            self.status.emit("Verifying output files...")
            self.progress.emit(95)

            csv_path = os.path.join(output_dir, params.output_name + ".csv")
            if not os.path.isfile(csv_path):
                raise RuntimeError(
                    f"Expected P2P result CSV not found: {csv_path}\n"
                    "aether_core may have failed to produce output."
                )

            # Log which supplementary files are present.
            for gp_name in ("terrain_profile.gp", "height_profile.gp", "path_profile.gp"):
                gp_path = os.path.join(output_dir, gp_name)
                if os.path.isfile(gp_path):
                    self.status.emit(f"  Found {gp_name}")

            report_path = os.path.join(output_dir, "p2p_report.txt")
            if os.path.isfile(report_path):
                self.status.emit("  Found p2p_report.txt")

            self.progress.emit(100)
            self.finished_ok.emit(output_dir)

        except Exception as exc:
            self.finished_err.emit(str(exc))


class P2PAssetError(ValueError):
    """The selected asset cannot be used (gone, unreadable pattern);
    ``title`` / message are shown as they are, nothing runs."""

    def __init__(self, title: str, message: str) -> None:
        super().__init__(message)
        self.title = title


#: The question a P2P run with a pattern on the CPU backend asks first
#: (aether_core's CPU P2P path returns before its pattern table is loaded,
#: engines/p2p.rs — the link is computed omnidirectional).
CPU_PATTERN_QUESTION = (
    "This asset has an antenna pattern, but the CPU backend ignores antenna "
    "patterns in P2P: the link would be computed for an omnidirectional "
    "antenna.\n\n"
    "Run without the pattern? (No = stop here; choose Backend AUTO or GPU "
    "to apply the pattern.)"
)


# ---------------------------------------------------------------------------
# P2P Tab Widget
# ---------------------------------------------------------------------------

class P2PTab(QWidget):
    """P2P Link Analysis tab, embedded in the main dialog.

    The parent dialog must provide:
      - ``self.iface``            -- QgisInterface
      - ``self.get_mode()``       -- returns ``"LOS"`` or ``"LOSS"``
      - ``self.get_loss_model()`` -- returns ``"ITM"``
    """

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self._parent_dialog = parent
        self.iface = parent.iface
        self._worker: Optional[_P2PWorker] = None
        self._pick_tool = None  # reference kept to prevent GC
        self._last_output_dir: Optional[str] = None
        self._last_output_name: Optional[str] = None
        #: The last run was a batch (View Plots shows one link only).
        self._last_run_batch = False

        # Rubber bands for map visualisation
        canvas = self.iface.mapCanvas()
        self._site_a_rb = QgsRubberBand(canvas, QgsWkbTypes.GeometryType.PointGeometry)
        self._site_a_rb.setColor(QColor(255, 0, 0, 200))  # Red
        self._site_a_rb.setIconSize(12)

        self._site_b_rb = QgsRubberBand(canvas, QgsWkbTypes.GeometryType.PointGeometry)
        self._site_b_rb.setColor(QColor(0, 0, 255, 200))  # Blue
        self._site_b_rb.setIconSize(12)

        self._link_line_rb = QgsRubberBand(canvas, QgsWkbTypes.GeometryType.LineGeometry)
        self._link_line_rb.setColor(QColor(255, 255, 0, 255))  # Yellow
        self._link_line_rb.setWidth(3)

        self._build_ui()
        self._connect_signals()
        # The dialog's Model combo notifies only the 360° tab; the ITM group
        # here follows it directly.
        loss_combo = getattr(parent, "combo_loss_model", None)
        if loss_combo is not None:
            loss_combo.currentIndexChanged.connect(self._update_itm_visibility)
        self._populate_raster_layers()
        # Keep the DEM combo in sync as project layers are added/removed.
        _proj = QgsProject.instance()
        _proj.layersAdded.connect(self._on_project_layers_changed)
        _proj.layersRemoved.connect(self._on_project_layers_changed)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # Asset helpers
    # ------------------------------------------------------------------

    def _asset_names(self) -> List[str]:
        """Names of the stored emitter definitions, sorted."""
        names = []
        try:
            # One entry per name — the rule the 360° tab uses too.
            names = list(resolve_assets(list_assets()))
        except Exception as exc:  # noqa: BLE001
            # A bad asset file must not stop the tab from being built.
            QgsMessageLog.logMessage(
                f"Could not list assets: {exc}", TAG, Qgis.MessageLevel.Warning)
        return sorted(names)

    def refresh_settings(self) -> None:
        """Re-read what this tab derives from QgsSettings (cheap, idempotent).

        Called by the main dialog when the Settings tab saves. The only
        settings-derived content here is the asset dropdown
        (``waveshed/assets_dir``); ``_refresh_assets`` preserves the current
        choice, so user-entered link parameters survive untouched. Binary
        discovery and the cache dir are read per run, never cached.
        """
        self._refresh_assets()

    def refresh_assets(self) -> None:
        """Re-read the asset store (the Assets tab changed it); the current
        choice is kept while the asset exists. The frequency and ERP boxes
        are not touched."""
        self._refresh_assets()

    def rename_asset(self, old: str, new: str) -> None:
        """The Assets tab renamed *old* to *new*: the dropdown follows.

        Relabelled in place with signals blocked, so the frequency/ERP boxes
        keep their values; the ``assets_changed`` that follows re-reads the
        store.
        """
        if not old or old == new:
            return
        idx = self.combo_asset.findText(old)
        if idx < 0:
            return
        blocked = self.combo_asset.blockSignals(True)
        self.combo_asset.setItemText(idx, new)
        self.combo_asset.blockSignals(blocked)
        self._update_az_rotation()

    def _refresh_assets(self) -> None:
        """Re-read the asset list, keeping the current selection if it lives."""
        current = self.combo_asset.currentText()
        blocked = self.combo_asset.blockSignals(True)
        self.combo_asset.clear()
        self.combo_asset.addItem("")
        self.combo_asset.addItems(self._asset_names())
        idx = self.combo_asset.findText(current)
        if idx >= 0:
            self.combo_asset.setCurrentIndex(idx)
        self.combo_asset.blockSignals(blocked)
        # The asset may have gained or lost its pattern (or be gone).
        self._update_az_rotation()

    def _lookup_asset(self, name: str) -> Optional[dict]:
        """The stored asset *name* (the shared ``resolve_assets`` rule), or
        None — also when the store cannot be read (logged)."""
        if not name:
            return None
        try:
            return resolve_assets(list_assets()).get(name)
        except Exception as exc:  # noqa: BLE001
            QgsMessageLog.logMessage(
                f"Could not load asset '{name}': {exc}", TAG,
                Qgis.MessageLevel.Warning)
            return None

    def _update_az_rotation(self, asset: Any = False) -> None:
        """AZ Rotation enabled only while the selected asset has an antenna
        pattern; the tooltip says why it is not. *asset*: the resolved
        asset when the caller already has it (False = look it up)."""
        spin = getattr(self, "spin_az_rotation", None)
        combo = getattr(self, "combo_asset", None)
        if spin is None or combo is None:
            return
        name = combo.currentText().strip()
        if asset is False:
            asset = self._lookup_asset(name)
        enabled, tip = az_rotation_state(name, asset)
        spin.setEnabled(enabled)
        # The tip can carry the asset's name, text from a file in a folder a
        # team may share: escaped, a tooltip renders rich text (audit
        # 2026-12-05, P-4).
        spin.setToolTip(plain_text.rich_escaped(tip))

    def _on_asset_changed(self, name: str) -> None:
        """Fill frequency and ERP (and, for a single link, Site A's height
        and height mode) from the selected asset; AZ Rotation follows.

        Blank selection leaves the current values alone, so clearing the combo
        does not silently reset a link the user typed by hand.
        """
        asset = self._lookup_asset(name)
        self._update_az_rotation(asset)
        if not asset:
            return

        if not self._is_batch():
            self._fill_site_a_height(asset)

        self.spin_freq.setValue(float(asset.get("frequency_mhz", 433.0)))
        erp = float(asset.get("erp_watts", 0.0) or 0.0)
        if erp <= 0:
            erp = compute_erp(
                float(asset.get("peak_power_watts", 10.0)),
                float(asset.get("antenna_gain_dbi", 0.0)),
            )
        self.spin_erp.setValue(erp)

    #: True once the user edited Site A's height or mode: from then on an
    #: asset no longer fills them (typed height wins, owner 2026-11-14).
    _site_a_height_touched = False
    #: Set while ``_fill_site_a_height`` writes them (not the user's edit).
    _filling_site_a = False

    def _on_site_a_height_edited(self, *_args) -> None:
        """Site A's height or mode changed — by the user unless the asset
        fill is writing them."""
        if not self._filling_site_a:
            self._site_a_height_touched = True

    def _fill_site_a_height(self, asset: dict) -> None:
        """Site A's height + height mode from the asset's defaults, as the
        360° tab fills its row (``SiteAnalysisTab._on_asset_changed``) — but
        only while the user has not set them: a height the user typed wins
        (owner, 2026-11-14), the asset's default goes into the tooltip.

        Mode first: it sets the height box's minimum (1 m AGL, below sea
        level AMSL), so filling the height first would clamp an AMSL asset's
        negative elevation to the AGL floor.
        """
        spin = getattr(self, "spin_a_height", None)
        combo = getattr(self, "combo_a_mode", None)
        if spin is None or combo is None:
            return
        mode = str(asset.get("default_height_mode", "AGL"))
        try:
            height = float(asset.get("default_height_m", 30.0))
        except (TypeError, ValueError):
            QgsMessageLog.logMessage(
                f"asset default height not a number: "
                f"{asset.get('default_height_m')!r}", TAG,
                Qgis.MessageLevel.Warning)
            return
        if self._site_a_height_touched:
            spin.setToolTip(plain_text.rich_escaped(  # mode: asset file
                f"Your height is kept. The asset's default is {height:g} m "
                f"{mode}."))
            QgsMessageLog.logMessage(
                f"P2P: Site A height kept as typed ({spin.value():g} m "
                f"{combo.currentText()}); the asset's default is {height:g} m "
                f"{mode}", TAG, Qgis.MessageLevel.Info)
            return
        self._filling_site_a = True
        try:
            idx = combo.findText(mode)
            if idx >= 0:
                combo.setCurrentIndex(idx)
            spin.setValue(height)
        finally:
            self._filling_site_a = False

    # ------------------------------------------------------------------
    # Links: single link or batch CSV
    # ------------------------------------------------------------------

    #: Built in ``_build_input_row``; None on a bare instance (tests).
    combo_input = None
    _last_run_batch = False

    def _is_batch(self) -> bool:
        """True while "Links:" is "Batch CSV" — never while the batch input
        is switched off (:data:`BATCH_INPUT_ENABLED`)."""
        combo = self.combo_input
        return (BATCH_INPUT_ENABLED and combo is not None
                and combo.currentText() == INPUT_BATCH)

    def _on_input_changed(self, *_args) -> None:
        """Single link ↔ batch CSV: the endpoints are disabled for a batch
        (the CSV has every endpoint), the CSV row shows for a batch only,
        the map markers belong to the single link."""
        batch = self._is_batch()
        self._endpoints.setEnabled(not batch)
        self._endpoints.setToolTip(
            "Not used: the batch CSV gives every link's endpoints and heights."
            if batch else "")
        self._batch_row.setVisible(batch)
        if batch:
            self._reset_rubber_bands()
        else:
            self._update_visuals()
        self._update_view_plots()

    def _update_view_plots(self) -> None:
        """View Plots is for one link: disabled (with the reason) while the
        input or the last run is a batch."""
        batch = self._is_batch() or self._last_run_batch
        self.btn_view_plots.setEnabled(not batch)
        self.btn_view_plots.setToolTip(VIEW_PLOTS_BATCH_TIP if batch else "")

    def _save_batch_csv(self) -> None:
        path = self.line_batch_csv.text().strip()
        if path:
            QgsSettings().setValue(P2P_BATCH_CSV_KEY, path)

    def _on_browse_batch(self) -> None:
        start = self.line_batch_csv.text().strip()
        path, _filter = QFileDialog.getOpenFileName(
            self, "Batch CSV", start, "CSV files (*.csv);;All files (*)")
        if path:
            self.line_batch_csv.setText(path)
            self._save_batch_csv()

    def _asset_pattern(self) -> Tuple[Optional[list], Optional[list]]:
        """The selected asset's (azimuth, elevation) pattern for the job.

        Blank Asset = no pattern (None, None). The name resolves through the
        shared rule (``asset_manager.resolve_assets``), read from the store
        now; a name that no longer resolves raises
        :class:`P2PAssetError` — refused like the 360° tab, never run as an
        omnidirectional antenna without a word.
        """
        name = self.combo_asset.currentText().strip()
        if not name:
            return None, None
        try:
            asset = resolve_assets(list_assets()).get(name)
        except Exception as exc:  # noqa: BLE001 — reported as a refusal
            raise P2PAssetError(
                "Asset not found",
                f'The asset "{name}" could not be read: {exc}') from None
        if asset is None:
            raise P2PAssetError(
                "Asset not found",
                f'The selected asset "{name}" is not in the assets folder '
                f"(renamed or deleted).\n\nAssets folder: {get_assets_dir()}\n\n"
                "Pick an asset (or leave the Asset blank to enter frequency "
                "and ERP by hand, without an antenna pattern).")
        try:
            return asset_patterns(asset, name)
        except PatternDataError as exc:
            raise P2PAssetError(
                "Antenna pattern unreadable",
                f"{exc}\n\nFix the pattern in the Assets tab.") from None

    def set_mode(self, mode: str) -> None:
        """Switch between LOS and LOSS display modes.

        Parameters
        ----------
        mode:
            ``"LOS"`` hides frequency/ERP and relabels sites as
            "Site A" / "Site B".
            ``"LOSS"`` shows frequency/ERP and labels sites as
            "Transmitter" / "Receiver".
        """
        is_loss = mode.upper() != "LOS"

        if is_loss:
            self._lbl_site_a.setText("Transmitter:")
            self._lbl_site_b.setText("Receiver:")
        else:
            self._lbl_site_a.setText("Site A:")
            self._lbl_site_b.setText("Site B:")

        self._params_group.setVisible(is_loss)
        self._is_loss_mode = is_loss
        self._update_itm_visibility()

    #: Set by :meth:`set_mode` (the dialog calls it on every mode change).
    _is_loss_mode = False

    def itm_visible_for(self, is_loss: bool) -> bool:
        """The ITM group shows in Propagation mode with model ITM only (as
        the 360° tab's ``_update_itm_visibility``)."""
        if not is_loss:
            return False
        parent = self._parent_dialog
        model = parent.get_loss_model() if hasattr(parent, "get_loss_model") else "ITM"
        return model == "ITM"

    def _update_itm_visibility(self, *_args) -> None:
        """Show/hide the ITM group for the current mode and loss model; also
        the slot of the dialog's Model combo (which notifies only the 360°
        tab itself)."""
        self.itm_group.setVisible(self.itm_visible_for(self._is_loss_mode))
        self._update_earth_radius()

    def _update_earth_radius(self, *_args) -> None:
        """Select the Earth Radius Mode for this model's family (LOS: Real,
        SIMPLE_LOSS / ITM: 4/3) and grey out what the engine cannot apply
        (gui/itm_params.earth_radius_unavailable)."""
        combo = getattr(self, "combo_earth_radius", None)
        backend = getattr(self, "combo_backend", None)
        if combo is None or backend is None:
            return
        parent = getattr(self, "_parent_dialog", None)
        loss_model = (parent.get_loss_model()
                      if self._is_loss_mode and hasattr(parent, "get_loss_model")
                      else "")
        apply_earth_radius_availability(
            combo, "LOSS" if self._is_loss_mode else "LOS", loss_model,
            backend.currentText(), read_engine_version())

    def refresh_layers(self) -> None:
        """Re-populate the DEM layer combo from the current project."""
        self._populate_raster_layers()

    def cancel_worker(self) -> None:
        """Cancel any running worker thread.  Called by the parent dialog.

        Also resets all rubber bands from the map canvas. The dialog is
        closing, so this one waits (bounded) for the run to end; Run is still
        re-enabled only by ``_on_worker_finished`` — never while the thread
        is alive, also when the wait times out.
        """
        if self._worker is not None and self._worker.isRunning():
            self._on_stop()
            self._worker.wait(5000)

        self._reset_rubber_bands()

    # ------------------------------------------------------------------
    # Rubber band management
    # ------------------------------------------------------------------

    def _has_coords_a(self) -> bool:
        """Return True if Site A has non-zero coordinates."""
        return not (self.spin_a_lat.value() == 0.0 and self.spin_a_lon.value() == 0.0)

    def _has_coords_b(self) -> bool:
        """Return True if Site B has non-zero coordinates."""
        return not (self.spin_b_lat.value() == 0.0 and self.spin_b_lon.value() == 0.0)

    def _update_visuals(self) -> None:
        """Update rubber bands on the map canvas from current spinbox values."""
        canvas = self.iface.mapCanvas()
        canvas_crs = canvas.mapSettings().destinationCrs()
        wgs84 = QgsCoordinateReferenceSystem("EPSG:4326")
        xform = QgsCoordinateTransform(wgs84, canvas_crs, QgsProject.instance())

        lat_a = self.spin_a_lat.value()
        lon_a = self.spin_a_lon.value()
        lat_b = self.spin_b_lat.value()
        lon_b = self.spin_b_lon.value()

        has_a = self._has_coords_a()
        has_b = self._has_coords_b()

        # Site A marker
        if has_a:
            pt_a = xform.transform(QgsPointXY(lon_a, lat_a))
            self._site_a_rb.setToGeometry(QgsGeometry.fromPointXY(pt_a), None)
            self._site_a_rb.show()
        else:
            self._site_a_rb.reset(QgsWkbTypes.GeometryType.PointGeometry)

        # Site B marker
        if has_b:
            pt_b = xform.transform(QgsPointXY(lon_b, lat_b))
            self._site_b_rb.setToGeometry(QgsGeometry.fromPointXY(pt_b), None)
            self._site_b_rb.show()
        else:
            self._site_b_rb.reset(QgsWkbTypes.GeometryType.PointGeometry)

        # Link line between the two sites
        if has_a and has_b:
            pt_a = xform.transform(QgsPointXY(lon_a, lat_a))
            pt_b = xform.transform(QgsPointXY(lon_b, lat_b))
            self._link_line_rb.setToGeometry(
                QgsGeometry.fromPolylineXY([pt_a, pt_b]), None
            )
            self._link_line_rb.show()
        else:
            self._link_line_rb.reset(QgsWkbTypes.GeometryType.LineGeometry)

    def _reset_rubber_bands(self) -> None:
        """Clear all rubber bands from the map canvas."""
        self._site_a_rb.reset(QgsWkbTypes.GeometryType.PointGeometry)
        self._site_b_rb.reset(QgsWkbTypes.GeometryType.PointGeometry)
        self._link_line_rb.reset(QgsWkbTypes.GeometryType.LineGeometry)

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        main_layout = QVBoxLayout(self)

        # ---- Links: single link (Site A / Site B) or the user's batch CSV ----
        # Hidden and disabled (BATCH_INPUT_ENABLED, owner 2026-11-14); the
        # code stays so the input can be switched back on.
        self._links_row = QWidget()
        self._links_row.setLayout(self._build_input_row())
        self._links_row.setVisible(BATCH_INPUT_ENABLED)
        main_layout.addWidget(self._links_row)

        # The two endpoints, disabled as a whole while a batch CSV is chosen.
        self._endpoints = QWidget()
        endpoints_layout = QVBoxLayout(self._endpoints)
        endpoints_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.addWidget(self._endpoints)
        self._build_endpoints(endpoints_layout)

        # ---- Parameters group (frequency / ERP, visible in LOSS mode only) ----
        main_layout.addWidget(self._build_params_group())

        # ---- ITM parameters (Propagation mode with model ITM only) ----
        # This tab's own instance (owner, 2026-11-14): the link can be
        # computed for other ground / climate than the 360° run.
        self.itm_group = ItmParamsGroup()
        self.itm_group.setVisible(False)
        main_layout.addWidget(self.itm_group)

        # ---- Analysis settings (DEM, resolution, backend, output dir) ----
        main_layout.addWidget(self._build_analysis_group())

        # ---- Results area ----
        results_group = QGroupBox("Results")
        results_layout = QVBoxLayout(results_group)
        # Engine messages and result rows (batch names from a CSV): a plain
        # log — QTextEdit.append renders a line that looks like HTML.
        self.result_area = plain_text.PlainTextLog()
        self.result_area.setReadOnly(True)
        results_layout.addWidget(self.result_area)
        main_layout.addWidget(results_group)

        # ---- Progress bar + Run / View Plots buttons ----
        bottom_layout = QHBoxLayout()
        self.progress_bar = QProgressBar()
        self.progress_bar.setVisible(False)
        bottom_layout.addWidget(self.progress_bar, stretch=1)

        self.btn_view_plots = QPushButton("View Plots")
        self.btn_view_plots.setVisible(False)
        bottom_layout.addWidget(self.btn_view_plots)

        self.btn_stop = QPushButton("Stop")
        self.btn_stop.setVisible(False)
        bottom_layout.addWidget(self.btn_stop)
        self.btn_run = QPushButton("Run Analysis")
        bottom_layout.addWidget(self.btn_run)
        main_layout.addLayout(bottom_layout)

        self._on_input_changed()
        self._update_az_rotation()

    def _build_input_row(self) -> QHBoxLayout:
        """"Links: [Single link | Batch CSV]  [path] [Browse…]"."""
        row = QHBoxLayout()
        row.addWidget(QLabel("Links:"))
        self.combo_input = QComboBox()
        self.combo_input.addItems([INPUT_SINGLE, INPUT_BATCH])
        self.combo_input.setToolTip(
            "Single link: Site A to Site B below.\n"
            "Batch CSV: every source (S) row of a CSV file paired with every "
            "receiver (R) row; Site A / Site B are not used.")
        row.addWidget(self.combo_input)

        self._batch_row = QWidget()
        batch_layout = QHBoxLayout(self._batch_row)
        batch_layout.setContentsMargins(0, 0, 0, 0)
        self.line_batch_csv = QLineEdit()
        self.line_batch_csv.setPlaceholderText("batch CSV file")
        self.line_batch_csv.setToolTip(BATCH_FORMAT_TIP)
        # Remembered across dialog opens, like the output folder.
        self.line_batch_csv.setText(
            str(QgsSettings().value(P2P_BATCH_CSV_KEY, "") or ""))
        self.line_batch_csv.editingFinished.connect(self._save_batch_csv)
        batch_layout.addWidget(self.line_batch_csv, stretch=1)
        self.btn_browse_batch = QPushButton("Browse…")
        self.btn_browse_batch.setToolTip(BATCH_FORMAT_TIP)
        batch_layout.addWidget(self.btn_browse_batch)
        row.addWidget(self._batch_row, stretch=1)
        row.addStretch()

        self.combo_input.currentIndexChanged.connect(self._on_input_changed)
        self.btn_browse_batch.clicked.connect(self._on_browse_batch)
        return row

    def _build_endpoints(self, main_layout: QVBoxLayout) -> None:
        """Site A / Transmitter and Site B / Receiver into *main_layout*."""
        # ---- Site A / Transmitter ----
        self._lbl_site_a = QLabel("Site A:")
        self._lbl_site_a.setStyleSheet("font-weight: bold;")
        main_layout.addWidget(self._lbl_site_a)

        site_a_form = QFormLayout()

        # Location row
        a_loc_layout = QHBoxLayout()
        self.spin_a_lat = QDoubleSpinBox()
        self.spin_a_lat.setRange(-90.0, 90.0)
        self.spin_a_lat.setDecimals(6)
        self.spin_a_lat.setPrefix("Lat ")
        self.spin_a_lat.setMinimumWidth(130)
        a_loc_layout.addWidget(self.spin_a_lat)

        self.spin_a_lon = QDoubleSpinBox()
        self.spin_a_lon.setRange(-180.0, 180.0)
        self.spin_a_lon.setDecimals(6)
        self.spin_a_lon.setPrefix("Lon ")
        self.spin_a_lon.setMinimumWidth(130)
        a_loc_layout.addWidget(self.spin_a_lon)

        self.btn_pick_a = QPushButton("Pick from Map")
        a_loc_layout.addWidget(self.btn_pick_a)
        site_a_form.addRow("Location:", a_loc_layout)

        # Height row
        a_height_layout = QHBoxLayout()
        self.spin_a_height = QDoubleSpinBox()
        self.spin_a_height.setRange(MIN_AMSL_M, 10000.0)
        # One decimal, because that is all the batch CSV carries: the row is
        # written with "%.1f", so a second decimal typed here would be silently
        # dropped on the way to the engine.
        self.spin_a_height.setDecimals(1)
        self.spin_a_height.setValue(30.0)
        self.spin_a_height.setSuffix(" m")
        a_height_layout.addWidget(self.spin_a_height)

        a_height_layout.addWidget(QLabel("Mode:"))
        self.combo_a_mode = QComboBox()
        self.combo_a_mode.addItems(["AGL", "AMSL"])
        a_height_layout.addWidget(self.combo_a_mode)
        a_height_layout.addStretch()
        site_a_form.addRow("Height:", a_height_layout)

        # 1 m floor while the mode is AGL, below sea level once it is AMSL.
        bind_height_mode(self.spin_a_height, self.combo_a_mode)
        # Typed height wins (owner, 2026-11-14): once the user edits Site A's
        # height or mode, picking an asset no longer overwrites them.
        self.spin_a_height.valueChanged.connect(self._on_site_a_height_edited)
        self.combo_a_mode.currentIndexChanged.connect(
            self._on_site_a_height_edited)

        main_layout.addLayout(site_a_form)

        # ---- Site B / Receiver ----
        self._lbl_site_b = QLabel("Site B:")
        self._lbl_site_b.setStyleSheet("font-weight: bold;")
        main_layout.addWidget(self._lbl_site_b)

        site_b_form = QFormLayout()

        # Location row
        b_loc_layout = QHBoxLayout()
        self.spin_b_lat = QDoubleSpinBox()
        self.spin_b_lat.setRange(-90.0, 90.0)
        self.spin_b_lat.setDecimals(6)
        self.spin_b_lat.setPrefix("Lat ")
        self.spin_b_lat.setMinimumWidth(130)
        b_loc_layout.addWidget(self.spin_b_lat)

        self.spin_b_lon = QDoubleSpinBox()
        self.spin_b_lon.setRange(-180.0, 180.0)
        self.spin_b_lon.setDecimals(6)
        self.spin_b_lon.setPrefix("Lon ")
        self.spin_b_lon.setMinimumWidth(130)
        b_loc_layout.addWidget(self.spin_b_lon)

        self.btn_pick_b = QPushButton("Pick from Map")
        b_loc_layout.addWidget(self.btn_pick_b)
        site_b_form.addRow("Location:", b_loc_layout)

        # Height row
        b_height_layout = QHBoxLayout()
        self.spin_b_height = QDoubleSpinBox()
        self.spin_b_height.setRange(MIN_AMSL_M, 10000.0)
        # See spin_a_height: the batch CSV is written with "%.1f".
        self.spin_b_height.setDecimals(1)
        self.spin_b_height.setValue(1.5)
        self.spin_b_height.setSuffix(" m")
        b_height_layout.addWidget(self.spin_b_height)

        b_height_layout.addWidget(QLabel("Mode:"))
        self.combo_b_mode = QComboBox()
        self.combo_b_mode.addItems(["AGL", "AMSL"])
        b_height_layout.addWidget(self.combo_b_mode)
        b_height_layout.addStretch()
        site_b_form.addRow("Height:", b_height_layout)

        # 1 m floor while the mode is AGL, below sea level once it is AMSL.
        bind_height_mode(self.spin_b_height, self.combo_b_mode)

        main_layout.addLayout(site_b_form)

    # -- Parameters group (frequency / ERP, visible in LOSS mode only) -----

    def _build_params_group(self) -> QGroupBox:
        self._params_group = QGroupBox("Parameters")
        layout = QFormLayout(self._params_group)

        # Asset picker — the same emitter definitions the 360° tab offers.
        # P2PParams already carried az_pattern/el_pattern/az_rotation; only the
        # controls were missing, so a P2P link could not use a stored emitter
        # and every frequency/ERP had to be retyped by hand.
        self.combo_asset = QComboBox()
        self.combo_asset.addItem("")  # blank = enter values manually
        self.combo_asset.addItems(self._asset_names())
        self.combo_asset.setToolTip(
            "Emitter definition from the Assets tab. Selecting one fills in "
            "frequency and ERP below and, for a single link, Site A's height "
            "and height mode; leave blank to enter them by hand."
        )
        self.combo_asset.currentTextChanged.connect(self._on_asset_changed)
        layout.addRow("Asset:", self.combo_asset)

        self.spin_freq = QDoubleSpinBox()
        self.spin_freq.setRange(1.0, 3000.0)
        self.spin_freq.setValue(433.0)
        self.spin_freq.setSuffix(" MHz")
        layout.addRow("Frequency (MHz):", self.spin_freq)

        self.spin_erp = QDoubleSpinBox()
        self.spin_erp.setRange(0.001, 1000000.0)
        self.spin_erp.setValue(10.0)
        self.spin_erp.setDecimals(3)
        self.spin_erp.setSuffix(" W")
        layout.addRow("ERP (Watts):", self.spin_erp)

        # Whole degrees: the engine rounds the rotation (antenna.rs).
        self.spin_az_rotation = QDoubleSpinBox()
        self.spin_az_rotation.setRange(0.0, 359.0)
        self.spin_az_rotation.setDecimals(0)
        self.spin_az_rotation.setValue(0.0)
        self.spin_az_rotation.setWrapping(True)
        self.spin_az_rotation.setSuffix("°")
        # Enabled only while the selected asset has a pattern
        # (_update_az_rotation; the tooltip says why when it is not).
        self.spin_az_rotation.setToolTip(AZ_ROTATION_TIP)
        layout.addRow("AZ Rotation:", self.spin_az_rotation)

        # Hidden by default (LOS mode).
        self._params_group.setVisible(False)

        return self._params_group

    # -- Analysis group (DEM, resolution, backend, output dir) -------------

    def _build_analysis_group(self) -> QGroupBox:
        group = QGroupBox("Analysis")
        layout = QFormLayout(group)

        # DEM Layer (+ "Folder…" to pick a local terrain folder) and
        # Resolution on one row
        dem_row = QHBoxLayout()
        # Searchable popup (layer tree + filter); the combo itself is unchanged.
        self.combo_dem = layer_picker.LayerPickerCombo()
        self.combo_dem.set_refresh(lambda: self._populate_raster_layers())
        dem_row.addWidget(self.combo_dem, stretch=1)
        self.btn_dem_folder = QPushButton(terrain_dirs.FOLDER_BUTTON_TEXT)
        self.btn_dem_folder.setToolTip(terrain_dirs.FOLDER_BUTTON_TOOLTIP)
        dem_row.addWidget(self.btn_dem_folder)
        self.btn_dem_selected = layer_picker.make_selected_button()
        dem_row.addWidget(self.btn_dem_selected)
        dem_row.addWidget(QLabel("Resolution:"))
        self.combo_resolution = QComboBox()
        self.combo_resolution.addItems([str(r) for r in VALID_RESOLUTIONS])
        self.combo_resolution.setCurrentIndex(2)  # default "10"
        dem_row.addWidget(self.combo_resolution)
        layout.addRow("DEM Layer:", dem_row)

        # Backend + Output Dir on one row
        backend_row = QHBoxLayout()
        self.combo_backend = QComboBox()
        self.combo_backend.addItems(["AUTO", "GPU", "CPU"])
        backend_row.addWidget(self.combo_backend)
        backend_row.addWidget(QLabel("Output Dir:"))
        self.line_output_dir = QLineEdit()
        # Remembered across dialog opens (the dialog is rebuilt each time).
        bind_output_dir(self.line_output_dir, P2P_OUTPUT_DIR_KEY)
        backend_row.addWidget(self.line_output_dir, stretch=1)
        self.btn_browse_dir = QPushButton("Browse")
        backend_row.addWidget(self.btn_browse_dir)
        layout.addRow("Backend:", backend_row)

        # Earth Radius Mode — every mode (LOS included), as in the 360° tab.
        # Real / 4/3, default by model; Real greyed out on an older engine.
        self.combo_earth_radius = QComboBox()
        setup_earth_radius_combo(self.combo_earth_radius)
        layout.addRow("Earth Radius Mode:", self.combo_earth_radius)
        self.combo_backend.currentTextChanged.connect(self._update_earth_radius)

        return group

    # ------------------------------------------------------------------
    # Signal wiring
    # ------------------------------------------------------------------

    def _connect_signals(self) -> None:
        self.btn_run.clicked.connect(self._on_run)
        self.btn_stop.clicked.connect(self._on_stop)
        self.btn_view_plots.clicked.connect(self._on_view_plots)

        # Map pick buttons
        self.btn_pick_a.clicked.connect(lambda: self._on_pick_from_map("a"))
        self.btn_pick_b.clicked.connect(lambda: self._on_pick_from_map("b"))

        # Browse button
        self.btn_browse_dir.clicked.connect(self._on_browse_dir)
        # "Folder…" beside the DEM combo
        self.btn_dem_folder.clicked.connect(self._on_pick_terrain_dir)
        # "◎ Selected" beside it
        self.btn_dem_selected.clicked.connect(self._on_use_selected_layer)

        # Update rubber bands when coordinates change
        self.spin_a_lat.valueChanged.connect(self._update_visuals)
        self.spin_a_lon.valueChanged.connect(self._update_visuals)
        self.spin_b_lat.valueChanged.connect(self._update_visuals)
        self.spin_b_lon.valueChanged.connect(self._update_visuals)

    # ------------------------------------------------------------------
    # Populate raster layers
    # ------------------------------------------------------------------

    def _populate_raster_layers(self, select_dir: str = "") -> None:
        """Fill the DEM combo: the local terrain folders, as in the 360° tab
        (Settings → Local terrain dir, then the folders picked with
        "Folder…" — ``terrain_dirs.combo_folders``), then the project's
        raster layers in layer-tree order (a repeated name is shown with its
        group path — ``layer_picker.layer_entries``); the searchable popup
        gets the same entries.

        Preserves the current selection across refills so a live update (a
        layer added or removed) does not reset the user's choice;
        *select_dir* (a folder just picked) is selected instead.
        """
        idx = self.combo_dem.currentIndex()
        prev_id = None
        if getattr(self, "_dem_layers", None) and 0 <= idx < len(self._dem_layers):
            prev_id = self._dem_key(self._dem_layers[idx])

        self.combo_dem.blockSignals(True)
        self.combo_dem.clear()
        self._dem_layers: list = []  # QgsRasterLayer or str (folder path)
        terrain_dirs.add_folder_entries(self.combo_dem, self._dem_layers)
        picker = layer_picker.folder_entries(
            self._dem_layers, terrain_dirs.entry_label)
        # Skip our own result rasters (coverage/P2P); keep terrain we made.
        for entry in layer_picker.layer_entries(
                QgsProject.instance(), self._dem_layer_eligible):
            self.combo_dem.addItem(entry.label)
            self._dem_layers.append(entry.layer)
            picker.append(entry)
        layer_picker.set_picker_entries(self.combo_dem, picker)

        picked = terrain_dirs.folder_index(self._dem_layers, select_dir)
        if picked >= 0:
            self.combo_dem.setCurrentIndex(picked)
        elif prev_id is not None:
            for i, entry in enumerate(self._dem_layers):
                if self._dem_key(entry) == prev_id:
                    self.combo_dem.setCurrentIndex(i)
                    break
        self.combo_dem.blockSignals(False)

    @staticmethod
    def _dem_key(entry) -> Optional[str]:
        """Stable identity of a DEM list entry (folder path or layer id)."""
        if isinstance(entry, str):
            return "dir:" + entry
        try:
            return "layer:" + entry.id()
        except Exception:  # noqa: BLE001 — a deleted layer has no id
            return None

    @staticmethod
    def _dem_layer_eligible(layer) -> bool:
        return isinstance(layer, QgsRasterLayer) and not hide_from_dem_picker(layer)

    def _on_use_selected_layer(self) -> None:
        """"◎ Selected": take the layer selected in the QGIS Layers panel,
        or say why it cannot be the DEM."""
        problem = layer_picker.use_selected_dem(
            self.iface, self.combo_dem, lambda: self._dem_layers,
            self._populate_raster_layers, QgsRasterLayer, hide_from_dem_picker)
        if problem:
            layer_picker.notify(self.iface, self.btn_dem_selected, problem)

    def _on_project_layers_changed(self, *args) -> None:
        """Repopulate the DEM combo when project layers are added/removed."""
        self._populate_raster_layers()

    def _on_pick_terrain_dir(self) -> None:
        """"Folder…": pick a local terrain folder in the file browser. It is
        selected at once and listed in both tabs' DEM combo from now on;
        Cancel changes nothing."""
        path = terrain_dirs.ask_terrain_dir(self, self._selected_terrain_dir())
        if path:
            self._populate_raster_layers(select_dir=path)
            terrain_dirs.announce_pick(self._parent_dialog, self)

    def _selected_dem_layer(self) -> Optional[QgsRasterLayer]:
        """Return the currently selected DEM layer, or None (also when a
        local terrain folder is selected — see :meth:`_selected_terrain_dir`)."""
        idx = self.combo_dem.currentIndex()
        if 0 <= idx < len(self._dem_layers):
            entry = self._dem_layers[idx]
            return None if isinstance(entry, str) else entry
        return None

    def _selected_terrain_dir(self) -> str:
        """The local terrain folder (the Settings one or one picked with
        "Folder…") when it is the selected DEM entry, else ""."""
        idx = self.combo_dem.currentIndex()
        if 0 <= idx < len(self._dem_layers):
            entry = self._dem_layers[idx]
            if isinstance(entry, str):
                return entry
        return ""

    # ------------------------------------------------------------------
    # Slot: Pick from Map
    # ------------------------------------------------------------------

    def _on_pick_from_map(self, target: str) -> None:
        """Activate map point capture for site A or site B.

        Parameters
        ----------
        target:
            ``"a"`` for Site A / Transmitter,
            ``"b"`` for Site B / Receiver.
        """
        if target == "a":
            callback = self._on_point_picked_a
        else:
            callback = self._on_point_picked_b

        # The pick session minimizes the dialog and restores it when the
        # pick ends (capture, Esc, Cancel) — never while the user only
        # switched to another map tool to navigate (see map_tools).
        self._pick_tool = activate_point_capture(
            self.iface, callback, dialog=self._parent_dialog,
            target="site A" if target == "a" else "site B")

    def _on_point_picked_a(self, lat: float, lon: float) -> None:
        self.spin_a_lat.setValue(lat)
        self.spin_a_lon.setValue(lon)
        self._announce_pick()

    def _on_point_picked_b(self, lat: float, lon: float) -> None:
        self.spin_b_lat.setValue(lat)
        self.spin_b_lon.setValue(lon)
        self._announce_pick()

    def _announce_pick(self) -> None:
        """Tell the dialog a site was placed here, so 360 can drop its own."""
        notify = getattr(self._parent_dialog, "sites_picked_in", None)
        if callable(notify):
            notify(self)

    def clear_sites(self) -> None:
        """Drop both endpoints.

        Called when the user starts placing sites in the 360 tab instead: the
        two tabs describe different analyses of the same map, and leaving stale
        endpoints here means a later P2P run silently uses coordinates the user
        last touched in another tab.
        """
        for spin in (self.spin_a_lat, self.spin_a_lon,
                     self.spin_b_lat, self.spin_b_lon):
            blocked = spin.blockSignals(True)
            spin.setValue(0.0)
            spin.blockSignals(blocked)
        self._reset_rubber_bands()

    # ------------------------------------------------------------------
    # Slot: Browse output directory
    # ------------------------------------------------------------------

    def _on_browse_dir(self) -> None:
        path = QFileDialog.getExistingDirectory(
            self, "Select Output Directory", self.line_output_dir.text()
        )
        if path:
            self.line_output_dir.setText(path)
            save_output_dir(P2P_OUTPUT_DIR_KEY, path)

    # ------------------------------------------------------------------
    # Slot: View Plots
    # ------------------------------------------------------------------

    def _on_view_plots(self) -> None:
        """Open the P2P result viewer dialog (a single link's run only)."""
        if self._last_run_batch:
            return
        if not self._last_output_dir or not self._last_output_name:
            QMessageBox.information(
                self, "No Results", "Run an analysis first to generate plots."
            )
            return

        parent = self._parent_dialog
        analysis_mode = parent.get_mode() if hasattr(parent, "get_mode") else "LOS"

        if analysis_mode == "LOS":
            freq_mhz = 0.0
            tx_dbm = 0.0
        else:
            freq_mhz = self.spin_freq.value()
            erp_watts = self.spin_erp.value()
            # Convert ERP (Watts) to dBm: P_dBm = 10 * log10(P_mW)
            if erp_watts > 0:
                tx_dbm = 10.0 * math.log10(erp_watts * 1000.0)
            else:
                tx_dbm = 0.0

        try:
            viewer = _P2PResultViewer(
                output_dir=self._last_output_dir,
                output_name=self._last_output_name,
                freq_mhz=freq_mhz,
                tx_height=self.spin_a_height.value(),
                rx_height=self.spin_b_height.value(),
                tx_dbm=tx_dbm,
                parent=self,
            )
            viewer.show()
        except Exception as exc:
            QMessageBox.critical(
                self, "Plot Error", f"Failed to open plot viewer:\n{exc}"
            )

    # ------------------------------------------------------------------
    # Collect parameters from widgets
    # ------------------------------------------------------------------

    def _earth_radius(self) -> str:
        """Earth Radius Mode (the Analysis group's combo); the engine default
        on a bare instance without it (tests)."""
        combo = getattr(self, "combo_earth_radius", None)
        return earth_radius_value(combo) if combo is not None else "FOUR_THIRDS"

    def _itm_values(self) -> dict:
        """The ITM group's ``P2PParams`` fields (eps … earth_radius); {} on a
        bare instance without the group (the dataclass defaults are the
        group's defaults)."""
        group = getattr(self, "itm_group", None)
        return group.values() if group is not None else {}

    def _collect_params(self, batch_entries: Optional[list] = None) -> P2PParams:
        """Read all widget values into a P2PParams dataclass.

        *batch_entries* (the user's batch CSV, ``read_batch_links``): the job's
        ``tx`` is the batch's first source row (``batch_reference_source``),
        its ``rx`` height/mode the first receiver row's — the endpoint boxes
        are not used.
        """
        params = self._collect_link_params()
        if batch_entries:
            lat, lon, height, mode = batch_reference_source(batch_entries)
            rx = next(e for e in batch_entries if e[0] != "S")
            params = dataclasses.replace(
                params, tx_lat=lat, tx_lon=lon, tx_height=height, tx_mode=mode,
                rx_height=float(rx[4]), rx_mode=str(rx[5]))
        return params

    def _collect_link_params(self) -> P2PParams:
        """The widgets as a single link's P2PParams."""
        parent = self._parent_dialog
        analysis_mode = parent.get_mode() if hasattr(parent, "get_mode") else "LOS"

        az_data = el_data = None
        az_rotation = None
        if analysis_mode != "LOSS":
            model = "LOS"
            freq = 0.0
            erp = 0.0
        else:
            model = parent.get_loss_model() if hasattr(parent, "get_loss_model") else "ITM"
            freq = self.spin_freq.value()
            erp = self.spin_erp.value()
            # The selected asset's antenna pattern (Propagation mode only);
            # the rotation travels only with it (job_builder._build_tx).
            az_data, el_data = self._asset_pattern()
            if az_data or el_data:
                az_rotation = whole_degrees(self.spin_az_rotation.value())

        return P2PParams(
            # Site A / Transmitter
            tx_lat=self.spin_a_lat.value(),
            tx_lon=self.spin_a_lon.value(),
            tx_height=self.spin_a_height.value(),
            tx_mode=self.combo_a_mode.currentText(),
            az_rotation=az_rotation,
            az_pattern_data=az_data,
            el_pattern_data=el_data,
            freq_mhz=freq,
            erp_watts=erp,
            # Site B / Receiver
            rx_height=self.spin_b_height.value(),
            rx_mode=self.combo_b_mode.currentText(),
            # Analysis
            model=model,
            resolution_m=int(self.combo_resolution.currentText()),
            backend=self.combo_backend.currentText(),
            # ITM parameters: this tab's ITM group (before 2026-11-14 P2P ITM
            # always ran the engine defaults). Earth Radius Mode: every mode.
            **self._itm_values(),
            earth_radius=self._earth_radius(),
            # Output
            output_name=f"p2p_{datetime.now().strftime('%Y%m%d_%H%M%S')}",
        )

    def _check_terrain_folder(self, terrain_dir: str, batch_file: str,
                              params: Any) -> bool:
        """The 360° tab's pre-run folder checks, for the link's terrain area.

        Raster folder: index scan off the GUI thread, one prompt for unusable
        files (skip or cancel), coverage over the link area. Pre-built .abt
        folder: the tile per footprint is chosen by the plugin and any missing
        resolution is asked about. False = the user cancelled.
        """
        c_lat, c_lon, range_km = _terrain_extent_for_batch(batch_file)
        if not is_abt_tile_dir(terrain_dir):
            try:
                scan = terrain_folder_scan.scan_folder(self, terrain_dir)
            except RuntimeError as exc:
                plain_text.critical(self, "Terrain folder could not be read", str(exc))
                return False
            if scan is None:
                return False
            answer = terrain_folder_scan.resolve_folder_problems(
                self, terrain_dir, scan["index"],
                decisions=terrain_index.approved_decisions(terrain_dir, scan["index"]))
            if answer is None:
                return False
            terrain_index.approve(terrain_dir, answer[1], scan["index"])
            union = analysis_bbox(c_lat, c_lon, range_km, 0.0, 360.0)
            try:
                checked = terrain_folder_scan.scan_folder(
                    self, terrain_dir, refresh=False, title="Checking terrain coverage",
                    after=lambda _idx: terrain_coverage_warning(
                        terrain_dir, union, resolution_m=params.resolution_m))
            except RuntimeError:
                checked = {"extra": None}
            if checked is None:
                return False
            cov = checked["extra"]
            return not cov or plain_text.warning(  # file names
                self, "Incomplete terrain coverage", cov + "\n\nRun anyway?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes
        sel = select_abt_tiles(terrain_dir, c_lat, c_lon,
                               [(range_km * 1000.0, params.resolution_m)])
        _log_prepared_buildings(terrain_dir, sel)
        if not sel.substitutions:
            return True
        shown = "\n".join(f"  • {x}" for x in sel.substitutions[:12])
        more = (f"\n  … and {len(sel.substitutions) - 12} more"
                if len(sel.substitutions) > 12 else "")
        return QMessageBox.warning(
            self, "Terrain resolution not available",
            "The pre-built terrain folder does not have the resolution these "
            "areas need:\n\n" + shown + more + "\n\nRun anyway with the closest "
            "resolution the folder has there?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes

    # ------------------------------------------------------------------
    # Validation
    # ------------------------------------------------------------------

    def _validate_inputs(self) -> Optional[str]:
        """Validate user inputs before running analysis.

        Returns an error message string, or None if everything is valid.
        """
        if self._selected_dem_layer() is None and not self._selected_terrain_dir():
            return "Please select a DEM raster layer or the local terrain folder."

        output_dir = self.line_output_dir.text().strip()
        if not output_dir:
            return "Please specify an output directory."

        if self._is_batch():
            # The batch CSV is checked by _read_user_batch (every line).
            return None

        a_lat = self.spin_a_lat.value()
        a_lon = self.spin_a_lon.value()
        b_lat = self.spin_b_lat.value()
        b_lon = self.spin_b_lon.value()

        if a_lat == 0.0 and a_lon == 0.0:
            return "Please set the Site A / Transmitter location."
        if b_lat == 0.0 and b_lon == 0.0:
            return "Please set the Site B / Receiver location."

        # Antenna heights. The spinbox minimums already stop this while typing,
        # but a saved/restored state or a programmatic setValue can still get a
        # sub-floor AGL height in, and build_p2p_job raises on it — reporting it
        # here turns a worker-thread traceback into a plain message. AMSL rows
        # are absolute elevations and are deliberately left alone.
        for label, spin, combo in (
            ("Site A / Transmitter height", self.spin_a_height, self.combo_a_mode),
            ("Site B / Receiver height", self.spin_b_height, self.combo_b_mode),
        ):
            height_error = height_floor_error(
                label, spin.value(), combo.currentText(),
            )
            if height_error is not None:
                return height_error

        return None

    # ------------------------------------------------------------------
    # Slot: Run Analysis
    # ------------------------------------------------------------------

    def _on_run(self) -> None:
        # Guard against double-click while already running.
        if self._worker is not None and self._worker.isRunning():
            return

        error = self._validate_inputs()
        if error:
            QMessageBox.warning(self, "Validation Error", error)
            return
        # The folder this run uses is the one the next dialog opens with.
        save_output_dir(P2P_OUTPUT_DIR_KEY, self.line_output_dir.text())

        # A batch: the user's CSV, every line checked before anything runs.
        batch_entries = None
        if self._is_batch():
            batch_csv = self.line_batch_csv.text().strip()
            try:
                batch_entries = read_batch_links(batch_csv)
            except (OSError, ValueError) as exc:
                plain_text.warning(  # quotes the CSV's cells
                    self, "Batch CSV refused",
                    f"{exc}\n\nFile: {batch_csv}\n\nFormat:\n{BATCH_FORMAT_TIP}")
                return
            self._save_batch_csv()

        # The engine has to be there. Terrain preparation falls back to the
        # slow QGIS raster path when aether_converter is missing, so without
        # this the user waits out the whole extract before hitting the error.
        engine_warning = setup_warning()
        if engine_warning:
            show_run_error(self, setup_title(engine_warning), engine_warning)
            return

        dem_layer = self._selected_dem_layer()
        terrain_dir = self._selected_terrain_dir()

        # Guard against a basemap/imagery layer (e.g. OpenStreetMap) being
        # used as the terrain source — elevation data is required.
        warn = dem_layer_warning(dem_layer) if dem_layer is not None else None
        if warn and plain_text.warning(  # names the layer
            self, "Not a DEM?", warn + "\n\nUse it anyway?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return

        # Absolute (against QGIS's current directory): the engine runs in its
        # own working directory (private_dirs.engine_cwd).
        output_dir = private_dirs.abs_path(self.line_output_dir.text().strip())

        try:
            params = self._collect_params(batch_entries)
        except P2PAssetError as exc:
            plain_text.warning(self, exc.title, str(exc))  # asset names
            return

        # ---- The CPU backend computes P2P without the pattern ----
        if has_pattern_data(params) and (params.backend or "").upper() == "CPU":
            if QMessageBox.question(
                self, "Antenna pattern ignored on CPU", CPU_PATTERN_QUESTION,
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            ) != QMessageBox.StandardButton.Yes:
                return
            # The job then says what is computed: no pattern, no rotation.
            params = dataclasses.replace(
                params, az_pattern_data=None, el_pattern_data=None,
                az_rotation=None)
            QgsMessageLog.logMessage(
                "P2P: CPU backend — running without the asset's antenna "
                "pattern (the user's choice)", TAG, Qgis.MessageLevel.Info)

        if batch_entries is not None:
            # The engine reads a clean copy of exactly the rows checked
            # above (job_builder.write_engine_batch_csv): Excel's "CSV UTF-8"
            # byte-order mark or a lower-case 's' in the user's file would
            # otherwise turn a source into a receiver there, silently.
            user_csv = self.line_batch_csv.text().strip()
            try:
                batch_file = write_engine_batch_csv(batch_entries)
            except (OSError, ValueError) as exc:
                plain_text.warning(
                    self, "Batch CSV refused", f"{exc}\n\nFile: {user_csv}")
                return
            QgsMessageLog.logMessage(
                f"P2P batch: {user_csv} — {len(batch_entries)} site(s), "
                f"{batch_link_count(batch_entries)} link(s); job.tx = the "
                f"first source row; the engine reads the checked rows from "
                f"{batch_file}", TAG, Qgis.MessageLevel.Info)
        else:
            # Generate a temp 2-line batch CSV from the two endpoints.
            batch_file = _write_temp_batch_csv(
                tx_lat=self.spin_a_lat.value(),
                tx_lon=self.spin_a_lon.value(),
                tx_height=self.spin_a_height.value(),
                tx_mode=self.combo_a_mode.currentText(),
                rx_lat=self.spin_b_lat.value(),
                rx_lon=self.spin_b_lon.value(),
                rx_height=self.spin_b_height.value(),
                rx_mode=self.combo_b_mode.currentText(),
            )

        # ---- Confirm parameters that leave the model's validated range ----
        # ITM raises its own kwx indicator for these, but neither AETHER nor
        # Splat surfaces it, so an out-of-range run looks like a valid one.
        model_issues = model_warnings(params)
        if any(w.severity == INVALID for w in model_issues):
            if QMessageBox.warning(
                self, "Outside the propagation model's range",
                "These parameters are outside the range the propagation model is "
                "defined for. The run will complete, but the numbers it produces "
                "are probably invalid.\n\n"
                + format_model_warnings(model_issues)
                + "\n\nRun anyway?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            ) != QMessageBox.StandardButton.Yes:
                return

        # ---- Confirm an unreasonably large terrain download ----
        # Price the tile POOL, not the whole tile set: estimate_terrain_disk_mb
        # counted every tile the link needs whether or not it was already on
        # disk, so a fully-cached link still announced tens of gigabytes of
        # "download" — which trained users to click straight through it.
        disk_mb = 0
        cached_mb = 0
        try:
            c_lat, c_lon, range_km = _terrain_extent_for_batch(batch_file)
            plan = terrain_plan(
                terrain_dir or (dem_layer.source() if dem_layer else ""),
                c_lat, c_lon, range_km, params.resolution_m,
            )
            disk_mb = plan["download_mb"]
            cached_mb = plan["total_mb"] - plan["download_mb"]
        except Exception:  # noqa: BLE001 — an estimate must never block a run.
            disk_mb = 0
            cached_mb = 0
        if terrain_dir and not self._check_terrain_folder(terrain_dir, batch_file, params):
            return
        warn = terrain_size_warning(disk_mb, cached_mb)
        if warn is not None:
            msg, strong = warn
            default = (
                QMessageBox.StandardButton.No if strong
                else QMessageBox.StandardButton.Yes
            )
            if QMessageBox.warning(
                self, "Large terrain download", msg,
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, default,
            ) != QMessageBox.StandardButton.Yes:
                return

        self._launch_worker(params, dem_layer, output_dir, batch_file,
                            terrain_dir, batch=batch_entries is not None)

    def _launch_worker(
        self, params: P2PParams, dem_layer: Optional[QgsRasterLayer],
        output_dir: str, batch_file: str, terrain_dir: str,
        batch: bool = False,
    ) -> None:
        """Put the tab in run mode and start the worker (*batch*: the run is
        the user's batch CSV — its result is listed link by link)."""
        self._last_run_batch = batch
        # Switch to running state.
        self.btn_run.setEnabled(False)
        self.btn_stop.setEnabled(True)
        self.btn_stop.setVisible(True)
        self.btn_view_plots.setVisible(False)
        self.progress_bar.setVisible(True)
        self.progress_bar.setValue(0)
        self.result_area.clear()

        # Store output name for later use by the plot viewer.
        self._last_output_name = params.output_name
        self._last_output_dir = None  # reset until success

        self._worker = worker = _P2PWorker(
            params, dem_layer, output_dir, batch_file, self,
            terrain_dir=terrain_dir,
        )
        worker.progress.connect(self.progress_bar.setValue)
        worker.status.connect(self._on_status)
        worker.finished_ok.connect(self._on_finished_ok)
        worker.finished_err.connect(self._on_finished_err)
        # However the run ends (a stopped one emits neither signal above),
        # the UI comes back only once the thread has really ended.
        worker.finished.connect(lambda: self._on_worker_finished(worker))
        worker.start()

    def _on_stop(self) -> None:
        """Stop a running analysis — without blocking the GUI thread.

        cancel() kills the engine process the worker waits on (terrain
        download, ingest or aether_core); the run UI is reset only when the
        thread has ended (``_on_worker_finished``). Resetting it here, while
        the worker was still unwinding, re-enabled Run and let a second run
        overlap the first.
        """
        if self._worker and self._worker.isRunning():
            self.btn_stop.setEnabled(False)
            self.result_area.append("Stopping...")
            self._worker.cancel()
        else:
            self._reset_run_ui()

    def _on_worker_finished(self, worker: _P2PWorker) -> None:
        """QThread.finished of *worker*: done, failed or stopped — it is over.

        A late signal of an older worker must not reset a newer run's UI.
        """
        if worker is self._worker:
            self._reset_run_ui()

    def _reset_run_ui(self) -> None:
        # Idempotent: finished_ok / finished_err reset first, then the
        # thread's finished signal resets again.
        self.btn_run.setEnabled(True)
        self.btn_stop.setVisible(False)
        self.progress_bar.setVisible(False)

    def _on_status(self, msg: str) -> None:
        self.result_area.append(msg)
        QgsMessageLog.logMessage(msg, TAG, Qgis.MessageLevel.Info)

    def _on_finished_ok(self, output_dir: str) -> None:
        self.progress_bar.setValue(100)
        self._reset_run_ui()

        self._last_output_dir = output_dir
        self._display_results(output_dir)

        # Show the View Plots button if any .gp files exist.
        has_gp = any(
            os.path.isfile(os.path.join(output_dir, name))
            for name in ("terrain_profile.gp", "height_profile.gp", "path_profile.gp")
        )
        # A batch shows it too, disabled with the reason (one link only).
        self.btn_view_plots.setVisible(has_gp)
        self._update_view_plots()

    def _display_results(self, output_dir: str) -> None:
        """Parse the result CSV and report file, show key metrics."""
        output_name = self._last_output_name or "p2p"

        # --- Show CSV results ---
        csv_path = os.path.join(output_dir, output_name + ".csv")
        try:
            with open(csv_path, "r", encoding="utf-8") as fh:
                reader = csv.DictReader(fh)
                rows = list(reader)

            if not rows:
                self.result_area.append("\nNo results found in output file.")
            elif self._last_run_batch:
                # Every link, one line each; the CSV is the result (as the
                # Processing P2P tool returns it — no layer).
                self.result_area.append(format_batch_results(rows))
                self.result_area.append(f"\nResult CSV: {csv_path}")
                # p2p_report.txt and the .gp profiles describe one link.
                return
            else:
                lines = ["", "P2P Link Analysis Results", "=" * 35]
                for row in rows:
                    for key, value in row.items():
                        lines.append(f"  {key}: {value}")
                    lines.append("")
                self.result_area.append("\n".join(lines))
        except FileNotFoundError:
            self.result_area.append(f"\nResult CSV not found: {csv_path}")
        except Exception as exc:
            self.result_area.append(f"\nError reading CSV results: {exc}")

        # --- Show report file if present ---
        report_path = os.path.join(output_dir, "p2p_report.txt")
        if os.path.isfile(report_path):
            try:
                with open(report_path, "r", encoding="utf-8", errors="replace") as fh:
                    report_text = fh.read()
                if report_text.strip():
                    self.result_area.append("\n--- P2P Report ---")
                    self.result_area.append(report_text)
            except Exception as exc:
                self.result_area.append(f"\nError reading report: {exc}")

    def _on_finished_err(self, message: str) -> None:
        self._reset_run_ui()

        self.result_area.append(f"\nAnalysis failed: {message}")
        show_run_error(self, "Analysis Failed", message)
