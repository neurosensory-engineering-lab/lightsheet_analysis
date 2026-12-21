import json
import math
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import numpy as np
import tifffile


REGISTRATION_OUTPUT_FILES = (
    "brainreg.json",
    "boundaries.tiff",
    "deformation_field_0.tiff",
    "deformation_field_1.tiff",
    "deformation_field_2.tiff",
    "downsampled.tiff",
    "downsampled_standard.tiff",
    "registered_atlas.tiff",
    "registered_atlas_original_orientation.tiff",
    "registered_hemispheres.tiff",
    "volumes.csv",
)
REFERENCE_AXES_ZYX = ("Z", "Y", "X")


def brainreg_axis_order(slice_plane):
    orders = {
        "transverse": (1, 0, 2),
        "coronal": (0, 1, 2),
        "sagittal": (2, 1, 0),
    }
    try:
        return orders[slice_plane]
    except KeyError as exc:
        raise ValueError(
            "Slice plane must be transverse, coronal, or sagittal."
        ) from exc


def atlas_resolution_zyx(atlas_name, orientation):
    try:
        import brainglobe_space as bg
        from brainglobe_atlasapi import BrainGlobeAtlas
    except ImportError as exc:
        raise RuntimeError(
            "BrainGlobe atlas metadata is required to prepare the registration volume."
        ) from exc

    atlas = BrainGlobeAtlas(atlas_name)
    source_axes = bg.AnatomicalSpace(orientation).axes_order
    atlas_resolution = dict(zip(atlas.space.axes_order, atlas.resolution))
    try:
        resolution = tuple(float(atlas_resolution[axis]) for axis in source_axes)
    except KeyError as exc:
        raise ValueError(
            f"Could not map atlas resolution to orientation {orientation!r}."
        ) from exc
    if not all(math.isfinite(value) and value > 0 for value in resolution):
        raise ValueError(f"Atlas {atlas_name!r} has invalid voxel resolution metadata.")
    return resolution


def create_brainreg_scratch(job_id):
    scratch_root = Path(
        os.environ.get("LIGHTSHEET_BRAINREG_SCRATCH", tempfile.gettempdir())
    ).expanduser().resolve()
    scratch_root.mkdir(parents=True, exist_ok=True)
    return Path(
        tempfile.mkdtemp(prefix=f"lightsheet-brainreg-{job_id[:8]}-", dir=scratch_root)
    )


def check_registration_disk_space(output_path, scratch_path, estimated_voxels):
    output_required = max(1_000_000_000, int(estimated_voxels * 24 + 512_000_000))
    scratch_required = max(2_000_000_000, int(estimated_voxels * 48 + 512_000_000))
    output_free = shutil.disk_usage(output_path).free
    scratch_free = shutil.disk_usage(scratch_path).free
    if output_free < output_required:
        raise RuntimeError(
            "Insufficient workspace disk space for Brainreg outputs: "
            f"{output_free / 1e9:.1f} GB free; approximately "
            f"{output_required / 1e9:.1f} GB required. Free space or use a larger "
            "Codespace before retrying."
        )
    if scratch_free < scratch_required:
        raise RuntimeError(
            "Insufficient temporary disk space for Brainreg intermediates: "
            f"{scratch_free / 1e9:.1f} GB free; approximately "
            f"{scratch_required / 1e9:.1f} GB required. Set "
            "LIGHTSHEET_BRAINREG_SCRATCH to a volume with more free space."
        )


def persist_brainreg_outputs(
    scratch_path, output_path, axis_order=(0, 1, 2), orientation="asl"
):
    scratch_path = Path(scratch_path)
    output_path = Path(output_path)
    expected = scratch_path / "registered_atlas_original_orientation.tiff"
    if not expected.is_file():
        raise RuntimeError(
            "Brainreg exited successfully but did not produce "
            "registered_atlas_original_orientation.tiff."
        )
    output_path.mkdir(parents=True, exist_ok=True)
    copied = []
    for filename in REGISTRATION_OUTPUT_FILES:
        if filename == "registered_atlas_original_orientation.tiff":
            continue
        source = scratch_path / filename
        if source.is_file():
            shutil.copy2(source, output_path / filename)
            copied.append(filename)
    inverse_order = tuple(int(index) for index in np.argsort(axis_order))
    atlas_source = scratch_path / "registered_atlas_original_orientation.tiff"
    atlas_output = output_path / "registered_atlas_original_orientation.tiff"
    if inverse_order == (0, 1, 2):
        shutil.copy2(atlas_source, atlas_output)
    else:
        temporary_path = atlas_output.with_name(f".{atlas_output.name}.tmp")
        try:
            with tifffile.TiffFile(atlas_source) as source:
                atlas = source.asarray()
            reference_axes_atlas = np.transpose(atlas, axes=inverse_order)
            with tifffile.TiffWriter(
                temporary_path,
                bigtiff=reference_axes_atlas.nbytes >= 4_000_000_000,
            ) as output:
                for plane in reference_axes_atlas:
                    output.write(
                        plane,
                        photometric="minisblack",
                        contiguous=True,
                    )
            os.replace(temporary_path, atlas_output)
        except Exception:
            temporary_path.unlink(missing_ok=True)
            raise
    copied.append("registered_atlas_original_orientation.tiff")

    config_path = output_path / "brainreg.json"
    if not config_path.is_file():
        raise RuntimeError(
            "Brainreg did not produce brainreg.json; axis mapping cannot be verified."
        )
    config = json.loads(config_path.read_text())
    config["brainreg_directory"] = str(output_path)
    config["lightsheet_axis_mapping"] = {
        "reference_array_axes": list(REFERENCE_AXES_ZYX),
        "brainreg_input_axes": [
            REFERENCE_AXES_ZYX[index] for index in axis_order
        ],
        "brainreg_orientation": orientation,
        "registered_atlas_original_orientation_axes": list(REFERENCE_AXES_ZYX),
    }
    config_path.write_text(json.dumps(config, indent=2))
    return copied


def preserve_brainreg_diagnostics(scratch_path, output_path):
    scratch_path = Path(scratch_path)
    output_path = Path(output_path)
    output_path.mkdir(parents=True, exist_ok=True)
    config = scratch_path / "brainreg.json"
    if config.is_file():
        shutil.copy2(config, output_path / config.name)
    for source in scratch_path.glob("brainreg_*.log"):
        if source.is_file():
            shutil.copy2(source, output_path / source.name)


def prepare_registration_input(
    volume_path,
    output_path,
    voxel_sizes_zyx,
    target_resolution_zyx,
    axis_order=(0, 1, 2),
):
    volume_path = Path(volume_path)
    output_path = Path(output_path)
    axis_order = tuple(int(index) for index in axis_order)
    voxel_sizes = np.asarray(voxel_sizes_zyx, dtype=float)
    target_resolution = np.asarray(target_resolution_zyx, dtype=float)
    if (
        len(axis_order) != 3
        or set(axis_order) != {0, 1, 2}
        or voxel_sizes.shape != (3,)
        or target_resolution.shape != (3,)
        or not np.isfinite(voxel_sizes).all()
        or not np.isfinite(target_resolution).all()
        or np.any(voxel_sizes <= 0)
        or np.any(target_resolution <= 0)
    ):
        raise ValueError(
            "Registration voxel sizes and atlas resolution must be positive Z/Y/X values."
        )

    with tifffile.TiffFile(volume_path) as source:
        raw_shape = tuple(int(value) for value in source.series[0].shape)
        dtype = np.dtype(source.series[0].dtype)
        if len(raw_shape) != 3:
            raise ValueError(
                f"Registration reference must be 3D, found shape {raw_shape}."
            )
        shape = tuple(raw_shape[index] for index in axis_order)
        ordered_voxel_sizes = voxel_sizes[list(axis_order)]
        factors = tuple(
            max(1, int(math.floor(target / voxel + 0.5)))
            if target / voxel >= 2
            else 1
            for voxel, target in zip(ordered_voxel_sizes, target_resolution)
        )
        output_shape = tuple(
            max(1, int(math.floor(size / factor + 0.5)))
            for size, factor in zip(shape, factors)
        )
        registration_voxel_sizes = tuple(
            float(voxel * source_size / output_size)
            for voxel, source_size, output_size in zip(
                ordered_voxel_sizes, shape, output_shape
            )
        )
        audit = {
            "raw_shape_zyx": list(raw_shape),
            "registration_shape_zyx": list(output_shape),
            "registration_axis_order_indices": list(axis_order),
            "registration_axis_order": [
                REFERENCE_AXES_ZYX[index] for index in axis_order
            ],
            "downsample_factors_zyx": list(factors),
            "atlas_resolution_zyx_um": target_resolution.tolist(),
            "registration_voxel_sizes_zyx_um": list(registration_voxel_sizes),
        }
        if factors == (1, 1, 1) and axis_order == (0, 1, 2):
            audit["preprocessing"] = "none; reference is already near atlas resolution"
            return volume_path, registration_voxel_sizes, audit
        audit["preprocessing"] = (
            "memory-mapped axis reorientation and streamed anti-aliased resampling"
        )
        output_path.parent.mkdir(parents=True, exist_ok=True)
        temporary_path = output_path.with_name(f".{output_path.name}.tmp")
        try:
            try:
                source_array = tifffile.memmap(volume_path, mode="r")
            except (ValueError, OSError) as exc:
                raise ValueError(
                    "Memory-bounded axis reorientation requires an uncompressed, "
                    "memory-mappable 3D TIFF. Convert the reference to an "
                    "uncompressed multipage TIFF and retry."
                ) from exc
            from skimage.transform import resize

            source_axes_in_plane = [
                index for index in range(3) if index != axis_order[0]
            ]
            plane_order = tuple(
                source_axes_in_plane.index(index) for index in axis_order[1:]
            )

            def read_plane(index):
                plane = np.take(source_array, index, axis=axis_order[0])
                return plane.transpose(plane_order)

            with tifffile.TiffWriter(
                temporary_path,
                bigtiff=math.prod(output_shape) * dtype.itemsize >= 4_000_000_000,
            ) as output:
                for output_z in range(output_shape[0]):
                    z_start = output_z * shape[0] / output_shape[0]
                    z_stop = (output_z + 1) * shape[0] / output_shape[0]
                    accumulator = np.zeros(output_shape[1:], dtype=np.float64)
                    for z_index in range(math.floor(z_start), math.ceil(z_stop)):
                        weight = min(z_stop, z_index + 1) - max(z_start, z_index)
                        if weight <= 0:
                            continue
                        plane = read_plane(z_index)
                        if plane.shape != output_shape[1:]:
                            plane = resize(
                                plane,
                                output_shape[1:],
                                order=1,
                                mode="reflect",
                                anti_aliasing=True,
                                preserve_range=True,
                            )
                        accumulator += plane * weight
                    averaged = accumulator / (z_stop - z_start)
                    if np.issubdtype(dtype, np.integer):
                        info = np.iinfo(dtype)
                        averaged = np.rint(averaged).clip(info.min, info.max)
                    output.write(
                        averaged.astype(dtype),
                        photometric="minisblack",
                        contiguous=True,
                    )
            del source_array
            os.replace(temporary_path, output_path)
        except Exception:
            temporary_path.unlink(missing_ok=True)
            raise

    return output_path, registration_voxel_sizes, audit


def start_brainreg(volume_path, output_dir, voxel_sizes, orientation, atlas, log_path):
    executable = shutil.which("brainreg")
    if executable is None:
        raise RuntimeError(
            "The brainreg command is not installed. Install requirements.txt in this environment."
        )
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    args = [
        executable,
        str(volume_path),
        str(output_dir),
        "--atlas",
        atlas,
        "--orientation",
        orientation,
        "-v",
        *(str(value) for value in voxel_sizes),
        "--save-original-orientation",
    ]
    log_file = Path(log_path).open("a", encoding="utf-8")
    try:
        return subprocess.Popen(
            args,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            text=True,
            start_new_session=True,
        )
    except OSError:
        log_file.close()
        raise