import math
from pathlib import Path

from lxml import etree


NAMESPACE = "https://www.mbfbioscience.com/filespecification"


def _local_children(element, name):
    return [child for child in element if etree.QName(child).localname == name]


def _first_child(element, name):
    return next((child for child in element if etree.QName(child).localname == name), None)


def _finite_attributes(element, names, context):
    try:
        values = [float(element.get(name)) for name in names]
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{context} is missing a numeric attribute ({', '.join(names)}).") from exc
    if not all(math.isfinite(value) for value in values):
        raise ValueError(f"{context} contains a non-finite value.")
    return values


def _point(element, context):
    x, y, z, diameter = _finite_attributes(element, ("x", "y", "z", "d"), context)
    if diameter <= 0:
        raise ValueError(f"{context} has a non-positive diameter.")
    return x, y, z, diameter


def _arc_midpoint(points):
    target = sum(
        math.dist(left[:3], right[:3]) for left, right in zip(points, points[1:])
    ) / 2.0
    walked = 0.0
    for left, right in zip(points, points[1:]):
        length = math.dist(left[:3], right[:3])
        if walked + length >= target and length:
            fraction = (target - walked) / length
            return tuple(left[i] + fraction * (right[i] - left[i]) for i in range(3))
        walked += length
    return tuple(points[0][i] for i in range(3))


def parse_neurolucida(xml_path, job_directory=None):
    """Parse Neurolucida 360 v4 XML into physical-space points, nodes, and segments."""
    xml_path = Path(xml_path)
    try:
        parser = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=True)
        root = etree.parse(str(xml_path), parser).getroot()
    except (OSError, etree.XMLSyntaxError) as exc:
        raise ValueError(f"Could not parse Neurolucida XML: {exc}") from exc

    if root.get("version") != "4.0":
        raise ValueError(f"Expected Neurolucida XML version 4.0, found {root.get('version')!r}.")

    images = next((el for el in root.iter() if etree.QName(el).localname == "images"), None)
    image = _first_child(images, "image") if images is not None else None
    header = {}
    if image is not None:
        filename_el = _first_child(image, "filename")
        scale_el = _first_child(image, "scale")
        coord_el = _first_child(image, "coord")
        spacing_el = _first_child(image, "zspacing")
        header["filename"] = filename_el.text if filename_el is not None else ""
        header["scale_xy"] = _finite_attributes(scale_el, ("x", "y"), "Image scale") if scale_el is not None else None
        header["origin_xyz"] = _finite_attributes(coord_el, ("x", "y", "z"), "Image coordinate") if coord_el is not None else [0.0, 0.0, 0.0]
        header["zspacing"] = _finite_attributes(spacing_el, ("z",), "Image z-spacing")[0] if spacing_el is not None else None
        header["slices"] = int(spacing_el.get("slices")) if spacing_el is not None and spacing_el.get("slices") else None
    else:
        header = {
            "filename": "",
            "scale_xy": None,
            "origin_xyz": [0.0, 0.0, 0.0],
            "zspacing": None,
            "slices": None,
        }

    segment_rows, node_rows, point_rows = [], [], []
    vessel_number = 0
    for vessel in (el for el in root.iter() if etree.QName(el).localname == "vessel"):
        vessel_number += 1
        vessel_id = str(vessel_number)
        edges_container = _first_child(vessel, "edges")
        nodes_container = _first_child(vessel, "nodes")
        edge_elements = _local_children(edges_container, "edge") if edges_container is not None else []
        node_elements = _local_children(nodes_container, "node") if nodes_container is not None else []
        node_coordinates = {}
        degree = {}
        for node in node_elements:
            node_id = str(node.get("id", ""))
            point_element = _first_child(node, "point")
            if not node_id or point_element is None:
                raise ValueError(f"Vessel {vessel_id} contains a node without an id or point.")
            coords = _point(point_element, f"Vessel {vessel_id} node {node_id}")
            node_coordinates[node_id] = coords
            degree[node_id] = 0

        edgelists_container = _first_child(vessel, "edgelists")
        edge_connections = {}
        if edgelists_container is not None:
            for edgelist in _local_children(edgelists_container, "edgelist"):
                edge_id = str(edgelist.get("edge", ""))
                source = str(edgelist.get("sourcenode", "-1"))
                target = str(edgelist.get("targetnode", "-1"))
                edge_connections.setdefault(edge_id, []).append((source, target))
                for node_id in (source, target):
                    if node_id != "-1" and node_id in degree:
                        degree[node_id] += 1
        for node_id, coords in node_coordinates.items():
            node_rows.append(
                {
                    "vessel_id": vessel_id,
                    "node_id": node_id,
                    "x": coords[0],
                    "y": coords[1],
                    "z": coords[2],
                    "diameter": coords[3],
                    "degree": degree[node_id],
                    "is_branch": degree[node_id] >= 3,
                }
            )

        for edge in edge_elements:
            edge_id = str(edge.get("id", ""))
            raw_points = _local_children(edge, "point")
            points = [
                _point(point, f"Vessel {vessel_id} edge {edge_id} point {index}")
                for index, point in enumerate(raw_points, start=1)
            ]
            if len(points) < 2:
                continue
            arc_length = sum(
                math.dist(left[:3], right[:3]) for left, right in zip(points, points[1:])
            )
            chord_length = math.dist(points[0][:3], points[-1][:3])
            midpoint = _arc_midpoint(points)
            connections = edge_connections.get(edge_id, [("-1", "-1")])
            branch_nodes = {
                node_id
                for pair in connections
                for node_id in pair
                if node_id != "-1" and degree.get(node_id, 0) >= 3
            }
            segment_rows.append(
                {
                    "vessel_id": vessel_id,
                    "edge_id": edge_id,
                    "arc_length_um": arc_length,
                    "chord_length_um": chord_length,
                    "tortuosity": arc_length / chord_length if chord_length else float("nan"),
                    "mean_diameter_um": sum(point[3] for point in points) / len(points),
                    "min_diameter_um": min(point[3] for point in points),
                    "max_diameter_um": max(point[3] for point in points),
                    "midpoint_x": midpoint[0],
                    "midpoint_y": midpoint[1],
                    "midpoint_z": midpoint[2],
                    "source_node": connections[0][0],
                    "target_node": connections[0][1],
                    "branch_node_ids": sorted(branch_nodes),
                    "point_count": len(points),
                }
            )
            for point_index, point in enumerate(points):
                point_rows.append(
                    {
                        "vessel_id": vessel_id,
                        "edge_id": edge_id,
                        "point_index": point_index,
                        "x": point[0],
                        "y": point[1],
                        "z": point[2],
                        "diameter": point[3],
                    }
                )

    if not segment_rows:
        raise ValueError("No Neurolucida vessel edges with at least two points were found.")

    if job_directory is not None:
        import pandas as pd

        directory = Path(job_directory)
        directory.mkdir(parents=True, exist_ok=True)
        pd.DataFrame(segment_rows).to_parquet(directory / "parsed_edges.parquet", index=False)
        pd.DataFrame(node_rows).to_parquet(directory / "parsed_nodes.parquet", index=False)
        pd.DataFrame(point_rows).to_parquet(directory / "vessel_points.parquet", index=False)

    return {"header": header, "segments": segment_rows, "nodes": node_rows, "points": point_rows}
