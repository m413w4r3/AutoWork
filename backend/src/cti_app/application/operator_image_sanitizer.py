"""Bounded validation and metadata removal for operator supplied raster images."""

from __future__ import annotations

import binascii
import struct
import zlib

from cti_app.application.source_media_collection import (
    SOURCE_MEDIA_MAX_PIXELS,
    SOURCE_MEDIA_MAX_SIDE_LENGTH,
)

MAX_PNG_DECOMPRESSED_BYTES = 128 * 1024 * 1024
_MAX_CHUNKS = 8192
_DECOMPRESSION_BUFFER_SIZE = 64 * 1024
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_JPEG_SOF_MARKERS = frozenset(
    {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}
)
_JPEG_PROGRESSIVE_SOF_MARKERS = frozenset({0xC2, 0xC6, 0xCA, 0xCE})
_JPEG_LOSSLESS_SOF_MARKERS = frozenset({0xC3, 0xC7, 0xCB, 0xCF})
_PNG_CHANNELS = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}


class OperatorImageSanitizationError(ValueError):
    """An uploaded image failed the bounded validation or sanitization contract."""

    def __init__(self, code: str, message: str, *, status_code: int) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code


def sanitize_operator_image(content: bytes, mime_type: str) -> tuple[bytes, int, int]:
    """Validate one PNG, JPEG or WebP and return canonical bytes plus dimensions."""
    try:
        if mime_type == "image/png":
            sanitized, width, height = _sanitize_png(content)
        elif mime_type == "image/jpeg":
            sanitized, width, height = _sanitize_jpeg(content)
        elif mime_type == "image/webp":
            sanitized, width, height = _sanitize_webp(content)
        else:
            raise OperatorImageSanitizationError(
                "operator_screenshot_unsupported_type",
                "Only PNG, JPEG and WebP image bytes are accepted.",
                status_code=415,
            )
    except OperatorImageSanitizationError:
        raise
    except (IndexError, OverflowError, struct.error, zlib.error) as exc:
        raise _invalid_image() from exc

    _check_dimensions(width, height)
    return sanitized, width, height


def _invalid_image(
    message: str = "The image bytes are malformed or incomplete.",
) -> OperatorImageSanitizationError:
    return OperatorImageSanitizationError(
        "operator_screenshot_invalid_image", message, status_code=422
    )


def _check_dimensions(width: int, height: int) -> None:
    if width < 1 or height < 1:
        raise _invalid_image("The image dimensions must be positive.")
    if (
        width > SOURCE_MEDIA_MAX_SIDE_LENGTH
        or height > SOURCE_MEDIA_MAX_SIDE_LENGTH
        or width * height > SOURCE_MEDIA_MAX_PIXELS
    ):
        raise OperatorImageSanitizationError(
            "operator_screenshot_dimensions_exceeded",
            "The image dimensions exceed the supported rendering limit.",
            status_code=422,
        )


def _sanitize_png(content: bytes) -> tuple[bytes, int, int]:
    if not content.startswith(_PNG_SIGNATURE):
        raise _invalid_image()

    position = len(_PNG_SIGNATURE)
    chunk_count = 0
    seen_ihdr = False
    seen_plte = False
    seen_trns = False
    seen_idat = False
    idat_closed = False
    seen_iend = False
    width = height = bit_depth = color_type = 0
    palette_entries = 0
    idat_parts: list[bytes] = []
    sanitized_parts = [_PNG_SIGNATURE]
    png_channels: int | None = None

    while position < len(content):
        chunk_count += 1
        if chunk_count > _MAX_CHUNKS or len(content) - position < 12:
            raise _invalid_image()
        length = struct.unpack_from(">I", content, position)[0]
        chunk_end = position + 12 + length
        if chunk_end > len(content):
            raise _invalid_image()
        chunk_type = content[position + 4 : position + 8]
        data_start = position + 8
        data_end = data_start + length
        data = content[data_start:data_end]
        expected_crc = struct.unpack_from(">I", content, data_end)[0]
        actual_crc = binascii.crc32(chunk_type + data) & 0xFFFFFFFF
        if expected_crc != actual_crc:
            raise _invalid_image("A PNG chunk has an invalid CRC.")
        if any(not (65 <= byte <= 90 or 97 <= byte <= 122) for byte in chunk_type):
            raise _invalid_image()
        if not (65 <= chunk_type[2] <= 90):
            raise _invalid_image("A PNG chunk uses a reserved chunk-type bit.")

        if not seen_ihdr:
            if chunk_type != b"IHDR" or length != 13:
                raise _invalid_image("PNG must begin with one 13-byte IHDR chunk.")
            seen_ihdr = True
            width, height, bit_depth, color_type, compression, filtering, interlace = struct.unpack(
                ">IIBBBBB", data
            )
            allowed_depths = {
                0: {1, 2, 4, 8, 16},
                2: {8, 16},
                3: {1, 2, 4, 8},
                4: {8, 16},
                6: {8, 16},
            }
            if (
                color_type not in allowed_depths
                or bit_depth not in allowed_depths[color_type]
                or compression != 0
                or filtering != 0
            ):
                raise _invalid_image("PNG uses unsupported or inconsistent IHDR values.")
            if interlace != 0:
                raise _invalid_image("Interlaced PNG images are not supported.")
            _check_dimensions(width, height)
            png_channels = _PNG_CHANNELS[color_type]
            sanitized_parts.append(content[position:chunk_end])
        elif chunk_type == b"IHDR":
            raise _invalid_image("PNG must contain exactly one IHDR chunk.")
        elif chunk_type == b"acTL" or chunk_type == b"fcTL" or chunk_type == b"fdAT":
            raise _invalid_image("Animated PNG images are not supported.")
        elif chunk_type == b"PLTE":
            if seen_plte or seen_idat or length == 0 or length > 768 or length % 3:
                raise _invalid_image("PNG PLTE chunk is malformed or out of order.")
            if color_type in {0, 4}:
                raise _invalid_image("PNG color type does not permit a PLTE chunk.")
            palette_entries = length // 3
            if color_type == 3 and palette_entries > (1 << bit_depth):
                raise _invalid_image("PNG palette has more entries than its bit depth permits.")
            seen_plte = True
            sanitized_parts.append(content[position:chunk_end])
        elif chunk_type == b"tRNS":
            if seen_trns or seen_idat:
                raise _invalid_image("PNG tRNS chunk is malformed or out of order.")
            if color_type == 0:
                valid_transparency = length == 2
            elif color_type == 2:
                valid_transparency = length == 6
            elif color_type == 3:
                valid_transparency = seen_plte and 1 <= length <= palette_entries
            else:
                valid_transparency = False
            if not valid_transparency:
                raise _invalid_image("PNG tRNS chunk is invalid for its color type.")
            seen_trns = True
            sanitized_parts.append(content[position:chunk_end])
        elif chunk_type == b"IDAT":
            if idat_closed or (color_type == 3 and not seen_plte):
                raise _invalid_image("PNG IDAT chunks are missing or out of order.")
            seen_idat = True
            idat_parts.append(data)
            sanitized_parts.append(content[position:chunk_end])
        elif chunk_type == b"IEND":
            if length != 0 or not seen_idat or (color_type == 3 and not seen_plte):
                raise _invalid_image("PNG IEND is malformed or appears before image data.")
            seen_iend = True
            sanitized_parts.append(content[position:chunk_end])
            position = chunk_end
            if position != len(content):
                raise _invalid_image("PNG contains bytes after IEND.")
            break
        else:
            if seen_idat:
                idat_closed = True
            if chunk_type[0] & 0x20 == 0:
                raise _invalid_image("PNG contains an unknown critical chunk.")
            # Ancillary chunks, including textual, timestamp and EXIF metadata, are dropped.

        if chunk_type != b"IDAT" and seen_idat:
            idat_closed = True
        position = chunk_end

    if not seen_ihdr or not seen_idat or not seen_iend or png_channels is None:
        raise _invalid_image("PNG is missing a required image chunk.")

    bits_per_pixel = png_channels * bit_depth
    stride = (width * bits_per_pixel + 7) // 8
    row_size = stride + 1
    expected_size = height * row_size
    if expected_size > MAX_PNG_DECOMPRESSED_BYTES:
        raise OperatorImageSanitizationError(
            "operator_screenshot_too_large",
            "The decoded PNG exceeds the 128 MiB safety limit.",
            status_code=413,
        )
    _validate_png_idat(idat_parts, expected_size, row_size)
    return b"".join(sanitized_parts), width, height


def _validate_png_idat(idat_parts: list[bytes], expected_size: int, row_size: int) -> None:
    inflater = zlib.decompressobj()
    decoded_size = 0
    for compressed_part in idat_parts:
        pending = compressed_part
        while pending:
            remaining = expected_size - decoded_size
            output = inflater.decompress(pending, min(_DECOMPRESSION_BUFFER_SIZE, remaining + 1))
            if len(output) > remaining:
                raise _invalid_image("PNG image data expands beyond its IHDR dimensions.")
            first_filter_offset = (-decoded_size) % row_size
            for offset in range(first_filter_offset, len(output), row_size):
                if output[offset] > 4:
                    raise _invalid_image("PNG row uses an invalid filter method.")
            decoded_size += len(output)
            if inflater.unused_data:
                raise _invalid_image("PNG image data contains bytes after its zlib stream.")
            next_pending = inflater.unconsumed_tail
            if next_pending == pending and not output:
                raise _invalid_image()
            pending = next_pending
    if not inflater.eof or inflater.unused_data or decoded_size != expected_size:
        raise _invalid_image("PNG zlib data does not match the dimensions in IHDR.")


def _jpeg_segment(content: bytes, position: int) -> tuple[int, int, bytes]:
    start = position
    if position >= len(content) or content[position] != 0xFF:
        raise _invalid_image("JPEG markers are malformed or out of order.")
    while position < len(content) and content[position] == 0xFF:
        position += 1
    if position >= len(content):
        raise _invalid_image()
    marker = content[position]
    position += 1
    if marker == 0x00:
        raise _invalid_image()
    if marker in {0xD8, 0xD9, 0x01} or 0xD0 <= marker <= 0xD7:
        return marker, position, content[start:position]
    if position + 2 > len(content):
        raise _invalid_image()
    length = struct.unpack_from(">H", content, position)[0]
    if length < 2 or position + length > len(content):
        raise _invalid_image("JPEG segment length is invalid.")
    return marker, position + length, content[start : position + length]


def _jpeg_scan_end(content: bytes, position: int) -> int:
    while position < len(content):
        if content[position] != 0xFF:
            position += 1
            continue
        marker_start = position
        position += 1
        if position >= len(content):
            raise _invalid_image()
        if content[position] == 0x00:
            position += 1
            continue
        while position < len(content) and content[position] == 0xFF:
            position += 1
        if position >= len(content):
            raise _invalid_image()
        marker = content[position]
        if marker == 0x00:
            raise _invalid_image("JPEG scan contains a malformed stuffed byte.")
        if 0xD0 <= marker <= 0xD7:
            position += 1
            continue
        return marker_start
    raise _invalid_image("JPEG scan is missing its terminating marker.")


def _validate_jpeg_sof(marker: int, data: bytes) -> tuple[int, int, set[int]]:
    if len(data) < 6:
        raise _invalid_image("JPEG SOF segment is too short.")
    precision = data[0]
    height, width = struct.unpack_from(">HH", data, 1)
    component_count = data[5]
    if component_count not in {1, 3, 4} or len(data) != 6 + 3 * component_count:
        raise _invalid_image("JPEG SOF component table is malformed.")
    if marker in _JPEG_LOSSLESS_SOF_MARKERS:
        if not 2 <= precision <= 16:
            raise _invalid_image("JPEG lossless precision is invalid.")
    elif precision not in {8, 12}:
        raise _invalid_image("JPEG sample precision is unsupported.")
    component_ids: set[int] = set()
    for index in range(component_count):
        component_id, sampling, quantization_table = data[6 + index * 3 : 9 + index * 3]
        if (
            component_id in component_ids
            or sampling >> 4 not in {1, 2, 3, 4}
            or sampling & 0x0F not in {1, 2, 3, 4}
            or quantization_table > 3
        ):
            raise _invalid_image("JPEG SOF component parameters are invalid.")
        component_ids.add(component_id)
    if width == 0 or height == 0:
        raise _invalid_image("JPEG frame dimensions must be positive.")
    return width, height, component_ids


def _validate_jpeg_sos(frame_marker: int, data: bytes, component_ids: set[int]) -> None:
    if len(data) < 4:
        raise _invalid_image("JPEG scan header is malformed.")
    scan_components = data[0]
    if not 1 <= scan_components <= len(component_ids) or len(data) != 4 + 2 * scan_components:
        raise _invalid_image("JPEG scan component table is malformed.")
    selectors: set[int] = set()
    for index in range(scan_components):
        component_id, tables = data[1 + index * 2 : 3 + index * 2]
        if component_id not in component_ids or component_id in selectors:
            raise _invalid_image("JPEG scan references an invalid frame component.")
        if tables >> 4 > 3 or tables & 0x0F > 3:
            raise _invalid_image("JPEG scan references an invalid Huffman table.")
        selectors.add(component_id)
    spectral_start, spectral_end, approximation = data[-3:]
    successive_high, successive_low = approximation >> 4, approximation & 0x0F
    if frame_marker in _JPEG_PROGRESSIVE_SOF_MARKERS:
        if (
            spectral_start > spectral_end
            or spectral_end > 63
            or (spectral_start == 0 and spectral_end != 0)
            or successive_high > 13
            or (successive_high > 0 and successive_high != successive_low + 1)
        ):
            raise _invalid_image("JPEG progressive scan parameters are invalid.")
    elif frame_marker in _JPEG_LOSSLESS_SOF_MARKERS:
        if not 1 <= spectral_start <= 7 or spectral_end != 0 or successive_high != 0:
            raise _invalid_image("JPEG lossless scan parameters are invalid.")
    elif spectral_start != 0 or spectral_end != 63 or approximation != 0:
        raise _invalid_image("JPEG sequential scan parameters are invalid.")


def _sanitize_jpeg(content: bytes) -> tuple[bytes, int, int]:
    if len(content) < 4 or content[:2] != b"\xff\xd8":
        raise _invalid_image()
    output = bytearray(content[:2])
    position = 2
    marker_count = 0
    dimensions: tuple[int, int] | None = None
    frame_components: set[int] | None = None
    frame_marker: int | None = None
    saw_scan = False
    saw_eoi = False

    while position < len(content):
        marker_count += 1
        if marker_count > _MAX_CHUNKS:
            raise _invalid_image("JPEG contains too many marker segments.")
        marker_start = position
        marker, segment_end, segment = _jpeg_segment(content, position)
        position = segment_end
        if marker == 0xD9:
            if not saw_scan or dimensions is None:
                raise _invalid_image("JPEG is missing a frame or scan.")
            output.extend(segment)
            saw_eoi = True
            if position != len(content):
                raise _invalid_image("JPEG contains bytes after EOI.")
            break
        if marker == 0xD8 or 0xD0 <= marker <= 0xD7:
            raise _invalid_image("JPEG contains an unexpected standalone marker.")
        if marker == 0x01:
            output.extend(segment)
            continue

        prefix_position = marker_start
        while content[prefix_position] == 0xFF:
            prefix_position += 1
        payload_start = prefix_position + 3
        payload_end = segment_end
        payload = content[payload_start:payload_end]

        if marker in _JPEG_SOF_MARKERS:
            if dimensions is not None:
                raise _invalid_image("JPEG must contain one frame header.")
            width, height, frame_components = _validate_jpeg_sof(marker, payload)
            dimensions = (width, height)
            frame_marker = marker
            _check_dimensions(width, height)
        elif marker == 0xDA:
            if dimensions is None or frame_components is None or frame_marker is None:
                raise _invalid_image("JPEG scan appears before its frame header.")
            _validate_jpeg_sos(frame_marker, payload, frame_components)
            saw_scan = True
            output.extend(segment)
            scan_end = _jpeg_scan_end(content, position)
            if scan_end == position:
                raise _invalid_image("JPEG scan contains no encoded image data.")
            output.extend(content[position:scan_end])
            position = scan_end
            continue

        is_app_marker = 0xE0 <= marker <= 0xEF
        keep_app0 = marker == 0xE0 and payload.startswith(b"JFIF\x00")
        if keep_app0 and (len(payload) < 14 or len(payload) != 14 + 3 * payload[12] * payload[13]):
            raise _invalid_image("JPEG JFIF thumbnail data is malformed.")
        if not is_app_marker and marker != 0xFE:
            output.extend(segment)
        elif keep_app0:
            output.extend(segment)

    if not saw_eoi or dimensions is None:
        raise _invalid_image("JPEG is missing its terminal EOI marker.")
    return bytes(output), dimensions[0], dimensions[1]


def _webp_chunk(chunk_type: bytes, data: bytes) -> bytes:
    encoded = chunk_type + struct.pack("<I", len(data)) + data
    return encoded + (b"\x00" if len(data) % 2 else b"")


def _webp_vp8_dimensions(data: bytes) -> tuple[int, int]:
    if len(data) < 10 or data[3:6] != b"\x9d\x01\x2a" or data[0] & 1:
        raise _invalid_image("WebP VP8 frame header is malformed.")
    frame_tag = int.from_bytes(data[:3], "little")
    if (frame_tag >> 1) & 7 > 3:
        raise _invalid_image("WebP VP8 frame version is unsupported.")
    width = int.from_bytes(data[6:8], "little") & 0x3FFF
    height = int.from_bytes(data[8:10], "little") & 0x3FFF
    if width == 0 or height == 0:
        raise _invalid_image("WebP VP8 frame dimensions must be positive.")
    return width, height


def _webp_vp8l_dimensions(data: bytes) -> tuple[int, int, bool]:
    if len(data) < 5 or data[0] != 0x2F:
        raise _invalid_image("WebP VP8L frame header is malformed.")
    bits = int.from_bytes(data[1:5], "little")
    if bits >> 29:
        raise _invalid_image("WebP VP8L version is unsupported.")
    width = (bits & 0x3FFF) + 1
    height = ((bits >> 14) & 0x3FFF) + 1
    has_alpha = bool((bits >> 28) & 1)
    return width, height, has_alpha


def _sanitize_webp(content: bytes) -> tuple[bytes, int, int]:
    if len(content) < 20 or content[:4] != b"RIFF" or content[8:12] != b"WEBP":
        raise _invalid_image()
    declared_size = struct.unpack_from("<I", content, 4)[0]
    if declared_size + 8 != len(content):
        raise _invalid_image("WebP RIFF size does not match the file length.")

    chunks: list[tuple[bytes, bytes]] = []
    position = 12
    while position < len(content):
        if len(chunks) >= _MAX_CHUNKS or len(content) - position < 8:
            raise _invalid_image()
        chunk_type = content[position : position + 4]
        chunk_size = struct.unpack_from("<I", content, position + 4)[0]
        data_start = position + 8
        data_end = data_start + chunk_size
        padded_end = data_end + (chunk_size & 1)
        if data_end > len(content) or padded_end > len(content):
            raise _invalid_image("WebP chunk size is invalid.")
        data = content[data_start:data_end]
        if chunk_size & 1 and content[data_end] != 0:
            raise _invalid_image("WebP chunk padding must be zero.")
        chunks.append((chunk_type, data))
        position = padded_end
    if position != len(content) or not chunks:
        raise _invalid_image("WebP is missing image chunks.")

    types = [chunk_type for chunk_type, _data in chunks]
    if any(chunk_type in {b"ANIM", b"ANMF"} for chunk_type in types):
        raise _invalid_image("Animated WebP images are not supported.")
    if len(types) == 1 and types[0] in {b"VP8 ", b"VP8L"}:
        if types[0] == b"VP8 ":
            width, height = _webp_vp8_dimensions(chunks[0][1])
        else:
            width, height, _has_alpha = _webp_vp8l_dimensions(chunks[0][1])
        _check_dimensions(width, height)
        output_chunks = chunks
    else:
        if types[0] != b"VP8X" or types.count(b"VP8X") != 1:
            raise _invalid_image("Extended WebP must begin with one VP8X chunk.")
        vp8x = chunks[0][1]
        if len(vp8x) != 10 or any(vp8x[1:4]) or vp8x[0] & 0xC1:
            raise _invalid_image("WebP VP8X header is malformed.")
        flags = vp8x[0]
        if flags & 0x02:
            raise _invalid_image("Animated WebP images are not supported.")
        names = {b"ICCP", b"EXIF", b"XMP "}
        for name in names | {b"ALPH", b"VP8 ", b"VP8L"}:
            if types.count(name) > 1:
                raise _invalid_image("WebP contains a duplicate image or metadata chunk.")
        if any(
            chunk_type not in names | {b"VP8X", b"ALPH", b"VP8 ", b"VP8L"} for chunk_type in types
        ):
            raise _invalid_image("WebP contains an unsupported chunk.")
        if (b"VP8 " in types) == (b"VP8L" in types):
            raise _invalid_image("WebP must contain exactly one VP8 or VP8L image chunk.")
        image_index = types.index(b"VP8 " if b"VP8 " in types else b"VP8L")
        if image_index == 0:
            raise _invalid_image("WebP image data appears before VP8X.")
        if b"ALPH" in types and (types.index(b"ALPH") + 1 != image_index or b"VP8 " not in types):
            raise _invalid_image("WebP ALPH must immediately precede a VP8 image chunk.")
        if b"ALPH" in types and not chunks[types.index(b"ALPH")][1]:
            raise _invalid_image("WebP ALPH chunk is empty.")
        if b"ICCP" in types and not chunks[types.index(b"ICCP")][1]:
            raise _invalid_image("WebP ICCP chunk is empty.")
        for metadata_type, flag in ((b"ICCP", 0x20), (b"EXIF", 0x08), (b"XMP ", 0x04)):
            if bool(flags & flag) != (metadata_type in types):
                raise _invalid_image("WebP metadata flags do not match their chunks.")
        expected_chunk_order = [b"VP8X"]
        expected_chunk_order.extend(name for name in (b"ICCP", b"ALPH") if name in types)
        expected_chunk_order.append(b"VP8 " if b"VP8 " in types else b"VP8L")
        expected_chunk_order.extend(name for name in (b"EXIF", b"XMP ") if name in types)
        if types != expected_chunk_order:
            raise _invalid_image("WebP chunks are malformed or out of order.")
        vp8x_width = int.from_bytes(vp8x[4:7], "little") + 1
        vp8x_height = int.from_bytes(vp8x[7:10], "little") + 1
        image_data = chunks[image_index][1]
        if b"VP8 " in types:
            frame_width, frame_height = _webp_vp8_dimensions(image_data)
            image_has_alpha = b"ALPH" in types
        else:
            frame_width, frame_height, image_has_alpha = _webp_vp8l_dimensions(image_data)
        if bool(flags & 0x10) != image_has_alpha:
            raise _invalid_image("WebP alpha flag does not match its image chunks.")
        if (frame_width, frame_height) != (vp8x_width, vp8x_height):
            raise _invalid_image("WebP canvas dimensions do not match its image frame.")
        _check_dimensions(vp8x_width, vp8x_height)
        width, height = vp8x_width, vp8x_height
        clean_vp8x = bytes((flags & ~(0x20 | 0x08 | 0x04),)) + vp8x[1:]
        output_chunks = [(b"VP8X", clean_vp8x)] + [
            chunk for chunk in chunks[1:] if chunk[0] not in names
        ]

    encoded_chunks = b"".join(_webp_chunk(chunk_type, data) for chunk_type, data in output_chunks)
    riff_body = b"WEBP" + encoded_chunks
    sanitized = b"RIFF" + struct.pack("<I", len(riff_body)) + riff_body
    return sanitized, width, height
