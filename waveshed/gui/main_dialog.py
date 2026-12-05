"""Main AETHER analysis dialog — single entry point combining all analysis modes.

Top-level mode selector (LOS vs Propagation) with tabs for
Site Analysis, P2P Link, Assets, and Settings.
"""

from __future__ import annotations

import contextlib
import time
from typing import Optional

from qgis.PyQt.QtCore import QByteArray, Qt
from qgis.PyQt.QtWidgets import (
    QButtonGroup,
    QComboBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QRadioButton,
    QScrollArea,
    QTableWidget,
    QTabWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)
from qgis.core import Qgis, QgsMessageLog, QgsSettings

from ..core.asset_manager import assets_signature
from .help_tab import HelpTab
from .site_analysis_tab import SiteAnalysisTab
from .p2p_tab import P2PTab
from .asset_manager_tab import AssetManagerTab
from .map_converter_tab import MapConverterTab
from .settings_dialog import SettingsDialog


#: QgsSettings key holding the saved window geometry.
_GEOMETRY_KEY = "waveshed/main_dialog_geometry"

#: Opening size on a first run. The minimum is a floor for small screens, not
#: a sensible working size — five dense tabs at 640x580 make every one of them
#: scroll — and Qt opens a dialog at its minimum when nothing else is set.
_DEFAULT_SIZE = (980, 780)

#: Table rows (plus header) a table keeps before its page starts to scroll.
#: Two, not more: the 360° page (two tables) then still fits the default
#: window without a scrollbar (measured offscreen, QGIS 3.22: content minimum
#: 660 px in a 689 px viewport; three rows needed 727).
#: Without a floor the layouts shrank the sites / layer tables to a sliver
#: instead of scrolling the page (owner, 2026-12-04: "our window can be
#: squished").
_TABLE_MIN_ROWS = 2

#: Smallest window. The tall tabs scroll inside it (``_ScrollingTabs``); the
#: old 900x600 floor was taller than a 1366x768 laptop screen at 150 %.
_MIN_SIZE = (640, 420)


class _NoHeightForWidthLayout(QVBoxLayout):
    """A box layout QScrollArea sizes by its minimum, not its preferred
    height for the width (see :func:`_scroll_area`)."""

    def hasHeightForWidth(self) -> bool:  # noqa: N802 — Qt override
        return False


def _scroll_area(page: QWidget) -> QScrollArea:
    """*page* in a frameless, resizable scroll area that scrolls only once
    the page is below its MINIMUM height.

    The page goes in through a holder whose layout declares no
    height-for-width: QScrollArea asks such a layout for its PREFERRED height
    at the viewport's width (a word-wrapped label anywhere is enough), so the
    360° page scrolled 180 px early in the default window (measured
    offscreen, QGIS 3.22).
    """
    scroll = QScrollArea()
    scroll.setWidgetResizable(True)
    scroll.setFrameShape(QScrollArea.Shape.NoFrame)
    holder = QWidget()
    holder_layout = _NoHeightForWidthLayout(holder)
    holder_layout.setContentsMargins(0, 0, 0, 0)
    holder_layout.addWidget(page)
    scroll.setWidget(holder)
    return scroll


class _ScrollingTabs(QTabWidget):
    """A QTabWidget whose tall pages sit in a scroll area.

    ``addScrollTab`` wraps the page; ``indexOf`` / ``setCurrentWidget`` /
    ``widget`` / ``currentWidget`` speak in terms of the PAGE, so callers
    keep using ``self.site_tab`` etc. and never see the wrapper.
    """

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._wrapper_of: dict = {}
        self._page_of: dict = {}

    def addScrollTab(self, page: QWidget, label: str) -> int:
        scroll = _scroll_area(page)
        _floor_table_heights(page)
        self._wrapper_of[id(page)] = scroll
        self._page_of[id(scroll)] = page
        return self.addTab(scroll, label)

    def _outer(self, widget):
        return self._wrapper_of.get(id(widget), widget)

    def _inner(self, widget):
        if widget is None:
            return None
        return self._page_of.get(id(widget), widget)

    def indexOf(self, widget) -> int:  # noqa: N802 — Qt override
        return super().indexOf(self._outer(widget))

    def setCurrentWidget(self, widget) -> None:  # noqa: N802 — Qt override
        super().setCurrentWidget(self._outer(widget))

    def widget(self, index: int):
        return self._inner(super().widget(index))

    def currentWidget(self):  # noqa: N802 — Qt override
        return self._inner(super().currentWidget())


def _floor_table_heights(page: QWidget, rows: int = _TABLE_MIN_ROWS) -> None:
    """Give every table on *page* room for its header and *rows* rows, so a
    short window scrolls the page instead of squashing the table."""
    for table in page.findChildren(QTableWidget):
        with contextlib.suppress(Exception):  # sizing is cosmetic
            header_h = table.horizontalHeader().sizeHint().height()
            row_h = table.verticalHeader().defaultSectionSize()
            need = header_h + rows * row_h + 2 * table.frameWidth()
            if table.minimumHeight() < need:
                table.setMinimumHeight(need)


_MIN_ALT_TOOLTIP = (
    "Minimum Visible Height map: for every location, the lowest altitude "
    "(AGL) at which it first gains line-of-sight to the transmitter.\n"
    "One run answers coverage at *any* altitude — explore it live with "
    "the Altitude Explorer."
)


class AetherMainDialog(QDialog):
    """Combined analysis dialog with mode selector and tabbed interface."""

    def __init__(self, iface, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent or iface.mainWindow())
        self.iface = iface

        self.setWindowTitle("Waveshed")
        # Wide enough for the sites table in Propagation mode, which shows
        # two more columns than LOS (Asset, AZ Rotation) and totals ~885 px of
        # fixed columns (Use / Name included) before Location gets any. At the old 640 the table was
        # narrower than its own contents in the mode that needs it most.
        # The tall tabs scroll (``_ScrollingTabs``), so this is only a floor
        # for the mode row and the tab bar.
        self.setMinimumSize(*_MIN_SIZE)

        # Non-modal: clean up on close and float as a proper window
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowFlags(self.windowFlags() | Qt.WindowType.Window)

        self._build_ui()
        self._connect_signals()
        self._restore_geometry()

    # ------------------------------------------------------------------
    # Window geometry
    # ------------------------------------------------------------------

    def _restore_geometry(self) -> None:
        """Reopen at the size and place the user last left the window."""
        # QgsSettings hands back whatever type it stored, and only a QByteArray
        # restores; ask for one explicitly rather than trusting the round-trip.
        try:
            saved = QgsSettings().value(_GEOMETRY_KEY, None, type=QByteArray)
        except (TypeError, ValueError):
            saved = None
        if saved and self.restoreGeometry(saved):
            return
        self.resize(*_DEFAULT_SIZE)

    def _save_geometry(self) -> None:
        QgsSettings().setValue(_GEOMETRY_KEY, self.saveGeometry())

    # ------------------------------------------------------------------
    # Public interface used by child tabs
    # ------------------------------------------------------------------

    def get_mode(self) -> str:
        """Return 'LOS', 'LOSS', or 'MIN_ALT' based on the top radio buttons."""
        if self.radio_min_alt.isChecked():
            return "MIN_ALT"
        return "LOS" if self.radio_los.isChecked() else "LOSS"

    def get_loss_model(self) -> str:
        """Return the loss sub-model ('ITM').

        Only meaningful when get_mode() == 'LOSS'.
        """
        return self.combo_loss_model.currentText()

    def show_help(self, anchor: str = "") -> None:
        """Bring the Help tab to the front, at *anchor* when one is given.

        The single entry point every caller uses — the plugin menu's
        "Waveshed Help" action and the "?" button beside the mode radios —
        so a topic name is resolved in one place (an unknown one falls back to
        the overview rather than showing a blank page).
        """
        self.tabs.setCurrentWidget(self.help_tab)
        self.help_tab.show_topic(anchor)

    def show_engine_settings(self, start_download: bool = False) -> None:
        """Bring the Settings tab (engine section) to the front.

        With *start_download* the engine download flow starts at once — it
        still fetches the signed manifest and asks for EULA consent first.
        Used by the startup notices and the "Update engine" button on run
        errors (``gui.engine_notices``).
        """
        self.tabs.setCurrentWidget(self.settings_tab)
        if start_download:
            self._settings_widget.start_engine_download()
        else:
            self._settings_widget.focus_engine_section()

    def show_key_settings(self) -> None:
        """Bring the Settings tab to the front with the API key field focused
        and its section highlighted (startup notice, setup dialog, the
        "Enter API key" button on run errors)."""
        self.tabs.setCurrentWidget(self.settings_tab)
        self._settings_widget.focus_api_key()

    def check_setup(self) -> bool:
        """When the window opens: a dialog naming what is not set up yet
        (engine, API key), with a button to each fix. True when shown."""
        from .engine_notices import show_setup_dialog
        return show_setup_dialog(self)

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)

        # ---- Mode selector row ----
        mode_row = QHBoxLayout()
        mode_row.addWidget(QLabel("Analysis Mode:"))

        self.radio_los = QRadioButton("Viewshed (LOS)")
        self.radio_loss = QRadioButton("Propagation")
        self.radio_min_alt = QRadioButton("Minimum Visible Height")
        self.radio_min_alt.setToolTip(_MIN_ALT_TOOLTIP)
        self.radio_los.setChecked(True)

        self._mode_group = QButtonGroup(self)
        self._mode_group.addButton(self.radio_los, 0)
        self._mode_group.addButton(self.radio_loss, 1)
        self._mode_group.addButton(self.radio_min_alt, 2)

        mode_row.addWidget(self.radio_los)
        mode_row.addWidget(self.radio_loss)
        mode_row.addWidget(self.radio_min_alt)

        # Loss sub-model (only visible when Loss is selected)
        mode_row.addSpacing(16)
        self.lbl_loss_model = QLabel("Model:")
        mode_row.addWidget(self.lbl_loss_model)

        self.combo_loss_model = QComboBox()
        # ITM only. SIMPLE_LOSS (free-space path loss) was withdrawn as a user
        # choice: it ignores terrain entirely, so on a terrain-analysis tool it
        # reads as a modelling option when it is really a lower bound. Results
        # computed with it still load — see core/result_loader.
        self.combo_loss_model.addItems(["ITM"])
        mode_row.addWidget(self.combo_loss_model)

        self.lbl_loss_model.setVisible(False)
        self.combo_loss_model.setVisible(False)

        # One click from the choice to the page explaining it.
        self.btn_mode_help = QToolButton()
        self.btn_mode_help.setText("?")
        self.btn_mode_help.setToolTip(
            "What do these modes compute? Opens the Help tab.")
        self.btn_mode_help.clicked.connect(lambda: self.show_help("models"))
        mode_row.addWidget(self.btn_mode_help)

        mode_row.addStretch()
        layout.addLayout(mode_row)

        # ---- Tabs ----
        self.tabs = _ScrollingTabs()

        self.site_tab = SiteAnalysisTab(self)
        self.p2p_tab = P2PTab(self)
        self.asset_tab = AssetManagerTab()
        self.converter_tab = MapConverterTab(self)
        self.settings_tab = self._build_settings_tab()
        self.help_tab = HelpTab(self)

        # Scroll only the tall form pages. Assets scrolls its own editor and
        # Help is a browser; Settings scrolls inside (its Save button stays
        # in view, _build_settings_tab).
        self.tabs.addScrollTab(self.site_tab, "360\u00B0")
        self.tabs.addScrollTab(self.p2p_tab, "P2P Link")
        self.tabs.addTab(self.asset_tab, "Assets")
        self.tabs.addScrollTab(self.converter_tab, "Map Converter")
        self.tabs.addTab(self.settings_tab, "Settings")
        # Always last: Help is a reference, not a step in the workflow.
        self.tabs.addTab(self.help_tab, "Help")

        layout.addWidget(self.tabs)

    def _build_settings_tab(self) -> QWidget:
        """Wrap the existing SettingsDialog content as an embeddable widget."""
        # Re-use SettingsDialog but embed it. Create a simple wrapper.
        wrapper = QWidget()
        layout = QVBoxLayout(wrapper)
        layout.setContentsMargins(0, 0, 0, 0)

        self._settings_widget = SettingsDialog(parent=wrapper)
        # Replace OK/Cancel with a single "Save Settings" button.
        self._settings_widget._button_box.setVisible(False)
        self._settings_widget.setWindowFlags(Qt.WindowType.Widget)
        layout.addWidget(_scroll_area(self._settings_widget))

        from qgis.PyQt.QtWidgets import QPushButton, QHBoxLayout as _HL
        btn_row = _HL()
        btn_row.addStretch()
        btn_save = QPushButton("Save Settings")
        btn_save.clicked.connect(self._on_save_settings)
        btn_row.addWidget(btn_save)
        layout.addLayout(btn_row)

        return wrapper

    # ------------------------------------------------------------------
    # Signals
    # ------------------------------------------------------------------

    def _connect_signals(self) -> None:
        self._mode_group.buttonClicked.connect(self._on_mode_changed)
        self.combo_loss_model.currentIndexChanged.connect(self._on_loss_model_changed)
        self.tabs.currentChanged.connect(self._on_tab_changed)
        self._last_tab_index = self.tabs.currentIndex()
        # Saved settings must reach the OPEN tabs — they read QgsSettings at
        # construction, and without this fan-out every settings-derived
        # dropdown/path/status stayed stale until the dialog was reopened.
        self._settings_widget.settings_changed.connect(
            self._on_settings_changed)
        # The Assets tab's changes reach the run tabs at once (they list the
        # store at construction only otherwise).
        self.asset_tab.asset_renamed.connect(self._on_asset_renamed)
        self.asset_tab.assets_changed.connect(self._on_assets_changed)
        # The run tabs listed the store while they were built: that is the
        # state they show.
        self._mark_assets_seen()
        # Apply the rule to whichever tab opens first, rather than waiting for
        # the user to switch tabs once.
        self._on_tab_changed(self.tabs.currentIndex())

    def sites_picked_in(self, tab) -> None:
        """One tab placed a site — clear the other tab's sites.

        The 360 and P2P tabs are two analyses of the same map, and each keeps
        its own coordinates. Leaving both populated means a run can quietly use
        points the user last placed in the tab they are not looking at.
        """
        other = self.p2p_tab if tab is self.site_tab else self.site_tab
        clear = getattr(other, "clear_sites", None)
        if callable(clear):
            clear()

    def terrain_dir_picked_in(self, tab) -> None:
        """One tab picked a terrain folder ("Folder…") — list it in the other
        tab's DEM combo too.

        The recent folders are shared (``terrain_dirs``); without this the
        other combo showed the pick only at its next refill (a project layer
        change, the next open). The other tab keeps its selection.
        """
        other = self.p2p_tab if tab is self.site_tab else self.site_tab
        refill = getattr(other, "_populate_raster_layers", None)
        if callable(refill):
            refill()

    def confirm_unsaved_settings(self, revalidate: bool = True) -> bool:
        """Ask before unsaved Settings edits are lost. True = go ahead.

        Save stores them (and the open tabs refresh); Discard puts the form
        back; Cancel keeps the user where they are. Without this, a folder
        picked in Settings but never saved did not reach the DEM pickers, and
        closing the plugin saved whatever was in the form without asking.
        """
        changed = self._settings_widget.unsaved_changes()
        if not changed:
            return True
        from qgis.PyQt.QtWidgets import QMessageBox
        answer = QMessageBox.warning(
            self, "Unsaved settings",
            "You changed settings that are not saved yet. Save them now?\n\n"
            "Until they are saved, the other tabs (e.g. the DEM layer list) "
            "do not see them.",
            QMessageBox.StandardButton.Save | QMessageBox.StandardButton.Discard
            | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Save,
        )
        if answer == QMessageBox.StandardButton.Save:
            # Closing passes revalidate=False: no engine probe for a status
            # label that is about to be destroyed (that froze the close).
            self._settings_widget.save_settings(revalidate=revalidate)
            return True
        if answer == QMessageBox.StandardButton.Discard:
            self._settings_widget.discard_changes()
            return True
        return False

    def _on_tab_changed(self, index: int) -> None:
        """Keep the mode selector consistent with the active tab.

        MIN_ALT is a coverage-only output — there is no per-link minimum
        altitude — so the radio is disabled while the P2P tab is in front. It
        was previously possible to select MIN_ALT and then have the P2P tab
        disabled underneath, which reads as the tab being broken.
        """
        settings_index = self.tabs.indexOf(self.settings_tab)
        previous = getattr(self, "_last_tab_index", index)
        if previous == settings_index and index != settings_index:
            if not self.confirm_unsaved_settings():
                # Cancel: stay on Settings (no recursion — the index now
                # matches, so this branch is skipped on the re-entry).
                self._last_tab_index = settings_index
                self.tabs.blockSignals(True)
                self.tabs.setCurrentIndex(settings_index)
                self.tabs.blockSignals(False)
                return
        self._last_tab_index = index
        self._refresh_assets_if_changed(self.tabs.widget(index))
        on_p2p = index == self.tabs.indexOf(self.p2p_tab)
        self.radio_min_alt.setEnabled(not on_p2p)
        self.radio_min_alt.setToolTip(
            "Not available for point-to-point links — a single link has no "
            "minimum-altitude surface. Switch to the 360° tab to use it."
            if on_p2p else _MIN_ALT_TOOLTIP
        )
        if on_p2p and self.radio_min_alt.isChecked():
            self.radio_los.setChecked(True)
            self._on_mode_changed()

    def _on_mode_changed(self) -> None:
        is_loss = self.radio_loss.isChecked()
        self.lbl_loss_model.setVisible(is_loss)
        self.combo_loss_model.setVisible(is_loss)

        mode = self.get_mode()
        self.site_tab.set_mode(mode)
        # MIN_ALT is a coverage-only (SINGLE) output — there is no per-link
        # minimum-altitude, so the P2P tab is disabled and the link tab falls
        # back to plain geometric LOS labelling.
        is_min_alt = mode == "MIN_ALT"
        p2p_index = self.tabs.indexOf(self.p2p_tab)
        if p2p_index != -1:
            self.tabs.setTabEnabled(p2p_index, not is_min_alt)
            if is_min_alt and self.tabs.currentIndex() == p2p_index:
                self.tabs.setCurrentWidget(self.site_tab)
        self.p2p_tab.set_mode("LOS" if is_min_alt else mode)

    def _on_save_settings(self) -> None:
        self._settings_widget.save_settings()
        from qgis.PyQt.QtWidgets import QMessageBox
        QMessageBox.information(self, "Settings", "Settings saved.")

    def _on_settings_changed(self) -> None:
        """Fan saved settings out to every open tab.

        Each tab's ``refresh_settings()`` is cheap and idempotent: it
        re-reads only what that tab derives from QgsSettings and never
        touches user-entered form state.
        """
        for tab in (self.site_tab, self.p2p_tab, self.asset_tab,
                    self.converter_tab):
            refresh = getattr(tab, "refresh_settings", None)
            if callable(refresh):
                refresh()
        # refresh_settings re-read the asset store in both run tabs.
        self._mark_assets_seen()

    # ------------------------------------------------------------------
    # Assets: the Assets tab's changes reach the 360° and P2P tabs
    # ------------------------------------------------------------------

    def _asset_run_tabs(self) -> tuple:
        return tuple(
            tab for tab in (getattr(self, "site_tab", None),
                            getattr(self, "p2p_tab", None))
            if tab is not None
        )

    def _on_asset_renamed(self, old: str, new: str) -> None:
        """Rows / combos showing *old* select *new* (``assets_changed``
        follows and re-reads the store)."""
        for tab in self._asset_run_tabs():
            rename = getattr(tab, "rename_asset", None)
            if callable(rename):
                rename(old, new)

    def _on_assets_changed(self) -> None:
        """The Assets tab persisted a change: both run tabs re-read."""
        for tab in self._asset_run_tabs():
            refresh = getattr(tab, "refresh_assets", None)
            if callable(refresh):
                refresh()
        self._mark_assets_seen()

    def _mark_assets_seen(self, tabs: Optional[tuple] = None) -> None:
        """Record the store signature the run tabs (or *tabs*) now show."""
        try:
            signature = assets_signature()
        except OSError:
            signature = None
        seen = getattr(self, "_assets_seen", None)
        if seen is None:
            seen = self._assets_seen = {}
        for tab in (tabs if tabs is not None else self._asset_run_tabs()):
            seen[id(tab)] = signature

    def _refresh_assets_if_changed(self, tab) -> None:
        """A run tab comes to the front: re-read its assets only when the
        store changed on disk since it last read them (files copied in,
        edited or deleted outside the plugin, or by another QGIS)."""
        if tab is None or tab not in self._asset_run_tabs():
            return
        refresh = getattr(tab, "refresh_assets", None)
        if not callable(refresh):
            return
        t0 = time.perf_counter()
        try:
            signature = assets_signature()
        except OSError:
            return
        check_ms = (time.perf_counter() - t0) * 1000.0
        seen = getattr(self, "_assets_seen", None) or {}
        if seen.get(id(tab)) == signature:
            return
        refresh()
        self._mark_assets_seen((tab,))
        QgsMessageLog.logMessage(
            f"assets: the assets folder changed on disk — "
            f"{type(tab).__name__} re-read it (check {check_ms:.1f} ms)",
            "Waveshed", Qgis.MessageLevel.Info,
        )

    def _on_loss_model_changed(self) -> None:
        # Propagate to tabs that care (site analysis ITM section)
        self.site_tab.set_mode(self.get_mode())

    # ------------------------------------------------------------------
    # Cleanup
    # ------------------------------------------------------------------

    def closeEvent(self, event) -> None:
        # WA_DeleteOnClose means there is no later chance to read the size, and
        # Esc closes through reject() without ever reaching here — so both
        # exits have to save. Geometry first: a throw in the teardown below
        # must not be what loses it.
        # Unsaved Settings edits: ask (Cancel keeps the dialog open) instead
        # of saving whatever is in the form without a word.
        if not self.confirm_unsaved_settings(revalidate=False):
            event.ignore()
            return
        self._save_geometry()
        # Cancel any running workers
        self.site_tab.cancel_worker()
        self.p2p_tab.cancel_worker()
        self.converter_tab.cancel_worker()
        super().closeEvent(event)

    def reject(self) -> None:
        if not self.confirm_unsaved_settings(revalidate=False):
            return
        self._save_geometry()
        self.site_tab.cancel_worker()
        self.p2p_tab.cancel_worker()
        self.converter_tab.cancel_worker()
        super().reject()
