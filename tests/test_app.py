import io
import unittest
import zipfile

from app import app
import app as app_module


XML = b"""<mbf><vessel color="#00FF00"><edges><edge>
<point x="0" y="0" z="0" d="1"/><point x="0" y="1" z="0" d="1"/>
</edge></edges></vessel></mbf>"""


class AppTests(unittest.TestCase):
    def setUp(self):
        app.config["TESTING"] = True
        self.client = app.test_client()

    def test_home_page_loads(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Neurolucida Vessel Mesh Exporter", response.data)
        self.assertIn(b"Gate 1: XML vessels on raw JPX", response.data)
        self.assertIn(b"Gate 2: Atlas on raw JPX", response.data)
        self.assertIn(b'tracing-file-selected', response.data)
        self.assertIn(b'reference-file-selected', response.data)
        self.assertIn(b"Advanced alignment settings", response.data)
        self.assertIn(b"Show alignment pictures again", response.data)
        self.assertIn(b'id="qc-reference-warning"', response.data)
        self.assertIn(b'id="registration-status"', response.data)
        self.assertIn(b'id="quantify-status"', response.data)
        self.assertIn(b'id="wizard-stepper"', response.data)
        self.assertIn(b'data-wizard-step="4"', response.data)

    def test_reference_filename_mismatch_is_reported_without_blocking(self):
        warning = app_module._reference_warning(
            "Fisher_Brain2_4x_downsampled.jpx",
            "brain2_smaller_3D_reference_volume.jpx",
        )
        self.assertIn("Confirm both files refer to the same brain and crop", warning)
        self.assertIsNone(
            app_module._reference_warning("same.jpx", "same.jpx")
        )

    def test_conversion_downloads_obj_and_mtl(self):
        response = self.client.post(
            "/convert",
            data={
                "xml_file": (io.BytesIO(XML), "sample.xml"),
                "radial_segments": "6",
            },
            content_type="multipart/form-data",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, "application/zip")
        with zipfile.ZipFile(io.BytesIO(response.data)) as archive:
            self.assertEqual(archive.namelist(), ["sample.obj", "vessels.mtl"])
            self.assertIn(b"mtllib vessels.mtl", archive.read("sample.obj"))
            self.assertIn(b"newmtl vessel_0001", archive.read("vessels.mtl"))

    def test_rejects_non_xml_upload(self):
        response = self.client.post(
            "/convert",
            data={"xml_file": (io.BytesIO(b"not xml"), "sample.txt")},
            content_type="multipart/form-data",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn(b"must have an .xml extension", response.data)


if __name__ == "__main__":
    unittest.main()
