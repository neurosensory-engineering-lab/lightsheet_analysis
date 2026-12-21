import base64
import io
import tempfile
import unittest
from collections import UserDict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pandas as pd
import tifffile
from PIL import Image

from pipeline.qc import (
    atlas_grid_voxel_sizes_zyx,
    render_qc,
    transform_points,
    transform_points_to_atlas,
)
from pipeline.quantify import (
    _atlas_hierarchy,
    _connected_component_volumes,
    quantify_regions,
)
from pipeline.visualization import build_scene
from pipeline.xml_parser import parse_neurolucida
from tests.test_xml_parser import XML


class CoordinateAndQuantificationTests(unittest.TestCase):
    def test_brain_globe_structure_mapping_rolls_up_descendants(self):
        structures = UserDict(
            {
                1: UserDict(
                    {
                        "id": 1,
                        "acronym": "HPF",
                        "name": "Hippocampal formation",
                        "parent_structure_id": None,
                    }
                ),
                2: UserDict(
                    {
                        "id": 2,
                        "acronym": "CA1",
                        "name": "Field CA1",
                        "parent_structure_id": 1,
                    }
                ),
            }
        )
        with patch(
            "brainglobe_atlasapi.BrainGlobeAtlas",
            return_value=SimpleNamespace(structures=structures),
        ):
            _, by_id, by_acronym, descendants = _atlas_hierarchy("allen_mouse_25um")
        self.assertEqual(by_acronym["CA1"], 2)
        self.assertEqual(descendants(by_acronym["HPF"]), {1, 2})
        self.assertEqual(by_id[2]["name"], "Field CA1")

    def test_atlas_hierarchy_does_not_eagerly_load_region_meshes(self):
        class LazyStructure(UserDict):
            def __getitem__(self, key):
                if key == "mesh":
                    raise AssertionError("Atlas region meshes should stay lazy.")
                return super().__getitem__(key)

        structures = UserDict(
            {
                1: LazyStructure(
                    id=1,
                    acronym="HPF",
                    name="Hippocampal formation",
                    structure_id_path=[997, 1],
                ),
                2: LazyStructure(
                    id=2,
                    acronym="CA1",
                    name="Field CA1",
                    structure_id_path=[997, 1, 2],
                ),
            }
        )
        with patch(
            "brainglobe_atlasapi.BrainGlobeAtlas",
            return_value=SimpleNamespace(structures=structures),
        ):
            _, _, by_acronym, descendants = _atlas_hierarchy("allen_mouse_25um")
        self.assertEqual(descendants(by_acronym["HPF"]), {1, 2})

    def test_default_and_flipped_sample_to_voxel_transform(self):
        points = pd.DataFrame([{"x": 10.0, "y": -20.0, "z": -30.0}])
        default = transform_points(points, [10, 10, 10], [0, 0, 0], (5, 10, 10), {})
        flipped = transform_points(
            points, [10, 10, 10], [0, 0, 0], (5, 10, 10), {"flip_x": True}
        )
        np.testing.assert_allclose(default[0], [1, 2, 3])
        np.testing.assert_allclose(flipped[0], [8, 2, 3])

    def test_explicit_axis_mapping_rejects_duplicate_sources(self):
        points = pd.DataFrame([{"x": 10.0, "y": -20.0, "z": -30.0}])
        mapped = transform_points(
            points,
            [10, 10, 10],
            [0, 0, 0],
            (5, 10, 10),
            {"axis_x": "z", "axis_y": "y", "axis_z": "x"},
        )
        np.testing.assert_allclose(mapped[0], [-3, 2, -1])
        with self.assertRaisesRegex(ValueError, "three distinct"):
            transform_points(
                points,
                [10, 10, 10],
                [0, 0, 0],
                (5, 10, 10),
                {"axis_x": "x", "axis_y": "x", "axis_z": "z"},
            )

    def test_registered_atlas_grid_uses_its_actual_physical_spacing(self):
        sizes = atlas_grid_voxel_sizes_zyx(
            [5.0, 4.292936, 4.29468],
            (1380, 711, 400),
            (276, 122, 69),
        )
        np.testing.assert_allclose(sizes, [25.0, 25.019, 24.897], atol=0.001)
        point = pd.DataFrame([{"x": 500.0, "y": -500.0, "z": -500.0}])
        mapped = transform_points_to_atlas(
            point,
            [5.0, 4.292936, 4.29468],
            [0, 0, 0],
            (1380, 711, 400),
            (276, 122, 69),
            {},
            sizes,
        )
        np.testing.assert_allclose(mapped[0], [19.669, 19.571, 19.6], atol=0.001)

    def test_region_volume_and_densities_use_sample_voxel_space(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            job_dir, registration_dir = root / "job", root / "registration"
            job_dir.mkdir()
            registration_dir.mkdir()
            xml_path = root / "sample.xml"
            xml_path.write_bytes(XML)
            parsed = parse_neurolucida(xml_path, job_dir)
            tifffile.imwrite(
                registration_dir / "registered_atlas_original_orientation.tiff",
                np.ones((5, 10, 10), dtype=np.uint16),
            )
            structures = {
                1: {"id": 1, "acronym": "HPF", "name": "Hippocampal formation"}
            }
            with patch(
                "pipeline.quantify._atlas_hierarchy",
                return_value=(None, structures, {"HPF": 1}, lambda region_id: {region_id}),
            ):
                result = quantify_regions(
                    registration_dir,
                    job_dir,
                    parsed["header"],
                    [10, 10, 10],
                    {},
                    ["HPF"],
                    "allen_mouse_25um",
                )
        row = result["summary"][0]
        self.assertAlmostEqual(row["region_volume_mm3"], 0.0005)
        self.assertEqual(row["branch_count"], 1)
        self.assertAlmostEqual(row["branch_density_per_mm3"], 2000.0)
        self.assertAlmostEqual(row["total_vessel_length_mm"], 0.005)
        self.assertAlmostEqual(row["vessel_length_density_mm_per_mm3"], 10.0)
        self.assertAlmostEqual(row["mean_diameter_um"], 3.0)
        self.assertEqual(row["unconnected_vessel_count"], 1)
        self.assertEqual(len(row["vessel_volume_distribution_um3"]), 1)
        expected_volume_um3 = np.pi / 12 * 5 * (2**2 + 2 * 4 + 4**2)
        self.assertAlmostEqual(
            row["total_vessel_volume_mm3"], expected_volume_um3 / 1e9
        )

    def test_unconnected_vessel_components_use_shared_junction_nodes(self):
        segments = pd.DataFrame(
            [
                {"vessel_id": "1", "source_node": "-1", "target_node": "7", "vessel_volume_um3": 2.0},
                {"vessel_id": "1", "source_node": "7", "target_node": "-1", "vessel_volume_um3": 3.0},
                {"vessel_id": "1", "source_node": "-1", "target_node": "-1", "vessel_volume_um3": 5.0},
                {"vessel_id": "2", "source_node": "-1", "target_node": "-1", "vessel_volume_um3": 7.0},
            ]
        )
        self.assertEqual(sorted(_connected_component_volumes(segments)), [5.0, 5.0, 7.0])

    def test_quantification_rejects_tracings_outside_registered_volume(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            job_dir, registration_dir = root / "job", root / "registration"
            job_dir.mkdir()
            registration_dir.mkdir()
            xml_path = root / "sample.xml"
            xml_path.write_bytes(XML)
            parsed = parse_neurolucida(xml_path, job_dir)
            tifffile.imwrite(
                registration_dir / "registered_atlas_original_orientation.tiff",
                np.ones((5, 10, 10), dtype=np.uint16),
            )
            structures = {
                1: {"id": 1, "acronym": "HPF", "name": "Hippocampal formation"}
            }
            header = {**parsed["header"], "origin_xyz": [10000, 10000, 10000]}
            with patch(
                "pipeline.quantify._atlas_hierarchy",
                return_value=(None, structures, {"HPF": 1}, lambda region_id: {region_id}),
            ):
                with self.assertRaisesRegex(ValueError, "No vessel segment midpoints"):
                    quantify_regions(
                        registration_dir,
                        job_dir,
                        header,
                        [10, 10, 10],
                        {},
                        ["HPF"],
                        "allen_mouse_25um",
                    )

    def test_qc_renders_orthogonal_images_with_boundary_overlays(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            job_dir, registration_dir = root / "job", root / "registration"
            job_dir.mkdir()
            registration_dir.mkdir()
            xml_path = root / "sample.xml"
            xml_path.write_bytes(XML)
            parsed = parse_neurolucida(xml_path, job_dir)
            reference = np.arange(500, dtype=np.uint16).reshape((5, 10, 10))
            atlas = np.ones_like(reference)
            atlas[:, :, 5:] = 2
            tifffile.imwrite(root / "reference.tiff", reference)
            tifffile.imwrite(
                registration_dir / "registered_atlas_original_orientation.tiff",
                atlas,
            )
            qc = render_qc(
                root / "reference.tiff",
                registration_dir,
                job_dir / "vessel_points.parquet",
                parsed["header"],
                [10, 10, 10],
                {"slice_z": 0, "slice_y": 0, "slice_x": 0},
            )
        self.assertEqual(set(qc["views"]), {"xy", "xz", "yz"})
        self.assertTrue(qc["views"]["xy"]["image"].startswith("data:image/png;base64,"))
        self.assertEqual(qc["point_count"], 6)
        self.assertEqual(qc["slices"], {"z": 0, "y": 0, "x": 0})

    def test_qc_resamples_atlas_boundaries_to_reference_volume_grid(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            job_dir, registration_dir = root / "job", root / "registration"
            job_dir.mkdir()
            registration_dir.mkdir()
            xml_path = root / "sample.xml"
            xml_path.write_bytes(XML)
            parsed = parse_neurolucida(xml_path, job_dir)
            tifffile.imwrite(root / "reference.tiff", np.zeros((10, 20, 20), dtype=np.uint16))
            tifffile.imwrite(
                registration_dir / "registered_atlas_original_orientation.tiff",
                np.ones((5, 10, 10), dtype=np.uint16),
            )
            result = render_qc(
                root / "reference.tiff",
                registration_dir,
                job_dir / "vessel_points.parquet",
                parsed["header"],
                [10, 10, 10],
                {},
            )
        self.assertEqual(result["shape_zyx"], (10, 20, 20))

    def test_qc_derives_boundary_overlay_from_registered_atlas_when_missing(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            job_dir, registration_dir = root / "job", root / "registration"
            job_dir.mkdir()
            registration_dir.mkdir()
            xml_path = root / "sample.xml"
            xml_path.write_bytes(XML)
            parsed = parse_neurolucida(xml_path, job_dir)
            reference = np.arange(500, dtype=np.uint16).reshape((5, 10, 10))
            atlas = np.ones_like(reference)
            atlas[:, :, 5:] = 2
            tifffile.imwrite(root / "reference.tiff", reference)
            tifffile.imwrite(
                registration_dir / "registered_atlas_original_orientation.tiff", atlas
            )
            qc = render_qc(
                root / "reference.tiff",
                registration_dir,
                job_dir / "vessel_points.parquet",
                parsed["header"],
                [10, 10, 10],
                {"slice_z": 0, "slice_y": 0, "slice_x": 0},
            )
        png = base64.b64decode(qc["views"]["xy"]["image"].split(",", 1)[1])
        image = np.asarray(Image.open(io.BytesIO(png)))
        self.assertTrue(np.any(np.all(image == [255, 65, 60], axis=2)))

    def test_3d_scene_contains_brain_shell_vessels_and_atlas_regions(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            job_dir, registration_dir = root / "job", root / "registration"
            job_dir.mkdir()
            registration_dir.mkdir()
            xml_path = root / "sample.xml"
            xml_path.write_bytes(XML)
            parsed = parse_neurolucida(xml_path, job_dir)
            labels = np.zeros((8, 12, 12), dtype=np.uint16)
            labels[1:7, 1:11, 1:11] = 1
            tifffile.imwrite(
                registration_dir / "registered_atlas_original_orientation.tiff", labels
            )
            structures = {
                1: {"id": 1, "acronym": "HPF", "name": "Hippocampal formation"}
            }
            with patch(
                "pipeline.visualization._atlas_hierarchy",
                return_value=(None, structures, {"HPF": 1}, lambda region_id: {region_id}),
            ):
                scene = build_scene(
                    registration_dir,
                    job_dir,
                    parsed["header"],
                    [1, 1, 1],
                    "allen_mouse_25um",
                    {},
                )
        self.assertEqual(scene["shape_zyx"], [8, 12, 12])
        self.assertGreater(len(scene["mesh"]["i"]), 0)
        self.assertEqual(scene["regions"][0]["acronym"], "HPF")
        self.assertGreater(scene["vessels"]["point_count"], 0)


if __name__ == "__main__":
    unittest.main()
