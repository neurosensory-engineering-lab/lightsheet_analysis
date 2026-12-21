# lightsheet_analysis

Register whole-mouse-brain light-sheet autofluorescence volumes to the Allen
Mouse Brain Atlas (CCFv3), then quantify Neurolucida 360 vascular morphology
per atlas region. The Flask app also retains the XML-to-OBJ mesh exporter.

## Setup and run

```sh
python -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python app.py
```

Open [http://127.0.0.1:5000](http://127.0.0.1:5000). In Codespaces, port
5000 is forwarded automatically. `brainreg` is installed headlessly (without
the optional napari GUI; the brainreg version range is capped before the
release that made napari/Qt dependencies mandatory. Registration and atlas
operations require the corresponding command-line tools and atlas data.

## Generate test data

```sh
python scripts/generate_mock_data.py
```

The script writes `data/mock_neurolucida.xml` with the Neurolucida 360 v4
default namespace, `<images><image>` header metadata, local node IDs,
polyline edges, and `<edgelists>` connectivity. It also writes a small
synthetic 3D `data/mock_reference.tiff`. Upload the XML, then use the mock TIFF
as the registration input with voxel sizes `10, 10, 10` microns (z, y, x). A
complete atlas registration still requires brainreg's Allen atlas download.

Jobs and intermediate Parquet/TIFF outputs are written to `jobs/` by default.
Set `LIGHTSHEET_JOB_DIR` to use another storage location.

## Workflow

1. In the tracing step, upload a Neurolucida 360 v4 XML tracing.
2. Choose the anatomical `.jpx`, `.tif`, or `.tiff` image from the same brain
   and scan used to make the tracing. The app suggests an image from this
   project when available. Large images should remain in the Codespace; use the
   advanced path option rather than uploading them. JPX calibration is read
   automatically when present. TIFF images and uncalibrated JPX images start
   with a clearly identified 5 µm-per-voxel estimate. JPX current-pixel
   spacing is preferred over source spacing when the metadata records both;
   the UI reports that scale difference. Registration shows a live
   status and log; after it completes, use the output-folder link to browse
   files.
3. The alignment check runs automatically and overlays traced vessel points
   on two independent gates:
   - **Gate 1 — XML vessels on raw JPX:** red tracing points are overlaid only
     on the raw downsampled JPX. It reports volume/foreground coverage and
     X/Y/Z extent ratios. Brainreg is blocked unless at least 95% of points are
     inside the reference volume and tissue foreground. Gate 1 runs as a
     background task; the page polls its current phase and reports worker
     errors instead of waiting on one long HTTP request.
   - **Gate 2 — Atlas on raw JPX:** after Brainreg, region boundaries are
     overlaid only on the raw JPX. The user visually confirms the outer contour,
     midline, olfactory bulb, corpus callosum, hippocampus, and cerebellum.
4. Brainreg can use the Allen CCFv3 atlas or an available modality-compatible
   LSFM atlas (`perens_lsfm_mouse_20um`,
   `perens_multimodal_lsfm_25um`, or `princeton_mouse_20um`). The registration
   audit records raw array order Z/Y/X, the selected slice-plane axis mapping,
   supplied voxel sizes, orientation, and structural-channel guidance. Brainreg
   input axes are reordered to AP/SI/LR according to the selected transverse,
   coronal, or sagittal slice plane; its original-orientation atlas is then
   transposed back to raw Z/Y/X before Gate 2. The mapping is recorded in
   `brainreg.json`, and Gate 2 rejects outputs without a matching mapping.
   Before Brainreg, the app stream-resamples axes that are at least 2x finer
   than the selected atlas resolution. This creates a registration-only TIFF
   without loading the full volume into memory; the
   raw reference remains unchanged for Gate 1, atlas QC, and physical-coordinate
   mapping. ANTs/SyN is not enabled until both gates pass and the atlas QC still
   shows unacceptable local errors. Brainreg's registration directory and large
   intermediates are placed on temporary storage (by default `/tmp`), then its
   completed outputs are copied into the job's `brainreg` folder. Before
   registration, the app checks free space on both volumes and reports the
   estimated requirement; set `LIGHTSHEET_BRAINREG_SCRATCH` to use another
   temporary volume. Keep enough space in the Codespace workspace for the
   completed atlas TIFF outputs.
5. Inspect the interactive registered-atlas surface and any in-bounds vessel
   centerlines. Rotate/zoom the view and select a region from the surface or
   searchable atlas table.
6. Quantify selected region acronyms (comma-separated); use `+` to combine
   regions, for example `PL + ILA + ACA + ORB`. Download region summaries and
   segment tables in CSV or JSON.

Vessel arc/chord lengths, diameters, and tortuosity are computed from the XML
coordinates in physical microns. Nonlinear registration is used only for atlas
label lookup. `registered_atlas_original_orientation.tiff` is stored on the
atlas grid (for `allen_mouse_25um`, 25 µm), not at the reference TIFF's native
voxel spacing. The viewer scales its axes using the physical extent of the
reference volume and the registered label-grid dimensions. Regional volume
uses the corresponding physical label-grid voxel size; vascular geometry
metrics remain computed in native XML microns.
Coordinate alignment is an explicit transform, not an automatic extents-fit:
the advanced QC controls select each sample X/Y/Z axis from the tracing X/Y/Z
columns, set voxel calibration and coordinate origins, and optionally mirror
each sample axis. Use this only when the tracing and reference coordinate
frames are known. The app reports raw tracing extents and transformed voxel
bounds but does not invent a scale to force overlap.
The XML image filename is shown alongside the selected registration reference.
If they differ, verify that both files describe the same brain and crop:
registrations of a different or cropped reference can leave all traced points
outside the registered atlas. The quantification error reports the XML image,
atlas extent, and transformed segment bounds to help diagnose this.
Brainreg's `volumes.csv` is calculated at atlas resolution and is separate from
this app's sample-space regional vascular summaries.
Vessel volume is estimated from the Neurolucida centerline and diameter samples
as a sum of cylindrical frusta. Disconnected vessel components are counted
within each selected region using shared junction-node IDs. The XML schema does
not distinguish capillaries from other traced vessels, so these metrics are
capillary-specific only when the source tracing contains capillaries alone.

## Neurolucida XML to colored OBJ

The retained mesh exporter builds tube geometry from edge centerlines and
diameters, preserving vessel colors in an accompanying OBJ material file.
Upload a `.xml` in the mesh-export section, select tube smoothness, and convert.
The ZIP contains both the `.obj` and `.mtl`.

The app accepts uploads up to 2 GB. For a network deployment, use an
appropriately secured web server; the built-in Flask server is intended for
local or Codespaces use.

### Run tests

```sh
python -m unittest discover -s tests
```
