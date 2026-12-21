import base64
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd
import tifffile
from PIL import Image

from pipeline.qc import (
    _foreground_mask,
    render_atlas_on_jpx,
    render_qc,
    render_xml_on_jpx,
)


class QcTests(unittest.TestCase):
    def test_uint16_foreground_threshold_matches_percentile(self):
        volume = np.array([0, 0, 4, 8, 12, 16, 20, 24], dtype=np.uint16).reshape(2, 2, 2)
        expected = volume > np.percentile(volume, 20)
        np.testing.assert_array_equal(_foreground_mask(volume), expected)

    def test_default_views_are_centered_on_tracing_points(self):
        points = pd.DataFrame(
            {
                "x": [2.0, 4.0],
                "y": [-2.0, -4.0],
                "z": [-3.0, -5.0],
                "diameter": [1.0, 1.0],
            }
        )
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            registration = root / "registration"
            registration.mkdir()
            reference = root / "reference.tiff"
            tifffile.imwrite(reference, np.zeros((8, 8, 8), dtype=np.uint8))
            labels = np.ones((8, 8, 8), dtype=np.uint8)
            labels[:, :, 4:] = 2
            tifffile.imwrite(
                registration / "registered_atlas_original_orientation.tiff",
                labels,
            )
            with patch("pipeline.qc.pd.read_parquet", return_value=points):
                result = render_qc(
                    reference,
                    registration,
                    root / "points.parquet",
                    {"origin_xyz": [0.0, 0.0, 0.0]},
                    [1.0, 1.0, 1.0],
                    {},
                )

        self.assertEqual(result["slices"], {"z": 4, "y": 3, "x": 3})
        self.assertEqual(result["in_bounds_count"], 2)
        self.assertEqual(result["coordinate_extent_um_xyz"], [2.0, 2.0, 2.0])

    def test_qc_uses_registered_sample_orientation_not_brainreg_boundaries(self):
        points = pd.DataFrame(
            {
                "x": [2.0, 4.0],
                "y": [-2.0, -4.0],
                "z": [-3.0, -5.0],
                "diameter": [1.0, 1.0],
            }
        )
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            registration = root / "registration"
            registration.mkdir()
            reference = root / "reference.tiff"
            tifffile.imwrite(reference, np.zeros((5, 10, 10), dtype=np.uint8))
            atlas_labels = np.ones((5, 10, 10), dtype=np.uint8)
            atlas_labels[:, :, 5:] = 2
            tifffile.imwrite(
                registration / "registered_atlas_original_orientation.tiff",
                atlas_labels,
            )
            atlas_orientation_boundaries = np.zeros_like(atlas_labels)
            atlas_orientation_boundaries[:, :, 0] = 1
            tifffile.imwrite(
                registration / "boundaries.tiff",
                atlas_orientation_boundaries,
            )
            with patch("pipeline.qc.pd.read_parquet", return_value=points):
                result = render_qc(
                    reference,
                    registration,
                    root / "points.parquet",
                    {"origin_xyz": [0.0, 0.0, 0.0]},
                    [1.0, 1.0, 1.0],
                    {"slice_z": 0, "slice_y": 0, "slice_x": 0},
                )

        encoded = result["views"]["xy"]["image"].split(",", 1)[1]
        image = np.asarray(Image.open(io.BytesIO(base64.b64decode(encoded))))
        red_pixels = np.all(image == [255, 65, 60], axis=2)
        self.assertTrue(red_pixels[:, 4:6].any())
        self.assertFalse(red_pixels[:, 0].any())

    def test_xml_on_jpx_gate_is_separate_from_atlas(self):
        points = pd.DataFrame(
            {
                "x": [2.0, 4.0],
                "y": [-2.0, -4.0],
                "z": [-3.0, -5.0],
                "diameter": [1.0, 1.0],
            }
        )
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            reference = root / "reference.tiff"
            volume = np.zeros((8, 8, 8), dtype=np.uint16)
            volume[1:7, 2:7, 3:8] = 100
            tifffile.imwrite(reference, volume)
            points_path = root / "points.parquet"
            points.to_parquet(points_path)
            result = render_xml_on_jpx(
                reference,
                points_path,
                {"origin_xyz": [0.0, 0.0, 0.0]},
                [1.0, 1.0, 1.0],
                {},
                root / "qc_xml_on_jpx.png",
            )
            self.assertTrue((root / "qc_xml_on_jpx.png").is_file())
            self.assertIn("passes_xml_gate", result)
            self.assertIn("bbox_extent_ratio_xyz", result)
            self.assertEqual(result["tissue_extent_voxels_xyz"], [4.0, 4.0, 5.0])

    def test_atlas_on_jpx_gate_exports_separate_three_plane_qc(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            registration = root / "registration"
            registration.mkdir()
            reference = root / "reference.tiff"
            tifffile.imwrite(reference, np.ones((5, 10, 10), dtype=np.uint16) * 100)
            tifffile.imwrite(
                registration / "registered_atlas_original_orientation.tiff",
                np.ones((5, 10, 10), dtype=np.uint32),
            )
            result = render_atlas_on_jpx(
                reference,
                registration,
                root / "qc_atlas_on_jpx.png",
            )
            self.assertTrue((root / "qc_atlas_on_jpx.png").is_file())
            self.assertEqual(set(result["views"]), {"xy", "xz", "yz"})


if __name__ == "__main__":
    unittest.main()
