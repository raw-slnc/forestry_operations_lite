"""The run's group stays in the project when the plugin closes.

It goes with Close Run, with "Start a new analysis" when the plugin finds it
again, or when another analysis is selected.  The run's files always stay.
"""
import os
import unittest
from unittest import mock

from qgis.core import QgsProject

from forestry_operations_lite import forestry_operations_lite_dockwidget as ui
import test_analysis_restore as base
import test_cs_map_base as cs

Widget = ui.ForestryOperationsLiteDockWidget


class CloseRunTests(cs.CsProductsTests):
    # only the tests below, not the inherited ones
    for _name in [n for n in dir(cs.CsProductsTests) if n.startswith("test_")]:
        locals()[_name] = None
    del _name

    def setUp(self):
        super().setUp()
        self.answer = mock.patch.object(Widget, "_ask_open_previous_run", return_value=True)
        self.ask = self.answer.start()
        self.addCleanup(self.answer.stop)

    def run_groups(self):
        root = QgsProject.instance().layerTreeRoot()
        return [g for g in root.children()
                if g.customProperty(Widget._GROUP_PROP) == "1"]

    def show_run(self, key="0001"):
        self.choose(key)
        self.pick(self.w.cmbTileLayer, cs.CS_MAP)
        self.w._cycle_terrain_layer("stability")
        base.APP.processEvents()

    def layer_paths(self, group):
        return sorted(os.path.basename(n.layer().source()) for n in group.findLayers())

    def test_close_run_removes_the_group_and_keeps_the_files(self):
        self.assertFalse(self.w.btnCloseRun.isEnabled())  # nothing selected
        self.show_run()
        self.assertTrue(self.w.btnCloseRun.isEnabled())
        self.assertEqual(len(self.run_groups()), 1)
        self.w.btnCloseRun.click()
        self.assertEqual(self.run_groups(), [])
        self.assertEqual(self.w.cmbAnalysisNumber.currentIndex(), 0)
        self.assertEqual(self.w.cmbAnalysisNumber.currentText(), "Select Run")
        self.assertIsNone(self.w._active_analysis_key)
        self.assertFalse(self.w.btnCloseRun.isEnabled())
        self.assertTrue(os.path.isfile(self.files["1map"]))
        self.assertTrue((self.out / "0001" / "hillshade.tif").is_file())
        # the CS file is not drawn any more and not left in the project
        self.assertNotIn(self.files["1map"], self.drawn_sources())
        self.assertNotIn(self.files["1map"], self.project_sources())

    def test_close_run_sits_left_of_export(self):
        def row_of(layout):
            for i in range(layout.count()):
                item = layout.itemAt(i)
                if item.widget() is self.w.btnExport:
                    return layout
                if item.layout() is not None:
                    found = row_of(item.layout())
                    if found is not None:
                        return found
            return None
        row = row_of(self.w.btnExport.parentWidget().layout())
        order = [row.itemAt(i).widget() for i in range(row.count())]
        self.assertEqual(order.index(self.w.btnCloseRun) + 1, order.index(self.w.btnExport))

    def test_closing_the_plugin_keeps_the_group(self):
        self.show_run()
        before = self.layer_paths(self.run_groups()[0])
        self.assertIn("cs_map.tif", before)
        self.w.close()
        base.APP.processEvents()
        groups = self.run_groups()
        self.assertEqual(len(groups), 1)
        self.assertEqual(self.layer_paths(groups[0]), before)
        # the preview's own copy is closed, the group's copy stays
        self.assertEqual(self.w._cs_map_layers, {})

    def test_a_closed_plugin_does_not_open_the_files_again(self):
        self.show_run()
        self.w.close()
        base.APP.processEvents()
        # layers removed in the main window while the plugin is closed
        QgsProject.instance().removeAllMapLayers()
        base.APP.processEvents()
        self.assertEqual(self.w._cs_map_layers, {})

    def open_again(self):
        """Close the plugin and start it again, as after restarting QGIS."""
        self.w.close()
        base.APP.processEvents()
        self.w = self.new_widget()
        self.w._offer_previous_run()

    def test_open_brings_back_the_run_as_the_plugin_had_it(self):
        self.show_run()
        group = self.run_groups()[0]
        # changed in the main map while the plugin was closed
        for node in group.findLayers():
            node.layer().setOpacity(0.1)
        self.open_again()
        self.ask.assert_called_once_with("0001")
        self.assertEqual(self.w.cmbAnalysisNumber.currentData(), "0001")
        self.assertEqual(self.w._active_analysis_key, "0001")
        groups = self.run_groups()
        self.assertEqual(len(groups), 1)
        self.assertIs(groups[0], self.w._terrain_layer_group)
        self.assertIn("stability_fs.tif", self.layer_paths(groups[0]))
        self.assertGreaterEqual(self.w._terrain_cycle_state.get("stability", -1), 0)
        self.assertTrue(all(n.layer().opacity() > 0.1 for n in groups[0].findLayers()))
        self.assertTrue(self.w.btnCloseRun.isEnabled())
        # asked once only
        self.w._offer_previous_run()
        self.ask.assert_called_once()

    def test_start_a_new_analysis_removes_the_group(self):
        self.show_run()
        self.ask.return_value = False
        self.open_again()
        self.ask.assert_called_once_with("0001")
        self.assertEqual(self.run_groups(), [])
        self.assertEqual(self.w.cmbAnalysisNumber.currentIndex(), 0)
        self.assertTrue((self.out / "0001" / "hillshade.tif").is_file())

    def test_no_question_without_the_run_folder(self):
        self.show_run()
        self.w.close()
        base.APP.processEvents()
        os.rename(self.out / "0001", self.out / "gone")
        self.w = self.new_widget()
        self.w._offer_previous_run()
        self.ask.assert_not_called()

    def test_start_up_asks_about_the_run_left_in_the_project(self):
        self.show_run()
        self.w.close()
        base.APP.processEvents()
        self.w = self.new_widget()
        self.w.preview_canvas.resize(400, 400)
        self.w._finish_init()  # what QGIS runs once the window is shown
        base.APP.processEvents()
        self.ask.assert_called_once_with("0001")

    def test_no_question_without_a_group(self):
        self.w._offer_previous_run()
        self.ask.assert_not_called()

    def test_reopening_in_the_same_session_rebuilds_without_asking(self):
        self.show_run()
        group = self.run_groups()[0]
        for node in group.findLayers():
            node.layer().setOpacity(0.1)
        self.w.close()
        base.APP.processEvents()
        with mock.patch.object(Widget, "_apply_window_mode"):  # no QGIS window here
            self.w.initialize_window_mode()
        self.w._offer_previous_run()
        base.APP.processEvents()
        self.ask.assert_not_called()
        groups = self.run_groups()
        self.assertEqual(len(groups), 1)
        self.assertIn("stability_fs.tif", self.layer_paths(groups[0]))
        self.assertTrue(all(n.layer().opacity() > 0.1 for n in groups[0].findLayers()))

    def test_run_group_layers_are_not_layer_settings_choices(self):
        self.show_run()
        ids = {n.layerId() for n in self.run_groups()[0].findLayers()}
        for combo in (self.w.cmbTileLayer, self.w.cmbBackgroundLayer):
            offered = {combo.itemData(i) for i in range(combo.count())}
            self.assertFalse(ids & offered)

    def test_no_cs_file_is_opened_while_suspended(self):
        self.show_run()
        self.w._cs_suspended += 1
        try:
            # as before the run folder is deleted: the file is let go ...
            self.w._release_cs_map_layers(force=True)
            # ... and drawing again does not open it once more
            self.w._refresh_preview_canvas()
            self.assertEqual(self.w._cs_map_layers, {})
            self.assertNotIn(self.files["1map"], self.drawn_sources())
        finally:
            self.w._cs_suspended -= 1
        self.w._refresh_preview_canvas()
        self.assertIn(self.files["1map"], self.drawn_sources())


if __name__ == "__main__":
    unittest.main()
