"""Sites save / load logic (core/site_io) and the 360° tab's Use column.

Pure logic under the conftest stubs: field aliases, units, height
references, validation (the table's own limits), record building, the
multipoint split, the saved CSV schema, delimited-text sniffing — and that a
run reads only checked sites (_build_jobs, the asset check, the profile
range). The QGIS round trips (GeoPackage / CSV, CRS transforms, geometry
kinds, the mapping dialog) run against real PyQGIS in
tests/test_site_io_real.py.
"""

from __future__ import annotations

import csv
import io
import unittest
from unittest import mock

from waveshed.core import site_io as s
from waveshed.core.job_builder import MIN_ANTENNA_AGL_M
from waveshed.gui import site_analysis_tab as sat
from waveshed.gui.site_analysis_tab import SiteAnalysisTab, UnresolvedAssetError


class Aliases(unittest.TestCase):

    def test_saved_schema_matches_itself(self):
        m = s.auto_match(list(s.CSV_HEADER))
        self.assertEqual(m, {t: s.FIELD_NAMES[t] for t in s.TARGETS})

    def test_common_names_case_insensitive(self):
        fields = ["ID", "Antenna_Height", "MODE", "Equipment", "Bearing",
                  "Sector_Start", "Sector_End", "Radius", "Enabled", "Lat", "Lon"]
        m = s.auto_match(fields)
        self.assertEqual(m["name"], "ID")
        self.assertEqual(m["height"], "Antenna_Height")
        self.assertEqual(m["height_ref"], "MODE")
        self.assertEqual(m["asset"], "Equipment")
        self.assertEqual(m["az_rotation"], "Bearing")
        self.assertEqual(m["az_start"], "Sector_Start")
        self.assertEqual(m["az_end"], "Sector_End")
        self.assertEqual(m["range"], "Radius")
        self.assertEqual(m["use"], "Enabled")

    def test_short_aliases(self):
        for field in ("h", "agl", "alt", "altitude", "hgt", "Height (m)"):
            self.assertEqual(s.auto_match([field])["height"], field, field)
        for field in ("dist", "range", "range_km", "radius"):
            self.assertEqual(s.auto_match([field])["range"], field, field)
        for field in ("site", "label", "name"):
            self.assertEqual(s.auto_match([field])["name"], field, field)

    def test_each_field_serves_one_target(self):
        m = s.auto_match(["azimuth", "az"])
        self.assertEqual(m["az_rotation"], "azimuth")
        self.assertIsNone(m["az_start"])
        self.assertEqual(list(m.values()).count("azimuth"), 1)

    def test_coordinates_and_schema_never_match(self):
        m = s.auto_match(["lat", "lon", "waveshed_sites"])
        self.assertTrue(all(v is None for v in m.values()))

    def test_bom_and_punctuation_normalised(self):
        self.assertEqual(s.normalize_field_name("\ufeffHeight (m)"), "height_m")

    def test_unit_guess_from_names(self):
        self.assertEqual(s.auto_mapping(["height_ft"]).height_unit, "ft")
        self.assertEqual(s.auto_mapping(["range_m"]).range_unit, "m")
        self.assertEqual(s.auto_mapping(["range_km"]).range_unit, "km")

    def test_mapping_json_round_trip_and_restriction(self):
        m = s.SiteMapping({"height": (s.KIND_FIELD, "h"),
                           "name": (s.KIND_FIXED, "X"),
                           "range": (s.KIND_Z, "")}, "ft", "mi")
        back = s.SiteMapping.from_json(m.to_json())
        self.assertEqual(back, m)
        cut = back.restricted_to(["other"], has_z=True)
        self.assertNotIn("height", cut.targets)       # field gone
        self.assertNotIn("range", cut.targets)        # Z only for height
        self.assertEqual(cut.targets["name"], (s.KIND_FIXED, "X"))
        self.assertIsNone(s.SiteMapping.from_json("not json"))

    def test_settings_key_per_source(self):
        a = s.mapping_settings_key("ogr", "/a.gpkg")
        self.assertTrue(a.startswith("waveshed/site_io/mapping/"))
        self.assertNotEqual(a, s.mapping_settings_key("ogr", "/b.gpkg"))
        self.assertNotEqual(a, s.mapping_settings_key("delimitedtext", "/a.gpkg"))


class Conversions(unittest.TestCase):

    def test_height_refs(self):
        for word in ("agl", "AGL", "gnd", "Ground"):
            self.assertEqual(s.parse_height_ref(word), "AGL")
        for word in ("amsl", "MSL", "asl", "Asl"):
            self.assertEqual(s.parse_height_ref(word), "AMSL")
        with self.assertRaises(ValueError):
            s.parse_height_ref("wgs84")

    def test_units(self):
        self.assertAlmostEqual(s.height_to_m(100, "ft"), 30.48)
        self.assertAlmostEqual(s.range_to_km(5000, "m"), 5.0)
        self.assertAlmostEqual(s.range_to_km(10, "mi"), 16.09344)

    def test_numbers(self):
        self.assertEqual(s.parse_number("12,5"), 12.5)
        self.assertEqual(s.parse_number(" 30 m"), 30.0)
        self.assertEqual(s.parse_number(7), 7.0)
        for bad in ("abc", "1,2,3", "nan"):
            with self.assertRaises(ValueError):
                s.parse_number(bad)

    def test_bools(self):
        for v in (1, "1", "yes", "TRUE", "x", True):
            self.assertTrue(s.parse_bool(v), v)
        for v in (0, "0", "no", "False", "off", False):
            self.assertFalse(s.parse_bool(v), v)
        with self.assertRaises(ValueError):
            s.parse_bool("maybe")

    def test_nulls(self):
        qnull = mock.Mock(isNull=mock.Mock(return_value=True))
        for v in (None, "", "  ", float("nan"), qnull):
            self.assertTrue(s.is_null(v))
        self.assertFalse(s.is_null(0))


def _map(**targets):
    return s.SiteMapping({t: (s.KIND_FIELD, f) for t, f in targets.items()})


class Validation(unittest.TestCase):

    def test_defaults_for_missing_fields(self):
        rec, errors, warns = s.build_record({}, 47.0, 8.0, s.SiteMapping())
        self.assertEqual((errors, warns), ([], []))
        self.assertEqual(rec, s.SiteRecord(47.0, 8.0))

    def test_null_takes_default(self):
        rec, errors, _ = s.build_record({"h": None}, 47.0, 8.0, _map(height="h"))
        self.assertEqual(errors, [])
        self.assertEqual(rec.height, s.DEFAULTS["height"])

    def test_agl_floor_is_the_table_rule(self):
        rec, errors, _ = s.build_record({"h": 0.5}, 47, 8, _map(height="h"))
        self.assertIsNone(rec)
        self.assertIn(f"{MIN_ANTENNA_AGL_M:.1f} m", errors[0])
        rec, errors, _ = s.build_record({"h": -20, "r": "amsl"}, 47, 8,
                                        _map(height="h", height_ref="r"))
        self.assertEqual((rec.height, rec.height_ref), (-20.0, "AMSL"))
        _rec, errors, _ = s.build_record({"h": -600, "r": "msl"}, 47, 8,
                                         _map(height="h", height_ref="r"))
        self.assertTrue(errors and "floor" in errors[0])

    def test_height_max_and_feet(self):
        _r, errors, _ = s.build_record({"h": 10001}, 47, 8, _map(height="h"))
        self.assertTrue(errors)
        m = _map(height="h")
        m.height_unit = "ft"
        rec, _e, _w = s.build_record({"h": 100}, 47, 8, m)
        self.assertEqual(rec.height, 30.5)          # 30.48 at the table's 0.1 m

    def test_azimuths(self):
        m = _map(az_rotation="rot", az_start="a", az_end="b")
        rec, errors, _ = s.build_record({"rot": 360, "a": 350, "b": 20}, 47, 8, m)
        self.assertEqual(errors, [])
        self.assertEqual((rec.az_rotation, rec.az_start, rec.az_end), (0.0, 350.0, 20.0))
        rec, _e, _w = s.build_record({"rot": 89.6}, 47, 8, m)
        self.assertEqual(rec.az_rotation, 90.0)     # whole degrees
        for bad in ({"a": -1}, {"b": 361}, {"rot": 400}):
            rec, errors, _ = s.build_record(bad, 47, 8, m)
            self.assertIsNone(rec, bad)
            self.assertIn("outside 0…360", errors[0])

    def test_range_limits_units_and_rounding(self):
        m = _map(range="r")
        for bad in (0.2, 501, -5):
            self.assertIsNone(s.build_record({"r": bad}, 47, 8, m)[0], bad)
        rec, _e, warns = s.build_record({"r": 12.4}, 47, 8, m)
        self.assertEqual(rec.range_km, 12)
        self.assertIn("rounded", warns[0])
        m.range_unit = "m"
        self.assertEqual(s.build_record({"r": 25000}, 47, 8, m)[0].range_km, 25)
        m.range_unit = "mi"
        self.assertEqual(s.build_record({"r": 10}, 47, 8, m)[0].range_km, 16)

    def test_location(self):
        for lat, lon in ((91, 8), (47, 181), (0.0, 0.0), (2_600_000, 1_200_000)):
            rec, errors, _ = s.build_record({}, lat, lon, s.SiteMapping())
            self.assertIsNone(rec, (lat, lon))
            self.assertTrue(errors)

    def test_unknown_asset_loads_without_it(self):
        rec, errors, warns = s.build_record({"a": "Ghost"}, 47, 8, _map(asset="a"),
                                            known_assets=["Real"])
        self.assertEqual((errors, rec.asset), ([], ""))
        self.assertIn("Ghost", warns[0])
        rec, _e, warns = s.build_record({"a": "Real"}, 47, 8, _map(asset="a"),
                                        known_assets=["Real"])
        self.assertEqual((rec.asset, warns), ("Real", []))

    def test_fixed_values_and_z(self):
        m = s.SiteMapping({"height": (s.KIND_FIXED, "12,5"),
                           "height_ref": (s.KIND_FIXED, "gnd"),
                           "use": (s.KIND_FIXED, "0")})
        rec, errors, _ = s.build_record({}, 47, 8, m)
        self.assertEqual((rec.height, rec.height_ref, rec.use), (12.5, "AGL", False))
        mz = s.SiteMapping({"height": (s.KIND_Z, "")})
        self.assertEqual(s.build_record({}, 47, 8, mz, z=42.0)[0].height, 42.0)
        self.assertEqual(s.build_record({}, 47, 8, mz, z=None)[0].height, 30.0)

    def test_bad_values_skip_with_reasons(self):
        m = _map(height="h", height_ref="r", use="u")
        rec, errors, _ = s.build_record({"h": "tall", "r": "geoid", "u": "?"}, 47, 8, m)
        self.assertIsNone(rec)
        self.assertEqual(len(errors), 3)

    def test_integer_names_keep_no_decimal(self):
        rec, _e, _w = s.build_record({"id": 7.0}, 47, 8, _map(name="id"))
        self.assertEqual(rec.name, "7")


class Geometry(unittest.TestCase):

    def test_point_and_multipoint(self):
        pts, err = s.geometry_sites(s.GEOM_POINT, [(1, 2, None)])
        self.assertEqual((pts, err), ([(1, 2, None)], None))
        parts = [(1, 2, 5.0), (3, 4, 6.0), (5, 6, None)]
        pts, err = s.geometry_sites(s.GEOM_POINT, parts)
        self.assertEqual(pts, parts)

    def test_lines_and_polygons_refused_unless_centroid(self):
        for kind in (s.GEOM_LINE, s.GEOM_POLYGON):
            pts, err = s.geometry_sites(kind, [], centroid=(7, 8))
            self.assertEqual(pts, [])
            self.assertIn("centroid", err)
            pts, err = s.geometry_sites(kind, [], centroid=(7, 8), use_centroid=True)
            self.assertEqual((pts, err), ([(7, 8, None)], None))

    def test_no_geometry(self):
        self.assertEqual(s.geometry_sites(s.GEOM_NONE, [])[1], "no geometry")


class SavedSchema(unittest.TestCase):

    def test_csv_header_values_and_version(self):
        recs = [s.SiteRecord(47.123456789, 8.5, name="Hill, top", use=False,
                             height=12.5, height_ref="AMSL", asset="Radio",
                             az_rotation=90, az_start=350, az_end=20, range_km=25)]
        rows = list(csv.reader(io.StringIO(s.csv_text(recs))))
        self.assertEqual(tuple(rows[0]), s.CSV_HEADER)
        row = dict(zip(rows[0], rows[1]))
        self.assertEqual(float(row["lat"]), 47.123456789)
        self.assertEqual(row["name"], "Hill, top")
        self.assertEqual(row["use"], "0")
        self.assertEqual(row["height_ref"], "AMSL")
        self.assertEqual(row[s.SCHEMA_FIELD], str(s.SCHEMA_VERSION))
        self.assertEqual(s.SCHEMA_VERSION, 1)
        for f in s.SAVED_FIELDS:
            self.assertIn(f, s.FIELD_TYPES)

    def test_csv_text_cells_cannot_be_formulas(self):
        """Audit 2026-12-05 (C-3): a site or asset name from somebody else's
        file must not become a formula when the saved CSV is opened in a
        spreadsheet. Numbers keep their sign."""
        hostile = ["=HYPERLINK(\"http://evil.example\",\"x\")", "=cmd|' /C calc'!A0",
                   "+1+1", "-2+3", "@SUM(1,1)", "\t=1+1", "\r=1+1"]
        recs = [s.SiteRecord(-47.5, -8.25, name=n, asset=n, height=-3.0,
                             az_rotation=-90) for n in hostile]
        recs.append(s.SiteRecord(1, 2, name="Hill -top =1", asset="a+b"))
        rows = list(csv.reader(io.StringIO(s.csv_text(recs))))
        head = rows[0]
        for n, row in zip(hostile, rows[1:]):
            cell = dict(zip(head, row))
            for field in ("name", "asset"):
                self.assertEqual(cell[field], "'" + n.replace("\r", "\n"), field)
            # Not a single cell of the row starts like a formula, except numbers.
            for field, value in cell.items():
                if value.startswith(s.FORMULA_STARTS):
                    float(value)                      # raises if it is not a plain number
                    self.assertTrue(value.startswith("-"), (field, value))
            self.assertEqual(float(cell["lat"]), -47.5)
            self.assertEqual(float(cell["lon"]), -8.25)
            self.assertEqual(float(cell["height_m"]), -3.0)
            self.assertEqual(float(cell["az_rotation_deg"]), -90.0)
        # Text that merely contains such a character is written as it is.
        plain = dict(zip(head, rows[-1]))
        self.assertEqual((plain["name"], plain["asset"]), ("Hill -top =1", "a+b"))
        # A carriage return inside a name used to be written bare and broke the
        # row for csv readers; it is a line feed now, inside a quoted cell.
        text = s.csv_text([s.SiteRecord(1, 2, name="a\rb\r\nc")])
        self.assertNotIn("\r", text)
        self.assertEqual(list(csv.reader(io.StringIO(text)))[1][2], "a\nb\nc")

    def test_saved_names_come_back_as_typed(self):
        mapping = s.SiteMapping({"name": (s.KIND_FIELD, "name"),
                                 "asset": (s.KIND_FIELD, "asset")}, "m", "km")
        for n in ("=x", "+1+1", "-2+3", "@a", "Tower 7", "'quoted'", "'", "''=x", ""):
            with self.subTest(name=n):
                rec = s.SiteRecord(47.0, 8.0, name=n, asset=n)
                rows = list(csv.reader(io.StringIO(s.csv_text([rec]))))
                attrs = dict(zip(rows[0], rows[1]))
                back, errors, _ = s.build_record(attrs, 47.0, 8.0, mapping)
                self.assertEqual(errors, [])
                self.assertEqual((back.name, back.asset), (n, n))
        # The one text that does not survive: an apostrophe typed before a formula
        # character is read as the marker (a name nobody types; the cell is safe).
        self.assertEqual(s.from_spreadsheet_safe("'=x"), "=x")
        self.assertEqual(s.spreadsheet_safe("'=x"), "'=x")


class Sniff(unittest.TestCase):

    def test_semicolon_decimal_comma_bom(self):
        info = s.sniff_delimited("\ufeffLat;Lon;Name\n47,5;8,25;A\n")
        self.assertEqual((info.delimiter, info.decimal_comma, info.kind),
                         (";", True, "latlon"))
        self.assertEqual((info.y_field, info.x_field), ("Lat", "Lon"))
        uri = s.delimited_uri("/tmp/x.csv", info)
        self.assertIn("delimiter=;", uri)
        self.assertIn("decimalPoint=,", uri)
        self.assertIn("xField=Lon", uri)

    def test_comma_and_tab_and_xy(self):
        self.assertEqual(s.sniff_delimited("lat,lon\n1.5,2\n").delimiter, ",")
        info = s.sniff_delimited("x\ty\n2600000\t1200000\n")
        self.assertEqual((info.delimiter, info.kind), ("\t", "xy"))
        self.assertIn("delimiter=\\t", s.delimited_uri("/tmp/x.txt", info))

    def test_no_coordinates(self):
        info = s.sniff_delimited("a,b\n1,2\n")
        self.assertTrue(info.error and "lat / lon" in info.error)


class Report(unittest.TestCase):

    def test_counts_and_truncation(self):
        res = s.LoadResult(records=[s.SiteRecord(1, 1)] * 3,
                           skipped=[(f"feature {i}", "bad") for i in range(25)],
                           warnings=[("feature 99", "asset gone")])
        text = s.format_report(res)
        self.assertTrue(text.startswith("3 sites loaded, 25 skipped."))
        self.assertIn("Skipped feature 0: bad", text)
        self.assertIn("… and 6 more.", text)


# ---------------------------------------------------------------------------
# The 360° tab: unchecked rows are not computed
# ---------------------------------------------------------------------------

def _tab(sites, mode="LOS", assets=None):
    tab = SiteAnalysisTab.__new__(SiteAnalysisTab)
    tab._dialog = mock.Mock(get_mode=mock.Mock(return_value=mode),
                            get_loss_model=mock.Mock(return_value="ITM"))
    tab.combo_resolution = mock.Mock(currentText=mock.Mock(return_value="30"))
    tab.combo_backend = mock.Mock(currentText=mock.Mock(return_value="AUTO"))
    tab.combo_climate = mock.Mock(currentIndex=mock.Mock(return_value=4))
    tab.combo_pol = mock.Mock(currentIndex=mock.Mock(return_value=0))
    tab.combo_earth_radius = mock.Mock(currentText=mock.Mock(return_value="REAL"))
    for name, value in (("spin_eps", 15.0), ("spin_sgm", 0.005), ("spin_ens", 301.0),
                        ("spin_conf", 0.5), ("spin_rel", 0.5)):
        setattr(tab, name, mock.Mock(value=mock.Mock(return_value=value)))
    for name in ("radio_res_adaptive", "radio_res_custom"):
        setattr(tab, name, mock.Mock(isChecked=mock.Mock(return_value=False)))
    tab._custom_bands = None
    tab._custom_buildings = {}
    tab.chk_buildings = mock.Mock(isChecked=mock.Mock(return_value=False))
    tab._asset_cache = dict(assets or {})
    tab._read_sites = lambda: [dict(x) for x in sites]
    tab._read_altitudes = lambda: [(1.5, "AGL")]
    return tab


_SITES = [
    {"coords": (46.8, 7.3), "use": True, "name": "", "range": 10},
    {"coords": (46.9, 7.4), "use": False, "name": "Off", "range": 400,
     "asset_name": "Ghost"},
    {"coords": (47.0, 7.5), "use": True, "name": "Hill", "range": 20},
    {"coords": None, "use": True, "name": "", "range": 50},
]


class UseColumn(unittest.TestCase):

    def test_column_constants_shifted_cleanly(self):
        self.assertEqual(sat._COL_USE, 0)
        self.assertEqual(sat._SITE_COLUMNS[sat._COL_USE], "Use / Name")
        cols = [sat._COL_USE, sat._COL_ASSET, sat._COL_LOCATION, sat._COL_HEIGHT,
                sat._COL_HEIGHT_MODE, sat._COL_AZ_ROTATION, sat._COL_AZ_START,
                sat._COL_AZ_END, sat._COL_RANGE]
        self.assertEqual(cols, list(range(len(sat._SITE_COLUMNS))))
        self.assertIn("Only checked sites are computed", sat.USE_TIP)

    def test_unchecked_rows_build_no_jobs(self):
        jobs = _tab(_SITES)._build_jobs()
        names = [n for _p, n in jobs]
        self.assertEqual(len(jobs), 2)
        self.assertTrue(names[0].startswith("Site 1 ("))
        # Row numbers stay the table's; the name follows the number.
        self.assertTrue(names[1].startswith("Site 3 · Hill ("), names[1])
        self.assertEqual({p.max_range_km for p, _n in jobs}, {10, 20})

    def test_unchecked_row_asset_not_judged(self):
        tab = _tab(_SITES, mode="LOSS")
        self.assertIsNone(tab._unresolved_asset_problem("LOSS", tab._read_sites()))
        sites = [dict(x) for x in _SITES]
        sites[1]["use"] = True
        tab = _tab(sites, mode="LOSS")
        with self.assertRaises(UnresolvedAssetError):
            tab._build_jobs()

    def test_missing_use_key_means_checked(self):
        """Older callers (and other tests) pass sites without "use"."""
        jobs = _tab([{"coords": (46.8, 7.3), "range": 10}])._build_jobs()
        self.assertEqual(len(jobs), 1)

    def test_profile_range_reads_checked_sites(self):
        tab = _tab(_SITES)
        self.assertEqual(tab._profile_range_km(), 50.0)   # unlocated row counts
        tab = _tab(_SITES[:3])
        self.assertEqual(tab._profile_range_km(), 20.0)   # not the unchecked 400
        tab = _tab([dict(_SITES[1])])
        self.assertEqual(tab._profile_range_km(), 400.0)  # none checked: all

    def test_table_records_skip_unlocated(self):
        sites = [dict(x, height=30.0, height_mode="AGL", az_rotation=0.0,
                      az_start=0.0, az_end=360.0, asset_name=x.get("asset_name", ""))
                 for x in _SITES]
        recs, unlocated = _tab(sites)._table_records()
        self.assertEqual((len(recs), unlocated), (3, 1))
        self.assertEqual([r.use for r in recs], [True, False, True])
        self.assertEqual(recs[1].name, "Off")
        self.assertEqual(recs[1].asset, "Ghost")


if __name__ == "__main__":
    unittest.main()
