"""Snap to Last Run: overwrite with the same range as the run being overwritten.

The checkbox is offered only when Overwrite is on, the run to overwrite was
made from the current DEM file, and its range lies inside that DEM. Ticking it
shows that range in the preview and releases Lock Map; the analysis then uses
that range whatever the preview shows, and results whose conditions did not
change are taken from the last run instead of being computed again.
"""
import json
import os
import time
import unittest
from unittest import mock

from osgeo import gdal, osr
from qgis.PyQt.QtWidgets import QMessageBox
from qgis.core import QgsCoordinateReferenceSystem, QgsRectangle
import numpy as np

from forestry_operations_lite.terrain.dem_loader import DEMLoader
import test_analysis_restore as base

SIZE = 120     # cells
CELL = 1.0     # metres


def write_dem(path):
    """A small hill with a valley, 1 m cells, EPSG:6676, origin (0, 120)."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    y, x = np.mgrid[0:SIZE, 0:SIZE].astype(float)
    z = 200 + 0.4 * y + 8 * np.sin(x / 9.0) + 3 * np.cos(y / 7.0)
    ds = gdal.GetDriverByName("GTiff").Create(str(path), SIZE, SIZE, 1, gdal.GDT_Float32)
    ds.SetGeoTransform((0, CELL, 0, SIZE * CELL, 0, -CELL))
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(6676)
    ds.SetProjection(srs.ExportToWkt())
    ds.GetRasterBand(1).WriteArray(z)
    ds.GetRasterBand(1).SetNoDataValue(-9999)
    ds = None
    return str(path)


class SnapLastRunTests(unittest.TestCase):
    setUp_base = base.AnalysisRestoreTests.setUp
    new_widget = base.AnalysisRestoreTests.new_widget
    tearDown = base.AnalysisRestoreTests.tearDown

    def setUp(self):
        self.setUp_base()
        self.dem_file = write_dem(self.home / "dem" / "local.tif")
        w = self.w
        w._dem_path = self.dem_file
        w._dem_actual_path = self.dem_file
        w.txtDemPath.setText(self.dem_file)
        w._terrain_loader = DEMLoader().open_metadata(self.dem_file)
        w.preview_canvas.resize(300, 300)
        w.preview_canvas.setDestinationCrs(QgsCoordinateReferenceSystem("EPSG:6676"))
        w.cmbAreaLimit.setCurrentIndex(0)
        for chk in (w.chkStability, w.chkValley, w.chkFlow, w.chkCsMap, w.chkCsValley):
            chk.setChecked(False)
        w.chkStability.setChecked(True)
        w.chkValley.setChecked(True)
        w.chkOverwrite.setChecked(False)
        self.view(20, 20, 80, 80)

    # ── helpers ──
    def view(self, *bounds):
        self.w.chkMapLock.setChecked(False)
        self.w.preview_canvas.setExtent(QgsRectangle(*bounds))
        base.APP.processEvents()

    def resize_window(self, width, height):
        self.w.show()
        self.w.resize(width, height)
        base.APP.processEvents()

    def snapped(self):
        """Run once, then tick Snap to Last Run in a shown window."""
        self.resize_window(1400, 900)
        self.run_analysis()
        self.w.chkOverwrite.setChecked(True)
        self.w.chkSnapLastRun.setChecked(True)
        base.APP.processEvents()
        self.assertTrue(self.w.chkSnapLastRun.isChecked())
        return self.w.preview_canvas

    def run_analysis(self):
        w = self.w
        with mock.patch("qgis.PyQt.QtWidgets.QMessageBox.question",
                        return_value=QMessageBox.StandardButton.Ok):
            w._run_terrain_analysis()
            deadline = time.time() + 60
            while w._analysis_worker is not None and time.time() < deadline:
                base.APP.processEvents()
                time.sleep(0.01)
        self.assertIsNone(w._analysis_worker, "analysis did not finish")
        base.APP.processEvents()
        return w.lblAnalysisStatus.text()

    def latest(self):
        names = self.w._scan_analysis_numbers()
        self.assertTrue(names)
        folder = self.out / names[-1]
        with open(folder / "params.json", encoding="utf-8") as f:
            return names[-1], folder, json.load(f)

    # ── tests ──
    def test_run_records_window_and_offers_snap_only_on_overwrite(self):
        self.run_analysis()
        _name, _folder, params = self.latest()
        self.assertIn("analysis_window", params)
        self.assertEqual(params["dem_signature"]["size"], os.path.getsize(self.dem_file))
        # the range is what the preview showed, cut to the DEM's pixels
        ext = self.w.preview_canvas.extent()
        b = params["analysis_window"]["bounds"]
        self.assertLessEqual(abs(b[0] - max(0, ext.xMinimum())), CELL)
        self.assertLessEqual(abs(b[3] - min(SIZE, ext.yMaximum())), CELL)
        self.assertTrue(self.w.chkSnapLastRun.isHidden())
        self.w.chkOverwrite.setChecked(True)
        self.assertFalse(self.w.chkSnapLastRun.isHidden())
        self.w.chkOverwrite.setChecked(False)
        self.assertTrue(self.w.chkSnapLastRun.isHidden())

    def test_snap_is_offered_again_after_close_and_reopen(self):
        self.run_analysis()
        _name, _folder, first = self.latest()
        self.w.chkOverwrite.setChecked(True)
        self.w.close()
        reopened = self.new_widget()
        base.APP.processEvents()
        self.assertEqual(reopened._terrain_loader.path, self.dem_file)
        self.assertTrue(reopened.chkOverwrite.isChecked())
        self.assertFalse(reopened.chkSnapLastRun.isHidden())
        self.assertFalse(reopened.chkSnapLastRun.isChecked())   # off until ticked
        reopened.chkSnapLastRun.setChecked(True)
        ext = reopened.preview_canvas.extent()
        b = first["analysis_window"]["bounds"]
        self.assertLessEqual(ext.xMinimum(), b[0] + 1e-6)
        self.assertGreaterEqual(ext.xMaximum(), b[2] - 1e-6)

    def test_resizing_the_window_keeps_snap(self):
        self.snapped()
        for size in ((1700, 1000), (1300, 760), (1301, 803)):
            self.resize_window(*size)
            self.assertTrue(self.w.chkSnapLastRun.isChecked(), size)

    def test_panning_after_snap_unticks_it(self):
        canvas = self.snapped()
        ext = canvas.extent()
        ext.setXMinimum(ext.xMinimum() + 5)
        ext.setXMaximum(ext.xMaximum() + 5)
        canvas.setExtent(ext)
        base.APP.processEvents()
        self.assertFalse(self.w.chkSnapLastRun.isChecked())
        self.assertFalse(self.w.chkSnapLastRun.isHidden())   # can be ticked again

    def test_zooming_after_snap_unticks_it(self):
        for factor in (0.5, 2.0):
            canvas = self.snapped()
            canvas.zoomByFactor(factor)
            base.APP.processEvents()
            self.assertFalse(self.w.chkSnapLastRun.isChecked(), factor)

    def test_ticking_again_snaps_again(self):
        canvas = self.snapped()
        first = canvas.extent()
        first_mupp = canvas.mapUnitsPerPixel()
        canvas.zoomByFactor(2.0)
        base.APP.processEvents()
        self.w.chkSnapLastRun.setChecked(True)
        self.assertTrue(self.w.chkSnapLastRun.isChecked())
        self.assertAlmostEqual(canvas.extent().center().x(), first.center().x(), places=6)
        self.assertAlmostEqual(canvas.mapUnitsPerPixel(), first_mupp, places=6)

    def test_other_dem_hides_snap(self):
        self.run_analysis()
        self.w.chkOverwrite.setChecked(True)
        self.assertFalse(self.w.chkSnapLastRun.isHidden())
        other = write_dem(self.home / "dem" / "other.tif")
        self.w._terrain_loader = DEMLoader().open_metadata(other)
        self.assertTrue(self.w.chkSnapLastRun.isHidden())

    def test_changed_dem_file_hides_snap(self):
        self.run_analysis()
        st = os.stat(self.dem_file)
        os.utime(self.dem_file, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
        self.w.chkOverwrite.setChecked(True)
        self.assertTrue(self.w.chkSnapLastRun.isHidden())

    def test_range_outside_dem_hides_snap(self):
        self.run_analysis()
        _name, folder, params = self.latest()
        params["analysis_window"]["bounds"] = [100, 100, 200, 200]
        with open(folder / "params.json", "w", encoding="utf-8") as f:
            json.dump(params, f)
        self.w.chkOverwrite.setChecked(True)
        self.assertTrue(self.w.chkSnapLastRun.isHidden())

    def test_snap_shows_last_range_and_releases_lock(self):
        self.run_analysis()
        _name, _folder, params = self.latest()
        self.view(0, 0, 120, 120)
        self.w.chkMapLock.setChecked(True)
        self.w.chkOverwrite.setChecked(True)
        self.w.chkSnapLastRun.setChecked(True)
        self.assertFalse(self.w.chkMapLock.isChecked())
        ext = self.w.preview_canvas.extent()
        b = params["analysis_window"]["bounds"]
        # the preview keeps its own shape, so the range is fitted inside
        self.assertLessEqual(ext.xMinimum(), b[0] + 1e-6)
        self.assertGreaterEqual(ext.xMaximum(), b[2] - 1e-6)
        self.assertLessEqual(ext.yMinimum(), b[1] + 1e-6)
        self.assertGreaterEqual(ext.yMaximum(), b[3] - 1e-6)
        # fitted to the last range, not left at the whole DEM
        self.assertTrue(ext.width() < 119 or ext.height() < 119,
                        (ext.width(), ext.height()))

    def test_snapped_overwrite_keeps_range_and_reuses_unchanged_results(self):
        self.run_analysis()
        name0, _folder, first = self.latest()
        self.w.chkOverwrite.setChecked(True)
        self.w.chkSnapLastRun.setChecked(True)
        self.resize_window(1300, 800)      # a new window size keeps the last range
        self.assertTrue(self.w.chkSnapLastRun.isChecked())
        self.w.spinTwiThresh.setValue(self.w.spinTwiThresh.value() + 1)
        text = self.run_analysis()
        name1, folder, second = self.latest()
        self.assertEqual(name1[:3], name0[:3])
        self.assertEqual(second["analysis_window"], first["analysis_window"])
        self.assertIn("Reused from the last run: Slope Stability", text)
        self.assertNotIn("Valley Terrain", text.split("Reused from the last run:")[1])
        self.assertTrue((folder / "stability_fs.tif").is_file())
        self.assertTrue((folder / "twi.tif").is_file())
        self.assertEqual(second["twi_thresh"], self.w.spinTwiThresh.value())

    def test_reused_results_are_not_computed_again(self):
        self.w.chkCsMap.setChecked(True)
        self.run_analysis()
        self.w.chkOverwrite.setChecked(True)
        self.w.chkSnapLastRun.setChecked(True)
        self.w.spinTwiThresh.setValue(self.w.spinTwiThresh.value() + 1)
        with mock.patch("forestry_operations_lite.terrain.analysis.stability_fs",
                        side_effect=AssertionError("stability computed again")), \
                mock.patch("forestry_operations_lite.terrain.cs_map.compute_cs_map",
                           side_effect=AssertionError("CS Map computed again")):
            text = self.run_analysis()
        self.assertTrue(text.startswith("Done"), text)
        self.assertIn("Slope Stability", text)
        self.assertIn("CS Map", text.split("Reused from the last run:")[1])
        _name, folder, second = self.latest()
        self.assertTrue((folder / "cs_map.tif").is_file())
        self.assertEqual(second["cs_products"], ["cs_map"])

    def test_changed_condition_is_computed_again(self):
        self.run_analysis()
        self.w.chkOverwrite.setChecked(True)
        self.w.chkSnapLastRun.setChecked(True)
        self.w.spinFsThresh.setValue(self.w.spinFsThresh.value() + 0.1)
        text = self.run_analysis()
        self.assertTrue(text.startswith("Done"), text)
        self.assertNotIn("Slope Stability", text.split("Reused from the last run:")[1])
        _name, _folder, second = self.latest()
        self.assertAlmostEqual(second["fs_thresh"], self.w.spinFsThresh.value())

    def test_overwrite_without_snap_follows_the_preview(self):
        self.run_analysis()
        _name, _folder, first = self.latest()
        self.w.chkOverwrite.setChecked(True)
        self.view(10, 10, 110, 110)
        text = self.run_analysis()
        _name, _folder, second = self.latest()
        self.assertNotEqual(second["analysis_window"], first["analysis_window"])
        self.assertNotIn("Reused", text)


class OverwriteCleanupTests(unittest.TestCase):
    """Removing the run being overwritten, and the scipy preload."""
    setUp_base = SnapLastRunTests.setUp_base
    new_widget = SnapLastRunTests.new_widget
    setUp = SnapLastRunTests.setUp
    tearDown = SnapLastRunTests.tearDown
    view = SnapLastRunTests.view
    run_analysis = SnapLastRunTests.run_analysis
    latest = SnapLastRunTests.latest

    def test_clearing_the_previous_run_shows_moving_blocks(self):
        from forestry_operations_lite.job_busy_text import BusyText
        self.run_analysis()
        shown = []
        real_advance = BusyText.advance

        def advance(busy):
            real_advance(busy)
            shown.append(self.w.lblAnalysisStatus.text())

        real_rename = os.rename
        calls = {"n": 0}

        def flaky_rename(src, dst):
            if ".trash_" in str(dst) and calls["n"] < 2:
                calls["n"] += 1
                raise PermissionError(13, "in use (test)")
            return real_rename(src, dst)

        self.w.chkOverwrite.setChecked(True)
        with mock.patch.object(BusyText, "advance", advance), \
                mock.patch("os.rename", side_effect=flaky_rename):
            self.run_analysis()
        self.assertGreaterEqual(len(shown), 6)
        self.assertTrue(all(t.startswith("Clearing the previous run… ") for t in shown))
        # the blocks move on at each step, also while the rename is tried again
        self.assertEqual(len(set(shown[:8])), len(shown[:8]))
        self.assertTrue(all("■" in t or "□" in t for t in shown))
        # once the calculation runs, the text is the analysis's own again
        self.assertNotIn("Clearing", self.w.lblAnalysisStatus.text())

    def test_the_run_group_is_removed_in_one_go(self):
        from qgis.core import QgsProject
        self.run_analysis()
        self.assertGreater(len(self.w._terrain_layer_group.findLayers()), 3)
        removed = []
        QgsProject.instance().layersRemoved.connect(removed.append)
        self.addCleanup(QgsProject.instance().layersRemoved.disconnect, removed.append)
        self.w._close_run()
        self.assertEqual(len(removed), 1)

    def test_short_lock_is_waited_for_by_renaming_not_by_partial_delete(self):
        self.run_analysis()
        name0, folder0, _params = self.latest()
        real_rename = os.rename
        calls = {"n": 0}

        def flaky_rename(src, dst):
            if ".trash_" in str(dst) and calls["n"] < 2:
                calls["n"] += 1
                raise PermissionError(13, "in use (test)")
            return real_rename(src, dst)

        self.w.chkOverwrite.setChecked(True)
        with mock.patch("os.rename", side_effect=flaky_rename), \
                mock.patch("shutil.rmtree", wraps=__import__("shutil").rmtree) as rmtree:
            text = self.run_analysis()
        self.assertTrue(text.startswith("Done"), text)
        self.assertEqual(calls["n"], 2)
        # the folder in use was never deleted in place (only after renaming)
        self.assertNotIn(str(folder0), [str(c.args[0]) for c in rmtree.call_args_list])
        name1, folder1, _params = self.latest()
        self.assertEqual(name1[:3], name0[:3])

    def test_fs_threshold_does_not_go_below_one(self):
        # below 1.0 the threshold would change only Unstable zones, not the risk
        self.w.spinFsThresh.setValue(0.8)
        self.assertEqual(self.w.spinFsThresh.value(), 1.0)
        self.assertEqual(self.w.spinFsThresh.minimum(), 1.0)

    def test_scipy_ndimage_is_preloaded_once(self):
        from forestry_operations_lite import forestry_operations_lite_dockwidget as ui
        started = []
        with mock.patch.object(ui, "_SCIPY_PRELOAD_STARTED", False), \
                mock.patch.dict("sys.modules"), \
                mock.patch("threading.Thread") as thread:
            import sys
            sys.modules.pop("scipy.ndimage", None)
            thread.return_value.start.side_effect = lambda: started.append(1)
            ui._preload_scipy_ndimage()
            ui._preload_scipy_ndimage()
        self.assertEqual(started, [1])


if __name__ == "__main__":
    unittest.main()
