"""CS Map / CS Valley are made with the analysis and kept in its run folder.

They are offered in Layer Settings for the selected analysis and drawn by the
plugin in the preview. The run's group in the Layers panel holds a copy of each,
checked while the preview draws it.
"""
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from osgeo import gdal, osr
from qgis.PyQt.QtCore import QEventLoop, QTimer
from qgis.core import QgsCoordinateReferenceSystem, QgsProject, QgsRectangle
import numpy as np

from forestry_operations_lite import forestry_operations_lite_dockwidget as ui
from forestry_operations_lite.analysis_worker import TerrainAnalysisWorker
from forestry_operations_lite.terrain.cs_valley import BACKGROUND_ALPHA, cs_valley
import test_analysis_restore as base
import test_analysis_zoom as zoom

PREFIX = ui._CS_MAP_CHOICE_PREFIX
CS_MAP = PREFIX + "cs_map"
CS_VALLEY = PREFIX + "cs_valley"
RED, BLUE, GREEN = (200, 30, 30), (30, 30, 200), (30, 160, 30)


def write_rgba(path, rgb, alpha=255):
    ds = gdal.GetDriverByName("GTiff").Create(str(path), 10, 10, 4, gdal.GDT_Byte)
    ds.SetGeoTransform((0, 100, 0, 1000, 0, -100))
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(6676)
    ds.SetProjection(srs.ExportToWkt())
    for band, value in enumerate(tuple(rgb) + (alpha,), start=1):
        ds.GetRasterBand(band).WriteArray(np.full((10, 10), value, np.uint8))
    ds = None
    return str(path)


class CsProductsTests(unittest.TestCase):
    setUp_base = base.AnalysisRestoreTests.setUp
    new_widget = base.AnalysisRestoreTests.new_widget
    tearDown = base.AnalysisRestoreTests.tearDown
    run_folder = zoom.AnalysisZoomTests.run_folder

    def choose(self, key):
        zoom.AnalysisZoomTests.choose(self, key)
        base.APP.processEvents()  # the lists follow once the switch has finished

    def setUp(self):
        self.setUp_base()
        self.preview = self.w.preview_canvas
        self.preview.resize(400, 400)
        self.preview.setDestinationCrs(QgsCoordinateReferenceSystem("EPSG:6676"))
        self.preview.setExtent(QgsRectangle(0, 0, 1000, 1000))
        self.w.spinTileOpacity.setValue(100)
        self.w.btnTileLayerVis.setChecked(True)
        self.w.chkCsMapAddTile.setChecked(True)
        self.w.chkCsPreferValley.setChecked(False)
        self.run_folder("0001", 0, 1000)
        self.run_folder("0002", 0, 1000)
        self.run_folder("0003", 0, 1000)
        self.files = {
            "1map": write_rgba(self.out / "0001/cs_map.tif", RED),
            "1valley": write_rgba(self.out / "0001/cs_valley.tif", BLUE),
            "2map": write_rgba(self.out / "0002/cs_map.tif", GREEN),
        }
        self.w._refresh_analysis_combo(select_latest=False)

    def pick(self, combo, data):
        """What the user does in a Layer Settings list."""
        index = combo.findData(data)
        self.assertGreaterEqual(index, 0, data)
        combo.setCurrentIndex(index)
        combo.activated.emit(index)
        # the lists are connected to the display once start-up has finished
        self.w.apply_layer_display()

    def offered(self, combo):
        return [combo.itemData(i) for i in range(combo.count())
                if (combo.itemData(i) or "").startswith(PREFIX)]

    def drawn_sources(self):
        return [lyr.source() for lyr in self.preview.layers()]

    def project_sources(self):
        return [lyr.source() for lyr in QgsProject.instance().mapLayers().values()]

    def colour(self):
        loop = QEventLoop()
        self.preview.mapCanvasRefreshed.connect(loop.quit)
        QTimer.singleShot(5000, loop.quit)
        self.preview.refresh()
        loop.exec()
        self.preview.mapCanvasRefreshed.disconnect(loop.quit)
        image = self.preview.grab().toImage()
        # the middle of the preview carries an overlay: look beside it
        return image.pixelColor(image.width() // 4, image.height() // 4).name()

    def test_the_selected_analysis_offers_its_own(self):
        self.choose("0001")
        for combo in (self.w.cmbTileLayer, self.w.cmbBackgroundLayer):
            self.assertEqual(self.offered(combo), [CS_MAP, CS_VALLEY])
        self.assertEqual(self.w.cmbTileLayer.itemText(
            self.w.cmbTileLayer.findData(CS_VALLEY)), "CS Valley")
        self.choose("0002")
        self.assertEqual(self.offered(self.w.cmbTileLayer), [CS_MAP])
        self.choose("0003")
        self.assertEqual(self.offered(self.w.cmbTileLayer), [])

    def group_cs(self):
        """CS copies in the selected run's group: source → checked."""
        group = self.w._terrain_layer_group
        if group is None:
            return {}
        return {n.layer().source(): n.itemVisibilityChecked() for n in group.findLayers()
                if n.layer() is not None and os.path.basename(n.layer().source()).startswith("cs_")}

    def test_drawn_in_the_preview_and_shown_in_the_run_group(self):
        self.choose("0001")
        self.pick(self.w.cmbTileLayer, CS_MAP)
        self.assertIn(self.files["1map"], self.drawn_sources())
        # a copy shows it in the run's group, not as another Layer Settings choice
        self.assertEqual(self.group_cs(),
                         {self.files["1map"]: True, self.files["1valley"]: False})
        node = self.w._terrain_layer_group.findLayer(
            self.w._cs_group_layer_ids[self.files["1map"]])
        tile_ids = [self.w.cmbTileLayer.itemData(i) for i in range(self.w.cmbTileLayer.count())]
        self.assertNotIn(node.layerId(), tile_ids)
        # the preview draws its own layer, so the copy can go without harm
        self.assertNotIn(node.layerId(), [lyr.id() for lyr in self.preview.layers()])
        self.colour()  # the first grab lays out the window
        self.assertEqual(self.colour(), "#c81e1e")
        # not drawn any more: unchecked, but kept in the group
        self.pick(self.w.cmbTileLayer, "")
        self.assertEqual(self.group_cs(),
                         {self.files["1map"]: False, self.files["1valley"]: False})
        self.assertNotIn(self.files["1map"], self.drawn_sources())

    def test_the_run_group_follows_the_selected_analysis(self):
        self.choose("0001")
        self.pick(self.w.cmbTileLayer, CS_MAP)
        self.choose("0002")
        self.assertEqual(self.group_cs(), {self.files["2map"]: True})
        self.choose("0003")  # no CS Map there
        self.assertEqual(self.group_cs(), {})

    def test_switching_analysis_draws_that_analysis_s_file(self):
        self.choose("0001")
        self.pick(self.w.cmbTileLayer, CS_MAP)
        self.choose("0002")
        self.assertEqual(self.w.cmbTileLayer.currentData(), CS_MAP)
        self.assertIn(self.files["2map"], self.drawn_sources())
        self.assertNotIn(self.files["1map"], self.drawn_sources())
        # the file of the analysis left is closed
        self.assertEqual(list(self.w._cs_map_layers), [self.files["2map"]])
        self.colour()
        self.assertEqual(self.colour(), "#1ea01e")

    def test_choice_comes_back_with_an_analysis_that_has_it(self):
        self.choose("0001")
        self.pick(self.w.cmbTileLayer, CS_VALLEY)
        self.choose("0002")  # no CS Valley here
        self.assertEqual(self.w.cmbTileLayer.currentData(), "")
        self.choose("0001")
        self.assertEqual(self.w.cmbTileLayer.currentData(), CS_VALLEY)
        self.assertIn(self.files["1valley"], self.drawn_sources())

    def test_choosing_something_else_forgets_it(self):
        self.choose("0001")
        self.pick(self.w.cmbTileLayer, CS_VALLEY)
        self.choose("0002")
        self.pick(self.w.cmbTileLayer, "")
        self.choose("0001")
        self.assertEqual(self.w.cmbTileLayer.currentData(), "")
        self.assertEqual(self.w._cs_map_layers, {})

    def test_the_choice_is_saved_in_the_project(self):
        self.choose("0001")
        self.pick(self.w.cmbTileLayer, CS_VALLEY)
        self.w._save_layer_settings_to_project()
        self.choose("0003")  # as after opening the project: nothing remembered yet
        self.w._cs_wanted.clear()
        self.w._restore_layer_combos_from_project()
        self.assertEqual(self.w.cmbTileLayer.currentData(), "")
        self.choose("0001")
        self.assertEqual(self.w.cmbTileLayer.currentData(), CS_VALLEY)

    def test_set_as_layer_after_the_analysis(self):
        self.choose("0001")
        self.w._set_cs_product_as_layer(["cs_map", "cs_valley"])
        self.assertEqual(self.w.cmbTileLayer.currentData(), CS_MAP)
        self.w.chkCsPreferValley.setChecked(True)
        self.w._set_cs_product_as_layer(["cs_map", "cs_valley"])
        self.assertEqual(self.w.cmbTileLayer.currentData(), CS_VALLEY)
        self.w._set_cs_product_as_layer(["cs_map"])  # CS Valley was not made
        self.assertEqual(self.w.cmbTileLayer.currentData(), CS_MAP)
        self.assertIn(self.files["1map"], self.drawn_sources())
        # 描画のオン・オフは変えない：表示ボタンがオフなら、オフのまま
        self.pick(self.w.cmbTileLayer, "")
        self.w.btnTileLayerVis.setChecked(False)
        self.w._set_cs_product_as_layer(["cs_map"])
        self.assertEqual(self.w.cmbTileLayer.currentData(), CS_MAP)
        self.assertFalse(self.w.btnTileLayerVis.isChecked())
        self.assertNotIn(self.files["1map"], self.drawn_sources())
        self.pick(self.w.cmbTileLayer, "")
        self.w.chkCsMapAddTile.setChecked(False)
        self.w._set_cs_product_as_layer(["cs_map", "cs_valley"])
        self.assertEqual(self.w.cmbTileLayer.currentData(), "")

    def test_closing_the_project_closes_the_files(self):
        self.choose("0001")
        self.pick(self.w.cmbTileLayer, CS_MAP)
        QgsProject.instance().clear()
        self.assertEqual(self.w._cs_map_layers, {})
        self.assertNotIn(self.files["1map"], self.drawn_sources())

    def test_export_to_project_takes_them_along_unchecked(self):
        self.choose("0001")
        self.pick(self.w.cmbTileLayer, CS_MAP)
        with mock.patch.object(ui.ForestryOperationsLiteDockWidget,
                               "_ask_archive_name", return_value="north"):
            self.w._on_export_clicked()
        base.APP.processEvents()
        group = self.w._named_export_group(self.w._archive_key("north"))
        self.assertIsNotNone(group)
        archive = self.out / "archive" / "north"
        nodes = group.findLayers()
        self.assertEqual([n.layer().name() for n in nodes[-2:]], ["CS Map", "CS Valley"])
        self.assertEqual([n.layer().source() for n in nodes[-2:]],
                         [str(archive / "cs_map.tif"), str(archive / "cs_valley.tif")])
        self.assertFalse(any(n.itemVisibilityChecked() for n in nodes[-2:]))
        self.assertFalse((self.out / "0001").exists())
        # the preview now uses the Named Export's own copy
        self.assertEqual(self.w.cmbTileLayer.currentData(), CS_MAP)
        self.assertIn(str(archive / "cs_map.tif"), self.drawn_sources())

    def test_coarse_dem_greys_the_checks_out(self):
        self.w._update_cs_products_state()
        self.assertTrue(self.w.chkCsMap.isEnabled())
        self.w._dem_path = ui.DemBrowserDialog.GSI_DEM5A_SENTINEL
        self.w._update_cs_products_state()
        for chk in (self.w.chkCsMap, self.w.chkCsValley,
                    self.w.chkCsMapAddTile, self.w.chkCsPreferValley):
            self.assertFalse(chk.isEnabled())
        self.w._dem_path = ""
        self.w._terrain_loader = SimpleNamespace(cell_size=5.0, path="")
        self.assertFalse(self.w._cs_products_allowed())
        self.w._terrain_loader = SimpleNamespace(cell_size=0.5, path="")
        self.assertTrue(self.w._cs_products_allowed())


class CsComputationTests(unittest.TestCase):
    def test_cs_valley_keeps_the_valleys_and_fades_the_rest(self):
        rgba = np.zeros((20, 20, 4), np.uint8)
        rgba[..., 3] = 255
        rgba[:, :10, :3] = BLUE   # valley blue
        rgba[:, 10:, :3] = RED    # ridge red
        rgba[0, 0, 3] = 0         # outside the data
        image = cs_valley(rgba, 0.5)
        self.assertEqual(image[10, 0, 3], 255)
        self.assertEqual(image[10, 19, 3], int(BACKGROUND_ALPHA * 255))
        self.assertEqual(image[0, 0, 3], 0)
        np.testing.assert_array_equal(image[..., :3], rgba[..., :3])

    def run_worker(self, **cs):
        y, x = np.mgrid[0:60, 0:60]
        dem = SimpleNamespace(
            data=(np.sin(x / 6.0) * 5 + y * 0.3).astype(np.float64),
            gt=(0, 0.5, 0, 30, 0, -0.5), cell_size=0.5)
        srs = osr.SpatialReference()
        srs.ImportFromEPSG(6676)
        dem.crs_wkt = srs.ExportToWkt()
        params = {"stability": False, "valley": False, "flow": False,
                  "flow_method": "d8", **cs}
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        worker = TerrainAnalysisWorker(dem, None, params, temp.name)
        saved = []
        with mock.patch("forestry_operations_lite.analysis_worker.ti.build_integrated_index",
                        return_value={"integrated_risk_index": None,
                                      "integrated_high_risk": None}):
            worker._compute(saved)
        return {label: path for label, path, _kind in saved}, temp.name

    def test_the_analysis_makes_only_the_checked_ones(self):
        saved, folder = self.run_worker(cs_map=False, cs_valley=False)
        self.assertNotIn("CS Map", saved)
        self.assertFalse(os.path.exists(os.path.join(folder, "cs_map.tif")))
        saved, folder = self.run_worker(cs_map=False, cs_valley=True)
        self.assertEqual(list(saved).count("CS Valley"), 1)
        self.assertNotIn("CS Map", saved)
        ds = gdal.Open(saved["CS Valley"])
        self.assertEqual((ds.RasterCount, ds.RasterXSize), (4, 60))
        ds = None
        saved, folder = self.run_worker(cs_map=True, cs_valley=True)
        self.assertEqual(os.path.basename(saved["CS Map"]), "cs_map.tif")
        self.assertEqual(os.path.basename(saved["CS Valley"]), "cs_valley.tif")


if __name__ == "__main__":
    unittest.main()
