#!/usr/bin/env python3
"""Read-only Ghidra HTTP proof using a generated ELF64 fixture.

Run from the host with the required GHIDRA_* and NATIVE_ANALYSIS_* values:

    docker exec -i \
      -e GHIDRA_ENABLED=true \
      -e GHIDRA_BASE_URL=http://ghidra:8787 \
      -e GHIDRA_CONNECT_TIMEOUT_SECONDS=3 \
      -e GHIDRA_READ_TIMEOUT_SECONDS=150 \
      -e GHIDRA_MAX_SAMPLE_BYTES=209715200 \
      -e GHIDRA_MAX_RESPONSE_BYTES=2097152 \
      -e GHIDRA_EXPECTED_VERSION=12.1.4 \
      -e GHIDRA_EXPECTED_JAVA_VERSION=21.0.12.1 \
      -e NATIVE_ANALYSIS_ENABLED=true \
      -e NATIVE_ANALYSIS_PROVIDER=ghidra_mcp \
      -e NATIVE_ANALYSIS_CATALOG_VERSION=autowork-native-read.v1 \
      -e NATIVE_ANALYSIS_TIMEOUT_SECONDS=150 \
      -e NATIVE_ANALYSIS_MAX_RESPONSE_BYTES=65536 \
      -e NATIVE_ANALYSIS_MAX_OUTPUT_BYTES=32768 \
      cti-bulletin-backend-1 python - < scripts/ghidra_synthetic_e2e.py

The Settings object is built from this small environment allowlist. This avoids
loading the container's .env file or reading unrelated operational credentials.
No database, sample repository, evidence recorder, or native.inspect tool
execution is involved. Identification is checked by confirming that Ghidra's
read-only function listing contains the generated ELF entry point; the v1
service has no separate identify operation.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import struct
import sys
from typing import Any

from cti_app.application.native_analysis import (
    NativeAnalysisService,
    build_native_analysis_request,
)
from cti_app.config import Settings
from cti_app.infrastructure.ghidra_mcp import create_ghidra_mcp_http_adapter
from cti_app.infrastructure.rea_adapter import build_native_analysis_port

ENTRY_POINT = 0x400078


def _required(name: str) -> str:
    value = os.environ.get(name)
    if value is None or value == "":
        raise ValueError(f"missing_required_environment:{name}")
    return value


def _bool(name: str) -> bool:
    value = _required(name).strip().lower()
    if value not in {"true", "false"}:
        raise ValueError(f"invalid_boolean_environment:{name}")
    return value == "true"


def _int(name: str, default: str) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        raise ValueError(f"invalid_integer_environment:{name}") from None


def _float(name: str, default: str) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        raise ValueError(f"invalid_numeric_environment:{name}") from None


def _settings_from_selected_environment() -> Settings:
    provider = _required("NATIVE_ANALYSIS_PROVIDER")
    if provider not in {"rea", "ghidra_mcp", "none"}:
        raise ValueError("invalid_environment:NATIVE_ANALYSIS_PROVIDER")

    # model_construct avoids BaseSettings environment sources; only the names
    # read explicitly here are used to construct the production client config.
    return Settings.model_construct(
        ghidra_enabled=_bool("GHIDRA_ENABLED"),
        ghidra_base_url=os.environ.get("GHIDRA_BASE_URL", "http://ghidra:8787"),
        ghidra_connect_timeout_seconds=_float("GHIDRA_CONNECT_TIMEOUT_SECONDS", "3"),
        ghidra_read_timeout_seconds=_float("GHIDRA_READ_TIMEOUT_SECONDS", "150"),
        ghidra_max_sample_bytes=_int("GHIDRA_MAX_SAMPLE_BYTES", "209715200"),
        ghidra_max_response_bytes=_int("GHIDRA_MAX_RESPONSE_BYTES", "2097152"),
        ghidra_expected_version=os.environ.get("GHIDRA_EXPECTED_VERSION", "12.1.4"),
        ghidra_expected_java_version=os.environ.get(
            "GHIDRA_EXPECTED_JAVA_VERSION", "21.0.12.1"
        ),
        native_analysis_enabled=_bool("NATIVE_ANALYSIS_ENABLED"),
        native_analysis_provider=provider,
        native_analysis_catalog_version=os.environ.get(
            "NATIVE_ANALYSIS_CATALOG_VERSION", "autowork-native-read.v1"
        ),
        native_analysis_timeout_seconds=_float("NATIVE_ANALYSIS_TIMEOUT_SECONDS", "150"),
        native_analysis_max_response_bytes=_int(
            "NATIVE_ANALYSIS_MAX_RESPONSE_BYTES", "65536"
        ),
        native_analysis_max_output_bytes=_int("NATIVE_ANALYSIS_MAX_OUTPUT_BYTES", "32768"),
    )


def _synthetic_elf64() -> bytes:
    """Build the same tiny x86-64 ELF shape used by the in-tree Ghidra selftest."""
    ident = b"\x7fELF\x02\x01\x01" + b"\x00" * 9
    header = struct.pack(
        "<16sHHIQQQIHHHHHH",
        ident,
        2,  # ET_EXEC
        62,  # x86-64
        1,
        ENTRY_POINT,
        64,
        0,
        0,
        64,
        56,
        1,
        64,
        0,
        0,
    )
    load_segment = struct.pack(
        "<IIQQQQQQ",
        1,  # PT_LOAD
        5,  # read + execute
        0,
        0x400000,
        0x400000,
        0x7E,
        0x7E,
        0x1000,
    )
    code = b"\xB8\x2A\x00\x00\x00\xC3"  # mov eax, 42; ret
    return header + load_segment + code


def _emit(step: str, **fields: Any) -> None:
    print(json.dumps({"step": step, **fields}, sort_keys=True, default=str))


def _emit_error(step: str, exc: Exception) -> None:
    _emit(
        step,
        status="error",
        exception_type=type(exc).__name__,
        code=getattr(exc, "code", None),
        message=str(exc),
    )


def _format_address(value: object) -> int | None:
    if not isinstance(value, str):
        return None
    try:
        return int(value.removeprefix("0x").removeprefix("0X"), 16)
    except ValueError:
        return None


async def _run() -> int:
    try:
        settings = _settings_from_selected_environment()
    except Exception as exc:
        _emit_error("configuration", exc)
        return 2

    if (
        not settings.ghidra_enabled
        or not settings.native_analysis_enabled
        or settings.native_analysis_provider != "ghidra_mcp"
    ):
        _emit(
            "configuration",
            status="error",
            reason="enable_flags_must_select_ghidra_mcp",
            ghidra_enabled=settings.ghidra_enabled,
            native_analysis_enabled=settings.native_analysis_enabled,
            native_analysis_provider=settings.native_analysis_provider,
        )
        return 2

    sample = _synthetic_elf64()
    sample_sha256 = hashlib.sha256(sample).hexdigest()

    async def load_synthetic_sample(requested_sha256: str) -> bytes:
        if requested_sha256 != sample_sha256:
            raise KeyError("synthetic_sample_sha256_not_found")
        return sample

    adapter = create_ghidra_mcp_http_adapter(
        settings,
        sample_bytes_loader=load_synthetic_sample,
    )
    try:
        _emit(
            "configuration",
            status="ok",
            ghidra_enabled=settings.ghidra_enabled,
            ghidra_base_url=settings.ghidra_base_url,
            ghidra_expected_version=settings.ghidra_expected_version,
            ghidra_expected_java_version=settings.ghidra_expected_java_version,
            native_analysis_enabled=settings.native_analysis_enabled,
            native_analysis_provider=settings.native_analysis_provider,
            sample_kind="generated_elf64_x86_64",
            sample_bytes=len(sample),
            sample_sha256=sample_sha256,
        )

        probe_ok = await adapter.probe()
        _emit(
            "probe",
            status="ok" if probe_ok else "error",
            available=adapter.available,
            available_reason=adapter.available_reason,
        )

        native_port = build_native_analysis_port(settings, runner=adapter)
        _emit(
            "native_port",
            status="ok" if native_port.available else "unavailable",
            provider=native_port.provider.value,
            available=native_port.available,
        )
        if not probe_ok or not native_port.available:
            _emit("functions", status="skipped", reason=adapter.available_reason)
            _emit("identification", status="skipped", reason=adapter.available_reason)
            _emit("decompilation", status="skipped", reason=adapter.available_reason)
            _emit("verdict", status="FAIL", reason="probe_or_native_port_unavailable")
            return 1

        native_service = NativeAnalysisService(
            native_port,
            timeout_seconds=settings.native_analysis_timeout_seconds,
            max_output_bytes=settings.native_analysis_max_output_bytes,
        )
        functions_request = build_native_analysis_request(
            {
                "sample_sha256": sample_sha256,
                "operation": "list_functions",
                "limit": 50,
            }
        )
        try:
            functions_observation = await native_service.inspect(functions_request)
            functions_data = dict(functions_observation.data)
            functions = functions_data.get("functions")
            if not isinstance(functions, list):
                raise ValueError("ghidra_functions_result_missing_list")
            _emit(
                "functions",
                status="ok",
                observation=functions_observation.as_json(),
            )
        except Exception as exc:
            _emit_error("functions", exc)
            _emit("identification", status="error", reason="functions_unavailable")
            _emit("decompilation", status="skipped", reason="functions_unavailable")
            _emit("verdict", status="FAIL", reason="functions_unavailable")
            return 1

        entry_found = any(
            isinstance(function, dict)
            and _format_address(function.get("address")) == ENTRY_POINT
            for function in functions
        )
        _emit(
            "identification",
            status="ok" if entry_found else "error",
            synthetic_format="ELF64_LSB_x86_64",
            entry_point=f"0x{ENTRY_POINT:x}",
            entry_point_found_in_functions=entry_found,
            note="ghidra-readonly.v1 has no standalone identify operation",
        )

        decompile_request = build_native_analysis_request(
            {
                "sample_sha256": sample_sha256,
                "operation": "decompile",
                "address": f"0x{ENTRY_POINT:x}",
                "limit": 1,
            }
        )
        try:
            decompile_observation = await native_service.inspect(decompile_request)
            decompile_data = dict(decompile_observation.data)
            function_data = decompile_data.get("function")
            decompile_ok = (
                decompile_data.get("status") == "succeeded"
                and isinstance(function_data, dict)
                and isinstance(function_data.get("decompilation"), str)
                and bool(function_data["decompilation"].strip())
            )
            _emit(
                "decompilation",
                status="ok" if decompile_ok else "error",
                observation=decompile_observation.as_json(),
            )
        except Exception as exc:
            decompile_ok = False
            _emit_error("decompilation", exc)

        passed = entry_found and decompile_ok
        _emit(
            "verdict",
            status="PASS" if passed else "FAIL",
            checks={
                "probe": probe_ok,
                "native_port_available": native_port.available,
                "entry_point_identified_by_functions": entry_found,
                "decompilation_succeeded": decompile_ok,
            },
        )
        return 0 if passed else 1
    except Exception as exc:
        _emit_error("fatal", exc)
        return 1
    finally:
        await adapter.aclose()


if __name__ == "__main__":
    sys.exit(asyncio.run(_run()))
