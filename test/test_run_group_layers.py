"""Selecting a run puts all its results in the run's group, unchecked.

The display buttons only check and uncheck them, and what is changed in the
Layers panel does not change the plugin.
"""
import os
import unittest

from qgis.core import QgsProject

import test_analysis_restore as base
import test_close_run as close

STABILITY = "stability_fs.tif"


class RunGroupLayersTests(close.CloseRunTests):
    for _name in [n for n in dir(close.CloseRunTests) if n.startswith("test_")]:
        locals()[_name] = None
    del _name

    def choose(self, key):
        """Choose the run with no CS chosen in Layer Settings (earlier tests may
        have left a choice in the settings, which the plugin brings back)."""
        super().choose(key)
        self.w._cs_wanted.clear()
        for combo in (self.w.cmbBackgroundLayer, self.w.cmbTileLayer):
            if (combo.currentData() or "").startswith(close.cs.PREFIX):
                self.pick(combo, "")

    def nodes(self):
        group = self.w._terrain_layer_group
        return {os.path.basename(n.layer().source()): n for n in group.findLayers()}

    def checked(self):
        return {name for name, node in self.nodes().items() if node.itemVisibilityChecked()}

    def test_choosing_a_run_puts_all_results_in_unchecked(self):
        self.choose("0001")
        self.assertEqual(sorted(self.nodes()), sorted([
            "cs_map.tif", "cs_valley.tif", "hillshade.tif", STABILITY, "twi.tif",
            "valley_zones.gpkg"]))
        self.assertEqual(self.checked(), set())
        self.assertEqual(len(self.run_groups()), 1)

    def test_the_group_keeps_the_plugin_s_order(self):
        self.choose("0001")
        order = list(self.nodes())
        # Valley and Wetland above Slope Stability, the background at the bottom
        self.assertLess(order.index("valley_zones.gpkg"), order.index(STABILITY))
        self.assertLess(order.index("twi.tif"), order.index(STABILITY))
        self.assertLess(order.index(STABILITY), order.index("hillshade.tif"))
        self.assertLess(order.index("hillshade.tif"), order.index("cs_map.tif"))

    def test_the_buttons_only_check_and_uncheck(self):
        self.choose("0001")
        layer_id = self.nodes()[STABILITY].layerId()
        self.w._cycle_terrain_layer("stability")
        self.assertEqual(self.checked(), {STABILITY})
        self.assertEqual(self.nodes()[STABILITY].layerId(), layer_id)
        self.assertIn(layer_id, [lyr.id() for lyr in self.preview.layers()])
        self.w._cycle_terrain_layer("stability")  # off
        self.assertEqual(self.checked(), set())
        self.assertEqual(self.nodes()[STABILITY].layerId(), layer_id)
        self.assertNotIn(layer_id, [lyr.id() for lyr in self.preview.layers()])
        self.w._cycle_terrain_layer("stability")
        self.assertEqual(self.nodes()[STABILITY].layerId(), layer_id)

    def test_the_layers_panel_does_not_change_the_plugin(self):
        self.choose("0001")
        self.w._cycle_terrain_layer("stability")
        node = self.nodes()[STABILITY]
        node.setItemVisibilityChecked(False)
        self.nodes()["twi.tif"].setItemVisibilityChecked(True)
        base.APP.processEvents()
        self.assertTrue(self.w.chkLoadStability.isChecked())
        self.assertFalse(self.w.chkLoadWetland.isChecked())
        self.assertIn(node.layerId(), [lyr.id() for lyr in self.preview.layers()])

    def test_a_layer_removed_in_the_panel_comes_back_when_shown(self):
        self.choose("0001")
        QgsProject.instance().removeMapLayer(self.nodes()[STABILITY].layerId())
        self.assertNotIn(STABILITY, self.nodes())
        self.w._cycle_terrain_layer("stability")
        self.assertIn(STABILITY, self.checked())

    def test_switching_runs_takes_the_shown_state_along(self):
        self.choose("0001")
        self.w._cycle_terrain_layer("stability")
        self.choose("0002")
        self.assertEqual(len(self.run_groups()), 1)
        self.assertEqual(self.checked(), {STABILITY})
        self.assertTrue(all("/0002/" in n.layer().source().replace(os.sep, "/")
                            for n in self.nodes().values()))

    def write_flow(self, key="0001", name="flow_peak"):
        import numpy as np
        from osgeo import gdal, osr
        ds = gdal.GetDriverByName("GTiff").Create(
            str(self.out / key / f"{name}.tif"), 10, 10, 1, gdal.GDT_Float32)
        ds.SetGeoTransform((0, 100, 0, 1000, 0, -100))
        srs = osr.SpatialReference()
        srs.ImportFromEPSG(6676)
        ds.SetProjection(srs.ExportToWkt())
        ds.GetRasterBand(1).WriteArray(np.arange(100, dtype=np.float32).reshape(10, 10))
        ds = None

    @staticmethod
    def qgis_reads_vsimem():
        """Python's GDAL and QGIS's may be different libraries (no shared /vsimem/)."""
        import numpy as np
        from osgeo import gdal
        from qgis.core import QgsRasterLayer
        path = "/vsimem/fol_test_vsimem_check.tif"
        ds = gdal.GetDriverByName("GTiff").Create(path, 2, 2, 1, gdal.GDT_Float32)
        ds.GetRasterBand(1).WriteArray(np.ones((2, 2), np.float32))
        ds = None
        try:
            return QgsRasterLayer(path, "check").isValid()
        finally:
            gdal.Unlink(path)

    def test_closing_the_plugin_takes_the_flow_buffer_out(self):
        if not self.qgis_reads_vsimem():
            self.skipTest("QGIS here cannot read Python's /vsimem/ files")
        self.write_flow()
        self.choose("0001")
        self.w._flow_buffer_state = "weak"
        self.w._cycle_terrain_layer("flow")
        buffers = list(self.w._flow_buffer_layer_ids)
        self.assertTrue(buffers)
        project = QgsProject.instance()
        self.w.close()
        base.APP.processEvents()
        self.assertFalse(any(project.mapLayer(lid) for lid in buffers))
        self.assertEqual(self.w._flow_buffer_mem_paths, [])
        # the flow layer itself stays, checked
        self.assertIn("flow_peak.tif", self.checked())
        # opened again in the same QGIS: made again from the plugin's settings
        from unittest import mock
        with mock.patch.object(close.Widget, "_apply_window_mode"):
            self.w.initialize_window_mode()
        base.APP.processEvents()
        self.assertTrue(self.w._flow_buffer_layer_ids)
        self.assertTrue(all(project.mapLayer(lid) for lid in self.w._flow_buffer_layer_ids))
        # the Buffer sits in its Flow layer's own group
        node = project.layerTreeRoot().findLayer(self.w._flow_buffer_layer_ids[0])
        self.assertEqual(node.parent().name(), "Peak load: Qp[m³/s]")

    # ── groups inside the run's group ──
    def write_all(self, key="0001"):
        for name in ("flow_peak", "flow_mean", "tc", "integrated_risk_index",
                     "integrated_high_risk_mask"):
            self.write_flow(key, name)

    def subgroup(self, top, name):
        found = [g for g in top.children() if getattr(g, "name", None) and g.name() == name
                 and not hasattr(g, "layerId")]
        self.assertEqual(len(found), 1, [c.name() for c in top.children()])
        return found[0]

    def test_flow_risk_and_cs_have_their_own_groups(self):
        self.write_all()
        self.choose("0001")
        top = self.w._terrain_layer_group
        names = [c.name() for c in top.children()]
        self.assertEqual(names[0], "Flow Estimation")
        self.assertEqual(names[-1], "CS")
        self.assertLess(names.index("Overall Risk"), names.index("Slope Stability FS"))
        flow = self.subgroup(top, "Flow Estimation")
        risk = self.subgroup(top, "Overall Risk")
        cs = self.subgroup(top, "CS")
        self.assertTrue(flow.isMutuallyExclusive())
        self.assertTrue(risk.isMutuallyExclusive())
        self.assertFalse(cs.isMutuallyExclusive())
        self.assertEqual([c.name() for c in flow.children()], [
            "Peak load: Qp[m³/s]", "Mean load: Qm[m³/s]", "Time load: Tc[h]"])
        self.assertEqual([n.layer().name() for n in risk.findLayers()],
                         ["Overall Risk Index", "High Risk Areas"])
        self.assertEqual(sorted(os.path.basename(n.layer().source()) for n in cs.findLayers()),
                         ["cs_map.tif", "cs_valley.tif"])
        self.assertFalse(any(g.itemVisibilityChecked() for g in (flow, risk, cs)))

    def test_one_flow_at_a_time_as_the_button(self):
        self.write_all()
        self.choose("0001")
        flow = self.subgroup(self.w._terrain_layer_group, "Flow Estimation")
        shown = []
        for _step in range(3):
            self.w._cycle_terrain_layer("flow")
            shown.append([c.name() for c in flow.children() if c.itemVisibilityChecked()])
            self.assertTrue(flow.itemVisibilityChecked())
        self.assertEqual(shown, [["Peak load: Qp[m³/s]"], ["Mean load: Qm[m³/s]"],
                                 ["Time load: Tc[h]"]])
        self.w._cycle_terrain_layer("flow")  # off
        self.assertFalse(flow.itemVisibilityChecked())
        self.assertFalse(any(c.itemVisibilityChecked() for c in flow.children()))
        self.assertTrue(self.w._terrain_layer_group.itemVisibilityChecked())

    def test_overall_risk_then_high_risk(self):
        self.write_all()
        self.choose("0001")
        risk = self.subgroup(self.w._terrain_layer_group, "Overall Risk")
        self.w._cycle_terrain_layer("integrated")
        self.assertEqual([n.layer().name() for n in risk.findLayers() if n.itemVisibilityChecked()],
                         ["Overall Risk Index"])
        self.w._cycle_terrain_layer("integrated")
        self.assertEqual([n.layer().name() for n in risk.findLayers() if n.itemVisibilityChecked()],
                         ["High Risk Areas"])
        self.w._cycle_terrain_layer("integrated")
        self.assertFalse(risk.itemVisibilityChecked())

    def test_both_cs_can_be_shown(self):
        self.w.btnBgLayerVis.setChecked(True)  # may have been left off by earlier tests
        self.choose("0001")
        self.pick(self.w.cmbBackgroundLayer, close.cs.CS_MAP)
        self.pick(self.w.cmbTileLayer, close.cs.CS_VALLEY)
        cs = self.subgroup(self.w._terrain_layer_group, "CS")
        self.assertTrue(cs.itemVisibilityChecked())
        self.assertTrue(all(n.itemVisibilityChecked() for n in cs.findLayers()))
        self.pick(self.w.cmbTileLayer, "")
        self.assertTrue(cs.itemVisibilityChecked())
        self.pick(self.w.cmbBackgroundLayer, "")
        self.assertFalse(cs.itemVisibilityChecked())

    def test_showing_checks_the_groups_unchecked_in_the_panel(self):
        self.write_all()
        self.choose("0001")
        top = self.w._terrain_layer_group
        flow = self.subgroup(top, "Flow Estimation")
        top.setItemVisibilityChecked(False)  # by the user in the Layers panel
        self.w._cycle_terrain_layer("flow")
        self.assertTrue(top.itemVisibilityChecked())
        self.assertTrue(flow.itemVisibilityChecked())
        flow.setItemVisibilityChecked(False)  # by the user
        self.w._cycle_terrain_layer("flow")   # Qm
        self.assertTrue(flow.itemVisibilityChecked())

    def test_named_export_has_the_same_groups(self):
        from unittest import mock
        self.write_all()
        self.choose("0001")
        self.w._cycle_terrain_layer("flow")
        with mock.patch.object(close.Widget, "_ask_archive_name", return_value="north"):
            self.w._on_export_clicked()
        base.APP.processEvents()
        group = self.w._named_export_group(self.w._archive_key("north"))
        flow = self.subgroup(group, "Flow Estimation")
        self.assertTrue(flow.isMutuallyExclusive())
        self.assertTrue(self.subgroup(group, "Overall Risk").isMutuallyExclusive())
        self.assertFalse(self.subgroup(group, "CS").isMutuallyExclusive())
        self.assertEqual([c.name() for c in flow.children() if c.itemVisibilityChecked()],
                         ["Peak load: Qp[m³/s]"])
        self.assertTrue(flow.itemVisibilityChecked())
        # the buttons switch the Named Export the same way
        self.w._cycle_terrain_layer("flow")
        self.assertEqual([c.name() for c in flow.children() if c.itemVisibilityChecked()],
                         ["Mean load: Qm[m³/s]"])

    # ── the group opens when FOL is left ──
    def expanded(self):
        top = self.w._terrain_layer_group
        return top.isExpanded(), {c.name(): c.isExpanded() for c in top.children()
                                  if not hasattr(c, "layerId")}

    def test_leaving_fol_opens_the_run_group(self):
        from unittest import mock
        from qgis.PyQt import QtWidgets
        self.write_all()
        self.choose("0001")
        self.assertEqual(self.expanded(), (False, {
            "Flow Estimation": False, "Overall Risk": False, "CS": False}))
        window = close.ui.ForestryOperationsLiteWindow(self.w)
        self.addCleanup(window.deleteLater)
        dialog = QtWidgets.QDialog(window)  # a FOL dialog: nothing happens
        self.addCleanup(dialog.deleteLater)
        with mock.patch.object(QtWidgets.QApplication, "activeWindow", return_value=dialog):
            window._on_left_behind()
        self.assertEqual(self.expanded()[0], False)
        other = QtWidgets.QWidget()  # QGIS itself or another window
        self.addCleanup(other.deleteLater)
        with mock.patch.object(QtWidgets.QApplication, "activeWindow", return_value=other):
            window._on_left_behind()
        self.assertEqual(self.expanded(), (True, {
            "Flow Estimation": True, "Overall Risk": True, "CS": True}))
        # the one-kind groups inside Flow Estimation stay closed
        flow = self.subgroup(self.w._terrain_layer_group, "Flow Estimation")
        self.assertFalse(any(c.isExpanded() for c in flow.children()))

    def test_closing_fol_opens_the_run_group(self):
        self.choose("0001")
        self.w.close()
        base.APP.processEvents()
        self.assertTrue(self.run_groups()[0].isExpanded())


if __name__ == "__main__":
    unittest.main()
