"""Choosing an analysis in the list shows its extent in the preview."""
import unittest
from unittest import mock

from osgeo import gdal, ogr, osr
from qgis.PyQt import QtWidgets
from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtTest import QTest
from qgis.core import QgsCoordinateReferenceSystem, QgsRectangle
import numpy as np

from forestry_operations_lite import forestry_operations_lite_dockwidget as ui
import test_analysis_restore as base

VIEW = QgsRectangle(450, 450, 550, 550)


class AnalysisZoomTests(unittest.TestCase):
    setUp_base = base.AnalysisRestoreTests.setUp
    new_widget = base.AnalysisRestoreTests.new_widget
    tearDown = base.AnalysisRestoreTests.tearDown

    def setUp(self):
        self.setUp_base()
        self.preview = self.w.preview_canvas
        self.preview.resize(400, 400)
        self.preview.setDestinationCrs(QgsCoordinateReferenceSystem("EPSG:6676"))
        self.run_folder("0001", 0, 1000)
        self.run_folder("0002", 10, 1000)   # nearly the same place
        self.run_folder("0003", 400, 2000)  # overlaps, but differs
        self.run_folder("archive/north", 5000, 1000)
        self.w._refresh_analysis_combo(select_latest=False)

    def run_folder(self, name, origin, size):
        folder = self.out / name
        folder.mkdir(parents=True)
        # a real run holds several rasters and vectors of the same area
        for name in ("hillshade", "stability_fs", "twi"):
            ds = gdal.GetDriverByName("GTiff").Create(
                str(folder / f"{name}.tif"), 10, 10, 1, gdal.GDT_Float32)
            ds.SetGeoTransform((origin, size / 10, 0, origin + size, 0, -size / 10))
            srs = osr.SpatialReference()
            srs.ImportFromEPSG(6676)
            ds.SetProjection(srs.ExportToWkt())
            ds.GetRasterBand(1).WriteArray(np.ones((10, 10), np.float32))
            ds = None
        vector = ogr.GetDriverByName("GPKG").CreateDataSource(str(folder / "valley_zones.gpkg"))
        layer = vector.CreateLayer("valley_zones", srs, ogr.wkbPolygon)
        feature = ogr.Feature(layer.GetLayerDefn())
        feature.SetGeometry(ogr.CreateGeometryFromWkt(
            f"POLYGON(({origin} {origin},{origin + size / 2} {origin},"
            f"{origin + size / 2} {origin + size / 2},{origin} {origin}))"))
        layer.CreateFeature(feature)
        vector = None

    def choose(self, key):
        """What QComboBox does when the user picks an item."""
        combo = self.w.cmbAnalysisNumber
        index = combo.findData(key)
        self.assertGreater(index, 0, key)
        combo.setCurrentIndex(index)
        combo.activated.emit(combo.currentIndex())

    def assert_shows(self, origin, size):
        extent = self.preview.extent()
        self.assertTrue(extent.contains(
            QgsRectangle(origin, origin, origin + size, origin + size).buffered(-1)))
        # the canvas may be wide: the shorter side fits the analysis
        self.assertLess(min(extent.width(), extent.height()), size * 1.2)

    def test_choosing_shows_the_whole_extent_even_if_partly_visible(self):
        self.preview.setExtent(VIEW)
        self.choose("0001")
        self.assert_shows(0, 1000)
        self.preview.setExtent(VIEW)
        self.choose("0003")
        self.assert_shows(400, 2000)

    def test_nearly_the_same_extent_keeps_the_place(self):
        self.choose("0001")
        self.preview.setExtent(VIEW)
        before = self.preview.extent()
        self.choose("0002")
        self.assertEqual(self.preview.extent(), before)
        # choosing it again shows all of it
        self.choose("0002")
        self.assert_shows(10, 1000)

    def test_clicking_the_current_run_again_when_zoomed_in(self):
        self.choose("0001")
        self.preview.setExtent(QgsRectangle(480, 480, 500, 500))
        combo = self.w.cmbAnalysisNumber
        self.w.show()
        combo.showPopup()
        base.APP.processEvents()
        QTest.qWait(QtWidgets.QApplication.doubleClickInterval() + 100)
        view = combo.view()
        rect = view.visualRect(combo.model().index(combo.currentIndex(), 0))
        QTest.mouseMove(view.viewport(), rect.center())
        QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton,
                         Qt.KeyboardModifier.NoModifier, rect.center())
        base.APP.processEvents()
        self.assertEqual(combo.currentData(), "0001")
        self.assert_shows(0, 1000)

    def test_same_extent_out_of_view_is_shown(self):
        self.choose("0001")
        self.preview.setExtent(QgsRectangle(90000, 90000, 90100, 90100))
        self.choose("0002")
        self.assert_shows(10, 1000)

    def test_list_updates_do_not_move_the_preview(self):
        self.choose("0001")
        self.preview.setExtent(VIEW)
        before = self.preview.extent()
        self.w._refresh_analysis_combo(select_latest=False)
        self.w._refresh_analysis_combo(select_latest=True)
        self.assertEqual(self.preview.extent(), before)

    def test_named_export(self):
        self.choose("0001")
        self.preview.setExtent(VIEW)
        before = self.preview.extent()
        with mock.patch.object(ui.ForestryOperationsLiteDockWidget,
                               "_confirm_named_export_load", return_value=False):
            self.choose("archive/north")
        self.assertEqual(self.w.cmbAnalysisNumber.currentData(), "0001")
        self.assertEqual(self.preview.extent(), before)
        with mock.patch.object(ui.ForestryOperationsLiteDockWidget,
                               "_confirm_named_export_load", return_value=True):
            self.choose("archive/north")
        self.assert_shows(5000, 1000)

    def test_lock_follows_the_chosen_analysis(self):
        self.choose("0001")
        self.w.chkMapLock.setChecked(True)
        # saved on closing: do not leave it on for other tests
        self.addCleanup(ui.QSettings().setValue, self.w._SK + "/map_locked", False)
        self.choose("0003")
        self.assert_shows(400, 2000)
        self.assertAlmostEqual(self.w._lock_analysis_extent.xMinimum(), 400, places=3)


if __name__ == "__main__":
    unittest.main()
