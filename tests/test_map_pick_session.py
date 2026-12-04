"""Map pick sessions (``waveshed/gui/map_tools.py``).

A pick minimizes the main dialog. It used to come back only on a successful
click: choosing the QGIS Pan hand (or any other map tool) deactivated our
tool, nothing reacted, and the window stayed minimized for good — on Windows
an owned minimized window has no taskbar button, and the toolbar icon only
raised a window that ``isVisible()`` (True when minimized). Pinned here:

* another map tool → paused, the dialog is NOT restored (navigating must
  never pop the window up), the message bar offers Resume / Cancel;
* Resume → our tool again, its "previous" is whatever was active then;
* Esc / right-click / Cancel → previous map tool + dialog back, bar gone;
* capture → the same restore, then the callback;
* reopening the window ends a pending pick; ``clear_sites`` does not
  un-minimize; a valid snapping match wins over the raw point.
"""

import conftest  # noqa: F401  (stubs)

import unittest
from unittest import mock

from conftest import _BoundSignal

import waveshed.gui.map_tools as mt


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------

class _Pt:
    def __init__(self, x, y):
        self._x, self._y = x, y

    def x(self):
        return self._x

    def y(self):
        return self._y


class _Match:
    def __init__(self, point=None):
        self._point = point

    def isValid(self):
        return self._point is not None

    def point(self):
        return self._point


class _Snapping:
    def __init__(self, canvas):
        self._canvas = canvas

    def snapToMap(self, pos):
        return _Match(self._canvas.snap_to)


class _Settings:
    def destinationCrs(self):
        return mt.QgsCoordinateReferenceSystem("EPSG:4326")


class FakeCanvas:
    """Sets / unsets map tools the way QgsMapCanvas does (old.deactivate())."""

    def __init__(self, tool=None):
        self.tool = tool
        self.focus_calls = 0
        self.snap_to = None

    def mapTool(self):
        return self.tool

    def setMapTool(self, tool):
        if self.tool is tool:
            return
        if self.tool is not None:
            self.tool.deactivate()
        self.tool = tool

    def unsetMapTool(self, tool):
        if self.tool is tool:
            tool.deactivate()
            self.tool = None

    def setFocus(self):
        self.focus_calls += 1

    def snappingUtils(self):
        return _Snapping(self)

    def mapSettings(self):
        return _Settings()


class OtherTool:
    """A QGIS map tool (Pan hand …)."""

    def __init__(self, name):
        self.name = name

    def deactivate(self):
        pass


class FakeBar:
    def __init__(self):
        self.items = []      # currently shown
        self.pushed = []     # (text, [button labels]) history
        self._pending = None
        self._removed_slots = []
        # QgsMessageBar.widgetRemoved: emitted for every removal, ours too.
        self.widgetRemoved = mock.Mock()
        self.widgetRemoved.connect.side_effect = self._removed_slots.append

    def createMessage(self, title, text):
        widget = mock.Mock()
        widget.text = text
        widget.buttons = []
        widget.layout.return_value.addWidget.side_effect = widget.buttons.append
        return widget

    def pushWidget(self, widget, level, duration):
        assert duration == 0, "the pick bar must not time out"
        self.items.append(widget)
        self.pushed.append((widget.text, [b.label for b in widget.buttons]))
        return widget

    def popWidget(self, item):
        self.items.remove(item)
        for slot in list(self._removed_slots):
            slot(item)

    def close_by_user(self):
        """The X on the shown item."""
        (item,) = self.items
        self.popWidget(item)

    def button(self, label):
        (item,) = self.items
        for b in item.buttons:
            if b.label == label:
                return b
        raise AssertionError(f"no {label!r} button in {item.text!r}")


class FakeButton:
    def __init__(self, label):
        self.label = label
        self.clicked = _BoundSignal()

    def click(self):
        self.clicked.emit(False)


class FakeDialog:
    def __init__(self):
        self.calls = []

    def showMinimized(self):
        self.calls.append("min")

    def showNormal(self):
        self.calls.append("normal")

    def raise_(self):
        self.calls.append("raise")

    def activateWindow(self):
        self.calls.append("activate")

    @property
    def restored(self):
        return "normal" in self.calls


class _Event:
    def __init__(self, pos=None, button=None, key=None):
        self._pos = pos
        self._button = button
        self._key = key

    def pos(self):
        return self._pos

    def button(self):
        return self._button

    def key(self):
        return self._key

    def accept(self):
        pass

    def ignore(self):
        pass


LEFT = mt.Qt.MouseButton.LeftButton
RIGHT = mt.Qt.MouseButton.RightButton


class _Base(unittest.TestCase):
    def setUp(self):
        mt._ACTIVE_SESSION = None
        self.pan = OtherTool("pan")
        self.canvas = FakeCanvas(self.pan)
        self.bar = FakeBar()
        self.iface = mock.Mock()
        self.iface.mapCanvas.return_value = self.canvas
        self.iface.messageBar.return_value = self.bar
        self.dialog = FakeDialog()
        p = mock.patch.object(mt, "QPushButton", FakeButton)
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(setattr, mt, "_ACTIVE_SESSION", None)
        self.got = []

    def start_point(self, target="site 1"):
        return mt.activate_point_capture(
            self.iface, lambda lat, lon: self.got.append((lat, lon)),
            dialog=self.dialog, target=target)

    def click(self, tool, x, y, button=LEFT):
        tool.canvasReleaseEvent(_Event(pos=_Pt(x, y), button=button))


# ---------------------------------------------------------------------------
# State machine
# ---------------------------------------------------------------------------

class PickSessionStates(_Base):

    def test_start_minimizes_focuses_and_shows_one_bar_item(self):
        tool = self.start_point()
        self.assertIs(self.canvas.tool, tool)
        self.assertEqual(self.dialog.calls, ["min"])
        self.assertGreaterEqual(self.canvas.focus_calls, 1)
        self.assertEqual(len(self.bar.items), 1)
        text, buttons = self.bar.pushed[-1]
        self.assertIn("click the map to place site 1", text)
        self.assertIn("Space", text)
        self.assertIn("pinch", text)
        self.assertIn("Esc cancels", text)
        self.assertEqual(buttons, ["Cancel"])

    def test_other_tool_pauses_without_restoring_then_resume_and_capture(self):
        tool = self.start_point()
        identify = OtherTool("identify")
        self.canvas.setMapTool(identify)          # user picks the Pan hand …
        session = mt.active_pick_session()
        self.assertEqual(session.state, "paused")
        self.assertFalse(self.dialog.restored,
                         "navigating must never pop the dialog up")
        self.assertEqual(len(self.bar.items), 1)
        self.assertEqual(self.bar.pushed[-1][1], ["Resume pick", "Cancel"])
        self.assertIn("paused", self.bar.pushed[-1][0])

        focus_before = self.canvas.focus_calls
        self.bar.button("Resume pick").click()
        self.assertEqual(session.state, "active")
        self.assertIs(self.canvas.tool, tool)
        self.assertFalse(self.dialog.restored)
        self.assertGreater(self.canvas.focus_calls, focus_before)
        self.assertEqual(self.bar.pushed[-1][1], ["Cancel"])

        self.click(tool, 8.5, 47.25)
        self.assertEqual(self.got, [(47.25, 8.5)])
        # The tool active at Resume time comes back, not the one before it.
        self.assertIs(self.canvas.tool, identify)
        self.assertTrue(self.dialog.restored)
        self.assertEqual(self.dialog.calls[-3:], ["normal", "raise", "activate"])
        self.assertEqual(self.bar.items, [])
        self.assertIsNone(mt.active_pick_session())

    def test_cancel_while_paused_restores_the_dialog_keeps_the_tool(self):
        self.start_point()
        identify = OtherTool("identify")
        self.canvas.setMapTool(identify)
        self.bar.button("Cancel").click()
        self.assertTrue(self.dialog.restored)
        self.assertIs(self.canvas.tool, identify)
        self.assertEqual(self.bar.items, [])
        self.assertEqual(self.got, [])

    def test_closing_the_paused_bar_cancels_and_restores(self):
        self.start_point()
        self.canvas.setMapTool(OtherTool("pan"))
        session = mt.active_pick_session()
        self.assertEqual(session.state, "paused")
        self.bar.close_by_user()
        self.assertEqual(session.state, "ended")
        self.assertTrue(self.dialog.restored)
        self.assertIsNone(mt.active_pick_session())

    def test_closing_the_active_bar_keeps_picking(self):
        tool = self.start_point()
        self.bar.close_by_user()
        session = mt.active_pick_session()
        self.assertEqual(session.state, "active")
        self.assertIs(self.canvas.tool, tool)
        self.assertFalse(self.dialog.restored)

    def test_escape_cancels_and_restores(self):
        tool = self.start_point()
        tool.keyPressEvent(_Event(key=mt.Qt.Key.Key_Escape))
        self.assertIs(self.canvas.tool, self.pan)
        self.assertTrue(self.dialog.restored)
        self.assertEqual(self.bar.items, [])
        self.assertEqual(self.got, [])
        self.assertIsNone(mt.active_pick_session())

    def test_right_click_cancels_and_restores(self):
        tool = self.start_point()
        self.click(tool, 1, 2, button=RIGHT)
        self.assertIs(self.canvas.tool, self.pan)
        self.assertTrue(self.dialog.restored)
        self.assertEqual(self.got, [])

    def test_bar_cancel_while_active(self):
        self.start_point()
        self.bar.button("Cancel").click()
        self.assertIs(self.canvas.tool, self.pan)
        self.assertTrue(self.dialog.restored)
        self.assertEqual(self.bar.items, [])

    def test_own_restore_is_not_taken_for_a_pause(self):
        tool = self.start_point()
        self.click(tool, 1, 2)
        self.assertEqual(self.bar.items, [])
        self.assertEqual(len(self.bar.pushed), 1, "no 'paused' bar after capture")

    def test_a_new_pick_ends_the_previous_one(self):
        first = self.start_point("site 1")
        second = self.start_point("site 2")
        self.assertIs(self.canvas.tool, second)
        self.assertEqual(len(self.bar.items), 1)
        self.assertIn("site 2", self.bar.items[0].text)
        self.assertFalse(self.dialog.restored)
        # The first pick handed the canvas back: the second restores Pan,
        # never the first pick's tool.
        self.click(second, 3, 4)
        self.assertIs(self.canvas.tool, self.pan)
        self.click(first, 5, 6)   # a stale tool emits nothing useful
        self.assertEqual(self.got, [(4, 3)])

    def test_end_active_session_on_reopen(self):
        tool = self.start_point()
        mt.end_active_pick_session()
        self.assertIs(self.canvas.tool, self.pan)
        self.assertEqual(self.bar.items, [])
        self.assertIsNone(mt.active_pick_session())
        self.assertFalse(self.dialog.restored)   # the plugin restores it
        self.click(tool, 1, 2)
        self.assertEqual(self.got, [])

    def test_end_paused_session_leaves_the_users_tool(self):
        self.start_point()
        identify = OtherTool("identify")
        self.canvas.setMapTool(identify)
        mt.end_active_pick_session()
        self.assertIs(self.canvas.tool, identify)
        self.assertEqual(self.bar.items, [])


class Snapping(_Base):

    def test_valid_match_wins(self):
        tool = self.start_point()
        self.canvas.snap_to = _Pt(7.0, 46.0)
        self.click(tool, 7.123, 46.456)
        self.assertEqual(self.got, [(46.0, 7.0)])

    def test_no_match_uses_the_raw_point(self):
        tool = self.start_point()
        self.click(tool, 7.123, 46.456)
        self.assertEqual(self.got, [(46.456, 7.123)])

    def test_move_feeds_the_indicator_and_end_clears_it(self):
        tool = self.start_point()
        self.canvas.snap_to = _Pt(1.0, 2.0)
        with mock.patch.object(mt, "QgsSnapIndicator") as ind:
            tool.canvasMoveEvent(_Event(pos=_Pt(1.1, 2.1)))
            ind.return_value.setMatch.assert_called_once()
            self.assertIsNotNone(tool._snap_indicator)
            tool.keyPressEvent(_Event(key=mt.Qt.Key.Key_Escape))
        self.assertIsNone(tool._snap_indicator)

    def test_rectangle_corners_snap(self):
        tool = mt.RectangleCaptureTool(self.canvas)
        got = []
        mt.start_pick_session(self.iface, tool, lambda *r: got.append(r),
                              dialog=self.dialog, target="the extent")
        self.canvas.snap_to = _Pt(7.0, 46.0)
        self.click(tool, 7.01, 46.01)
        self.canvas.snap_to = None
        self.click(tool, 8.0, 47.0)
        self.assertEqual(got, [(46.0, 47.0, 7.0, 8.0)])
        self.assertTrue(self.dialog.restored)
        self.assertIs(self.canvas.tool, self.pan)

    def test_rectangle_first_corner_survives_a_pause(self):
        tool = mt.RectangleCaptureTool(self.canvas)
        got = []
        mt.start_pick_session(self.iface, tool, lambda *r: got.append(r),
                              dialog=self.dialog)
        self.click(tool, 1.0, 2.0)
        self.canvas.setMapTool(OtherTool("pan2"))
        self.assertFalse(self.dialog.restored)
        self.bar.button("Resume pick").click()
        self.click(tool, 3.0, 4.0)
        self.assertEqual(got, [(2.0, 4.0, 1.0, 3.0)])


class PinchZoom(_Base):

    def _gesture(self, state, factor):
        g = mock.Mock()
        g.state.return_value = state
        g.totalScaleFactor.return_value = factor
        ev = mock.Mock()
        ev.gesture.return_value = g
        return ev

    def test_finished_pinch_scales_the_extent_around_the_centre(self):
        tool = self.start_point()
        self.canvas.mapFromGlobal = mock.Mock(return_value=_Pt(5, 6))
        extent = mock.Mock()
        self.canvas.extent = mock.Mock(return_value=extent)
        self.canvas.setExtent = mock.Mock()
        self.canvas.refresh = mock.Mock()
        GS = mt.Qt.GestureState
        self.assertTrue(tool.gestureEvent(self._gesture(GS.GestureUpdated, 2.0)))
        self.assertTrue(tool._pinching)
        # a release during the pinch is not a pick
        self.click(tool, 1, 1)
        self.assertEqual(self.got, [])
        self.assertTrue(tool.gestureEvent(self._gesture(GS.GestureFinished, 2.0)))
        extent.scale.assert_called_once()
        self.assertEqual(extent.scale.call_args[0][0], 0.5)
        self.canvas.setExtent.assert_called_once_with(extent)
        self.assertFalse(tool._pinching)

    def test_two_finger_tap_does_not_zoom(self):
        tool = self.start_point()
        self.canvas.extent = mock.Mock()
        ev = self._gesture(mt.Qt.GestureState.GestureFinished, 1.02)
        self.assertTrue(tool.gestureEvent(ev))
        self.canvas.extent.assert_not_called()

    def test_other_gestures_are_not_taken(self):
        tool = self.start_point()
        ev = mock.Mock()
        ev.gesture.return_value = None
        self.assertFalse(tool.gestureEvent(ev))


# ---------------------------------------------------------------------------
# Callers
# ---------------------------------------------------------------------------

class SiteAnalysisClearSites(unittest.TestCase):
    """clear_sites zeroes the spin boxes and must not un-minimize the
    dialog (the restore used to sit in _update_location_spinboxes)."""

    def test_clear_sites_does_not_restore_the_dialog(self):
        import waveshed.gui.site_analysis_tab as sat
        tab = sat.SiteAnalysisTab.__new__(sat.SiteAnalysisTab)
        dialog = FakeDialog()
        tab._dialog = dialog
        tab._site_coords = {}
        tab.sites_table = mock.Mock()
        tab.sites_table.rowCount.return_value = 2
        tab._update_rubber_band = mock.Mock()
        tab.clear_sites()
        self.assertEqual(dialog.calls, [])
        self.assertEqual(tab._site_coords, {0: (0.0, 0.0), 1: (0.0, 0.0)})


class PluginReopen(unittest.TestCase):

    def setUp(self):
        mt._ACTIVE_SESSION = None
        self.addCleanup(setattr, mt, "_ACTIVE_SESSION", None)

    def _plugin(self, dialog):
        import qgis.core as qgis_core
        if not hasattr(qgis_core, "QgsApplication"):  # stubs lack it
            qgis_core.QgsApplication = mock.MagicMock()
        import qgis.PyQt.QtWidgets as qtw
        if not hasattr(qtw, "QAction"):  # Qt5 location; stubs have neither
            qtw.QAction = mock.MagicMock()
        from waveshed.plugin import AetherPlugin
        plugin = AetherPlugin(mock.Mock())
        plugin._main_dialog = dialog
        plugin._is_dialog_alive = lambda: True
        return plugin

    def test_minimized_dialog_is_shown_normal_and_the_pick_ends(self):
        dialog = mock.Mock()
        dialog.isVisible.return_value = True
        dialog.isMinimized.return_value = True
        session = mock.Mock()
        mt._ACTIVE_SESSION = session
        self._plugin(dialog)._open_main_dialog()
        session.end.assert_called_once_with(restore_dialog=False)
        dialog.showNormal.assert_called_once_with()
        dialog.raise_.assert_called_once_with()
        dialog.activateWindow.assert_called_once_with()

    def test_a_normal_window_is_only_raised(self):
        dialog = mock.Mock()
        dialog.isVisible.return_value = True
        dialog.isMinimized.return_value = False
        self._plugin(dialog)._open_main_dialog()
        dialog.showNormal.assert_not_called()
        dialog.raise_.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
