"""Searchable layer pickers and the "Use selected layer" button.

In a big project a flat combo of bare layer names is useless: the order is
arbitrary, two layers called "dem" cannot be told apart and the groups the
user built are gone. This module gives the three layer pickers (the DEM combo
of the 360° and P2P tabs, the Map Converter's "Add Layer" combo):

* a **type-to-filter popup** in place of the combo's own list: the project's
  LAYER TREE (groups kept, only eligible layers, empty groups hidden), the
  local terrain folders of the DEM combos first in their own section, a
  filter line that matches layer and group names case-insensitively (every
  word must match), Enter picks the first match, Esc closes. The combo stays
  the model of record — same items, same indices — so everything that reads
  ``currentIndex()`` / ``currentText()`` / ``currentLayer()`` keeps working;
  only ``showPopup`` is replaced (:class:`LayerPickerCombo`,
  :class:`LayerPickerMapCombo`);
* the **"Use selected layer"** button: the layer selected in the QGIS Layers
  panel (:func:`selected_layer`) is picked, or the user is told why it cannot
  be (:func:`notify`) — never silently ignored.

The tree walk, the filter, the labels and the eligibility messages are plain
functions (no Qt), so the stub tests drive them directly.
"""

from __future__ import annotations

import contextlib
import dataclasses
from typing import Any, Callable, Iterable, List, Optional, Sequence, Tuple

from qgis.PyQt.QtCore import QEvent, Qt
from qgis.PyQt.QtWidgets import (
    QComboBox,
    QFrame,
    QLabel,
    QLineEdit,
    QToolButton,
    QToolTip,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
)
from qgis.core import QgsProject
from qgis.gui import QgsMapLayerComboBox

from .plain_text import rich_escaped

#: The "Use selected layer" button beside each picker.
SELECTED_BUTTON_TEXT = "◎ Selected"
SELECTED_BUTTON_TOOLTIP = "Use the layer selected in the QGIS Layers panel"

#: Heading of the DEM popup's folder section.
FOLDER_SECTION = "Local terrain folders"
#: Group path shown for a layer at the top of the layer tree.
TOP_LEVEL = "top level"
#: Placeholder of the popup's filter line.
FILTER_PLACEHOLDER = "Type to filter by layer or group name…"

#: Kinds of :class:`PickerEntry`.
KIND_FOLDER = "folder"
KIND_LAYER = "layer"

NO_SELECTION_MESSAGE = "No layer is selected in the QGIS Layers panel."


@dataclasses.dataclass
class PickerEntry:
    """One pickable row: a local terrain folder or a project layer.

    ``index`` is the entry's combo index (DEM combos; -1 where the combo
    finds the layer itself), ``group_path`` the names of the layer-tree
    groups above the layer, outermost first."""

    kind: str
    name: str
    label: str = ""
    group_path: Tuple[str, ...] = ()
    layer: Any = None
    path: str = ""
    tooltip: str = ""
    index: int = -1


# ---------------------------------------------------------------------------
# The layer tree → entries
# ---------------------------------------------------------------------------

def _is_layer_node(node: Any) -> bool:
    """A ``QgsLayerTreeLayer`` (it has a layer id), duck-typed."""
    return callable(getattr(node, "layerId", None))


def _children(node: Any) -> list:
    try:
        return list(node.children())
    except Exception:  # noqa: BLE001 — a stub / deleted node has none
        return []


def _layer_id(layer: Any) -> Optional[str]:
    try:
        return str(layer.id())
    except Exception:  # noqa: BLE001 — a deleted layer has no id
        return None


def _walk_tree(node: Any, path: Tuple[str, ...], out: list) -> None:
    """Append (layer, group path) for every layer node under *node*, in tree
    order (depth first, as the Layers panel shows them)."""
    for child in _children(node):
        if _is_layer_node(child):
            layer = None
            with contextlib.suppress(Exception):  # a broken node: skipped
                layer = child.layer()
            if layer is not None:
                out.append((layer, path))
        else:
            name = ""
            with contextlib.suppress(Exception):  # unnamed group: blank name
                name = str(child.name() or "")
            _walk_tree(child, path + (name,), out)


def project_layers(project: Any) -> List[Tuple[Any, Tuple[str, ...]]]:
    """Every layer of *project* with its group path, in layer-tree order;
    layers the tree does not show (added with ``addToLegend=False``) follow
    at the top level, in ``mapLayers()`` order. A project without a layer
    tree (tests, a stub) gives ``mapLayers()`` order."""
    walked: list = []
    root = None
    with contextlib.suppress(Exception):  # no layer tree: mapLayers only
        root = project.layerTreeRoot()
    if root is not None:
        _walk_tree(root, (), walked)
    seen = set()
    out = []
    for layer, path in walked:
        key = _layer_id(layer) or str(id(layer))
        if key not in seen:
            seen.add(key)
            out.append((layer, path))
    try:
        loose = list(project.mapLayers().values())
    except Exception:  # noqa: BLE001 — no project layers at all
        loose = []
    for layer in loose:
        key = _layer_id(layer) or str(id(layer))
        if key not in seen:
            seen.add(key)
            out.append((layer, ()))
    return out


def _layer_name(layer: Any) -> str:
    try:
        return str(layer.name())
    except Exception:  # noqa: BLE001
        return ""


def layer_entries(project: Any, accept: Callable[[Any], bool]) -> List[PickerEntry]:
    """The eligible layers of *project* (``accept(layer)`` true) as entries,
    in layer-tree order, with disambiguated labels and tooltips."""
    entries = []
    for layer, path in project_layers(project):
        try:
            ok = accept(layer)
        except Exception:  # noqa: BLE001 — a deleted layer is not eligible
            ok = False
        if ok:
            entries.append(PickerEntry(
                kind=KIND_LAYER, name=_layer_name(layer), group_path=path,
                layer=layer, tooltip=layer_tooltip(layer, path)))
    disambiguate(entries)
    return entries


def folder_entries(paths: Iterable[str], label: Callable[[str], str]) -> List[PickerEntry]:
    """Entries for local terrain folders, labelled like their combo items."""
    return [PickerEntry(kind=KIND_FOLDER, name=p, label=label(p), path=p,
                        tooltip=f"Local terrain folder\n{p}")
            for p in paths]


def group_text(path: Sequence[str]) -> str:
    """A group path as the user reads it ("Terrain/Swiss"), or "top level"."""
    return "/".join(path) if path else TOP_LEVEL


def disambiguate(entries: List[PickerEntry]) -> None:
    """Set each layer entry's label: its name when unique, else
    "name — group/path"; names that still collide (same name in the same
    group) get " (2)", " (3)" … in tree order."""
    counts: dict = {}
    for e in entries:
        counts[e.name] = counts.get(e.name, 0) + 1
    for e in entries:
        if e.kind != KIND_LAYER:
            continue
        e.label = e.name if counts[e.name] == 1 else (
            f"{e.name} — {group_text(e.group_path)}")
    seen: dict = {}
    for e in entries:
        if e.kind != KIND_LAYER:
            continue
        n = seen.get(e.label, 0) + 1
        seen[e.label] = n
        if n > 1:
            e.label = f"{e.label} ({n})"


def layer_tooltip(layer: Any, path: Sequence[str]) -> str:
    """Group path, CRS, pixel size (rasters) and source of *layer*."""
    lines = [_layer_name(layer), f"Group: {group_text(path)}"]
    with contextlib.suppress(Exception):  # no CRS: line left out
        authid = layer.crs().authid()
        if authid:
            lines.append(f"CRS: {authid}")
    with contextlib.suppress(Exception):  # not a raster: no pixel size
        px, py = layer.rasterUnitsPerPixelX(), layer.rasterUnitsPerPixelY()
        if px and py:
            lines.append(f"Pixel size: {float(px):.6g} × {float(py):.6g}")
    source = ""
    with contextlib.suppress(Exception):  # publicSource hides credentials
        source = str(layer.publicSource() or "")
    if source:
        lines.append(f"Source: {source}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Filter + tree shape (pure)
# ---------------------------------------------------------------------------

def _haystack(entry: PickerEntry) -> str:
    return " / ".join(tuple(entry.group_path) + (entry.name, entry.label)).lower()


def filter_entries(entries: Sequence[PickerEntry], text: str) -> List[PickerEntry]:
    """The entries whose name or group path contains every word of *text*
    (case-insensitive), in their order; blank text keeps all."""
    words = (text or "").lower().split()
    if not words:
        return list(entries)
    return [e for e in entries if all(w in _haystack(e) for w in words)]


@dataclasses.dataclass
class TreeNode:
    """A row of the popup: a section/group heading (``entry`` None) or a
    pickable entry."""

    text: str
    entry: Optional[PickerEntry] = None
    children: List["TreeNode"] = dataclasses.field(default_factory=list)


def build_tree(entries: Sequence[PickerEntry]) -> List[TreeNode]:
    """The popup's rows for *entries*: the folders under one
    :data:`FOLDER_SECTION` heading first (when there are any), then the
    layers in their groups. Only groups holding an entry appear, so a
    filtered-out or empty group is hidden; order is the entries' order."""
    roots: List[TreeNode] = []
    folders = [e for e in entries if e.kind == KIND_FOLDER]
    if folders:
        roots.append(TreeNode(FOLDER_SECTION, children=[
            TreeNode(e.path or e.name, e) for e in folders]))
    groups: dict = {}
    for e in entries:
        if e.kind == KIND_FOLDER:
            continue
        siblings = roots
        for depth in range(len(e.group_path)):
            key = tuple(e.group_path[:depth + 1])
            node = groups.get(key)
            if node is None:
                node = TreeNode(e.group_path[depth] or "(unnamed group)")
                groups[key] = node
                siblings.append(node)
            siblings = node.children
        siblings.append(TreeNode(e.name, e))
    return roots


# ---------------------------------------------------------------------------
# "Use selected layer"
# ---------------------------------------------------------------------------

def selected_layer(iface: Any) -> Any:
    """The layer selected in the QGIS Layers panel: the active layer, else
    the first of the tree view's selected layers, else None."""
    layer = None
    with contextlib.suppress(Exception):  # no interface: nothing selected
        layer = iface.activeLayer()
    if layer is not None:
        return layer
    with contextlib.suppress(Exception):  # no tree view: nothing selected
        chosen = list(iface.layerTreeView().selectedLayers())
        if chosen:
            return chosen[0]
    return None


def dem_layer_problem(layer: Any, raster_cls: type,
                      hidden: Callable[[Any], bool]) -> Optional[str]:
    """Why *layer* cannot be the DEM (None when it can)."""
    if layer is None:
        return NO_SELECTION_MESSAGE
    name = _layer_name(layer)
    if not isinstance(layer, raster_cls):
        return (f"“{name}” is not a raster layer — the DEM must be an "
                f"elevation raster.")
    if hidden(layer):
        return (f"“{name}” is a Waveshed result layer (coverage / P2P), not "
                f"terrain — it is not offered as a DEM.")
    return None


def entry_index(entries: Sequence[Any], layer: Any) -> int:
    """Index of *layer* (same object or same layer id) in a DEM combo's
    parallel list (folder paths and layers), else -1."""
    wanted = _layer_id(layer)
    for i, entry in enumerate(entries):
        if isinstance(entry, str):
            continue
        if entry is layer or (wanted is not None and _layer_id(entry) == wanted):
            return i
    return -1


def use_selected_dem(iface: Any, combo: Any, entries_of: Callable[[], list],
                     refill: Callable[[], None], raster_cls: type,
                     hidden: Callable[[Any], bool]) -> Optional[str]:
    """The DEM tabs' "Use selected layer": select the Layers-panel layer in
    *combo* and return None, or return why not. ``entries_of()`` reads the
    tab's current parallel list; a layer not listed yet (the list is filled
    on project signals) gets one *refill* before giving up."""
    layer = selected_layer(iface)
    problem = dem_layer_problem(layer, raster_cls, hidden)
    if problem:
        return problem
    idx = entry_index(entries_of(), layer)
    if idx < 0:
        refill()
        idx = entry_index(entries_of(), layer)
    if idx < 0:
        return f"“{_layer_name(layer)}” is not in the DEM list."
    combo.setCurrentIndex(idx)
    return None


def map_combo_layers(combo: Any) -> list:
    """The layers a ``QgsMapLayerComboBox`` offers (its filters applied),
    without the empty row."""
    out = []
    try:
        count = int(combo.count())
    except Exception:  # noqa: BLE001
        return out
    for i in range(count):
        layer = None
        with contextlib.suppress(Exception):  # empty row / no layer(i)
            layer = combo.layer(i)
        if layer is not None:
            out.append(layer)
    return out


def use_selected_map_layer(iface: Any, combo: Any) -> Optional[str]:
    """The Map Converter's "Use selected layer": set *combo* to the
    Layers-panel layer and return None, or return why not (only layers the
    combo's own filters offer are taken)."""
    layer = selected_layer(iface)
    if layer is None:
        return NO_SELECTION_MESSAGE
    if entry_index(map_combo_layers(combo), layer) < 0:
        return (f"“{_layer_name(layer)}” cannot be added here — the Map "
                f"Converter takes raster (DEM) and vector (buildings) "
                f"layers only.")
    combo.setLayer(layer)
    return None


def make_selected_button(parent: Any = None) -> Any:
    """The small "Use selected layer" tool button."""
    btn = QToolButton(parent)
    btn.setText(SELECTED_BUTTON_TEXT)
    btn.setToolTip(SELECTED_BUTTON_TOOLTIP)
    return btn


def notify(iface: Any, anchor: Any, text: str) -> None:
    """Tell the user *text*: in the QGIS message bar, and as a tooltip at
    *anchor* (the button) — the plugin dialog often covers the main window's
    message bar."""
    # Both sinks render HTML and *text* names layers: escaped.
    shown = rich_escaped(text)
    with contextlib.suppress(Exception):  # no interface (tests): bar skipped
        iface.messageBar().pushWarning("Waveshed", shown)
    with contextlib.suppress(Exception):  # no live widget: tooltip skipped
        QToolTip.showText(anchor.mapToGlobal(anchor.rect().bottomLeft()),
                          shown, anchor)


def set_picker_entries(combo: Any, entries: List[PickerEntry]) -> None:
    """Hand *entries* (parallel to the combo's items) to a
    :class:`LayerPickerCombo`; any other combo is left alone."""
    for i, e in enumerate(entries):
        e.index = i
    setter = getattr(type(combo), "set_picker_entries", None)
    if callable(setter):
        setter(combo, entries)


# ---------------------------------------------------------------------------
# The popup
# ---------------------------------------------------------------------------

class _PickerPopup(QFrame):
    """Filter line + tree, shown as a popup under a picker combo."""

    def __init__(self, combo: Any, entries: List[PickerEntry],
                 current: Optional[PickerEntry],
                 choose: Callable[[PickerEntry], None]) -> None:
        super().__init__(combo, Qt.WindowType.Popup)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setFrameShape(QFrame.Shape.StyledPanel)
        self._entries = entries
        self._current = current
        self._choose = choose
        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.setSpacing(3)
        self.filter = QLineEdit(self)
        self.filter.setPlaceholderText(FILTER_PLACEHOLDER)
        self.filter.setClearButtonEnabled(True)
        layout.addWidget(self.filter)
        self.tree = QTreeWidget(self)
        self.tree.setHeaderHidden(True)
        self.tree.setColumnCount(1)
        self.tree.setUniformRowHeights(True)
        layout.addWidget(self.tree, 1)
        self.count = QLabel(self)
        self.count.setStyleSheet("color: gray; font-size: 11px;")
        layout.addWidget(self.count)
        self.filter.textChanged.connect(self._rebuild)
        self.filter.installEventFilter(self)
        self.tree.itemActivated.connect(self._on_item)
        self.tree.itemClicked.connect(self._on_item)
        self._matches: List[PickerEntry] = []
        self._rebuild("")

    # -- content --------------------------------------------------------

    def _add_nodes(self, parent: Any, nodes: List[TreeNode]) -> None:
        for node in nodes:
            item = QTreeWidgetItem([node.text])
            if node.entry is None:
                font = item.font(0)
                font.setBold(True)
                item.setFont(0, font)
                item.setFlags(Qt.ItemFlag.ItemIsEnabled)
            else:
                # Layer name and source: escaped (tooltips render HTML).
                item.setToolTip(0, rich_escaped(node.entry.tooltip))
            if parent is None:
                self.tree.addTopLevelItem(item)
            else:
                parent.addChild(item)
            self._items.append((item, node.entry))
            self._add_nodes(item, node.children)

    def _rebuild(self, text: str) -> None:
        self.tree.clear()
        self._items: list = []
        self._matches = filter_entries(self._entries, text)
        self._add_nodes(None, build_tree(self._matches))
        self.tree.expandAll()
        for item, entry in self._items:
            if entry is not None and entry is self._current:
                self.tree.setCurrentItem(item)
                self.tree.scrollToItem(item)
                break
        total = len(self._entries)
        self.count.setText(
            f"{len(self._matches)} of {total}" if text.strip()
            else f"{total} entries")

    # -- picking --------------------------------------------------------

    def _entry_of(self, item: Any) -> Optional[PickerEntry]:
        for it, entry in self._items:
            if it is item:
                return entry
        return None

    def _on_item(self, item: Any, _column: int = 0) -> None:
        entry = self._entry_of(item)
        if entry is not None:
            self._pick(entry)

    def _pick(self, entry: PickerEntry) -> None:
        self.close()
        self._choose(entry)

    def _first_selectable(self) -> Any:
        for item, entry in self._items:
            if entry is not None:
                return item
        return None

    def eventFilter(self, obj: Any, event: Any) -> bool:  # noqa: N802 — Qt
        if obj is self.filter and event.type() == QEvent.Type.KeyPress:
            key = event.key()
            if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                if self._matches:
                    self._pick(self._matches[0])
                return True
            if key == Qt.Key.Key_Escape:
                self.close()
                return True
            if key == Qt.Key.Key_Down:
                item = self._first_selectable()
                if item is not None:
                    self.tree.setCurrentItem(item)
                self.tree.setFocus()
                return True
        return super().eventFilter(obj, event)

    def keyPressEvent(self, event: Any) -> None:  # noqa: N802 — Qt
        if event.key() == Qt.Key.Key_Escape:
            self.close()
            return
        super().keyPressEvent(event)

    def place(self, combo: Any) -> None:
        """Show under *combo* (above it when the screen ends below)."""
        width = max(combo.width(), 380)
        height = 420
        pos = combo.mapToGlobal(combo.rect().bottomLeft())
        x, y = pos.x(), pos.y()
        with contextlib.suppress(Exception):  # Qt < 5.14: no screen()
            area = combo.screen().availableGeometry()
            if y + height > area.bottom():
                above = combo.mapToGlobal(combo.rect().topLeft()).y() - height
                y = max(area.top(), above)
            x = max(area.left(), min(x, area.right() - width))
        self.setGeometry(x, y, width, height)
        self.show()
        self.filter.setFocus()


class _PickerPopupMixin:
    """``showPopup`` → the searchable popup. The combo class supplies
    ``_popup_entries()``, ``_popup_current()`` and ``_popup_choose()``."""

    def showPopup(self) -> None:  # noqa: N802 — Qt override
        refresh = getattr(self, "_refresh", None)
        if callable(refresh):
            # Renames and group moves fire no layersAdded/Removed: re-read
            # the tree on every open (the tab's refill keeps the selection).
            refresh()
        entries = self._popup_entries()
        if not entries:
            super().showPopup()
            return
        old = getattr(self, "_picker_popup", None)
        if old is not None:
            with contextlib.suppress(RuntimeError):  # already deleted
                old.close()
        popup = _PickerPopup(self, entries, self._popup_current(entries),
                             self._popup_choose)
        self._picker_popup = popup
        popup.place(self)

    def hidePopup(self) -> None:  # noqa: N802 — Qt override
        popup = getattr(self, "_picker_popup", None)
        if popup is not None:
            with contextlib.suppress(RuntimeError):  # already deleted
                popup.close()
            self._picker_popup = None
        super().hidePopup()


class LayerPickerCombo(_PickerPopupMixin, QComboBox):
    """The DEM combo: a plain QComboBox (items, indices and signals
    unchanged) whose popup is the searchable tree of the entries the tab
    handed over with :func:`set_picker_entries`."""

    def set_refresh(self, refresh: Optional[Callable[[], None]]) -> None:
        """*refresh* (the tab's refill) runs before the popup opens."""
        self._refresh = refresh

    def set_picker_entries(self, entries: List[PickerEntry]) -> None:
        self._entries = list(entries)
        for e in self._entries:
            if e.tooltip and 0 <= e.index < self.count():
                self.setItemData(e.index, rich_escaped(e.tooltip),
                                 Qt.ItemDataRole.ToolTipRole)

    def _popup_entries(self) -> List[PickerEntry]:
        entries = getattr(self, "_entries", None) or []
        # Stale entries (items changed without a hand-over): plain list.
        if len(entries) != self.count():
            return []
        return entries

    def _popup_current(self, entries: List[PickerEntry]) -> Optional[PickerEntry]:
        idx = self.currentIndex()
        return entries[idx] if 0 <= idx < len(entries) else None

    def _popup_choose(self, entry: PickerEntry) -> None:
        self.setCurrentIndex(entry.index)


class LayerPickerMapCombo(_PickerPopupMixin, QgsMapLayerComboBox):
    """A ``QgsMapLayerComboBox`` with the searchable tree popup. The tree
    offers exactly the layers the combo's own filters keep
    (:func:`map_combo_layers`), so ``setFilters`` / excepted layers are
    honoured; picking calls ``setLayer``."""

    def _popup_entries(self) -> List[PickerEntry]:
        offered = {(_layer_id(layer) or str(id(layer)))
                   for layer in map_combo_layers(self)}
        if not offered:
            return []
        return layer_entries(
            QgsProject.instance(), lambda layer: (_layer_id(layer) or str(id(layer))) in offered)

    def _popup_current(self, entries: List[PickerEntry]) -> Optional[PickerEntry]:
        current = self.currentLayer()
        if current is None:
            return None
        idx = entry_index([e.layer for e in entries], current)
        return entries[idx] if idx >= 0 else None

    def _popup_choose(self, entry: PickerEntry) -> None:
        self.setLayer(entry.layer)
