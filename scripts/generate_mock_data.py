#!/usr/bin/env python3
"""Generate a small Neurolucida v4 tracing and matching synthetic TIFF volume."""

import argparse
from pathlib import Path
import xml.etree.ElementTree as ET

import numpy as np
import tifffile


NS = "https://www.mbfbioscience.com/filespecification"
ET.register_namespace("", NS)


def element(parent, name, attributes=None, text=None):
    child = ET.SubElement(parent, f"{{{NS}}}{name}", attributes or {})
    child.text = text
    return child


def add_edge(container, edge_id, coordinates):
    edge = element(container, "edge", {"id": str(edge_id)})
    for x, y, z, diameter in coordinates:
        element(
            edge,
            "point",
            {"x": str(x), "y": str(y), "z": str(z), "d": str(diameter)},
        )


def generate(output_dir):
    output_dir.mkdir(parents=True, exist_ok=True)
    root = ET.Element(
        f"{{{NS}}}mbf",
        {
            "version": "4.0",
            "appname": "Neurolucida 360",
            "appversion": "2025.1.2",
        },
    )
    element(root, "description")
    images = element(root, "images")
    image = element(images, "image")
    element(image, "filename", text="mock_reference.tiff")
    element(image, "scale", {"x": "10.0", "y": "10.0"})
    element(image, "coord", {"x": "0.0", "y": "0.0", "z": "0.0"})
    element(image, "zspacing", {"z": "-10.0", "slices": "16"})

    vessel = element(root, "vessel", {"version": "4", "color": "#00A060", "type": "directed", "class": "Mock branched vessel"})
    nodes = element(vessel, "nodes")
    for node_id, xyz in ((0, (150, -150, -70)), (1, (110, -150, -70)), (2, (190, -150, -70))):
        node = element(nodes, "node", {"id": str(node_id)})
        element(node, "point", {"x": str(xyz[0]), "y": str(xyz[1]), "z": str(xyz[2]), "d": "8.0"})
    edges = element(vessel, "edges")
    add_edge(edges, 0, [(80, -150, -70, 10), (110, -150, -70, 9), (150, -150, -70, 8)])
    add_edge(edges, 1, [(150, -150, -70, 8), (170, -150, -70, 7), (190, -150, -70, 6)])
    add_edge(edges, 2, [(150, -150, -70, 8), (150, -170, -70, 7), (150, -190, -70, 6)])
    edgelists = element(vessel, "edgelists")
    element(edgelists, "edgelist", {"id": "0", "edge": "0", "sourcenode": "-1", "targetnode": "0"})
    element(edgelists, "edgelist", {"id": "1", "edge": "1", "sourcenode": "0", "targetnode": "1"})
    element(edgelists, "edgelist", {"id": "2", "edge": "2", "sourcenode": "0", "targetnode": "2"})

    xml_path = output_dir / "mock_neurolucida.xml"
    ET.ElementTree(root).write(xml_path, encoding="utf-8", xml_declaration=True)

    z, y, x = np.indices((16, 32, 32))
    volume = np.clip(1200 - ((x - 16) ** 2 + (y - 16) ** 2 + (z - 8) ** 2) * 2, 0, 65535)
    volume = volume.astype(np.uint16)
    tif_path = output_dir / "mock_reference.tiff"
    tifffile.imwrite(tif_path, volume, photometric="minisblack")
    return xml_path, tif_path


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=Path("data"))
    args = parser.parse_args()
    xml_file, tiff_file = generate(args.output_dir)
    print(f"Generated {xml_file}")
    print(f"Generated {tiff_file}")
