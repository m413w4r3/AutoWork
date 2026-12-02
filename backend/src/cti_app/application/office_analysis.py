"""Bounded, dependency-free static inspection of Office and RTF documents.

This module never executes macros. It reads only bounded container metadata and
decompresses VBA source containers in memory.
"""

from __future__ import annotations

import hashlib
import re
import struct
import zlib
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any
from xml.etree import ElementTree
from xml.parsers import expat

OFFICE_INSPECTION_VERSION = "autowork-office-inspect-v1"
OFFICE_INSPECTION_RESULT_SCHEMA = "office-inspection-result.v1"

MAX_SAMPLE_BYTES = 64 * 1024 * 1024
MAX_ZIP_ENTRIES = 2_000
MAX_ZIP_MEMBER_BYTES = 4 * 1024 * 1024
MAX_ZIP_TOTAL_BYTES = 24 * 1024 * 1024
MAX_ZIP_RATIO = 200
MAX_CFB_SECTORS = 131_072
MAX_CFB_MINIFAT_SECTORS = 8_192
MAX_CFB_STREAMS = 2_000
MAX_CFB_STREAM_BYTES = 8 * 1024 * 1024
MAX_VBA_PROJECT_BYTES = 8 * 1024 * 1024
MAX_VBA_SOURCE_BYTES = 2 * 1024 * 1024
MAX_OFFICE_OBJECTS = 128
MAX_RELATIONSHIPS = 256
MAX_MODULES = 256
MAX_XML_DEPTH = 64
MAX_XML_ELEMENTS = 100_000
MAX_TEXT_SCAN_BYTES = 12 * 1024 * 1024
MAX_RESULT_TEXT_CHARS = 2_048

_CFB_MAGIC = bytes.fromhex("D0CF11E0A1B11AE1")
_ZIP_MAGIC = (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")
_RTF_PREFIX = re.compile(rb"^\s*\{\\rtf[0-9]?", re.I)
_SAFE_MODULE_NAME = re.compile(r"^[^\x00-\x1f\x7f\\/:*?\"<>|]{1,256}$")
_AUTOEXEC_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (name, re.compile(rf"\b{re.escape(name)}\b", re.I))
    for name in (
        "AutoOpen",
        "Auto_Close",
        "Auto_Exec",
        "Auto_Open",
        "Document_Open",
        "Document_Close",
        "Workbook_Open",
        "Workbook_Activate",
        "Workbook_BeforeClose",
        "Presentation_Open",
        "Auto_Open",
    )
)
_SUSPICIOUS_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (name, re.compile(pattern, re.I))
    for name, pattern in (
        ("Shell", r"\bShell\b"),
        ("WScript.Shell", r"\bWScript\s*\.\s*Shell\b"),
        ("CreateObject", r"\bCreateObject\b"),
        ("GetObject", r"\bGetObject\b"),
        ("URLDownloadToFile", r"\bURLDownloadToFile(?:A|W)?\b"),
        ("XMLHTTP", r"\b(?:MSXML2?\.)?XMLHTTP\b"),
        ("WinHttpRequest", r"\bWinHttpRequest\b"),
        ("ADODB.Stream", r"\bADODB\s*\.\s*Stream\b"),
        ("PowerShell", r"\bPowerShell\b"),
        ("RegWrite", r"\bRegWrite\b"),
        ("ExecuteExcel4Macro", r"\bExecuteExcel4Macro\b"),
        ("VirtualAlloc", r"\bVirtualAlloc\b"),
        ("WriteProcessMemory", r"\bWriteProcessMemory\b"),
        ("ShellExecute", r"\bShellExecute(?:A|W)?\b"),
    )
)
_DDE_PATTERN = re.compile(r"\bDDE(?:AUTO)?\b", re.I)
_INCLUDE_PICTURE_PATTERN = re.compile(r"\bINCLUDEPICTURE\b", re.I)
_PROJECT_MODULE_PATTERN = re.compile(
    r"^(?:Module|Class|Document|BaseClass)\s*=\s*([^/\r\n]{1,256})(?=[/\r\n]|\Z)",
    re.I | re.M,
)
_VBA_MODULE_RECORDS = {0x0019: "module_name", 0x001A: "stream_name"}


class OfficeInspectionStatus(StrEnum):
    SUCCEEDED = "SUCCEEDED"
    UNSUPPORTED = "UNSUPPORTED"
    INVALID = "INVALID"
    LIMIT = "LIMIT"
    PARTIAL = "PARTIAL"


@dataclass(frozen=True, slots=True)
class OfficeInspectionResult:
    status: OfficeInspectionStatus
    container_magic: str
    format: str
    vba_present: bool = False
    module_names: tuple[str, ...] = ()
    autoexec_indicators: tuple[str, ...] = ()
    suspicious_calls: tuple[str, ...] = ()
    external_relationships: tuple[dict[str, str], ...] = ()
    remote_templates: tuple[str, ...] = ()
    embedded_objects: tuple[dict[str, Any], ...] = ()
    properties: dict[str, str] = field(default_factory=dict)
    dde_present: bool = False
    includepicture_present: bool = False
    encrypted_or_protected: bool = False
    protection_indicators: tuple[str, ...] = ()
    truncated: bool = False
    detail_code: str | None = None

    def as_json(self) -> dict[str, Any]:
        return {
            "schema_version": OFFICE_INSPECTION_RESULT_SCHEMA,
            "status": self.status.value,
            "container_magic": self.container_magic,
            "format": self.format,
            "vba_present": self.vba_present,
            "module_names": list(self.module_names),
            "autoexec_indicators": list(self.autoexec_indicators),
            "suspicious_calls": list(self.suspicious_calls),
            "external_relationships": [dict(item) for item in self.external_relationships],
            "remote_templates": list(self.remote_templates),
            "embedded_objects": [dict(item) for item in self.embedded_objects],
            "properties": dict(self.properties),
            "dde_present": self.dde_present,
            "includepicture_present": self.includepicture_present,
            "encrypted_or_protected": self.encrypted_or_protected,
            "protection_indicators": list(self.protection_indicators),
            "truncated": self.truncated,
            "detail_code": self.detail_code,
        }


class _OfficeParseError(ValueError):
    def __init__(self, status: OfficeInspectionStatus, reason: str) -> None:
        super().__init__(reason)
        self.status = status
        self.reason = reason


@dataclass(frozen=True, slots=True)
class _ZipEntry:
    name: str
    flags: int
    method: int
    crc32: int
    compressed_size: int
    uncompressed_size: int
    local_offset: int


class _BoundedZip:
    """Small ZIP reader for stored/deflated members; no filesystem extraction."""

    def __init__(self, payload: bytes) -> None:
        self.payload = payload
        self.entries = self._central_directory()
        self._by_name = {entry.name: entry for entry in self.entries}
        self._read_total = 0

    def _central_directory(self) -> tuple[_ZipEntry, ...]:
        data = self.payload
        search_start = max(0, len(data) - 65_557)
        eocd = data.rfind(b"PK\x05\x06", search_start)
        if eocd < 0 or eocd + 22 > len(data):
            raise _OfficeParseError(OfficeInspectionStatus.INVALID, "zip_eocd_missing")
        disk, central_disk, entries_disk, entry_count, central_size, central_offset = (
            struct.unpack_from("<HHHHII", data, eocd + 4)
        )
        comment_length = struct.unpack_from("<H", data, eocd + 20)[0]
        if eocd + 22 + comment_length != len(data):
            raise _OfficeParseError(OfficeInspectionStatus.INVALID, "zip_eocd_invalid")
        if disk or central_disk or entries_disk != entry_count:
            raise _OfficeParseError(OfficeInspectionStatus.UNSUPPORTED, "zip_multidisk_unsupported")
        if entry_count == 0xFFFF or central_size == 0xFFFFFFFF or central_offset == 0xFFFFFFFF:
            raise _OfficeParseError(OfficeInspectionStatus.UNSUPPORTED, "zip64_unsupported")
        if entry_count > MAX_ZIP_ENTRIES:
            raise _OfficeParseError(OfficeInspectionStatus.LIMIT, "zip_entry_count_limit")
        central_end = central_offset + central_size
        if central_offset < 0 or central_end > eocd or central_end < central_offset:
            raise _OfficeParseError(OfficeInspectionStatus.INVALID, "zip_central_directory_bounds")
        entries: list[_ZipEntry] = []
        seen_names: set[str] = set()
        cursor = central_offset
        for _ in range(entry_count):
            if cursor + 46 > central_end or data[cursor : cursor + 4] != b"PK\x01\x02":
                raise _OfficeParseError(OfficeInspectionStatus.INVALID, "zip_central_entry_invalid")
            flags, method = struct.unpack_from("<HH", data, cursor + 8)
            crc, compressed, uncompressed = struct.unpack_from("<III", data, cursor + 16)
            name_length, extra_length, comment_len = struct.unpack_from("<HHH", data, cursor + 28)
            disk_start = struct.unpack_from("<H", data, cursor + 34)[0]
            local_offset = struct.unpack_from("<I", data, cursor + 42)[0]
            end = cursor + 46 + name_length + extra_length + comment_len
            if end > central_end or disk_start != 0:
                raise _OfficeParseError(OfficeInspectionStatus.INVALID, "zip_central_entry_bounds")
            raw_name = data[cursor + 46 : cursor + 46 + name_length]
            try:
                name = raw_name.decode("utf-8" if flags & 0x0800 else "cp437")
            except UnicodeDecodeError as exc:
                raise _OfficeParseError(
                    OfficeInspectionStatus.INVALID, "zip_filename_invalid"
                ) from exc
            _validate_zip_path(name)
            if name in seen_names:
                raise _OfficeParseError(OfficeInspectionStatus.INVALID, "zip_duplicate_path")
            seen_names.add(name)
            if flags & 0x0001:
                raise _OfficeParseError(
                    OfficeInspectionStatus.UNSUPPORTED, "zip_encryption_unsupported"
                )
            if method not in {0, 8}:
                raise _OfficeParseError(
                    OfficeInspectionStatus.UNSUPPORTED, "zip_compression_unsupported"
                )
            if uncompressed > MAX_ZIP_MEMBER_BYTES:
                raise _OfficeParseError(OfficeInspectionStatus.LIMIT, "zip_member_size_limit")
            if uncompressed and (compressed == 0 or uncompressed > compressed * MAX_ZIP_RATIO):
                raise _OfficeParseError(OfficeInspectionStatus.LIMIT, "zip_compression_ratio_limit")
            if (
                local_offset + 30 > len(data)
                or data[local_offset : local_offset + 4] != b"PK\x03\x04"
            ):
                raise _OfficeParseError(OfficeInspectionStatus.INVALID, "zip_local_header_missing")
            entries.append(
                _ZipEntry(name, flags, method, crc, compressed, uncompressed, local_offset)
            )
            cursor = end
        if cursor != central_end:
            raise _OfficeParseError(
                OfficeInspectionStatus.INVALID, "zip_central_directory_size_mismatch"
            )
        return tuple(entries)

    def read(self, name: str) -> bytes:
        entry = self._by_name.get(name)
        if entry is None:
            raise KeyError(name)
        data = self.payload
        local = entry.local_offset
        local_name_length, local_extra_length = struct.unpack_from("<HH", data, local + 26)
        local_name_start = local + 30
        local_data_start = local_name_start + local_name_length + local_extra_length
        local_data_end = local_data_start + entry.compressed_size
        if local_data_end > len(data):
            raise _OfficeParseError(OfficeInspectionStatus.INVALID, "zip_member_bounds")
        raw_local_name = data[local_name_start : local_name_start + local_name_length]
        try:
            decoded_local_name = raw_local_name.decode("utf-8" if entry.flags & 0x0800 else "cp437")
        except UnicodeDecodeError as exc:
            raise _OfficeParseError(
                OfficeInspectionStatus.INVALID, "zip_local_filename_invalid"
            ) from exc
        if decoded_local_name != entry.name:
            raise _OfficeParseError(OfficeInspectionStatus.INVALID, "zip_local_name_mismatch")
        local_flags, local_method = struct.unpack_from("<HH", data, local + 6)
        if local_flags != entry.flags or local_method != entry.method:
            raise _OfficeParseError(OfficeInspectionStatus.INVALID, "zip_local_metadata_mismatch")
        self._read_total += entry.uncompressed_size
        if self._read_total > MAX_ZIP_TOTAL_BYTES:
            raise _OfficeParseError(OfficeInspectionStatus.LIMIT, "zip_total_uncompressed_limit")
        compressed_data = data[local_data_start:local_data_end]
        if entry.method == 0:
            result = compressed_data
        else:
            try:
                inflater = zlib.decompressobj(-zlib.MAX_WBITS)
                result = inflater.decompress(compressed_data, entry.uncompressed_size + 1)
                if len(result) > entry.uncompressed_size or inflater.unconsumed_tail:
                    raise _OfficeParseError(OfficeInspectionStatus.LIMIT, "zip_decompression_limit")
                result += inflater.flush(entry.uncompressed_size + 1 - len(result))
            except zlib.error as exc:
                raise _OfficeParseError(
                    OfficeInspectionStatus.INVALID, "zip_deflate_invalid"
                ) from exc
            if not inflater.eof or inflater.unused_data or inflater.unconsumed_tail:
                raise _OfficeParseError(OfficeInspectionStatus.INVALID, "zip_deflate_trailing_data")
        if (
            len(result) != entry.uncompressed_size
            or (zlib.crc32(result) & 0xFFFFFFFF) != entry.crc32
        ):
            raise _OfficeParseError(OfficeInspectionStatus.INVALID, "zip_member_integrity_failed")
        return result


def _validate_zip_path(name: str) -> None:
    if (
        not name
        or len(name) > 1024
        or name.startswith(("/", "\\"))
        or "\\" in name
        or ":" in name
        or any(ord(char) < 32 or ord(char) == 127 for char in name)
        or any(part in {"", ".", ".."} for part in name.rstrip("/").split("/"))
    ):
        raise _OfficeParseError(OfficeInspectionStatus.INVALID, "zip_path_unsafe")


@dataclass(frozen=True, slots=True)
class _CfbEntry:
    name: str
    kind: int
    left: int
    right: int
    child: int
    first_sector: int
    size: int
    path: str = ""


class _CompoundFile:
    FREE = 0xFFFFFFFF
    END = 0xFFFFFFFE
    FAT = 0xFFFFFFFD
    DIFAT = 0xFFFFFFFC
    NO_STREAM = 0xFFFFFFFF

    def __init__(self, payload: bytes) -> None:
        self.payload = payload
        self.sector_size, self.mini_sector_size, self.mini_cutoff = self._header()
        self.sector_count = (len(payload) - self.sector_size) // self.sector_size
        if self.sector_count > MAX_CFB_SECTORS:
            raise _OfficeParseError(OfficeInspectionStatus.LIMIT, "cfb_sector_limit")
        self.fat = self._read_fat()
        self.directory = self._read_directory()
        self.entries = self._name_directory_entries()
        self._entry_by_path = {
            entry.path.casefold(): entry for entry in self.entries if entry.kind == 2
        }
        self._mini_fat = self._read_mini_fat()
        root = next((entry for entry in self.directory if entry.kind == 5), None)
        self._mini_stream = self._read_regular_stream(root) if root is not None else b""

    def _header(self) -> tuple[int, int, int]:
        data = self.payload
        if len(data) < 512 or data[:8] != _CFB_MAGIC:
            raise _OfficeParseError(OfficeInspectionStatus.INVALID, "cfb_header_invalid")
        major = struct.unpack_from("<H", data, 26)[0]
        byte_order = struct.unpack_from("<H", data, 28)[0]
        sector_shift, mini_shift = struct.unpack_from("<HH", data, 30)
        if byte_order != 0xFFFE or major not in {3, 4} or sector_shift not in {9, 12}:
            raise _OfficeParseError(OfficeInspectionStatus.INVALID, "cfb_header_unsupported")
        if (major, sector_shift) not in {(3, 9), (4, 12)} or mini_shift != 6:
            raise _OfficeParseError(
                OfficeInspectionStatus.UNSUPPORTED, "cfb_sector_layout_unsupported"
            )
        sector_size = 1 << sector_shift
        if len(data) < sector_size or (len(data) - sector_size) % sector_size:
            raise _OfficeParseError(OfficeInspectionStatus.INVALID, "cfb_file_alignment_invalid")
        if struct.unpack_from("<I", data, 56)[0] != 4096:
            raise _OfficeParseError(OfficeInspectionStatus.INVALID, "cfb_mini_cutoff_invalid")
        return sector_size, 1 << mini_shift, 4096

    def _sector(self, sector_id: int) -> bytes:
        if not 0 <= sector_id < self.sector_count:
            raise _OfficeParseError(OfficeInspectionStatus.INVALID, "cfb_sector_reference_invalid")
        offset = (sector_id + 1) * self.sector_size
        return self.payload[offset : offset + self.sector_size]

    def _read_difat(self) -> list[int]:
        data = self.payload
        fat_count = struct.unpack_from("<I", data, 44)[0]
        if fat_count > MAX_CFB_SECTORS:
            raise _OfficeParseError(OfficeInspectionStatus.LIMIT, "cfb_fat_sector_limit")
        difat = [struct.unpack_from("<I", data, 76 + 4 * index)[0] for index in range(109)]
        fat_ids = [sector for sector in difat if sector != self.FREE]
        current = struct.unpack_from("<I", data, 68)[0]
        difat_count = struct.unpack_from("<I", data, 72)[0]
        seen: set[int] = set()
        for _ in range(difat_count):
            if current in {self.END, self.FREE} or current in seen:
                raise _OfficeParseError(OfficeInspectionStatus.INVALID, "cfb_difat_chain_invalid")
            seen.add(current)
            sector = self._sector(current)
            values = struct.unpack(f"<{self.sector_size // 4}I", sector)
            fat_ids.extend(item for item in values[:-1] if item != self.FREE)
            current = values[-1]
        if len(fat_ids) != fat_count or len(set(fat_ids)) != len(fat_ids):
            raise _OfficeParseError(OfficeInspectionStatus.INVALID, "cfb_fat_directory_invalid")
        if any(item >= self.sector_count for item in fat_ids):
            raise _OfficeParseError(OfficeInspectionStatus.INVALID, "cfb_fat_sector_invalid")
        return fat_ids

    def _read_fat(self) -> tuple[int, ...]:
        fat_ids = self._read_difat()
        values: list[int] = []
        for sector_id in fat_ids:
            values.extend(struct.unpack(f"<{self.sector_size // 4}I", self._sector(sector_id)))
        if len(values) < self.sector_count:
            raise _OfficeParseError(OfficeInspectionStatus.INVALID, "cfb_fat_too_short")
        return tuple(values[: self.sector_count])

    def _chain(self, first: int, table: tuple[int, ...], *, maximum: int) -> tuple[int, ...]:
        if first in {self.END, self.FREE}:
            return ()
        result: list[int] = []
        seen: set[int] = set()
        current = first
        while current != self.END:
            if current in {self.FREE, self.FAT, self.DIFAT} or current >= len(table):
                raise _OfficeParseError(
                    OfficeInspectionStatus.INVALID, "cfb_chain_reference_invalid"
                )
            if current in seen:
                raise _OfficeParseError(OfficeInspectionStatus.INVALID, "cfb_chain_cycle")
            seen.add(current)
            result.append(current)
            if len(result) > maximum:
                raise _OfficeParseError(OfficeInspectionStatus.LIMIT, "cfb_chain_length_limit")
            current = table[current]
        return tuple(result)

    def _read_regular_bytes(self, first: int, size: int, *, maximum_bytes: int) -> bytes:
        if size < 0 or size > maximum_bytes:
            raise _OfficeParseError(OfficeInspectionStatus.LIMIT, "cfb_stream_size_limit")
        if size == 0:
            return b""
        chain = self._chain(
            first, self.fat, maximum=(size + self.sector_size - 1) // self.sector_size
        )
        if len(chain) * self.sector_size < size:
            raise _OfficeParseError(OfficeInspectionStatus.INVALID, "cfb_stream_chain_short")
        return b"".join(self._sector(sid) for sid in chain)[:size]

    def _read_regular_stream(self, entry: _CfbEntry | None) -> bytes:
        if entry is None:
            return b""
        return self._read_regular_bytes(
            entry.first_sector, entry.size, maximum_bytes=MAX_ZIP_TOTAL_BYTES
        )

    def _read_directory(self) -> tuple[_CfbEntry, ...]:
        first = struct.unpack_from("<I", self.payload, 48)[0]
        chain = self._chain(first, self.fat, maximum=MAX_CFB_SECTORS)
        if len(chain) * self.sector_size // 128 > MAX_CFB_STREAMS:
            raise _OfficeParseError(OfficeInspectionStatus.LIMIT, "cfb_directory_entry_limit")
        raw = b"".join(self._sector(sid) for sid in chain)
        if len(raw) % 128:
            raise _OfficeParseError(
                OfficeInspectionStatus.INVALID, "cfb_directory_alignment_invalid"
            )
        entries: list[_CfbEntry] = []
        for offset in range(0, len(raw), 128):
            row = raw[offset : offset + 128]
            kind = row[66]
            if kind == 0:
                entries.append(
                    _CfbEntry("", 0, self.NO_STREAM, self.NO_STREAM, self.NO_STREAM, self.END, 0)
                )
                continue
            name_length = struct.unpack_from("<H", row, 64)[0]
            if kind not in {1, 2, 5} or name_length < 2 or name_length > 64 or name_length % 2:
                raise _OfficeParseError(
                    OfficeInspectionStatus.INVALID, "cfb_directory_entry_invalid"
                )
            try:
                name = row[: name_length - 2].decode("utf-16le")
            except UnicodeDecodeError as exc:
                raise _OfficeParseError(
                    OfficeInspectionStatus.INVALID, "cfb_directory_name_invalid"
                ) from exc
            left, right, child = struct.unpack_from("<III", row, 68)
            first_sector = struct.unpack_from("<I", row, 116)[0]
            size = struct.unpack_from("<Q", row, 120)[0]
            if struct.unpack_from("<H", self.payload, 26)[0] == 3 and size >> 32:
                raise _OfficeParseError(OfficeInspectionStatus.INVALID, "cfb_stream_size_invalid")
            if size > MAX_CFB_STREAM_BYTES and kind == 2:
                # Large non-VBA document streams need not be materialized. Keep
                # their directory metadata so format and protection can be read.
                pass
            entries.append(_CfbEntry(name, kind, left, right, child, first_sector, size))
        if not entries or entries[0].kind != 5:
            raise _OfficeParseError(OfficeInspectionStatus.INVALID, "cfb_root_entry_missing")
        return tuple(entries)

    def _name_directory_entries(self) -> tuple[_CfbEntry, ...]:
        named: list[_CfbEntry] = []
        visited: set[int] = set()

        stack: list[tuple[int, str, bool]] = [(self.directory[0].child, "", False)]
        while stack:
            index, parent, visit = stack.pop()
            if index == self.NO_STREAM:
                continue
            if index >= len(self.directory):
                raise _OfficeParseError(
                    OfficeInspectionStatus.INVALID, "cfb_directory_tree_invalid"
                )
            entry = self.directory[index]
            if visit:
                if entry.kind in {1, 2}:
                    path = f"{parent}/{entry.name}" if parent else entry.name
                    named.append(
                        _CfbEntry(
                            entry.name,
                            entry.kind,
                            entry.left,
                            entry.right,
                            entry.child,
                            entry.first_sector,
                            entry.size,
                            path,
                        )
                    )
                continue
            if index in visited:
                raise _OfficeParseError(
                    OfficeInspectionStatus.INVALID, "cfb_directory_tree_invalid"
                )
            visited.add(index)
            path = f"{parent}/{entry.name}" if parent else entry.name
            stack.append((entry.right, parent, False))
            if entry.kind == 1:
                stack.append((entry.child, path, False))
            stack.append((index, parent, True))
            stack.append((entry.left, parent, False))
        if len(named) > MAX_CFB_STREAMS:
            raise _OfficeParseError(OfficeInspectionStatus.LIMIT, "cfb_stream_count_limit")
        return tuple(named)

    def _read_mini_fat(self) -> tuple[int, ...]:
        first = struct.unpack_from("<I", self.payload, 60)[0]
        count = struct.unpack_from("<I", self.payload, 64)[0]
        if count > MAX_CFB_MINIFAT_SECTORS:
            raise _OfficeParseError(OfficeInspectionStatus.LIMIT, "cfb_mini_fat_limit")
        if count == 0:
            return ()
        chain = self._chain(first, self.fat, maximum=count)
        if len(chain) != count:
            raise _OfficeParseError(OfficeInspectionStatus.INVALID, "cfb_mini_fat_chain_invalid")
        data = b"".join(self._sector(sid) for sid in chain)
        return tuple(struct.unpack(f"<{len(data) // 4}I", data))

    def stream(self, entry: _CfbEntry) -> bytes:
        if entry.kind != 2:
            return b""
        if entry.size > MAX_CFB_STREAM_BYTES:
            raise _OfficeParseError(OfficeInspectionStatus.LIMIT, "cfb_stream_size_limit")
        if entry.size == 0:
            return b""
        if entry.size >= self.mini_cutoff:
            return self._read_regular_bytes(
                entry.first_sector, entry.size, maximum_bytes=MAX_CFB_STREAM_BYTES
            )
        if not self._mini_fat:
            raise _OfficeParseError(OfficeInspectionStatus.INVALID, "cfb_mini_fat_missing")
        chain = self._chain(
            entry.first_sector,
            self._mini_fat,
            maximum=(entry.size + self.mini_sector_size - 1) // self.mini_sector_size,
        )
        if len(chain) * self.mini_sector_size < entry.size:
            raise _OfficeParseError(OfficeInspectionStatus.INVALID, "cfb_mini_stream_chain_short")
        chunks: list[bytes] = []
        for mini_sector in chain:
            start = mini_sector * self.mini_sector_size
            end = start + self.mini_sector_size
            if end > len(self._mini_stream):
                raise _OfficeParseError(OfficeInspectionStatus.INVALID, "cfb_mini_stream_bounds")
            chunks.append(self._mini_stream[start:end])
        return b"".join(chunks)[: entry.size]

    def find(self, suffix: str) -> tuple[_CfbEntry, ...]:
        folded_suffix = suffix.casefold()
        return tuple(
            entry for entry in self.entries if entry.path.casefold().endswith(folded_suffix)
        )


def decompress_ms_ovba(data: bytes, *, output_limit: int = MAX_VBA_SOURCE_BYTES) -> bytes:
    """Decompress one MS-OVBA compressed container with strict size bounds."""
    if not isinstance(data, bytes) or len(data) > MAX_VBA_PROJECT_BYTES:
        raise _OfficeParseError(OfficeInspectionStatus.LIMIT, "vba_container_size_limit")
    if not data or data[0] != 0x01:
        raise _OfficeParseError(OfficeInspectionStatus.INVALID, "vba_container_signature_invalid")
    cursor = 1
    output = bytearray()
    while cursor < len(data):
        # CFB streams may contain padding after the final compressed chunk.
        if (
            cursor + 1 < len(data)
            and data[cursor] == 0
            and data[cursor + 1] == 0
            and all(value == 0 for value in data[cursor:])
        ):
            break
        if cursor + 2 > len(data):
            raise _OfficeParseError(OfficeInspectionStatus.INVALID, "vba_chunk_header_truncated")
        header = struct.unpack_from("<H", data, cursor)[0]
        cursor += 2
        if header & 0x7000 != 0x3000:
            raise _OfficeParseError(OfficeInspectionStatus.INVALID, "vba_chunk_signature_invalid")
        chunk_size = (header & 0x0FFF) + 3
        chunk_end = cursor + chunk_size - 2
        if chunk_end > len(data) or chunk_size < 3:
            raise _OfficeParseError(OfficeInspectionStatus.INVALID, "vba_chunk_bounds_invalid")
        chunk_start = len(output)
        if header & 0x8000 == 0:
            raw = data[cursor:chunk_end]
            if len(raw) > 4096:
                raise _OfficeParseError(OfficeInspectionStatus.INVALID, "vba_raw_chunk_too_large")
            output.extend(raw)
        else:
            while cursor < chunk_end:
                flags = data[cursor]
                cursor += 1
                for bit in range(8):
                    if cursor >= chunk_end:
                        break
                    if flags & (1 << bit) == 0:
                        output.append(data[cursor])
                        cursor += 1
                    else:
                        if cursor + 2 > chunk_end:
                            raise _OfficeParseError(
                                OfficeInspectionStatus.INVALID, "vba_copy_token_truncated"
                            )
                        token = struct.unpack_from("<H", data, cursor)[0]
                        cursor += 2
                        chunk_position = len(output) - chunk_start
                        offset_bits = max(4, (max(1, chunk_position) - 1).bit_length())
                        length_bits = 16 - offset_bits
                        length_mask = (1 << length_bits) - 1
                        copy_length = (token & length_mask) + 3
                        copy_offset = (token >> length_bits) + 1
                        if copy_offset > chunk_position or chunk_position + copy_length > 4096:
                            raise _OfficeParseError(
                                OfficeInspectionStatus.INVALID, "vba_copy_token_invalid"
                            )
                        for _ in range(copy_length):
                            output.append(output[-copy_offset])
                    if len(output) > output_limit:
                        raise _OfficeParseError(
                            OfficeInspectionStatus.LIMIT, "vba_source_size_limit"
                        )
        if len(output) - chunk_start > 4096:
            raise _OfficeParseError(OfficeInspectionStatus.INVALID, "vba_chunk_output_too_large")
        if len(output) > output_limit:
            raise _OfficeParseError(OfficeInspectionStatus.LIMIT, "vba_source_size_limit")
        cursor = chunk_end
    return bytes(output)


def _read_vba_directory(payload: bytes) -> tuple[dict[str, int | str], ...]:
    """Recover module and stream names plus source offsets from bounded dir data."""
    data = decompress_ms_ovba(payload)
    records: list[dict[str, int | str]] = []
    current: dict[str, int | str] = {}
    cursor = 0
    while cursor + 6 <= len(data):
        record_id = struct.unpack_from("<H", data, cursor)[0]
        if record_id in _VBA_MODULE_RECORDS:
            size = struct.unpack_from("<I", data, cursor + 2)[0]
            start = cursor + 6
            end = start + size
            if 0 < size <= 1024 and end <= len(data):
                text = _decode_vba_text(data[start:end]).strip("\x00\r\n ")
                if _safe_module_name(text):
                    current[_VBA_MODULE_RECORDS[record_id]] = text
                    cursor = end
                    continue
        if record_id == 0x0031 and cursor + 10 <= len(data):
            size = struct.unpack_from("<I", data, cursor + 2)[0]
            if size == 4:
                current["text_offset"] = struct.unpack_from("<I", data, cursor + 6)[0]
        if record_id == 0x002B:
            if current:
                records.append(current)
                current = {}
        cursor += 1
    if current:
        records.append(current)
    return tuple(records[:MAX_MODULES])


def _decode_vba_text(data: bytes) -> str:
    for encoding in ("utf-8", "cp1252", "latin-1"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1", errors="replace")


def _safe_module_name(value: str) -> bool:
    return bool(_SAFE_MODULE_NAME.fullmatch(value))


def _properties_from_cfb(cfb: _CompoundFile) -> dict[str, str]:
    properties: dict[str, str] = {}
    summary = next(iter(cfb.find("\x05SummaryInformation")), None)
    if summary is None:
        summary = next(
            (entry for entry in cfb.entries if entry.name.casefold() == "\x05summaryinformation"),
            None,
        )
    if summary is None:
        return properties
    data = cfb.stream(summary)
    if len(data) < 48 or data[:2] != b"\xfe\xff":
        return properties
    section_count = struct.unpack_from("<I", data, 24)[0]
    if section_count < 1 or section_count > 8 or 28 + section_count * 20 > len(data):
        return properties
    section_offset = struct.unpack_from("<I", data, 44)[0]
    if section_offset + 8 > len(data):
        return properties
    section_size, count = struct.unpack_from("<II", data, section_offset)
    if section_size > len(data) - section_offset or count > 256 or 8 + count * 8 > section_size:
        return properties
    entry_map = {
        struct.unpack_from("<I", data, section_offset + 8 + index * 8)[0]: struct.unpack_from(
            "<I", data, section_offset + 12 + index * 8
        )[0]
        for index in range(count)
    }
    for property_id, name in ((4, "author"), (12, "created_at"), (13, "modified_at")):
        offset = entry_map.get(property_id)
        if offset is None or offset + 4 > section_size:
            continue
        absolute = section_offset + offset
        variant_type = struct.unpack_from("<I", data, absolute)[0]
        if variant_type == 30 and absolute + 8 <= len(data):
            length = min(struct.unpack_from("<I", data, absolute + 4)[0], 1024)
            raw = data[absolute + 8 : absolute + 8 + length].split(b"\x00", 1)[0]
            properties[name] = _bounded_text(raw.decode("cp1252", errors="replace"))
        elif variant_type == 31 and absolute + 8 <= len(data):
            length = min(struct.unpack_from("<I", data, absolute + 4)[0], 512)
            raw = data[absolute + 8 : absolute + 8 + length * 2]
            properties[name] = _bounded_text(
                raw.decode("utf-16le", errors="replace").rstrip("\x00")
            )
        elif variant_type == 64 and absolute + 12 <= len(data):
            ticks = struct.unpack_from("<Q", data, absolute + 4)[0]
            if ticks:
                try:
                    instant = datetime(1601, 1, 1, tzinfo=UTC) + timedelta(
                        microseconds=ticks // 10
                    )
                except (OverflowError, ValueError) as exc:
                    raise _OfficeParseError(
                        OfficeInspectionStatus.INVALID, "cfb_filetime_invalid"
                    ) from exc
                properties[name] = instant.isoformat().replace("+00:00", "Z")
    return properties


def _cfb_office_format(cfb: _CompoundFile) -> str:
    names = {entry.name.casefold() for entry in cfb.entries}
    if "worddocument" in names:
        return "doc"
    if "workbook" in names or "book" in names:
        return "xls"
    if "powerpoint document" in names:
        return "ppt"
    if "encryptedpackage" in names and "encryptioninfo" in names:
        return "ooxml_encrypted"
    return "cfb"


def _ooxml_format(names: set[str]) -> str | None:
    if "[content_types].xml" not in names:
        return None
    if "word/document.xml" in names:
        return "docx"
    if "xl/workbook.xml" in names:
        return "xlsx"
    if "ppt/presentation.xml" in names:
        return "pptx"
    return None


def _zip_xml_files(archive: _BoundedZip) -> tuple[tuple[str, bytes], ...]:
    xml_names = [
        entry.name for entry in archive.entries if entry.name.casefold().endswith((".xml", ".rels"))
    ]
    return tuple((name, archive.read(name)) for name in xml_names)


def _read_core_properties(xml_files: tuple[tuple[str, bytes], ...]) -> dict[str, str]:
    core = next((data for name, data in xml_files if name.casefold() == "docprops/core.xml"), None)
    if core is None:
        return {}
    root = _safe_xml(core)
    values: dict[str, str] = {}
    for element in root.iter():
        local_name = (
            element.tag.rsplit("}", 1)[-1].casefold() if isinstance(element.tag, str) else ""
        )
        target = {
            "creator": "author",
            "created": "created_at",
            "modified": "modified_at",
            "lastmodifiedby": "last_modified_by",
        }.get(local_name)
        if target and element.text:
            values[target] = _bounded_text(element.text.strip())
    return values


def _safe_xml(data: bytes) -> ElementTree.Element:
    if len(data) > MAX_ZIP_MEMBER_BYTES:
        raise _OfficeParseError(OfficeInspectionStatus.LIMIT, "xml_size_limit")
    if data.startswith(
        (
            b"\x00\x00\xfe\xff",
            b"\xff\xfe\x00\x00",
            b"\x00\x00\x00<",
            b"<\x00\x00\x00",
        )
    ):
        raise _OfficeParseError(OfficeInspectionStatus.INVALID, "xml_encoding_unsupported")

    parser = expat.ParserCreate(namespace_separator="}")
    parser.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)
    elements: list[ElementTree.Element] = []
    text_chunks: list[list[str]] = []
    has_children: list[bool] = []
    last_children: list[ElementTree.Element | None] = []
    root: ElementTree.Element | None = None
    element_count = 0

    def reject_doctype(*_args: object) -> None:
        raise _OfficeParseError(OfficeInspectionStatus.INVALID, "xml_doctype_forbidden")

    def reject_entity(*_args: object) -> None:
        raise _OfficeParseError(OfficeInspectionStatus.INVALID, "xml_entity_forbidden")

    def validate_declaration(
        _version: str, encoding: str | None, _standalone: int
    ) -> None:
        if encoding is not None and encoding.casefold().replace("_", "-") not in {
            "utf-8",
            "utf8",
            "utf-16",
            "utf-16le",
            "utf-16be",
        }:
            raise _OfficeParseError(OfficeInspectionStatus.INVALID, "xml_encoding_unsupported")

    def flush_text() -> None:
        if not text_chunks or not text_chunks[-1]:
            return
        content = "".join(text_chunks[-1])
        text_chunks[-1].clear()
        target = last_children[-1] if has_children[-1] else elements[-1]
        if target is None:
            return
        attribute = "tail" if has_children[-1] else "text"
        previous = getattr(target, attribute)
        setattr(target, attribute, (previous or "") + content)

    def expanded_name(name: str) -> str:
        if "}" not in name:
            return name
        namespace, local_name = name.split("}", 1)
        return f"{{{namespace}}}{local_name}"

    def start_element(name: str, attributes: dict[str, str]) -> None:
        nonlocal root, element_count
        depth = len(elements) + 1
        element_count += 1
        if depth > MAX_XML_DEPTH:
            raise _OfficeParseError(OfficeInspectionStatus.LIMIT, "xml_depth_limit")
        if element_count > MAX_XML_ELEMENTS:
            raise _OfficeParseError(OfficeInspectionStatus.LIMIT, "xml_element_limit")
        if elements:
            flush_text()
        element = ElementTree.Element(
            expanded_name(name),
            {expanded_name(key): value for key, value in attributes.items()},
        )
        if elements:
            elements[-1].append(element)
            has_children[-1] = True
            last_children[-1] = element
        else:
            root = element
        elements.append(element)
        text_chunks.append([])
        has_children.append(False)
        last_children.append(None)

    def end_element(_name: str) -> None:
        flush_text()
        elements.pop()
        text_chunks.pop()
        has_children.pop()
        last_children.pop()

    def character_data(value: str) -> None:
        if elements and value:
            text_chunks[-1].append(value)

    def reject_external_entity(*_args: object) -> int:
        raise _OfficeParseError(OfficeInspectionStatus.INVALID, "xml_external_entity_forbidden")

    parser.StartDoctypeDeclHandler = reject_doctype
    parser.EntityDeclHandler = reject_entity
    parser.ExternalEntityRefHandler = reject_external_entity
    parser.XmlDeclHandler = validate_declaration
    parser.StartElementHandler = start_element
    parser.EndElementHandler = end_element
    parser.CharacterDataHandler = character_data
    try:
        parser.Parse(data, True)
    except _OfficeParseError:
        raise
    except expat.ExpatError as exc:
        unknown_encoding = getattr(expat.errors, "XML_ERROR_UNKNOWN_ENCODING", None)
        reason = (
            "xml_encoding_unsupported"
            if unknown_encoding is not None and exc.code == unknown_encoding
            else "xml_document_invalid"
        )
        raise _OfficeParseError(OfficeInspectionStatus.INVALID, reason) from exc
    if root is None:
        raise _OfficeParseError(OfficeInspectionStatus.INVALID, "xml_document_invalid")
    return root


def _read_external_relationships(
    xml_files: tuple[tuple[str, bytes], ...],
) -> tuple[tuple[dict[str, str], ...], tuple[str, ...]]:
    relationships: list[dict[str, str]] = []
    templates: list[str] = []
    for name, raw in xml_files:
        if not name.casefold().endswith(".rels"):
            continue
        root = _safe_xml(raw)
        for node in root.iter():
            if not isinstance(node.tag, str) or node.tag.rsplit("}", 1)[-1] != "Relationship":
                continue
            attributes = {
                key.rsplit("}", 1)[-1].casefold(): value for key, value in node.attrib.items()
            }
            if attributes.get("targetmode", "").casefold() != "external":
                continue
            if len(relationships) >= MAX_RELATIONSHIPS:
                raise _OfficeParseError(OfficeInspectionStatus.LIMIT, "office_relationship_limit")
            target = _bounded_text(attributes.get("target", ""))
            relation_type = _bounded_text(attributes.get("type", ""))
            relationships.append(
                {"part": _bounded_text(name), "type": relation_type, "target": target}
            )
            if relation_type.casefold().endswith("/attachedtemplate"):
                templates.append(target)
    return tuple(relationships), tuple(templates)


def _text_indicators(blobs: tuple[bytes, ...]) -> tuple[bool, bool]:
    scanned = 0
    dde = False
    include_picture = False
    for blob in blobs:
        if scanned >= MAX_TEXT_SCAN_BYTES:
            break
        text = blob[: MAX_TEXT_SCAN_BYTES - scanned].decode("utf-8", errors="ignore")
        scanned += len(text.encode("utf-8", errors="ignore"))
        dde = dde or bool(_DDE_PATTERN.search(text))
        include_picture = include_picture or bool(_INCLUDE_PICTURE_PATTERN.search(text))
        if dde and include_picture:
            break
    return dde, include_picture


def _module_results(
    cfb: _CompoundFile,
) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...], str | None]:
    vba_entries = tuple(entry for entry in cfb.entries if "/vba/" in f"/{entry.path.casefold()}/")
    project_entries = tuple(entry for entry in cfb.entries if entry.name.casefold() == "project")
    dir_entries = tuple(entry for entry in vba_entries if entry.name.casefold() == "dir")
    project_names: list[str] = []
    for entry in project_entries[:4]:
        raw = cfb.stream(entry)
        text = raw.decode("cp1252", errors="replace")
        for match in _PROJECT_MODULE_PATTERN.finditer(text):
            name = match.group(1).strip()
            if not _safe_module_name(name):
                continue
            if len(project_names) >= MAX_MODULES:
                raise _OfficeParseError(OfficeInspectionStatus.LIMIT, "office_module_count_limit")
            project_names.append(name)
    dir_records: tuple[dict[str, int | str], ...] = ()
    detail_code: str | None = None
    for entry in dir_entries[:2]:
        try:
            dir_records = _read_vba_directory(cfb.stream(entry))
            if dir_records:
                break
        except _OfficeParseError as exc:
            if exc.status is OfficeInspectionStatus.LIMIT:
                raise
            detail_code = exc.reason
    names: list[str] = []
    code_names: list[str] = []
    offsets: dict[str, int] = {}
    for record in dir_records:
        module = record.get("module_name")
        stream_name = record.get("stream_name")
        if isinstance(module, str) and _safe_module_name(module):
            names.append(module)
        if isinstance(stream_name, str) and _safe_module_name(stream_name):
            code_names.append(stream_name)
            if isinstance(record.get("text_offset"), int):
                offsets[stream_name.casefold()] = int(record["text_offset"])
    names.extend(project_names)
    code_names.extend(project_names)
    unique_names = tuple(
        dict.fromkeys(_bounded_text(name) for name in names if _safe_module_name(name))
    )
    if len(unique_names) > MAX_MODULES:
        raise _OfficeParseError(OfficeInspectionStatus.LIMIT, "office_module_count_limit")
    calls: set[str] = set()
    autoexec: set[str] = set()
    for candidate in tuple(dict.fromkeys(code_names))[:MAX_MODULES]:
        stream = next(
            (entry for entry in vba_entries if entry.name.casefold() == candidate.casefold()), None
        )
        if stream is None:
            continue
        raw = cfb.stream(stream)
        offset = offsets.get(candidate.casefold(), 0)
        decoded: bytes | None = None
        for start in dict.fromkeys((offset, 0)):
            if start < len(raw) and raw[start] == 0x01:
                try:
                    decoded = decompress_ms_ovba(raw[start:])
                    break
                except _OfficeParseError as exc:
                    if exc.status is OfficeInspectionStatus.LIMIT:
                        raise
        if decoded is None:
            if raw:
                detail_code = detail_code or "vba_module_source_unavailable"
            continue
        code = _decode_vba_text(decoded)
        autoexec.update(name for name, pattern in _AUTOEXEC_PATTERNS if pattern.search(code))
        calls.update(name for name, pattern in _SUSPICIOUS_PATTERNS if pattern.search(code))
    if "WScript.Shell" in calls:
        calls.discard("Shell")
    return (
        tuple(sorted(unique_names, key=str.casefold)),
        tuple(sorted(autoexec)),
        tuple(sorted(calls)),
        detail_code,
    )


def _embedded_object(name: str, data: bytes) -> dict[str, Any]:
    return {
        "name": _bounded_text(name),
        "size_bytes": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
    }


def _bounded_text(value: str) -> str:
    cleaned = "".join(
        character if character in "\t\n\r" or ord(character) >= 32 else "�" for character in value
    )
    return cleaned[:MAX_RESULT_TEXT_CHARS]


def _zip_inspection(payload: bytes) -> OfficeInspectionResult:
    archive = _BoundedZip(payload)
    names = {entry.name.casefold() for entry in archive.entries}
    office_format = _ooxml_format(names)
    if office_format is None:
        return OfficeInspectionResult(
            OfficeInspectionStatus.UNSUPPORTED,
            "zip",
            "unknown",
            detail_code="office_zip_format_unsupported",
        )
    xml_files = _zip_xml_files(archive)
    vba_entries = [
        entry
        for entry in archive.entries
        if entry.name.casefold()
        in {"word/vbaproject.bin", "xl/vbaproject.bin", "ppt/vbaproject.bin"}
    ]
    if len(vba_entries) > 1:
        raise _OfficeParseError(OfficeInspectionStatus.INVALID, "office_vba_project_duplicate")
    module_names: tuple[str, ...] = ()
    autoexec: tuple[str, ...] = ()
    suspicious: tuple[str, ...] = ()
    vba_detail_code: str | None = None
    vba_present = bool(vba_entries)
    for entry in vba_entries:
        if entry.uncompressed_size > MAX_VBA_PROJECT_BYTES:
            raise _OfficeParseError(OfficeInspectionStatus.LIMIT, "office_vba_project_limit")
        vba_payload = archive.read(entry.name)
        try:
            nested = _CompoundFile(vba_payload)
            module_names, autoexec, suspicious, vba_detail_code = _module_results(nested)
        except _OfficeParseError as exc:
            if exc.status is OfficeInspectionStatus.LIMIT:
                raise
            # Presence of vbaProject.bin remains a positive macro indicator even
            # when its opaque project payload cannot be parsed.
            vba_detail_code = exc.reason
    relationships, templates = _read_external_relationships(xml_files)
    properties = _read_core_properties(xml_files)
    embedded: list[dict[str, Any]] = []
    for entry in archive.entries:
        folded = entry.name.casefold()
        if "/embeddings/" not in f"/{folded}" or folded.endswith("/"):
            continue
        if len(embedded) >= MAX_OFFICE_OBJECTS:
            raise _OfficeParseError(OfficeInspectionStatus.LIMIT, "office_object_count_limit")
        object_bytes = archive.read(entry.name)
        embedded.append(_embedded_object(entry.name, object_bytes))
    content = tuple(
        raw
        for name, raw in xml_files
        if name.casefold().endswith(("document.xml", "presentation.xml", "workbook.xml", ".rels"))
    )
    dde, include_picture = _text_indicators(content)
    encrypted = any(entry.flags & 0x0001 for entry in archive.entries)
    protections: list[str] = []
    for _name, raw in xml_files:
        lowered = raw.lower()
        for marker in (b"sheetprotection", b"workbookprotection", b"documentprotection"):
            if marker in lowered:
                protections.append(marker.decode("ascii"))
    return OfficeInspectionResult(
        OfficeInspectionStatus.PARTIAL if vba_detail_code else OfficeInspectionStatus.SUCCEEDED,
        "zip",
        office_format,
        vba_present=vba_present,
        module_names=module_names,
        autoexec_indicators=autoexec,
        suspicious_calls=suspicious,
        external_relationships=relationships,
        remote_templates=templates,
        embedded_objects=tuple(embedded),
        properties=properties,
        dde_present=dde,
        includepicture_present=include_picture,
        encrypted_or_protected=encrypted or bool(protections),
        protection_indicators=tuple(
            sorted(set(protections) | ({"zip_member_encrypted"} if encrypted else set()))
        ),
        truncated=vba_detail_code is not None,
        detail_code=vba_detail_code,
    )


def _cfb_inspection(payload: bytes) -> OfficeInspectionResult:
    cfb = _CompoundFile(payload)
    office_format = _cfb_office_format(cfb)
    indicators: list[str] = []
    names = {entry.name.casefold() for entry in cfb.entries}
    if "encryptioninfo" in names:
        indicators.append("EncryptionInfo")
    if "encryptedpackage" in names:
        indicators.append("EncryptedPackage")
    word_document = next(
        (entry for entry in cfb.entries if entry.name.casefold() == "worddocument"), None
    )
    if word_document is not None and word_document.size <= MAX_CFB_STREAM_BYTES:
        word = cfb.stream(word_document)
        if len(word) >= 12 and struct.unpack_from("<H", word, 10)[0] & 0x0100:
            indicators.append("WordDocument.fEncrypted")
    for entry in cfb.entries:
        if entry.name.casefold() not in {"workbook", "book"} or entry.size > MAX_CFB_STREAM_BYTES:
            continue
        workbook = cfb.stream(entry)
        if b"\x2f\x00" in workbook:
            indicators.append("Workbook.FILEPASS")
            break
    module_names, autoexec, suspicious, vba_detail_code = _module_results(cfb)
    vba_present = bool(
        any("/vba/" in f"/{entry.path.casefold()}/" for entry in cfb.entries)
        or any(entry.name.casefold() in {"_vba_project", "project"} for entry in cfb.entries)
        or module_names
    )
    properties = _properties_from_cfb(cfb)
    embedded: list[dict[str, Any]] = []
    for entry in cfb.entries:
        folded = entry.path.casefold()
        if "objectpool" not in folded and entry.name.casefold() not in {"package", "contents"}:
            continue
        if len(embedded) >= MAX_OFFICE_OBJECTS:
            raise _OfficeParseError(OfficeInspectionStatus.LIMIT, "office_object_count_limit")
        embedded.append(_embedded_object(entry.path, cfb.stream(entry)))
    text_blobs: list[bytes] = []
    for entry in cfb.entries:
        if entry.kind != 2 or entry.size > min(MAX_CFB_STREAM_BYTES, MAX_TEXT_SCAN_BYTES):
            continue
        if entry.name.casefold() in {"worddocument", "workbook", "book", "powerpoint document"}:
            text_blobs.append(cfb.stream(entry))
    dde, include_picture = _text_indicators(tuple(text_blobs))
    return OfficeInspectionResult(
        OfficeInspectionStatus.PARTIAL if vba_detail_code else OfficeInspectionStatus.SUCCEEDED,
        "ole_cfb",
        office_format,
        vba_present=vba_present,
        module_names=module_names,
        autoexec_indicators=autoexec,
        suspicious_calls=suspicious,
        embedded_objects=tuple(embedded),
        properties=properties,
        dde_present=dde,
        includepicture_present=include_picture,
        encrypted_or_protected=bool(indicators),
        protection_indicators=tuple(sorted(set(indicators))),
        truncated=vba_detail_code is not None,
        detail_code=vba_detail_code,
    )


def _rtf_inspection(payload: bytes) -> OfficeInspectionResult:
    text = payload.decode("latin-1", errors="replace")
    dde = bool(_DDE_PATTERN.search(text))
    include_picture = bool(_INCLUDE_PICTURE_PATTERN.search(text))
    embedded: list[dict[str, Any]] = []
    object_marker = re.compile(r"\\objdata\s+((?:[0-9a-fA-F\s]{2}){1,4194304})")
    for index, match in enumerate(object_marker.finditer(text)):
        if index >= MAX_OFFICE_OBJECTS:
            raise _OfficeParseError(OfficeInspectionStatus.LIMIT, "office_object_count_limit")
        compact = re.sub(r"\s+", "", match.group(1))
        if len(compact) % 2:
            compact = compact[:-1]
        try:
            raw = bytes.fromhex(compact)
        except ValueError:
            continue
        embedded.append(_embedded_object(f"rtf_object_{index + 1}", raw))
    return OfficeInspectionResult(
        OfficeInspectionStatus.SUCCEEDED,
        "rtf",
        "rtf",
        embedded_objects=tuple(embedded),
        dde_present=dde,
        includepicture_present=include_picture,
    )


def inspect_office(payload: bytes) -> OfficeInspectionResult:
    """Inspect an acquired document's bytes, returning deterministic bounded facts."""
    if not isinstance(payload, bytes):
        return OfficeInspectionResult(
            OfficeInspectionStatus.INVALID,
            "unknown",
            "unknown",
            detail_code="office_payload_must_be_bytes",
        )
    if len(payload) > MAX_SAMPLE_BYTES:
        return OfficeInspectionResult(
            OfficeInspectionStatus.LIMIT,
            "unknown",
            "unknown",
            truncated=True,
            detail_code="office_sample_size_limit",
        )
    try:
        if payload.startswith(_CFB_MAGIC):
            return _cfb_inspection(payload)
        if payload.startswith(_ZIP_MAGIC):
            return _zip_inspection(payload)
        if _RTF_PREFIX.match(payload[:32]):
            if len(payload) > MAX_TEXT_SCAN_BYTES:
                raise _OfficeParseError(OfficeInspectionStatus.LIMIT, "office_rtf_size_limit")
            return _rtf_inspection(payload)
        return OfficeInspectionResult(
            OfficeInspectionStatus.UNSUPPORTED,
            "unknown",
            "unknown",
            detail_code="office_format_unsupported",
        )
    except _OfficeParseError as exc:
        return OfficeInspectionResult(
            status=exc.status,
            container_magic=(
                "ole_cfb"
                if payload.startswith(_CFB_MAGIC)
                else "zip"
                if payload.startswith(_ZIP_MAGIC)
                else "rtf"
                if _RTF_PREFIX.match(payload[:32])
                else "unknown"
            ),
            format="unknown",
            truncated=exc.status is OfficeInspectionStatus.LIMIT,
            detail_code=exc.reason,
        )


__all__ = [
    "MAX_SAMPLE_BYTES",
    "OFFICE_INSPECTION_RESULT_SCHEMA",
    "OFFICE_INSPECTION_VERSION",
    "OfficeInspectionResult",
    "OfficeInspectionStatus",
    "decompress_ms_ovba",
    "inspect_office",
]
