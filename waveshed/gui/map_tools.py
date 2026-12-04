"""Map interaction tools for the Waveshed QGIS plugin.

Every "pick on the map" in the plugin (Site Analysis site location, P2P
site A/B, Map Converter drawn extent) runs as one :class:`PickSession`:

* start — the main dialog is minimized, the canvas gets keyboard focus
  (Space-pan / arrow keys work at once) and ONE message-bar item tells the
  user what to click, how to navigate, and offers Cancel;
* the user picks another map tool (Pan hand …) — the session is *paused*,
  not ended: the dialog stays minimized (navigating must never pop the
  window up) and the message bar offers Resume pick / Cancel;
* Esc / right-click / Cancel — the previous map tool and the dialog come
  back, the message-bar item goes;
* a successful capture — the same restore, then the caller's callback.

Only one session exists at a time: starting a pick ends the previous one,
and reopening the main window (``plugin._open_main_dialog``) ends a pending
or paused one through :func:`end_active_pick_session`.

The tools snap through the canvas's snapping utils, so the QGIS snapping
toolbar (magnet) applies to every pick with no setting of our own, and a
pinch gesture zooms the canvas like the Pan tool does.
"""

from __future__ import annotations

import contextlib

from qgis.PyQt.QtCore import pyqtSignal, Qt
from qgis.PyQt.QtWidgets import QPushButton
from qgis.core import (
    Qgis,
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsPointXY,
    QgsProject,
    QgsWkbTypes,
)
from qgis.gui import QgsMapToolEmitPoint, QgsRubberBand, QgsSnapIndicator

#: Navigation help shown while a pick waits for its click.
_NAV_HINT = (
    "Pan: hold Space and move (trackpad) or middle-drag · "
    "Zoom: scroll / two-finger swipe / pinch · Esc cancels"
)

#: Pinches whose total scale stays this close to 1 are two-finger taps
#: (QgsMapToolPan uses the same threshold).
_PINCH_TAP_TOLERANCE = 0.1


def _to_wgs84(canvas, point):
    """Transform a canvas-CRS point to WGS84 (EPSG:4326)."""
    map_crs = canvas.mapSettings().destinationCrs()
    wgs84 = QgsCoordinateReferenceSystem("EPSG:4326")
    if map_crs != wgs84:
        xform = QgsCoordinateTransform(map_crs, wgs84, QgsProject.instance())
        return xform.transform(point)
    return point


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------

class _PickTool(QgsMapToolEmitPoint):
    """Shared base: snapping, snap indicator, pinch zoom, Esc/right-click.

    Signals:
        canceled(): Esc or right-click — the session restores everything.
    """

    canceled = pyqtSignal()

    def __init__(self, canvas):
        super().__init__(canvas)
        self._canvas = canvas
        self._snap_indicator = None
        self._pinching = False
        self.setCursor(Qt.CursorShape.CrossCursor)

    # -- Snapping ----------------------------------------------------------

    def _snap_match(self, pos):
        """The project-snapping match at widget position *pos* (or None)."""
        try:
            return self._canvas.snappingUtils().snapToMap(pos)
        except Exception:  # noqa: BLE001 — no snapping must never break a pick
            return None

    def _show_snap(self, match) -> None:
        if match is None:
            return
        with contextlib.suppress(Exception):  # the indicator is cosmetic
            if self._snap_indicator is None:
                self._snap_indicator = QgsSnapIndicator(self._canvas)
            self._snap_indicator.setMatch(match)

    def _clear_snap(self) -> None:
        if self._snap_indicator is not None:
            with contextlib.suppress(Exception):
                self._snap_indicator.setVisible(False)
            self._snap_indicator = None  # its destructor removes the marker

    def _event_map_point(self, event, show: bool = False):
        """Canvas-CRS point for *event*: the snapped vertex/segment point
        when the project snapping config gives a valid match, else raw."""
        pos = event.pos()
        match = self._snap_match(pos)
        if show:
            self._show_snap(match)
        if match is not None and match.isValid():
            return match.point()
        return self.toMapCoordinates(pos)

    # -- Events ------------------------------------------------------------

    def canvasMoveEvent(self, event):
        point = self._event_map_point(event, show=True)
        self._moved_to(point)

    def _moved_to(self, point) -> None:
        """Hook for subclasses (rubber-band preview)."""

    def canvasReleaseEvent(self, event):
        if self._pinching:
            return
        button = event.button()
        if button == Qt.MouseButton.RightButton:
            self.canceled.emit()
            return
        if button != Qt.MouseButton.LeftButton:
            return
        self._clicked(self._event_map_point(event))

    def _clicked(self, point) -> None:
        raise NotImplementedError

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            with contextlib.suppress(Exception):
                event.accept()
            self.canceled.emit()
            return
        with contextlib.suppress(Exception):
            event.ignore()

    def gestureEvent(self, event):
        """Pinch-zoom around the gesture centre (as QgsMapToolPan does).

        QgsMapCanvas forwards QGestureEvent to the active map tool only, so
        without this a trackpad pinch does nothing while a pick is waiting.
        """
        try:
            gesture = event.gesture(Qt.GestureType.PinchGesture)
        except Exception:  # noqa: BLE001
            return False
        if gesture is None:
            return False
        state = gesture.state()
        if state == Qt.GestureState.GestureFinished:
            self._pinching = False
            factor = gesture.totalScaleFactor()
            if factor > 0 and abs(factor - 1.0) > _PINCH_TAP_TOLERANCE:
                pos = self._canvas.mapFromGlobal(
                    gesture.centerPoint().toPoint())
                center = self.toMapCoordinates(pos)
                extent = self._canvas.extent()
                extent.scale(1.0 / factor, center)
                self._canvas.setExtent(extent)
                self._canvas.refresh()
        elif state == Qt.GestureState.GestureCanceled:
            self._pinching = False
        else:
            self._pinching = True
        return True

    def deactivate(self):
        self._clear_snap()
        self._pinching = False
        super().deactivate()


class PointCaptureTool(_PickTool):
    """Map tool for picking a single point on the canvas.

    Emits the (snapped) clicked point in WGS84 as (lat, lon).  Restoring
    the previous map tool and the dialog is the :class:`PickSession`'s job.

    Signals:
        point_captured(float, float): (latitude, longitude) in WGS84.
    """

    point_captured = pyqtSignal(float, float)  # lat, lon in WGS84

    def _clicked(self, point) -> None:
        point = _to_wgs84(self._canvas, point)
        self.point_captured.emit(point.y(), point.x())  # lat, lon


class RectangleCaptureTool(_PickTool):
    """Two-click rectangle with a live rubber-band preview.

    Click once for the first corner, move to see the rectangle, click again
    to confirm.  Both corners snap.  The first corner survives a paused
    session, so Resume continues the same rectangle.

    Signals:
        rect_captured(float, float, float, float): (south, north, west,
            east) in WGS84.
    """

    rect_captured = pyqtSignal(float, float, float, float)

    def __init__(self, canvas):
        super().__init__(canvas)
        self._first_point_canvas = None   # canvas CRS (rubber band)
        self._first_point_wgs84 = None    # WGS84 (result)
        self._rb = QgsRubberBand(
            canvas, QgsWkbTypes.GeometryType.PolygonGeometry)
        self._rb.setColor(_band_color())
        self._rb.setWidth(2)
        with contextlib.suppress(Exception):
            self._rb.setLineStyle(Qt.PenStyle.DashLine)

    def _moved_to(self, point) -> None:
        if self._first_point_canvas is None or self._rb is None:
            return
        self._draw_rect(self._first_point_canvas, point)

    def _clicked(self, point) -> None:
        if self._first_point_canvas is None:
            self._first_point_canvas = point
            self._first_point_wgs84 = _to_wgs84(self._canvas, point)
            return
        pt2 = _to_wgs84(self._canvas, point)
        p1 = self._first_point_wgs84
        s, n = min(p1.y(), pt2.y()), max(p1.y(), pt2.y())
        w, e = min(p1.x(), pt2.x()), max(p1.x(), pt2.x())
        # The extent now lives in the layer entry; a band left on the
        # canvas would only accumulate stale outlines across draws.
        self.reset_band()
        self.rect_captured.emit(s, n, w, e)

    def _draw_rect(self, p1, p2) -> None:
        """Draw a rectangle from two opposite corners (canvas CRS)."""
        self._rb.reset(QgsWkbTypes.GeometryType.PolygonGeometry)
        self._rb.addPoint(QgsPointXY(p1.x(), p1.y()), False)
        self._rb.addPoint(QgsPointXY(p2.x(), p1.y()), False)
        self._rb.addPoint(QgsPointXY(p2.x(), p2.y()), False)
        self._rb.addPoint(QgsPointXY(p1.x(), p2.y()), False)
        self._rb.addPoint(QgsPointXY(p1.x(), p1.y()), True)  # close + update

    def reset_band(self) -> None:
        self._first_point_canvas = None
        self._first_point_wgs84 = None
        if self._rb is not None:
            with contextlib.suppress(Exception):
                self._rb.reset(QgsWkbTypes.GeometryType.PolygonGeometry)

    def remove_band(self) -> None:
        """Take the rubber band off the canvas for good."""
        self.reset_band()
        if self._rb is not None:
            with contextlib.suppress(Exception):
                self._canvas.scene().removeItem(self._rb)
            self._rb = None


def _band_color():
    from qgis.PyQt.QtGui import QColor
    return QColor(255, 120, 0, 100)


# ---------------------------------------------------------------------------
# Session
# ---------------------------------------------------------------------------

#: The one pick session that may exist (None when no pick is pending).
_ACTIVE_SESSION = None


def active_pick_session():
    """The pending or paused pick session, or None."""
    return _ACTIVE_SESSION


def end_active_pick_session() -> None:
    """End any pending/paused pick without touching the dialog.

    Called when the main window is reopened from the toolbar: the message
    bar item goes and our tool, if still active, gives the canvas back to
    the tool that was active before the pick.
    """
    session = _ACTIVE_SESSION
    if session is not None:
        session.end(restore_dialog=False)


def _restore_dialog(dialog) -> None:
    """Bring the main dialog back: un-minimize, raise, focus."""
    if dialog is None:
        return
    for name in ("showNormal", "raise_", "activateWindow"):
        fn = getattr(dialog, name, None)
        if callable(fn):
            with contextlib.suppress(RuntimeError):
                fn()


class PickSession:
    """One map pick: tool + dialog minimize/restore + message bar.

    States: ``"active"`` (our tool on the canvas), ``"paused"`` (the user
    chose another map tool; the dialog stays minimized) and ``"ended"``.
    """

    def __init__(self, iface, tool, on_done, dialog=None,
                 target: str = "the point"):
        self._iface = iface
        self._canvas = iface.mapCanvas()
        self.tool = tool
        self._on_done = on_done
        self._dialog = dialog
        self._target = target
        self._prev_tool = None
        self._bar_item = None
        self._restoring = False
        self.state = "new"

    # -- Lifecycle ---------------------------------------------------------

    def start(self) -> "PickSession":
        global _ACTIVE_SESSION
        previous = _ACTIVE_SESSION
        if previous is not None and previous is not self:
            # Before reading canvas.mapTool(): a still-active previous pick
            # hands the canvas back first, so it is never our "previous".
            previous.end(restore_dialog=False)
        _ACTIVE_SESSION = self
        self.tool.canceled.connect(self.cancel)
        for name in ("point_captured", "rect_captured"):
            sig = getattr(self.tool, name, None)
            if sig is not None:
                sig.connect(self._captured)
        self.tool.deactivated.connect(self._on_tool_deactivated)
        self._activate_tool()
        if self._dialog is not None and hasattr(self._dialog, "showMinimized"):
            with contextlib.suppress(RuntimeError):
                self._dialog.showMinimized()
        self._focus_canvas()
        self._show_bar_active()
        return self

    def _activate_tool(self) -> None:
        self._prev_tool = self._canvas.mapTool()
        if self._prev_tool is self.tool:
            self._prev_tool = None
        self._canvas.setMapTool(self.tool)
        self.state = "active"

    def _focus_canvas(self) -> None:
        with contextlib.suppress(Exception):
            self._canvas.setFocus()

    def _on_tool_deactivated(self) -> None:
        """Another map tool replaced ours: pause, never pop the dialog up."""
        if self._restoring or self.state != "active":
            return
        self.state = "paused"
        self._show_bar_paused()

    def resume(self) -> None:
        if self.state != "paused":
            return
        self._activate_tool()
        self._focus_canvas()
        self._show_bar_active()

    def cancel(self) -> None:
        self.end(restore_dialog=True)

    def _captured(self, *result) -> None:
        if self.state == "ended":
            return
        self.end(restore_dialog=True)
        if self._on_done is not None:
            self._on_done(*result)

    def end(self, restore_dialog: bool) -> None:
        """Finish the session: tool back, bar gone, dialog optionally back."""
        global _ACTIVE_SESSION
        if self.state == "ended":
            return
        was_active = self.state == "active"
        self.state = "ended"
        if _ACTIVE_SESSION is self:
            _ACTIVE_SESSION = None
        with contextlib.suppress(Exception):
            self.tool.deactivated.disconnect(self._on_tool_deactivated)
        if was_active:
            self._restore_map_tool()
        if hasattr(self.tool, "reset_band"):
            self.tool.reset_band()
        with contextlib.suppress(Exception):
            self.tool._clear_snap()
        self._pop_bar()
        if restore_dialog:
            _restore_dialog(self._dialog)

    def _restore_map_tool(self) -> None:
        self._restoring = True
        try:
            if self._canvas.mapTool() is not self.tool:
                return
            prev = self._prev_tool
            if prev is not None:
                try:
                    self._canvas.setMapTool(prev)
                    return
                except RuntimeError:  # the previous tool was deleted
                    pass
            self._canvas.unsetMapTool(self.tool)
        finally:
            self._restoring = False

    # -- Message bar -------------------------------------------------------

    def _show_bar_active(self) -> None:
        self._push_bar(
            f"click the map to place {self._target}. {_NAV_HINT}",
            [("Cancel", self.cancel)],
        )

    def _show_bar_paused(self) -> None:
        self._push_bar(
            "pick paused —",
            [("Resume pick", self.resume), ("Cancel", self.cancel)],
        )

    def _push_bar(self, text, buttons) -> None:
        self._pop_bar()
        try:
            bar = self._iface.messageBar()
            widget = bar.createMessage("Waveshed", text)
            layout = widget.layout()
            for label, slot in buttons:
                btn = QPushButton(label)
                btn.clicked.connect(lambda _checked=False, s=slot: s())
                layout.addWidget(btn)
            # Duration 0: stays until the pick ends (no auto-timeout).
            self._bar_item = bar.pushWidget(widget, Qgis.MessageLevel.Info, 0)
            if not getattr(self, "_bar_hooked", False):
                bar.widgetRemoved.connect(self._on_bar_removed)
                self._bar_hooked = True
        except Exception:  # noqa: BLE001 — the bar is help, never a blocker
            self._bar_item = None

    def _on_bar_removed(self, item) -> None:
        """The user closed our bar item with its X. While paused that item
        holds the only Resume / Cancel, so closing it cancels the pick and
        brings the dialog back; while active the pick simply goes on (Esc
        still cancels). _pop_bar clears _bar_item first, so our own removals
        never get here."""
        if item is None or item is not self._bar_item:
            return
        self._bar_item = None
        if self.state == "paused":
            self.cancel()

    def _pop_bar(self) -> None:
        item = self._bar_item
        self._bar_item = None
        if item is None:
            return
        # The user may already have closed it (deleted C++ item).
        with contextlib.suppress(Exception):
            self._iface.messageBar().popWidget(item)


def start_pick_session(iface, tool, on_done, dialog=None,
                       target: str = "the point") -> PickSession:
    """Start a :class:`PickSession` for *tool* (ends any previous one).

    *on_done* receives the tool's result after the map tool and the dialog
    are restored.  The session is kept alive by the module (and keeps the
    tool alive) until it ends.
    """
    return PickSession(iface, tool, on_done, dialog, target).start()


def activate_point_capture(iface, callback, dialog=None,
                           target: str = "the point"):
    """Start a point pick; *callback* gets (lat, lon) in WGS84.

    *dialog* is minimized for the pick and restored when it ends (capture,
    Esc, right-click or Cancel), but not when the user merely switches to
    another map tool — see :class:`PickSession`.

    Returns the :class:`PointCaptureTool` (callers may keep a reference).
    """
    tool = PointCaptureTool(iface.mapCanvas())
    start_pick_session(iface, tool, callback, dialog, target)
    return tool
