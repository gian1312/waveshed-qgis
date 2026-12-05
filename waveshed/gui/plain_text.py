"""Qt sinks for text the user did not type (see ``core/untrusted.py``).

Qt shows a string as rich text whenever it *looks* like HTML (QLabel and
QMessageBox default to ``AutoText``; tooltips and the QGIS message bar
always may), and rich text loads ``<img src=…>`` resources on its own — on
Windows a ``//host/share/x.png`` source is an SMB connection that sends the
user's NTLM credentials. CSV headers, layer names, file names, engine output
and remote documents reach such widgets, so they go through here:

* :func:`warning` / :func:`critical` / :func:`information` / :func:`question`
  — drop-in for the ``QMessageBox`` static helpers, text shown as plain text;
* :func:`plain_label` / :func:`set_plain` — a QLabel in ``PlainText``;
* :func:`set_plain_progress` — a QProgressDialog's label in ``PlainText``;
* :func:`rich_escaped` — untrusted text for a sink that is always rich
  (tooltip, message bar): escaped, line breaks kept;
* :class:`PlainTextLog` — a log whose ``append`` stays plain text;
* :class:`SafeTextBrowser` — loads no resource at all and opens only
  ``https://`` links, through the OS browser (the EULA).
"""

from __future__ import annotations

import contextlib
from typing import Any, Optional

from qgis.PyQt.QtCore import Qt, QUrl
from qgis.PyQt.QtGui import QDesktopServices
from qgis.PyQt.QtWidgets import QLabel, QMessageBox, QPlainTextEdit, QTextBrowser

from ..core.untrusted import html_text, is_https_url


def _box(parent: Any, icon: Any, title: str, text: str, buttons: Any,
         default: Any) -> Any:
    box = QMessageBox(parent)
    box.setIcon(icon)
    box.setWindowTitle(str(title))
    box.setTextFormat(Qt.TextFormat.PlainText)
    box.setText(str(text))
    box.setStandardButtons(buttons)
    if default is not None:
        box.setDefaultButton(default)
    box.exec()
    clicked = box.clickedButton()
    if clicked is None:
        return QMessageBox.StandardButton.NoButton
    return box.standardButton(clicked)


def warning(parent: Any, title: str, text: str, buttons: Any = None,
            default: Any = None) -> Any:
    """``QMessageBox.warning`` with *text* shown as plain text; returns the
    ``StandardButton`` clicked like the static helper."""
    return _box(parent, QMessageBox.Icon.Warning, title, text,
                buttons if buttons is not None else QMessageBox.StandardButton.Ok,
                default)


def critical(parent: Any, title: str, text: str, buttons: Any = None,
             default: Any = None) -> Any:
    """``QMessageBox.critical``, *text* as plain text."""
    return _box(parent, QMessageBox.Icon.Critical, title, text,
                buttons if buttons is not None else QMessageBox.StandardButton.Ok,
                default)


def information(parent: Any, title: str, text: str, buttons: Any = None,
                default: Any = None) -> Any:
    """``QMessageBox.information``, *text* as plain text."""
    return _box(parent, QMessageBox.Icon.Information, title, text,
                buttons if buttons is not None else QMessageBox.StandardButton.Ok,
                default)


def question(parent: Any, title: str, text: str, buttons: Any = None,
             default: Any = None) -> Any:
    """``QMessageBox.question`` (Yes | No unless *buttons*), *text* as plain
    text."""
    if buttons is None:
        buttons = (QMessageBox.StandardButton.Yes
                   | QMessageBox.StandardButton.No)
    return _box(parent, QMessageBox.Icon.Question, title, text, buttons,
                default)


def set_plain(label: Any) -> Any:
    """Switch *label* (QLabel / QMessageBox) to plain text; returns it."""
    label.setTextFormat(Qt.TextFormat.PlainText)
    return label


def set_plain_box(box: Any) -> Any:
    """A QMessageBox with its text AND informative text in plain text. Call
    after ``setInformativeText``: Qt keeps the informative label in AutoText
    whatever ``setTextFormat`` says (measured, Qt 5.15)."""
    box.setTextFormat(Qt.TextFormat.PlainText)
    with contextlib.suppress(Exception):  # no informative label (or a stub)
        label = box.findChild(QLabel, "qt_msgbox_informativelabel")
        if label is not None:
            label.setTextFormat(Qt.TextFormat.PlainText)
    return box


def set_plain_progress(dialog: Any) -> Any:
    """A QProgressDialog whose label (file and layer names) shows its text
    literally. Qt's own label is kept, so it keeps the style's alignment;
    returns *dialog*."""
    label = dialog.findChild(QLabel)
    if label is not None:
        label.setTextFormat(Qt.TextFormat.PlainText)
    return dialog


def plain_label(text: str = "", parent: Any = None) -> Any:
    """A QLabel that shows *text* literally, whatever it contains."""
    label = QLabel(parent)
    set_plain(label)
    label.setText(str(text))
    return label


def rich_escaped(text: object) -> str:
    """*text* for a sink that renders rich text (a tooltip, the QGIS message
    bar): HTML-escaped, line breaks kept, wrapped in ``<qt>`` so Qt never
    falls back to plain text and shows the entities."""
    return "<qt>" + html_text(text).replace("\n", "<br>") + "</qt>"


def open_https_link(url: Any) -> bool:
    """Open *url* (QUrl or str) in the OS browser when it is ``https://``;
    anything else (``file:``, ``//host/share``, relative) is ignored.
    True when it was handed to the OS."""
    text = url.toString() if hasattr(url, "toString") else str(url)
    if not is_https_url(text):
        return False
    return bool(QDesktopServices.openUrl(QUrl(text)))


class PlainTextLog(QPlainTextEdit):
    """A read-only log whose :meth:`append` never turns a line into rich
    text (``QTextEdit.append`` does whenever the line looks like HTML)."""

    def append(self, text: object) -> None:
        self.appendPlainText(str(text))


#: Every embedded object (an image) is this one character of the document.
_OBJECT_CHAR = "\ufffc"


class SafeTextBrowser(QTextBrowser):
    """A QTextBrowser for remote documents: no resource is ever loaded and
    a clicked link is opened only when it is ``https://``, by the OS
    browser; the browser itself never navigates.

    Images are removed from the document as it is set
    (:meth:`setMarkdown`, :meth:`setHtml` — use no other way in): painting
    an image on a scaled display (125 % and up) makes Qt look for
    ``<src>@2x.png`` with ``QFile::exists`` before it asks
    :meth:`loadResource` — for ``//host/share/x.png`` an SMB connection on
    Windows (measured with strace, Qt 5.15, ``QT_SCALE_FACTOR=2``:
    ``access("//…/x@2x.png")``; none at scale 1). Everything else a
    document can ask for (background images, style sheets) goes through
    :meth:`loadResource`, which answers one transparent pixel, so the
    document never falls back to reading the file itself."""

    def __init__(self, parent: Any = None) -> None:
        super().__init__(parent)
        self.setOpenLinks(False)
        self.setOpenExternalLinks(False)
        self.anchorClicked.connect(open_https_link)

    def setMarkdown(self, text: str) -> None:  # noqa: N802 — Qt override
        """Markdown where Qt has it (5.14+), else plain text; images
        removed."""
        base = getattr(super(), "setMarkdown", None)
        if base is None:  # Qt < 5.14 (QGIS 3.28 on Ubuntu 20.04)
            self.setPlainText(str(text))
            return
        base(text)
        self._drop_images()

    def setHtml(self, text: str) -> None:  # noqa: N802 — Qt override
        """HTML, images removed."""
        super().setHtml(text)
        self._drop_images()

    def _drop_images(self) -> None:
        doc = self.document()
        cursor = doc.find(_OBJECT_CHAR, 0)
        while not cursor.isNull():
            if cursor.charFormat().isImageFormat():
                cursor.removeSelectedText()
            cursor = doc.find(_OBJECT_CHAR, cursor)

    def loadResource(self, _type: Any, _name: Any) -> Optional[Any]:  # noqa: N802 — Qt override
        # Measured with PyQt5 5.15 (tests/_untrusted_text_real_check.py pins
        # the result): None / an empty variant makes QTextDocument read the
        # URL from disk itself, and bytes that are no image make the image
        # handler call
        # QImage.load(<src>) directly — both open //host/share/x.png, a UNC
        # path on Windows. Only a valid image stops both: one transparent
        # pixel, for every resource type (a non-image resource takes it as
        # an empty value).
        from qgis.PyQt.QtGui import QImage
        image = QImage(1, 1, QImage.Format.Format_ARGB32)
        image.fill(Qt.GlobalColor.transparent)
        return image


__all__ = ["warning", "critical", "information", "question", "set_plain",
           "set_plain_box", "set_plain_progress",
           "plain_label", "rich_escaped", "open_https_link",
           "PlainTextLog", "SafeTextBrowser"]
