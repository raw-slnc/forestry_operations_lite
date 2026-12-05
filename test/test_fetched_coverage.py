"""Reusable fetched areas are read from the files in the output folder."""

import os
import tempfile
import unittest

from osgeo import gdal
from qgis.core import QgsCoordinateReferenceSystem, QgsGeometry, QgsRectangle
from qgis.gui import QgsMapCanvas
from qgis.testing import start_app

from forestry_operations_lite.fetched_coverage import (
    coverage_sources,
    fetched_boxes,
    fetched_pieces,
)
from forestry_operations_lite.raster_coverage_overlay import RasterCoverageOverlay


QGIS_APP = start_app()


def _tif(path, x0, y1, columns=10, rows=10, cell=1.0):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    dataset = gdal.GetDriverByName("GTiff").Create(path, columns, rows, 1, gdal.GDT_Float32)
    dataset.SetGeoTransform((x0, cell, 0.0, y1, 0.0, -cell))
    dataset = None


class FetchedCoverageTests(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.out = self._tmp.name

    def tearDown(self):
        self._tmp.cleanup()

    def test_reusable_tiles_and_files_only(self):
        _tif(os.path.join(self.out, "tiles", "vs_dem", "grid_2020", "08OE6699.tif"), 0, 10)
        _tif(os.path.join(self.out, "tiles", "nagano_sabo_dem", "E1-c7.tif"), 10, 10)
        _tif(os.path.join(self.out, "analysis_dem", "netherlands", "ahn_dtm_20261201_000000.tif"), 0, 10)
        _tif(os.path.join(self.out, "analysis_dem", "netherlands", "ahn_dsm_20261201_000000.tif"), 0, 10)
        _tif(os.path.join(self.out, "vs_lp_ground", "08OE6699_dsm.tif"), 0, 10)
        # Not reused: merged files, GSI tiles, and the merged VS DSM.
        _tif(os.path.join(self.out, "analysis_dem", "vs", "vs_grid_20261201_000000.tif"), 50, 60)
        _tif(os.path.join(self.out, "analysis_dem", "gsi", "gsi_dem1a_20261201_000000_utm54.tif"), 50, 60)
        _tif(os.path.join(self.out, "vs_lp_ground", "vs_dsm_20261201_000000.tif"), 50, 60)

        dem = fetched_boxes(self.out, "dem")
        self.assertEqual(sorted(dem), [6676, 28992])
        self.assertEqual(sorted(dem[6676]), [(0.0, 0.0, 10.0, 10.0), (10.0, 0.0, 20.0, 10.0)])
        self.assertEqual(dem[28992], [(0.0, 0.0, 10.0, 10.0)])

        dsm = fetched_boxes(self.out, "dsm")
        self.assertEqual(dsm, {6676: [(0.0, 0.0, 10.0, 10.0)], 28992: [(0.0, 0.0, 10.0, 10.0)]})

    def test_empty_or_missing_folder(self):
        self.assertEqual(fetched_boxes(self.out, "dem"), {})
        self.assertEqual(fetched_boxes(os.path.join(self.out, "missing"), "dsm"), {})
        self.assertEqual(fetched_pieces("", "dem"), [])

    def test_adjacent_tiles_become_one_piece_per_crs(self):
        _tif(os.path.join(self.out, "tiles", "nagano_sabo_dem", "a.tif"), 0, 10)
        _tif(os.path.join(self.out, "tiles", "nagano_rinmu_dem", "b.tif"), 10, 10)
        pieces = fetched_pieces(self.out, "dem")
        self.assertEqual(len(pieces), 1)
        geometry, crs = pieces[0]
        self.assertEqual(crs.authid(), "EPSG:6676")
        self.assertAlmostEqual(geometry.area(), 200.0)

    def test_only_the_chosen_source_is_shown(self):
        _tif(os.path.join(self.out, "tiles", "vs_dem", "grid_2020", "a.tif"), 0, 10)
        _tif(os.path.join(self.out, "analysis_dem", "netherlands", "ahn_dtm_1.tif"), 0, 10)
        _tif(os.path.join(self.out, "vs_lp_ground", "a_dsm.tif"), 0, 10)
        _tif(os.path.join(self.out, "analysis_dem", "netherlands", "ahn_dsm_1.tif"), 0, 10)

        # Nothing chosen: every source.
        self.assertIsNone(coverage_sources("dem", "", ""))
        self.assertEqual(sorted(fetched_boxes(self.out, "dem")), [6676, 28992])

        # VS chosen: VS only, and the paired VS DSM on the DSM side.
        sources = coverage_sources("dem", "__VS_LP_GRID__", "")
        self.assertEqual(sorted(fetched_boxes(self.out, "dem", sources)), [6676])
        sources = coverage_sources("dsm", "__VS_LP_GRID__", "")
        self.assertEqual(sorted(fetched_boxes(self.out, "dsm", sources)), [6676])

        # GSI, Terrarium or a local file: nothing of the other sources.
        for dem in ("__GSI_DEM__", "/data/local.tif"):
            self.assertEqual(coverage_sources("dem", dem, ""), ())
            self.assertEqual(coverage_sources("dsm", dem, ""), ())

        # A chosen DSM decides the DSM side.
        self.assertEqual(coverage_sources("dsm", "__GSI_DEM__", "__AHN_DSM__"),
                         ("__AHN_DSM__",))

    def test_removed_file_leaves_the_area(self):
        path = os.path.join(self.out, "tiles", "nagano_dchm", "E1-c7.tif")
        _tif(path, 0, 10)
        self.assertEqual(len(fetched_pieces(self.out, "dsm")), 1)
        os.remove(path)
        self.assertEqual(fetched_pieces(self.out, "dsm"), [])


class OverlayPiecesTests(unittest.TestCase):

    def test_pieces_in_different_crs_are_drawn_together(self):
        crs = QgsCoordinateReferenceSystem("EPSG:6676")
        canvas = QgsMapCanvas()
        canvas.resize(400, 300)
        canvas.setDestinationCrs(crs)
        canvas.setExtent(QgsRectangle(0, 0, 100, 100))
        overlay = RasterCoverageOverlay(canvas, "#2474d8", direction=1)
        overlay.set_pieces((
            (QgsGeometry.fromRect(QgsRectangle(10, 10, 40, 40)), crs),
            (QgsGeometry.fromRect(QgsRectangle(60, 60, 90, 90)), crs),
        ))
        bounds = overlay._outline.asGeometry().boundingBox()
        self.assertAlmostEqual(bounds.xMinimum(), 10.0, places=6)
        self.assertAlmostEqual(bounds.xMaximum(), 90.0, places=6)

        overlay.set_pieces(())
        self.assertTrue(overlay._lines.asGeometry().isEmpty())

    def test_overlapping_groups_draw_twice_and_keep_both_outlines(self):
        crs = QgsCoordinateReferenceSystem("EPSG:6676")
        canvas = QgsMapCanvas()
        canvas.resize(400, 300)
        canvas.setDestinationCrs(crs)
        canvas.setExtent(QgsRectangle(0, 0, 100, 100))
        overlay = RasterCoverageOverlay(canvas, "#e0ae00", directions=(1, -1))
        sabo = QgsGeometry.fromRect(QgsRectangle(10, 10, 60, 60))
        rinmu = QgsGeometry.fromRect(QgsRectangle(40, 40, 90, 90))
        overlay.set_groups(([(sabo, crs)], [(rinmu, crs)]))

        # Both outlines, including the parts inside the other area.
        outline = overlay._outline.asGeometry()
        self.assertAlmostEqual(outline.length(), 400.0, places=3)

        # Lines in the overlap are drawn by both groups (twice as long there).
        overlap = QgsGeometry.fromRect(QgsRectangle(40, 40, 60, 60))
        only_sabo = QgsGeometry.fromRect(QgsRectangle(10, 10, 30, 30))
        lines = overlay._lines.asGeometry()
        in_overlap = sum(QgsGeometry(part.clone()).intersection(overlap).length()
                         for part in lines.constParts())
        in_sabo = sum(QgsGeometry(part.clone()).intersection(only_sabo).length()
                      for part in lines.constParts())
        self.assertGreater(in_sabo, 0.0)
        self.assertAlmostEqual(in_overlap / in_sabo, 2.0, delta=0.25)

    def test_nagano_sources_use_one_direction_each(self):
        crs = QgsCoordinateReferenceSystem("EPSG:6676")
        canvas = QgsMapCanvas()
        canvas.resize(400, 300)
        canvas.setDestinationCrs(crs)
        canvas.setExtent(QgsRectangle(0, 0, 100, 100))
        overlay = RasterCoverageOverlay(canvas, "#e0ae00", directions=(1, -1))
        sabo = QgsGeometry.fromRect(QgsRectangle(0, 0, 60, 100))
        rinmu = QgsGeometry.fromRect(QgsRectangle(40, 0, 100, 100))
        overlay.set_groups(([(sabo, crs)], [(rinmu, crs)]), [(1,), (-1,)])

        lines = overlay._lines.asGeometry()

        def slopes(box):
            found = set()
            for i in range(lines.constGet().numGeometries()):
                part = lines.constGet().geometryN(i)
                a = part.pointN(0)
                b = part.pointN(part.numPoints() - 1)
                mid_x, mid_y = (a.x() + b.x()) / 2, (a.y() + b.y()) / 2
                if not (box.xMinimum() < mid_x < box.xMaximum()
                        and box.yMinimum() < mid_y < box.yMaximum()):
                    continue
                if abs(b.x() - a.x()) > 1e-6:
                    found.add(1 if (b.y() - a.y()) / (b.x() - a.x()) > 0 else -1)
            return found

        # One kind only: one direction.  Both kinds: the two cross.
        self.assertEqual(slopes(QgsRectangle(5, 5, 35, 95)), {1})
        self.assertEqual(slopes(QgsRectangle(65, 5, 95, 95)), {-1})
        self.assertEqual(slopes(QgsRectangle(42, 5, 58, 95)), {1, -1})

    def test_fetched_pieces_hide_the_yellow_mesh(self):
        crs = QgsCoordinateReferenceSystem("EPSG:6676")
        canvas = QgsMapCanvas()
        canvas.resize(400, 300)
        canvas.setDestinationCrs(crs)
        canvas.setExtent(QgsRectangle(0, 0, 100, 100))
        overlay = RasterCoverageOverlay(canvas, "#e0ae00", directions=(1, -1))
        overlay.set_geometry(QgsGeometry.fromRect(QgsRectangle(0, 0, 100, 100)), crs)
        overlay.set_exclusion_loaders(
            (), [(QgsGeometry.fromRect(QgsRectangle(0, 0, 100, 100)), crs)])
        self.assertTrue(overlay._lines.asGeometry().isEmpty())


if __name__ == "__main__":
    unittest.main()
