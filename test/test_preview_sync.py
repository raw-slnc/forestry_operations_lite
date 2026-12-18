"""The preview and the QGIS main map move together only when a button is pressed."""
from types import SimpleNamespace
import unittest

from qgis.PyQt import QtWidgets
from qgis.PyQt.QtCore import QEventLoop, QTimer
from qgis.core import (
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsProject,
    QgsRectangle,
    QgsVectorLayer,
)
from qgis.gui import QgsMapCanvas
from qgis.testing import start_app

from forestry_operations_lite import forestry_operations_lite_dockwidget as ui

APP = start_app()


class PreviewSyncTests(unittest.TestCase):
    def setUp(self):
        QgsProject.instance().clear()
        self.window = QtWidgets.QMainWindow()
        self.main = QgsMapCanvas(self.window)
        self.main.resize(400, 300)
        self.main.setDestinationCrs(QgsCoordinateReferenceSystem("EPSG:6676"))
        self.main.setExtent(QgsRectangle(0, 0, 4000, 3000))
        self.w = ui.ForestryOperationsLiteDockWidget(SimpleNamespace(
            mapCanvas=lambda: self.main, mainWindow=lambda: self.window))
        self.w._initializing = False
        self.preview = self.w.preview_canvas
        self.preview.resize(400, 300)
        self.w._sync_main_to_preview()

    def tearDown(self):
        self.w.close()
        self.w.deleteLater()
        APP.processEvents()
        self.window.deleteLater()
        QgsProject.instance().clear()

    def assert_same_place(self, a, b):
        self.assertAlmostEqual(a.center().x(), b.center().x(), delta=1)
        self.assertAlmostEqual(a.center().y(), b.center().y(), delta=1)
        self.assertAlmostEqual(a.scale() / b.scale(), 1, places=3)

    def test_rendering_settings(self):
        self.assertTrue(self.preview.isCachingEnabled())
        self.assertTrue(self.preview.isParallelRenderingEnabled())

    def test_moving_one_map_leaves_the_other(self):
        before = self.main.extent()
        self.preview.setExtent(QgsRectangle(9000, 9000, 9400, 9300))
        self.assertEqual(self.main.extent(), before)
        before = self.preview.extent()
        self.main.setExtent(QgsRectangle(-5000, -5000, -4000, -4000))
        self.assertEqual(self.preview.extent(), before)

    def test_buttons_match_each_way(self):
        self.preview.setExtent(QgsRectangle(9000, 9000, 9400, 9300))
        self.w.btnMainFromPreview.click()
        self.assertAlmostEqual(self.main.center().x(), 9200, delta=1)
        self.assert_same_place(self.main, self.preview)
        self.main.setExtent(QgsRectangle(-5000, -5000, -4000, -4000))
        self.w.btnPreviewFromMain.click()
        self.assertAlmostEqual(self.preview.center().x(), -4500, delta=1)
        self.assert_same_place(self.main, self.preview)

    def test_layer_changes_keep_the_preview_place(self):
        layer = QgsVectorLayer("Point?crs=EPSG:6676", "points", "memory")
        QgsProject.instance().addMapLayer(layer)
        self.preview.setExtent(QgsRectangle(9000, 9000, 9400, 9300))
        before = self.preview.extent()
        self.w._refresh_preview_canvas()
        self.w.btnBgLayerVis.click()
        self.w.apply_layer_display()
        self.assertEqual(self.preview.extent(), before)

    def test_lock_disables_the_button_and_unlock_leaves_the_main_map(self):
        self.w.chkMapLock.setChecked(True)
        self.assertFalse(self.w.btnPreviewFromMain.isEnabled())
        self.assertTrue(self.w.btnMainFromPreview.isEnabled())
        self.preview.setExtent(QgsRectangle(9000, 9000, 9400, 9300))
        before = self.main.extent()
        self.w.chkMapLock.setChecked(False)
        self.assertTrue(self.w.btnPreviewFromMain.isEnabled())
        self.assertEqual(self.main.extent(), before)

    def test_crs_follows_and_keeps_the_preview_place(self):
        self.preview.setExtent(QgsRectangle(9000, 9000, 9400, 9300))
        old, centre = self.main.mapSettings().destinationCrs(), self.preview.center()
        new = QgsCoordinateReferenceSystem("EPSG:3857")
        self.main.setDestinationCrs(new)
        self.assertEqual(self.preview.mapSettings().destinationCrs(), new)
        expected = QgsCoordinateTransform(old, new, QgsProject.instance()).transform(centre)
        self.assertAlmostEqual(self.preview.center().x(), expected.x(), delta=2)
        self.assertAlmostEqual(self.preview.center().y(), expected.y(), delta=2)

    def test_opening_a_project_shows_the_main_map_place_once(self):
        self.main.setExtent(QgsRectangle(-5000, -5000, -4000, -4000))
        self.w._on_project_read()
        self.assert_same_place(self.main, self.preview)

    def test_opacity_change_is_drawn_despite_the_cache(self):
        layer = QgsVectorLayer("Polygon?crs=EPSG:6676", "area", "memory")
        from qgis.core import QgsFeature, QgsGeometry
        feature = QgsFeature()
        feature.setGeometry(QgsGeometry.fromRect(QgsRectangle(-9e3, -9e3, 9e3, 9e3)))
        layer.dataProvider().addFeatures([feature])
        layer.updateExtents()
        QgsProject.instance().addMapLayer(layer)
        self.w._refresh_layer_combos()
        combo = self.w.cmbGpkgLayer
        index = combo.findData(layer.id())
        self.assertGreaterEqual(index, 0)
        combo.setCurrentIndex(index)
        self.w.spinGpkgOpacity.setValue(100)
        self.w.apply_layer_display()

        def colour():
            # refresh() starts drawing from a timer, so wait for the signal.
            loop = QEventLoop()
            self.preview.mapCanvasRefreshed.connect(loop.quit)
            QTimer.singleShot(5000, loop.quit)
            self.preview.refresh()
            loop.exec()
            self.preview.mapCanvasRefreshed.disconnect(loop.quit)
            image = self.preview.grab().toImage()
            return image.pixelColor(image.width() // 4, image.height() // 4).name()

        colour()  # the first grab lays out the window, which resizes the canvas
        full = colour()
        self.assertNotEqual(full, "#ffffff")
        self.w.spinGpkgOpacity.setValue(20)
        self.w.apply_layer_display()
        self.assertNotEqual(colour(), full)


if __name__ == "__main__":
    unittest.main()
