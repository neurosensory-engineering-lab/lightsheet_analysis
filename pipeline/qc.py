import base64
import io
import math
from pathlib import Path

import numpy as np
import pandas as pd
import tifffile
from PIL import Image, ImageDraw


def _foreground_mask(array):
    array = np.asarray(array)
    if array.dtype in (np.dtype(np.uint8), np.dtype(np.uint16)):
        values = array.reshape(-1)
        if values.size == 0:
            return np.zeros(array.shape, dtype=bool)
        histogram = np.zeros(np.iinfo(array.dtype).max + 1, dtype=np.int64)
        chunk_size = 8 * 1024 * 1024
        for start in range(0, values.size, chunk_size):
            histogram += np.bincount(
                values[start : start + chunk_size],
                minlength=histogram.size,
            )
        cumulative = np.cumsum(histogram)
        percentile_rank = 0.2 * (values.size - 1)
        lower_rank = math.floor(percentile_rank)
        upper_rank = math.ceil(percentile_rank)
        lower_value = np.searchsorted(cumulative, lower_rank, side="right")
        upper_value = np.searchsorted(cumulative, upper_rank, side="right")
        threshold = lower_value + (percentile_rank - lower_rank) * (
            upper_value - lower_value
        )
        return array > threshold
    finite = array[np.isfinite(array)]
    if finite.size == 0:
        return np.zeros(array.shape, dtype=bool)
    threshold = float(np.percentile(finite, 20))
    return array > threshold


def _raw_points_bounds(points, voxel_sizes, header, reference_shape, settings):
    if points.empty:
        return np.empty((0, 3), dtype=float), 0.0
    defaults = voxel_sizes or [5.0, 5.0, 5.0]
    origin = settings.get("origin_xyz") or header.get("origin_xyz") or [0.0, 0.0, 0.0]
    coords = transform_points(points, defaults, origin, reference_shape, settings)
    in_volume = (
        (coords[:, 0] >= 0)
        & (coords[:, 0] < reference_shape[2])
        & (coords[:, 1] >= 0)
        & (coords[:, 1] < reference_shape[1])
        & (coords[:, 2] >= 0)
        & (coords[:, 2] < reference_shape[0])
    )
    return coords, float(in_volume.mean()) if len(in_volume) else 0.0


def transform_points(points, voxel_sizes, origin_xyz, shape_zyx, settings):
    def voxel_size(key, default):
        value = settings.get(key)
        return float(default if value in (None, "") else value)

    dx, dy, dz = (
        voxel_size("dx", voxel_sizes[2]),
        voxel_size("dy", voxel_sizes[1]),
        voxel_size("dz", voxel_sizes[0]),
    )
    if not all(math.isfinite(value) and value > 0 for value in (dx, dy, dz)):
        raise ValueError("Voxel size overrides must be greater than zero.")
    ox, oy, oz = (float(settings.get(key, default)) for key, default in zip(
        ("origin_x", "origin_y", "origin_z"), origin_xyz
    ))
    if not all(math.isfinite(value) for value in (ox, oy, oz)):
        raise ValueError("Coordinate origin offsets must be finite numbers.")
    source_axes = {}
    for output_axis, key in zip(("x", "y", "z"), ("axis_x", "axis_y", "axis_z")):
        source_axis = str(settings.get(key, output_axis)).strip().lower()
        if source_axis not in ("x", "y", "z"):
            raise ValueError(f"{key} must select source axis X, Y, or Z.")
        source_axes[output_axis] = source_axis
    if len(set(source_axes.values())) != 3:
        raise ValueError("Coordinate source axes X, Y, and Z must be three distinct axes.")

    source_origins = {"x": ox, "y": oy, "z": oz}
    source_spacing = {"x": dx, "y": dy, "z": dz}
    source_sign_defaults = {"x": 1.0, "y": -1.0, "z": -1.0}
    values = []
    for output_axis in ("x", "y", "z"):
        source_axis = source_axes[output_axis]
        raw = points[source_axis].to_numpy(dtype=float)
        sign = source_sign_defaults[output_axis]
        values.append(sign * (raw - source_origins[source_axis]) / source_spacing[source_axis])
    x, y, z = values
    sizes = {"x": shape_zyx[2], "y": shape_zyx[1], "z": shape_zyx[0]}
    for axis, values in (("x", x), ("y", y), ("z", z)):
        if settings.get(f"flip_{axis}") is True:
            values[:] = (sizes[axis] - 1) - values
    return np.column_stack((x, y, z))


def atlas_grid_voxel_sizes_zyx(voxel_sizes_zyx, reference_shape_zyx, atlas_shape_zyx, atlas=None):
    if reference_shape_zyx is not None:
        reference_shape = np.asarray(reference_shape_zyx, dtype=float)
        atlas_shape = np.asarray(atlas_shape_zyx, dtype=float)
        sizes = np.asarray(voxel_sizes_zyx, dtype=float) * reference_shape / atlas_shape
    else:
        resolution = getattr(atlas, "resolution", None)
        sizes = np.asarray(resolution if resolution is not None else voxel_sizes_zyx, dtype=float)
        if sizes.ndim == 0:
            sizes = np.repeat(sizes, 3)
    if sizes.shape != (3,) or not np.isfinite(sizes).all() or np.any(sizes <= 0):
        raise ValueError("Could not determine positive Z/Y/X spacing for the registered atlas.")
    return tuple(float(value) for value in sizes)


def transform_points_to_atlas(
    points,
    voxel_sizes_zyx,
    origin_xyz,
    reference_shape_zyx,
    atlas_shape_zyx,
    settings,
    atlas_voxel_sizes_zyx=None,
):
    if reference_shape_zyx is None:
        sizes = atlas_voxel_sizes_zyx or voxel_sizes_zyx
        return transform_points(points, sizes, origin_xyz, atlas_shape_zyx, settings)
    reference_voxels = transform_points(
        points, voxel_sizes_zyx, origin_xyz, reference_shape_zyx, settings
    )
    atlas_to_reference_ratio_xyz = (
        np.asarray(atlas_shape_zyx, dtype=float)[::-1]
        / np.asarray(reference_shape_zyx, dtype=float)[::-1]
    )
    return (reference_voxels + 0.5) * atlas_to_reference_ratio_xyz - 0.5


def _resize_nearest(array, target_shape):
    source_shape = np.asarray(array.shape, dtype=np.int64)
    target_shape = np.asarray(target_shape, dtype=np.int64)
    indices = [
        np.minimum(
            ((np.arange(target_size) + 0.5) * source_size / target_size).astype(np.int64),
            source_size - 1,
        )
        for source_size, target_size in zip(source_shape, target_shape)
    ]
    return array[np.ix_(*indices)]


def _png_data_uri(array, boundaries=None):
    plane = np.asarray(array, dtype=np.float32)
    finite = plane[np.isfinite(plane)]
    low, high = (np.percentile(finite, [1, 99]) if finite.size else (0, 1))
    if high <= low:
        high = low + 1
    gray = np.clip((plane - low) * (255.0 / (high - low)), 0, 255).astype(np.uint8)
    rgb = np.repeat(gray[..., None], 3, axis=2)
    if boundaries is not None:
        mask = np.asarray(boundaries) > 0
        rgb[mask] = (255, 65, 60)
    image = Image.fromarray(rgb)
    image.thumbnail((720, 720))
    output = io.BytesIO()
    image.save(output, format="PNG", optimize=True)
    return "data:image/png;base64," + base64.b64encode(output.getvalue()).decode("ascii"), image.width, image.height


def _label_boundaries(labels):
    labels = np.asarray(labels)
    boundaries = np.zeros(labels.shape, dtype=bool)
    horizontal = labels[:, 1:] != labels[:, :-1]
    vertical = labels[1:, :] != labels[:-1, :]
    boundaries[:, 1:] |= horizontal
    boundaries[:, :-1] |= horizontal
    boundaries[1:, :] |= vertical
    boundaries[:-1, :] |= vertical
    return boundaries


def render_qc(reference_path, registration_dir, points_path, header, voxel_sizes, settings):
    reference = np.asarray(tifffile.imread(reference_path))
    if reference.ndim != 3:
        raise ValueError(f"Reference image must be a 3D TIFF, found shape {reference.shape}.")
    atlas_path = Path(registration_dir) / "registered_atlas_original_orientation.tiff"
    if not atlas_path.is_file():
        raise ValueError(
            "The alignment check needs registered_atlas_original_orientation.tiff. "
            "Brainreg's boundaries.tiff is in atlas orientation and cannot be "
            "overlaid directly on the sample image."
        )
    overlay_volume = np.asarray(tifffile.imread(atlas_path))
    if overlay_volume.shape != reference.shape:
        overlay_volume = _resize_nearest(overlay_volume, reference.shape)
    points = pd.read_parquet(points_path)
    defaults = voxel_sizes or [5.0, 5.0, 5.0]
    origin = settings.get("origin_xyz") or header.get("origin_xyz") or [0.0, 0.0, 0.0]
    coords = transform_points(points, defaults, origin, reference.shape, settings)
    raw_xyz = np.column_stack((
        points["x"].to_numpy(dtype=float),
        points["y"].to_numpy(dtype=float),
        points["z"].to_numpy(dtype=float),
    ))
    raw_mins = raw_xyz.min(axis=0)
    raw_maxs = raw_xyz.max(axis=0)
    coordinate_extent_um_xyz = (raw_maxs - raw_mins).tolist()
    transformed_mins = coords.min(axis=0)
    transformed_maxs = coords.max(axis=0)
    stride = max(1, math.ceil(len(coords) / 4000))
    sampled = coords[::stride]
    default_slices = {
        "slice_z": int(round(float(np.median(coords[:, 2])))),
        "slice_y": int(round(float(np.median(coords[:, 1])))),
        "slice_x": int(round(float(np.median(coords[:, 0])))),
    }
    slice_z = int(settings.get("slice_z", default_slices["slice_z"]))
    slice_y = int(settings.get("slice_y", default_slices["slice_y"]))
    slice_x = int(settings.get("slice_x", default_slices["slice_x"]))
    slice_z = int(np.clip(slice_z, 0, reference.shape[0] - 1))
    slice_y = int(np.clip(slice_y, 0, reference.shape[1] - 1))
    slice_x = int(np.clip(slice_x, 0, reference.shape[2] - 1))
    views = {}
    for name, image, overlay in (
        ("xy", reference[slice_z, :, :], overlay_volume[slice_z, :, :]),
        ("xz", reference[:, slice_y, :], overlay_volume[:, slice_y, :]),
        ("yz", reference[:, :, slice_x], overlay_volume[:, :, slice_x]),
    ):
        mask = _label_boundaries(overlay)
        uri, width, height = _png_data_uri(image, mask)
        views[name] = {"image": uri, "width": width, "height": height}
    all_within = (
        (coords[:, 0] >= 0) & (coords[:, 0] < reference.shape[2])
        & (coords[:, 1] >= 0) & (coords[:, 1] < reference.shape[1])
        & (coords[:, 2] >= 0) & (coords[:, 2] < reference.shape[0])
    )
    sampled_within = all_within[::stride]
    visible = sampled[sampled_within]
    xy_visible = visible[np.abs(visible[:, 2] - slice_z) <= 1.5]
    xz_visible = visible[np.abs(visible[:, 1] - slice_y) <= 1.5]
    yz_visible = visible[np.abs(visible[:, 0] - slice_x) <= 1.5]
    return {
        "shape_zyx": reference.shape,
        "slices": {"z": slice_z, "y": slice_y, "x": slice_x},
        "views": views,
        "points": {
            "xy": xy_visible[:, :2].tolist(),
            "xz": xz_visible[:, (0, 2)].tolist(),
            "yz": yz_visible[:, (1, 2)].tolist(),
        },
        "point_count": len(points),
        "in_bounds_count": int(all_within.sum()),
        "coordinate_extent_um_xyz": [float(value) for value in coordinate_extent_um_xyz],
        "transformed_bounds_xyz": [
            transformed_mins.tolist(),
            transformed_maxs.tolist(),
        ],
    }


def render_xml_on_jpx(reference_path, points_path, header, voxel_sizes, settings, output_path):
    try:
        reference = tifffile.memmap(reference_path)
    except ValueError:
        reference = np.asarray(tifffile.imread(reference_path))
    if reference.ndim != 3:
        raise ValueError(f"Reference image must be a 3D TIFF, found shape {reference.shape}.")
    points = pd.read_parquet(points_path)
    coords, in_volume_fraction = _raw_points_bounds(
        points, voxel_sizes, header, reference.shape, settings
    )
    if len(coords):
        foreground = _foreground_mask(reference)
        indexes = np.rint(coords).astype(np.int64)
        inside_shape = (
            (indexes[:, 0] >= 0)
            & (indexes[:, 0] < reference.shape[2])
            & (indexes[:, 1] >= 0)
            & (indexes[:, 1] < reference.shape[1])
            & (indexes[:, 2] >= 0)
            & (indexes[:, 2] < reference.shape[0])
        )
        if inside_shape.any():
            valid = indexes[inside_shape]
            inside_foreground_fraction = float(
                foreground[
                    valid[:, 2],
                    valid[:, 1],
                    valid[:, 0],
                ].mean()
            )
        else:
            inside_foreground_fraction = 0.0
    else:
        inside_foreground_fraction = 0.0
        foreground = _foreground_mask(reference)

    default_slices = {
        "slice_z": int(round(float(np.median(coords[:, 2]))) if len(coords) else reference.shape[0] // 2),
        "slice_y": int(round(float(np.median(coords[:, 1]))) if len(coords) else reference.shape[1] // 2),
        "slice_x": int(round(float(np.median(coords[:, 0]))) if len(coords) else reference.shape[2] // 2),
    }
    slices = {
        "z": int(np.clip(settings.get("slice_z", default_slices["slice_z"]), 0, reference.shape[0] - 1)),
        "y": int(np.clip(settings.get("slice_y", default_slices["slice_y"]), 0, reference.shape[1] - 1)),
        "x": int(np.clip(settings.get("slice_x", default_slices["slice_x"]), 0, reference.shape[2] - 1)),
    }
    views = {}
    stride = max(1, math.ceil(len(coords) / 10000))
    sampled = coords[::stride]
    for name, image, axes, slice_index in (
        ("xy", reference[slices["z"], :, :], (0, 1), slices["z"]),
        ("xz", reference[:, slices["y"], :], (0, 2), slices["y"]),
        ("yz", reference[:, :, slices["x"]], (1, 2), slices["x"]),
    ):
        a, b = axes
        if name == "xy":
            visible = sampled[np.abs(sampled[:, 2] - slice_index) <= 1.5]
        elif name == "xz":
            visible = sampled[np.abs(sampled[:, 1] - slice_index) <= 1.5]
        else:
            visible = sampled[np.abs(sampled[:, 0] - slice_index) <= 1.5]
        uri, width, height = _png_data_uri(image)
        image_bytes = base64.b64decode(uri.split(",", 1)[1])
        views[name] = {
            "image": uri,
            "width": width,
            "height": height,
            "points": visible[:, (a, b)].tolist(),
        }

    tissue_axes = (
        np.flatnonzero(np.any(foreground, axis=(1, 2))),
        np.flatnonzero(np.any(foreground, axis=(0, 2))),
        np.flatnonzero(np.any(foreground, axis=(0, 1))),
    )
    if all(axis.size for axis in tissue_axes):
        tissue_extent_xyz = [
            float(tissue_axes[2][-1] - tissue_axes[2][0]),
            float(tissue_axes[1][-1] - tissue_axes[1][0]),
            float(tissue_axes[0][-1] - tissue_axes[0][0]),
        ]
    else:
        tissue_extent_xyz = [0.0, 0.0, 0.0]
    if len(coords):
        point_mins = coords.min(axis=0)
        point_maxs = coords.max(axis=0)
        point_extent_xyz = (point_maxs - point_mins).tolist()
        bounds_xyz = [point_mins.tolist(), point_maxs.tolist()]
        raw_mins = points[["x", "y", "z"]].min().to_numpy(dtype=float)
        raw_maxs = points[["x", "y", "z"]].max().to_numpy(dtype=float)
        raw_extent_xyz = (raw_maxs - raw_mins).tolist()
    else:
        point_extent_xyz = [0.0, 0.0, 0.0]
        bounds_xyz = [[0.0, 0.0, 0.0], [0.0, 0.0, 0.0]]
        raw_extent_xyz = [0.0, 0.0, 0.0]
    supplied_voxel_sizes = voxel_sizes or [5.0, 5.0, 5.0]
    tissue_physical_extent_xyz = [
        tissue_extent_xyz[0] * supplied_voxel_sizes[2],
        tissue_extent_xyz[1] * supplied_voxel_sizes[1],
        tissue_extent_xyz[2] * supplied_voxel_sizes[0],
    ]
    extent_ratios = [
        (raw_extent_xyz[i] / tissue_physical_extent_xyz[i]) if tissue_physical_extent_xyz[i] > 0 else None
        for i in range(3)
    ]

    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    canvas = Image.new("RGB", (960, 640), "white")
    for index, name in enumerate(("xy", "xz", "yz")):
        uri = views[name]["image"]
        plane = Image.open(io.BytesIO(base64.b64decode(uri.split(",", 1)[1]))).convert("RGB")
        plane.thumbnail((440, 300))
        draw = ImageDraw.Draw(plane)
        scale_x = plane.width / max(views[name]["width"], 1)
        scale_y = plane.height / max(views[name]["height"], 1)
        for point_x, point_y in views[name]["points"]:
            x = int(round(point_x * scale_x))
            y = int(round(point_y * scale_y))
            draw.ellipse((x - 2, y - 2, x + 2, y + 2), fill=(255, 0, 0))
        x0 = (index % 2) * 480
        y0 = (index // 2) * 320
        canvas.paste(plane, (x0, y0))
        ImageDraw.Draw(canvas).text((x0 + 8, y0 + 6), name.upper(), fill=(255, 255, 0))
    canvas.save(output_path)
    return {
        "shape_zyx": list(reference.shape),
        "point_count": len(points),
        "points_in_volume_fraction": in_volume_fraction,
        "points_in_foreground_fraction": inside_foreground_fraction,
        "bbox_extent_ratio_xyz": [None if value is None else float(value) for value in extent_ratios],
        "point_extent_um_xyz": [float(value) for value in raw_extent_xyz],
        "tissue_extent_voxels_xyz": [float(value) for value in tissue_extent_xyz],
        "calibration_audit": {
            "xml_scale_xy_um": header.get("scale_xy"),
            "xml_origin_xyz_um": header.get("origin_xyz"),
            "xml_zspacing_um": header.get("zspacing"),
            "supplied_voxel_sizes_zyx_um": supplied_voxel_sizes,
            "raw_extent_xyz_um": raw_extent_xyz,
            "derived_x_pitch_from_extent_um": (
                raw_extent_xyz[0] / max(reference.shape[2] - 1, 1)
            ),
            "derived_y_pitch_from_extent_um": (
                raw_extent_xyz[1] / max(reference.shape[1] - 1, 1)
            ),
            "derived_z_pitch_from_extent_um": (
                raw_extent_xyz[2] / max(reference.shape[0] - 1, 1)
            ),
        },
        "transformed_bounds_xyz": bounds_xyz,
        "slices": slices,
        "views": views,
        "passes_xml_gate": (
            in_volume_fraction >= 0.95
            and inside_foreground_fraction >= 0.95
        ),
        "export_path": str(output_path),
    }


def render_atlas_on_jpx(reference_path, registration_dir, output_path):
    reference = np.asarray(tifffile.imread(reference_path))
    if reference.ndim != 3:
        raise ValueError(f"Reference image must be a 3D TIFF, found shape {reference.shape}.")
    atlas_path = Path(registration_dir) / "registered_atlas_original_orientation.tiff"
    if not atlas_path.is_file():
        raise ValueError("The atlas QC needs registered_atlas_original_orientation.tiff.")
    overlay = np.asarray(tifffile.imread(atlas_path))
    if overlay.shape != reference.shape:
        overlay = _resize_nearest(overlay, reference.shape)
    slices = {
        "z": reference.shape[0] // 2,
        "y": reference.shape[1] // 2,
        "x": reference.shape[2] // 2,
    }
    views = {}
    canvas = Image.new("RGB", (960, 640), "white")
    for index, (name, image, atlas_plane) in enumerate((
        ("xy", reference[slices["z"], :, :], overlay[slices["z"], :, :]),
        ("xz", reference[:, slices["y"], :], overlay[:, slices["y"], :]),
        ("yz", reference[:, :, slices["x"]], overlay[:, :, slices["x"]]),
    ), start=0):
        uri, width, height = _png_data_uri(image, _label_boundaries(atlas_plane))
        plane = Image.open(io.BytesIO(base64.b64decode(uri.split(",", 1)[1]))).convert("RGB")
        plane.thumbnail((440, 300))
        canvas.paste(plane, ((index % 2) * 480, (index // 2) * 320))
        views[name] = {"image": uri, "width": width, "height": height}
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(output_path)
    return {
        "shape_zyx": list(reference.shape),
        "slices": slices,
        "views": views,
        "export_path": str(output_path),
    }
