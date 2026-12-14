"""Last successful analysis survives Clear; visible coverage requires a configured DEM."""
import json
from pathlib import Path
import shutil
import tempfile
from types import MethodType
import unittest
from unittest import mock
import zipfile

from qgis.core import QgsProject
from qgis.testing import start_app

from forestry_operations_lite import analysis_restore as state, dem_worker
from forestry_operations_lite import forestry_operations_lite_dockwidget as ui
from forestry_operations_lite.cache_layout import collect_garbage
from forestry_operations_lite.terrain.dem_loader import DEMLoader
from test_merged_dem_reuse import write_tif

APP = start_app()


class AnalysisRestoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.out = self.home / "forestry_operations_lite"
        self.project = self.home / "forest.qgz"
        QgsProject.instance().clear()
        QgsProject.instance().setFileName(str(self.project))
        self.widgets = []
        self.w = self.new_widget()
        self.dem = write_tif(self.out / "analysis_dem/vs/dem.tif", [[100, 101], [102, 103]])
        self.dsm = write_tif(self.out / "vs_lp_ground/dsm.tif", [[110, 111], [112, 113]])
        self.las = self.out / "vs_lp_ground/tile.las"
        self.las.write_bytes(b"LAS reference fixture")

    def tearDown(self):
        for widget in self.widgets:
            widget.close()
            widget.deleteLater()
        APP.processEvents()
        QgsProject.instance().clear()

    def new_widget(self):
        widget = ui.ForestryOperationsLiteDockWidget(None)
        self.widgets.append(widget)
        return widget

    def configure(self, source=None):
        w = self.w
        w._dem_path = source or ui.DemBrowserDialog.VS_LP_GRID_SENTINEL
        w._dem_actual_path = self.dem
        w._cs_map_dem_path = self.dem
        w.txtDemPath.setText("VS LP/Grid (0.5m)")
        w._terrain_loader = DEMLoader().open_metadata(self.dem)
        w._dsm_path = ui.DemBrowserDialog.VS_LP_GROUND_SENTINEL
        w.txtDsmPath.setText("VS LP → DSM (0.5m)")
        w._dsm_loader = DEMLoader().open_metadata(self.dsm)
        w._vs_dem_codes = ["08OE6699"]
        w._vs_dsm_codes = ["08OE6699"]
        w._vs_fetch_bbox = (0, 0, 2, 2)
        w._vs_las_paths = [str(self.las)]
        w._vs_las_urls = {self.las.name: "https://example.invalid/tile.zip"}
        w.spinPhiDeg.setValue(37)
        w.spinCKpa.setValue(7)
        w.chkFlowMFD.setChecked(True)
        w.chkFlow.setChecked(True)
        w.spinRainfall.setValue(80)
        w.spinTotalRainfall.setValue(180)
        w.spinDuration.setValue(4)
        return state.capture(w, str(self.out), str(self.project))

    def successful_result(self, snapshot, name="001"):
        """Use the actual success callback, including publication of the run folder."""
        temp = self.out / (".tmp_" + name)
        temp.mkdir(parents=True)
        dummy = mock.Mock()
        dummy._format_analysis_number.return_value = name
        dummy.cmbAnalysisNumber.findData.return_value = -1
        dummy.iface = None
        ctx = dict(tmp_folder=str(temp), out_dir=str(self.out),
                   params=dict(flow=False, stability=False, valley=False),
                   dem_path=self.dem, seq=name, n_cells=4, rate_key="test",
                   prog=mock.Mock(), btn_prog=mock.Mock(), is_overwrite=False,
                   pre_run_display_state={}, project_changed=False,
                   restore_settings=snapshot)
        ctx["prog"].elapsed.return_value = 1.
        dummy._analysis_ctx = ctx
        dummy._finish_analysis = MethodType(ui.ForestryOperationsLiteDockWidget._finish_analysis, dummy)
        ui.ForestryOperationsLiteDockWidget._on_analysis_done(dummy, [], False, "", "")
        return self.out / state.FOLDER / (self.project.name + ".json")

    def test_clear_close_and_reopen_restore_success_not_cleared_state(self):
        record = self.successful_result(self.configure())
        before = record.read_bytes()
        self.w._on_browse_dem()
        self.assertEqual(self.w._dem_path, "")
        self.assertIsNone(self.w._terrain_loader)
        self.assertFalse(self.w.btnRunAnalysis.isEnabled())
        self.assertFalse(self.w.btnDataArea.isEnabled())
        self.assertFalse(self.w.btnDataArea.isChecked())
        self.w._set_coverage_suppressed(False)
        self.w._refresh_fetched_coverage()
        for overlay in (self.w._dem_coverage_overlay, self.w._dsm_coverage_overlay,
                        self.w._remote_coverage_overlay):
            self.assertTrue(overlay._suppressed)
        self.w.spinPhiDeg.setValue(15)
        self.w.chkFlowD8.setChecked(True)
        self.w.close()
        self.assertEqual(record.read_bytes(), before)
        restored = self.new_widget()
        self.assertEqual(restored._dem_path, ui.DemBrowserDialog.VS_LP_GRID_SENTINEL)
        self.assertEqual(restored._terrain_loader.path, self.dem)
        self.assertEqual(restored._dsm_loader.path, self.dsm)
        self.assertEqual(restored.spinPhiDeg.value(), 37)
        self.assertEqual(restored.spinCKpa.value(), 7)
        self.assertTrue(restored.chkFlowMFD.isChecked())
        self.assertEqual(restored.spinRainfall.value(), 80)
        self.assertEqual(restored.spinTotalRainfall.value(), 180)
        self.assertEqual(restored.spinDuration.value(), 4)
        self.assertTrue(restored.btnRunAnalysis.isEnabled())
        self.assertTrue(restored.btnDataArea.isEnabled())
        self.assertTrue(restored.btnDataArea.isChecked())
        self.assertIn("Restored from analysis 001", restored.lblDemInfo.text())
        self.assertEqual(restored._vs_dem_codes, ["08OE6699"])
        self.assertEqual(restored._vs_fetch_bbox, [0, 0, 2, 2])

    def test_cached_tiles_alone_do_not_enable_analysis_or_show_ranges(self):
        write_tif(self.out / "tiles/nagano_sabo_dem/a.tif", [[100, 100], [100, 100]])
        self.w._refresh_fetched_coverage()
        self.w._set_coverage_suppressed(False)
        self.assertFalse(self.w.btnRunAnalysis.isEnabled())
        self.assertFalse(self.w.btnDataArea.isEnabled())
        self.assertFalse(self.w._dem_coverage_overlay._groups)
        self.assertTrue(self.w._remote_coverage_overlay._suppressed)

    def test_missing_dem_does_not_restore_a_ready_state_or_fetch(self):
        self.successful_result(self.configure())
        self.w._on_browse_dem()
        Path(self.dem).unlink()
        with mock.patch.object(dem_worker, "fetch_vs_grid", side_effect=AssertionError):
            restored = self.new_widget()
        self.assertIsNone(restored._terrain_loader)
        self.assertEqual(restored._dem_path, "")
        self.assertIn("missing or unreadable", restored.lblDemInfo.text())
        self.assertFalse(restored.btnRunAnalysis.isEnabled())
        self.assertFalse(restored.btnDataArea.isEnabled())
        self.assertTrue(restored._dsm_coverage_overlay._suppressed)

    def test_other_project_in_same_folder_does_not_inherit_dem(self):
        self.successful_result(self.configure())
        self.w._save_settings()
        QgsProject.instance().setFileName(str(self.home / "other.qgz"))
        restored = self.new_widget()
        self.assertEqual(restored._dem_path, "")
        self.assertIsNone(restored._terrain_loader)
        self.assertFalse(restored.btnRunAnalysis.isEnabled())

    def test_dsm_clear_keeps_dem_ready_and_only_dem_range_can_return(self):
        self.configure()
        self.w._on_browse_dsm()
        self.assertIsNone(self.w._dsm_loader)
        self.assertTrue(self.w.btnRunAnalysis.isEnabled())
        self.assertFalse(self.w.btnDataArea.isChecked())
        self.w.btnDataArea.click()
        self.assertTrue(self.w.btnDataArea.isChecked())
        self.assertTrue(self.w._dem_coverage_overlay._groups)
        self.assertFalse(self.w._dsm_coverage_overlay._groups)

    def test_missing_dsm_keeps_dem_available_for_analysis(self):
        self.successful_result(self.configure())
        Path(self.dsm).unlink()
        restored = self.new_widget()
        self.assertIsNone(restored._dsm_loader)
        self.assertTrue(restored.btnRunAnalysis.isEnabled())
        self.assertIn("missing or unreadable", restored.lblDsmInfo.text())

    def test_invalid_record_does_not_restore_ranges_or_crash_startup(self):
        record = self.successful_result(self.configure())
        data = json.loads(record.read_text())
        data["las_paths"] = None
        record.write_text(json.dumps(data))
        restored = self.new_widget()
        self.assertIsNone(restored._terrain_loader)
        self.assertFalse(restored.btnRunAnalysis.isEnabled())
        self.assertFalse(restored.btnDataArea.isChecked())

    def test_clear_does_not_allow_gc_to_remove_last_successful_dem(self):
        self.successful_result(self.configure())
        self.w._on_browse_dem()
        collect_garbage(str(self.out), set())
        self.assertTrue(Path(self.dem).is_file())
        self.assertIn(str(self.las), state.referenced_paths(str(self.out)))

    def test_cancel_error_and_project_change_leave_checkpoint_unchanged(self):
        record = self.successful_result(self.configure())
        before = record.read_bytes()
        for cancelled, error, project_changed in ((True, "", False), (False, "failed", False),
                                                  (False, "", True)):
            dummy = mock.Mock()
            temp = self.out / ".tmp_failed"
            temp.mkdir()
            dummy._analysis_ctx = dict(tmp_folder=str(temp), btn_prog=mock.Mock(),
                                       is_overwrite=False, project_changed=project_changed)
            ui.ForestryOperationsLiteDockWidget._on_analysis_done(dummy, [], cancelled, error, "")
            dummy._finish_analysis.assert_not_called()
            self.assertEqual(record.read_bytes(), before)

    def test_capture_uses_run_start_values_not_later_edits(self):
        snapshot = self.configure()
        self.w.spinPhiDeg.setValue(20)
        self.successful_result(snapshot)
        restored = self.new_widget()
        self.assertEqual(restored.spinPhiDeg.value(), 37)

    def test_move_to_another_pc_keeps_dem_dsm_and_webodm_las_references(self):
        record = self.successful_result(self.configure())
        stored = json.loads(record.read_text())
        self.assertFalse(Path(stored["dem"]["path"]).is_absolute())
        moved_home = self.home / "other_pc"
        shutil.copytree(self.out, moved_home / "forestry_operations_lite")
        QgsProject.instance().setFileName(str(moved_home / self.project.name))
        restored = self.new_widget()
        moved_out = moved_home / "forestry_operations_lite"
        self.assertEqual(restored._terrain_loader.path, str(moved_out / "analysis_dem/vs/dem.tif"))
        self.assertEqual(restored._dsm_loader.path, str(moved_out / "vs_lp_ground/dsm.tif"))
        self.assertEqual(restored._vs_las_paths, [str(moved_out / "vs_lp_ground/tile.las")])
        exported = dem_worker.vs_export_zip(
            dem_worker.DemJobWorker(None), {}, str(moved_out / "tmp"), str(moved_out / "zip"),
            restored._terrain_loader.path, restored._dsm_loader.path,
            restored._vs_las_paths, restored._vs_las_urls, True)
        with zipfile.ZipFile(exported["zip_path"]) as archive:
            self.assertEqual(archive.read("odm_dem/dtm.tif"), Path(self.dem).read_bytes())
            self.assertEqual(archive.read("odm_dem/dsm.tif"), Path(self.dsm).read_bytes())
            reference = json.loads(archive.read("las_sources.json"))["las"][0]["relative"]
            self.assertEqual((moved_out / "zip" / reference).resolve(), Path(restored._vs_las_paths[0]))

    def test_nagano_source_restores_and_keeps_refetch_behavior(self):
        snapshot = self.configure(ui.DemBrowserDialog.NAGANO_RINMU_DEM_SENTINEL)
        snapshot["dsm"] = {}
        self.successful_result(snapshot)
        restored = self.new_widget()
        self.assertEqual(restored._dem_path, ui.DemBrowserDialog.NAGANO_RINMU_DEM_SENTINEL)
        self.assertTrue(restored.btnRunAnalysis.isEnabled())
        self.assertFalse(restored.btnBrowseDsm.isEnabled())
        self.assertIsNone(restored._dsm_loader)


if __name__ == "__main__":
    unittest.main()
