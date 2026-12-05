"""Save sites… / Load sites… dialogs of the 360° tab.

The logic (aliases, units, validation, schema, reading) is in
``core/site_io``; these dialogs only collect the user's choices, show the
preview and remember the field mapping per source (QgsSettings
``waveshed/site_io/mapping/<md5 of provider|source>``).
"""

from __future__ import annotations

import contextlib
import os
from typing import Dict, List, Optional, Sequence, Tuple

from qgis.PyQt.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QRadioButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)
from qgis.core import (
    Qgis,
    QgsMapLayerProxyModel,
    QgsProject,
    QgsSettings,
    QgsVectorLayer,
)

from ..core import site_io
from . import layer_picker, plain_text

#: QgsSettings keys.
LAST_DIR_KEY = "waveshed/site_io/last_dir"
ADD_TO_PROJECT_KEY = "waveshed/site_io/add_to_project"
SAVE_FORMAT_KEY = "waveshed/site_io/save_format"

PREVIEW_ROWS = 10

_FORMATS = (("gpkg", "GeoPackage (*.gpkg)"), ("csv", "CSV, comma, UTF-8 (*.csv)"))

_DEFAULT_TEXT = {
    "name": "none",
    "use": "checked",
    "height": "30 m",
    "height_ref": "AGL",
    "asset": "none",
    "az_rotation": "0°",
    "az_start": "0°",
    "az_end": "360°",
    "range": "50 km",
}

_LOAD_FILE_FILTER = (
    "Vector files (*.gpkg *.shp *.geojson *.json *.kml *.kmz *.gml *.fgb "
    "*.csv *.txt *.tsv *.sqlite);;CSV / text (*.csv *.txt *.tsv);;"
    "All files (*)")


def _settings_value(key: str, default):
    with contextlib.suppress(Exception):  # unreadable settings: default
        return QgsSettings().value(key, default)
    return default


def _settings_set(key: str, value) -> None:
    with contextlib.suppress(Exception):  # settings are a convenience
        QgsSettings().setValue(key, value)


def _as_bool(v) -> bool:
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "yes")
    return bool(v)


def _vector_filters(combo) -> None:
    """Restrict a QgsMapLayerComboBox to vector layers (QGIS 3.28 → 4)."""
    try:
        combo.setFilters(Qgis.LayerFilters(Qgis.LayerFilter.VectorLayer))
        return
    except (AttributeError, TypeError):
        pass
    try:
        combo.setFilters(Qgis.LayerFilter.VectorLayer)
        return
    except (AttributeError, TypeError):
        pass
    combo.setFilters(QgsMapLayerProxyModel.Filter.VectorLayer)


# ---------------------------------------------------------------------------
# Save
# ---------------------------------------------------------------------------

class SaveSitesDialog(QDialog):
    """File, format (GeoPackage / CSV) and "add to the project"."""

    def __init__(self, parent=None, located: int = 0, unlocated: int = 0) -> None:
        super().__init__(parent)
        self.setWindowTitle("Save sites")
        lay = QVBoxLayout(self)
        note = f"{located} site{'s' if located != 1 else ''} with a location will be saved"
        if unlocated:
            note += (f"; {unlocated} row{'s' if unlocated != 1 else ''} without "
                     "a location will not")
        lay.addWidget(QLabel(note + "."))
        form = QFormLayout()
        self.combo_format = QComboBox()
        for key, label in _FORMATS:
            self.combo_format.addItem(label, key)
        fmt = str(_settings_value(SAVE_FORMAT_KEY, "gpkg"))
        idx = self.combo_format.findData(fmt)
        self.combo_format.setCurrentIndex(max(idx, 0))
        form.addRow("Format:", self.combo_format)
        row = QHBoxLayout()
        self.line_path = QLineEdit()
        start = str(_settings_value(LAST_DIR_KEY, "") or os.path.expanduser("~"))
        self.line_path.setText(os.path.join(start, "waveshed_sites." + self.fmt()))
        row.addWidget(self.line_path, 1)
        self.btn_browse = QPushButton("Browse…")
        row.addWidget(self.btn_browse)
        form.addRow("File:", row)
        lay.addLayout(form)
        self.chk_add = QCheckBox("Add the saved layer to the project")
        self.chk_add.setChecked(_as_bool(_settings_value(ADD_TO_PROJECT_KEY, True)))
        lay.addWidget(self.chk_add)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save
            | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self._on_accept)
        buttons.rejected.connect(self.reject)
        lay.addWidget(buttons)
        self.btn_browse.clicked.connect(self._on_browse)
        self.combo_format.currentIndexChanged.connect(self._on_format)

    def fmt(self) -> str:
        return str(self.combo_format.currentData() or "gpkg")

    def path(self) -> str:
        return self.line_path.text().strip()

    def add_to_project(self) -> bool:
        return self.chk_add.isChecked()

    def _on_format(self, *_args) -> None:
        p = self.path()
        if p:
            self.line_path.setText(os.path.splitext(p)[0] + "." + self.fmt())

    def _on_browse(self) -> None:
        filters = ";;".join(label for _k, label in _FORMATS)
        current = dict(_FORMATS)[self.fmt()]
        path, chosen = QFileDialog.getSaveFileName(
            self, "Save sites", self.path(), filters, current)
        if not path:
            return
        for key, label in _FORMATS:
            if chosen == label:
                self.combo_format.setCurrentIndex(self.combo_format.findData(key))
        if os.path.splitext(path)[1].lower() != "." + self.fmt():
            path = os.path.splitext(path)[0] + "." + self.fmt()
        self.line_path.setText(path)

    def _on_accept(self) -> None:
        path = self.path()
        if not path:
            QMessageBox.warning(self, "Save sites", "Choose a file to save to.")
            return
        if os.path.splitext(path)[1].lower() != "." + self.fmt():
            path = path + "." + self.fmt()
            self.line_path.setText(path)
        folder = os.path.dirname(os.path.abspath(path))
        if not os.path.isdir(folder):
            QMessageBox.warning(self, "Save sites", f"The folder {folder} does not exist.")
            return
        if os.path.exists(path) and QMessageBox.question(
            self, "Save sites", f"{os.path.basename(path)} exists. Replace it?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return
        _settings_set(LAST_DIR_KEY, folder)
        _settings_set(SAVE_FORMAT_KEY, self.fmt())
        _settings_set(ADD_TO_PROJECT_KEY, self.add_to_project())
        self.accept()


def add_saved_layer(path: str) -> Optional[str]:
    """Add a saved sites file to the project; None, or why it failed."""
    base = os.path.splitext(os.path.basename(path))[0]
    if path.lower().endswith(".gpkg"):
        layer = QgsVectorLayer(f"{path}|layername={site_io.GPKG_LAYER_NAME}", base, "ogr")
    else:
        layer, err, _info = site_io.open_source_layer(path)
        if layer is None:
            return err
        layer.setName(base)
    if not layer.isValid():
        return f"QGIS could not open {path}."
    QgsProject.instance().addMapLayer(layer)
    return None


# ---------------------------------------------------------------------------
# Load
# ---------------------------------------------------------------------------

def _encode(kind: str, value: str = "") -> str:
    return f"{kind}:{value}"


def _decode(data) -> Tuple[str, str]:
    text = str(data or "default:")
    kind, _sep, value = text.partition(":")
    return kind, value


class LoadSitesDialog(QDialog):
    """Source (project layer / file), field mapping, units, geometry
    options, Replace / Append and a preview of the first rows.

    After ``exec()`` returns Accepted, :attr:`load_result` is the full
    :class:`site_io.LoadResult` and :meth:`replace` tells the mode."""

    def __init__(self, iface, known_assets: Sequence[str], parent=None) -> None:
        super().__init__(parent)
        self.iface = iface
        self.known_assets = list(known_assets)
        self.load_result: Optional[site_io.LoadResult] = None
        self._file_layer = None
        self._file_info = None
        self._file_error: Optional[str] = None
        self._layer = None
        self._loading_mapping = False
        self.setWindowTitle("Load sites")
        self.resize(900, 640)
        self._build()
        self._connect()
        self._on_source_changed()

    # -- UI ---------------------------------------------------------------

    def _build(self) -> None:
        lay = QVBoxLayout(self)

        src = QGroupBox("Source")
        sl = QVBoxLayout(src)
        self.radio_layer = QRadioButton("Project layer")
        self.radio_file = QRadioButton("File")
        self._src_group = QButtonGroup(self)
        self._src_group.addButton(self.radio_layer)
        self._src_group.addButton(self.radio_file)
        row = QHBoxLayout()
        row.addWidget(self.radio_layer)
        self.combo_layer = layer_picker.LayerPickerMapCombo()
        _vector_filters(self.combo_layer)
        self.combo_layer.setAllowEmptyLayer(True)
        self.combo_layer.setShowCrs(True)
        row.addWidget(self.combo_layer, 1)
        self.btn_selected_layer = layer_picker.make_selected_button()
        row.addWidget(self.btn_selected_layer)
        self.chk_selected = QCheckBox("Selected features only")
        row.addWidget(self.chk_selected)
        sl.addLayout(row)
        row = QHBoxLayout()
        row.addWidget(self.radio_file)
        self.line_file = QLineEdit()
        self.line_file.setPlaceholderText(
            "GeoPackage, Shapefile, GeoJSON, KML, … or CSV / TXT with lat/lon "
            "(or x/y) columns")
        row.addWidget(self.line_file, 1)
        self.btn_browse = QPushButton("Browse…")
        row.addWidget(self.btn_browse)
        sl.addLayout(row)
        self.crs_row = QWidget()
        cr = QHBoxLayout(self.crs_row)
        cr.setContentsMargins(0, 0, 0, 0)
        cr.addWidget(QLabel("CRS of the X/Y columns:"))
        from qgis.gui import QgsProjectionSelectionWidget  # real QGIS only
        from qgis.core import QgsCoordinateReferenceSystem
        self.crs_widget = QgsProjectionSelectionWidget()
        self.crs_widget.setCrs(QgsCoordinateReferenceSystem("EPSG:4326"))
        cr.addWidget(self.crs_widget, 1)
        sl.addWidget(self.crs_row)
        self.crs_row.setVisible(False)
        self.chk_centroid = QCheckBox("Use centroid of lines / polygons")
        self.chk_centroid.setToolTip(
            "Lines and polygons are refused unless ticked; then each feature "
            "becomes one site at its centroid.")
        sl.addWidget(self.chk_centroid)
        # Shows CSV header names, layer CRS text and read errors — file
        # content, so plain text (an <img src=//host/share/…> header would
        # otherwise be fetched as soon as the file is chosen).
        self.lbl_source = plain_text.plain_label("")
        self.lbl_source.setWordWrap(True)
        sl.addWidget(self.lbl_source)
        lay.addWidget(src)

        mp = QGroupBox("Fields (auto-matched by name; each: source field, "
                       "fixed value or default)")
        form = QFormLayout(mp)
        self.combos: Dict[str, QComboBox] = {}
        self.fixed: Dict[str, QLineEdit] = {}
        self.combo_height_unit = QComboBox()
        self.combo_height_unit.addItem("m", "m")
        self.combo_height_unit.addItem("ft", "ft")
        self.combo_range_unit = QComboBox()
        for u in ("km", "m", "mi"):
            self.combo_range_unit.addItem(u, u)
        for target in site_io.TARGETS:
            w = QWidget()
            h = QHBoxLayout(w)
            h.setContentsMargins(0, 0, 0, 0)
            combo = QComboBox()
            combo.setMinimumWidth(220)
            fixed = QLineEdit()
            fixed.setPlaceholderText("fixed value")
            fixed.setEnabled(False)
            h.addWidget(combo, 2)
            h.addWidget(fixed, 1)
            if target == "height":
                h.addWidget(QLabel("unit"))
                h.addWidget(self.combo_height_unit)
            elif target == "range":
                h.addWidget(QLabel("unit"))
                h.addWidget(self.combo_range_unit)
            self.combos[target] = combo
            self.fixed[target] = fixed
            form.addRow(site_io.TARGET_LABELS[target] + ":", w)
        lay.addWidget(mp)

        mode = QHBoxLayout()
        self.radio_replace = QRadioButton("Replace the sites in the table")
        self.radio_append = QRadioButton("Append to the table")
        self.radio_replace.setChecked(True)
        self._mode_group = QButtonGroup(self)
        self._mode_group.addButton(self.radio_replace)
        self._mode_group.addButton(self.radio_append)
        mode.addWidget(self.radio_replace)
        mode.addWidget(self.radio_append)
        mode.addStretch()
        lay.addLayout(mode)

        lay.addWidget(QLabel(f"Preview (first {PREVIEW_ROWS} features, as they "
                             "will be loaded):"))
        self.preview = QTableWidget()
        cols = ["Feature", "Lat", "Lon", "Name", "Use", "Height (m)", "Ref",
                "Asset", "AZ rot.", "AZ start", "AZ end", "Range (km)", "Status"]
        self.preview.setColumnCount(len(cols))
        self.preview.setHorizontalHeaderLabels(cols)
        self.preview.verticalHeader().setVisible(False)
        self.preview.horizontalHeader().setSectionResizeMode(
            QHeaderView.ResizeMode.ResizeToContents)
        self.preview.horizontalHeader().setStretchLastSection(True)
        lay.addWidget(self.preview, 1)

        self.buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel)
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setText("Load")
        lay.addWidget(self.buttons)

        has_layers = bool(layer_picker.map_combo_layers(self.combo_layer))
        (self.radio_layer if has_layers else self.radio_file).setChecked(True)

    def _connect(self) -> None:
        self.radio_layer.toggled.connect(self._on_source_changed)
        self.combo_layer.layerChanged.connect(self._on_source_changed)
        self.btn_selected_layer.clicked.connect(self._on_use_selected)
        self.chk_selected.toggled.connect(self._refresh_preview)
        self.line_file.editingFinished.connect(self._on_file_changed)
        self.btn_browse.clicked.connect(self._on_browse)
        self.crs_widget.crsChanged.connect(self._on_file_changed)
        self.chk_centroid.toggled.connect(self._refresh_preview)
        self.combo_height_unit.currentIndexChanged.connect(self._refresh_preview)
        self.combo_range_unit.currentIndexChanged.connect(self._refresh_preview)
        for target in site_io.TARGETS:
            self.combos[target].currentIndexChanged.connect(
                lambda _i, t=target: self._on_combo(t))
            self.fixed[target].editingFinished.connect(self._refresh_preview)
        self.buttons.accepted.connect(self._on_accept)
        self.buttons.rejected.connect(self.reject)

    # -- Source -----------------------------------------------------------

    def _on_use_selected(self) -> None:
        msg = layer_picker.use_selected_map_layer(self.iface, self.combo_layer)
        if msg:
            if "cannot be added here" in msg:
                msg = "The layer selected in the Layers panel is not a vector layer."
            layer_picker.notify(self.iface, self.btn_selected_layer, msg)
            return
        self.radio_layer.setChecked(True)

    def _on_browse(self) -> None:
        start = self.line_file.text().strip() or str(_settings_value(LAST_DIR_KEY, ""))
        path, _f = QFileDialog.getOpenFileName(self, "Load sites", start,
                                               _LOAD_FILE_FILTER)
        if path:
            self.line_file.setText(path)
            _settings_set(LAST_DIR_KEY, os.path.dirname(path))
            self.radio_file.setChecked(True)
            self._on_file_changed()

    def _on_file_changed(self, *_args) -> None:
        path = self.line_file.text().strip()
        self._file_layer = None
        self._file_info = None
        self._file_error = None
        if path:
            crs = self.crs_widget.crs()
            authid = crs.authid() if crs.isValid() and crs.authid() else "EPSG:4326"
            layer, err, info = site_io.open_source_layer(path, xy_crs=authid)
            self._file_layer, self._file_error, self._file_info = layer, err, info
        if self.radio_file.isChecked():
            self._on_source_changed()

    def current_layer(self):
        if self.radio_layer.isChecked():
            return self.combo_layer.currentLayer()
        return self._file_layer

    def _on_source_changed(self, *_args) -> None:
        on_layer = self.radio_layer.isChecked()
        self.combo_layer.setEnabled(on_layer)
        self.chk_selected.setEnabled(on_layer)
        self.line_file.setEnabled(not on_layer)
        self.btn_browse.setEnabled(not on_layer)
        info = self._file_info
        self.crs_row.setVisible(bool(not on_layer and info is not None
                                     and info.kind == "xy"))
        layer = self.current_layer()
        if layer is not self._layer:
            self._layer = layer
            self._fill_combos(layer)
        self._refresh_preview()

    def _field_names(self, layer) -> List[str]:
        if layer is None:
            return []
        names = [f.name() for f in layer.fields()]
        info = self._file_info if layer is self._file_layer else None
        if info is not None:
            names = [n for n in names if n not in (info.x_field, info.y_field)]
        return [n for n in names if n != site_io.SCHEMA_FIELD]

    def _fill_combos(self, layer) -> None:
        names = self._field_names(layer)
        has_z = False
        with contextlib.suppress(Exception):  # no layer / no geometry
            has_z = layer is not None and site_io.layer_has_z(layer)
        mapping = self._stored_mapping(layer, names, has_z) or site_io.auto_mapping(names)
        self._loading_mapping = True
        try:
            for target in site_io.TARGETS:
                combo = self.combos[target]
                combo.blockSignals(True)
                combo.clear()
                combo.addItem(f"Default ({_DEFAULT_TEXT[target]})",
                              _encode(site_io.KIND_DEFAULT))
                combo.addItem("Fixed value →", _encode(site_io.KIND_FIXED))
                if target == "height" and has_z:
                    combo.addItem("Height from geometry Z", _encode(site_io.KIND_Z))
                for n in names:
                    combo.addItem(f"Field: {n}", _encode(site_io.KIND_FIELD, n))
                kind, value = mapping.source(target)
                idx = combo.findData(_encode(kind, value if kind == site_io.KIND_FIELD else ""))
                combo.setCurrentIndex(max(idx, 0))
                self.fixed[target].setText(value if kind == site_io.KIND_FIXED else "")
                self.fixed[target].setEnabled(kind == site_io.KIND_FIXED)
                combo.blockSignals(False)
            self.combo_height_unit.setCurrentIndex(
                max(self.combo_height_unit.findData(mapping.height_unit), 0))
            self.combo_range_unit.setCurrentIndex(
                max(self.combo_range_unit.findData(mapping.range_unit), 0))
        finally:
            self._loading_mapping = False

    def _stored_mapping(self, layer, names, has_z) -> Optional[site_io.SiteMapping]:
        if layer is None:
            return None
        key = site_io.mapping_settings_key(*site_io.source_signature(layer))
        text = _settings_value(key, "")
        if not text:
            return None
        stored = site_io.SiteMapping.from_json(str(text))
        return stored.restricted_to(names, has_z) if stored else None

    def mapping(self) -> site_io.SiteMapping:
        targets = {}
        for target in site_io.TARGETS:
            kind, value = _decode(self.combos[target].currentData())
            if kind == site_io.KIND_FIXED:
                value = self.fixed[target].text()
            targets[target] = (kind, value)
        return site_io.SiteMapping(
            targets,
            str(self.combo_height_unit.currentData() or "m"),
            str(self.combo_range_unit.currentData() or "km"))

    def _on_combo(self, target: str) -> None:
        kind, _v = _decode(self.combos[target].currentData())
        self.fixed[target].setEnabled(kind == site_io.KIND_FIXED)
        if not self._loading_mapping:
            self._refresh_preview()

    # -- Preview / accept ---------------------------------------------------

    def _read(self, limit: Optional[int]) -> site_io.LoadResult:
        layer = self.current_layer()
        if layer is None:
            res = site_io.LoadResult()
            if self.radio_file.isChecked() and getattr(self, "_file_error", None):
                res.error = self._file_error
            else:
                res.error = ("Choose a project layer or a file." if
                             self.radio_layer.isChecked() or not self.line_file.text().strip()
                             else "The file could not be opened.")
            return res
        selected = self.radio_layer.isChecked() and self.chk_selected.isChecked()
        return site_io.read_layer_sites(
            layer, self.mapping(),
            transform_context=QgsProject.instance().transformContext(),
            selected_only=selected,
            use_centroid=self.chk_centroid.isChecked(),
            known_assets=self.known_assets,
            limit=limit)

    def _refresh_preview(self, *_args) -> None:
        if self._loading_mapping:
            return
        res = self._read(PREVIEW_ROWS)
        layer = self.current_layer()
        info = ""
        if layer is not None:
            with contextlib.suppress(Exception):  # informative only
                info = (f"{layer.featureCount()} feature(s), "
                        f"{site_io.geometry_kind(layer)}"
                        f"{' with Z' if site_io.layer_has_z(layer) else ''}, "
                        f"CRS {layer.crs().authid() or layer.crs().description()}")
                if self.radio_layer.isChecked() and self.chk_selected.isChecked():
                    info += f", {layer.selectedFeatureCount()} selected"
        if res.error:
            info = (info + "\n" if info else "") + res.error
        if self._file_info is not None and self.radio_file.isChecked() \
                and self._file_info.kind == "xy":
            info += ("\nCoordinates come from the X/Y columns "
                     f"'{self._file_info.x_field}' / '{self._file_info.y_field}' "
                     "in the CRS chosen above.")
        self.lbl_source.setText(info)
        rows = res.preview
        self.preview.setRowCount(len(rows))
        for r, (label, rec, status) in enumerate(rows):
            cells = [label]
            if rec is None:
                cells += [""] * 11
            else:
                cells += [f"{rec.lat:.6f}", f"{rec.lon:.6f}", rec.name,
                          "yes" if rec.use else "no", f"{rec.height:g}",
                          rec.height_ref, rec.asset, f"{rec.az_rotation:g}",
                          f"{rec.az_start:g}", f"{rec.az_end:g}", f"{rec.range_km}"]
            cells.append(status)
            for c, text in enumerate(cells):
                self.preview.setItem(r, c, QTableWidgetItem(text))
        ok = self.buttons.button(QDialogButtonBox.StandardButton.Ok)
        ok.setEnabled(res.error is None)

    def replace(self) -> bool:
        return self.radio_replace.isChecked()

    def _on_accept(self) -> None:
        res = self._read(None)
        if res.error:
            plain_text.warning(self, "Load sites", res.error)
            return
        if not res.records:
            plain_text.warning(self, "Load sites",
                               "No site can be loaded.\n\n" + site_io.format_report(res))
            return
        n = len(res.records)
        if n > site_io.LARGE_LOAD and QMessageBox.question(
            self, "Load sites",
            f"{n} sites will be loaded. Each site is one run job per receiver "
            "altitude — a run over all of them can take a long time.\n\n"
            "Load them?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return
        layer = self.current_layer()
        with contextlib.suppress(Exception):  # remembering is a convenience
            key = site_io.mapping_settings_key(*site_io.source_signature(layer))
            _settings_set(key, self.mapping().to_json())
        self.load_result = res
        self.accept()


def show_load_report(parent, result: site_io.LoadResult) -> None:
    """The end-of-load report: "N loaded, M skipped" + reasons."""
    text = site_io.format_report(result)
    if result.skipped or result.warnings:
        plain_text.warning(parent, "Sites loaded", text)
    else:
        plain_text.information(parent, "Sites loaded", text)


__all__ = ["SaveSitesDialog", "LoadSitesDialog", "add_saved_layer",
           "show_load_report"]
