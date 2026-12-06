"""Remembered "Output Dir" fields for the Site Analysis and P2P tabs.

The main dialog is deleted on close and rebuilt on every open, so a path held
only in the line edit is lost with the dialog: the field jumped back to the
temp default every time. Each tab now reads its folder from ``QgsSettings`` on
construction and writes it back whenever the user commits one (Browse,
finishing an edit, or starting a run with it).
"""

from __future__ import annotations

import os
import tempfile
from typing import Any

from qgis.core import QgsSettings

from ..core import private_dirs

#: QgsSettings keys, one per tab (the two tabs keep separate folders).
SITE_OUTPUT_DIR_KEY = "waveshed/site_output_dir"
P2P_OUTPUT_DIR_KEY = "waveshed/p2p_output_dir"


#: Name of the default output folder under the system temp directory.
DEFAULT_OUTPUT_DIRNAME = "aether_output"


def _names_the_default(value: str) -> bool:
    """*value* is a spelling of the default folder: the plain
    ``<temp>/aether_output`` (plugins up to 0.4.4 saved it into the settings
    on every run), or a private ``<temp>/aether_output-…`` stand-in a run
    saved the same way. Neither is a folder the user chose, and after a
    reboot both are names anybody may have made first."""
    head, tail = os.path.split(os.path.normpath(value))
    temp = os.path.normpath(tempfile.gettempdir())
    if os.path.normcase(head) != os.path.normcase(temp):
        return False
    return (os.path.normcase(tail) == os.path.normcase(DEFAULT_OUTPUT_DIRNAME)
            or tail.startswith(DEFAULT_OUTPUT_DIRNAME + "-"))


def default_output_dir() -> str:
    """The fallback folder: ``aether_output`` in the system temp directory —
    the plain path on Windows and wherever that folder is ours
    (``private_dirs.user_temp_dir``: on POSIX a folder another user created
    or a symlink is not used, a private ``aether_output-…`` folder is)."""
    return private_dirs.user_temp_dir(DEFAULT_OUTPUT_DIRNAME)


def load_output_dir(key: str) -> str:
    """The remembered folder for *key*, or the temp default when unset/empty.

    A remembered value that IS the default (:func:`_names_the_default`)
    goes through :func:`default_output_dir` again, so that folder is used
    only while it is still ours."""
    value = str(QgsSettings().value(key, "") or "").strip()
    if value and _names_the_default(value):
        return default_output_dir()
    return value or default_output_dir()


def save_output_dir(key: str, path: str) -> None:
    """Remember *path* under *key*; a blank path is ignored (keeps the last one)."""
    path = (path or "").strip()
    if path:
        QgsSettings().setValue(key, path)


def bind_output_dir(line_edit: Any, key: str) -> None:
    """Fill *line_edit* from settings and save it whenever an edit is finished."""
    line_edit.setText(load_output_dir(key))
    line_edit.editingFinished.connect(
        lambda: save_output_dir(key, line_edit.text())
    )
