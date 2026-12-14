"""Design Preview heading names the DEM behind the mesh or the shown analysis."""
import json
from pathlib import Path
import unittest
from unittest import mock

from forestry_operations_lite import forestry_operations_lite_dockwidget as ui
from forestry_operations_lite.dem_source_names import dem_source_name
from forestry_operations_lite.terrain.dem_loader import DEMLoader
import test_analysis_restore as base
from test_merged_dem_reuse import write_tif


class SourceNameTests(unittest.TestCase):
    def test_names(self):
        fol = "/p/forestry_operations_lite/"
        for value, expected in (
                (ui.DemBrowserDialog.VS_LP_GRID_SENTINEL, "VS LP/Grid"),
                (fol + "vs_lp_grid/vs_grid_20260907_211937.tif", "VS LP/Grid"),
                (fol + "tiles/vs_dem/grid_2020/08ND1234.tif", "VS LP/Grid"),
                ("C:\\p\\forestry_operations_lite\\analysis_dem\\nagano\\nagano_sabo_1.tif",
                 "長野県 砂防課"),
                (fol + "nagano_rinmu_dem/08KE1234.tif", "長野県 林務部"),
                (fol + "dem/gsi_dem5a_1.tif", "GSI DEM5A"),
                (fol + "analysis_dem/france/ign_lidarhd_mnt_1.tif", "IGN LiDAR HD MNT"),
                ("/vs_dem/forest/dtm.tif", "dtm.tif"),
                ("__UNKNOWN__", ""), ("", ""), (None, "")):
            self.assertEqual(dem_source_name(value), expected, value)

    def test_every_selectable_fetched_dem_has_a_name(self):
        browser = ui.DemBrowserDialog
        for name in dir(browser):
            value = getattr(browser, name)
            if (name.endswith("_SENTINEL") and "DSM" not in name and "MNS" not in name
                    and "GROUND" not in name and "COPERNICUS" not in name):
                self.assertTrue(dem_source_name(value), name)


class PreviewTitleTests(unittest.TestCase):
    setUp = base.AnalysisRestoreTests.setUp
    tearDown = base.AnalysisRestoreTests.tearDown
    new_widget = base.AnalysisRestoreTests.new_widget
    configure = base.AnalysisRestoreTests.configure

    def title(self):
        return self.w.grpPreviewCanvas.title()

    def select_analysis(self, dem_path, name="0010"):
        folder = self.out / name
        write_tif(folder / "slope.tif", [[1, 2], [3, 4]])
        (folder / "params.json").write_text(json.dumps({"dem_path": dem_path}), encoding="utf-8")
        self.w._refresh_analysis_combo(select_data=name, select_latest=False)
        self.assertEqual(self.w.cmbAnalysisNumber.currentData(), name)

    def test_mesh_analysis_and_clear(self):
        self.assertEqual(self.title(), "Design Preview")
        self.configure()
        self.assertEqual(self.title(), "Design Preview　DEM: VS LP/Grid")
        self.w._set_coverage_suppressed(True)
        self.assertEqual(self.title(), "Design Preview")
        with mock.patch.object(ui.QgsApplication, "locale", return_value="ja_JP"):
            self.select_analysis("/x/nagano_sabo_20261201.tif")
            self.assertEqual(self.title(), "Design Preview　解析元: 長野県 砂防課")
            # 網目を戻すと設定中の DEM、隠すと解析の DEM
            self.w._set_coverage_suppressed(False)
            self.assertEqual(self.title(), "Design Preview　DEM: VS LP/Grid")
            # DEM を Clear しても、選んでいる解析の取得元は残る
            self.w._on_browse_dem()
            self.assertEqual(self.title(), "Design Preview　解析元: 長野県 砂防課")
        # 解析の選択を外す
        self.w.cmbAnalysisNumber.setCurrentIndex(0)
        self.assertEqual(self.title(), "Design Preview")

    def test_other_language_uses_english(self):
        with mock.patch.object(ui.QgsApplication, "locale", return_value="en_US"):
            self.select_analysis("/x/ahn_dtm_1.tif")
            self.assertEqual(self.title(), "Design Preview　Analysis DEM: AHN4 DTM")

    def test_title_follows_the_selection(self):
        with mock.patch.object(ui.QgsApplication, "locale", return_value="ja_JP"):
            self.select_analysis("/x/vs_grid_1.tif", "0010")
            self.select_analysis("/x/gsi_dem5a_1.tif", "0020")
            self.assertEqual(self.title(), "Design Preview　解析元: GSI DEM5A")
            combo = self.w.cmbAnalysisNumber
            combo.setCurrentIndex(combo.findData("0010"))
            self.assertEqual(self.title(), "Design Preview　解析元: VS LP/Grid")
            (self.out / "0020" / "params.json").unlink()
            combo.setCurrentIndex(combo.findData("0020"))
            self.assertEqual(self.title(), "Design Preview")

    def test_clear_leaves_only_the_heading(self):
        self.configure()
        self.w._on_browse_dem()
        self.assertEqual(self.title(), "Design Preview")

    def test_local_file_name_is_escaped_and_shortened(self):
        path = str(Path(self.dem).parent / ("a&b_" + "x" * 60 + ".tif"))
        self.w._dem_path = path
        self.w._terrain_loader = DEMLoader().open_metadata(self.dem)
        self.assertIn("DEM: a&&b_", self.title())
        self.assertIn("…", self.title())
        self.assertLess(len(self.title()), 60)


if __name__ == "__main__":
    unittest.main()
