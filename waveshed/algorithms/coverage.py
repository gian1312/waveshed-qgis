"""QgsProcessingAlgorithm for Site Analysis (Coverage).

Runs the full coverage pipeline from the QGIS Processing toolbox:
  terrain prep -> aether_core -> aether_export -> load result.

Parameters mirror the GUI dialog but are exposed as Processing parameters
for scripting, batch execution, and model-builder integration.
"""

from __future__ import annotations

import os
import re
import subprocess
from typing import Any, Dict

from qgis.core import (
    QgsProcessingAlgorithm,
    QgsProcessingContext,
    QgsProcessingException,
    QgsProcessingFeedback,
    QgsProcessingParameterEnum,
    QgsProcessingParameterFolderDestination,
    QgsProcessingParameterNumber,
    QgsProcessingParameterRasterLayer,
)

from ..core import terrain_adapter
from ..core.binary_manager import find_binary
from ..core.job_builder import (
    EARTH_RADIUS_OPTIONS,
    MIN_ANTENNA_AGL_M,
    VALID_RESOLUTIONS,
    CoverageParams,
    build_coverage_job,
    earth_radius_from_option,
    write_job_file,
)
from ..core.result_loader import (
    GROUP_COVERAGE,
    add_layer_to_project,
    dbm_range,
    load_coverage_result,
)
from ..core.terrain_adapter import prepare_terrain
from ..core import api_key
from ..core import binary_manager as bm
from ..core import private_dirs

#: The engine launch flags (no console window on Windows), one definition.
_SUBPROCESS_FLAGS = terrain_adapter._SUBPROCESS_FLAGS


class CoverageAlgorithm(QgsProcessingAlgorithm):
    """Site Analysis (Coverage) — Processing toolbox algorithm."""

    # Parameter keys
    INPUT_DEM = "INPUT_DEM"
    TX_LAT = "TX_LAT"
    TX_LON = "TX_LON"
    TX_HEIGHT = "TX_HEIGHT"
    FREQ_MHZ = "FREQ_MHZ"
    ERP_WATTS = "ERP_WATTS"
    MODEL = "MODEL"
    EARTH_RADIUS = "EARTH_RADIUS"
    RESOLUTION = "RESOLUTION"
    MAX_RANGE = "MAX_RANGE"
    BACKEND = "BACKEND"
    OUTPUT_DIR = "OUTPUT_DIR"

    # Enum value lists (order matters — index is the value)
    # SIMPLE_LOSS was removed in 0.2.0; anything that stored an index against
    # the old four-entry list points one slot too high and must be re-picked.
    _MODELS = ["LOS", "ITM", "MIN_ALT"]
    _RESOLUTIONS = [str(r) for r in VALID_RESOLUTIONS]
    _BACKENDS = ["AUTO", "GPU", "CPU"]

    # -- Metadata ----------------------------------------------------------

    def name(self) -> str:
        return "coverage"

    def displayName(self) -> str:
        return "Site Analysis (Coverage)"

    def group(self) -> str:
        return "Analysis"

    def groupId(self) -> str:
        return "analysis"

    def shortHelpString(self) -> str:
        return (
            "Run an AETHER coverage (site analysis) computation.\n\n"
            "Prepares terrain from the selected DEM, runs the propagation "
            "model, and exports the result as a Cloud-Optimized GeoTIFF.\n\n"
            "Earth radius: Default = the real earth (k = 1) for LOS and MIN_ALT and the "
            "4/3 earth for ITM. Real needs aether_core 0.5.2 or newer; an older "
            "engine runs the 4/3 earth, with a warning."
        )

    def createInstance(self) -> "CoverageAlgorithm":
        return CoverageAlgorithm()

    # -- Parameters --------------------------------------------------------

    def initAlgorithm(self, config: Dict[str, Any] = None) -> None:
        self.addParameter(
            QgsProcessingParameterRasterLayer(
                self.INPUT_DEM,
                "DEM Layer",
            )
        )

        self.addParameter(
            QgsProcessingParameterNumber(
                self.TX_LAT,
                "TX Latitude",
                type=QgsProcessingParameterNumber.Type.Double,
                minValue=-90.0,
                maxValue=90.0,
                defaultValue=0.0,
            )
        )

        self.addParameter(
            QgsProcessingParameterNumber(
                self.TX_LON,
                "TX Longitude",
                type=QgsProcessingParameterNumber.Type.Double,
                minValue=-180.0,
                maxValue=180.0,
                defaultValue=0.0,
            )
        )

        # minValue is the AGL floor (job_builder.MIN_ANTENNA_AGL_M). Safe as a
        # parameter bound only because this algorithm exposes no height mode and
        # so is always AGL — if an AMSL option is ever added here, minValue must
        # be dropped (an AMSL height is legitimately negative) and the check
        # moved into processAlgorithm, conditional on the selected mode.
        self.addParameter(
            QgsProcessingParameterNumber(
                self.TX_HEIGHT,
                "TX Height (m AGL)",
                type=QgsProcessingParameterNumber.Type.Double,
                minValue=MIN_ANTENNA_AGL_M,
                maxValue=10000.0,
                defaultValue=30.0,
            )
        )

        self.addParameter(
            QgsProcessingParameterNumber(
                self.FREQ_MHZ,
                "Frequency (MHz) (Propagation models only — LOS and MIN_ALT ignore it)",
                type=QgsProcessingParameterNumber.Type.Double,
                minValue=1.0,
                maxValue=3000.0,
                defaultValue=433.0,
            )
        )

        self.addParameter(
            QgsProcessingParameterNumber(
                self.ERP_WATTS,
                "ERP (Watts) (Propagation models only — LOS and MIN_ALT ignore it)",
                type=QgsProcessingParameterNumber.Type.Double,
                minValue=0.001,
                maxValue=1000000.0,
                defaultValue=10.0,
            )
        )

        self.addParameter(
            QgsProcessingParameterEnum(
                self.MODEL,
                "Propagation Model",
                options=self._MODELS,
                defaultValue=0,  # LOS
            )
        )

        self.addParameter(
            QgsProcessingParameterEnum(
                self.EARTH_RADIUS,
                "Earth radius",
                options=EARTH_RADIUS_OPTIONS,
                defaultValue=0,  # LOS: Real (k = 1), Propagation: 4/3
                optional=True,
            )
        )

        self.addParameter(
            QgsProcessingParameterEnum(
                self.RESOLUTION,
                "Resolution (m)",
                options=self._RESOLUTIONS,
                defaultValue=2,  # "10"
            )
        )

        self.addParameter(
            QgsProcessingParameterNumber(
                self.MAX_RANGE,
                "Max Range (km)",
                type=QgsProcessingParameterNumber.Type.Integer,
                minValue=1,
                maxValue=500,
                defaultValue=50,
            )
        )

        self.addParameter(
            QgsProcessingParameterEnum(
                self.BACKEND,
                "Compute Backend",
                options=self._BACKENDS,
                defaultValue=0,  # AUTO
            )
        )

        self.addParameter(
            QgsProcessingParameterFolderDestination(
                self.OUTPUT_DIR,
                "Output Directory",
            )
        )

    # -- Execution ---------------------------------------------------------

    def processAlgorithm(
        self,
        parameters: Dict[str, Any],
        context: QgsProcessingContext,
        feedback: QgsProcessingFeedback,
    ) -> Dict[str, Any]:
        # ---- Engine + API key first: nothing below can run without them,
        # and the key used to be checked only after the terrain download.
        not_ready = bm.setup_warning()
        if not_ready:
            raise QgsProcessingException(not_ready)

        # ---- Read parameters ----
        dem_layer = self.parameterAsRasterLayer(parameters, self.INPUT_DEM, context)
        tx_lat = self.parameterAsDouble(parameters, self.TX_LAT, context)
        tx_lon = self.parameterAsDouble(parameters, self.TX_LON, context)
        tx_height = self.parameterAsDouble(parameters, self.TX_HEIGHT, context)
        freq_mhz = self.parameterAsDouble(parameters, self.FREQ_MHZ, context)
        erp_watts = self.parameterAsDouble(parameters, self.ERP_WATTS, context)
        model_idx = self.parameterAsEnum(parameters, self.MODEL, context)
        earth_idx = self.parameterAsEnum(parameters, self.EARTH_RADIUS, context)
        resolution_idx = self.parameterAsEnum(parameters, self.RESOLUTION, context)
        max_range = self.parameterAsInt(parameters, self.MAX_RANGE, context)
        backend_idx = self.parameterAsEnum(parameters, self.BACKEND, context)
        # Absolute against QGIS's current directory: the engine runs in its
        # own (private_dirs.engine_cwd), where a relative folder means
        # something else.
        output_dir = private_dirs.abs_path(
            self.parameterAsString(parameters, self.OUTPUT_DIR, context))

        model = self._MODELS[model_idx]
        resolution_m = int(self._RESOLUTIONS[resolution_idx])
        backend = self._BACKENDS[backend_idx]

        # ---- 1. Prepare terrain ----
        feedback.setProgressText("Preparing terrain tiles...")
        feedback.setProgress(5)

        try:
            bm.check_engine_for_job(resolution_m)
        except bm.EngineTooOldError as exc:
            raise QgsProcessingException(str(exc)) from exc

        # Earth radius: the option, else the model's default (LOS: Real,
        # Propagation: 4/3); Real only on an engine that applies it.
        earth_radius, earth_warning = bm.earth_radius_for_engine(
            earth_radius_from_option(earth_idx, model), bm.read_engine_version())
        if earth_warning:
            feedback.pushWarning(earth_warning)

        try:
            abt_dir = prepare_terrain(
                dem_layer=dem_layer,
                tx_lat=tx_lat,
                tx_lon=tx_lon,
                max_range_km=max_range,
                resolution_m=resolution_m,
                binary_manager=bm,
                feedback=feedback,
                # Terrain occupies the 5-15 % stretch of this algorithm's bar.
                progress_span=(5.0, 15.0),
                # Cancel reaches the terrain step too (per tile / output line).
                should_cancel=feedback.isCanceled,
            )
        except terrain_adapter.ConverterCancelled:
            return {}
        except Exception as exc:
            raise QgsProcessingException(
                f"Terrain preparation failed: {exc}"
            ) from exc

        if feedback.isCanceled():
            return {}

        # ---- 3. Build job config ----
        feedback.setProgressText("Building job configuration...")
        feedback.setProgress(15)

        output_name = "coverage"
        os.makedirs(output_dir, exist_ok=True)

        params = CoverageParams(
            tx_lat=tx_lat,
            tx_lon=tx_lon,
            tx_height=tx_height,
            freq_mhz=freq_mhz,
            erp_watts=erp_watts,
            model=model,
            resolution_m=resolution_m,
            max_range_km=max_range,
            backend=backend,
            output_name=output_name,
            earth_radius=earth_radius,
        )

        job_config = build_coverage_job(params, abt_dir, output_dir)
        job_file = write_job_file(job_config, output_dir, output_name)

        if feedback.isCanceled():
            return {}

        # ---- 4. Run aether_core ----
        feedback.setProgressText("Running aether_core...")
        feedback.setProgress(20)

        try:
            core_exe = find_binary("aether_core")
        except RuntimeError as exc:
            raise QgsProcessingException(str(exc)) from exc

        # aether_core is licensed — validate the API key and inject it as
        # AETHER_LICENSE. (aether_converter / aether_export are unlicensed.)
        core_env = os.environ.copy()
        try:
            api_key.apply_license_env(core_env)
        except api_key.ApiKeyError as exc:
            raise QgsProcessingException(str(exc)) from exc

        # aether_core writes all its diagnostics ([Core] tile-grid / bounds,
        # [P:NN] progress) to stdout — surface every line in the Processing
        # log and keep a tail for the error message. Streams through the one
        # shared subprocess runner (terrain_adapter.run_converter_streaming).
        output_lines: list[str] = []

        def on_line(line: str) -> None:
            if feedback.isCanceled():
                raise terrain_adapter.ConverterCancelled()
            output_lines.append(line)
            feedback.pushInfo(line)
            m = re.search(r"Wedge\s+(\d+)/(\d+)", line)
            if m:
                current, total = int(m.group(1)), int(m.group(2))
                if total > 0:
                    # Map wedge progress into 20-80% range
                    pct = 20 + int(current * 60 / total)
                    feedback.setProgress(pct)

        try:
            rc = terrain_adapter.run_converter_streaming(
                core_exe, ["--config", job_file], on_line, env=core_env)
        except terrain_adapter.ConverterCancelled:
            return {}

        if rc != 0:
            tail = "\n".join(output_lines[-20:])
            raise QgsProcessingException(bm.engine_failure_message(
                "aether_core", rc, tail, hint=bm.engine_error_hint(tail, rc)))

        if feedback.isCanceled():
            return {}

        # ---- 5. Run aether_export ----
        feedback.setProgressText("Exporting to GeoTIFF...")
        feedback.setProgress(85)

        try:
            export_exe = find_binary("aether_export")
        except RuntimeError as exc:
            raise QgsProcessingException(str(exc)) from exc

        # Locate the .bit/.tiles output and .json sidecar
        bit_file = os.path.join(output_dir, output_name + ".bit")
        tiles_file = os.path.join(output_dir, output_name + ".tiles")
        input_file = bit_file if os.path.isfile(bit_file) else tiles_file

        json_sidecar = os.path.join(output_dir, output_name + ".json")
        tif_path = os.path.join(output_dir, output_name + ".tif")

        if bm.engine_exported_tif(output_lines, tif_path, input_file):
            # aether_core exported it already — once is enough.
            feedback.pushInfo(f"GeoTIFF already written by aether_core: {tif_path}")
            result = None
        else:
            result = subprocess.run(  # nosec B603 — aether_export from binary_manager, args are our own
                # Absolute paths: aether_export runs in engine_cwd().
                [export_exe, "-i", os.path.abspath(input_file),
                 "-j", os.path.abspath(json_sidecar),
                 "-o", os.path.abspath(tif_path)],
                capture_output=True,
                text=True,
                cwd=private_dirs.engine_cwd(),
                env=private_dirs.engine_env(),
                creationflags=_SUBPROCESS_FLAGS,
            )

        if result is not None and result.returncode != 0:
            raise QgsProcessingException(bm.with_details(
                "The analysis finished, but its result could not be written "
                "as a GeoTIFF. Check that the output folder is writable and "
                "has free space, then run again.",
                f"aether_export failed (exit {result.returncode}):\n"
                f"{(result.stderr or '').strip()}"))

        # ---- 6. Load result ----
        feedback.setProgressText("Loading result...")
        feedback.setProgress(95)

        try:
            # The dBm ramp spans the raster's exact range — a full read of
            # the band, done here (memoised) rather than inside the styling.
            value_range = (dbm_range(tif_path)
                           if model in ("SIMPLE_LOSS", "ITM") else None)
            layer = load_coverage_result(tif_path, model,
                                         value_range=value_range)
            add_layer_to_project(layer, GROUP_COVERAGE)
        except Exception as exc:
            # Non-fatal — the output file still exists
            feedback.reportError(f"Could not add result to map: {exc}")

        feedback.setProgress(100)

        return {self.OUTPUT_DIR: output_dir}
