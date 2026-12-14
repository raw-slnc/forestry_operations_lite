"""The same DTM/DSM is not exported twice, and an existing ZIP is never overwritten."""
import os
from pathlib import Path
import shutil
import time
import unittest
from unittest import mock

import numpy as np
import qgis.utils

from forestry_operations_lite import dem_worker, export_record, vs_lp
from forestry_operations_lite import forestry_operations_lite_dockwidget as ui
from forestry_operations_lite.terrain.dem_loader import DEMLoader
import test_analysis_restore as base
from test_merged_dem_reuse import write_tif

Button = ui.QtWidgets.QMessageBox.StandardButton


class ExportDuplicateTests(unittest.TestCase):
    tearDown = base.AnalysisRestoreTests.tearDown
    new_widget = base.AnalysisRestoreTests.new_widget
    configure = base.AnalysisRestoreTests.configure
    successful_result = base.AnalysisRestoreTests.successful_result

    def setUp(self):
        base.AnalysisRestoreTests.setUp(self)
        self.zips = self.out / "zip"
        self.ortho, self.missing = {}, 0
        self.answers = []   # 「同じ ZIP がある」の窓への答え
        self.asked = []
        real_export = dem_worker.vs_export_zip

        def export(*args, **kwargs):
            return dict(real_export(*args, **kwargs), ortho_missing=self.missing, ortho_total=3)

        def question(_parent, _title, text, *_args):
            if "already exists" in text:
                self.asked.append(text)
                return self.answers.pop(0)
            return Button.Ok

        for patch in (
                mock.patch.dict(qgis.utils.plugins, {"webodm_importer": object()}),
                mock.patch.object(dem_worker, "vs_resolve_ortho", lambda *a, **k: self.ortho),
                mock.patch.object(dem_worker, "vs_export_zip", export),
                mock.patch.object(ui.QtWidgets.QMessageBox, "question", side_effect=question),
                mock.patch.object(ui.QtWidgets.QMessageBox, "information")):
            patch.start()
            self.addCleanup(patch.stop)

    def names(self):
        return sorted(p.name for p in self.zips.glob("*.zip"))

    def export(self):
        self.w._update_vs_export_buttons()
        self.assertTrue(self.w.btnVsExport.isEnabled())
        self.w._on_vs_export()
        end = time.time() + 20
        while (self.w._side_jobs or self.w._vs_exporting) and time.time() < end:
            base.APP.processEvents()
        self.assertFalse(self.w._vs_exporting)

    def refetched_dsm(self):
        """取り直した DSM（中身は同じで、名前と時刻が違う）。"""
        path = str(Path(self.dsm).with_name("dsm_again.tif"))
        shutil.copyfile(self.dsm, path)
        os.utime(path, (1_900_000_000, 1_900_000_000))
        self.w._reset_vs_export_state()
        self.w._dsm_loader = DEMLoader().open_metadata(path)

    def test_reopened_project_is_already_exported(self):
        self.successful_result(self.configure())
        self.export()
        self.assertEqual(len(self.names()), 1)
        self.assertFalse(self.w.btnVsExport.isEnabled())
        self.w.close()
        self.w = self.new_widget()  # 前回の解析の DEM/DSM が自動で戻る
        self.assertEqual(self.w._terrain_loader.path, self.dem)
        self.assertFalse(self.w.btnVsExport.isEnabled())
        self.assertTrue(self.w.btnOpenWodmi.isEnabled())
        self.assertEqual(os.path.basename(self.w._vs_export_dir), self.names()[0])
        (self.zips / self.names()[0]).unlink()
        self.w._update_vs_export_buttons()
        self.assertTrue(self.w.btnVsExport.isEnabled())

    def test_refetched_same_data_reuses_the_zip(self):
        self.configure()
        self.export()
        self.refetched_dsm()
        self.answers = [Button.Yes]
        self.export()
        self.assertEqual(len(self.asked), 1)
        self.assertEqual(len(self.names()), 1)
        self.assertFalse(self.w.btnVsExport.isEnabled())
        self.assertTrue(self.w.btnOpenWodmi.isEnabled())

    def test_cancel_creates_nothing_and_no_creates_another(self):
        self.configure()
        self.export()
        self.refetched_dsm()
        self.answers = [Button.Cancel, Button.No]
        self.export()
        self.assertEqual(len(self.names()), 1)
        self.assertTrue(self.w.btnVsExport.isEnabled())
        self.export()
        self.assertEqual(len(self.names()), 2)

    def test_zip_from_an_older_version_is_recognized(self):
        self.configure()
        self.export()
        (self.zips / export_record.RECORD).unlink()
        self.w._reset_vs_export_state()
        self.answers = [Button.Yes]
        self.export()
        self.assertEqual(len(self.names()), 1)

    def test_different_dtm_dsm_or_las_is_exported_without_asking(self):
        self.configure()
        self.export()
        self.w._dsm_loader = None
        self.export()
        self.w._terrain_loader = DEMLoader().open_metadata(
            write_tif(self.out / "analysis_dem/vs/other.tif", [[1, 2], [3, 4]]))
        self.export()
        self.w._vs_las_paths = []
        self.export()
        self.assertEqual(self.asked, [])
        self.assertEqual(len(self.names()), 4)

    def test_missing_ortho_tiles_can_be_retried(self):
        self.configure()
        self.missing = 1
        self.export()
        self.assertTrue(self.w.btnVsExport.isEnabled())
        self.assertTrue(self.w.btnOpenWodmi.isEnabled())
        self.missing = 0
        self.export()
        self.assertEqual(self.asked, [])
        self.assertEqual(len(self.names()), 2)
        self.assertFalse(self.w.btnVsExport.isEnabled())

    def test_dsm_button_state_survives_the_check(self):
        self.configure()
        for enabled in (False, True):
            self.w.btnBrowseDsm.setEnabled(enabled)
            self.w._reset_vs_export_state()
            (self.zips / export_record.RECORD).unlink(missing_ok=True)
            for path in self.zips.glob("*.zip"):
                path.unlink()
            self.export()
            self.assertEqual(self.w.btnBrowseDsm.isEnabled(), enabled)

    def test_failed_export_keeps_existing_zips(self):
        self.configure()
        self.export()
        kept = (self.zips / self.names()[0]).read_bytes()
        self.w._dsm_loader = None
        with mock.patch.object(dem_worker, "vs_export_zip", side_effect=dem_worker.DemFetchError("x")):
            self.export()
        self.assertEqual((self.zips / self.names()[0]).read_bytes(), kept)
        self.assertEqual(len(self.names()), 1)


class ZipNameTests(unittest.TestCase):
    setUp = base.AnalysisRestoreTests.setUp
    tearDown = base.AnalysisRestoreTests.tearDown
    new_widget = base.AnalysisRestoreTests.new_widget

    def test_number_follows_the_largest_one(self):
        folder = self.out / "zip"
        names = [export_record.reserve_zip_path(str(folder), "20261213")[1] for _ in range(3)]
        self.assertEqual(names, ["FOL_20261213-all.zip", "FOL_20261213_2-all.zip",
                                 "FOL_20261213_3-all.zip"])
        (folder / names[0]).unlink()
        (folder / names[1]).unlink()
        self.assertEqual(export_record.reserve_zip_path(str(folder), "20261213")[1],
                         "FOL_20261213_4-all.zip")
        self.assertEqual(export_record.reserve_zip_path(str(folder), "20261214")[1],
                         "FOL_20261214-all.zip")

    def test_rebuilt_dsm_has_identical_bytes(self):
        """VS の DSM は取得のたびに LAS から作り直すので、中身が同じでないと照合できない。"""
        las = vs_lp.laspy.create(point_format=3, file_version="1.2")
        rng = np.random.default_rng(1)
        las.header.scales = [0.01, 0.01, 0.01]
        las.x, las.y, las.z = (rng.uniform(0, 50, 5000) for _ in range(3))
        las.write(str(self.out / "tile.las"))
        made = []
        for name in ("d1.tif", "d2.tif"):
            vs_lp.las_to_dsm(str(self.out / "tile.las"), str(self.out / name))
            made.append((self.out / name).read_bytes())
        self.assertEqual(*made)

    def test_rebuilt_merge_has_identical_bytes(self):
        tiles = [write_tif(self.out / f"t{x}.tif", [[x, 1], [2, 3]], x=x) for x in (0, 2)]
        made = []
        for name in ("m1.tif", "m2.tif"):
            vs_lp.merge_tifs(tiles, str(self.out / name))
            made.append((self.out / name).read_bytes())
        self.assertEqual(*made)

    def test_broken_files_are_ignored(self):
        folder = self.out / "zip"
        folder.mkdir(parents=True)
        (folder / "FOL_20261213-all.zip").write_bytes(b"partial")
        for text in ("", "[]", '{"FOL_20261213-all.zip": 1}', '{"../x": {"zip": null}}'):
            (folder / export_record.RECORD).write_text(text, encoding="utf-8")
            self.assertEqual(export_record.find_recorded(str(folder), self.dem, None, ()), "")
            self.assertEqual(export_record.find_same_content(str(folder), self.dem, None, ()), "")


if __name__ == "__main__":
    unittest.main()
