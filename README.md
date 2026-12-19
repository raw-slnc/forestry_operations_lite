# Forestry Operations Lite

A QGIS plugin for terrain analysis supporting forestry site assessment.

![UI Panel](forestry_operations_lite_UI_panel.jpg)

---

## Features

- Load DEM from local files or online sources (GSI elevation tiles for Japan; AWS Terrarium for global coverage; high-resolution open data for the Netherlands, France and New Zealand)
- Optional DSM — aligned to the analysis DEM grid; canopy height sets flow coefficients where DSM is valid, and editable fallback coefficients cover missing DSM cells. Each run records DSM coverage and applied settings in `params.json` and Analysis Conditions.
- Compute **slope stability** (infinite-slope factor of safety), **TWI** (Topographic Wetness Index), **valley terrain**, and **flow estimation**
- Create **CS Map** and **CS Valley** terrain visualizations with the analysis, used as preview base maps from Layer Settings
- Independent preview canvas: two buttons to the right of **Export to Project** match the preview to the QGIS main map, or the main map to the preview, when you choose
- Layer settings (background / tile / GPKG) displayed in the preview independent of analysis data
- Map lock: fix the preview to the analysis extent while continuing to navigate the main window freely
- Choosing an analysis run puts all of its results in its group in the Layers panel, unchecked, and the group stays when the plugin is closed; exported results are named and managed separately under **Named Exports**
- Preview status bar shows centre coordinates, scale, area (ha), and CRS
- Analysis, DEM/DSM fetching and WebODM Importer export run in the background, so QGIS stays responsive; analysis shows the current step and the estimated time remaining
- Running tasks can be stopped with **Stop** / **Cancel**; switching projects or closing the plugin window cancels a running task and removes its partial files

![QGIS Main Window](forestry_operations_lite_QGIS_window.jpg)

---

## CS Map Products

Check **CS Map** and/or **CS Valley** under **Terrain Data > CS Map Products** to create them on **Run Analysis**, from the same DEM as the analysis. They are kept in the analysis run folder (`cs_map.tif`, `cs_valley.tif`) and deleted, moved and exported together with the run. CS Valley is the CS Map with only its valleys kept and the rest faint, to lay over other base layers. They are listed in **Layer Settings > Tile Layer / Background Layer** for the selected analysis and drawn in the preview; choosing another analysis shows that analysis's own. The selected run's CS Map and CS Valley also appear in the **CS** group inside its `Run <number>` group in the Layers panel; the one drawn in the preview is checked. **Set As Layer** sets the new one as the **Tile Layer** after the analysis, without turning its display on (**Prefer CS Valley** chooses CS Valley when both are made). **Export to Project** adds them to the **CS** group at the bottom of the named group, unchecked, so they do not hide the main map. Not available for 5 m or coarser DEMs. Files in the `cs_map` folder written by earlier versions are left as they are.

> **Note:** The color balance is tuned for Forestry Operations Lite so analysis layers such as flow, wetness, and terrain features remain easy to interpret.

![CS-style terrain visualization with Valley Terrain and Flow Estimation overlaid](cs_style_map_example.jpg)

The CS立体図 method was proposed by Nagano Prefecture Forestry Research Center. The method is described as open, but exported maps also depend on the license and attribution requirements of the input DEM. CS Valley borrows the colour-scheme idea of CS立体図.

---

## Named Exports

Select an active analysis run and click **Export to Project**, then enter a unique name. FOL moves the run out of the active run sequence into **Named Exports** and adds the analysis display layers found for that run to QGIS as a persistent group with the same name. The current visibility, opacity, Filter, and Flow Buffer settings become the starting display state.

Selecting a Named Export that is already in the Layers panel connects FOL directly to those real project layers; it does not create a temporary `Run <name>` copy. Visibility, opacity, Filter, and Flow Buffer changes made through FOL are applied to the named layers and retained. A Named Export always uses its own display settings: it does not take over the settings of the analysis runs, and switching back to a run restores the run settings used before the Named Export was selected. QGIS styles are saved as adjacent `.qml` files, and enabled Flow Buffers are stored as real GeoTIFFs.

If the named group has been removed from Layers, selecting its name again asks **Load it permanently into Layers?** **Yes** reloads the saved layers and styles; **No** leaves the current selection and display unchanged. Groups exported by earlier versions (named `Forestry Operations Lite - <run>` and referring to the run folder) are left as they are. When that run is exported with Export to Project, those earlier groups are removed from the project and replaced by the new named group. If the project is then closed without saving, the plugin reconnects those groups to the Named Export the next time its window opens and shows a notice. Save the project to keep the new locations.

The folder also holds the analysis DEM (`elev_relief.tif`, shown as Elevation Background), so a Named Export stays complete after its source run or the DEM cache is deleted, and its folder can be moved to another project or PC. Runs and Named Exports made with FOL 0.x (the earlier version for QGIS 3) have no Hillshade or Elevation Background; FOL creates them in the background from the analysis DEM.

The internal storage path is `archive/<name>/`; **Named Exports** is the user-facing name.

---

## Analysis Run Group (Layers panel)

Choosing an analysis run in **Analysis Layer Display** puts all of its results into a `Run <number>` group in the Layers panel, unchecked. The plugin's display buttons only check and uncheck them; changes made in the Layers panel (checks, opacity, order) are not taken into the plugin.

- Inside the group, **Flow Estimation** holds Peak load, Mean load and Time load, and **Overall Risk** holds Overall Risk Index and High Risk Areas: only one of each is shown at a time, as with the plugin's buttons. **CS** holds the run's CS Map and CS Valley, and both can be shown. When the plugin shows a layer, it also checks the groups above it.
- Flow Buffers are made only while the plugin is open, and are removed from the group when it is closed. To keep them, use **Export to Project**.
- The group stays when the plugin is closed, so the results can be switched in the main map. When the plugin window goes behind another window, is minimized or is closed, the group and its Flow Estimation, Overall Risk and CS groups are expanded in the Layers panel.
- **Close Run** (left of **Export to Project**) removes the group from the project and returns the selector to **Select Run**. The run's files are kept; choose it again to show it.
- When the plugin starts, or a project is opened, with such a group in the project, it asks whether to open that run. **Open** shows the run as the plugin had it; **Start a new analysis** removes the group (the files are kept).
- When an overwrite analysis starts, moving blocks after **Clearing the previous run…** show that the previous results are being removed.

Named Exports use the same layout.

---

## Flow Direction Method (Valley / TWI)

The Valley Terrain analysis lets you choose how water flow is routed across the DEM when computing TWI and delineating valley zones. The choice is applied **to the Valley/TWI computation only** — flow estimation always uses D8. The three options trade off between a crisp channel line and a faithful wetness surface.

Before the water is routed, closed hollows and flat stretches in the DEM are filled, so a valley does not break off at a small hollow and go missing below it. TWI uses the slope of the original DEM.

> ℹ️ **The images below are illustrative comparisons of how each method behaves — not analysis deliverables.** They were rendered on a sample DEM (resampled to 2 m) purely to show the difference; your actual output rasters/vectors are produced by running the analysis.

*Example renders on a sample DEM — for comparison only, not plugin outputs.*

| D8 | D∞ | MFD |
|---|---|---|
| ![D8 example (sample DEM)](fol_flow_method_example_d8.jpg) | ![D∞ example (sample DEM)](fol_flow_method_example_dinf.jpg) | ![MFD example (sample DEM)](fol_flow_method_example_mfd.jpg) |
| **Single steepest** | **D-infinity** | **Multiple flow** |
| Water goes to one neighbour. Crisp single-line channels, but the TWI surface shows **striping artifacts**. | Flow split between two neighbours. **No striping**, valleys stay fairly sharp — a balanced middle ground. | Flow spread to all downslope cells. **Smoothest wetness surface**; valley zones follow the true valley bottom but look wider/fuzzier. |
| Best for **pinpointing where water concentrates** (danger lines, routing roads to avoid channels). | Best when you want **both a readable line and an artifact-free surface**. | Best for reading the **valley terrain itself** as a faithful area (wetness / disaster-risk surface). |

> **Note:** The TWI threshold that best separates valleys differs by method (the accumulation scale changes). Re-check the *TWI Threshold* after switching methods. In the example above, matching valley density required TWI ≈ 5.2 (D8), 5.4 (D∞), 5.9 (MFD).

---

## Virtual Shizuoka Features (Shizuoka Prefecture, Japan only)

These features use Virtual Shizuoka open data hosted on AWS S3 and are not available outside Shizuoka Prefecture.

- **VS LP/Grid 0.5 m DEM** — auto-fetched from S3 for the current canvas extent
- **Auto DSM** — selecting VS LP/Grid as DEM automatically fetches and sets VS LP/Ground as DSM; no manual DSM selection is needed
- **Export for WebODM Importer** — packages DTM, DSM and ortho into a ZIP for use with the [WebODM Importer](https://github.com/raw-slnc/webodm_importer) plugin (see [Export for WebODM Importer](#export-for-webodm-importer))

### VS LP/Grid workflow

1. Click **Browse** under DEM Data and select **VS LP/Grid (0.5m)**
2. DEM tiles are fetched from S3 for the current canvas extent
3. Immediately after, DSM (VS LP/Ground LAS → GeoTIFF) is fetched automatically for the same extent
4. The DSM browse button is disabled while VS LP/Grid is active (DSM is managed automatically)
5. **Cancel** on the DEM row cancels both DEM and DSM operations
6. **Clear** on the DEM row clears both DEM and DSM

---

## Export for WebODM Importer

The **Export for WebODM Importer** section packages the loaded terrain data into a ZIP that the [WebODM Importer](https://github.com/raw-slnc/webodm_importer) plugin can load directly.

**Requirements:**
- WebODM Importer plugin must be installed (controls are disabled otherwise)
- DEM source is one of: VS LP/Grid (Shizuoka), AHN4 DTM (Netherlands), IGN LiDAR HD MNT (France), LINZ DEM 1m (New Zealand)
- DSM is optional for every source (it is included when DSM Data is set)

**Buttons:**
- **Export** is enabled once the requirements are met, and greyed out while the exported ZIP is still valid, including after the project is reopened. If some orthophoto tiles could not be downloaded, it stays enabled so the export can be retried
- If a ZIP with the same DTM/DSM already exists (for example after the same area was fetched again), **Export** asks whether to use it instead of creating another one
- **Open in WODMI** is enabled once a ZIP has been exported and stays enabled until the DTM or DSM changes (a new selection, Clear, or a re-fetch) or the ZIP is deleted
- **Cancel** stops an export in progress

**What is included in the ZIP:**

| Source | DTM | DSM (if set) | Ortho |
|---|---|---|---|
| VS LP/Grid | VS LP/Grid (0.5 m) | VS LP → DSM (0.5 m) | VS LP/Ortho for the same tile range (skipped if not available) |
| AHN4 DTM | AHN4 DTM (0.5 m) | AHN4 DSM (0.5 m) | PDOK Luchtfoto 2021 (resampled to 0.25 m) |
| IGN LiDAR HD MNT | IGN LiDAR HD MNT (0.5 m) | IGN LiDAR HD MNS (0.5 m) | IGN BD ORTHO from the year closest to the LiDAR survey (0.25 m) |
| LINZ DEM 1m | LINZ DEM (1 m) | — (no DSM source yet) | LINZ aerial imagery from the survey closest to the DEM survey (0.25 m) |

- For the Netherlands, France and New Zealand, the orthophoto is cut to the DTM extent and grid, and the ZIP also contains `DATA_SOURCES.txt` with the data list, acquisition dates, sources and licences. The confirmation and completion dialogs show the same acquisition dates, and a note is shown when the orthophoto and the elevation data were acquired in different years or the orthophoto does not cover the whole area.
- Point clouds are not put into the ZIP. For VS LP/Grid, `las_sources.json` refers to the LAS files that were downloaded to create the DSM (`vs_lp_ground/`), and `README_LAS_LINKS.txt` lists their download URLs. For the other sources `las_sources.json` is written with an empty list.

Use the **Open in WODMI** button to open the exported ZIP directly in the WebODM Importer panel.

---

## DEM Sources

| Source | Coverage | Resolution | Notes |
|--------|----------|------------|-------|
| GSI DEM1A | Japan | ~1 m | Auto-fetched from canvas extent |
| GSI DEM5A | Japan | ~5 m | Auto-fetched from canvas extent |
| GSI DEM10B | Japan | ~10 m | Auto-fetched from canvas extent |
| AWS Terrarium | Worldwide | ~2–10 m eq. | Auto-fetched from canvas extent |
| Local file | Any | As-is | GeoTIFF, ZIP, or folder |
| Copernicus GLO-30 | Worldwide | 30 m | Free account required (OpenTopography) |
| VS LP/Grid | Shizuoka Pref., Japan | 0.5 m | Auto-fetched from S3 — see Virtual Shizuoka Features |
| Nagano Sabo Division R3-4 DEM | Nagano Pref., Japan | 0.5 m | Auto-fetched (HTTP Range) from G空間情報センター; DSM generated automatically from the same-year DCHM |
| Nagano Forestry Dept. DEM | Nagano Pref., Japan | 0.5 m | Auto-fetched (HTTP Range) from G空間情報センター; no DSM |
| AHN4 DTM / DSM | Netherlands | 0.5 m | PDOK WCS, EPSG:28992, CC0 |
| IGN LiDAR HD MNT / MNS | France (coverage still in progress) | 0.5 m | Géoplateforme WMS-R, EPSG:2154, Licence Ouverte (Etalab 2.0) |
| LINZ DEM | New Zealand | 1 m | COGs on AWS (nz-elevation), EPSG:2193, CC BY 4.0; requires a GDAL build with LERC support |

### Shizuoka and Nagano

- VS LP/Grid is listed in the DEM browser only when Design Preview overlaps Shizuoka Prefecture. This check uses a modified version of ["National Land Numerical Information (Administrative Area Data)", 2025 edition](https://nlftp.mlit.go.jp/ksj/gml/datalist/KsjTmplt-N03-2025.html) (MLIT, CC BY 4.0).
- The Nagano Sabo and Forestry Dept. DEMs are listed only when Design Preview overlaps their published tiles, and their published tiles are shown in yellow while a DEM is configured. Because the two kinds overlap, each is drawn as single diagonal lines (Sabo rising to the right, Forestry Dept. falling to the right); where both are published the lines cross. The coverage was made from the entries of every published ZIP on 2026-11-30. It is a tile-level guide; a tile can still be NoData in part.

### Open data sources outside Japan

- The Netherlands, France and New Zealand sources are listed in the DEM / DSM browser only when the Design Preview overlaps that country.
- With a DEM configured, a yellow mesh in Design Preview shows the published coverage of the Netherlands, France or New Zealand source. It is a tile-level guide; individual cells can still be NoData. After fetching, the actual DEM footprint is shown in blue and the DSM footprint in green, replacing yellow inside the fetched area.
- The DEM is fetched for the current Design Preview extent. For the Netherlands and France, the matching DSM (same survey) is then fetched automatically for the DEM extent. The DSM row can still be cancelled, cleared and fetched again on its own, and a DSM chosen later is also fetched for the DEM extent, so moving the map does not shift it.
- Clearing the DEM also clears the matching DSM.
- Fetched files are kept in `analysis_dem/netherlands/`, `france/` and `new_zealand/`. When a file fetched earlier from the same source already covers the needed extent, it is used without downloading again. Fetched data is deleted automatically; see Output Folder Structure.
- The PDOK WCS can be slow, LiDAR HD does not yet cover all of France, and the LINZ copy on AWS may lag the latest LINZ release. These notes are also shown in the DEM browser.
- LINZ DEM tiles are LERC-compressed. If the GDAL bundled with QGIS cannot read LERC (for example the Flatpak build), the plugin says so and does not fetch.

### Coverage meshes in Design Preview

- Blue shows the currently configured DEM and green the configured DSM. Yellow is a guide to published coverage outside these areas.
- **Data Area** (below Fullscreen, on the right) is available only while a DEM is configured. Cached files alone do not display a range or enable analysis.
- **Clear** hides the meshes. Clearing the DEM also disables Data Area and analysis until a DEM is configured again. Showing an analysis also hides the meshes; Data Area can show them again while the DEM remains configured.

### Restoring the last analysis

Opening a saved project restores the DEM, DSM and analysis settings from its last successful run. Clear, closing the plugin, failed runs and cancelled runs do not replace that record. The terrain information shows which run was restored. Missing or unreadable files remain unset; they are not downloaded automatically.

The record is created after the first successful analysis with this feature installed. Existing runs without this record are not restored automatically. Files inside the project folder use relative paths, so copy the project and its data folder together when moving to another PC. The latest successful inputs are retained for restoration even when their analysis folder is deleted.

### Re-fetching before analysis

For auto-fetched DEM sources (GSI, Terrarium, VS LP/Grid, Nagano, the Netherlands, France, New Zealand), the analysis uses the DEM already fetched. Only when the analysis area extends beyond it, the plugin asks whether to fetch it again; **OK** re-fetches the DEM (and the DSM, if set) and then runs the analysis, **No** cancels the run. Local DEM files are analysed on the overlapping part without asking.

### Snap to Last Run

With **Overwrite existing files** checked, **Snap to Last Run** appears next to it when the run to be overwritten was made from the same DEM file as the current one (same location, size and modified time) and its analysis area lies inside the current DEM. Otherwise it is hidden. It is off by default.

Ticking it shows the area of that run in Design Preview and turns off **Lock Map**. The analysis then uses exactly that area, whatever the preview shows. Resizing the window keeps it; moving or zooming the preview (including the buttons that match it to the main map) unticks it, and the analysis follows the preview as usual. Tick it again to return to the area of that run.

Results whose settings have not changed are taken from that run instead of being calculated again: Slope Stability, Valley Terrain, Flow Estimation (also only with the same DSM file), CS Map and CS Valley. Results are reused only from a run made with the same plugin version and the same analysis grid. Hillshade, Elevation Background and Overall Risk are always calculated again. The message after the analysis lists what was reused. Without Snap to Last Run, an overwrite calculates everything again.

The area and DEM are recorded from version 2.1.0, so runs made earlier need one new analysis before the option appears. It is also not offered after the DEM file has been made again (for example, after fetching VS tiles again) or after the data has been moved to another folder or PC.

### CRS recommendations

- Analysis automatically prepares a north-up, square, metre-based DEM grid. Suitable projected CRSs (including Japanese plane rectangular systems) are retained; geographic, Web Mercator and non-metric inputs are converted to local UTM (80°S–84°N).
- DSM is reprojected and aligned to the **final DEM grid**, including resolution, extent and pixel origin. Missing DSM pixels remain NoData; the existing manual flow-coefficient fallback applies there.
- Source files are preserved. Changing the project display CRS is not required. The analysis CRS, grid and resampling are recorded in `params.json`. CS Map and CS Valley are made from the same prepared DEM.
- The source CRS must be defined. Declared elevation scales/offsets and metre/foot units are applied; unspecified elevation units are assumed to be metres. DEM and DSM must share a height datum: unknown datums cannot be inferred, and explicitly incompatible height datums are rejected during alignment.

**UTM zone examples:**

| Region | Recommended CRS |
|--------|----------------|
| Japan (126–132°E) | EPSG:32652 |
| Japan (132–138°E) | EPSG:32653 |
| Japan (138–144°E) | EPSG:32654 |
| Peru / Bolivia (66–72°W) | EPSG:32719 |
| Peru / Bolivia (72–78°W) | EPSG:32718 |
| Southeast Asia | UTM zone for longitude |

---

## Requirements

- QGIS 3.44 or later (including QGIS 4.x)
- Python 3.x (bundled with QGIS)
- numpy, GDAL, scipy (bundled with QGIS)

---

## Installation

1. Download the ZIP from [Releases](https://github.com/raw-slnc/forestry_operations_lite/releases)
2. In QGIS: **Plugins > Manage and Install Plugins > Install from ZIP**
3. The plugin appears in the **Raster toolbar** and **Raster menu**

---

## Usage

1. Click the **FOL** icon in the Raster toolbar to open the plugin window
2. Select a DEM source under **Terrain Data**
3. Set background / tile / GPKG layers under **Layer Settings**
4. Run terrain analysis — the results are added to the Layers panel in a group for the run, unchecked; the plugin's display buttons check them
5. To keep a result under a recognizable name, select its run and click **Export to Project**; it moves to **Named Exports**
6. Toggle and edit active or named analysis layers using the controls in the preview panel

---

## Output Folder Structure

All output is written to `{project_folder}/forestry_operations_lite/`.
If the QGIS project has not been saved, `~/.qgis/forestry_operations_lite/` is used as a fallback.

```
forestry_operations_lite/
│
├── last_analysis/                # Last successful settings, one record per project
│
├── analysis_dem/                 # DEM / DSM used by analyses (VS / Nagano DEMs reuse matching inputs)
│   │                             #   deleted when unused; last successful inputs are retained
│   ├── gsi/                      # GSI (gsi_dem5a_YYYYMMDD_HHMMSS_utm53.tif ← reprojected to UTM)
│   ├── terrarium/                # Terrarium
│   ├── vs/                       # VS LP/Grid (vs_grid_YYYYMMDD_HHMMSS_….tif) — Shizuoka only
│   ├── nagano/                   # Nagano DEM (nagano_sabo_/nagano_rinmu_…) and DSM (nagano_dsm_…)
│   ├── netherlands/              # AHN4 (ahn_dtm_… / ahn_dsm_…)
│   ├── france/                   # IGN LiDAR HD (ign_lidarhd_mnt_… / ign_lidarhd_mns_…)
│   └── new_zealand/              # LINZ (linz_dem_…)
│
├── tiles/                        # Tiles reused by the next fetch
│   │                             #   each fetch deletes tiles older than the previous fetch
│   ├── vs_dem/grid_YYYY/         # VS LP/Grid tiles by survey year — Shizuoka only
│   ├── nagano_sabo_dem/          # Nagano Sabo Division DEM tiles
│   ├── nagano_rinmu_dem/         # Nagano Forestry Dept. DEM tiles
│   └── nagano_dchm/              # Nagano DCHM (canopy height) tiles
│
├── vs_lp_ground/                 # VS LP/Ground DSM tiles — Shizuoka only (stays here: exported ZIPs point to the LAS)
│   ├── {tile_code}.las                        ← raw LAS point cloud
│   ├── {tile_code}_dsm.tif                   ← converted DSM
│   └── vs_dsm_YYYYMMDD_HHMMSS.tif            ← merged (multi-tile)
│
├── zip/                          # Export ZIPs for WebODM Importer
│   ├── FOL_YYYYMMDD-all.zip
│   └── FOL_YYYYMMDD_2-all.zip                ← sequential if same day
│
├── cs_map/                       # CS MAP exports of earlier versions (no longer written)
│
├── archive/                      # Internal storage for Named Exports
│   └── {name}/
│       ├── fol_archive.json      ← name, source run, saved display state
│       ├── params.json           ← analysis parameters
│       ├── *.qml                 ← saved QGIS styles
│       └── *_buffer_weak.tif / *_buffer_strong.tif  ← saved Flow Buffers when enabled
│
└── {run_number}/                 # Active analysis results (e.g. 0017, 0027, 0030+2)
    ├── params.json               ← analysis parameters
    ├── stability_fs.tif          ← slope stability factor of safety
    ├── unstable_zones.gpkg       ← FS < threshold polygons
    ├── twi.tif                   ← Topographic Wetness Index
    ├── valley_zones.gpkg         ← valley / wetland zones (TWI threshold)
    ├── tc.tif                    ← time of concentration [h]
    ├── flow_peak.tif             ← peak discharge Qp [m³/s]
    ├── flow_mean.tif             ← mean discharge Qm [m³/s]
    ├── integrated_risk_index.tif ← overall risk index (auto-generated)
    ├── integrated_high_risk_mask.tif ← display raster for high-risk areas
    └── integrated_high_risk.gpkg ← high-risk area polygons
```

**Run number format:** `{seq:03d}{n_files:1d}` (e.g. `0017` = sequence 001, 7 files).
When more than 9 files: `{seq}0+{n-10}` (e.g. `0030+2` = sequence 003, 12 files).

**Export to Project** moves the selected active run directory into `archive/<name>/`. It is then managed under **Named Exports**, is no longer part of the numbered active runs, and is not replaced by later overwrite analyses.


---

## Support

If you find this plugin useful, your support is appreciated.
https://paypal.me/rawslnc

## License

This project is licensed under the GNU General Public License v2 or later.

The plugin bundles two third-party libraries in `vendor/`, each under its own license: laspy 2.7.0 (BSD 2-Clause, `vendor/laspy/LICENSE.txt`) and defusedxml 0.7.1 (Python Software Foundation License Version 2, `vendor/defusedxml/LICENSE`). Their sources and the changes made to them are listed in `vendor/README.md`.

## Author and Copyright

Hideharu Masai (Copyright © 2026)

---

---

# Forestry Operations Lite（日本語）

林業サイトの地形解析を支援するQGISプラグインです。

---

## 機能

- ローカルファイルまたはオンラインのソース（国土地理院標高タイル・AWS Terrarium全球対応・オランダ／フランス／ニュージーランドの高精度オープンデータ）からDEMを読み込み
- DSMオプション — 解析用DEMのグリッドに合わせ、有効なDSMでは樹冠高から流出・流速係数を自動算出。欠損部は指定した補完係数を使用し、DSM適用率と使用条件を `params.json` と Analysis Conditions に記録・表示します。
- **斜面安定性**（無限斜面安全率）・**TWI**（地形湿潤指数）・**沢地形**・**流量推測**を計算
- 解析と一緒に **CS Map**・**CS Valley** 地形表現を作り、Layer Settings からプレビューのベースマップとして使える
- 独立して動かせるプレビューキャンバス：**Export to Project** の右の2つのボタンで、プレビューをQGISメインマップへ、またはメインマップをプレビューへ、必要なときに合わせる
- 解析データの有無に関わらず、レイヤー設定（背景・タイル・GPKG）をプレビューに表示
- 地図ロック：解析範囲にプレビューを固定しながら、メインウィンドウは自由に操作可能
- 解析番号を選ぶと、その解析の結果をすべてレイヤーパネルのグループにチェックを外して入れ、プラグインを閉じてもグループは残る。書き出した結果は名前を付けて **Named Exports** で別管理
- プレビューステータスバーに中心座標・縮尺・面積（ha）・CRSを表示
- 解析・DEM/DSMの取得・WebODM Importer向け書き出しはバックグラウンドで行い、QGISの操作を止めない。解析中は現在の段階と残り時間の目安を表示
- 実行中の処理は **Stop** / **Cancel** で中止でき、プロジェクトの切り替えやプラグインウィンドウを閉じた場合も中止して途中のファイルを削除

---

## CS Map Products

**Terrain Data > CS Map Products** で **CS Map**・**CS Valley** にチェックすると、**Run Analysis** のときに解析と同じDEMから作ります。解析番号のフォルダ（`cs_map.tif`、`cs_valley.tif`）に入り、解析と一緒に削除・移動・書き出しされます。CS Valley はCS Mapの谷だけを残し、ほかを薄くしたもので、別のベースレイヤーの上に重ねて使います。選んでいる解析のものを **Layer Settings > Tile Layer / Background Layer** の選択肢に出して、プレビューに描きます。選んでいる解析の CS Map・CS Valley は、レイヤーパネルの `Run <番号>` グループの中の **CS** グループにも入ります。プレビューに描いているものにはチェックが入ります。解析を切り替えると、その解析のものに入れ替わります。**Set As Layer** をオンにすると解析の後に **Tile Layer** に設定します。表示はオンにしません（両方作ったときは **Prefer CS Valley** で CS Valley を選びます）。**Export to Project** では、メイン地図を隠さないよう、命名グループの一番下の **CS** にチェックを外して加えます。5m以上の粗いDEMでは使えません。以前の版が `cs_map` フォルダに書き出したファイルはそのまま残ります。

> **注意:** 本プラグインでは、流量・湿潤・地形特徴などの解析データを判断しやすいよう、CS系地形表現の色味を調整しています。

![CS系地形表現にValley TerrainとFlow Estimationを重ねた表示例](cs_style_map_example.jpg)

CS立体図は長野県林業総合センターが考案した地形表現図法です。図法自体はオープンと説明されていますが、出力した地図の利用条件は入力DEMのライセンス・出典表示条件にも従います。CS ValleyはCS立体図の配色の考えを流用しています。

---

## Named Exports

実行中の解析番号を選んで **Export to Project** を押し、重複しない名前を付けます。FOLはそのRunを解析番号の一覧から **Named Exports** へ移し、そのRunにある解析表示用レイヤーを同じ名前の永続グループとしてQGISへ追加します。現在の表示状態、不透明度、Filter、Flow Bufferが初期表示として引き継がれます。

レイヤーパネルに存在するNamed Exportを選ぶと、FOLは一時的な `Run <名前>` の複製を作らず、その実レイヤーへ直接接続します。FOLで変更した表示、不透明度、Filter、Flow Bufferは命名レイヤーへ適用され、保持されます。Named Export は常に自分の表示の設定を使います。解析番号の設定を引き継がず、解析番号に戻ると、Named Export を選ぶ前の解析番号の設定に戻ります。QGISスタイルは隣接する`.qml`へ保存し、有効なFlow Bufferは実体のあるGeoTIFFとして保存します。

命名グループをレイヤーパネルから削除した後、その名前を再び選ぶと **Load it permanently into Layers?** と確認します。**Yes** の場合だけ保存済みレイヤーとスタイルを再読み込みし、**No** の場合は現在の選択と表示を変えません。以前の版で書き出したグループ（`Forestry Operations Lite - <解析番号>` で、解析番号のフォルダを参照しているもの）は、そのまま使えます。その解析番号を Export to Project で書き出すと、以前のグループはプロジェクトから外し、名前を付けたグループに置き換えます。そのあと保存せずにプロジェクトを閉じた場合は、次にプラグインの窓を開いたときに Named Export へ付け直し、お知らせを出します。新しい場所を残すため、プロジェクトを保存してください。

フォルダには解析のDEM（`elev_relief.tif`、Elevation Backgroundとして表示）も入るので、元の解析やDEMキャッシュを削除してもNamed Exportはそろったまま使え、フォルダを別のプロジェクトや別のPCへ移せます。QGIS 3 用の旧版 FOL（0.x）で作った解析番号と Named Export には Hillshade と Elevation Background がないので、FOL が解析のDEMからバックグラウンドで作ります。

内部保存先は `archive/<名前>/` です。ユーザー向けの名称は **Named Exports** です。

---

## 解析番号のグループ（レイヤーパネル）

**Analysis Layer Display** で解析番号を選ぶと、その解析の結果をすべて、レイヤーパネルの `Run <番号>` グループにチェックを外して入れます。プラグインの表示ボタンはチェックを入れ外しするだけです。レイヤーパネルで変えたこと（チェック・不透明度・順番）はプラグインに取り込みません。

- グループの中の **Flow Estimation** には Peak load・Mean load・Time load、**Overall Risk** には Overall Risk Index と High Risk Areas が入り、プラグインのボタンと同じく、それぞれ1つだけを表示します。**CS** にはその解析の CS Map と CS Valley が入り、両方を表示できます。プラグインでレイヤーを表示すると、その上のグループのチェックも入れます。
- Flow Buffer はプラグインを開いている間だけ作り、閉じるとグループから外します。残したいときは **Export to Project** を使ってください。
- プラグインを閉じてもグループは残るので、メイン地図で結果を切り替えられます。プラグインの窓がほかの窓の後ろに回ったとき、最小化したとき、閉じたときは、レイヤーパネルでグループとその中の Flow Estimation・Overall Risk・CS を開きます。
- **Close Run**（**Export to Project** の左）は、グループをプロジェクトから外し、選択欄を **Select Run** に戻します。解析のファイルは残るので、選び直せばまた表示できます。
- プロジェクトにこのグループがある状態でプラグインを開いたとき、またはプロジェクトを開いたときは、その解析を開くかを確認します。**Open** はプラグインで表示していたとおりに開き、**Start a new analysis** はグループを外します（ファイルは残ります）。
- 上書きの解析を始めると、前の結果を外している間、**Clearing the previous run…** の後ろに動くブロックを出します。

Named Export も同じ構成です。

---

## 沢地形の流向方式（Valley / TWI）

沢地形（Valley Terrain）解析では、TWI計算と沢ゾーン抽出のときに**水の流し方（流向方式）**を選べます。この選択は**沢地形（TWI）にのみ**適用され、流量推測は常にD8です。3方式は「沢の線のくっきりさ」と「湿り分布の正確さ」のトレードオフになります。

水を流す前に、DEMの閉じた窪地と平らな並びを埋めるので、小さな窪地で沢が途切れて、その下流が欠けることはありません。TWI の傾斜は元のDEMのものを使います。

> ℹ️ **下の画像は各方式の挙動の違いを示す説明用の比較図であり、解析成果物ではありません。** 違いを示すためだけにサンプルDEM（2mリサンプル）で描画したものです。実際の出力ラスタ／ベクタは解析を実行して生成されます。

*サンプルDEMでの描画例 — 比較用であり、プラグインの成果物ではありません。*

| D8 | D∞ | MFD |
|---|---|---|
| ![D8 example (sample DEM)](fol_flow_method_example_d8.jpg) | ![D∞ example (sample DEM)](fol_flow_method_example_dinf.jpg) | ![MFD example (sample DEM)](fol_flow_method_example_mfd.jpg) |
| **単一最急（1方向）** | **D∞（Tarboton）** | **多方向（MFD）** |
| 水を1マスにだけ流す。沢が細い1本線でくっきり出るが、TWI面に**縦縞のアーティファクト**が出る。 | 隣接2マスに分けて流す。**縞が出ず**、沢の線もそこそこ残る中間型。 | 下り方向すべてに分配。**最もなめらかな湿り分布**。沢ゾーンは実際の谷底に沿うが太く曖昧に見える。 |
| **水が集まる危険筋を特定**したいとき（崩れやすい筋・道で避ける筋の把握）に向く。 | **線も残しつつ縞のない面**が欲しいときに向く。 | **沢地形そのものを面として正確に**見たいとき（湿り・災害リスク面）に向く。 |

> **注意：** 沢をうまく分ける最適なTWI閾値は方式ごとにズレます（集水のスケールが変わるため）。方式を切り替えたら *TWI Threshold* を再調整してください。上図では沢の量を揃えるのに TWI ≈ 5.2（D8）・5.4（D∞）・5.9（MFD）が必要でした。

---

## バーチャル静岡機能（静岡県限定）

AWS S3上のバーチャル静岡オープンデータを使用する機能です。静岡県外では利用できません。

- **VS LP/Grid 0.5m DEM** — 現在のキャンバス範囲のタイルをS3から自動取得
- **DSM自動設定** — DEMにVS LP/Gridを選択すると、VS LP/GroundがDSMとして自動取得・設定される（手動でのDSM選択は不要）
- **Export for WebODM Importer** — DTM・DSM・オルソを [WebODM Importer](https://github.com/raw-slnc/webodm_importer) プラグイン向けZIPにエクスポート（[Export for WebODM Importer](#export-for-webodm-importer-1) 参照）

### VS LP/Grid ワークフロー

1. DEM Data の **Browse** をクリックし、**VS LP/Grid (0.5m)** を選択
2. 現在のキャンバス範囲に対してS3からDEMタイルを取得
3. 取得完了後、同じ範囲のDSM（VS LP/Ground LAS → GeoTIFF）を自動取得
4. VS LP/Grid 使用中はDSM Browseボタンが無効（DSMは自動管理）
5. **DEM行のCancel** でDEM・DSM両方の処理をキャンセル
6. **DEM行のClear** でDEM・DSM両方をクリア

---

## Export for WebODM Importer

**Export for WebODM Importer** セクションでは、読み込み済みの地形データを [WebODM Importer](https://github.com/raw-slnc/webodm_importer) プラグインが直接読み込めるZIP形式にまとめます。

**使用条件：**
- WebODM Importer プラグインがインストールされていること（未インストール時はすべての操作が無効）
- DEMソースが VS LP/Grid（静岡）・AHN4 DTM（オランダ）・IGN LiDAR HD MNT（フランス）・LINZ DEM 1m（ニュージーランド）のいずれかであること
- DSM はどのソースでも任意（DSM Data がセットされていれば含める）

**ボタン：**
- **Export** は条件が揃うと押せるようになり、書き出したZIPが有効な間はグレーになる（プロジェクトを開き直した後も同じ）。取得できなかったオルソのタイルがあるときは、やり直せるように押せるまま
- 同じ DTM・DSM のZIPがすでにあるとき（同じ範囲を取り直した後など）は、**Export** を押すと、新しく作らずにそのZIPを使うか確認する
- **Open in WODMI** はZIPを書き出すと押せるようになり、DTM・DSM が変わる（選び直し・Clear・取り直し）か、ZIPが削除されるまで押せるまま
- **Cancel** で書き出しを中止

**ZIPに含まれるデータ：**

| ソース | DTM | DSM（セット時） | Ortho |
|---|---|---|---|
| VS LP/Grid | VS LP/Grid（0.5 m） | VS LP → DSM（0.5 m） | 同じタイル範囲の VS LP/Ortho（対象外エリアはスキップ） |
| AHN4 DTM | AHN4 DTM（0.5 m） | AHN4 DSM（0.5 m） | PDOK Luchtfoto 2021（0.25 mに変換） |
| IGN LiDAR HD MNT | IGN LiDAR HD MNT（0.5 m） | IGN LiDAR HD MNS（0.5 m） | LiDAR の撮影年に最も近い年の IGN BD ORTHO（0.25 m） |
| LINZ DEM 1m | LINZ DEM（1 m） | ―（DSM ソースは未対応） | DEM の測量に最も近い撮影の LINZ 航空写真（0.25 m） |

- オランダ・フランス・ニュージーランドでは、オルソを DTM の範囲・格子に合わせて切り出し、データ一覧・撮影時期・出典・ライセンスを書いた `DATA_SOURCES.txt` もZIPに入れます。確認・完了の窓にも同じ撮影時期を表示し、オルソと標高データの撮影年が違う場合や、オルソが範囲全体を覆わない場合は注記を出します。
- 点群はZIPに入れません。VS LP/Grid では、DSM 作成のために取得した LAS（`vs_lp_ground/`）を `las_sources.json` で参照し、`README_LAS_LINKS.txt` にダウンロードURLを記載します。ほかのソースでは `las_sources.json` を空の一覧で書き出します。

**Open in WODMI** ボタンを押すと、エクスポートしたZIPをWebODM Importerパネルで直接開けます。

---

## DEMソース

| ソース | カバレッジ | 解像度 | 備考 |
|--------|-----------|--------|------|
| 国土地理院 DEM1A | 日本 | 約1 m | キャンバス範囲から自動取得 |
| 国土地理院 DEM5A | 日本 | 約5 m | キャンバス範囲から自動取得 |
| 国土地理院 DEM10B | 日本 | 約10 m | キャンバス範囲から自動取得 |
| AWS Terrarium | 全球 | 約2〜10 m相当 | キャンバス範囲から自動取得 |
| ローカルファイル | 任意 | 元データ準拠 | GeoTIFF・ZIP・フォルダ |
| Copernicus GLO-30 | 全球 | 30 m | 無料アカウント必要（OpenTopography） |
| VS LP/Grid | 静岡県 | 0.5 m | S3から自動取得 — バーチャル静岡機能参照 |
| 長野県 砂防課 R3-4 DEM | 長野県 | 0.5 m | G空間情報センターから自動取得（HTTP Range）。同年度のDCHMからDSMを自動生成 |
| 長野県 林務部 DEM | 長野県 | 0.5 m | G空間情報センターから自動取得（HTTP Range）。DSMなし |
| AHN4 DTM / DSM | オランダ | 0.5 m | PDOK WCS、EPSG:28992、CC0 |
| IGN LiDAR HD MNT / MNS | フランス（整備中の地域あり） | 0.5 m | Géoplateforme WMS-R、EPSG:2154、Licence Ouverte（Etalab 2.0） |
| LINZ DEM | ニュージーランド | 1 m | AWS上のCOG（nz-elevation）、EPSG:2193、CC BY 4.0。LERCに対応したGDALが必要 |

### 静岡県・長野県

- VS LP/Grid は、Design Preview が静岡県に掛かっているときだけ DEM ブラウザに表示されます。この判定には、[「国土数値情報（行政区域データ）」2025年版](https://nlftp.mlit.go.jp/ksj/gml/datalist/KsjTmplt-N03-2025.html)（国土交通省、CC BY 4.0）を加工して利用しています。
- 長野県の砂防課・林務部 DEM は、Design Preview が公開タイルに掛かっているときだけ表示され、DEM 設定済みのときは公開タイルを黄色で示します。2種類が重なるので、それぞれ一方向の斜線で描きます（砂防課は右上がり、林務部は右下がり）。両方が公開されている所は斜線が交わります。この範囲は 2026-11-30 に公開 ZIP の中身を全件読んで作ったものです。タイル単位の目安で、タイルの一部が NoData の場合があります。

### 日本以外のオープンデータ

- オランダ・フランス・ニュージーランドのソースは、Design Preview がその国に掛かっているときだけ DEM / DSM ブラウザに表示されます。
- DEM 設定済みのときは、オランダ・フランス・ニュージーランドの公開範囲を Design Preview に黄色の網目で表示します。これはタイル単位の目安で、タイル内に NoData が残る場合があります。取得後は、実際に取得した DEM 範囲を青、DSM 範囲を緑で表示し、取得済み部分の黄色と切り替わります。
- DEM は現在の Design Preview の範囲で取得します。オランダ・フランスでは、続けて同じ測量の DSM を DEM の範囲で自動取得します。DSM 行は単独で中止・Clear・再取得でき、あとから選んだ DSM も DEM の範囲で取得するため、地図を動かしてもずれません。
- DEM を Clear すると、組の DSM もクリアします。
- 取得したファイルは `analysis_dem/` の `netherlands/`・`france/`・`new_zealand/` に残し、同じソースで前に取得したファイルが必要な範囲を覆っていれば、ダウンロードせずにそれを使います。取得データは自動で削除されます（出力フォルダ構造を参照）。
- PDOK の WCS は時間がかかることがあり、LiDAR HD はフランス全土をまだ覆っておらず、AWS 上の LINZ データは最新版より遅れることがあります。これらの注意は DEM ブラウザにも表示します。
- LINZ DEM のタイルは LERC 圧縮です。QGIS に同梱の GDAL が LERC を読めない場合（Flatpak 版など）は、その旨を表示して取得しません。

### Design Preview の網目

- 青は現在設定されている DEM、緑は設定されている DSM の範囲です。黄色はその外側の公開データ範囲の目安です。
- **Data Area**（Fullscreen の下、右寄せ）は DEM 設定済みのときだけ使えます。保存済みファイルがあるだけでは範囲を表示せず、解析も有効にしません。
- **Clear** で範囲表示を消します。DEM を Clear すると、DEM を設定し直すまで Data Area と解析は無効になります。解析結果を表示したときも範囲を隠しますが、DEM 設定済みなら Data Area で再表示できます。

### 前回の解析設定の復元

保存したプロジェクトを開くと、そのプロジェクトで最後に成功した解析の DEM・DSM と解析設定を復元します。Clear・終了・解析の失敗や中止では、この記録を上書きしません。地形情報欄には復元元の解析番号を表示します。ファイルが見つからない場合や読み込めない場合は未設定とし、自動では取得しません。

復元記録は、この機能を導入した後の最初の解析成功時に作られます。記録のない従来の解析からは自動復元しません。プロジェクトフォルダ内のファイルは相対パスで記録するため、別 PC へ移す場合はプロジェクトとデータフォルダをまとめてコピーしてください。最後の成功時に使ったデータは、解析フォルダを削除しても復元用に保持します。

### 解析前の再取得

自動取得型の DEM（国土地理院・Terrarium・VS LP/Grid・長野・オランダ・フランス・ニュージーランド）は、取得済みの DEM で解析します。解析範囲がその外に出るときだけ再取得するかを確認し、**OK** で DEM（DSM がセットされていれば DSM も）を取り直してから解析、**No** で解析を中止します。ローカルの DEM ファイルは確認なしで重なる部分を解析します。

### Snap to Last Run（前回の範囲で上書き）

**Overwrite existing files** にチェックを入れると、上書きする解析が今と同じ DEM ファイル（場所・大きさ・更新時刻が同じ）から作られていて、その解析範囲が今の DEM に収まるときだけ、横に **Snap to Last Run** が出ます。それ以外は出ません。最初はオフです。

チェックを入れると、その解析の範囲を Design Preview に出し、**Lock Map** を外します。解析は、プレビューに何が映っていても、その範囲で行います。ウィンドウの大きさを変えても範囲は変わりません。プレビューを移動・拡大縮小すると（本体地図に合わせるボタンを含む）チェックが外れ、いつもどおりプレビューの範囲で解析します。もう一度入れると、その解析の範囲に戻ります。

条件の変わらない結果は、計算し直さずにその解析のものを使います。対象は Slope Stability・Valley Terrain・Flow Estimation（DSM ファイルも同じときだけ）・CS Map・CS Valley です。使い回すのは、プラグインの版と解析の格子が同じ解析からだけです。Hillshade・Elevation Background・Overall Risk は毎回計算し直します。使い回したものは、解析後のメッセージに出ます。Snap to Last Run を使わない上書きでは、すべて計算し直します。

範囲と DEM の記録は 2.1.0 から行うため、それより前の解析では、一度解析し直すと出るようになります。DEM ファイルを作り直したとき（VS のタイルを取り直したときなど）や、データを別のフォルダ・PC へ移したときも出ません。

### CRS推奨

- 解析前にDEMをメートル単位・北向き・正方形セルへ自動調整します。適切な投影座標系（日本の平面直角座標系など）は維持し、緯度経度・Web Mercator・メートル以外のCRSは地域のUTMへ変換します（南緯80度～北緯84度）。
- DSMは**最終的な解析用DEMの格子**へ再投影・位置合わせします。解像度・範囲・ピクセル原点を一致させ、DSM欠損箇所はNoDataのまま扱い、従来どおり手動指定の流出・流速係数を使用します。
- 元ファイルは変更しません。プロジェクトの表示CRSを変更する必要はありません。解析CRS・格子・補間方法は `params.json` に記録します。CS Map・CS Valleyも同じ前処理をしたDEMから作ります。
- 入力CRSが不明な場合は停止します。標高の倍率・オフセット・メートル／フィート単位の明示情報は反映し、標高単位が未記載ならメートルとみなします。DEMとDSMの高さの基準は揃えてください。不明な高さの基準は推測できず、明示的に異なる高さの基準は位置合わせ時に検出して中止・再試行・DSMなしで続行を選択できます。

**UTMゾーン例：**

| 地域 | 推奨CRS |
|------|---------|
| 日本（東経126〜132°） | EPSG:32652 |
| 日本（東経132〜138°） | EPSG:32653 |
| 日本（東経138〜144°） | EPSG:32654 |
| ペルー・ボリビア（西経66〜72°） | EPSG:32719 |
| ペルー・ボリビア（西経72〜78°） | EPSG:32718 |
| 東南アジア | 経度に対応するUTMゾーン |

---

## 動作環境

- QGIS 3.44 以降（QGIS 4.x を含む）
- Python 3.x（QGIS同梱）
- numpy、GDAL、scipy（QGIS同梱）

---

## インストール

1. [Releases](https://github.com/raw-slnc/forestry_operations_lite/releases) からZIPをダウンロード
2. QGISで **プラグイン > プラグインの管理とインストール > ZIPからインストール**
3. **ラスターツールバー**および**ラスターメニュー**にプラグインが追加されます

---

## 使い方

1. ラスターツールバーの **FOL** アイコンをクリックしてプラグインウィンドウを開く
2. **Terrain Data** でDEMソースを選択
3. **レイヤー設定** で背景・タイル・GPKGレイヤーを設定
4. 地形解析を実行 — 解析結果はレイヤーパネルの解析番号のグループにチェックを外して追加。プラグインの表示ボタンでチェックを入れる
5. 結果を識別しやすい名前で残す場合は、解析番号を選んで **Export to Project** を押す — **Named Exports** へ移動
6. プレビューパネルの操作で、実行中または名前付きの解析レイヤーを表示・編集

---

## 出力フォルダ構造

すべての出力は `{プロジェクトフォルダ}/forestry_operations_lite/` に書き込まれます。
QGISプロジェクトが未保存の場合は `~/.qgis/forestry_operations_lite/` にフォールバックします。

```
forestry_operations_lite/
│
├── last_analysis/                # 最後に成功した解析の設定（プロジェクトごと）
│
├── analysis_dem/                 # 解析に使う DEM / DSM（VS・長野DEMは同じ元タイルなら再利用）
│   │                             #   不要になれば削除（最後の成功時の入力は保持）
│   ├── gsi/                      # 国土地理院（gsi_dem5a_YYYYMMDD_HHMMSS_utm53.tif ← UTMに再投影済み）
│   ├── terrarium/                # Terrarium
│   ├── vs/                       # VS LP/Grid（vs_grid_YYYYMMDD_HHMMSS_….tif、静岡限定）
│   ├── nagano/                   # 長野の DEM（nagano_sabo_／nagano_rinmu_…）と DSM（nagano_dsm_…）
│   ├── netherlands/              # AHN4（ahn_dtm_…／ahn_dsm_…）
│   ├── france/                   # IGN LiDAR HD（ign_lidarhd_mnt_…／ign_lidarhd_mns_…）
│   └── new_zealand/              # LINZ（linz_dem_…）
│
├── tiles/                        # 次の取得で使い回すタイル
│   │                             #   取得するたびに、前回の取得分より古いものが削除される
│   ├── vs_dem/grid_YYYY/         # VS LP/Grid タイル（測量年ごと、静岡限定）
│   ├── nagano_sabo_dem/          # 長野県 砂防課 DEMタイル
│   ├── nagano_rinmu_dem/         # 長野県 林務部 DEMタイル
│   └── nagano_dchm/              # 長野県 DCHM（樹冠高）タイル
│
├── vs_lp_ground/                 # VS LP/Ground DSMタイル（静岡限定。書き出したZIPがLASを指すので動かさない）
│   ├── {タイルコード}.las                     ← 生LAS点群
│   ├── {タイルコード}_dsm.tif               ← 変換済みDSM
│   └── vs_dsm_YYYYMMDD_HHMMSS.tif            ← マージ済み（複数タイル）
│
├── zip/                          # WebODM Importer向けエクスポートZIP
│   ├── FOL_YYYYMMDD-all.zip
│   └── FOL_YYYYMMDD_2-all.zip                ← 同日2回目以降
│
├── cs_map/                       # 以前の版のCS MAP出力（今は書き出さない）
│
├── archive/                      # Named Exportsの内部保存先
│   └── {名前}/
│       ├── fol_archive.json      ← 名前、元の解析番号、保存済み表示状態
│       ├── params.json           ← 解析パラメータ
│       ├── *.qml                 ← 保存済みQGISスタイル
│       └── *_buffer_weak.tif / *_buffer_strong.tif  ← 有効時に保存するFlow Buffer
│
└── {解析番号}/                   # 実行中の解析結果（例: 0017, 0027, 0030+2）
    ├── params.json               ← 解析パラメータ
    ├── stability_fs.tif          ← 斜面安定性（安全率）
    ├── unstable_zones.gpkg       ← 不安定ゾーンポリゴン（FS < 閾値）
    ├── twi.tif                   ← 地形湿潤指数（TWI）
    ├── valley_zones.gpkg         ← 沢地形・湿潤ゾーンポリゴン（TWI閾値）
    ├── tc.tif                    ← 到達時間 Tc [h]
    ├── flow_peak.tif             ← ピーク流量 Qp [m³/s]
    ├── flow_mean.tif             ← 平均流量 Qm [m³/s]
    ├── integrated_risk_index.tif ← 統合リスク指標（自動生成）
    ├── integrated_high_risk_mask.tif ← 高リスクエリア表示用ラスタ
    └── integrated_high_risk.gpkg ← 高リスクエリアポリゴン
```

**解析番号フォーマット：** `{連番3桁}{ファイル数1桁}`（例: `0017` = シーケンス001・7ファイル）
ファイル数が10以上の場合: `{連番}0+{n-10}`（例: `0030+2` = シーケンス003・12ファイル）

**Export to Project** を実行すると、選択した解析Runのフォルダを `archive/<名前>/` へ移します。以後は **Named Exports** で管理され、解析番号の一覧には含まれず、後から行う上書き解析でも置き換わりません。


---

## サポート

開発を応援していただけると嬉しいです。
https://paypal.me/rawslnc

## ライセンス

GNU General Public License v2 以降

プラグインは `vendor/` に2つの外部ライブラリを同梱しており、それぞれ元のライセンスに従います：laspy 2.7.0（BSD 2-Clause、`vendor/laspy/LICENSE.txt`）、defusedxml 0.7.1（Python Software Foundation License Version 2、`vendor/defusedxml/LICENSE`）。配布元と手を加えた点は `vendor/README.md` に記載しています。

## 作者・著作権

Hideharu Masai（Copyright © 2026）
