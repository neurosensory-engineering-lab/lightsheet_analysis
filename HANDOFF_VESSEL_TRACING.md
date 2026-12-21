# Vessel-tracing Flask project handoff

This note is for whoever continues debugging the Flask vessel-tracing workflow.
It separates confirmed observations from hypotheses; do not treat an unverified
registration or the existing Gate 2 image as correct.

## Project and repository state

- Repository: `neurosensory-engineering-lab/lightsheet_analysis`
- Workspace: `/workspaces/lightsheet_analysis`
- Latest pushed commit: `46ac71f` (`Build Flask vessel tracing workflow`)
- Branch: `main`; the working tree was clean immediately after the push.
- Flask app is running from the VS Code task `Run Flask app`, on port 5000:
  `http://127.0.0.1:5000`
- The commit includes the Flask workflow, pipeline, UI, documentation, tests,
  and Codespaces setup. Raw research data were intentionally not committed.
- Local source files include a roughly 39.5 MB JPX and an XML tracing. The
  decoded reference TIFF is roughly 785 MB. Their size difference is expected
  compression, not evidence that the JPX is incomplete.
- The current job directory is
  `jobs/c833587b8ac84f28b3b7bdc2930bc18e/`. It is local and ignored by Git.

## What the app does

- `app.py` provides the Flask UI and asynchronous job routes.
- `pipeline/xml_parser.py` parses Neurolucida XML into nodes, edges, and
  physical-coordinate metadata.
- `pipeline/jpx_loader.py` reads JPX metadata and decodes a JPX reference to
  TIFF.
- `pipeline/qc.py` implements the independent XML-on-raw-reference Gate 1 and
  atlas-on-raw-reference Gate 2 renderers.
- `pipeline/registration.py` prepares the Brainreg input, checks disk space,
  starts Brainreg in temporary scratch, and copies completed outputs into the
  job.
- `pipeline/quantify.py` and `pipeline/visualization.py` use registered atlas
  labels for regional summaries and viewing.
- The registration UI now has a raw slice-plane selector and explains that the
  orientation-code signs remain assumptions to verify in Gate 2.

## Important axis/orientation facts

The reference TIFF is stored as raw array axes Z/Y/X, with the current
reference shape and voxel sizes:

- Shape: `(1380, 711, 400)` in Z/Y/X.
- Voxel sizes: approximately `(5.0, 26.830849, 26.841751)` microns in Z/Y/X.
- The user described the source slices as transverse; the slice-plane
  direction mapping is still an informed assumption, not a fully confirmed
  anatomical orientation.

Brainreg's local help states that `--voxel-sizes` are supplied in the order of
the data orientation and that `--orientation` transposes the atlas to match the
sample. The app now explicitly reorders the raw array to Brainreg's
AP/SI/LR-oriented input order, then transposes
`registered_atlas_original_orientation.tiff` back to raw Z/Y/X.

The implemented plane mappings are:

| Selected plane | Brainreg input axis order (raw axes) | Indices |
|---|---|---|
| Transverse | Y/Z/X | `(1, 0, 2)` |
| Coronal | Z/Y/X | `(0, 1, 2)` |
| Sagittal | X/Y/Z | `(2, 1, 0)` |

The orientation code defaults to `asl`. The user does **not** know the
anatomical direction at index 0 for each raw axis, so `asl` is not verified.
Do not treat the slice-plane permutation as confirmation of these direction
signs. Gate 2 requires visual inspection; do not mark it passed automatically.

## Current job and QC

- Job ID: `c833587b8ac84f28b3b7bdc2930bc18e`.
- Gate 1 passed: all traced points were reported inside the reference volume
  and foreground; its extent ratios were approximately 0.95–0.97.
- XML header image name differs from the selected reference filename. The
  selected JPX/reference is believed to be a downsampled version of the same
  brain, but the user should verify same specimen and crop.
- The earlier Gate 2 image was visually identified by the user as profoundly
  wrong: the displayed raw data and atlas overlay appeared to use different
  plane/orientation conventions. It must not be used as evidence of alignment.
- The latest registration metadata says `failed`, with axis order indices
  `[1, 0, 2]`, slice plane `transverse`, and no newly persisted registration
  outputs. The old output files/QC image may still exist in the job directory,
  but they are not validated for the corrected mapping.

## What has been changed and verified

- Added explicit slice-plane axis ordering and memory-bounded TIFF
  reorientation/resampling in `pipeline/registration.py`.
- Added inverse axis transposition of Brainreg's original-orientation atlas
  back to raw Z/Y/X, and recorded a `lightsheet_axis_mapping` manifest in
  `brainreg.json`.
- Registration now records plane/order metadata. Reuse of an existing
  Brainreg folder requires a matching manifest; Gate 2 rejects outputs without
  a raw-axis mapping audit.
- Added focused tests for transverse preprocessing, output atlas
  reorientation, registration wiring, and Gate 2's missing-mapping guard.
- The complete test suite passed: 48 tests. Python compilation, JavaScript
  syntax, and `git diff --check` also passed.
- The pushed commit is `46ac71f`. Local JPX/XML/TIFF research data were
  excluded from Git.

## Brainreg failures: observed facts

At least two recent corrected runs followed the same pattern:

1. Run started at about `22:50:20`, then the app logged `SIGTERM` at about
   `22:55:37` (roughly 317 seconds later).
2. Run started at about `23:06:43`, then the app logged `SIGTERM` at about
   `23:12:18` (roughly 335 seconds later).

Both logs reached Brainreg's `Exporting images as tiff` phase after the
registration/transformation stages. The latest log then contains NIfTI
`qfac` warnings, an external `SIGTERM`, and a multiprocessing leaked-semaphore
warning at shutdown. The semaphore warning appears to be a consequence of
termination, not the cause.

At the time of the latest failure:

- `/workspaces` had about 13 GB free; `/tmp` had about 37 GB free.
- The cgroup reported no memory limit and no OOM/OOM-kill events.
- `dmesg` access was denied and `journalctl -k` had no available kernel logs.
- The app code calls `Popen.wait()`; repository search found no code calling
  `terminate()` or `kill()` on Brainreg.
- The failed run's scratch directory was deleted by the worker's `finally`
  cleanup, so its intermediate NIfTI files are no longer available for
  recovery.
- `/usr/bin/strace` is installed, but has not yet been used to identify the
  signal sender.

An earlier storage-full problem was real and was addressed with temporary
Brainreg scratch, a disk-space preflight, and copying outputs back after
completion. That does not explain the latest failures: the measured workspace
and scratch free space were adequate, and the latest run ended with
`SIGTERM`, not an export disk-full error.

## Hypotheses (unconfirmed)

1. **External timeout or process reaper.** Repeated termination after roughly
   5–5.5 minutes strongly suggests a wall-clock limit or host supervisor. No
   sender has been identified, so this is not proven.
2. **Resource or I/O pressure during TIFF export.** The termination occurs
   during export, and one observation showed the process in uninterruptible
   sleep with notable memory use. However, cgroup counters showed no OOM and
   there was substantial free disk. This may contribute but is not established.
3. **Brainreg's export implementation is the expensive stage.** Registration
   appears to finish its transformations before termination. The exporter may
   be slow or resource intensive, but the logs do not reveal why it receives
   SIGTERM.
4. **Orientation signs remain a separate scientific uncertainty.** They can
   explain a visually wrong atlas, but not the process termination.

## Recommended next steps

1. Do not run another uninstrumented Brainreg attempt or ask the user to test
   Gate 2 yet.
2. If continuing in this Codespace, make one diagnostic run with signal
   tracing (e.g. `strace`) so the delivered SIGTERM's `siginfo` may reveal the
   sender. Preserve the trace and the Brainreg scratch on failure.
3. Change failure cleanup before that run: retain the scratch directory and
   record its location when Brainreg exits unsuccessfully. This preserves
   intermediate NIfTIs for diagnosis or a possible export-only recovery. Plan
   explicit cleanup because these files can be large.
4. If the sender is a Codespaces/host runtime limit, do not keep retrying
   there. Move registration to a long-running machine or approved compute
   environment, then bring the completed outputs back.
5. After obtaining outputs from a successful run, verify the manifest and
   inspect a newly generated Gate 2 image with the user. Confirm anatomical
   direction signs before accepting alignment or running quantification.
