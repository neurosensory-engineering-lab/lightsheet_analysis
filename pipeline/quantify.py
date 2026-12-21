import json
from collections import defaultdict
from pathlib import Path

import numpy as np
import pandas as pd
import tifffile

from pipeline.qc import atlas_grid_voxel_sizes_zyx, transform_points_to_atlas


def _atlas_hierarchy(atlas_name):
    try:
        from brainglobe_atlasapi import BrainGlobeAtlas
    except ImportError as exc:
        raise RuntimeError("Install brainglobe-atlasapi to query atlas hierarchy.") from exc
    atlas = BrainGlobeAtlas(atlas_name)
    structures = atlas.structures
    if hasattr(structures, "to_dict"):
        rows = structures.to_dict(orient="records")
    elif hasattr(structures, "items"):
        rows = []
        for key, value in structures.items():
            row = {"id": key}
            for field in (
                "acronym",
                "name",
                "parent_structure_id",
                "structure_id_path",
                "rgb_triplet",
            ):
                row[field] = value.get(field)
            rows.append(row)
    else:
        raise RuntimeError("The selected atlas did not expose a readable structures table.")
    by_id, children = {}, defaultdict(list)
    for row in rows:
        structure_id = int(row.get("id", row.get("structure_id", -1)))
        acronym = row.get("acronym")
        if structure_id >= 0 and acronym:
            by_id[structure_id] = {
                "id": structure_id,
                "acronym": str(acronym),
                "name": str(row.get("name", acronym)),
            }
            parent_id = row.get("parent_structure_id")
            structure_path = row.get("structure_id_path")
            if (
                parent_id is None
                and structure_path is not None
                and len(structure_path) > 1
            ):
                parent_id = structure_path[-2]
            if parent_id is not None and not pd.isna(parent_id):
                children[int(parent_id)].append(structure_id)
    descendants = {}
    def collect(region_id):
        if region_id not in descendants:
            result = {region_id}
            for child in children[region_id]:
                result.update(collect(child))
            descendants[region_id] = result
        return descendants[region_id]
    by_acronym = {value["acronym"]: region_id for region_id, value in by_id.items()}
    return atlas, by_id, by_acronym, collect


def _edge_volume_metrics(points):
    metrics = {}
    ordered = points.sort_values(
        ["vessel_id", "edge_id", "point_index"], kind="stable"
    )
    for (vessel_id, edge_id), edge_points in ordered.groupby(
        ["vessel_id", "edge_id"], sort=False
    ):
        coordinates = edge_points[["x", "y", "z"]].to_numpy(dtype=float)
        diameters = edge_points["diameter"].to_numpy(dtype=float)
        lengths = np.linalg.norm(np.diff(coordinates, axis=0), axis=1)
        if not len(lengths):
            continue
        volume_um3 = float(
            np.sum(
                np.pi
                * lengths
                * (
                    diameters[:-1] ** 2
                    + diameters[:-1] * diameters[1:]
                    + diameters[1:] ** 2
                )
                / 12.0
            )
        )
        arc_length_um = float(lengths.sum())
        diameter_integral = float(
            np.sum(lengths * (diameters[:-1] + diameters[1:]) / 2.0)
        )
        metrics[(str(vessel_id), str(edge_id))] = {
            "vessel_volume_um3": volume_um3,
            "length_weighted_diameter_um": (
                diameter_integral / arc_length_um if arc_length_um else float("nan")
            ),
        }
    return metrics


def _connected_component_volumes(segments):
    component_volumes = []
    for _, vessel_segments in segments.groupby("vessel_id", sort=False):
        rows = list(vessel_segments.to_dict(orient="records"))
        adjacency = {index: set() for index in range(len(rows))}
        edges_by_node = defaultdict(list)
        for index, row in enumerate(rows):
            for endpoint in (row.get("source_node"), row.get("target_node")):
                node_id = str(endpoint)
                if node_id not in {"", "-1", "nan", "None"}:
                    edges_by_node[node_id].append(index)
        for connected_edges in edges_by_node.values():
            for index in connected_edges:
                adjacency[index].update(connected_edges)
        unseen = set(adjacency)
        while unseen:
            pending = [unseen.pop()]
            component = []
            while pending:
                index = pending.pop()
                component.append(index)
                connected = adjacency[index] & unseen
                unseen.difference_update(connected)
                pending.extend(connected)
            component_volumes.append(
                float(sum(rows[index]["vessel_volume_um3"] for index in component))
            )
    return component_volumes


def quantify_regions(
    registration_dir,
    job_directory,
    header,
    voxel_sizes,
    settings,
    regions,
    atlas_name,
    reference_shape_zyx=None,
):
    directory = Path(job_directory)
    atlas_path = Path(registration_dir) / "registered_atlas_original_orientation.tiff"
    if not atlas_path.is_file():
        raise ValueError("Could not find registered_atlas_original_orientation.tiff.")
    labels = np.asarray(tifffile.imread(atlas_path))
    if labels.ndim != 3:
        raise ValueError(f"Registered atlas must be 3D, found shape {labels.shape}.")
    segments = pd.read_parquet(directory / "parsed_edges.parquet")
    nodes = pd.read_parquet(directory / "parsed_nodes.parquet")
    edge_metrics = _edge_volume_metrics(pd.read_parquet(directory / "vessel_points.parquet"))
    edge_keys = list(zip(segments["vessel_id"].astype(str), segments["edge_id"].astype(str)))
    segments["vessel_volume_um3"] = [
        edge_metrics.get(key, {}).get("vessel_volume_um3", 0.0) for key in edge_keys
    ]
    segments["length_weighted_diameter_um"] = [
        edge_metrics.get(key, {}).get("length_weighted_diameter_um", float("nan"))
        for key in edge_keys
    ]
    voxel_sizes = voxel_sizes or [5.0, 5.0, 5.0]
    origin = settings.get("origin_xyz") or header.get("origin_xyz") or [0.0, 0.0, 0.0]

    atlas, by_id, by_acronym, descendants = _atlas_hierarchy(atlas_name)
    atlas_voxel_sizes = atlas_grid_voxel_sizes_zyx(
        voxel_sizes, reference_shape_zyx, labels.shape, atlas
    )
    requested = [str(region).strip() for region in regions if str(region).strip()]
    if not requested:
        raise ValueError("Select at least one atlas region acronym.")
    selected = {}
    for group in requested:
        acronyms = [part.strip() for part in group.split("+")]
        missing = [acronym for acronym in acronyms if acronym not in by_acronym]
        if missing:
            raise ValueError(f"Unknown atlas region acronym(s): {', '.join(missing)}.")
        selected[group] = set().union(*(descendants(by_acronym[acronym]) for acronym in acronyms))

    voxel_volume_mm3 = float(np.prod(atlas_voxel_sizes) / 1e9)
    branch_nodes = nodes[nodes["degree"] >= 3].copy()
    if not branch_nodes.empty:
        branch_xyz = transform_points_to_atlas(
            branch_nodes,
            voxel_sizes,
            origin,
            reference_shape_zyx,
            labels.shape,
            settings,
            atlas_voxel_sizes,
        )
        branch_idx = np.rint(branch_xyz).astype(np.int64)
        sizes_xyz = np.array([labels.shape[2], labels.shape[1], labels.shape[0]])
        branch_valid = (
            np.all((branch_xyz >= 0) & (branch_xyz < sizes_xyz), axis=1)
        )
        branch_idx = np.clip(branch_idx, 0, sizes_xyz - 1)
        branch_nodes["region_id"] = 0
        branch_nodes.loc[branch_valid, "region_id"] = labels[
            branch_idx[branch_valid, 2], branch_idx[branch_valid, 1], branch_idx[branch_valid, 0]
        ].astype(np.int64)

    midpoints = pd.DataFrame(
        {"x": segments["midpoint_x"], "y": segments["midpoint_y"], "z": segments["midpoint_z"]}
    )
    segment_xyz = transform_points_to_atlas(
        midpoints,
        voxel_sizes,
        origin,
        reference_shape_zyx,
        labels.shape,
        settings,
        atlas_voxel_sizes,
    )
    segment_idx = np.rint(segment_xyz).astype(np.int64)
    sizes_xyz = np.array([labels.shape[2], labels.shape[1], labels.shape[0]])
    segment_valid = (
        np.all((segment_xyz >= 0) & (segment_xyz < sizes_xyz), axis=1)
    )
    if not segment_valid.any():
        limits_xyz = np.asarray(labels.shape[::-1], dtype=float)
        midpoint_limits = np.round(
            np.column_stack((segment_xyz.min(axis=0), segment_xyz.max(axis=0))), 1
        )
        atlas_extent_xyz = np.round(
            limits_xyz * np.asarray(atlas_voxel_sizes[::-1]), 1
        )
        xml_image = Path(header.get("filename", "")).name or "not recorded"
        registration_image = Path(
            header.get("registration_reference_filename", "")
        ).name
        image_check = (
            f"Registration used {registration_image!r}, but the XML names {xml_image!r}. "
            if registration_image and registration_image.casefold() != xml_image.casefold()
            else f"The XML names {xml_image!r}; confirm registration used that same reference. "
        )
        raise ValueError(
            f"No vessel segment midpoints fall inside the registered atlas. {image_check}"
            f"Atlas extent X/Y/Z is approximately {atlas_extent_xyz.tolist()} µm, while transformed "
            f"segment midpoint bounds are X/Y/Z={midpoint_limits.tolist()} voxels. "
            "This usually indicates a mismatched or cropped reference, or an incorrect QC transform."
        )
    segment_idx = np.clip(segment_idx, 0, sizes_xyz - 1)
    segments = segments.copy()
    segments["region_id"] = 0
    segments.loc[segment_valid, "region_id"] = labels[
        segment_idx[segment_valid, 2], segment_idx[segment_valid, 1], segment_idx[segment_valid, 0]
    ].astype(np.int64)

    summary = []
    for group, region_ids in selected.items():
        selected_voxels = np.isin(labels, list(region_ids))
        volume_mm3 = float(selected_voxels.sum() * voxel_volume_mm3)
        branch_count = int(branch_nodes["region_id"].isin(region_ids).sum()) if len(branch_nodes) else 0
        in_region_segments = segments[segments["region_id"].isin(region_ids)]
        total_length_mm = float(in_region_segments["arc_length_um"].sum() / 1000.0)
        diameters = in_region_segments["length_weighted_diameter_um"].dropna().to_numpy(dtype=float)
        tortuosities = in_region_segments["tortuosity"].replace([np.inf, -np.inf], np.nan).dropna()
        component_volumes = _connected_component_volumes(in_region_segments)
        total_vessel_volume_um3 = float(in_region_segments["vessel_volume_um3"].sum())
        total_arc_length_um = float(in_region_segments["arc_length_um"].sum())
        summary.append(
            {
                "region": group,
                "region_volume_mm3": volume_mm3,
                "branch_count": branch_count,
                "branch_density_per_mm3": branch_count / volume_mm3 if volume_mm3 else 0.0,
                "total_vessel_length_mm": total_length_mm,
                "vessel_length_density_mm_per_mm3": total_length_mm / volume_mm3 if volume_mm3 else 0.0,
                "total_vessel_volume_mm3": total_vessel_volume_um3 / 1e9,
                "unconnected_vessel_count": len(component_volumes),
                "segment_count": int(len(in_region_segments)),
                "mean_diameter_um": (
                    float(
                        np.average(
                            in_region_segments["length_weighted_diameter_um"],
                            weights=in_region_segments["arc_length_um"],
                        )
                    )
                    if total_arc_length_um > 0
                    else None
                ),
                "mean_tortuosity": float(tortuosities.mean()) if not tortuosities.empty else None,
                "diameter_distribution_um": diameters.tolist(),
                "tortuosity_distribution": tortuosities.tolist(),
                "vessel_volume_distribution_um3": component_volumes,
            }
        )
    segments["region_acronym"] = segments["region_id"].map(
        lambda value: by_id.get(int(value), {}).get("acronym", "unmapped")
    )
    summary_path = directory / "region_summary.csv"
    segment_path = directory / "segment_summary.csv"
    summary_df = pd.DataFrame([{k: v for k, v in row.items() if not isinstance(v, list)} for row in summary])
    summary_df.to_csv(summary_path, index=False)
    segments.to_csv(segment_path, index=False)
    (directory / "region_summary.json").write_text(json.dumps(summary, indent=2))
    (directory / "segment_summary.json").write_text(segments.to_json(orient="records", indent=2))
    del atlas
    return {"summary": summary, "segments": segments.to_dict(orient="records")}
