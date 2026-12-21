import math
import re
import struct
from pathlib import Path

import numpy as np


_SUPERBOXES = {b"asoc", b"jp2h", b"res ", b"uinf", b"comp", b"jpxh", b"jpch", b"jplh", b"ftbl"}


def _boxes(data, start=0, end=None):
    end = len(data) if end is None else end
    offset = start
    while offset + 8 <= end:
        length, box_type = struct.unpack_from(">I4s", data, offset)
        header_size = 8
        if length == 1:
            if offset + 16 > end:
                raise ValueError("Truncated JPX extended box header.")
            length = struct.unpack_from(">Q", data, offset + 8)[0]
            header_size = 16
        elif length == 0:
            length = end - offset
        if length < header_size or offset + length > end:
            raise ValueError(f"Invalid JPX box length for {box_type!r} at byte {offset}.")
        payload_start, box_end = offset + header_size, offset + length
        yield box_type, payload_start, box_end
        offset = box_end
    if offset != end:
        raise ValueError("JPX box structure ends with an incomplete header.")


def _extract_boxes(data, start=0, end=None):
    codestreams, xml_boxes = [], []
    for box_type, payload_start, box_end in _boxes(data, start, end):
        if box_type == b"jp2c":
            codestreams.append(data[payload_start:box_end])
        elif box_type == b"xml ":
            xml_boxes.append(data[payload_start:box_end])
        elif box_type in _SUPERBOXES:
            nested, nested_xml = _extract_boxes(data, payload_start, box_end)
            codestreams.extend(nested)
            xml_boxes.extend(nested_xml)
    return codestreams, xml_boxes


def _extract_metadata_boxes(data, start=0, end=None):
    end = len(data) if end is None else end
    codestream_count = 0
    xml_boxes, uuid_boxes = [], []
    for box_type, payload_start, box_end in _boxes(data, start, end):
        if box_type == b"jp2c":
            codestream_count += 1
        elif box_type == b"xml ":
            xml_boxes.append(data[payload_start:box_end])
        elif box_type == b"uuid" and box_end - payload_start > 16:
            uuid_boxes.append(data[payload_start + 16:box_end])
        elif box_type in _SUPERBOXES:
            count, nested_xml, nested_uuid = _extract_metadata_boxes(
                data, payload_start, box_end
            )
            codestream_count += count
            xml_boxes.extend(nested_xml)
            uuid_boxes.extend(nested_uuid)
    return codestream_count, xml_boxes, uuid_boxes


def _spacing_from_payloads(xml_boxes, uuid_boxes):
    texts = [
        payload.decode("utf-8", errors="ignore")
        for payload in (*uuid_boxes, *xml_boxes)
    ]
    for text in texts:
        info_values = []
        for axis in "XYZ":
            match = re.search(
                rf"Info:Spacing{axis}\W*([+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)",
                text,
                re.IGNORECASE,
            )
            if not match:
                info_values = []
                break
            info_values.append(float(match.group(1)))
        if info_values and all(math.isfinite(value) and value > 0 for value in info_values):
            return tuple(info_values)

    for text in texts:
        spacing = _spacing_from_xml([text.encode("utf-8")])
        if spacing and all(math.isfinite(value) and value > 0 for value in spacing):
            return spacing

    attributes = {}
    for text in texts:
        for axis, name in (("x", "SpacingX"), ("y", "SpacingY"), ("z", "SpacingZ")):
            match = re.search(
                rf"(?<![A-Za-z]){name}\s*=\s*[\"']([0-9.eE+-]+)[\"']",
                text,
                re.IGNORECASE,
            )
            if match:
                attributes[axis] = float(match.group(1))
    if len(attributes) == 3 and all(
        math.isfinite(value) and value > 0 for value in attributes.values()
    ):
        return attributes["x"], attributes["y"], attributes["z"]
    return None


def _pixel_spacing_from_payloads(xml_boxes, uuid_boxes):
    texts = [
        payload.decode("utf-8", errors="ignore")
        for payload in (*uuid_boxes, *xml_boxes)
    ]
    attributes = {
        "x": "PixelWidth",
        "y": "PixelHeight",
        "z": "SpacingZ",
    }
    for text in texts:
        spacing = {}
        for axis, name in attributes.items():
            match = re.search(
                rf"(?<![A-Za-z])(?:[A-Za-z_][A-Za-z0-9_.-]*:)?{name}"
                rf"\s*=\s*[\"']([0-9.eE+-]+)[\"']",
                text,
                re.IGNORECASE,
            )
            if match:
                spacing[axis] = float(match.group(1))
        if len(spacing) == 3 and all(
            math.isfinite(value) and value > 0 for value in spacing.values()
        ):
            return spacing["x"], spacing["y"], spacing["z"]
    return None


def _spacing_from_xml(xml_boxes):
    for raw in xml_boxes:
        text = raw.decode("utf-8", errors="ignore")
        patterns = (
            r'(?:voxel[_ -]?spacing|spacing)[^>]{0,200}?(?:x|X)\s*=\s*["\']([0-9.eE+-]+)["\'][^>]{0,100}?(?:y|Y)\s*=\s*["\']([0-9.eE+-]+)["\'][^>]{0,100}?(?:z|Z)\s*=\s*["\']([0-9.eE+-]+)["\']',
            r'(?:voxel[_ -]?spacing|spacing)\s*[:=]\s*([0-9.eE+-]+)[, x]+([0-9.eE+-]+)[, x]+([0-9.eE+-]+)',
        )
        for pattern in patterns:
            match = re.search(pattern, text, re.IGNORECASE)
            if match:
                return tuple(float(value) for value in match.groups())
    return None


def read_jpx_metadata(source):
    """Read JPX spacing and slice-count metadata without decoding image planes."""
    if hasattr(source, "read"):
        raw = source.read()
        name = getattr(source, "filename", "uploaded.jpx")
    elif isinstance(source, (bytes, bytearray)):
        raw = bytes(source)
        name = "uploaded.jpx"
    else:
        path = Path(source)
        raw = path.read_bytes()
        name = path.name
    try:
        codestream_count, xml_boxes, uuid_boxes = _extract_metadata_boxes(raw)
    except ValueError as exc:
        raise ValueError(f"Could not parse JPX box structure in {name}: {exc}") from exc
    if codestream_count == 0:
        raise ValueError(f"No JPEG 2000 codestream (jp2c) boxes were found in {name}.")
    declared_spacing_xyz = _spacing_from_payloads(xml_boxes, uuid_boxes)
    pixel_spacing_xyz = _pixel_spacing_from_payloads(xml_boxes, uuid_boxes)
    spacing_xyz = pixel_spacing_xyz or declared_spacing_xyz
    downsampling_factor_xyz = None
    if spacing_xyz and declared_spacing_xyz:
        downsampling_factor_xyz = [
            current / declared
            for current, declared in zip(spacing_xyz, declared_spacing_xyz)
        ]
    return {
        "voxel_spacing_xyz": list(spacing_xyz) if spacing_xyz else None,
        "voxel_sizes_zyx": list(reversed(spacing_xyz)) if spacing_xyz else None,
        "declared_spacing_xyz": (
            list(declared_spacing_xyz) if declared_spacing_xyz else None
        ),
        "downsampling_factor_xyz": downsampling_factor_xyz,
        "codestream_count": codestream_count,
    }


def load_jpx(path):
    """Decode each JPX jp2c codestream as one Z plane; return (volume, metadata)."""
    try:
        import glymur
        import imagecodecs
    except ImportError as exc:
        raise RuntimeError(
            "JPX support needs glymur and imagecodecs. Install the project requirements."
        ) from exc
    path = Path(path)
    raw = path.read_bytes()
    try:
        codestreams, _xml_boxes = _extract_boxes(raw)
    except ValueError as exc:
        raise ValueError(f"Could not parse JPX box structure in {path.name}: {exc}") from exc
    if not codestreams:
        raise ValueError(f"No JPEG 2000 codestream (jp2c) boxes were found in {path.name}.")

    try:
        glymur.Jp2k(str(path))
    except Exception as exc:
        raise ValueError(f"glymur could not inspect {path.name}: {exc}") from exc

    volume = None
    for index, codestream in enumerate(codestreams):
        try:
            decoded = np.asarray(imagecodecs.jpeg2k_decode(codestream))
        except Exception as exc:
            raise ValueError(f"Could not decode JPX codestream {index}: {exc}") from exc
        if decoded.ndim == 3 and decoded.shape[-1] == 1:
            decoded = decoded[..., 0]
        if decoded.ndim != 2:
            raise ValueError(
                f"JPX codestream {index} decoded to shape {decoded.shape}; expected a 2D grayscale slice."
            )
        if volume is None:
            volume = np.empty((len(codestreams), *decoded.shape), dtype=decoded.dtype)
        if decoded.shape != volume.shape[1:]:
            raise ValueError("JPX codestreams have inconsistent slice dimensions.")
        if decoded.dtype != volume.dtype:
            raise ValueError("JPX codestreams have inconsistent sample data types.")
        volume[index] = decoded
    return volume, read_jpx_metadata(raw)


def convert_jpx_to_tiff(path, output_path):
    try:
        import tifffile
    except ImportError as exc:
        raise RuntimeError("JPX-to-TIFF conversion needs tifffile.") from exc
    volume, _metadata = load_jpx(path)
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    tifffile.imwrite(output_path, volume, photometric="minisblack")
    return output_path
