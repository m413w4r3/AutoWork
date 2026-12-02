from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from cti_app.application.jobs import JobExecutionContext, JobHandler, JobParameters, JobRegistry
from cti_app.domain.investigation import ToolInvocationStatus
from cti_app.domain.local_analysis import (
    LOCAL_COMMAND_MAX_MONODIS_RANGE_BYTES,
    LOCAL_COMMAND_MAX_RANGE_BYTES,
    LOCAL_COMMAND_MAX_XXD_RANGE_BYTES,
)

CONFINED_ANALYSIS_JOB_KIND = "sample.confined_analysis.v1"
CONFINED_ANALYSIS_RESULT_SCHEMA = "confined-analysis-result.v2"
CONFINED_SCRIPT_SOURCE_BUCKET = "confined-script-sources"
CONFINED_SCRIPT_OUTPUTS_BUCKET = "confined-script-outputs"
CONFINED_SCRIPT_SOURCE_MIME = "text/x-python"
CONFINED_SCRIPT_ARCHIVE_MIME = "application/gzip"
CONFINED_SCRIPT_MAX_ARCHIVE_FILES = 32
CONFINED_SCRIPT_JOB_GRACE_SECONDS = 15.0
CONFINED_SCRIPT_INTERPRETERS: Mapping[str, str] = {"python3": "python3"}
CONFINED_SCRIPT_WALL_SECONDS_RANGE = (60.0, 300.0)
CONFINED_SCRIPT_CPU_SECONDS_RANGE = (30, 120)
CONFINED_SCRIPT_MEMORY_BYTES_RANGE = (256 * 1024 * 1024, 1024 * 1024 * 1024)
CONFINED_SCRIPT_FILE_SIZE_BYTES_RANGE = (1024 * 1024, 16 * 1024 * 1024)
CONFINED_SCRIPT_SCRATCH_MAX_FILES_RANGE = (1, 512)
CONFINED_SCRIPT_SCRATCH_MAX_BYTES_RANGE = (4096, 64 * 1024 * 1024)
CONFINED_SCRIPT_STREAM_MAX_BYTES_RANGE = (1024, 1024 * 1024)
CONFINED_SCRIPT_MAX_PROCESSES_RANGE = (1, 128)
CONFINED_ANALYSIS_SCRIPT_RESOURCE_LIMIT_FIELDS = frozenset(
    {
        "analysis_script_max_source_bytes",
        "analysis_script_wall_timeout_seconds",
        "analysis_script_cpu_seconds",
        "analysis_script_memory_bytes",
        "analysis_script_file_size_bytes",
        "analysis_script_scratch_max_files",
        "analysis_script_scratch_max_bytes",
        "analysis_script_stdout_max_bytes",
        "analysis_script_stderr_max_bytes",
        "analysis_script_max_processes",
    }
)
CONFINED_ANALYSIS_WORKER_RESOURCE_LIMIT_MAXIMUMS: Mapping[str, int | float] = {
    "analysis_max_sample_bytes": 1 << 40,
    "analysis_string_min_length": 1024,
    "analysis_max_strings": 1_000_000,
    "analysis_capa_timeout_seconds": 3600.0,
    "analysis_capa_max_output_bytes": 1 << 40,
    "analysis_capa_max_memory_bytes": 1 << 40,
    "analysis_yara_timeout_seconds": 30.0,
    "analysis_yara_max_strings_per_rule": 10_000,
    "analysis_floss_max_output_bytes": 16 * 1024 * 1024,
    "analysis_local_monodis_max_sample_bytes": 200 * 1024 * 1024,
    "analysis_local_monodis_max_output_bytes": 32 * 1024 * 1024,
    "analysis_local_monodis_timeout_seconds": 120.0,
    "smda_timeout_seconds": 3600.0,
    "smda_max_output_bytes": 1 << 40,
    "smda_max_memory_bytes": 1 << 40,
    "local_analysis_timeout_seconds": 600.0,
    "local_analysis_max_output_bytes": 20 * 1024 * 1024,
    "local_analysis_memory_limit_bytes": 4 * 1024 * 1024 * 1024,
    "analysis_local_command_max_range_bytes": 1024 * 1024,
    "analysis_suricata_timeout_seconds": 120.0,
    "analysis_suricata_max_eve_bytes": 16 * 1024 * 1024,
    "analysis_suricata_max_events": 100,
    "dotnet_analysis_address_space_limit_bytes": 32 * 1024**3,
    "apk_analysis_address_space_limit_bytes": 32 * 1024**3,
    "analysis_apk_timeout_seconds": 120.0,
    "analysis_script_max_source_bytes": 1024 * 1024,
    "analysis_script_wall_timeout_seconds": 300.0,
    "analysis_script_cpu_seconds": 120,
    "analysis_script_memory_bytes": 1024 * 1024 * 1024,
    "analysis_script_file_size_bytes": 16 * 1024 * 1024,
    "analysis_script_scratch_max_files": 512,
    "analysis_script_scratch_max_bytes": 64 * 1024 * 1024,
    "analysis_script_stdout_max_bytes": 1024 * 1024,
    "analysis_script_stderr_max_bytes": 1024 * 1024,
    "analysis_script_max_processes": 128,
}
CONFINED_ANALYSIS_WORKER_RESOURCE_LIMIT_MINIMUMS: Mapping[str, int] = {
    "local_analysis_memory_limit_bytes": 64 * 1024 * 1024,
    "dotnet_analysis_address_space_limit_bytes": 8 * 1024**3,
    "apk_analysis_address_space_limit_bytes": 8 * 1024**3,
    "analysis_script_memory_bytes": 256 * 1024 * 1024,
}
CONFINED_ANALYSIS_WORKER_RESOURCE_LIMIT_FIELDS = tuple(
    CONFINED_ANALYSIS_WORKER_RESOURCE_LIMIT_MAXIMUMS
)
CONFINED_ANALYSIS_WORKER_RESOURCE_LIMIT_TIMEOUT_FIELDS = frozenset(
    {
        "analysis_capa_timeout_seconds",
        "analysis_yara_timeout_seconds",
        "analysis_local_monodis_timeout_seconds",
        "smda_timeout_seconds",
        "local_analysis_timeout_seconds",
        "analysis_suricata_timeout_seconds",
        "analysis_apk_timeout_seconds",
        "analysis_script_wall_timeout_seconds",
    }
)
ARCHIVE_MEMBER_TRANSFER_BUCKET_PREFIX = "archive-member"
_ARCHIVE_MEMBER_TRANSFER_BUCKET_MAX_LENGTH = 63
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_DOTNET_FIELD_TOKEN = re.compile(r"^0x04[0-9a-fA-F]{6}$")
_DOTNET_FIELD_TYPE_NAME = re.compile(r"^[A-Za-z0-9_$<>{}./+`-]{1,256}$")
_DOTNET_FIELD_NAME = re.compile(r"^[A-Za-z0-9_$<>.`-]{1,256}$")


class ConfinedAnalysisTool(StrEnum):
    SAMPLE_ANALYSIS = "sample_analysis"
    STATIC = "static"
    CAPA = "capa"
    SMDA = "smda"
    TSHARK = "tshark"
    CAPINFOS = "capinfos"
    LOCAL_COMMAND = "local_command"
    ZIP_MEMBERS = "zip_members"
    ARCHIVE_LIST = "archive_list"
    ARCHIVE_EXTRACT_HASH = "archive_extract_hash"
    ARCHIVE_EXTRACT_MEMBER = "archive_extract_member"
    FLOSS = "floss"
    MWCP = "mwcp"
    YARA = "yara"
    SURICATA_VALIDATE_RULES = "suricata_validate_rules"
    SURICATA_REPLAY = "suricata_replay"
    DOTNET_ILSPY = "dotnet_ilspy"
    APK_JADX = "apk_jadx"
    OFFICE_INSPECT = "office.inspect"
    SCRIPT = "script"


class ConfinedAnalysisArtifactKind(StrEnum):
    SAMPLE = "sample"
    CAPTURE = "capture"
    CORPUS_SAMPLE = "corpus_sample"
    # Labels the content-addressed script source; never the canonical input kind.
    SCRIPT = "script"


@dataclass(frozen=True, slots=True)
class ConfinedAnalysisFamilyStatus:
    family: str
    available: bool
    version: str | None = None
    available_reason: str | None = None


@dataclass(frozen=True, slots=True)
class ConfinedAnalysisWorkerAttestation:
    reachable: bool
    confined: bool
    isolation_profile: str | None
    versions: Mapping[str, str | None]
    families: Mapping[str, ConfinedAnalysisFamilyStatus]
    dependencies_ready: bool = True
    available_reason: str | None = None
    resource_limits: Mapping[str, int | float] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ConfinedScriptSpec:
    """Closed execution contract for one agent-authored script.

    The script source is content-addressed and archived before dispatch; the
    canonical input is a separate sample or capture artifact handled by the
    ordinary confined-analysis input resolution.
    """

    script_blob_id: UUID
    script_sha256: str
    interpreter: str
    wall_seconds: float
    cpu_limit_seconds: int
    memory_limit_bytes: int
    file_size_limit_bytes: int
    scratch_max_files: int
    scratch_max_bytes: int
    stdout_max_bytes: int
    stderr_max_bytes: int
    max_processes: int

    def __post_init__(self) -> None:
        if not isinstance(self.script_blob_id, UUID):
            raise ValueError("script blob identity must be a UUID")
        if not _SHA256.fullmatch(self.script_sha256):
            raise ValueError("script sha256 must be a lowercase SHA-256")
        if self.interpreter not in CONFINED_SCRIPT_INTERPRETERS:
            raise ValueError("script interpreter is not allowlisted")
        _bounded_float(self.wall_seconds, *CONFINED_SCRIPT_WALL_SECONDS_RANGE)
        _bounded_int(self.cpu_limit_seconds, *CONFINED_SCRIPT_CPU_SECONDS_RANGE)
        _bounded_int(self.memory_limit_bytes, *CONFINED_SCRIPT_MEMORY_BYTES_RANGE)
        _bounded_int(self.file_size_limit_bytes, *CONFINED_SCRIPT_FILE_SIZE_BYTES_RANGE)
        _bounded_int(self.scratch_max_files, *CONFINED_SCRIPT_SCRATCH_MAX_FILES_RANGE)
        _bounded_int(self.scratch_max_bytes, *CONFINED_SCRIPT_SCRATCH_MAX_BYTES_RANGE)
        _bounded_int(self.stdout_max_bytes, *CONFINED_SCRIPT_STREAM_MAX_BYTES_RANGE)
        _bounded_int(self.stderr_max_bytes, *CONFINED_SCRIPT_STREAM_MAX_BYTES_RANGE)
        _bounded_int(self.max_processes, *CONFINED_SCRIPT_MAX_PROCESSES_RANGE)

    def limits(self) -> Mapping[str, int | float]:
        return {
            "wall_seconds": self.wall_seconds,
            "cpu_limit_seconds": self.cpu_limit_seconds,
            "memory_limit_bytes": self.memory_limit_bytes,
            "file_size_limit_bytes": self.file_size_limit_bytes,
            "scratch_max_files": self.scratch_max_files,
            "scratch_max_bytes": self.scratch_max_bytes,
            "stdout_max_bytes": self.stdout_max_bytes,
            "stderr_max_bytes": self.stderr_max_bytes,
            "max_processes": self.max_processes,
        }

    def canonical_payload(self) -> Mapping[str, Any]:
        return {
            "script_sha256": self.script_sha256,
            "interpreter": self.interpreter,
            **{key: value for key, value in sorted(self.limits().items())},
        }


@dataclass(frozen=True, slots=True)
class ConfinedAnalysisRequest:
    investigation_id: UUID
    artifact_id: UUID
    sha256: str
    tool: ConfinedAnalysisTool
    timeout_seconds: float
    max_output_bytes: int
    artifact_kind: ConfinedAnalysisArtifactKind = ConfinedAnalysisArtifactKind.SAMPLE
    association_id: UUID | None = None
    sample_id: UUID | None = None
    arguments: tuple[str, ...] = ()
    analysis_parameters: Mapping[str, str] = field(default_factory=dict)
    script: ConfinedScriptSpec | None = None

    def __post_init__(self) -> None:
        if not _SHA256.fullmatch(self.sha256):
            raise ValueError("sha256 must be a lowercase SHA-256")
        if self.timeout_seconds <= 0 or self.max_output_bytes <= 0:
            raise ValueError("analysis budgets must be positive")
        if self.artifact_kind is ConfinedAnalysisArtifactKind.SCRIPT:
            raise ValueError("a script source is never the canonical analysis input")
        if self.tool is ConfinedAnalysisTool.SCRIPT:
            if self.script is None:
                raise ValueError("script execution requires a closed script specification")
            if self.arguments or self.analysis_parameters:
                raise ValueError("script execution accepts no free arguments or parameters")
            if self.artifact_kind not in {
                ConfinedAnalysisArtifactKind.SAMPLE,
                ConfinedAnalysisArtifactKind.CAPTURE,
            }:
                raise ValueError("script execution requires one canonical sample or capture")
            if self.timeout_seconds < (
                self.script.wall_seconds + CONFINED_SCRIPT_JOB_GRACE_SECONDS
            ):
                raise ValueError("script job budget must cover the wall limit and grace")
        elif self.script is not None:
            raise ValueError("only the script tool accepts a script specification")
        if self.tool is ConfinedAnalysisTool.OFFICE_INSPECT and (
            self.artifact_kind is not ConfinedAnalysisArtifactKind.SAMPLE
            or self.arguments
            or self.analysis_parameters
        ):
            raise ValueError("office inspection requires one canonical sample and no parameters")
        if self.artifact_kind is ConfinedAnalysisArtifactKind.SAMPLE and (
            self.association_id is None or self.sample_id is None
        ):
            raise ValueError("sample analysis requires canonical sample and association identities")
        if self.artifact_kind is ConfinedAnalysisArtifactKind.CAPTURE and self.tool not in {
            ConfinedAnalysisTool.TSHARK,
            ConfinedAnalysisTool.CAPINFOS,
            ConfinedAnalysisTool.SURICATA_VALIDATE_RULES,
            ConfinedAnalysisTool.SURICATA_REPLAY,
            ConfinedAnalysisTool.SCRIPT,
        }:
            raise ValueError("capture artifacts support only offline network tools")
        if len(self.arguments) > 128 or any(
            not isinstance(item, str) or len(item) > 1024 or "\x00" in item
            for item in self.arguments
        ):
            raise ValueError("analysis command arguments exceed the bounded contract")
        allowed_parameters = {
            ConfinedAnalysisTool.LOCAL_COMMAND: {
                "mime_type",
                "min_length",
                "max_strings",
                "mode",
                "operation",
                "method_name",
                "method_rid",
                "offset",
                "length",
            },
            ConfinedAnalysisTool.ZIP_MEMBERS: {"member_prefix", "max_members"},
            ConfinedAnalysisTool.ARCHIVE_LIST: {
                "member_prefix",
                "max_members",
                "archive_preset",
            },
            ConfinedAnalysisTool.ARCHIVE_EXTRACT_HASH: {
                "member_prefix",
                "max_members",
                "archive_preset",
            },
            ConfinedAnalysisTool.ARCHIVE_EXTRACT_MEMBER: {
                "member_path",
                "archive_preset",
                "expected_sha256",
                "transfer_nonce",
            },
            ConfinedAnalysisTool.FLOSS: {"max_strings"},
            ConfinedAnalysisTool.MWCP: {"parser_id", "parser_version"},
            ConfinedAnalysisTool.YARA: {"rule_source"},
            ConfinedAnalysisTool.SURICATA_VALIDATE_RULES: {
                "candidate_id",
                "candidate_version",
                "rule_source",
            },
            ConfinedAnalysisTool.SURICATA_REPLAY: {
                "candidate_id",
                "candidate_version",
                "rule_source",
            },
            ConfinedAnalysisTool.DOTNET_ILSPY: {
                "operation",
                "method_rid",
                "field_token",
                "type_name",
                "field_name",
                "offset",
                "length",
                "limit",
                "max_chars",
            },
            ConfinedAnalysisTool.APK_JADX: {
                "operation",
                "offset",
                "limit",
                "prefix",
                "class_name",
                "source_path",
                "start_line",
                "line_count",
                "pattern",
                "regex",
                "context_lines",
            },
        }.get(self.tool, set())
        if set(self.analysis_parameters) - allowed_parameters:
            raise ValueError("analysis parameters are not supported for this tool")
        if self.tool in {
            ConfinedAnalysisTool.ZIP_MEMBERS,
            ConfinedAnalysisTool.ARCHIVE_LIST,
            ConfinedAnalysisTool.ARCHIVE_EXTRACT_HASH,
            ConfinedAnalysisTool.ARCHIVE_EXTRACT_MEMBER,
        }:
            validate_archive_tool_request(self.tool, self.arguments, self.analysis_parameters)
        if self.tool is ConfinedAnalysisTool.DOTNET_ILSPY:
            parameters = self.analysis_parameters
            if self.arguments:
                raise ValueError("dotnet analysis does not accept command arguments")
            if parameters.get("operation") not in {
                "assembly",
                "types",
                "methods",
                "decompile",
                "references",
                "strings",
                "resources",
                "field_data",
            }:
                raise ValueError("dotnet operation is invalid")
            offset_max = 0xFFFFFFFF if parameters["operation"] == "field_data" else 10**7
            if "offset" in parameters and not _bounded_decimal(parameters["offset"], 0, offset_max):
                raise ValueError("dotnet output offset is invalid")
            if "limit" in parameters and not _bounded_decimal(parameters["limit"], 1, 200):
                raise ValueError("dotnet result limit is invalid")
            if "max_chars" in parameters and not _bounded_decimal(
                parameters["max_chars"], 1, 16 * 1024
            ):
                raise ValueError("dotnet character limit is invalid")
            has_rid = "method_rid" in parameters
            if has_rid and not _bounded_decimal(parameters["method_rid"], 1, 0xFFFFFF):
                raise ValueError("dotnet method RID is invalid")
            if (parameters["operation"] == "decompile") != has_rid:
                raise ValueError("dotnet method RID is required only for decompile")
            if parameters["operation"] == "field_data":
                if any(key in parameters for key in ("method_rid", "limit", "max_chars")):
                    raise ValueError("dotnet field parameters are invalid")
                field_token = parameters.get("field_token")
                type_name = parameters.get("type_name")
                field_name = parameters.get("field_name")
                has_token = "field_token" in parameters
                has_type_name = "type_name" in parameters
                has_field_name = "field_name" in parameters
                has_names = has_type_name and has_field_name
                if (has_token and (has_type_name or has_field_name)) or (
                    not has_token and not has_names
                ):
                    raise ValueError("dotnet field selector is invalid")
                if has_token and (
                    not isinstance(field_token, str)
                    or _DOTNET_FIELD_TOKEN.fullmatch(field_token) is None
                ):
                    raise ValueError("dotnet field token is invalid")
                if has_names and (
                    not isinstance(type_name, str)
                    or not isinstance(field_name, str)
                    or _DOTNET_FIELD_TYPE_NAME.fullmatch(type_name) is None
                    or _DOTNET_FIELD_NAME.fullmatch(field_name) is None
                ):
                    raise ValueError("dotnet field name selector is invalid")
                if "length" in parameters and not _bounded_decimal(
                    parameters["length"], 1, 0xFFFFFFFF
                ):
                    raise ValueError("dotnet field length is invalid")
            elif any(
                key in parameters for key in ("field_token", "type_name", "field_name", "length")
            ):
                raise ValueError("dotnet field parameters require field_data")
        if self.tool is ConfinedAnalysisTool.APK_JADX:
            from cti_app.application.apk_analysis import ApkAnalysisParameters

            if self.arguments:
                raise ValueError("APK analysis does not accept command arguments")
            if self.artifact_kind is not ConfinedAnalysisArtifactKind.SAMPLE:
                raise ValueError("APK analysis requires an associated sample artifact")
            ApkAnalysisParameters.from_worker_parameters(dict(self.analysis_parameters))
        if self.tool is ConfinedAnalysisTool.LOCAL_COMMAND:
            if len(self.arguments) != 1 or self.arguments[0] not in {
                "file",
                "strings",
                "xxd",
                "sha256sum",
                "readelf",
                "objdump",
                "monodis",
            }:
                raise ValueError("local command identifier is not allowlisted")
            command_id = self.arguments[0]
            parameters = self.analysis_parameters
            if command_id == "file":
                if set(parameters) != {"mime_type"} or parameters["mime_type"] not in {
                    "true",
                    "false",
                }:
                    raise ValueError("file command parameters are invalid")
            elif command_id == "strings":
                required = {"min_length", "max_strings"}
                allowed = required | {"offset", "length"}
                if not required <= set(parameters) or set(parameters) - allowed:
                    raise ValueError("strings command parameters are invalid")
                if not _bounded_decimal(parameters["min_length"], 1, 256):
                    raise ValueError("strings option min_length is invalid")
                if not _bounded_decimal(parameters["max_strings"], 1, 10_000):
                    raise ValueError("strings option max_strings is invalid")
                has_offset = "offset" in parameters
                has_length = "length" in parameters
                if has_offset != has_length:
                    raise ValueError("strings options offset and length must be paired")
                if has_offset:
                    if not _bounded_decimal(parameters["offset"], 0, 0xFFFFFFFFFFFFFFFF):
                        raise ValueError("strings option offset is invalid")
                    if not _bounded_decimal(parameters["length"], 1, LOCAL_COMMAND_MAX_RANGE_BYTES):
                        raise ValueError("strings option length is invalid")
                    if int(parameters["offset"]) + int(parameters["length"]) > 0xFFFFFFFFFFFFFFFF:
                        raise ValueError("strings offset and length exceed the address limit")
            elif command_id == "readelf":
                if set(parameters) != {"mode"} or parameters["mode"] not in {
                    "header",
                    "program_headers",
                    "sections",
                    "dynamic",
                    "symbols",
                }:
                    raise ValueError("readelf command parameters are invalid")
            elif command_id == "xxd":
                if set(parameters) != {"offset", "length"}:
                    raise ValueError("xxd requires a bounded byte range")
                if not _bounded_decimal(parameters["offset"], 0, 0xFFFFFFFFFFFFFFFF):
                    raise ValueError("xxd range offset is invalid")
                if not _bounded_decimal(parameters["length"], 1, LOCAL_COMMAND_MAX_XXD_RANGE_BYTES):
                    raise ValueError("xxd range length is invalid")
                if int(parameters["offset"]) + int(parameters["length"]) > 0xFFFFFFFFFFFFFFFF:
                    raise ValueError("xxd range exceeds the address limit")
            elif command_id == "sha256sum":
                if parameters and set(parameters) != {"offset", "length"}:
                    raise ValueError("sha256sum range options must be paired")
                if parameters:
                    if not _bounded_decimal(parameters["offset"], 0, 0xFFFFFFFFFFFFFFFF):
                        raise ValueError("sha256sum range offset is invalid")
                    if not _bounded_decimal(parameters["length"], 1, LOCAL_COMMAND_MAX_RANGE_BYTES):
                        raise ValueError("sha256sum range length is invalid")
                    if int(parameters["offset"]) + int(parameters["length"]) > 0xFFFFFFFFFFFFFFFF:
                        raise ValueError("sha256sum range exceeds the address limit")
            elif command_id == "monodis":
                if parameters.get("operation") not in {
                    "userstrings",
                    "typedef",
                    "methods",
                    "cil",
                }:
                    raise ValueError("monodis operation is invalid")
                allowed_monodis = {"operation", "method_name", "method_rid", "offset", "length"}
                if set(parameters) - allowed_monodis:
                    raise ValueError("monodis command parameters are invalid")
                has_name = "method_name" in parameters
                has_rid = "method_rid" in parameters
                method_name = parameters.get("method_name")
                if has_name and (
                    not isinstance(method_name, str)
                    or re.fullmatch(r"[A-Za-z_$<>][A-Za-z0-9_.$<>+`-]{0,127}", method_name) is None
                ):
                    raise ValueError("monodis method name is invalid")
                if has_rid and not _bounded_decimal(parameters["method_rid"], 1, 0xFFFFFF):
                    raise ValueError("monodis method RID is invalid")
                if has_name and has_rid:
                    raise ValueError("monodis method selector must be unique")
                has_offset = "offset" in parameters
                has_length = "length" in parameters
                if has_offset != has_length:
                    raise ValueError("monodis output range options must be paired")
                if parameters["operation"] == "cil":
                    if has_name == has_rid:
                        raise ValueError("monodis CIL requires a method name or RID")
                elif has_name or has_rid:
                    raise ValueError("monodis selectors are allowed only for CIL")
                if has_offset:
                    if not _bounded_decimal(parameters["offset"], 0, 0xFFFFFFFFFFFFFFFF):
                        raise ValueError("monodis output offset is invalid")
                    if not _bounded_decimal(
                        parameters["length"], 1, LOCAL_COMMAND_MAX_MONODIS_RANGE_BYTES
                    ):
                        raise ValueError("monodis output range length is invalid")
                    if int(parameters["offset"]) + int(parameters["length"]) > 0xFFFFFFFFFFFFFFFF:
                        raise ValueError("monodis output range exceeds the address limit")
            else:
                if parameters.get("mode") not in {
                    "file_header",
                    "sections",
                    "private_headers",
                    "disassemble",
                }:
                    raise ValueError("objdump command mode is invalid")
                if parameters["mode"] == "disassemble":
                    if set(parameters) != {"mode", "offset", "length"}:
                        raise ValueError("objdump disassembly requires a bounded range")
                    if not _bounded_decimal(parameters["offset"], 0, 0xFFFFFFFFFFFFFFFF):
                        raise ValueError("objdump range offset is invalid")
                    if not _bounded_decimal(parameters["length"], 1, LOCAL_COMMAND_MAX_RANGE_BYTES):
                        raise ValueError("objdump range length is invalid")
                    if int(parameters["offset"]) + int(parameters["length"]) > 0xFFFFFFFFFFFFFFFF:
                        raise ValueError("objdump range exceeds the address limit")
                elif set(parameters) != {"mode"}:
                    raise ValueError("objdump command parameters are invalid")
        if self.artifact_kind is ConfinedAnalysisArtifactKind.CORPUS_SAMPLE and self.tool not in {
            ConfinedAnalysisTool.FLOSS,
            ConfinedAnalysisTool.MWCP,
            ConfinedAnalysisTool.YARA,
        }:
            raise ValueError("corpus sample artifacts support only static extraction tools")
        if self.tool is ConfinedAnalysisTool.FLOSS:
            value = self.analysis_parameters.get("max_strings", "128")
            if not value.isdigit() or not 1 <= int(value) <= 4096:
                raise ValueError("FLOSS string limit is invalid")
        if self.tool is ConfinedAnalysisTool.MWCP:
            if not all(
                self.analysis_parameters.get(key) for key in ("parser_id", "parser_version")
            ):
                raise ValueError("MWCP execution requires a versioned allowlisted parser")
        if self.tool is ConfinedAnalysisTool.YARA:
            rule_source = self.analysis_parameters.get("rule_source")
            if not isinstance(rule_source, str) or not rule_source.strip():
                raise ValueError("YARA execution requires a rule source")
        if self.tool in {
            ConfinedAnalysisTool.SURICATA_VALIDATE_RULES,
            ConfinedAnalysisTool.SURICATA_REPLAY,
        }:
            if self.artifact_kind is not ConfinedAnalysisArtifactKind.CAPTURE:
                raise ValueError("Suricata tools require a quarantined capture artifact")
            if self.arguments:
                raise ValueError("Suricata tools do not accept command arguments")
            present = set(self.analysis_parameters)
            candidate_fields = {"candidate_id", "candidate_version", "rule_source"}
            if present and present != candidate_fields:
                raise ValueError("Suricata candidates require an id, version, and rule source")
            if present:
                candidate_id = self.analysis_parameters["candidate_id"]
                candidate_version = self.analysis_parameters["candidate_version"]
                rule_source = self.analysis_parameters["rule_source"]
                if (
                    not isinstance(candidate_id, str)
                    or not isinstance(candidate_version, str)
                    or not isinstance(rule_source, str)
                    or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", candidate_id)
                    or not candidate_version.isascii()
                    or not candidate_version.isdecimal()
                    or not 1 <= int(candidate_version) <= 100_000
                ):
                    raise ValueError("Suricata candidate identity is invalid")
                if not rule_source.strip():
                    raise ValueError("Suricata candidate source is empty")


def validate_archive_tool_request(
    tool: ConfinedAnalysisTool,
    arguments: tuple[str, ...] | list[str],
    parameters: Mapping[str, str],
) -> None:
    """Validate options at both the API and confined-worker boundaries."""
    if arguments:
        raise ValueError("archive tools do not accept command arguments")
    if tool is ConfinedAnalysisTool.ARCHIVE_EXTRACT_MEMBER:
        allowed = {"member_path", "archive_preset", "expected_sha256", "transfer_nonce"}
        if set(parameters) - allowed:
            raise ValueError("archive extraction parameters are invalid")
        member_path = parameters.get("member_path")
        if not isinstance(member_path, str) or not _valid_archive_member_path(member_path):
            raise ValueError("archive member path is invalid")
        expected_sha256 = parameters.get("expected_sha256")
        if expected_sha256 is not None and (
            not isinstance(expected_sha256, str) or not _SHA256.fullmatch(expected_sha256)
        ):
            raise ValueError("expected member SHA-256 is invalid")
        transfer_nonce = parameters.get("transfer_nonce")
        if transfer_nonce is not None and (
            not isinstance(transfer_nonce, str) or not _SHA256.fullmatch(transfer_nonce)
        ):
            raise ValueError("archive transfer nonce is invalid")
        archive_preset = parameters.get("archive_preset", "none")
        if not isinstance(archive_preset, str) or archive_preset not in {
            "none",
            "infected",
            "malware",
        }:
            raise ValueError("archive preset is not allowlisted")
        return

    allowed = {"member_prefix", "max_members"}
    if tool in {
        ConfinedAnalysisTool.ARCHIVE_LIST,
        ConfinedAnalysisTool.ARCHIVE_EXTRACT_HASH,
    }:
        allowed.add("archive_preset")
    if set(parameters) - allowed:
        raise ValueError("archive tool parameters are invalid")
    member_prefix = parameters.get("member_prefix")
    if member_prefix is not None and (
        not isinstance(member_prefix, str)
        or not 1 <= len(member_prefix) <= 1024
        or any(ord(character) < 32 or ord(character) == 127 for character in member_prefix)
    ):
        raise ValueError("archive member prefix is invalid")
    max_members = parameters.get("max_members", "2000")
    if not isinstance(max_members, str) or not _bounded_decimal(max_members, 1, 2000):
        raise ValueError("archive member limit is invalid")
    archive_preset = parameters.get("archive_preset", "none")
    if archive_preset not in {"none", "infected", "malware"}:
        raise ValueError("archive preset is not allowlisted")
    if tool is ConfinedAnalysisTool.ZIP_MEMBERS and "archive_preset" in parameters:
        raise ValueError("zip_members does not accept passwords")


def archive_member_transfer_bucket(transfer_nonce: str) -> str:
    if not _SHA256.fullmatch(transfer_nonce):
        raise ValueError("archive transfer nonce is invalid")
    # Logical blob buckets are limited to 63 characters. The nonce is already a
    # SHA-256 digest, so retaining 192 bits keeps transfer buckets collision-resistant.
    nonce_chars = (
        _ARCHIVE_MEMBER_TRANSFER_BUCKET_MAX_LENGTH - len(ARCHIVE_MEMBER_TRANSFER_BUCKET_PREFIX) - 1
    )
    return f"{ARCHIVE_MEMBER_TRANSFER_BUCKET_PREFIX}-{transfer_nonce[:nonce_chars]}"


def _valid_archive_member_path(value: str) -> bool:
    if (
        not value
        or len(value) > 1024
        or value.startswith("/")
        or value.startswith("-")
        or "\\" in value
        or ":" in value
        or any(ord(character) < 32 or ord(character) == 127 for character in value)
    ):
        return False
    return all(part not in {"", ".", ".."} for part in value.split("/"))


@dataclass(frozen=True, slots=True)
class ConfinedAnalysisResult:
    status: ToolInvocationStatus
    operation_key: str
    artifact_id: UUID
    input_sha256: str
    result_blob_id: UUID | None = None
    result_sha256: str | None = None
    payload: Mapping[str, Any] | None = None
    available_reason: str | None = None


class ConfinedAnalysisExecutionPort(Protocol):
    """Generic bounded execution boundary for a canonical artifact in analysis-worker."""

    @property
    def available(self) -> bool: ...

    @property
    def available_reason(self) -> str | None: ...

    @property
    def family_statuses(self) -> Mapping[str, ConfinedAnalysisFamilyStatus]: ...

    @property
    def isolation_profile(self) -> str | None: ...

    @property
    def attestation(self) -> ConfinedAnalysisWorkerAttestation: ...

    async def execute(self, request: ConfinedAnalysisRequest) -> ConfinedAnalysisResult: ...


def confined_analysis_operation_cache_identity(
    execution: ConfinedAnalysisExecutionPort | None,
    *,
    result_schema_version: str = CONFINED_ANALYSIS_RESULT_SCHEMA,
) -> Mapping[str, Any]:
    """Version a tool-result reuse key with its result contract and worker proof."""
    attestation = execution.attestation if execution is not None else None
    worker_attestation = None
    if attestation is not None:
        worker_attestation = {
            "reachable": attestation.reachable,
            "confined": attestation.confined,
            "dependencies_ready": attestation.dependencies_ready,
            "isolation_profile": attestation.isolation_profile,
            "versions": dict(sorted(attestation.versions.items())),
            "resource_limits": dict(sorted(attestation.resource_limits.items())),
            "families": {
                name: {
                    "available": status.available,
                    "version": status.version,
                }
                for name, status in sorted(attestation.families.items())
            },
        }
    return {
        "result_schema_version": result_schema_version,
        "worker_attestation": worker_attestation,
    }


class ConfinedScriptJobSpec(BaseModel):
    """Durable JSON form of :class:`ConfinedScriptSpec`; no script bytes."""

    model_config = ConfigDict(extra="forbid", strict=False)

    script_blob_id: UUID
    script_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    interpreter: str = Field(min_length=1, max_length=64)
    wall_seconds: float = Field(ge=60, le=300)
    cpu_limit_seconds: int = Field(ge=30, le=120)
    memory_limit_bytes: int = Field(ge=256 * 1024 * 1024, le=1024 * 1024 * 1024)
    file_size_limit_bytes: int = Field(ge=1024 * 1024, le=16 * 1024 * 1024)
    scratch_max_files: int = Field(ge=1, le=512)
    scratch_max_bytes: int = Field(ge=4096, le=64 * 1024 * 1024)
    stdout_max_bytes: int = Field(ge=1024, le=1024 * 1024)
    stderr_max_bytes: int = Field(ge=1024, le=1024 * 1024)
    max_processes: int = Field(ge=1, le=128)

    def to_spec(self) -> ConfinedScriptSpec:
        return ConfinedScriptSpec(
            script_blob_id=self.script_blob_id,
            script_sha256=self.script_sha256,
            interpreter=self.interpreter,
            wall_seconds=self.wall_seconds,
            cpu_limit_seconds=self.cpu_limit_seconds,
            memory_limit_bytes=self.memory_limit_bytes,
            file_size_limit_bytes=self.file_size_limit_bytes,
            scratch_max_files=self.scratch_max_files,
            scratch_max_bytes=self.scratch_max_bytes,
            stdout_max_bytes=self.stdout_max_bytes,
            stderr_max_bytes=self.stderr_max_bytes,
            max_processes=self.max_processes,
        )

    @classmethod
    def from_spec(cls, spec: ConfinedScriptSpec) -> ConfinedScriptJobSpec:
        return cls(
            **{
                "script_blob_id": spec.script_blob_id,
                "script_sha256": spec.script_sha256,
                "interpreter": spec.interpreter,
                **spec.limits(),
            }
        )


class ConfinedAnalysisJobParameters(JobParameters):
    # Durable job rows are JSON. This contract deliberately accepts their JSON
    # UUID/enumeration forms when the worker validates the persisted payload.
    model_config = ConfigDict(extra="forbid", strict=False)

    investigation_id: UUID
    artifact_id: UUID
    artifact_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    operation_key: str = Field(pattern=r"^confined-analysis:[0-9a-f]{64}$", max_length=96)
    tool: ConfinedAnalysisTool
    timeout_seconds: float = Field(gt=0, le=600)
    max_output_bytes: int = Field(gt=0, le=20_000_000)
    artifact_kind: ConfinedAnalysisArtifactKind = ConfinedAnalysisArtifactKind.SAMPLE
    association_id: UUID | None = None
    sample_id: UUID | None = None
    arguments: tuple[str, ...] = Field(default=(), max_length=128)
    analysis_parameters: dict[str, str] = Field(default_factory=dict, max_length=12)
    script: ConfinedScriptJobSpec | None = None

    @model_validator(mode="after")
    def _validate_script_contract(self) -> ConfinedAnalysisJobParameters:
        if self.tool is ConfinedAnalysisTool.OFFICE_INSPECT and (
            self.artifact_kind is not ConfinedAnalysisArtifactKind.SAMPLE
            or self.arguments
            or self.analysis_parameters
        ):
            raise ValueError("office inspection requires one canonical sample and no parameters")
        if self.tool is ConfinedAnalysisTool.SCRIPT:
            if self.script is None:
                raise ValueError("script execution requires a script specification")
            if self.script.interpreter not in CONFINED_SCRIPT_INTERPRETERS:
                raise ValueError("script interpreter is not allowlisted")
            if self.arguments or self.analysis_parameters:
                raise ValueError("script execution accepts no free arguments or parameters")
            if self.artifact_kind not in {
                ConfinedAnalysisArtifactKind.SAMPLE,
                ConfinedAnalysisArtifactKind.CAPTURE,
            }:
                raise ValueError("script execution requires one canonical sample or capture")
            if self.timeout_seconds < (
                self.script.wall_seconds + CONFINED_SCRIPT_JOB_GRACE_SECONDS
            ):
                raise ValueError("script job budget must cover the wall limit and grace")
        elif self.script is not None:
            raise ValueError("only the script tool accepts a script specification")
        return self

    def validated_script(self) -> ConfinedScriptSpec | None:
        return self.script.to_spec() if self.script is not None else None


def create_confined_analysis_job_registry(handler: JobHandler | None = None) -> JobRegistry:
    registry = JobRegistry()

    async def no_worker_handler(_parameters: JobParameters, _context: JobExecutionContext) -> str:
        raise RuntimeError("confined analysis jobs can only run in analysis-worker")

    registry.register(
        CONFINED_ANALYSIS_JOB_KIND,
        ConfinedAnalysisJobParameters,
        handler or no_worker_handler,
    )
    return registry


def deterministic_confined_analysis_key(
    request: ConfinedAnalysisRequest,
    *,
    worker_versions: Mapping[str, str | None],
    worker_resource_limits: Mapping[str, int | float] | None = None,
) -> str:
    """Build the durable job key from request and effective worker identity.

    Omit the resource-limits field when absent or empty to preserve the legacy
    key for workers that do not attest limits.
    """
    payload: dict[str, Any] = {
        "schema": "confined-analysis-operation.v2",
        "result_schema_version": CONFINED_ANALYSIS_RESULT_SCHEMA,
        "investigation_id": str(request.investigation_id),
        "association_id": str(request.association_id),
        "sample_id": str(request.sample_id),
        "artifact_kind": request.artifact_kind.value,
        "artifact_id": str(request.artifact_id),
        "sha256": request.sha256,
        "tool": request.tool.value,
        "arguments": request.arguments,
        "analysis_parameters": dict(sorted(request.analysis_parameters.items())),
        "versions": dict(sorted(worker_versions.items())),
    }
    if worker_resource_limits:
        payload["resource_limits"] = dict(sorted(worker_resource_limits.items()))
    if request.tool is ConfinedAnalysisTool.APK_JADX:
        payload["timeout_seconds"] = request.timeout_seconds
        payload["max_output_bytes"] = request.max_output_bytes
    if request.script is not None:
        # The script blob is content-addressed: its SHA-256, not a storage id,
        # is the reproducible identity. The result cap changes truncation.
        payload["script"] = request.script.canonical_payload()
        payload["max_output_bytes"] = request.max_output_bytes
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return f"confined-analysis:{hashlib.sha256(encoded).hexdigest()}"


def _bounded_decimal(value: str, minimum: int, maximum: int) -> bool:
    return (
        isinstance(value, str)
        and value.isascii()
        and value.isdecimal()
        and minimum <= int(value) <= maximum
    )


def _bounded_int(value: int, minimum: int, maximum: int) -> None:
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError("bounded integer is outside its closed range")


def _bounded_float(value: float, minimum: float, maximum: float) -> None:
    if (
        isinstance(value, bool)
        or not isinstance(value, int | float)
        or not math.isfinite(float(value))
        or not minimum <= float(value) <= maximum
    ):
        raise ValueError("bounded number is outside its closed range")
