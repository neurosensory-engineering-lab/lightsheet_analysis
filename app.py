import io
import json
import logging
import math
import os
import re
import signal
import shutil
import threading
import uuid
import zipfile
from pathlib import Path

from flask import Flask, jsonify, render_template, request, send_file
from werkzeug.utils import secure_filename

from mesh_converter import export_obj, read_vessels
ROOT = Path(__file__).resolve().parent
JOB_ROOT = Path(os.environ.get("LIGHTSHEET_JOB_DIR", ROOT / "jobs"))
JOB_ROOT.mkdir(parents=True, exist_ok=True)
app = Flask(__name__)
app.logger.setLevel(logging.INFO)
app.config["MAX_CONTENT_LENGTH"] = 2 * 1024 * 1024 * 1024
_registration_processes = {}
_registration_workers = {}
_process_lock = threading.Lock()
_xml_qc_processes = {}
_xml_qc_lock = threading.Lock()

REGISTRATION_OUTPUT_DESCRIPTIONS = {
    "boundaries.tiff": (
        "A 3D mask of atlas-region borders, generated from the registered atlas. "
        "Used as the red boundary overlay in coordinate QC."
    ),
    "brainreg.json": (
        "Registration settings and inputs, including atlas, orientation, voxel sizes, "
        "and registration backend."
    ),
    "deformation_field_0.tiff": (
        "Component 0 of the nonlinear deformation field. Advanced registration data; "
        "not a vessel measurement."
    ),
    "deformation_field_1.tiff": (
        "Component 1 of the nonlinear deformation field. Advanced registration data; "
        "not a vessel measurement."
    ),
    "deformation_field_2.tiff": (
        "Component 2 of the nonlinear deformation field. Advanced registration data; "
        "not a vessel measurement."
    ),
    "downsampled.tiff": (
        "The reference image converted to 16-bit and resampled/reoriented for atlas "
        "registration."
    ),
    "downsampled_standard.tiff": (
        "The reference image transformed into atlas standard space by registration."
    ),
    "registered_atlas.tiff": (
        "Atlas annotation volume mapped to the sample by registration, in Brainreg's "
        "registration orientation. Voxel values are atlas structure IDs."
    ),
    "registered_atlas_original_orientation.tiff": (
        "The registered atlas annotation remapped to the sample's original orientation. "
        "This app uses it for region lookup and sample-space region volumes."
    ),
    "registered_hemispheres.tiff": (
        "Registered left/right hemisphere labels used by Brainreg when calculating "
        "its atlas-resolution regional volumes."
    ),
    "volumes.csv": (
        "Brainreg's left, right, and total atlas-region volumes in mm³, calculated at "
        "the atlas resolution. This is separate from this app's sample-space summaries."
    ),
}


def _job_dir(job_id):
    if not re.fullmatch(r"[a-f0-9]{32}", job_id):
        raise ValueError("Invalid job identifier.")
    path = JOB_ROOT / job_id
    if not path.is_dir():
        raise FileNotFoundError("The requested job does not exist.")
    return path


def _save_upload(upload, directory, allowed):
    suffix = Path(upload.filename or "").suffix.lower()
    if suffix not in allowed:
        raise ValueError(f"Expected a file with one of these extensions: {', '.join(sorted(allowed))}.")
    filename = secure_filename(upload.filename) or f"upload{suffix}"
    destination = directory / filename
    upload.save(destination)
    return destination


def _resolve_volume(job_dir, path_field, upload_field, allowed):
    upload = request.files.get(upload_field)
    if upload and upload.filename:
        return _save_upload(upload, job_dir, allowed)
    raw_path = request.form.get(path_field, "").strip()
    if raw_path:
        path = Path(raw_path).expanduser().resolve()
        if not path.is_file() or path.suffix.lower() not in allowed:
            raise ValueError(f"Could not find a supported volume file at {raw_path}.")
        return path
    raise ValueError("Choose a volume file or enter its workspace path.")


def _volume_shape_zyx(path):
    import tifffile

    with tifffile.TiffFile(path) as volume:
        shape = tuple(volume.series[0].shape)
    if len(shape) != 3:
        raise ValueError(f"Reference volume must be 3D, found shape {shape}.")
    return shape


def _save_registration_metadata(directory, **updates):
    metadata_path = Path(directory) / "job.json"
    metadata = json.loads(metadata_path.read_text())
    metadata.update(updates)
    temporary_path = metadata_path.with_name("job.json.tmp")
    temporary_path.write_text(json.dumps(metadata, indent=2))
    os.replace(temporary_path, metadata_path)
    return metadata


def _append_registration_log(log_path, message):
    with Path(log_path).open("a", encoding="utf-8") as log:
        log.write(f"{message.rstrip()}\n")


def _registration_reference_tiff(reference, directory, metadata):
    if reference.suffix.lower() != ".jpx":
        return reference
    cached_path = Path(metadata.get("reference_path", ""))
    if (
        metadata.get("reference_source_path") == str(reference.resolve())
        and cached_path.is_file()
        and cached_path.suffix.lower() in {".tif", ".tiff"}
    ):
        return cached_path
    from pipeline.jpx_loader import convert_jpx_to_tiff

    return convert_jpx_to_tiff(reference, directory / "reference_volume.tiff")


def _run_registration_worker(
    job_id,
    directory,
    reference,
    reference_source_name,
    voxel_sizes,
    axis_order,
    orientation,
    atlas,
    registration_dir,
):
    log_path = directory / "registration.log"
    phase = "preparing reference volume"
    scratch_dir = None
    process = None
    try:
        metadata = json.loads((directory / "job.json").read_text())
        if reference.suffix.lower() == ".jpx":
            phase = "decoding JPX reference"
            _save_registration_metadata(
                directory, registration_phase=phase
            )
            _append_registration_log(log_path, f"Preparing: {phase}.")
        input_volume = _registration_reference_tiff(reference, directory, metadata)

        if registration_dir is not None:
            _save_registration_metadata(
                directory,
                reference_path=str(input_volume),
                reference_source_path=str(reference.resolve()),
                reference_source_name=reference_source_name,
                registration_dir=str(registration_dir),
                registration_status="complete",
                registration_phase="Registration output selected.",
                registration_error=None,
            )
            _append_registration_log(
                log_path, "Using the selected completed Brainreg output directory."
            )
            return

        from pipeline.registration import (
            atlas_resolution_zyx,
            check_registration_disk_space,
            create_brainreg_scratch,
            prepare_registration_input,
            persist_brainreg_outputs,
            start_brainreg,
        )

        phase = "reading atlas resolution"
        _save_registration_metadata(directory, registration_phase=phase)
        target_resolution = atlas_resolution_zyx(atlas, orientation)

        phase = "preparing memory-bounded registration volume"
        _save_registration_metadata(directory, registration_phase=phase)
        _append_registration_log(log_path, f"Preparing: {phase}.")
        registration_input, registration_voxel_sizes, preprocessing_audit = (
            prepare_registration_input(
                input_volume,
                directory / "brainreg_input.tiff",
                voxel_sizes,
                target_resolution,
                axis_order=axis_order,
            )
        )
        registration_audit = metadata.get("registration_audit", {})
        registration_audit.update(preprocessing_audit)
        _append_registration_log(
            log_path,
            "Registration-only input: "
            f"shape {preprocessing_audit['raw_shape_zyx']} -> "
            f"Brainreg axes {preprocessing_audit['registration_axis_order']} "
            f"shape {preprocessing_audit['registration_shape_zyx']}; "
            f"block factors in Brainreg axis order="
            f"{preprocessing_audit['downsample_factors_zyx']}; "
            f"Brainreg voxel sizes (µm)="
            f"{preprocessing_audit['registration_voxel_sizes_zyx_um']}.",
        )
        _save_registration_metadata(
            directory,
            reference_path=str(input_volume),
            reference_source_path=str(reference.resolve()),
            reference_source_name=reference_source_name,
            registration_input_path=str(registration_input),
            registration_voxel_sizes=list(registration_voxel_sizes),
            registration_audit=registration_audit,
            registration_axis_order_indices=list(axis_order),
            registration_slice_plane=metadata.get("registration_slice_plane"),
            registration_phase="Starting Brainreg.",
        )

        registration_shape = preprocessing_audit["registration_shape_zyx"]
        estimated_shape = [
            max(1, int(math.floor(size * voxel / target + 0.5)))
            for size, voxel, target in zip(
                registration_shape,
                registration_voxel_sizes,
                target_resolution,
            )
        ]
        estimated_voxels = math.prod(estimated_shape)
        registration_output_dir = directory / "brainreg"
        registration_output_dir.mkdir(parents=True, exist_ok=True)
        scratch_dir = create_brainreg_scratch(job_id)
        check_registration_disk_space(
            registration_output_dir, scratch_dir, estimated_voxels
        )
        _save_registration_metadata(
            directory,
            registration_work_dir=str(scratch_dir),
            registration_estimated_output_shape_zyx=estimated_shape,
            registration_phase="Starting Brainreg in temporary scratch storage.",
        )

        phase = "starting Brainreg"
        process = start_brainreg(
            registration_input,
            scratch_dir,
            registration_voxel_sizes,
            orientation,
            atlas,
            log_path,
        )
        _save_registration_metadata(
            directory,
            registration_status="running",
            registration_phase="Running Brainreg.",
            registration_pid=process.pid,
            registration_error=None,
        )
        with _process_lock:
            _registration_processes[job_id] = process
        app.logger.info(
            "Brainreg started for job %s (pid %s) using scratch %s",
            job_id,
            process.pid,
            scratch_dir,
        )
        return_code = process.wait()
        if return_code != 0:
            if return_code < 0:
                signal_number = -return_code
                try:
                    signal_name = signal.Signals(signal_number).name
                except ValueError:
                    signal_name = f"signal {signal_number}"
                error = (
                    f"Brainreg was terminated by {signal_name} ({signal_number}) "
                    "before registration completed. Check the host's resource and "
                    "process logs for the sender."
                )
            else:
                error = f"Brainreg exited with status {return_code}."
            raise RuntimeError(error)

        phase = "persisting Brainreg outputs"
        _save_registration_metadata(
            directory,
            registration_status="finalizing",
            registration_return_code=return_code,
            registration_phase="Copying completed outputs from temporary storage.",
        )
        output_files = persist_brainreg_outputs(
            scratch_dir,
            registration_output_dir,
            axis_order=axis_order,
            orientation=orientation,
        )
        _save_registration_metadata(
            directory,
            registration_status="complete",
            registration_return_code=return_code,
            registration_phase="Registration complete.",
            registration_error=None,
            registration_outputs=output_files,
            registration_audit={
                **registration_audit,
                "output_array_axes_zyx": ["Z", "Y", "X"],
            },
        )
        try:
            _append_registration_log(
                log_path,
                "Brainreg completed successfully; outputs persisted to "
                f"{registration_output_dir}.",
            )
        except OSError:
            app.logger.exception("Could not append completion log for job %s", job_id)
    except Exception as exc:
        app.logger.exception("Registration failed for job %s during %s", job_id, phase)
        try:
            _append_registration_log(log_path, f"ERROR during {phase}: {exc}")
        except OSError:
            app.logger.exception("Could not append registration error for job %s", job_id)
        try:
            _save_registration_metadata(
                directory,
                registration_status="failed",
                registration_return_code=process.returncode if process else None,
                registration_phase=phase,
                registration_error=str(exc) or type(exc).__name__,
            )
        except (OSError, ValueError):
            app.logger.exception("Could not save registration failure for job %s", job_id)
        if scratch_dir is not None and scratch_dir.is_dir():
            try:
                from pipeline.registration import preserve_brainreg_diagnostics

                preserve_brainreg_diagnostics(scratch_dir, directory / "brainreg")
            except OSError:
                app.logger.exception(
                    "Could not preserve Brainreg diagnostics for job %s", job_id
                )
    finally:
        if scratch_dir is not None:
            try:
                shutil.rmtree(scratch_dir)
            except FileNotFoundError:
                pass
            except OSError:
                app.logger.exception(
                    "Could not remove Brainreg scratch directory %s", scratch_dir
                )
        with _process_lock:
            _registration_processes.pop(job_id, None)


def _reference_warning(xml_filename, reference_filename):
    xml_name = Path(xml_filename or "").name
    reference_name = Path(reference_filename or "").name
    if xml_name and reference_name and xml_name.casefold() != reference_name.casefold():
        return (
            f"The tracing XML names {xml_name}, but registration uses {reference_name}. "
            "Confirm both files refer to the same brain and crop. A different filename "
            "can be normal when the registration reference is a downsampled copy."
        )
    return None


def _float_form(name, default):
    try:
        raw_value = request.form.get(name)
        value = float(default if raw_value in (None, "") else raw_value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a number.") from exc
    if not math.isfinite(value) or not (value > 0):
        raise ValueError(f"{name} must be greater than zero.")
    return value


def _json_settings():
    settings = request.get_json(force=True)
    if not isinstance(settings, dict):
        raise ValueError("Request settings must be a JSON object.")
    return settings


def _registration_output_dir(job_id):
    directory = _job_dir(job_id)
    metadata = json.loads((directory / "job.json").read_text())
    raw_path = metadata.get("registration_dir")
    if not raw_path:
        raise FileNotFoundError("Registration output is not available for this job yet.")
    output_dir = Path(raw_path).expanduser().resolve()
    if not output_dir.is_dir():
        raise FileNotFoundError(f"Registration output directory not found: {output_dir}")
    return output_dir


@app.get("/")
def index():
    default_reference = ROOT / "brain2_smaller_3D_reference_volume.jpx"
    return render_template(
        "index.html",
        default_reference_path=str(default_reference) if default_reference.is_file() else "",
    )


@app.post("/convert")
def convert():
    uploaded_file = request.files.get("xml_file")
    if uploaded_file is None or not uploaded_file.filename:
        return render_template("index.html", error="Choose a Neurolucida XML file to convert."), 400
    if Path(uploaded_file.filename).suffix.lower() != ".xml":
        return render_template("index.html", error="The uploaded file must have an .xml extension."), 400

    try:
        radial_segments = int(request.form.get("radial_segments", "8"))
        vessels = read_vessels(uploaded_file.stream)
        obj_text, mtl_text = export_obj(vessels, radial_segments=radial_segments)
    except (ValueError, UnicodeDecodeError) as exc:
        return render_template("index.html", error=str(exc)), 400

    base_name = Path(secure_filename(uploaded_file.filename)).stem or "neurolucida_vessels"
    base_name = re.sub(r"[^A-Za-z0-9_-]+", "_", base_name).strip("_") or "neurolucida_vessels"
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as output:
        output.writestr(f"{base_name}.obj", obj_text)
        output.writestr("vessels.mtl", mtl_text)
    archive.seek(0)
    return send_file(
        archive,
        mimetype="application/zip",
        as_attachment=True,
        download_name=f"{base_name}_mesh.zip",
    )


@app.post("/jobs")
def create_job():
    job_id = uuid.uuid4().hex
    directory = JOB_ROOT / job_id
    directory.mkdir(parents=True)
    created = False
    try:
        upload = request.files.get("tracing_file")
        if upload is None or not upload.filename:
            raise ValueError("Choose a Neurolucida 360 XML tracing file.")
        xml_path = _save_upload(upload, directory, {".xml"})
        from pipeline.xml_parser import parse_neurolucida

        parsed = parse_neurolucida(xml_path, directory)
        metadata = {
            "id": job_id,
            "xml_path": str(xml_path),
            "header": parsed["header"],
            "segment_count": len(parsed["segments"]),
            "node_count": len(parsed["nodes"]),
            "point_count": len(parsed["points"]),
            "registration_status": "not_started",
        }
        (directory / "job.json").write_text(json.dumps(metadata, indent=2))
        created = True
        return jsonify(metadata), 201
    except (ValueError, OSError) as exc:
        return jsonify(error=str(exc)), 400
    except ImportError as exc:
        return jsonify(error=str(exc)), 500
    finally:
        if not created:
            shutil.rmtree(directory, ignore_errors=True)


@app.post("/jpx-metadata")
def jpx_metadata():
    try:
        upload = request.files.get("reference_file")
        if upload is not None and upload.filename:
            if Path(upload.filename).suffix.lower() != ".jpx":
                raise ValueError("Choose a .jpx file to inspect its voxel spacing.")
            source = upload.stream
        else:
            raw_path = request.form.get("reference_path", "").strip()
            if not raw_path:
                raise ValueError("Choose a JPX upload or enter its workspace path.")
            source = Path(raw_path).expanduser().resolve()
            if source.suffix.lower() != ".jpx" or not source.is_file():
                raise ValueError(f"Could not find a JPX file at {raw_path}.")
        from pipeline.jpx_loader import read_jpx_metadata

        return jsonify(read_jpx_metadata(source))
    except (ValueError, OSError, RuntimeError) as exc:
        return jsonify(error=str(exc)), 400


@app.post("/jobs/<job_id>/register")
def register_job(job_id):
    try:
        directory = _job_dir(job_id)
        metadata = json.loads((directory / "job.json").read_text())
        with _process_lock:
            process = _registration_processes.get(job_id)
            worker = _registration_workers.get(job_id)
            active = (
                worker is not None and worker.is_alive()
            ) or (
                process is not None and process.poll() is None
            )
        if active:
            return jsonify(
                job_id=job_id,
                status=metadata.get("registration_status", "running"),
                message="Registration is already in progress.",
            ), 202

        existing_dir = request.form.get("registration_dir", "").strip()
        registration_dir = Path(existing_dir).expanduser().resolve() if existing_dir else None
        if registration_dir is not None and not registration_dir.is_dir():
            raise ValueError(
                f"Existing brainreg output directory was not found on the Codespace server: "
                f"{registration_dir}."
            )
        xml_gate = metadata.get("xml_on_jpx_qc", {})
        if not xml_gate.get("passes"):
            raise ValueError(
                "Registration is blocked until the XML vessels pass the separate "
                "raw JPX alignment QC."
            )
        reference = _resolve_volume(
            directory, "reference_path", "reference_file", {".jpx", ".tif", ".tiff"}
        )
        reference_source_name = reference.name
        reference_warning = _reference_warning(
            metadata.get("header", {}).get("filename"), reference_source_name
        )
        jpx_metadata = None
        if reference.suffix.lower() == ".jpx":
            from pipeline.jpx_loader import read_jpx_metadata

            jpx_metadata = read_jpx_metadata(reference)
        voxel_defaults = jpx_metadata.get("voxel_sizes_zyx") if jpx_metadata else None
        voxel_defaults = voxel_defaults or metadata.get("voxel_sizes") or [5.0, 5.0, 5.0]
        voxel_sizes = [
            _float_form("voxel_z", voxel_defaults[0]),
            _float_form("voxel_y", voxel_defaults[1]),
            _float_form("voxel_x", voxel_defaults[2]),
        ]
        orientation = request.form.get("orientation", "asl").lower()
        if not re.fullmatch(r"[ap][si][lr]", orientation):
            raise ValueError("Orientation must be a three-letter BrainGlobe code such as asl.")
        from pipeline.registration import brainreg_axis_order

        slice_plane = request.form.get("slice_plane", "transverse").lower()
        axis_order = brainreg_axis_order(slice_plane)
        atlas = request.form.get("atlas", "allen_mouse_25um").strip() or "allen_mouse_25um"
        registration_audit = {
            "array_axes_zyx": ["Z", "Y", "X"],
            "output_array_axes_zyx": ["Z", "Y", "X"],
            "brainreg_input_axis_order": [
                ["Z", "Y", "X"][index] for index in axis_order
            ],
            "brainreg_orientation_code": orientation,
            "slice_plane": slice_plane,
            "voxel_sizes_zyx_um": voxel_sizes,
            "orientation": orientation,
            "channel_requirements": (
                "Use an anatomical autofluorescence/parenchymal structural channel; "
                "a vascular-only high-contrast channel is not suitable for brain "
                "template registration."
            ),
        }
        if registration_dir is not None:
            if not (registration_dir / "registered_atlas_original_orientation.tiff").is_file():
                raise ValueError(
                    f"The existing brainreg output directory must contain "
                    f"registered_atlas_original_orientation.tiff: {registration_dir}."
                )
            config_path = registration_dir / "brainreg.json"
            if not config_path.is_file():
                raise ValueError(
                    "The existing registration has no axis-mapping manifest. "
                    "Rerun registration with this app before using it for Gate 2."
                )
            try:
                saved_config = json.loads(config_path.read_text())
            except json.JSONDecodeError as exc:
                raise ValueError("The existing brainreg.json is invalid.") from exc
            mapping = saved_config.get("lightsheet_axis_mapping", {})
            expected_axes = [
                ["Z", "Y", "X"][index] for index in axis_order
            ]
            if (
                mapping.get("reference_array_axes") != ["Z", "Y", "X"]
                or mapping.get("brainreg_input_axes") != expected_axes
                or mapping.get("brainreg_orientation") != orientation
                or mapping.get("registered_atlas_original_orientation_axes")
                != ["Z", "Y", "X"]
            ):
                raise ValueError(
                    "The existing registration's input axis mapping does not match "
                    "this image's settings. Rerun Brainreg with the selected slice plane "
                    "and orientation before using Gate 2."
                )
            registration_audit["output_array_axes_zyx"] = mapping[
                "registered_atlas_original_orientation_axes"
            ]
        registration_audit["raw_shape_zyx"] = (
            list(_volume_shape_zyx(reference))
            if reference.suffix.lower() in {".tif", ".tiff"}
            else None
        )
        log_path = directory / "registration.log"
        log_path.write_text("")
        metadata.update(
            registration_dir=str(registration_dir or directory / "brainreg"),
            registration_status="preparing",
            registration_phase="Preparing reference volume.",
            registration_return_code=None,
            registration_error=None,
            registration_pid=None,
            registration_input_path=None,
            registration_voxel_sizes=None,
            reference_source_name=reference_source_name,
            voxel_sizes=voxel_sizes,
            orientation=orientation,
            atlas=atlas,
            registration_audit=registration_audit,
            registration_slice_plane=slice_plane,
            registration_axis_order_indices=list(axis_order),
            atlas_on_jpx_qc=None,
            registration_recovered_exports=False,
            registration_outputs=[],
        )
        metadata_path = directory / "job.json"
        temporary_path = metadata_path.with_name("job.json.tmp")
        temporary_path.write_text(json.dumps(metadata, indent=2))
        os.replace(temporary_path, metadata_path)
        worker = threading.Thread(
            target=_run_registration_worker,
            args=(
                job_id,
                directory,
                reference,
                reference_source_name,
                voxel_sizes,
                axis_order,
                orientation,
                atlas,
                registration_dir,
            ),
            daemon=True,
        )
        with _process_lock:
            _registration_workers[job_id] = worker
        worker.start()
        return jsonify(
            {
                "job_id": job_id,
                "status": "preparing",
                "reference_warning": reference_warning,
            }
        ), 202
    except MemoryError:
        return jsonify(error="Not enough memory to inspect the registration reference."), 413
    except (ValueError, OSError, RuntimeError) as exc:
        return jsonify(error=str(exc)), 400


@app.get("/jobs/<job_id>/status")
def job_status(job_id):
    try:
        directory = _job_dir(job_id)
        metadata = json.loads((directory / "job.json").read_text())
        with _process_lock:
            process = _registration_processes.get(job_id)
            worker = _registration_workers.get(job_id)
            worker_active = worker is not None and worker.is_alive()
            if worker is not None and not worker_active:
                _registration_workers.pop(job_id, None)
        if process is not None and not worker_active:
            return_code = process.poll()
            if return_code is None:
                status = "running"
            else:
                output = Path(metadata.get("registration_dir", "")) / (
                    "registered_atlas_original_orientation.tiff"
                )
                if return_code == 0 and output.is_file():
                    status = "complete"
                    error = None
                elif return_code == 0:
                    status = "failed"
                    error = (
                        "Brainreg exited successfully but did not produce "
                        "registered_atlas_original_orientation.tiff."
                    )
                else:
                    status = "failed"
                    if return_code < 0:
                        signal_number = -return_code
                        try:
                            signal_name = signal.Signals(signal_number).name
                        except ValueError:
                            signal_name = f"signal {signal_number}"
                        error = (
                            f"Brainreg was terminated by {signal_name} "
                            f"({signal_number}) before registration completed. "
                            "This is an external termination, not a Brainreg error report; "
                            "check the host's resource and process logs for the sender."
                        )
                    else:
                        error = f"Brainreg exited with status {return_code}."
                with _process_lock:
                    _registration_processes.pop(job_id, None)
                metadata = _save_registration_metadata(
                    directory,
                    registration_status=status,
                    registration_return_code=return_code,
                    registration_phase="Registration complete." if status == "complete" else "Registration failed.",
                    registration_error=error,
                )
        else:
            status = metadata.get("registration_status", "not_started")
        metadata["reference_warning"] = _reference_warning(
            metadata.get("header", {}).get("filename"),
            metadata.get("reference_source_name"),
        )
        log = directory / "registration.log"
        log_text = log.read_text(errors="replace")[-12000:] if log.exists() else ""
        return jsonify({**metadata, "status": status, "log": log_text})
    except (ValueError, OSError) as exc:
        return jsonify(error=str(exc)), 404


@app.get("/jobs/<job_id>/outputs")
def registration_outputs(job_id):
    try:
        output_dir = _registration_output_dir(job_id)
        files = []
        directories = []
        for path in sorted(output_dir.iterdir(), key=lambda item: item.name.lower()):
            if path.is_file() and path.resolve().parent == output_dir:
                description = REGISTRATION_OUTPUT_DESCRIPTIONS.get(path.name)
                if path.name.startswith("brainreg_") and path.name.endswith(".log"):
                    description = "Detailed log from this Brainreg registration run."
                files.append(
                    {
                        "name": path.name,
                        "description": description or "Additional Brainreg output file.",
                        "size_mb": round(path.stat().st_size / (1024 * 1024), 1),
                    }
                )
            elif path.is_dir():
                directories.append(
                    {
                        "name": path.name,
                        "description": (
                            "Backend-specific intermediate registration files; "
                            "usually not needed for analysis."
                        ),
                    }
                )
        return render_template(
            "registration_outputs.html",
            job_id=job_id,
            output_dir=str(output_dir),
            files=files,
            directories=directories,
        )
    except (ValueError, OSError, FileNotFoundError) as exc:
        return render_template("index.html", error=str(exc)), 404


@app.get("/jobs/<job_id>/outputs/<path:filename>")
def download_registration_output(job_id, filename):
    try:
        output_dir = _registration_output_dir(job_id)
        if Path(filename).name != filename:
            return jsonify(error="Only files directly inside the registration folder can be downloaded."), 404
        path = output_dir / filename
        if not path.is_file() or path.resolve().parent != output_dir:
            return jsonify(error="Registration output file not found."), 404
        return send_file(path, as_attachment=True, download_name=path.name)
    except (ValueError, OSError, FileNotFoundError) as exc:
        return jsonify(error=str(exc)), 404


@app.post("/jobs/<job_id>/scene")
def job_scene(job_id):
    try:
        directory = _job_dir(job_id)
        metadata = json.loads((directory / "job.json").read_text())
        registration_dir = Path(metadata.get("registration_dir", ""))
        if not registration_dir.is_dir():
            raise ValueError("Run brainreg or select an existing registration output directory first.")
        atlas_path = registration_dir / "registered_atlas_original_orientation.tiff"
        if not atlas_path.is_file():
            if metadata.get("registration_status") == "running":
                raise ValueError(
                    "Brainreg is still running. The 3D atlas becomes available after registration "
                    f"finishes. Follow the live status and log above; expected output: {atlas_path}."
                )
            raise ValueError(
                "The registration output is incomplete: "
                f"registered_atlas_original_orientation.tiff was not found in {registration_dir}. "
                "Check the registration status and log."
            )
        settings = _json_settings()
        from pipeline.visualization import build_scene

        return jsonify(
            build_scene(
                registration_dir,
                directory,
                metadata["header"],
                metadata.get("voxel_sizes"),
                metadata.get("atlas", "allen_mouse_25um"),
                settings,
                _volume_shape_zyx(metadata["reference_path"]),
            )
        )
    except MemoryError:
        return jsonify(error="Not enough memory to build the 3D atlas scene."), 413
    except (ValueError, OSError, RuntimeError, ImportError) as exc:
        return jsonify(error=str(exc)), 400


@app.post("/jobs/<job_id>/qc")
def qc_job(job_id):
    try:
        directory = _job_dir(job_id)
        metadata = json.loads((directory / "job.json").read_text())
        settings = _json_settings()
        registration_dir = Path(metadata.get("registration_dir", ""))
        if not registration_dir.is_dir():
            raise ValueError("Run brainreg or select an existing registration output directory first.")
        reference_path = Path(metadata.get("reference_path", ""))
        if not reference_path.is_file():
            raise ValueError("The reference TIFF is unavailable for QC.")
        from pipeline.qc import render_qc

        return jsonify(
            render_qc(
                reference_path,
                registration_dir,
                directory / "vessel_points.parquet",
                metadata["header"],
                metadata.get("voxel_sizes"),
                settings,
            )
        )
    except (ValueError, OSError, RuntimeError, ImportError) as exc:
        return jsonify(error=str(exc)), 400


@app.post("/jobs/<job_id>/qc/xml-on-jpx")
def xml_on_jpx_qc(job_id):
    try:
        directory = _job_dir(job_id)
        metadata = json.loads((directory / "job.json").read_text())
        if request.is_json:
            settings = _json_settings()
        else:
            try:
                settings = json.loads(request.form.get("settings", "{}"))
            except json.JSONDecodeError as exc:
                raise ValueError("QC settings must be valid JSON.") from exc
            if not isinstance(settings, dict):
                raise ValueError("QC settings must be a JSON object.")

        reference = _resolve_volume(
            directory,
            "reference_path",
            "reference_file",
            {".jpx", ".tif", ".tiff"},
        )
        reference_source_name = reference.name
        if reference.suffix.lower() != ".jpx":
            voxel_sizes = [
                _float_form("voxel_z", (metadata.get("voxel_sizes") or [5.0] * 3)[0]),
                _float_form("voxel_y", (metadata.get("voxel_sizes") or [5.0] * 3)[1]),
                _float_form("voxel_x", (metadata.get("voxel_sizes") or [5.0] * 3)[2]),
            ]
        else:
            voxel_sizes = None

        with _xml_qc_lock:
            current = _xml_qc_processes.get(job_id)
            if current is not None and current.is_alive():
                return jsonify(status="running", message="Gate 1 QC is already running."), 202
            _save_registration_metadata(
                directory,
                reference_path=str(reference),
                reference_source_name=reference_source_name,
                xml_on_jpx_qc_status={
                    "status": "running",
                    "message": "Preparing the raw reference image…",
                },
            )
            worker = threading.Thread(
                target=_run_xml_on_jpx_qc,
                args=(job_id, directory, reference, reference_source_name, settings, voxel_sizes),
                daemon=True,
            )
            _xml_qc_processes[job_id] = worker
            worker.start()
        return jsonify(status="running", message="Preparing the raw reference image."), 202
    except (ValueError, OSError, RuntimeError, ImportError) as exc:
        return jsonify(error=str(exc)), 400


def _save_xml_qc_status(directory, status, message, error=None, result=None):
    state = {"status": status, "message": message}
    if error is not None:
        state["error"] = error
    updates = {"xml_on_jpx_qc_status": state}
    if result is not None:
        updates.update(
            reference_path=result["reference_path"],
            reference_source_path=result["reference_source_path"],
            reference_source_name=result["reference_source_name"],
            voxel_sizes=result["voxel_sizes"],
            xml_on_jpx_qc=result["qc"],
        )
    _save_registration_metadata(directory, **updates)


def _run_xml_on_jpx_qc(job_id, directory, reference, reference_source_name, settings, voxel_sizes):
    phase = "starting"
    try:
        app.logger.info("Gate 1 QC started for job %s using %s", job_id, reference)
        reference_path = reference
        if reference.suffix.lower() == ".jpx":
            from pipeline.jpx_loader import convert_jpx_to_tiff, read_jpx_metadata

            phase = "reading JPX metadata"
            app.logger.info("Gate 1 QC job %s: %s", job_id, phase)
            _save_xml_qc_status(directory, "running", phase)
            jpx_metadata = read_jpx_metadata(reference)
            phase = "decoding JPX to TIFF"
            app.logger.info("Gate 1 QC job %s: %s", job_id, phase)
            _save_xml_qc_status(directory, "running", phase)
            reference_path = convert_jpx_to_tiff(
                reference, directory / "reference_volume.tiff"
            )
            voxel_sizes = jpx_metadata.get("voxel_sizes_zyx")
        voxel_sizes = voxel_sizes or [5.0, 5.0, 5.0]

        from pipeline.qc import render_xml_on_jpx

        phase = "rendering XML-on-JPX overlays"
        app.logger.info("Gate 1 QC job %s: %s", job_id, phase)
        _save_xml_qc_status(directory, "running", phase)
        output_path = directory / "brainreg" / "qc_xml_on_jpx.png"
        result = render_xml_on_jpx(
            reference_path,
            directory / "vessel_points.parquet",
            json.loads((directory / "job.json").read_text())["header"],
            voxel_sizes,
            settings,
            output_path,
        )
        qc = {
            "passes": result["passes_xml_gate"],
            "points_in_volume_fraction": result["points_in_volume_fraction"],
            "points_in_foreground_fraction": result["points_in_foreground_fraction"],
            "bbox_extent_ratio_xyz": result["bbox_extent_ratio_xyz"],
            "calibration_audit": result.get("calibration_audit"),
            "export_path": str(output_path),
        }
        _save_xml_qc_status(
            directory,
            "complete",
            "Gate 1 QC completed.",
            result={
                "reference_path": str(reference_path),
                "reference_source_path": str(reference.resolve()),
                "reference_source_name": reference_source_name,
                "voxel_sizes": voxel_sizes,
                "qc": qc,
            },
        )
        app.logger.info("Gate 1 QC completed for job %s", job_id)
    except Exception as exc:
        app.logger.exception("Gate 1 QC failed for job %s during %s", job_id, phase)
        try:
            _save_xml_qc_status(
                directory,
                "failed",
                "Gate 1 QC failed.",
                error=str(exc) or type(exc).__name__,
            )
        except (OSError, ValueError):
            app.logger.exception("Could not save Gate 1 failure status for job %s", job_id)
    finally:
        with _xml_qc_lock:
            _xml_qc_processes.pop(job_id, None)


@app.get("/jobs/<job_id>/qc/xml-on-jpx")
def xml_on_jpx_qc_status(job_id):
    try:
        directory = _job_dir(job_id)
        metadata = json.loads((directory / "job.json").read_text())
        state = metadata.get("xml_on_jpx_qc_status")
        if state and state.get("status") == "running":
            with _xml_qc_lock:
                worker = _xml_qc_processes.get(job_id)
                if worker is None or not worker.is_alive():
                    metadata = json.loads((directory / "job.json").read_text())
                    state = metadata.get("xml_on_jpx_qc_status")
                    if state and state.get("status") == "running":
                        state = {
                            "status": "failed",
                            "message": "Gate 1 QC stopped before it completed.",
                            "error": (
                                "The Gate 1 worker stopped before saving its result. "
                                "Check the Flask task log, then retry Gate 1."
                            ),
                        }
                        metadata["xml_on_jpx_qc_status"] = state
                        (directory / "job.json").write_text(json.dumps(metadata, indent=2))
        if state is None and metadata.get("xml_on_jpx_qc"):
            qc = metadata["xml_on_jpx_qc"]
            return jsonify(
                status="complete",
                result={
                    "passes_xml_gate": qc["passes"],
                    "points_in_volume_fraction": qc["points_in_volume_fraction"],
                    "points_in_foreground_fraction": qc["points_in_foreground_fraction"],
                    "bbox_extent_ratio_xyz": qc["bbox_extent_ratio_xyz"],
                    "calibration_audit": qc.get("calibration_audit"),
                    "export_path": qc.get("export_path"),
                },
            )
        if state is None:
            return jsonify(status="not_started")
        response = dict(state)
        if state.get("status") == "complete":
            qc = metadata["xml_on_jpx_qc"]
            response["result"] = {
                "passes_xml_gate": qc["passes"],
                "points_in_volume_fraction": qc["points_in_volume_fraction"],
                "points_in_foreground_fraction": qc["points_in_foreground_fraction"],
                "bbox_extent_ratio_xyz": qc["bbox_extent_ratio_xyz"],
                "calibration_audit": qc.get("calibration_audit"),
                "export_path": qc.get("export_path"),
            }
        return jsonify(response)
    except (ValueError, OSError, KeyError) as exc:
        return jsonify(error=str(exc)), 400


@app.post("/jobs/<job_id>/qc/atlas-on-jpx")
def atlas_on_jpx_qc(job_id):
    try:
        directory = _job_dir(job_id)
        metadata = json.loads((directory / "job.json").read_text())
        settings = _json_settings()
        registration_status = metadata.get("registration_status", "not_started")
        if registration_status == "running":
            return (
                jsonify(
                    error="Brainreg is still running. Wait for registration to complete before Gate 2."
                ),
                409,
            )
        if registration_status != "complete":
            return (
                jsonify(
                    error="Run Brainreg from the Registration step before generating Gate 2 atlas QC."
                ),
                409,
            )

        reference_value = metadata.get("reference_path")
        if not reference_value:
            raise ValueError("The reference TIFF is unavailable for atlas-on-JPX QC.")
        reference_path = Path(reference_value)
        registration_value = metadata.get("registration_dir")
        if not registration_value:
            raise ValueError("Brainreg completed without a recorded output directory.")
        registration_dir = Path(registration_value)
        if not reference_path.is_file():
            raise ValueError("The reference TIFF is unavailable for atlas-on-JPX QC.")
        if not registration_dir.is_dir():
            raise ValueError(f"Brainreg output directory not found: {registration_dir}.")
        atlas_path = registration_dir / "registered_atlas_original_orientation.tiff"
        if not atlas_path.is_file():
            raise ValueError(
                "Brainreg is marked complete, but registered_atlas_original_orientation.tiff "
                f"is missing from {registration_dir}. Check the registration log."
            )
        if (
            metadata.get("registration_audit", {}).get("output_array_axes_zyx")
            != ["Z", "Y", "X"]
        ):
            raise ValueError(
                "This registration does not confirm that the atlas was restored to "
                "raw Z/Y/X order. Rerun Brainreg with the verified slice-plane mapping "
                "before Gate 2."
            )
        from pipeline.qc import render_atlas_on_jpx

        output_path = directory / "brainreg" / "qc_atlas_on_jpx.png"
        result = render_atlas_on_jpx(
            reference_path,
            registration_dir,
            output_path,
        )
        passed = bool(settings.get("atlas_qc_passed"))
        metadata["atlas_on_jpx_qc"] = {
            "passes": passed,
            "export_path": str(output_path),
        }
        (directory / "job.json").write_text(json.dumps(metadata, indent=2))
        return jsonify({**result, "passes_atlas_gate": passed})
    except (ValueError, OSError, RuntimeError, ImportError) as exc:
        return jsonify(error=str(exc)), 400


@app.get("/jobs/<job_id>/qc-image/<filename>")
def qc_image(job_id, filename):
    try:
        directory = _job_dir(job_id)
        if filename not in {"qc_xml_on_jpx.png", "qc_atlas_on_jpx.png"}:
            return jsonify(error="Unknown QC image."), 404
        path = directory / "brainreg" / filename
        if not path.is_file():
            return jsonify(error="QC image has not been generated yet."), 404
        return send_file(path, mimetype="image/png")
    except (ValueError, OSError, FileNotFoundError) as exc:
        return jsonify(error=str(exc)), 404


@app.post("/jobs/<job_id>/quantify")
def quantify_job(job_id):
    try:
        directory = _job_dir(job_id)
        metadata = json.loads((directory / "job.json").read_text())
        xml_gate = metadata.get("xml_on_jpx_qc", {})
        atlas_gate = metadata.get("atlas_on_jpx_qc", {})
        if not xml_gate.get("passes"):
            raise ValueError(
                "Regional quantification is blocked: XML vessel points have not passed "
                "the required raw JPX alignment QC."
            )
        if not atlas_gate.get("passes"):
            raise ValueError(
                "Regional quantification is blocked: the atlas-on-JPX alignment has "
                "not been visually confirmed."
            )
        settings = _json_settings()
        regions = settings.get("regions", ["HPF"])
        if not isinstance(regions, list):
            raise ValueError("Regions must be a JSON list of atlas acronyms.")
        registration_dir = Path(metadata.get("registration_dir", ""))
        from pipeline.quantify import quantify_regions

        result = quantify_regions(
            registration_dir,
            directory,
            {
                **metadata["header"],
                "registration_reference_filename": metadata.get(
                    "reference_source_name", ""
                ),
            },
            metadata.get("voxel_sizes"),
            settings,
            regions,
            metadata.get("atlas", "allen_mouse_25um"),
            _volume_shape_zyx(metadata["reference_path"]),
        )
        return jsonify(result)
    except (ValueError, OSError, RuntimeError, ImportError) as exc:
        return jsonify(error=str(exc)), 400


@app.get("/jobs/<job_id>/download/<kind>")
def download_result(job_id, kind):
    try:
        directory = _job_dir(job_id)
        filenames = {
            "summary.csv": "region_summary.csv",
            "summary.json": "region_summary.json",
            "segments.csv": "segment_summary.csv",
            "segments.json": "segment_summary.json",
        }
        if kind not in filenames:
            return jsonify(error="Unknown download type."), 404
        path = directory / filenames[kind]
        if not path.is_file():
            return jsonify(error="Run quantification before downloading results."), 404
        return send_file(path, as_attachment=True, download_name=path.name)
    except (ValueError, FileNotFoundError) as exc:
        return jsonify(error=str(exc)), 404


@app.errorhandler(413)
def file_too_large(_error):
    return jsonify(error="The upload exceeds the 2 GB limit."), 413


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=False)
