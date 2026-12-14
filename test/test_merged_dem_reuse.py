"""Reuse prepared DEMs without changing provenance, DSMs or WebODM exports."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock
import zipfile

import numpy as np
from osgeo import gdal, osr

from forestry_operations_lite import dem_worker as worker, vs_lp
from forestry_operations_lite.cache_layout import MERGE_RECORD_SUFFIX, collect_garbage
from forestry_operations_lite.terrain.dem_loader import DEMLoader


def write_tif(path, values, x=0):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    values = np.asarray(values, dtype=np.float32)
    ds = gdal.GetDriverByName("GTiff").Create(
        str(path), values.shape[1], values.shape[0], 1, gdal.GDT_Float32)
    ds.SetGeoTransform((x, 1, 0, values.shape[0], 0, -1))
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(6676)
    ds.SetProjection(srs.ExportToWkt())
    ds.GetRasterBand(1).SetNoDataValue(-9999)
    ds.GetRasterBand(1).WriteArray(values)
    ds = None
    return str(path)


class PreparedDemTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.merged = str(self.root / "analysis_dem" / "vs")
        self.a = write_tif(self.root / "tiles" / "a.tif", [[100, 100], [100, 100]])
        self.b = write_tif(self.root / "tiles" / "b.tif", [[200, -9999], [200, -9999]])

    def prepare(self, paths, prefix="vs_grid"):
        return worker._merged_dem(
            paths, self.merged, prefix,
            lambda dst: vs_lp.merge_tifs(paths, dst, src_nodata=-9999))

    def test_same_inputs_reuse_without_copy_or_merge(self):
        for paths in ([self.a], [self.a, self.b]):
            with self.subTest(paths=paths):
                first = self.prepare(paths)
                original = Path(first).read_bytes()
                with mock.patch.object(worker.shutil, "copyfile", side_effect=AssertionError), \
                        mock.patch.object(vs_lp, "merge_tifs", side_effect=AssertionError):
                    self.assertEqual(self.prepare(paths), first)
                self.assertEqual(Path(first).read_bytes(), original)
                self.assertNotEqual(first, self.a)

    def test_order_source_and_updated_tile_invalidate(self):
        first = self.prepare([self.a, self.b])
        reversed_path = self.prepare([self.b, self.a])
        np.testing.assert_equal(DEMLoader().load(first).data, [[200, 100], [200, 100]])
        np.testing.assert_equal(DEMLoader().load(reversed_path).data, 100)
        self.assertNotEqual(self.prepare([self.a, self.b], "nagano_sabo"), first)
        before = Path(first).read_bytes()
        write_tif(self.b, [[300, -9999], [300, -9999]])
        updated = self.prepare([self.a, self.b])
        self.assertNotEqual(updated, first)
        np.testing.assert_equal(DEMLoader().load(updated).data, [[300, 100], [300, 100]])
        self.assertEqual(Path(first).read_bytes(), before)

    def test_missing_invalid_record_or_changed_output_rebuilds(self):
        for damage in ("missing_record", "invalid_record", "changed_output", "missing_output"):
            with self.subTest(damage=damage):
                first = self.prepare([self.a])
                record = Path(first + MERGE_RECORD_SUFFIX)
                if damage == "missing_record":
                    record.unlink()
                elif damage == "invalid_record":
                    record.write_text("{unfinished")
                elif damage == "changed_output":
                    Path(first).write_bytes(b"broken")
                else:
                    Path(first).unlink()
                rebuilt = self.prepare([self.a])
                self.assertNotEqual(rebuilt, first)
                np.testing.assert_equal(DEMLoader().load(rebuilt).data, 100)
                Path(rebuilt + MERGE_RECORD_SUFFIX).unlink()

    def test_cleanup_and_cancel_preserve_reused_dem_and_record(self):
        first = self.prepare([self.a])
        ctx = worker.DemJobWorker(None)
        ctx.watch_dir(self.merged)
        self.assertEqual(self.prepare([self.a]), first)
        ctx.cancel()
        self.assertEqual(ctx.new_files(), [])
        collect_garbage(str(self.root), {first})
        self.assertTrue(Path(first + MERGE_RECORD_SUFFIX).is_file())
        self.assertEqual(self.prepare([self.a]), first)
        collect_garbage(str(self.root), set())
        self.assertFalse(Path(first).exists())
        self.assertFalse(Path(first + MERGE_RECORD_SUFFIX).exists())

    def assert_export_equal(self, first, second, las_capable):
        dsm = write_tif(self.root / "dsm.tif", [[210, 110], [210, 110]])
        ortho = write_tif(self.root / "ortho.tif", [[1, 2], [3, 4]])
        las = self.root / "cloud.las"
        las.write_bytes(b"test LAS reference")
        exports = []
        with mock.patch.object(vs_lp, "download_grid_tif", return_value=ortho):
            for result in (first, second):
                temp = self.root / "ortho_tmp"
                temp.mkdir(exist_ok=True)
                exported = worker.vs_export_zip(
                    worker.DemJobWorker(None), {"tile": 2025}, str(temp), str(self.root / "zip"),
                    result["loader"].path, dsm, [str(las)] if las_capable else [],
                    {las.name: "https://example.invalid/cloud.las"}, las_capable)
                with zipfile.ZipFile(exported["zip_path"]) as archive:
                    exports.append({name: archive.read(name) for name in archive.namelist()})
        self.assertEqual(exports[0], exports[1])
        self.assertEqual(set(exports[1]), {"odm_dem/dtm.tif", "odm_dem/dsm.tif",
                         "odm_orthophoto/odm_orthophoto.tif", "las_sources.json", "README_LAS_LINKS.txt"})
        self.assertEqual(exports[1]["odm_dem/dtm.tif"], Path(first["tif_path"]).read_bytes())
        sources = json.loads(exports[1]["las_sources.json"])["las"]
        self.assertEqual(len(sources), 1 if las_capable else 0)
        if las_capable:
            self.assertEqual((self.root / "zip" / sources[0]["relative"]).resolve(), las)

    def test_vs_fetch_preserves_years_missing_area_and_webodm_export(self):
        code = "08OE6699"
        old = write_tif(self.root / "tiles" / "vs_dem" / "grid_2020" / (code + ".tif"),
                        np.full((4, 4), 100))
        new = write_tif(self.root / "tiles" / "vs_dem" / "grid_2025" / (code + ".tif"),
                        [[200, 200, -9999, -9999]] * 4)
        tiles = str(self.root / "tiles" / "vs_dem")
        with mock.patch.object(vs_lp, "available_years", return_value=[2025, 2020]), \
                mock.patch.object(vs_lp, "code_overlaps", return_value=True), \
                mock.patch.object(vs_lp, "tile_bbox", return_value=(0, 0, 4, 4)), \
                mock.patch.object(vs_lp, "existing_codes", return_value={code}), \
                mock.patch.object(vs_lp, "download_grid_tif",
                                  side_effect=lambda c, y, *a, **k: new if y == 2025 else old):
            first = worker.fetch_vs_grid(worker.DemJobWorker(None), [code], tiles,
                                         bbox=(0, 0, 4, 4), merged_dir=self.merged)
            with mock.patch.object(vs_lp, "merge_tifs", side_effect=AssertionError):
                second = worker.fetch_vs_grid(worker.DemJobWorker(None), [code], tiles,
                                              bbox=(0, 0, 4, 4), merged_dir=self.merged)
        self.assertEqual(first["tif_path"], second["tif_path"])
        self.assertEqual(second["resolved"], {code: 2025})
        self.assertEqual(first["resolved"], second["resolved"])
        self.assertEqual(first["missing_ratio"], second["missing_ratio"])
        np.testing.assert_equal(second["loader"].data, [[200, 200, 100, 100]] * 4)
        self.assert_export_equal(first, second, las_capable=True)

    def test_nagano_fetch_dsm_and_webodm_export(self):
        for prefix in ("nagano_sabo", "nagano_rinmu"):
            with self.subTest(prefix=prefix):
                tiles = str(self.root / "tiles" / prefix)
                a = write_tif(Path(tiles) / "a.tif", [[100, 100], [100, 100]])
                b = write_tif(Path(tiles) / "b.tif", [[200, 200], [200, 200]], x=2)
                download = lambda c, *a_, **k: {"a": a, "b": b}.get(c)
                first = worker.fetch_nagano_tiles(worker.DemJobWorker(None), ["a", "b", "missing"],
                                                  tiles, download, prefix, merged_dir=self.merged)
                with mock.patch.object(vs_lp, "merge_tifs", side_effect=AssertionError):
                    second = worker.fetch_nagano_tiles(worker.DemJobWorker(None), ["a", "b", "missing"],
                                                       tiles, download, prefix, merged_dir=self.merged)
                self.assertEqual(first["tif_path"], second["tif_path"])
                self.assertEqual(second["missing"], ["missing"])
                self.assertEqual(second["n_tiles"], 2)
                self.assert_export_equal(first, second, las_capable=False)
                if prefix == "nagano_sabo":
                    from forestry_operations_lite import nagano_dchm
                    canopy = write_tif(self.root / "canopy.tif", np.full((2, 4), 10))
                    results = []
                    with mock.patch.object(nagano_dchm, "download_tile_tif", return_value=canopy), \
                            mock.patch.object(worker, "_validate_dchm_tile", return_value=(True, "")):
                        for i, result in enumerate((first, second)):
                            dsm = worker.fetch_nagano_dchm_dsm(
                                worker.DemJobWorker(None), ["canopy"], str(self.root / "dchm"),
                                str(self.root / f"dsm_{i}"), result["tif_path"])
                            self.assertEqual(dsm["status"], "ok")
                            results.append(dsm["loader"].data)
                    np.testing.assert_equal(results[0], results[1])
                    np.testing.assert_equal(results[1], [[110, 110, 210, 210]] * 2)

    def test_newly_available_nagano_tile_rebuilds(self):
        tiles = str(self.root / "tiles" / "nagano")
        a = write_tif(Path(tiles) / "a.tif", [[100, 100], [100, 100]])
        b = write_tif(Path(tiles) / "b.tif", [[200, 200], [200, 200]], x=2)
        paths = {"a": a}
        download = lambda c, *args, **kw: paths.get(c)
        first = worker.fetch_nagano_tiles(worker.DemJobWorker(None), ["a", "b"], tiles,
                                          download, "nagano_sabo", merged_dir=self.merged)
        paths["b"] = b
        second = worker.fetch_nagano_tiles(worker.DemJobWorker(None), ["a", "b"], tiles,
                                           download, "nagano_sabo", merged_dir=self.merged)
        self.assertNotEqual(first["tif_path"], second["tif_path"])
        self.assertEqual(first["missing"], ["b"])
        self.assertEqual(second["missing"], [])
        self.assertEqual(second["loader"].data.shape, (2, 4))


if __name__ == "__main__":
    unittest.main()
