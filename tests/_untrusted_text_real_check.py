"""Real-Qt checks that untrusted text never makes a widget open an
``<img src=…>`` target (security audit C-2 / C-2b, 2026-12-05), run by
tests/test_untrusted_text_real.py in a subprocess — the pytest session has
Qt stubbed (conftest).

On Windows ``<img src="//host/share/x.png">`` in rich text is an SMB
connection that sends the user's NTLM credentials. Here the same
scheme-relative source names a local probe image (``//tmp/…/probe.png`` is
``/tmp/…/probe.png`` on Linux) and Linux inotify counts every open of it —
the open is exactly what becomes the SMB connection on Windows. The
``mechanism_*`` checks prove the probe sees an open where the widget is NOT
protected, so a zero elsewhere is a measurement, not a blind spot.

Usage: python3 _untrusted_text_real_check.py <scratch dir>
Prints ``OK <name>`` / ``FAIL <name>: <why>`` per check and ``DONE``.
"""

import ctypes
import os
import shutil
import sys
import tempfile
import traceback
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from qgis.core import QgsApplication  # noqa: E402
from qgis.PyQt import QtCore, QtGui, QtWidgets  # noqa: E402

APP = QgsApplication([], True)
APP.initQgis()

Qt = QtCore.Qt
QLabel = QtWidgets.QLabel
QMessageBox = QtWidgets.QMessageBox

OUT = sys.argv[1]
os.makedirs(OUT, exist_ok=True)
FAILED = []

# The probe image lives where inotify works (not a 9p / network mount).
PROBE_DIR = tempfile.mkdtemp(prefix="waveshed-unc-probe-")
PROBE = os.path.join(PROBE_DIR, "probe.png")
_img = QtGui.QImage(64, 64, QtGui.QImage.Format.Format_RGB32)
_img.fill(QtGui.QColor("red"))
assert _img.save(PROBE), PROBE
SRC = "//" + PROBE.lstrip("/")          # like //host/share/x.png
HOSTILE = f'<img src="{SRC}">'           # what a CSV header / EULA could hold

_LIBC = ctypes.CDLL("libc.so.6", use_errno=True)
_IN_OPEN = 0x20
_IN_NONBLOCK = 0o4000


class Opens:
    """Counts opens of the probe image while the block runs."""

    def __enter__(self):
        QtGui.QPixmapCache.clear()
        self.fd = _LIBC.inotify_init1(_IN_NONBLOCK)
        assert self.fd >= 0, "inotify_init1 failed"
        wd = _LIBC.inotify_add_watch(self.fd, PROBE.encode(), _IN_OPEN)
        assert wd >= 0, "inotify_add_watch failed"
        self.count = 0
        return self

    def poll(self):
        APP.processEvents()
        while True:
            try:
                data = os.read(self.fd, 4096)
            except BlockingIOError:
                return self.count
            self.count += len(data) // 16   # 16-byte events, no name

    def __exit__(self, *_exc):
        self.poll()
        os.close(self.fd)


def check(name):
    def deco(fn):
        try:
            fn()
            print(f"OK {name}")
        except Exception:  # noqa: BLE001 — report every failure
            FAILED.append(name)
            print(f"FAIL {name}: {traceback.format_exc()}")
        return fn
    return deco


def show(widget):
    widget.show()
    widget.adjustSize()
    widget.repaint()
    APP.processEvents()


def close_modal_soon(button=None, seen=None):
    """Close the next modal box from the event loop (clicking *button*);
    *seen* gets the box first, for inspection while it is up."""
    def go():
        box = QtWidgets.QApplication.activeModalWidget()
        if box is None:
            QtCore.QTimer.singleShot(10, go)
            return
        if seen is not None:
            seen.append(box)
            seen.append(_box_state(box))
        if button is not None and isinstance(box, QMessageBox):
            box.button(button).click()
        else:
            box.reject()
    QtCore.QTimer.singleShot(0, go)


def _box_state(box):
    labels = {lb.objectName(): (lb.textFormat(), lb.text())
              for lb in box.findChildren(QLabel)}
    return labels


# -- the probe itself --------------------------------------------------------

@check("mechanism_autotext_label_opens_the_image")
def _():
    with Opens() as o:
        lb = QLabel()
        lb.setText(HOSTILE)
        show(lb)
    assert o.count >= 1, "the probe saw no open: the measurement is blind"


@check("mechanism_markdown_browser_opens_the_image")
def _():
    with Opens() as o:
        b = QtWidgets.QTextBrowser()
        b.setMarkdown(f"# EULA\n\n![x]({SRC})\n")
        show(b)
    assert o.count >= 1, "the probe saw no open: the measurement is blind"


# -- the helpers (gui/plain_text.py) ------------------------------------------

@check("plain_widgets_open_nothing")
def _():
    from waveshed.gui import plain_text as pt
    with Opens() as o:
        lb = pt.plain_label(HOSTILE)
        show(lb)
        assert lb.textFormat() == Qt.TextFormat.PlainText
        assert lb.text() == HOSTILE                     # shown literally
        rich = QLabel(pt.rich_escaped(HOSTILE + "\nsecond line"))
        show(rich)
        log = pt.PlainTextLog()
        log.append(HOSTILE)
        show(log)
        assert log.toPlainText() == HOSTILE
        box = QMessageBox()
        box.setText(HOSTILE)
        box.setInformativeText(HOSTILE)
        pt.set_plain_box(box)
        show(box)
        state = _box_state(box)
        assert state["qt_msgbox_label"][0] == Qt.TextFormat.PlainText, state
        assert state["qt_msgbox_informativelabel"][0] == \
            Qt.TextFormat.PlainText, state
        box.close()
    assert o.count == 0, f"{o.count} open(s) of the <img> target"


@check("message_helpers_plain_and_return_the_button")
def _():
    from waveshed.gui import plain_text as pt
    seen = []
    with Opens() as o:
        close_modal_soon(QMessageBox.StandardButton.Yes, seen)
        got = pt.question(None, "Title", HOSTILE)
        assert got == QMessageBox.StandardButton.Yes, got
        close_modal_soon(QMessageBox.StandardButton.Ok, seen)
        got = pt.warning(None, "Title", HOSTILE)
        assert got == QMessageBox.StandardButton.Ok, got
    assert seen[1]["qt_msgbox_label"] == (Qt.TextFormat.PlainText, HOSTILE), seen
    assert o.count == 0, f"{o.count} open(s) of the <img> target"


@check("safe_text_browser_loads_nothing_and_opens_only_https")
def _():
    from waveshed.gui import plain_text as pt
    # (Qt's markdown import drops what follows a raw HTML block, so the
    # links come first.)
    md = (f"# Aether engine EULA\n\n**Version:** 1.2\n\n"
          "See [the site](https://waveshed.io/legal) or "
          f"[this share](file://127.0.0.1/share/x).\n\n![x]({SRC})\n\n"
          f"{HOSTILE}\n")
    with Opens() as o:
        b = pt.SafeTextBrowser()
        b.setMarkdown(md)
        show(b)
    assert o.count == 0, f"{o.count} open(s) of the <img> target"
    html = b.document().toHtml()
    assert "Aether engine EULA" in b.toPlainText()
    assert "font-weight" in html or "<h1" in html, "formatting lost"
    assert 'href="https://waveshed.io/legal"' in html, html[-800:]
    assert not b.openLinks() and not b.openExternalLinks()
    opened = []
    with mock.patch.object(pt.QDesktopServices, "openUrl",
                           side_effect=lambda u: opened.append(u.toString())
                           or True):
        for url in ("https://waveshed.io/legal", "file://127.0.0.1/share/x",
                    "//127.0.0.1/share/x", "\\\\127.0.0.1\\share\\x",
                    "http://waveshed.io/"):
            b.anchorClicked.emit(QtCore.QUrl(url))
    assert opened == ["https://waveshed.io/legal"], opened


@check("safe_text_browser_keeps_no_image_object")
def _():
    # Painting an image at 125 %+ display scaling makes Qt call
    # QFile::exists("<src>@2x.png") BEFORE loadResource (strace, Qt 5.15,
    # QT_SCALE_FACTOR=2) — an SMB connection on Windows that inotify cannot
    # see. So the pin is that no image object is left to paint; a plain
    # browser keeps one (control).
    from waveshed.gui import plain_text as pt
    md = f"# EULA\n\n![x]({SRC})\n\n| a |\n|---|\n| ![y]({SRC}) |\n"
    html = f"<p>x</p>{HOSTILE}<table><tr><td>{HOSTILE}</td></tr></table>"
    control = QtWidgets.QTextBrowser()
    control.setMarkdown(md)
    assert "\ufffc" in control.toPlainText(), "control: no image object"
    for setter, text in (("setMarkdown", md), ("setHtml", html)):
        b = pt.SafeTextBrowser()
        getattr(b, setter)(text)
        assert "\ufffc" not in b.toPlainText(), f"{setter}: image object left"
        assert b.toPlainText().strip(), f"{setter}: text lost"


@check("progress_dialog_label_is_plain_and_keeps_alignment")
def _():
    from waveshed.gui import plain_text as pt
    text = f"Contouring {HOSTILE} (1/2)…"     # a layer name on the first line
    with Opens() as o:
        raw = QtWidgets.QProgressDialog("x", "Cancel", 0, 10)
        raw.setLabelText(text)
        show(raw)
    assert o.count > 0, "control: the probe saw no open"
    with Opens() as o:
        dlg = pt.set_plain_progress(QtWidgets.QProgressDialog("x", "Cancel", 0, 10))
        dlg.setLabelText(text)
        show(dlg)
    assert o.count == 0, f"{o.count} open(s) of the <img> target"
    label = dlg.findChild(QLabel)
    assert label.textFormat() == Qt.TextFormat.PlainText
    assert label.text() == text
    assert label.alignment() == raw.findChild(QLabel).alignment()
    raw.close()
    dlg.close()


# -- the real sinks ------------------------------------------------------------

@check("run_error_box_is_plain")
def _():
    from waveshed.gui import engine_notices as en
    seen = []
    with Opens() as o:
        close_modal_soon(None, seen)
        en.show_run_error(None, "Analysis Failed",
                          f"{HOSTILE} could not be read.")
    assert o.count == 0, f"{o.count} open(s) of the <img> target"
    assert seen and seen[1]["qt_msgbox_label"][0] == Qt.TextFormat.PlainText, seen


@check("eula_consent_dialog_loads_nothing")
def _():
    from waveshed.gui import settings_dialog as sd
    from waveshed.gui import plain_text as pt
    md = (f"# Aether engine EULA\n\n**Version:** {HOSTILE}\n\n![x]({SRC})\n\n"
          f"{HOSTILE}\n\n[terms](https://waveshed.io/legal)\n")
    seen = {}

    def fake_exec(dlg):
        show(dlg)
        seen["browsers"] = dlg.findChildren(QtWidgets.QTextBrowser)
        seen["labels"] = [(lb.textFormat(), lb.text())
                          for lb in dlg.findChildren(QLabel)]
        return QtWidgets.QDialog.DialogCode.Rejected

    with Opens() as o, mock.patch.object(sd.QDialog, "exec", fake_exec):
        ok = sd.SettingsDialog._confirm_engine_download(
            None, HOSTILE, "file://127.0.0.1/share/eula.md", md)
    assert ok is False
    assert o.count == 0, f"{o.count} open(s) of the <img> target"
    assert seen["browsers"] and all(isinstance(b, pt.SafeTextBrowser)
                                    for b in seen["browsers"]), seen
    texts = " ".join(t for _f, t in seen["labels"])
    assert "file://" not in texts, "a non-https EULA link was offered"
    assert HOSTILE not in texts or all(
        f == Qt.TextFormat.PlainText for f, t in seen["labels"] if HOSTILE in t)


@check("load_sites_dialog_csv_header_opens_nothing")
def _():
    from waveshed.gui import site_io_dialog as sid
    path = os.path.join(OUT, "hostile.csv")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(f'"{HOSTILE.replace(chr(34), chr(34) * 2)}";name\n1;a\n')
    iface = mock.MagicMock()
    seen = []
    with Opens() as o:
        dlg = sid.LoadSitesDialog(iface, [])
        show(dlg)
        dlg.radio_file.setChecked(True)
        dlg.line_file.setText(path)
        dlg._on_file_changed()
        show(dlg)
        shown = dlg.lbl_source.text()
        close_modal_soon(None, seen)
        dlg._on_accept()                      # the error box, too
    assert o.count == 0, f"{o.count} open(s) of the <img> target"
    assert HOSTILE in shown, shown            # the header is shown literally
    assert dlg.lbl_source.textFormat() == Qt.TextFormat.PlainText
    assert seen and seen[1]["qt_msgbox_label"][0] == Qt.TextFormat.PlainText, seen


@check("layer_picker_notice_is_escaped")
def _():
    from waveshed.gui import layer_picker as lp
    iface = mock.MagicMock()
    anchor = QtWidgets.QPushButton("x")
    show(anchor)
    with Opens() as o:
        lp.notify(iface, anchor, f"{HOSTILE} is not a raster layer")
        pushed = iface.messageBar.return_value.pushWarning.call_args[0][1]
        show(QLabel(pushed))  # what a rich-text sink makes of it
    assert "<img" not in pushed and "&lt;img" in pushed, pushed
    assert o.count == 0, f"{o.count} open(s) of the <img> target"


APP.exitQgis()
shutil.rmtree(PROBE_DIR, ignore_errors=True)
print("DONE", "FAILED=" + ",".join(FAILED))
sys.exit(1 if FAILED else 0)
