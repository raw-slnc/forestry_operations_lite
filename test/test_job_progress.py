"""Status text with repeating blocks for job stages without numbers."""
from pathlib import Path
import tempfile
import time
import unittest
from unittest import mock
import zipfile

from qgis.PyQt import QtWidgets
from qgis.PyQt.QtCore import QEventLoop, QTimer
from qgis.testing import start_app

from forestry_operations_lite import dem_worker
from forestry_operations_lite import forestry_operations_lite_dockwidget as ui
from forestry_operations_lite import vs_lp
from forestry_operations_lite.job_busy_text import BusyText, blocks
from test_merged_dem_reuse import write_tif

APP = start_app()


def wait(ms):
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


class BusyTextTests(unittest.TestCase):
    def setUp(self):
        self.label = QtWidgets.QLabel("Checking…")
        self.text = BusyText([self.label])
        self.text._timer.setInterval(20)

    def tearDown(self):
        self.text.stop()
        self.label.deleteLater()

    def test_blocks_fill_up_and_repeat(self):
        frames = [blocks(i) for i in range(18)]
        self.assertEqual(frames[0], "□□□□□□□□")
        self.assertEqual(frames[3], "■■■□□□□□")
        self.assertEqual(frames[8], "■■■■■■■■")
        self.assertEqual(frames[:9], frames[9:])

    def test_moves_only_for_stages_without_numbers(self):
        self.text.show("Checking Ortho…")
        first = self.label.text()
        self.assertTrue(first.startswith("Checking Ortho… "))
        wait(100)
        self.assertNotEqual(self.label.text(), first)
        self.text.set_busy(False)
        self.text.show("Ortho 1/4: 12/30MB…")
        wait(100)
        self.assertEqual(self.label.text(), "Ortho 1/4: 12/30MB…")

    def test_text_set_elsewhere_is_kept(self):
        self.label.setText("Cancelling…")
        wait(100)
        self.assertEqual(self.label.text(), "Cancelling…")


class JobTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.w = ui.ForestryOperationsLiteDockWidget(None)

    def tearDown(self):
        self.w.close()
        self.w.deleteLater()
        APP.processEvents()

    def run_job(self, start, label):
        """Start a job; returns (label text while running, finish arguments)."""
        finished, shown = [], []
        loop = QEventLoop()

        def done(*args):
            finished.append(args)
            label.setText("finished")
            QTimer.singleShot(300, loop.quit)

        start(done)
        QTimer.singleShot(300, lambda: shown.append(label.text()))
        QTimer.singleShot(5000, loop.quit)
        loop.exec()
        self.assertTrue(finished)
        self.assertEqual(label.text(), "finished")  # the blocks have stopped
        return shown[0], finished[0]

    def test_labels_of_the_jobs(self):
        def job(ctx):
            ctx.report("Checking…")
            time.sleep(0.5)

        def counting(ctx):
            ctx.report("3/9", counting=True)
            time.sleep(0.5)

        w = self.w
        text, _ = self.run_job(lambda d: w._start_dem_job(
            job, d, mirror_label=w.lblAnalysisStatus), w.lblDemInfo)
        self.assertIn("■", text)
        self.assertIn("■", w.lblAnalysisStatus.text())
        text, _ = self.run_job(lambda d: w._start_dem_job(counting, d), w.lblDemInfo)
        self.assertEqual(text, "3/9")
        # a job that reports nothing: blocks after the text already shown
        w.lblVsExportStatus.setText("Checking existing ZIPs…")
        text, _ = self.run_job(lambda d: w._start_side_job(
            "vs_export", lambda ctx: time.sleep(0.5), None, d,
            label=w.lblVsExportStatus), w.lblVsExportStatus)
        self.assertTrue(text.startswith("Checking existing ZIPs… "))
        self.assertIn("■", text)

    def test_error_reaches_the_caller(self):
        def job(ctx):
            time.sleep(0.4)
            raise dem_worker.DemFetchError("failed")

        _text, args = self.run_job(
            lambda d: self.w._start_dem_job(job, d), self.w.lblDemInfo)
        self.assertEqual(args, (None, False, "failed"))

    def worker(self):
        ctx = dem_worker.DemJobWorker(None)
        self.messages = []
        ctx.message.connect(self.messages.append)
        return ctx

    def export(self, ctx):
        dtm = write_tif(self.root / "dtm.tif", [[1, 2], [3, 4]])
        tiles = [write_tif(self.root / f"o{i}.tif", [[i, 2], [3, 4]]) for i in (1, 2)]
        (self.root / "tmp").mkdir()
        with mock.patch.object(vs_lp, "download_grid_tif", side_effect=tiles):
            return dem_worker.vs_export_zip(
                ctx, {"a": 2020, "b": 2021}, str(self.root / "tmp"),
                str(self.root / "zip"), dtm, None, [], {}, True)

    def test_export_reports_merge_and_zip_and_writes_the_same_files(self):
        result = self.export(self.worker())
        self.assertIn("Merging Ortho… 100%", self.messages)
        self.assertIn("Creating ZIP… 100%", self.messages)
        with zipfile.ZipFile(result["zip_path"]) as zf:
            self.assertIsNone(zf.testzip())
            self.assertEqual(zf.read("odm_dem/dtm.tif"), (self.root / "dtm.tif").read_bytes())
            self.assertIn("odm_orthophoto/odm_orthophoto.tif", zf.namelist())
            self.assertEqual(zf.getinfo("odm_dem/dtm.tif").compress_type, zipfile.ZIP_DEFLATED)

    def test_cancel_while_merging_or_zipping_is_a_cancel(self):
        for text in ("Merging Ortho… ", "Creating ZIP… "):
            with self.subTest(text), tempfile.TemporaryDirectory() as folder:
                self.root = Path(folder)
                ctx = self.worker()
                # 最初の割合が出たところで中止する
                ctx.message.connect(
                    lambda m, c=ctx, t=text: c.cancel() if m.startswith(t) else None)
                with self.assertRaises(dem_worker.DemFetchCancelled):
                    self.export(ctx)


if __name__ == "__main__":
    unittest.main()
