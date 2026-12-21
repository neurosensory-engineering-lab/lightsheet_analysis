import io
import json
import struct
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import numpy as np
import tifffile

from app import app
import app as app_module
from pipeline.jpx_loader import read_jpx_metadata


XMP_UUID = bytes.fromhex("be7acfcb97a942e89c71999491e3afac")


def _box(box_type, payload):
    return struct.pack(">I4s", len(payload) + 8, box_type) + payload


def _sample_jpx(spacing_x=4.294680, spacing_y=4.292936, spacing_z=5.0):
    xmp = (
        f'<?xpacket?><x:xmpmeta>Info:SpacingX?{spacing_x}?'
        f'Info:SpacingY?{spacing_y}?Info:SpacingZ?{spacing_z}?</x:xmpmeta>'
    ).encode()
    return _box(b"uuid", XMP_UUID + xmp) + _box(b"jp2c", b"sample codestream")


def _wait_for_xml_qc(client, job_id):
    for _ in range(100):
        response = client.get(f"/jobs/{job_id}/qc/xml-on-jpx")
        if response.json["status"] != "running":
            return response.json
        time.sleep(0.01)
    raise AssertionError("Gate 1 QC did not finish in time.")


def _wait_for_registration_worker(job_id):
    worker = app_module._registration_workers.get(job_id)
    if worker is None:
        raise AssertionError("Registration worker was not started.")
    worker.join(timeout=5)
    if worker.is_alive():
        raise AssertionError("Registration preparation did not finish in time.")


class JpxMetadataTests(unittest.TestCase):
    def test_reads_uuid_xmp_spacing_and_returns_zyx_form(self):
        metadata = read_jpx_metadata(io.BytesIO(_sample_jpx()))
        self.assertEqual(metadata["voxel_spacing_xyz"], [4.29468, 4.292936, 5.0])
        self.assertEqual(metadata["voxel_sizes_zyx"], [5.0, 4.292936, 4.29468])
        self.assertEqual(metadata["codestream_count"], 1)

    def test_prefers_current_pixel_pitch_over_declared_source_spacing(self):
        xmp = (
            '<xmp:Image xmp:PixelWidth="26.841751" '
            'xmp:PixelHeight="26.830849" xmp:SpacingZ="5.000000"/>'
            "Info:SpacingX?4.294680?Info:SpacingY?4.292936?Info:SpacingZ?5.000000?"
        ).encode()
        data = _box(b"uuid", XMP_UUID + xmp) + _box(b"jp2c", b"sample codestream")

        metadata = read_jpx_metadata(io.BytesIO(data))

        self.assertEqual(
            metadata["voxel_spacing_xyz"],
            [26.841751, 26.830849, 5.0],
        )
        self.assertEqual(metadata["voxel_sizes_zyx"], [5.0, 26.830849, 26.841751])
        self.assertEqual(
            metadata["declared_spacing_xyz"],
            [4.29468, 4.292936, 5.0],
        )
        factors = metadata["downsampling_factor_xyz"]
        self.assertAlmostEqual(factors[0], 6.25, places=5)
        self.assertAlmostEqual(factors[1], 6.25, places=5)
        self.assertEqual(factors[2], 1.0)

    def test_metadata_endpoint_accepts_a_jpx_upload(self):
        app.config["TESTING"] = True
        response = app.test_client().post(
            "/jpx-metadata",
            data={"reference_file": (io.BytesIO(_sample_jpx()), "sample.jpx")},
            content_type="multipart/form-data",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["voxel_sizes_zyx"], [5.0, 4.292936, 4.29468])

    def test_registration_prefers_uploaded_jpx_and_uses_its_spacing_when_fields_are_blank(self):
        app.config["TESTING"] = True
        job_id = "a" * 32
        with tempfile.TemporaryDirectory() as temporary:
            job_root = Path(temporary)
            job_dir = job_root / job_id
            job_dir.mkdir()
            (job_dir / "job.json").write_text(json.dumps({
                "id": job_id,
                "header": {},
                "xml_on_jpx_qc": {"passes": True},
            }))
            reference_path = job_dir / "reference.jpx"
            reference_path.write_bytes(_sample_jpx(3.0, 2.0, 1.0))
            process = Mock()
            process.pid = 123
            process.wait.return_value = 0
            registration_input = job_dir / "brainreg_input.tiff"
            preprocessing_audit = {
                "raw_shape_zyx": [1380, 711, 400],
                "registration_shape_zyx": [276, 711, 400],
                "registration_axis_order": ["Y", "Z", "X"],
                "downsample_factors_zyx": [5, 1, 1],
                "atlas_resolution_zyx_um": [25.0, 25.0, 25.0],
                "registration_voxel_sizes_zyx_um": [25.0, 26.830849, 26.841751],
                "preprocessing": "streamed anti-aliased resampling to near atlas resolution",
            }
            with (
                patch.object(app_module, "JOB_ROOT", job_root),
                patch(
                    "pipeline.jpx_loader.convert_jpx_to_tiff",
                    return_value=job_dir / "reference_volume.tiff",
                ) as convert,
                patch(
                    "pipeline.registration.atlas_resolution_zyx",
                    return_value=(25.0, 25.0, 25.0),
                ),
                patch(
                    "pipeline.registration.prepare_registration_input",
                    return_value=(
                        registration_input,
                        (25.0, 26.830849, 26.841751),
                        preprocessing_audit,
                    ),
                ) as prepare,
                patch("pipeline.registration.start_brainreg", return_value=process) as start,
                patch(
                    "pipeline.registration.persist_brainreg_outputs",
                    return_value=["registered_atlas_original_orientation.tiff"],
                ),
            ):
                response = app.test_client().post(
                    f"/jobs/{job_id}/register",
                    data={
                        "reference_path": str(reference_path),
                        "reference_file": (io.BytesIO(_sample_jpx()), "sample.jpx"),
                        "voxel_z": "",
                        "voxel_y": "",
                        "voxel_x": "",
                        "orientation": "asl",
                        "slice_plane": "transverse",
                        "atlas": "allen_mouse_25um",
                    },
                    content_type="multipart/form-data",
                )
                self.assertEqual(response.status_code, 202)
                self.assertEqual(response.json["status"], "preparing")
                _wait_for_registration_worker(job_id)
                self.assertEqual(process.wait.call_count, 1)
                self.assertEqual(start.call_args.args[2], (25.0, 26.830849, 26.841751))
                self.assertEqual(prepare.call_args.kwargs["axis_order"], (1, 0, 2))
                self.assertTrue(
                    start.call_args.args[1].name.startswith("lightsheet-brainreg-")
                )
                self.assertEqual(convert.call_args.args[0], job_dir / "sample.jpx")
                self.assertEqual(start.call_args.args[0], registration_input)
                self.assertEqual(prepare.call_args.args[0], job_dir / "reference_volume.tiff")
                saved = json.loads((job_dir / "job.json").read_text())
                self.assertEqual(saved["registration_status"], "complete")
                self.assertEqual(
                    saved["registration_audit"]["brainreg_input_axis_order"],
                    ["Y", "Z", "X"],
                )
                self.assertEqual(saved["voxel_sizes"], [5.0, 4.292936, 4.29468])
                self.assertEqual(
                    saved["registration_voxel_sizes"], [25.0, 26.830849, 26.841751]
                )
            app_module._registration_processes.pop(job_id, None)
            app_module._registration_workers.pop(job_id, None)

    def test_registration_uses_existing_tiff_as_brainreg_input(self):
        app.config["TESTING"] = True
        job_id = "c" * 32
        with tempfile.TemporaryDirectory() as temporary:
            job_root = Path(temporary)
            job_dir = job_root / job_id
            job_dir.mkdir()
            (job_dir / "job.json").write_text(json.dumps({
                "id": job_id,
                "header": {},
                "xml_on_jpx_qc": {"passes": True},
            }))
            reference_path = job_dir / "reference.tiff"
            tifffile.imwrite(
                reference_path,
                np.ones((5, 10, 10), dtype=np.uint16),
                photometric="minisblack",
            )
            process = Mock()
            process.pid = 456
            process.wait.return_value = 0
            registration_input = job_dir / "brainreg_input.tiff"
            preprocessing_audit = {
                "raw_shape_zyx": [5, 10, 10],
                "registration_shape_zyx": [1, 10, 10],
                "registration_axis_order": ["Y", "Z", "X"],
                "downsample_factors_zyx": [5, 1, 1],
                "atlas_resolution_zyx_um": [25.0, 25.0, 25.0],
                "registration_voxel_sizes_zyx_um": [25.0, 26.830849, 26.841751],
                "preprocessing": "streamed anti-aliased resampling to near atlas resolution",
            }
            with (
                patch.object(app_module, "JOB_ROOT", job_root),
                patch(
                    "pipeline.registration.atlas_resolution_zyx",
                    return_value=(25.0, 25.0, 25.0),
                ),
                patch(
                    "pipeline.registration.prepare_registration_input",
                    return_value=(
                        registration_input,
                        (25.0, 26.830849, 26.841751),
                        preprocessing_audit,
                    ),
                ),
                patch("pipeline.registration.start_brainreg", return_value=process) as start,
                patch(
                    "pipeline.registration.persist_brainreg_outputs",
                    return_value=["registered_atlas_original_orientation.tiff"],
                ),
            ):
                response = app.test_client().post(
                    f"/jobs/{job_id}/register",
                    data={
                        "reference_path": str(reference_path),
                        "voxel_z": "5",
                        "voxel_y": "26.830849",
                        "voxel_x": "26.841751",
                        "orientation": "asl",
                        "atlas": "allen_mouse_25um",
                    },
                    content_type="multipart/form-data",
                )
                self.assertEqual(response.status_code, 202)
                self.assertEqual(response.json["status"], "preparing")
                _wait_for_registration_worker(job_id)
                self.assertEqual(start.call_args.args[0], registration_input)
                self.assertEqual(start.call_args.args[2], (25.0, 26.830849, 26.841751))
            app_module._registration_processes.pop(job_id, None)
            app_module._registration_workers.pop(job_id, None)

    def test_registration_reports_resolved_missing_output_directory(self):
        app.config["TESTING"] = True
        job_id = "b" * 32
        with tempfile.TemporaryDirectory() as temporary:
            job_root = Path(temporary)
            job_dir = job_root / job_id
            job_dir.mkdir()
            (job_dir / "job.json").write_text(json.dumps({"id": job_id, "header": {}}))
            missing_path = job_root / "missing-brainreg-output"
            with patch.object(app_module, "JOB_ROOT", job_root):
                response = app.test_client().post(
                    f"/jobs/{job_id}/register",
                    data={"registration_dir": str(missing_path)},
                    content_type="multipart/form-data",
                )
            self.assertEqual(response.status_code, 400)
            self.assertIn("not found on the Codespace server", response.json["error"])
            self.assertIn(str(missing_path), response.json["error"])

    def test_registration_status_explains_external_sigterm(self):
        app.config["TESTING"] = True
        job_id = "9" * 32
        with tempfile.TemporaryDirectory() as temporary:
            job_root = Path(temporary)
            job_dir = job_root / job_id
            registration_dir = job_dir / "brainreg"
            registration_dir.mkdir(parents=True)
            (job_dir / "job.json").write_text(json.dumps({
                "id": job_id,
                "header": {},
                "registration_dir": str(registration_dir),
                "registration_status": "running",
            }))
            process = Mock()
            process.poll.return_value = -15
            with patch.object(app_module, "JOB_ROOT", job_root):
                app_module._registration_processes[job_id] = process
                response = app.test_client().get(f"/jobs/{job_id}/status")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json["status"], "failed")
            self.assertEqual(response.json["registration_return_code"], -15)
            self.assertIn("SIGTERM", response.json["registration_error"])
            app_module._registration_processes.pop(job_id, None)

    def test_xml_on_jpx_qc_resolves_uploaded_reference_before_registration(self):
        app.config["TESTING"] = True
        job_id = "e" * 32
        with tempfile.TemporaryDirectory() as temporary:
            job_root = Path(temporary)
            job_dir = job_root / job_id
            job_dir.mkdir()
            (job_dir / "job.json").write_text(
                json.dumps({"id": job_id, "header": {"origin_xyz": [0, 0, 0]}})
            )
            result = {
                "passes_xml_gate": True,
                "points_in_volume_fraction": 1.0,
                "points_in_foreground_fraction": 1.0,
                "bbox_extent_ratio_xyz": [0.9, 0.9, 0.9],
                "export_path": str(job_dir / "brainreg" / "qc_xml_on_jpx.png"),
            }
            client = app.test_client()
            with (
                patch.object(app_module, "JOB_ROOT", job_root),
                patch("pipeline.qc.render_xml_on_jpx", return_value=result) as render,
            ):
                response = client.post(
                    f"/jobs/{job_id}/qc/xml-on-jpx",
                    data={
                        "settings": "{}",
                        "voxel_z": "5",
                        "voxel_y": "4",
                        "voxel_x": "4",
                        "reference_file": (io.BytesIO(b"tiff-content"), "sample.tiff"),
                    },
                    content_type="multipart/form-data",
                )
                self.assertEqual(response.status_code, 202)
                status = _wait_for_xml_qc(client, job_id)
            self.assertEqual(status["status"], "complete")
            self.assertTrue(render.call_args.args[0].is_file())
            self.assertEqual(render.call_args.args[0].name, "sample.tiff")
            saved = json.loads((job_dir / "job.json").read_text())
            self.assertEqual(saved["reference_source_name"], "sample.tiff")
            self.assertEqual(saved["xml_on_jpx_qc"]["passes"], True)

    def test_qc_image_is_served_before_registration_output_exists(self):
        app.config["TESTING"] = True
        job_id = "f" * 32
        with tempfile.TemporaryDirectory() as temporary:
            job_root = Path(temporary)
            job_dir = job_root / job_id
            qc_dir = job_dir / "brainreg"
            qc_dir.mkdir(parents=True)
            image_path = qc_dir / "qc_xml_on_jpx.png"
            image_path.write_bytes(b"png-content")
            (job_dir / "job.json").write_text(json.dumps({"id": job_id}))
            with patch.object(app_module, "JOB_ROOT", job_root):
                client = app.test_client()
                response = client.get(f"/jobs/{job_id}/qc-image/qc_xml_on_jpx.png")
                unknown = client.get(f"/jobs/{job_id}/qc-image/../job.json")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.data, b"png-content")
            self.assertEqual(unknown.status_code, 404)

    def test_atlas_qc_before_registration_explains_prerequisite(self):
        app.config["TESTING"] = True
        job_id = "d" * 32
        with tempfile.TemporaryDirectory() as temporary:
            job_root = Path(temporary)
            job_dir = job_root / job_id
            job_dir.mkdir()
            (job_dir / "job.json").write_text(
                json.dumps({"id": job_id, "registration_status": "not_started"})
            )
            with patch.object(app_module, "JOB_ROOT", job_root):
                response = app.test_client().post(
                    f"/jobs/{job_id}/qc/atlas-on-jpx",
                    json={"atlas_qc_passed": False},
                )
            self.assertEqual(response.status_code, 409)
            self.assertIn("Run Brainreg from the Registration step", response.json["error"])

    def test_atlas_qc_rejects_registration_without_raw_axis_mapping(self):
        app.config["TESTING"] = True
        job_id = "8" * 32
        with tempfile.TemporaryDirectory() as temporary:
            job_root = Path(temporary)
            job_dir = job_root / job_id
            registration_dir = job_dir / "brainreg"
            registration_dir.mkdir(parents=True)
            reference = job_dir / "reference.tiff"
            tifffile.imwrite(reference, np.zeros((2, 3, 4), dtype=np.uint16))
            tifffile.imwrite(
                registration_dir / "registered_atlas_original_orientation.tiff",
                np.zeros((2, 3, 4), dtype=np.uint16),
            )
            (job_dir / "job.json").write_text(
                json.dumps(
                    {
                        "id": job_id,
                        "registration_status": "complete",
                        "reference_path": str(reference),
                        "registration_dir": str(registration_dir),
                    }
                )
            )
            with patch.object(app_module, "JOB_ROOT", job_root):
                response = app.test_client().post(
                    f"/jobs/{job_id}/qc/atlas-on-jpx",
                    json={"atlas_qc_passed": False},
                )
        self.assertEqual(response.status_code, 400)
        self.assertIn("raw Z/Y/X order", response.json["error"])

    def test_xml_on_jpx_qc_resolves_workspace_reference_path_before_registration(self):
        app.config["TESTING"] = True
        job_id = "1" * 32
        with tempfile.TemporaryDirectory() as temporary:
            job_root = Path(temporary)
            job_dir = job_root / job_id
            job_dir.mkdir()
            workspace_reference = job_root / "workspace-reference.tiff"
            workspace_reference.write_bytes(b"tiff-content")
            (job_dir / "job.json").write_text(
                json.dumps({"id": job_id, "header": {"origin_xyz": [0, 0, 0]}})
            )
            result = {
                "passes_xml_gate": False,
                "points_in_volume_fraction": 0.2,
                "points_in_foreground_fraction": 0.2,
                "bbox_extent_ratio_xyz": [1.2, 1.0, 0.8],
                "export_path": str(job_dir / "brainreg" / "qc_xml_on_jpx.png"),
            }
            client = app.test_client()
            with (
                patch.object(app_module, "JOB_ROOT", job_root),
                patch("pipeline.qc.render_xml_on_jpx", return_value=result) as render,
            ):
                response = client.post(
                    f"/jobs/{job_id}/qc/xml-on-jpx",
                    data={
                        "settings": "{}",
                        "reference_path": str(workspace_reference),
                    },
                    content_type="multipart/form-data",
                )
                self.assertEqual(response.status_code, 202)
                status = _wait_for_xml_qc(client, job_id)
            self.assertEqual(status["status"], "complete")
            self.assertEqual(render.call_args.args[0], workspace_reference)
            saved = json.loads((job_dir / "job.json").read_text())
            self.assertEqual(saved["reference_path"], str(workspace_reference))


if __name__ == "__main__":
    unittest.main()
