import tempfile
import unittest
from pathlib import Path

from pipeline.xml_parser import parse_neurolucida


XML = b"""<?xml version="1.0"?>
<mbf version="4.0" xmlns="https://www.mbfbioscience.com/filespecification">
  <images><image><filename>ref.tif</filename><scale x="2" y="3"/>
    <coord x="1" y="2" z="3"/><zspacing z="-5" slices="20"/>
  </image></images>
  <vessel version="4" color="#00FF00"><nodes>
    <node id="7"><point x="1" y="-2" z="-3" d="4"/></node>
  </nodes><edges>
    <edge id="10"><point x="0" y="0" z="0" d="2"/><point x="3" y="4" z="0" d="4"/></edge>
    <edge id="11"><point x="3" y="4" z="0" d="6"/><point x="6" y="8" z="0" d="8"/></edge>
    <edge id="12"><point x="3" y="4" z="0" d="10"/><point x="3" y="8" z="0" d="12"/></edge>
  </edges><edgelists>
    <edgelist id="0" edge="10" sourcenode="-1" targetnode="7"/>
    <edgelist id="1" edge="11" sourcenode="7" targetnode="-1"/>
    <edgelist id="2" edge="12" sourcenode="7" targetnode="-1"/>
  </edgelists></vessel>
</mbf>"""


class NeurolucidaParserTests(unittest.TestCase):
    def test_namespace_header_branch_degree_and_physical_metrics(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sample.xml"
            path.write_bytes(XML)
            parsed = parse_neurolucida(path)

        self.assertEqual(parsed["header"]["filename"], "ref.tif")
        self.assertEqual(parsed["header"]["scale_xy"], [2.0, 3.0])
        self.assertEqual(parsed["header"]["origin_xyz"], [1.0, 2.0, 3.0])
        self.assertEqual(parsed["header"]["zspacing"], -5.0)
        self.assertEqual(parsed["nodes"][0]["degree"], 3)
        self.assertTrue(parsed["nodes"][0]["is_branch"])
        first = parsed["segments"][0]
        self.assertEqual(first["arc_length_um"], 5.0)
        self.assertEqual(first["chord_length_um"], 5.0)
        self.assertEqual(first["tortuosity"], 1.0)
        self.assertEqual(first["mean_diameter_um"], 3.0)
        self.assertEqual(first["midpoint_x"], 1.5)
        self.assertEqual(first["midpoint_y"], 2.0)

    def test_rejects_non_v4_schema(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sample.xml"
            path.write_bytes(XML.replace(b'version="4.0"', b'version="3.0"', 1))
            with self.assertRaisesRegex(ValueError, "version 4.0"):
                parse_neurolucida(path)


if __name__ == "__main__":
    unittest.main()
