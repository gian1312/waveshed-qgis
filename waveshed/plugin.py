"""Main plugin class — toolbar, menu, lifecycle."""

import contextlib
import os
from qgis.PyQt.QtCore import QTimer
from qgis.PyQt.QtGui import QIcon
from qgis.core import QgsApplication

try:  # Qt6 (QGIS 4) moved QAction from QtWidgets to QtGui.
    from qgis.PyQt.QtGui import QAction
except ImportError:  # Qt5 (QGIS 3.x)
    from qgis.PyQt.QtWidgets import QAction


class AetherPlugin:
    """QGIS plugin implementation for Waveshed — GUI for the Aether RF propagation engine."""

    def __init__(self, iface):
        self.iface = iface
        self.plugin_dir = os.path.dirname(__file__)
        self.actions = []
        self.menu_name = "&Waveshed"
        self.toolbar = None
        self.provider = None
        self._main_dialog = None
        self._engine_notices = None

    def initGui(self):
        self.toolbar = self.iface.addToolBar("Waveshed")
        self.toolbar.setObjectName("WaveshedToolbar")

        icon_path = os.path.join(self.plugin_dir, "resources", "icon.png")
        icon = QIcon(icon_path) if os.path.exists(icon_path) else QIcon()

        # Single menu entry
        self.action_main = QAction(icon, "Waveshed Analysis", self.iface.mainWindow())
        self.action_main.triggered.connect(self._open_main_dialog)
        self.iface.addPluginToMenu(self.menu_name, self.action_main)
        self.toolbar.addAction(self.action_main)
        self.actions.append(self.action_main)

        # Altitude Explorer dock toggle — drives Minimum Visible Height result layers.
        # Own icon (main icon + altitude bars) so the two toolbar buttons differ.
        explorer_icon_path = os.path.join(self.plugin_dir, "resources", "icon_explorer.png")
        explorer_icon = QIcon(explorer_icon_path) if os.path.exists(explorer_icon_path) else icon
        self.action_explorer = QAction(
            explorer_icon, "Altitude Explorer", self.iface.mainWindow(),
        )
        self.action_explorer.triggered.connect(self._open_altitude_explorer)
        self.iface.addPluginToMenu(self.menu_name, self.action_explorer)
        self.toolbar.addAction(self.action_explorer)
        self.actions.append(self.action_explorer)

        # Built-in documentation — opens the main dialog on its Help tab.
        self.action_help = QAction(icon, "Waveshed Help", self.iface.mainWindow())
        # Wrapped: QAction.triggered hands the slot a `checked` bool, which
        # would otherwise land in the anchor argument.
        self.action_help.triggered.connect(lambda: self._open_help())
        self.iface.addPluginToMenu(self.menu_name, self.action_help)
        self.actions.append(self.action_help)

        # Register processing provider
        from .provider import AetherProvider
        self.provider = AetherProvider()
        QgsApplication.processingRegistry().addProvider(self.provider)

        # First-run prompt / update notice — deferred, never blocks start-up,
        # never downloads anything by itself.
        from .gui.engine_notices import EngineNotices
        self._engine_notices = EngineNotices(
            self.iface, self.open_engine_settings, self.open_key_settings)
        self._engine_notices.start()

    def open_engine_settings(self, start_download: bool = False) -> None:
        """Open the main dialog on its Settings tab (optionally starting the download)."""
        self._open_main_dialog(check_setup=False)
        show = getattr(self._main_dialog, "show_engine_settings", None)
        if callable(show):
            show(start_download=start_download)

    def open_key_settings(self) -> None:
        """Open the main dialog on its Settings tab, API key field focused."""
        self._open_main_dialog(check_setup=False)
        show = getattr(self._main_dialog, "show_key_settings", None)
        if callable(show):
            show()

    def _is_dialog_alive(self) -> bool:
        """Check if the dialog reference is still valid (not deleted by Qt)."""
        if self._main_dialog is None:
            return False
        try:
            # sip.isdeleted is the canonical check, but may not be available.
            from qgis.PyQt import sip
            return not sip.isdeleted(self._main_dialog)
        except (ImportError, AttributeError):
            pass
        try:
            # Fallback: any attribute access on a deleted object raises.
            self._main_dialog.isVisible()
            return True
        except RuntimeError:
            return False

    def _open_help(self, anchor: str = "") -> None:
        """Open the main dialog and show its Help tab.

        Reuses the dialog when one is already open (``_open_main_dialog``
        raises it), so the menu entry never spawns a second window.
        """
        self._open_main_dialog()
        dialog = self._main_dialog
        show_help = getattr(dialog, "show_help", None)
        if callable(show_help):
            show_help(anchor)

    def _open_altitude_explorer(self):
        from .gui.altitude_explorer import show_altitude_explorer
        show_altitude_explorer(self.iface)

    def unload(self):
        with contextlib.suppress(Exception):  # a pick left pending
            from .gui.map_tools import end_active_pick_session
            end_active_pick_session()
        if self._engine_notices is not None:
            self._engine_notices.stop()
            self._engine_notices = None
        if self._is_dialog_alive():
            try:
                self._main_dialog.close()
            except RuntimeError:
                pass
        self._main_dialog = None
        with contextlib.suppress(Exception):
            from .gui.altitude_explorer import remove_altitude_explorer
            remove_altitude_explorer(self.iface)
        for action in self.actions:
            self.iface.removePluginMenu(self.menu_name, action)
        if self.toolbar:
            del self.toolbar
        if self.provider:
            QgsApplication.processingRegistry().removeProvider(self.provider)
        self.actions.clear()

    def _open_main_dialog(self, check_setup: bool = True):
        """Show the main window. Each time it opens (not when it is only
        raised) and *check_setup*: a dialog naming a missing engine / API key
        — skipped when the caller is already taking the user to Settings."""
        # Reopening the window ends a pending or paused map pick (its
        # message-bar item, our map tool if still active).
        with contextlib.suppress(Exception):  # never block opening the window
            from .gui.map_tools import end_active_pick_session
            end_active_pick_session()
        if self._is_dialog_alive() and self._main_dialog.isVisible():
            # isVisible() is True for a minimized window too (a pick
            # minimizes it), so un-minimize before raising.
            if self._main_dialog.isMinimized():
                self._main_dialog.showNormal()
            self._main_dialog.raise_()
            self._main_dialog.activateWindow()
            return
        from .gui.main_dialog import AetherMainDialog
        self._main_dialog = AetherMainDialog(self.iface)
        # Clear our reference when Qt deletes the dialog (WA_DeleteOnClose).
        self._main_dialog.destroyed.connect(self._on_dialog_destroyed)
        self._main_dialog.show()
        if check_setup:
            # After the window is on screen, so the dialog sits on top of it.
            dialog = self._main_dialog
            QTimer.singleShot(0, lambda: self._check_setup(dialog))

    def _check_setup(self, dialog) -> None:
        if self._main_dialog is not dialog or not self._is_dialog_alive():
            return  # closed before the timer fired
        check = getattr(dialog, "check_setup", None)
        if callable(check):
            check()

    def _on_dialog_destroyed(self):
        self._main_dialog = None
