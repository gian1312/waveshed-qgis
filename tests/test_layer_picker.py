"""The searchable layer pickers and the "◎ Selected" button.

``waveshed/gui/layer_picker.py``: the layer-tree walk, the filter, the popup's
tree shape, duplicate-name labels and "Use selected layer" are plain
functions, driven here against fake layer-tree nodes; the two DEM tabs'
``_populate_raster_layers`` / ``_on_use_selected_layer`` and the Map
Converter's ``_on_use_selected_layer`` run their real code on the conftest
stubs.
"""

import conftest  # noqa: F401 — installs QGIS/PyQt stubs into sys.modules

import unittest
from unittest import mock

from qgis.core import QgsRasterLayer, QgsSettings, QgsVectorLayer

import waveshed.gui.layer_picker as lp
import waveshed.gui.p2p_tab as p2p_mod
import waveshed.gui.site_analysis_tab as sa_mod
from waveshed.core.layer_utils import mark_aether_output
from waveshed.gui.map_converter_tab import MapConverterTab
from waveshed.gui.p2p_tab import P2PTab
from waveshed.gui.site_analysis_tab import SiteAnalysisTab


class _Props:
    """Custom properties, as ``layer_utils`` reads and stamps them."""

    def customProperty(self, key, default=None):
        return getattr(self, "_props", {}).get(key, default)

    def setCustomProperty(self, key, value):
        if not hasattr(self, "_props"):
            self._props = {}
        self._props[key] = value


class _Raster(_Props, QgsRasterLayer):
    def __init__(self, layer_id, name, crs="EPSG:2056", px=2.0,
                 source="/data/x.tif"):
        self._id, self._name, self._crs, self._px = layer_id, name, crs, px
        self._source = source

    def id(self):
        return self._id

    def name(self):
        return self._name

    def crs(self):
        return mock.Mock(authid=lambda: self._crs)

    def rasterUnitsPerPixelX(self):
        return self._px

    def rasterUnitsPerPixelY(self):
        return self._px

    def publicSource(self):
        return self._source


class _Vector(_Props, QgsVectorLayer):
    def __init__(self, layer_id, name):
        self._id, self._name = layer_id, name

    def id(self):
        return self._id

    def name(self):
        return self._name


class _LayerNode:
    """QgsLayerTreeLayer: has ``layerId`` and ``layer()``."""

    def __init__(self, layer):
        self._layer = layer

    def layerId(self):
        return self._layer.id()

    def layer(self):
        return self._layer


class _Group:
    def __init__(self, name, *children):
        self._name, self._children = name, list(children)

    def name(self):
        return self._name

    def children(self):
        return self._children


class _Project:
    """QgsProject.instance(): a layer tree and ``mapLayers()``."""

    def __init__(self, root, extra=()):
        self.root, self.extra = root, list(extra)

    def layerTreeRoot(self):
        return self.root

    def _walk(self, node):
        for c in node.children():
            if isinstance(c, _LayerNode):
                yield c.layer()
            else:
                yield from self._walk(c)

    def mapLayers(self):
        layers = list(self._walk(self.root)) + self.extra
        return {layer.id(): layer for layer in reversed(layers)}


def _sample():
    """dem twice (two groups), a top-level dem, a vector, a result raster,
    an empty group and a group holding only the vector."""
    layers = {
        "swiss": _Raster("r1", "dem", source="/ch/dem.tif"),
        "french": _Raster("r2", "dem", crs="EPSG:2154", source="/fr/dem.tif"),
        "top": _Raster("r3", "dem"),
        "srtm": _Raster("r4", "SRTM 30"),
        "roads": _Vector("v1", "roads"),
        "cov": _Raster("r5", "coverage"),
    }
    mark_aether_output(layers["cov"], "coverage")
    root = _Group(
        "",
        _Group("Terrain",
               _Group("Swiss", _LayerNode(layers["swiss"])),
               _Group("France", _LayerNode(layers["french"])),
               _LayerNode(layers["srtm"])),
        _Group("Empty"),
        _Group("Vectors", _LayerNode(layers["roads"])),
        _Group("Results", _LayerNode(layers["cov"])),
        _LayerNode(layers["top"]),
    )
    return layers, _Project(root)


def _dem_ok(layer):
    return isinstance(layer, QgsRasterLayer) and not sa_mod.hide_from_dem_picker(layer)


class TreeWalkAndLabels(unittest.TestCase):

    def test_tree_order_with_group_paths(self):
        layers, project = _sample()
        walked = lp.project_layers(project)
        self.assertEqual([(lyr.id(), p) for lyr, p in walked], [
            ("r1", ("Terrain", "Swiss")), ("r2", ("Terrain", "France")),
            ("r4", ("Terrain",)), ("v1", ("Vectors",)),
            ("r5", ("Results",)), ("r3", ())])

    def test_layers_outside_the_tree_follow_at_top_level(self):
        layers, project = _sample()
        hidden = _Raster("r9", "not in legend")
        project.extra.append(hidden)
        walked = lp.project_layers(project)
        self.assertEqual(walked[-1], (hidden, ()))
        self.assertEqual(len(walked), 7)

    def test_no_layer_tree_falls_back_to_map_layers(self):
        a, b = _Raster("a", "A"), _Raster("b", "B")
        project = mock.Mock(spec=["mapLayers"])
        project.mapLayers.return_value = {"a": a, "b": b}
        self.assertEqual(lp.project_layers(project), [(a, ()), (b, ())])

    def test_only_eligible_layers_with_disambiguated_labels(self):
        _, project = _sample()
        entries = lp.layer_entries(project, _dem_ok)
        self.assertEqual([e.label for e in entries], [
            "dem — Terrain/Swiss", "dem — Terrain/France", "SRTM 30",
            "dem — top level"])

    def test_same_name_in_the_same_group_is_numbered(self):
        a, b = _Raster("a", "dem"), _Raster("b", "dem")
        project = _Project(_Group("", _Group("G", _LayerNode(a), _LayerNode(b))))
        self.assertEqual([e.label for e in lp.layer_entries(project, _dem_ok)],
                         ["dem — G", "dem — G (2)"])

    def test_tooltip_names_group_crs_pixel_size_and_source(self):
        layers, project = _sample()
        tip = lp.layer_entries(project, _dem_ok)[1].tooltip
        self.assertIn("Group: Terrain/France", tip)
        self.assertIn("CRS: EPSG:2154", tip)
        self.assertIn("Pixel size: 2 × 2", tip)
        self.assertIn("Source: /fr/dem.tif", tip)


class FilterAndTree(unittest.TestCase):

    def setUp(self):
        _, project = _sample()
        self.entries = (lp.folder_entries(["/data/alps"], lambda p: "Local: " + p)
                        + lp.layer_entries(project, _dem_ok))

    def labels(self, entries):
        return [e.label for e in entries]

    def test_blank_keeps_everything(self):
        self.assertEqual(lp.filter_entries(self.entries, "  "), self.entries)

    def test_case_insensitive_on_name(self):
        self.assertEqual(self.labels(lp.filter_entries(self.entries, "srtm")),
                         ["SRTM 30"])

    def test_matches_the_group_path(self):
        self.assertEqual(self.labels(lp.filter_entries(self.entries, "fRaNcE")),
                         ["dem — Terrain/France"])
        self.assertEqual(len(lp.filter_entries(self.entries, "terrain")), 3)

    def test_every_word_must_match(self):
        self.assertEqual(self.labels(lp.filter_entries(self.entries, "swiss dem")),
                         ["dem — Terrain/Swiss"])
        self.assertEqual(lp.filter_entries(self.entries, "swiss srtm"), [])

    def test_folders_match_on_their_path(self):
        self.assertEqual(self.labels(lp.filter_entries(self.entries, "ALPS")),
                         ["Local: /data/alps"])

    def _shape(self, nodes):
        return [(n.text, self._shape(n.children)) if n.entry is None else n.text
                for n in nodes]

    def test_tree_folders_first_then_groups_without_empty_ones(self):
        self.assertEqual(self._shape(lp.build_tree(self.entries)), [
            (lp.FOLDER_SECTION, ["/data/alps"]),
            ("Terrain", [("Swiss", ["dem"]), ("France", ["dem"]), "SRTM 30"]),
            "dem",
        ])  # "Empty", "Vectors" (no raster), "Results" (hidden): not shown

    def test_filtered_tree_keeps_only_the_groups_of_matches(self):
        shape = self._shape(lp.build_tree(lp.filter_entries(self.entries, "swiss")))
        self.assertEqual(shape, [("Terrain", [("Swiss", ["dem"])])])


class _Combo:
    """A DEM combo with QComboBox's index rules."""

    def __init__(self):
        self.items, self.index, self.blocked = [], -1, False

    def blockSignals(self, on):
        previous, self.blocked = self.blocked, on
        return previous

    def clear(self):
        self.items, self.index = [], -1

    def addItem(self, text):
        self.items.append(text)
        if self.index < 0:
            self.index = 0

    def currentIndex(self):
        return self.index

    def setCurrentIndex(self, index):
        self.index = index if 0 <= index < len(self.items) else -1

    def currentText(self):
        return self.items[self.index] if self.index >= 0 else ""


def _iface(active=None, selected=()):
    iface = mock.Mock()
    iface.activeLayer.return_value = active
    iface.layerTreeView.return_value.selectedLayers.return_value = list(selected)
    return iface


class UseSelectedDem(unittest.TestCase):

    def setUp(self):
        self.layers, _ = _sample()
        self.entries = ["/terrain/alps", self.layers["swiss"], self.layers["srtm"]]
        self.combo = _Combo()
        self.combo.items = ["Local: /terrain/alps", "dem", "SRTM 30"]
        self.combo.index = 0
        self.refills = []

    def use(self, iface):
        return lp.use_selected_dem(
            iface, self.combo, lambda: self.entries,
            lambda: self.refills.append(1), QgsRasterLayer,
            sa_mod.hide_from_dem_picker)

    def test_eligible_active_layer_is_selected(self):
        self.assertIsNone(self.use(_iface(self.layers["srtm"])))
        self.assertEqual(self.combo.currentIndex(), 2)
        self.assertEqual(self.refills, [])

    def test_first_selected_layer_when_no_active_layer(self):
        iface = _iface(None, [self.layers["swiss"], self.layers["srtm"]])
        self.assertIsNone(self.use(iface))
        self.assertEqual(self.combo.currentIndex(), 1)

    def test_same_layer_id_counts(self):
        twin = _Raster("r4", "SRTM 30")   # another wrapper of the same layer
        self.assertIsNone(self.use(_iface(twin)))
        self.assertEqual(self.combo.currentIndex(), 2)

    def test_nothing_selected(self):
        self.assertEqual(self.use(_iface()), lp.NO_SELECTION_MESSAGE)
        self.assertEqual(self.combo.currentIndex(), 0)

    def test_vector_is_refused_by_name(self):
        problem = self.use(_iface(self.layers["roads"]))
        self.assertIn("“roads” is not a raster layer", problem)
        self.assertEqual(self.combo.currentIndex(), 0)

    def test_result_raster_is_refused_by_name(self):
        problem = self.use(_iface(self.layers["cov"]))
        self.assertIn("“coverage” is a Waveshed result layer", problem)
        self.assertEqual(self.combo.currentIndex(), 0)

    def test_unlisted_layer_gets_one_refill(self):
        newer = _Raster("r8", "just loaded")

        def refill():
            self.refills.append(1)
            self.entries.append(newer)
            self.combo.items.append("just loaded")

        problem = lp.use_selected_dem(
            _iface(newer), self.combo, lambda: self.entries, refill,
            QgsRasterLayer, sa_mod.hide_from_dem_picker)
        self.assertIsNone(problem)
        self.assertEqual(self.refills, [1])
        self.assertEqual(self.combo.currentIndex(), 3)

    def test_still_unlisted_after_refill(self):
        problem = self.use(_iface(_Raster("r8", "ghost")))
        self.assertEqual(problem, "“ghost” is not in the DEM list.")
        self.assertEqual(self.refills, [1])


class _MapCombo:
    """QgsMapLayerComboBox: the empty row, then the layers its filters keep."""

    def __init__(self, layers):
        self.layers, self.current = [None] + list(layers), None

    def count(self):
        return len(self.layers)

    def layer(self, i):
        return self.layers[i]

    def setLayer(self, layer):
        self.current = layer


class UseSelectedMapLayer(unittest.TestCase):

    def setUp(self):
        self.layers, _ = _sample()
        self.combo = _MapCombo([self.layers["swiss"], self.layers["roads"]])

    def test_offered_raster_and_vector_are_taken(self):
        for key in ("swiss", "roads"):
            self.assertIsNone(lp.use_selected_map_layer(
                _iface(self.layers[key]), self.combo))
            self.assertIs(self.combo.current, self.layers[key])

    def test_a_layer_the_filters_drop_is_refused(self):
        mesh = _Raster("m1", "mesh thing")
        problem = lp.use_selected_map_layer(_iface(mesh), self.combo)
        self.assertIn("“mesh thing” cannot be added here", problem)
        self.assertIsNone(self.combo.current)

    def test_nothing_selected(self):
        self.assertEqual(lp.use_selected_map_layer(_iface(), self.combo),
                         lp.NO_SELECTION_MESSAGE)

    def test_tab_handler_notifies_and_logs(self):
        tab = MapConverterTab.__new__(MapConverterTab)
        tab.iface = _iface()
        tab._combo_add = self.combo
        tab._btn_add_selected = object()
        logged = []
        tab._log_msg = logged.append
        with mock.patch.object(lp, "QToolTip"):
            tab._on_use_selected_layer()
        tab.iface.messageBar.return_value.pushWarning.assert_called_once_with(
            "Waveshed", lp.rich_escaped(lp.NO_SELECTION_MESSAGE))
        self.assertEqual(logged, [lp.NO_SELECTION_MESSAGE])


class _Label:
    def setText(self, text):
        self.text = text


class _TabCase:
    """Both DEM tabs: tree-ordered fill, labels, refills, the button."""

    module = None

    def setUp(self):
        self.store = {}
        p = mock.patch.object(QgsSettings, "_store", self.store)
        p.start()
        self.addCleanup(p.stop)
        self.layers, self.project = _sample()
        p = mock.patch.object(self.module, "QgsProject",
                              mock.Mock(instance=lambda: self.project))
        p.start()
        self.addCleanup(p.stop)

    def test_fill_is_tree_ordered_and_disambiguated(self):
        tab = self.new_tab()
        self.assertEqual(tab.combo_dem.items, [
            "dem — Terrain/Swiss", "dem — Terrain/France", "SRTM 30",
            "dem — top level"])
        self.assertEqual([lyr.id() for lyr in tab._dem_layers],
                         ["r1", "r2", "r4", "r3"])

    def test_selection_survives_a_refill_that_reorders(self):
        tab = self.new_tab()
        tab.combo_dem.setCurrentIndex(1)          # the French dem
        # The user drags the French dem to the top of the tree.
        root = self.project.root
        terrain = root.children()[0]
        french = terrain.children()[1].children().pop()
        root.children().insert(0, french)
        tab._populate_raster_layers()
        self.assertEqual(tab.combo_dem.items[0], "dem — top level")
        self.assertEqual(tab._selected_dem_layer().id(), "r2")
        self.assertEqual(tab.combo_dem.currentIndex(), 0)

    def test_button_picks_the_panel_layer(self):
        tab = self.new_tab()
        tab.iface = _iface(self.layers["srtm"])
        tab._on_use_selected_layer()
        self.assertIs(tab._selected_dem_layer(), self.layers["srtm"])
        tab.iface.messageBar.assert_not_called()

    def test_button_tells_why_not(self):
        tab = self.new_tab()
        tab.combo_dem.setCurrentIndex(2)
        tab.iface = _iface(self.layers["roads"])
        with mock.patch.object(lp, "QToolTip") as tip:
            tab._on_use_selected_layer()
        msg = tab.iface.messageBar.return_value.pushWarning.call_args[0][1]
        self.assertIn("“roads” is not a raster layer", msg)
        self.assertEqual(tip.showText.call_args[0][1], msg)
        self.assertEqual(tab.combo_dem.currentIndex(), 2)   # unchanged


class TestSiteAnalysisTab(_TabCase, unittest.TestCase):
    module = sa_mod

    def new_tab(self):
        tab = SiteAnalysisTab.__new__(SiteAnalysisTab)
        tab.combo_dem = _Combo()
        tab.lbl_dem_info = _Label()
        tab.btn_dem_selected = mock.Mock()
        with mock.patch.object(sa_mod, "get_source_resolution_info",
                               lambda layer: "2 m"), \
                mock.patch.object(sa_mod, "dem_layer_warning", lambda layer: None):
            tab._populate_raster_layers()
        tab._on_dem_changed = lambda: None
        return tab


class TestP2PTab(_TabCase, unittest.TestCase):
    module = p2p_mod

    def new_tab(self):
        tab = P2PTab.__new__(P2PTab)
        tab.combo_dem = _Combo()
        tab.btn_dem_selected = mock.Mock()
        tab._populate_raster_layers()
        return tab


class PickerComboEntries(unittest.TestCase):
    """``LayerPickerCombo`` only shows its tree while the entries match the
    items; a plain combo is left alone by ``set_picker_entries``."""

    def test_entries_are_indexed_and_handed_over(self):
        combo = lp.LayerPickerCombo.__new__(lp.LayerPickerCombo)
        combo.count = lambda: 2
        combo.setItemData = mock.Mock()
        entries = lp.folder_entries(["/a", "/b"], lambda p: p)
        lp.set_picker_entries(combo, entries)
        self.assertEqual([e.index for e in entries], [0, 1])
        self.assertEqual(combo._popup_entries(), entries)
        self.assertEqual(combo.setItemData.call_count, 2)
        combo.count = lambda: 3                  # items changed since
        self.assertEqual(combo._popup_entries(), [])

    def test_plain_combo_is_left_alone(self):
        combo = _Combo()
        lp.set_picker_entries(combo, lp.folder_entries(["/a"], lambda p: p))
        self.assertFalse(hasattr(combo, "_entries"))


if __name__ == "__main__":
    unittest.main()
