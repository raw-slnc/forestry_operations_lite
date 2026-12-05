"""Fetched data layout: moving the old folders and removing unused data."""

import json
import os
import tempfile
import unittest

from osgeo import gdal

from forestry_operations_lite.cache_layout import (
    collect_garbage,
    migrate_legacy_layout,
    record_fetch,
)


def _tif(path, x0, y1, size=10):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    dataset = gdal.GetDriverByName("GTiff").Create(path, size, size, 1, gdal.GDT_Float32)
    dataset.SetGeoTransform((x0, 1.0, 0.0, y1, 0.0, -1.0))
    dataset = None


class MigrateTests(unittest.TestCase):

    def test_old_folders_move_and_params_follow(self):
        with tempfile.TemporaryDirectory() as out:
            merged = os.path.join(out, "vs_lp_grid", "vs_grid_20261101_120000.tif")
            tile = os.path.join(out, "vs_lp_grid", "grid_2020", "08OE6699.tif")
            sabo_tile = os.path.join(out, "nagano_sabo_dem", "E1-c7.tif")
            sabo_info = os.path.join(out, "nagano_sabo_dem", "E1-c7.sources.json")
            sabo_merged = os.path.join(out, "nagano_sabo_dem", "nagano_sabo_20261101_120000.tif")
            nagano_dsm = os.path.join(out, "nagano_dsm", "nagano_dsm_20261101_120000.tif")
            dchm_merged = os.path.join(out, "nagano_dchm", "dchm_20261101_120000.tif")
            gsi = os.path.join(out, "dem", "gsi_dem1a_20261101_120000_utm54.tif")
            terrarium = os.path.join(out, "dem", "terrarium_fine_20261101_120000_utm54.tif")
            ahn = os.path.join(out, "remote_dem", "ahn_dtm_20261101_120000.tif")
            linz = os.path.join(out, "remote_dem", "linz_dem_20261101_120000.tif")
            ground = os.path.join(out, "vs_lp_ground", "08OE6699.las")
            for path in (merged, tile, sabo_tile, sabo_merged, nagano_dsm, dchm_merged,
                         gsi, terrarium, ahn, linz, ground):
                os.makedirs(os.path.dirname(path), exist_ok=True)
                open(path, "wb").close()
            with open(sabo_info, "w") as f:
                f.write("{}")
            run = os.path.join(out, "0017")
            os.makedirs(run)
            with open(os.path.join(run, "params.json"), "w", encoding="utf-8") as f:
                json.dump({"dem_path": merged,
                           "flow_coefficients": {"dsm": {"path": nagano_dsm}}}, f)

            self.assertEqual(len(migrate_legacy_layout(out)), 11)

            def exists(*parts):
                return os.path.isfile(os.path.join(out, *parts))
            self.assertTrue(exists("analysis_dem", "vs", "vs_grid_20261101_120000.tif"))
            self.assertTrue(exists("tiles", "vs_dem", "grid_2020", "08OE6699.tif"))
            self.assertTrue(exists("tiles", "nagano_sabo_dem", "E1-c7.tif"))
            self.assertTrue(exists("tiles", "nagano_sabo_dem", "E1-c7.sources.json"))
            self.assertTrue(exists("analysis_dem", "nagano", "nagano_sabo_20261101_120000.tif"))
            self.assertTrue(exists("analysis_dem", "nagano", "nagano_dsm_20261101_120000.tif"))
            self.assertTrue(exists("analysis_dem", "nagano", "dchm_20261101_120000.tif"))
            self.assertTrue(exists("analysis_dem", "gsi", "gsi_dem1a_20261101_120000_utm54.tif"))
            self.assertTrue(exists("analysis_dem", "terrarium",
                                   "terrarium_fine_20261101_120000_utm54.tif"))
            self.assertTrue(exists("analysis_dem", "netherlands", "ahn_dtm_20261101_120000.tif"))
            self.assertTrue(exists("analysis_dem", "new_zealand", "linz_dem_20261101_120000.tif"))
            # LAS stays where exported ZIPs point to.
            self.assertTrue(os.path.isfile(ground))
            for old in ("vs_lp_grid", "nagano_sabo_dem", "nagano_dsm", "nagano_dchm",
                        "dem", "remote_dem"):
                self.assertFalse(os.path.exists(os.path.join(out, old)), old)

            with open(os.path.join(run, "params.json"), encoding="utf-8") as f:
                params = json.load(f)
            self.assertEqual(params["dem_path"],
                             os.path.join(out, "analysis_dem", "vs", "vs_grid_20261101_120000.tif"))
            self.assertEqual(params["flow_coefficients"]["dsm"]["path"],
                             os.path.join(out, "analysis_dem", "nagano", "nagano_dsm_20261101_120000.tif"))
            # Nothing left to move the second time.
            self.assertEqual(migrate_legacy_layout(out), {})


class CollectGarbageTests(unittest.TestCase):

    def test_analysis_dem_follows_references(self):
        with tempfile.TemporaryDirectory() as out:
            used = os.path.join(out, "analysis_dem", "gsi", "used.tif")
            unused = os.path.join(out, "analysis_dem", "gsi", "unused.tif")
            for path in (used, unused):
                _tif(path, 0, 10)
            collect_garbage(out, {used})
            self.assertTrue(os.path.exists(used))
            self.assertFalse(os.path.exists(unused))

    def test_tiles_are_not_touched_by_analysis_cleanup(self):
        with tempfile.TemporaryDirectory() as out:
            tile = os.path.join(out, "tiles", "nagano_dchm", "E1-c7.tif")
            dsm = os.path.join(out, "analysis_dem", "nagano", "nagano_dsm_1.tif")
            _tif(tile, 0, 10)
            _tif(dsm, 0, 10)
            collect_garbage(out, set())
            self.assertTrue(os.path.exists(tile))
            self.assertFalse(os.path.exists(dsm))


class RecordFetchTests(unittest.TestCase):

    def _tiles(self, folder, *names):
        paths = []
        for i, name in enumerate(names):
            path = os.path.join(folder, name)
            _tif(path, i * 10, 10)
            paths.append(path)
        return paths

    def test_keeps_this_and_the_previous_fetch(self):
        with tempfile.TemporaryDirectory() as out:
            folder = os.path.join(out, "tiles", "nagano_sabo_dem")
            first = self._tiles(folder, "A1.tif", "A2.tif")
            record_fetch(folder, first)
            second = self._tiles(folder, "B1.tif")
            record_fetch(folder, second)
            # Two fetches: both kept.
            for path in first + second:
                self.assertTrue(os.path.exists(path), path)
            with open(first[0][:-4] + ".sources.json", "w") as f:
                f.write("{}")
            # Third fetch reuses A2: A1 (only in the first fetch) is deleted.
            third = [first[1]] + self._tiles(folder, "C1.tif")
            record_fetch(folder, third)
            self.assertFalse(os.path.exists(first[0]))
            self.assertFalse(os.path.exists(first[0][:-4] + ".sources.json"))
            for path in [first[1]] + second + third:
                self.assertTrue(os.path.exists(path), path)

    def test_tiles_from_before_the_record_count_as_the_previous_fetch(self):
        with tempfile.TemporaryDirectory() as out:
            folder = os.path.join(out, "tiles", "vs_dem")
            old = self._tiles(folder, os.path.join("grid_2020", "old.tif"))
            new = self._tiles(folder, os.path.join("grid_2022", "new.tif"))
            record_fetch(folder, new)
            self.assertTrue(os.path.exists(old[0]))
            record_fetch(folder, new)
            self.assertFalse(os.path.exists(old[0]))
            self.assertTrue(os.path.exists(new[0]))

    def test_protected_and_referenced_tiles_stay(self):
        with tempfile.TemporaryDirectory() as out:
            folder = os.path.join(out, "tiles", "nagano_rinmu_dem")
            loaded, used_by_run, plain = self._tiles(folder, "L.tif", "R.tif", "P.tif")
            run = os.path.join(out, "0017")
            os.makedirs(run)
            with open(os.path.join(run, "params.json"), "w", encoding="utf-8") as f:
                json.dump({"dem_path": used_by_run}, f)
            current = self._tiles(folder, "N.tif")
            record_fetch(folder, current, protect={loaded})
            record_fetch(folder, current, protect={loaded})
            self.assertTrue(os.path.exists(loaded))
            self.assertTrue(os.path.exists(used_by_run))
            self.assertFalse(os.path.exists(plain))

    def test_analysis_data_does_not_keep_old_tiles(self):
        with tempfile.TemporaryDirectory() as out:
            folder = os.path.join(out, "tiles", "nagano_sabo_dem")
            old = self._tiles(folder, "A1.tif")
            merged = os.path.join(out, "analysis_dem", "nagano", "nagano_sabo_1.tif")
            _tif(merged, 0, 10)
            run = os.path.join(out, "0017")
            os.makedirs(run)
            with open(os.path.join(run, "params.json"), "w", encoding="utf-8") as f:
                json.dump({"dem_path": merged}, f)
            record_fetch(folder, old)
            new = self._tiles(folder, "B1.tif")
            record_fetch(folder, new)
            record_fetch(folder, new)
            self.assertFalse(os.path.exists(old[0]))
            self.assertTrue(os.path.exists(merged))

if __name__ == "__main__":
    unittest.main()
