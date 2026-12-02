from __future__ import annotations

import hashlib
import struct
import zipfile
from io import BytesIO
from uuid import uuid4

import pytest

from cti_app.application.confined_analysis import (
    ConfinedAnalysisJobParameters,
    ConfinedAnalysisTool,
)
from cti_app.application.office_analysis import (
    MAX_XML_DEPTH,
    MAX_XML_ELEMENTS,
    OFFICE_INSPECTION_RESULT_SCHEMA,
    OfficeInspectionStatus,
    decompress_ms_ovba,
    inspect_office,
)
from cti_app.config import Settings
from cti_app.workers.confined_analysis import _execute_tool, _reduce_result

_FREE = 0xFFFFFFFF
_END = 0xFFFFFFFE
_FAT = 0xFFFFFFFD
_CFB_MAGIC = bytes.fromhex("D0CF11E0A1B11AE1")


def _directory_entry(
    name: str,
    kind: int,
    *,
    left: int = _FREE,
    right: int = _FREE,
    child: int = _FREE,
    first_sector: int = _END,
    size: int = 0,
) -> bytes:
    row = bytearray(128)
    if name:
        encoded_name = (name + "\x00").encode("utf-16le")
        row[: len(encoded_name)] = encoded_name
        struct.pack_into("<H", row, 64, len(encoded_name))
    row[66] = kind
    struct.pack_into("<III", row, 68, left, right, child)
    struct.pack_into("<I", row, 116, first_sector)
    struct.pack_into("<Q", row, 120, size)
    return bytes(row)


def _regular_cfb(streams: dict[str, bytes], *, encrypted_word: bool = False) -> bytes:
    """Build a small v3 CFB using regular sectors, with all fixture streams padded."""
    names = ["dir", "PROJECT", "Module1"]
    root_streams = [
        name for name in ("WordDocument", "\x05SummaryInformation") if name in streams
    ]
    assert set(streams) <= {*names, *root_streams}
    directory = bytearray()
    directory += _directory_entry("Root Entry", 5, child=1)
    directory += _directory_entry("VBA", 1, right=5 if root_streams else _FREE, child=2)
    directory += _directory_entry("dir", 2, right=3, first_sector=_FREE, size=0)
    directory += _directory_entry("PROJECT", 2, right=4, first_sector=_FREE, size=0)
    directory += _directory_entry("Module1", 2, first_sector=_FREE, size=0)
    entry_index = {"dir": 2, "PROJECT": 3, "Module1": 4}
    for offset, name in enumerate(root_streams, start=5):
        right = offset + 1 if offset < 4 + len(root_streams) else _FREE
        directory += _directory_entry(name, 2, right=right, first_sector=_FREE, size=0)
        entry_index[name] = offset
    directory.extend(bytes(1024 - len(directory)))

    payloads: list[tuple[int, bytes]] = []
    fat = [_FREE] * 128
    fat[0], fat[1], fat[2] = 1, _END, _FAT
    next_sector = 3
    directory_rows: list[bytes] = [
        bytes(directory[index : index + 128]) for index in range(0, len(directory), 128)
    ]
    for name in names + root_streams:
        raw = streams.get(name, b"")
        if name == "WordDocument" and encrypted_word:
            raw_buffer = bytearray(raw.ljust(4096, b"\x00")[:4096])
            struct.pack_into("<H", raw_buffer, 10, 0x0100)
            raw = bytes(raw_buffer)
        raw = raw.ljust(4096, b"\x00")[:4096]
        first = next_sector
        count = len(raw) // 512
        for offset in range(count):
            sector_id = first + offset
            fat[sector_id] = sector_id + 1 if offset + 1 < count else _END
        row = bytearray(directory_rows[entry_index[name]])
        struct.pack_into("<I", row, 116, first)
        struct.pack_into("<Q", row, 120, len(raw))
        directory_rows[entry_index[name]] = bytes(row)
        payloads.extend(
            (first + offset, raw[offset * 512 : (offset + 1) * 512]) for offset in range(count)
        )
        next_sector += count
    directory_bytes = b"".join(directory_rows)

    header = bytearray(512)
    header[:8] = _CFB_MAGIC
    struct.pack_into("<H", header, 24, 0x003E)
    struct.pack_into("<H", header, 26, 3)
    struct.pack_into("<H", header, 28, 0xFFFE)
    struct.pack_into("<H", header, 30, 9)
    struct.pack_into("<H", header, 32, 6)
    struct.pack_into("<I", header, 44, 1)
    struct.pack_into("<I", header, 48, 0)
    struct.pack_into("<I", header, 56, 4096)
    struct.pack_into("<I", header, 60, _END)
    struct.pack_into("<I", header, 64, 0)
    struct.pack_into("<I", header, 68, _END)
    struct.pack_into("<I", header, 72, 0)
    struct.pack_into("<109I", header, 76, 2, *([_FREE] * 108))
    sectors: list[bytes] = [
        directory_bytes[:512],
        directory_bytes[512:1024],
        struct.pack("<128I", *fat),
    ]
    sector_map = {sector_id: data for sector_id, data in payloads}
    for sector_id in range(3, next_sector):
        sectors.append(sector_map[sector_id])
    return bytes(header) + b"".join(sectors)


def _filetime_summary_information(ticks: int) -> bytes:
    data = bytearray(4096)
    data[:2] = b"\xfe\xff"
    struct.pack_into("<I", data, 24, 1)
    struct.pack_into("<I", data, 44, 48)
    struct.pack_into("<II", data, 48, 32, 1)
    struct.pack_into("<II", data, 56, 12, 16)
    struct.pack_into("<IQ", data, 64, 64, ticks)
    return bytes(data)


def _malformed_cfb(kind: str) -> bytes:
    payload = bytearray(_regular_cfb({"PROJECT": b"Module=Module1\r\n"}))
    sector_count = (len(payload) - 512) // 512
    fat_offset = 3 * 512
    module_entry_offset = 512 + 4 * 128
    if kind in {"fat_cycle", "fat_out_of_bounds"}:
        fat_value = 11 if kind == "fat_cycle" else sector_count
        struct.pack_into("<I", payload, fat_offset + 11 * 4, fat_value)
    elif kind in {"minifat_cycle", "minifat_out_of_bounds"}:
        payload.extend(bytes(512))
        struct.pack_into("<I", payload, fat_offset + sector_count * 4, _END)
        mini_fat = [0] * 128 if kind == "minifat_cycle" else [_FREE] * 128
        if kind == "minifat_out_of_bounds":
            mini_fat[0] = 128
        payload[512 + sector_count * 512 : 512 + (sector_count + 1) * 512] = struct.pack(
            "<128I", *mini_fat
        )
        struct.pack_into("<II", payload, 60, sector_count, 1)
        mini_sector = 0 if kind == "minifat_cycle" else 128
        struct.pack_into("<IQ", payload, module_entry_offset + 116, mini_sector, 32)
    elif kind in {"difat_cycle", "difat_out_of_bounds"}:
        if kind == "difat_cycle":
            payload.extend(bytes(512))
            values = [_FREE] * 127 + [sector_count]
            payload[512 + sector_count * 512 : 512 + (sector_count + 1) * 512] = struct.pack(
                "<128I", *values
            )
            count = 2
        else:
            count = 1
        struct.pack_into("<II", payload, 68, sector_count, count)
    else:
        raise AssertionError(f"unknown malformed CFB fixture: {kind}")
    return bytes(payload)


def _ooxml_with_core_properties(core_xml: bytes) -> bytes:
    archive = BytesIO()
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_STORED) as zipped:
        zipped.writestr("[Content_Types].xml", b"<Types/>")
        zipped.writestr("word/document.xml", b"<document/>")
        zipped.writestr("docProps/core.xml", core_xml)
    return archive.getvalue()


def _raw_vba_container(source: bytes) -> bytes:
    assert 1 <= len(source) <= 4096
    header = 0x3000 | (len(source) - 1)
    return b"\x01" + struct.pack("<H", header) + source


def _synthetic_vba_dir(module_name: str = "Module1") -> bytes:
    encoded = module_name.encode("cp1252")
    records = (
        struct.pack("<HI", 0x0019, len(encoded))
        + encoded
        + struct.pack("<HI", 0x001A, len(encoded))
        + encoded
        + struct.pack("<HI", 0x0031, 4)
        + struct.pack("<I", 0)
        + struct.pack("<HI", 0x002B, 4)
        + struct.pack("<I", 0)
    )
    return _raw_vba_container(records)


def _compressed_vba_fixture() -> bytes:
    # One compressed chunk: two literals followed by a copy-token for six bytes.
    chunk = b"\x04AB\x03\x10"
    return b"\x01" + struct.pack("<H", 0xB000 | (len(chunk) - 1)) + chunk


def _ooxml_fixture() -> bytes:
    macro_project = _regular_cfb(
        {
            "dir": _synthetic_vba_dir(),
            "PROJECT": b"Module=Module1\r\n",
            "Module1": _raw_vba_container(
                b'Sub AutoOpen()\r\nCreateObject("WScript.Shell")\r\nEnd Sub'
            ),
        }
    )
    archive = BytesIO()
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_STORED) as zipped:
        zipped.writestr("[Content_Types].xml", b"<Types xmlns='urn:types'/>")
        zipped.writestr(
            "word/document.xml",
            b'<document><instrText>DDEAUTO INCLUDEPICTURE "https://example.invalid/a.png"</instrText></document>',
        )
        zipped.writestr(
            "word/_rels/document.xml.rels",
            (
                b"<Relationships>"
                b"<Relationship Id='r1' "
                b"Type='http://schemas.openxmlformats.org/officeDocument/2006/"
                b"relationships/hyperlink' "
                b"Target='https://example.invalid/' TargetMode='External'/>"
                b"<Relationship Id='r2' "
                b"Type='http://schemas.openxmlformats.org/officeDocument/2006/"
                b"relationships/attachedTemplate' "
                b"Target='https://example.invalid/template.dotm' TargetMode='External'/>"
                b"</Relationships>"
            ),
        )
        zipped.writestr(
            "docProps/core.xml",
            (
                b"<cp:coreProperties xmlns:cp='urn:core' xmlns:dc='urn:dc' "
                b"xmlns:dcterms='urn:terms'>"
                b"<dc:creator>analyst</dc:creator>"
                b"<dcterms:created>2024-01-02T03:04:05Z</dcterms:created>"
                b"<dcterms:modified>2024-02-03T04:05:06Z</dcterms:modified>"
                b"</cp:coreProperties>"
            ),
        )
        zipped.writestr("word/vbaProject.bin", macro_project)
        zipped.writestr("word/embeddings/oleObject1.bin", b"synthetic embedded object")
    return archive.getvalue()


def test_ooxml_inspection_extracts_bounded_static_indicators() -> None:
    result = inspect_office(_ooxml_fixture())
    data = result.as_json()
    assert result.status is OfficeInspectionStatus.SUCCEEDED
    assert data["schema_version"] == OFFICE_INSPECTION_RESULT_SCHEMA
    assert result.container_magic == "zip"
    assert result.format == "docx"
    assert result.vba_present is True
    assert result.module_names == ("Module1",)
    assert result.autoexec_indicators == ("AutoOpen",)
    assert result.suspicious_calls == ("CreateObject", "WScript.Shell")
    assert len(result.external_relationships) == 2
    assert result.remote_templates == ("https://example.invalid/template.dotm",)
    assert result.properties["author"] == "analyst"
    assert result.properties["created_at"] == "2024-01-02T03:04:05Z"
    assert result.dde_present is True
    assert result.includepicture_present is True
    assert result.embedded_objects == (
        {
            "name": "word/embeddings/oleObject1.bin",
            "size_bytes": len(b"synthetic embedded object"),
            "sha256": hashlib.sha256(b"synthetic embedded object").hexdigest(),
        },
    )


@pytest.mark.asyncio
async def test_confined_worker_dispatch_returns_office_result_for_verified_sample_bytes() -> None:
    payload = _ooxml_fixture()
    parameters = ConfinedAnalysisJobParameters(
        investigation_id=uuid4(),
        association_id=uuid4(),
        sample_id=uuid4(),
        artifact_id=uuid4(),
        artifact_sha256=hashlib.sha256(payload).hexdigest(),
        operation_key="confined-analysis:" + "b" * 64,
        tool=ConfinedAnalysisTool.OFFICE_INSPECT,
        timeout_seconds=30,
        max_output_bytes=256 * 1024,
    )
    result = await _execute_tool(
        parameters,
        sample=object(),
        payload=payload,
        blob_id=parameters.artifact_id,
        blobs=None,  # type: ignore[arg-type]
        uow_factory=None,  # type: ignore[arg-type]
        settings=Settings(_env_file=None),
    )
    assert result["schema_version"] == OFFICE_INSPECTION_RESULT_SCHEMA
    assert result["sample_sha256"] == parameters.artifact_sha256
    assert result["status"] == "SUCCEEDED"
    assert result["format"] == "docx"
    assert result["module_names"] == ["Module1"]


def test_minimal_cfb_inspection_finds_vba_and_encryption_flag() -> None:
    cfb = _regular_cfb(
        {
            "dir": _synthetic_vba_dir(),
            "PROJECT": b"Module=Module1\r\n",
            "Module1": _raw_vba_container(b'Sub Workbook_Open()\r\nShell "x"\r\nEnd Sub'),
            "WordDocument": b"",
        },
        encrypted_word=True,
    )
    result = inspect_office(cfb)
    assert result.status is OfficeInspectionStatus.SUCCEEDED
    assert result.container_magic == "ole_cfb"
    assert result.format == "doc"
    assert result.vba_present is True
    assert result.module_names == ("Module1",)
    assert result.autoexec_indicators == ("Workbook_Open",)
    assert result.suspicious_calls == ("Shell",)
    assert result.encrypted_or_protected is True
    assert "WordDocument.fEncrypted" in result.protection_indicators


def test_ms_ovba_decompressor_handles_copy_tokens() -> None:
    assert decompress_ms_ovba(_compressed_vba_fixture()) == b"ABABABAB"


@pytest.mark.parametrize(
    "chunk,reason",
    (
        (b"\x01A", "vba_copy_token_truncated"),
        (b"\x01\x00\x10", "vba_copy_token_invalid"),
    ),
)
def test_ms_ovba_decompressor_rejects_invalid_copy_tokens(chunk: bytes, reason: str) -> None:
    container = b"\x01" + struct.pack("<H", 0xB000 | (len(chunk) - 1)) + chunk
    with pytest.raises(ValueError, match=reason):
        decompress_ms_ovba(container)


def test_worker_output_reduction_keeps_typed_office_partial_result() -> None:
    reduced = _reduce_result(
        {
            "schema_version": OFFICE_INSPECTION_RESULT_SCHEMA,
            "status": "SUCCEEDED",
            "container_magic": "zip",
            "format": "docx",
            "vba_present": True,
            "sample_sha256": "a" * 64,
            "engine": "autowork-office-inspect",
            "engine_version": "autowork-office-inspect-v1",
            "module_names": ["Module1"],
            "external_relationships": [{"target": "https://example.invalid/"}],
            "embedded_objects": [],
            "properties": {},
        }
    )
    assert reduced["schema_version"] == OFFICE_INSPECTION_RESULT_SCHEMA
    assert reduced["status"] == "PARTIAL"
    assert reduced["sample_sha256"] == "a" * 64
    assert reduced["truncated"] is True


def test_rtf_indicators_and_unsupported_or_invalid_statuses() -> None:
    result = inspect_office(
        b"{\\rtf1\\ansi {\\field{\\*\\fldinst DDEAUTO cmd}} "
        b"{\\field{\\*\\fldinst INCLUDEPICTURE 'https://example.invalid/a.png'}} "
        b"{\\object\\objdata 01020304}}"
    )
    assert result.status is OfficeInspectionStatus.SUCCEEDED
    assert result.dde_present is True
    assert result.includepicture_present is True
    assert (
        result.embedded_objects[0]["sha256"]
        == hashlib.sha256(bytes.fromhex("01020304")).hexdigest()
    )
    assert inspect_office(b"not an office file").status is OfficeInspectionStatus.UNSUPPORTED
    assert inspect_office(_CFB_MAGIC + b"broken").status is OfficeInspectionStatus.INVALID


def test_zip_bomb_ratio_returns_typed_limit_without_expansion() -> None:
    archive = BytesIO()
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zipped:
        zipped.writestr("[Content_Types].xml", b"0" * 1024 * 1024)
    result = inspect_office(archive.getvalue())
    assert result.status is OfficeInspectionStatus.LIMIT
    assert result.truncated is True


def test_xml_rejects_utf16_doctype_before_entity_expansion() -> None:
    xml = (
        '<?xml version="1.0" encoding="UTF-16"?>'
        '<!DOCTYPE core [<!ENTITY x "expanded">]><core>&x;</core>'
    ).encode("utf-16")
    result = inspect_office(_ooxml_with_core_properties(xml))
    assert result.status is OfficeInspectionStatus.INVALID
    assert result.detail_code == "xml_doctype_forbidden"


def test_xml_rejects_unsupported_declared_encoding() -> None:
    xml = b'<?xml version="1.0" encoding="ISO-8859-1"?><core/>'
    result = inspect_office(_ooxml_with_core_properties(xml))
    assert result.status is OfficeInspectionStatus.INVALID
    assert result.detail_code == "xml_encoding_unsupported"


def test_xml_depth_and_element_quotas_return_typed_limits() -> None:
    too_deep = ("<n>" * (MAX_XML_DEPTH + 1) + "</n>" * (MAX_XML_DEPTH + 1)).encode()
    depth_result = inspect_office(_ooxml_with_core_properties(too_deep))
    assert depth_result.status is OfficeInspectionStatus.LIMIT
    assert depth_result.detail_code == "xml_depth_limit"

    many_nodes = ("<n>" + "<x/>" * MAX_XML_ELEMENTS + "</n>").encode()
    node_result = inspect_office(_ooxml_with_core_properties(many_nodes))
    assert node_result.status is OfficeInspectionStatus.LIMIT
    assert node_result.detail_code == "xml_element_limit"


@pytest.mark.parametrize(
    "kind,detail_code",
    (
        ("fat_cycle", "cfb_chain_cycle"),
        ("fat_out_of_bounds", "cfb_chain_reference_invalid"),
        ("minifat_cycle", "cfb_chain_cycle"),
        ("minifat_out_of_bounds", "cfb_chain_reference_invalid"),
        ("difat_cycle", "cfb_difat_chain_invalid"),
        ("difat_out_of_bounds", "cfb_sector_reference_invalid"),
    ),
)
def test_cfb_rejects_cyclic_or_out_of_bounds_chains(kind: str, detail_code: str) -> None:
    result = inspect_office(_malformed_cfb(kind))
    assert result.status is OfficeInspectionStatus.INVALID
    assert result.detail_code == detail_code


def test_cfb_aberrant_filetime_returns_typed_invalid_status() -> None:
    payload = _regular_cfb(
        {"\x05SummaryInformation": _filetime_summary_information(0xFFFFFFFFFFFFFFFF)}
    )
    result = inspect_office(payload)
    assert result.status is OfficeInspectionStatus.INVALID
    assert result.detail_code == "cfb_filetime_invalid"


def test_project_module_quota_stops_before_collecting_unbounded_matches() -> None:
    project = "".join(f"Module=Mod{index:03d}\r\n" for index in range(257)).encode()
    result = inspect_office(_regular_cfb({"PROJECT": project}))
    assert result.status is OfficeInspectionStatus.LIMIT
    assert result.detail_code == "office_module_count_limit"


def test_project_module_names_longer_than_the_bound_are_ignored() -> None:
    result = inspect_office(
        _regular_cfb(
            {
                "dir": _synthetic_vba_dir(),
                "Module1": _raw_vba_container(b"Sub Stub()\r\nEnd Sub"),
                "PROJECT": b"Module=" + b"M" * 1024 + b"\r\n",
            }
        )
    )
    assert result.status is OfficeInspectionStatus.SUCCEEDED
    assert result.module_names == ("Module1",)
