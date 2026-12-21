import hashlib
import itertools
from pathlib import Path

import numpy as np
import pandas as pd
import tifffile

from pipeline.qc import atlas_grid_voxel_sizes_zyx, transform_points_to_atlas
from pipeline.quantify import _atlas_hierarchy


_MESH_STEP = 2


def _shell_mesh(labels_path, labels, job_directory):
    stat = Path(labels_path).stat()
    cache_key = hashlib.sha256(
        f"{Path(labels_path).resolve()}:{stat.st_mtime_ns}:{stat.st_size}:{_MESH_STEP}".encode()
    ).hexdigest()[:16]
    cache_path = Path(job_directory) / f"brain-shell-{cache_key}.npz"
    if cache_path.is_file():
        with np.load(cache_path) as cached:
            return cached["vertices_zyx"], cached["faces"]

    try:
        from skimage.measure import marching_cubes
    except ImportError as exc:
        raise RuntimeError("Install scikit-image to generate the 3D brain surface.") from exc

    foreground = labels[::_MESH_STEP, ::_MESH_STEP, ::_MESH_STEP] > 0
    if not foreground.any() or foreground.all():
        raise ValueError("The registered atlas has no usable brain/background surface.")
    vertices, faces, _, _ = marching_cubes(foreground.astype(np.uint8), level=0.5)
    vertices *= _MESH_STEP
    faces = faces.astype(np.int32, copy=False)
    np.savez_compressed(cache_path, vertices_zyx=vertices, faces=faces)
    return vertices, faces


def _sample_labels(labels, coordinates_xyz):
    indices = np.rint(coordinates_xyz).astype(np.int64)
    sizes_xyz = np.array([labels.shape[2], labels.shape[1], labels.shape[0]])
    valid = np.all((indices >= 0) & (indices < sizes_xyz), axis=1)
    values = np.zeros(len(indices), dtype=labels.dtype)
    clipped = np.clip(indices[valid], 0, sizes_xyz - 1)
    values[valid] = labels[clipped[:, 2], clipped[:, 1], clipped[:, 0]]
    return values, valid


def _surface_region_ids(labels, vertices_zyx):
    coordinates_xyz = vertices_zyx[:, ::-1]
    region_ids, _ = _sample_labels(labels, coordinates_xyz)
    unresolved = region_ids == 0
    sizes_zyx = np.array(labels.shape)
    offsets = sorted(
        itertools.product(range(-2, 3), repeat=3),
        key=lambda offset: sum(value * value for value in offset),
    )
    for dz, dy, dx in offsets:
        if not unresolved.any():
            break
        indices = np.rint(vertices_zyx[unresolved]).astype(np.int64)
        indices += (dz, dy, dx)
        indices = np.clip(indices, 0, sizes_zyx - 1)
        candidates = labels[indices[:, 0], indices[:, 1], indices[:, 2]]
        found = candidates > 0
        pending = np.flatnonzero(unresolved)
        region_ids[pending[found]] = candidates[found]
        unresolved[pending[found]] = False
    return region_ids.astype(np.int64, copy=False)


def build_scene(
    registration_dir,
    job_directory,
    header,
    voxel_sizes,
    atlas_name,
    settings,
    reference_shape_zyx=None,
):
    registration_dir = Path(registration_dir)
    job_directory = Path(job_directory)
    atlas_path = registration_dir / "registered_atlas_original_orientation.tiff"
    if not atlas_path.is_file():
        raise ValueError("Could not find registered_atlas_original_orientation.tiff.")
    labels = np.asarray(tifffile.imread(atlas_path))
    if labels.ndim != 3:
        raise ValueError(f"Registered atlas must be 3D, found shape {labels.shape}.")

    atlas, by_id, _, _ = _atlas_hierarchy(atlas_name)
    atlas_voxel_sizes = atlas_grid_voxel_sizes_zyx(
        voxel_sizes or [5.0, 5.0, 5.0],
        reference_shape_zyx,
        labels.shape,
        atlas,
    )
    dz, dy, dx = atlas_voxel_sizes
    vertices_zyx, faces = _shell_mesh(atlas_path, labels, job_directory)
    shell_vertices = vertices_zyx.copy()
    sizes_zyx = np.asarray(labels.shape)
    for axis, size, flip in (
        (2, sizes_zyx[2], settings.get("flip_x")),
        (1, sizes_zyx[1], settings.get("flip_y")),
        (0, sizes_zyx[0], settings.get("flip_z")),
    ):
        if flip:
            shell_vertices[:, axis] = (size - 1) - shell_vertices[:, axis]
    shell_region_ids = _surface_region_ids(labels, vertices_zyx)
    del atlas
    regions_by_id = {int(region_id): region for region_id, region in by_id.items()}

    segments = pd.read_parquet(job_directory / "parsed_edges.parquet")
    midpoints = pd.DataFrame(
        {
            "x": segments["midpoint_x"],
            "y": segments["midpoint_y"],
            "z": segments["midpoint_z"],
        }
    )
    origin = settings.get("origin_xyz") or header.get("origin_xyz") or [0.0, 0.0, 0.0]
    midpoint_voxels = transform_points_to_atlas(
        midpoints,
        voxel_sizes or [5.0, 5.0, 5.0],
        origin,
        reference_shape_zyx,
        labels.shape,
        settings,
        atlas_voxel_sizes,
    )
    segment_region_ids, _ = _sample_labels(labels, midpoint_voxels)
    edge_region = {
        (str(row.vessel_id), str(row.edge_id)): int(region_id)
        for row, region_id in zip(segments.itertuples(), segment_region_ids)
    }

    points = pd.read_parquet(job_directory / "vessel_points.parquet")
    points = points.sort_values(
        ["vessel_id", "edge_id", "point_index"], kind="stable"
    ).reset_index(drop=True)
    points_voxels = transform_points_to_atlas(
        points,
        voxel_sizes or [5.0, 5.0, 5.0],
        origin,
        reference_shape_zyx,
        labels.shape,
        settings,
        atlas_voxel_sizes,
    )
    points_physical = points_voxels * np.array([dx, dy, dz])
    sizes_xyz = np.array([labels.shape[2], labels.shape[1], labels.shape[0]])
    in_bounds = np.all(
        (points_voxels >= 0) & (points_voxels < sizes_xyz),
        axis=1,
    )

    vessel_x, vessel_y, vessel_z, vessel_region_ids = [], [], [], []
    for (vessel_id, edge_id), group in points.groupby(
        ["vessel_id", "edge_id"], sort=False
    ):
        indices = group.index.to_numpy()
        valid = in_bounds[indices]
        if not valid.any():
            continue
        region_id = edge_region.get((str(vessel_id), str(edge_id)), 0)
        selected = points_physical[indices[valid]]
        vessel_x.extend(selected[:, 0].tolist())
        vessel_y.extend(selected[:, 1].tolist())
        vessel_z.extend(selected[:, 2].tolist())
        vessel_region_ids.extend([region_id] * len(selected))
        vessel_x.append(None)
        vessel_y.append(None)
        vessel_z.append(None)
        vessel_region_ids.append(None)

    region_counts = dict(zip(*np.unique(labels, return_counts=True)))
    regions = [
        {
            "id": int(region_id),
            "acronym": region["acronym"],
            "name": region["name"],
            "voxel_count": int(region_counts.get(region_id, 0)),
        }
        for region_id, region in sorted(
            by_id.items(), key=lambda item: item[1]["acronym"].casefold()
        )
    ]

    return {
        "shape_zyx": list(labels.shape),
        "atlas_voxel_sizes_zyx": list(atlas_voxel_sizes),
        "physical_extent_um_xyz": (
            np.asarray(labels.shape[::-1], dtype=float)
            * np.asarray(atlas_voxel_sizes[::-1], dtype=float)
        ).tolist(),
        "mesh": {
            "x": (shell_vertices[:, 2] * dx).tolist(),
            "y": (shell_vertices[:, 1] * dy).tolist(),
            "z": (shell_vertices[:, 0] * dz).tolist(),
            "i": faces[:, 0].tolist(),
            "j": faces[:, 1].tolist(),
            "k": faces[:, 2].tolist(),
            "region_ids": shell_region_ids.tolist(),
        },
        "vessels": {
            "x": vessel_x,
            "y": vessel_y,
            "z": vessel_z,
            "region_ids": vessel_region_ids,
            "in_bounds_point_count": int(in_bounds.sum()),
            "point_count": len(points),
        },
        "regions": regions,
        "regions_by_id": {
            str(region_id): {
                "acronym": region["acronym"],
                "name": region["name"],
            }
            for region_id, region in regions_by_id.items()
        },
    }
