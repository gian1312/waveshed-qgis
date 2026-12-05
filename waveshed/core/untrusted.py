"""Guards for text and URLs that come from outside the user's own typing.

On Windows, opening a UNC location (``\\\\host\\share``, ``file://host/share``,
or ``//host/share`` resolved as a local path) makes the OS authenticate to
that host by itself and send the user's NTLM credentials. Two plugin paths
could be steered there by remote or file-borne data:

* a URL from remote data handed to a fetcher that also speaks ``file:``
  (``urllib``, the Qt network stack) — :func:`is_https_url` /
  :func:`require_https` let only ``https://`` through;
* untrusted text shown in a Qt rich-text sink (a ``QLabel`` or
  ``QMessageBox`` in AutoText, a tooltip, the QGIS message bar, a
  ``QTextBrowser``), where ``<img src="//host/share/x.png">`` is loaded as a
  resource — :func:`html_text` escapes it where the sink needs its own
  markup; elsewhere the widget is switched to ``Qt.TextFormat.PlainText``
  (``gui/plain_text.py``).

Pure standard library: imported by core modules and tests without Qt.
"""

from __future__ import annotations

import html
import urllib.parse
from typing import Sequence

#: The only scheme a URL taken from remote data may be fetched or opened with.
HTTPS_ONLY: Sequence[str] = ("https",)


def is_https_url(url: object, schemes: Sequence[str] = HTTPS_ONLY) -> bool:
    """True when *url* is an absolute URL with a host whose scheme is in
    *schemes* (``https`` unless a caller says otherwise).

    ``file:``, scheme-relative ``//host/share``, UNC paths, ``ftp:`` and
    anything unparsable are refused.
    """
    if not isinstance(url, str) or not url:
        return False
    try:
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname
    except ValueError:
        return False
    return (parts.scheme.lower() in tuple(s.lower() for s in schemes)
            and bool(host))


def require_https(url: object, what: str,
                  schemes: Sequence[str] = HTTPS_ONLY) -> str:
    """*url* unchanged when :func:`is_https_url`; otherwise ``ValueError``
    naming *what* (e.g. "the EULA URL") and the refused value."""
    if is_https_url(url, schemes):
        return str(url)
    shown = str(url)
    if len(shown) > 200:
        shown = shown[:200] + "…"
    raise ValueError(f"{what} is not an https:// URL and was refused: {shown}")


def html_text(value: object) -> str:
    """*value* as text safe to put inside Qt rich text (``& < > " '``
    escaped), so it shows literally and loads nothing."""
    return html.escape(str(value), quote=True)


__all__ = ["HTTPS_ONLY", "is_https_url", "require_https", "html_text"]
