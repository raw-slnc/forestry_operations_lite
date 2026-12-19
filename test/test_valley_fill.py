"""沢地形（Valley Terrain）の集水は窪地を埋めた DEM で流す (unittest)。"""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

import numpy as np
from osgeo import gdal

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from forestry_operations_lite.terrain import analysis as ta
from forestry_operations_lite.analysis_worker import REUSE_GROUPS, TerrainAnalysisWorker
from forestry_operations_lite import forestry_operations_lite_dockwidget as ui
from test_dsm_flow import raster


def _channel_with_pit():
    """北から南へ下る斜面の真ん中に沢があり、途中を横切る高まりで窪地ができたDEM。"""
    rows, cols = 30, 15
    y = np.arange(rows, dtype=np.float64)[:, None]
    x = np.abs(np.arange(cols, dtype=np.float64) - cols // 2)[None, :]
    dem = 1000.0 - y * 2.0 + x * 3.0
    dem[13, :] += 6.0  # 沢を横切る高まり（その上が閉じた窪地になる）
    return dem


class FillDepressionsTests(unittest.TestCase):
    def test_no_cell_inside_is_left_without_a_way_down(self):
        dem = _channel_with_pit()
        inner = np.zeros(dem.shape, bool)
        inner[1:-1, 1:-1] = True
        self.assertTrue(((ta.d8_flow_direction(dem) == 0) & inner).any())
        filled = ta.fill_depressions(dem)
        self.assertFalse(((ta.d8_flow_direction(filled) == 0) & inner).any())

    def test_cells_are_only_raised_and_nodata_stays(self):
        dem = _channel_with_pit()
        dem[0, 0] = np.nan
        filled = ta.fill_depressions(dem)
        self.assertTrue(np.isnan(filled[0, 0]))
        ok = np.isfinite(dem)
        self.assertTrue((filled[ok] >= dem[ok]).all())
        # 窪地の外の斜面はそのまま
        self.assertEqual(filled[25, 0], dem[25, 0])

    def test_flats_get_a_tiny_slope_even_at_high_elevations(self):
        dem = np.full((5, 5), 3000.0)
        dem[0, :] = 2999.0  # 縁の一部だけ低い
        filled = ta.fill_depressions(dem.astype(np.float32))
        inner = ta.d8_flow_direction(filled)[1:-1, 1:-1]
        self.assertTrue((inner != 0).all())
        self.assertLess(np.nanmax(filled) - 3000.0, 0.01)


class ValleyWorkerTests(unittest.TestCase):
    def _twi(self, fill=True, method="d8"):
        dem = raster(_channel_with_pit(), gt=(0, 5, 0, 150, 0, -5))
        params = dict(flow_method=method, stability=False, valley=True, flow=False,
                      twi_thresh=8.0, min_area=100.0, fs_thresh=1.2,
                      plugin_version="test")
        with tempfile.TemporaryDirectory() as folder:
            worker = TerrainAnalysisWorker(dem, None, params, folder)
            patch = (mock.patch.object(ta, "fill_depressions", side_effect=lambda d, **_k: d.copy())
                     if not fill else mock.patch.object(ta, "fill_depressions", wraps=ta.fill_depressions))
            with patch as filler:
                worker._compute([])
            filler.assert_called_once()
            ds = gdal.Open(str(Path(folder, "twi.tif")))
            twi = ds.GetRasterBand(1).ReadAsArray()
            ds = None
        return twi

    def test_the_valley_goes_on_below_a_pit(self):
        for method in ("d8", "mfd", "dinf"):
            with self.subTest(method=method):
                below = (20, 7)
                self.assertGreater(self._twi(True, method)[below],
                                   self._twi(False, method)[below] + 1.0)

    def test_runs_from_before_the_fill_are_not_reused(self):
        fields = REUSE_GROUPS["valley"][0]
        self.assertIn("valley_dem", fields)
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, "twi.tif").write_bytes(b"")
            prev = dict(plugin_version="2.1.0", dem_preparation={}, analyses=["valley"],
                        flow_method="d8", twi_thresh=8.0, min_area=1000.0)
            now = dict(prev, valley=True, valley_dem="filled")
            target = {"params": prev, "folder": folder}
            self.assertEqual(
                ui.ForestryOperationsLiteDockWidget._reusable_groups(None, target, now, None), [])
            target["params"] = dict(prev, valley_dem="filled")
            self.assertEqual(
                ui.ForestryOperationsLiteDockWidget._reusable_groups(None, target, now, None),
                ["valley"])


if __name__ == "__main__":
    unittest.main()
