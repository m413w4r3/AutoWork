"""Freeze the CHP renderer's deliberate direct composition of PublicationDocumentV4.

The production Typst renderer does not call the historical ``article()`` helper:
V4 has no category, article number, or Victimologie/Arsenal/Objectif overview
fields. This is an intentional schema boundary. Both render paths must still
use the same CHP page identity, shared typography, and reusable content helpers.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import signal
import struct
import subprocess
import tempfile
import xml.etree.ElementTree as ET
import zlib
from dataclasses import replace
from io import BytesIO
from itertools import pairwise
from pathlib import Path
from typing import Any
from uuid import UUID

import anyio
import pytest
from pypdf import PdfReader

from cti_app.application.production_artifact_store import ProductionArtifactStore
from cti_app.application.publication_augmentation import augment_publication_with_opinion
from cti_app.application.publication_builder import build_publication_document_v5
from cti_app.application.semantic_annotation import EnglishTermDetector, SemanticAnnotator
from cti_app.application.typst_compilation import (
    TYPST_COMPILER_VERSION,
    TypstCompileRequest,
    load_font_bundle_snapshot,
    materialize_font_bundle,
)
from cti_app.application.typst_render_execution import TypstRenderExecutor
from cti_app.application.typst_rendering import (
    TemplateFile,
    TypstDraftPreviewDocument,
    TypstMediaRef,
    TypstRenderer,
    TypstRenderSource,
    TypstTemplateBundle,
    _opinion_text_spans,
    load_template_bundle,
)
from cti_app.domain.analyst_opinion import (
    AnalystObservationRelation,
    AnalystObservationState,
    AnalystObservationV1,
    AnalystOpinionStatus,
    ImplantMaterialEditorialV1,
    ImplantMaterialType,
    OpinionBlock,
    OpinionBlockType,
    opinion_blocks_with_implant_materials,
    opinion_blocks_with_observations,
)
from cti_app.domain.investigation import FindingAssessment, FindingKind
from cti_app.domain.investigation_graph import (
    InvestigationGraph,
    InvestigationGraphConfidence,
    InvestigationGraphDirection,
    InvestigationGraphEdge,
    InvestigationGraphEvidenceBasis,
    InvestigationGraphEvidenceRef,
    InvestigationGraphNode,
    InvestigationGraphNodeKind,
    InvestigationGraphSource,
)
from cti_app.domain.production_editorial_enrichment import (
    DiagramEdgeV1,
    DiagramGroupV1,
    DiagramNodeRole,
    DiagramNodeV1,
    DiagramProfile,
    DiagramRelationDirection,
    DiagramRelationType,
    DiagramSpecV1,
    EnrichmentDiagramDirection,
    EnrichmentDiagramKind,
    EnrichmentPlacementKind,
    editorial_enrichment_from_json,
)
from cti_app.domain.production_synthesis import SynthesisUncertaintyV1
from cti_app.domain.publication import (
    ArtifactType,
    PublicationIndicatorGroupV1,
    PublicationIndicatorV1,
    PublicationParagraphV1,
    PublicationSectionKind,
    PublicationSectionV1,
    PublicationTimelineEntryV1,
)
from cti_app.domain.publication_document import (
    PublicationDocumentV4,
    PublicationDocumentV5,
    PublicationDocumentV7,
    PublicationIOCDisposition,
    PublicationTableColumnV1,
    PublicationTableRowV1,
    publication_document_text_anchors,
    publication_document_v5_sha256,
    serialize_publication_document,
)
from cti_app.domain.publication_kind import PublicationKind
from cti_app.domain.semantic_annotation import (
    SEMANTIC_ANNOTATION_POLICY_VERSION,
    SEMANTIC_ANNOTATION_SCHEMA_VERSION,
    SemanticAnnotationProposalV1,
    SemanticParagraphV1,
    SemanticRole,
    SemanticTextSpanV1,
    SemanticTextV1,
)
from cti_app.infrastructure.d2_diagram_compiler import D2_COMPILER_VERSION, D2DiagramCompiler
from cti_app.infrastructure.typst_compiler import (
    TypstProcessResult,
    TypstProcessStatus,
    TypstSubprocessCompiler,
)
from tests.test_publication_builder_v4 import _canonical_inputs, _enrichment_with
from tests.test_publication_document_v6 import _approved_opinion
from tests.test_typst_rendering import (
    _diagram_at,
    _figure_at,
    _frontmatter_v6_case,
    _full_document,
    _table_at,
)

pytest_plugins = (
    "tests.test_typst_compiler_runtime",
    "tests.test_d2_diagram_compiler_runtime",
)

_REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
_CHP_TYPST_ROOT = _REPOSITORY_ROOT / "chpTypst"
_FONT_BUNDLE_LOCK = _REPOSITORY_ROOT / "infra" / "typst-fonts.lock"


def _expanded_path(value: str) -> Path:
    return Path(value).expanduser()


_IMPORT_RE = re.compile(r'^\s*#import\s+"([^"]+)"\s*:\s*(.*?)\s*$', re.MULTILINE)
_IDENTIFIER_RE = re.compile(r"\*|[A-Za-z_][A-Za-z_0-9-]*")


def _render(document, bundle, *, document_label: str = "Libellé de fixture"):
    return TypstRenderer().render(document, bundle, document_label=document_label)


def _run_blocking(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
    # Short Poppler/git helpers in tests; the thread-offloading ceremony adds nothing here.
    return subprocess.run(*args, **kwargs)


def _run_typst_compile(argv: tuple[str, ...]) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(argv, capture_output=True, check=False, timeout=20)


def _write_pdf(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)


def _write_test_file_bytes(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)


@pytest.fixture
def d2_binary() -> str:
    binary = os.environ.get("D2_BINARY") or shutil.which("d2")
    if binary is None:
        pytest.skip("d2 executable is not installed")
    try:
        probe = subprocess.run((binary, "--version"), capture_output=True, check=False, timeout=10)
    except (OSError, subprocess.TimeoutExpired) as exc:
        pytest.skip(f"d2 version check failed: {exc}")
    reported = probe.stdout.decode("utf-8", errors="replace").strip().removeprefix("v")
    if probe.returncode != 0 or reported != D2_COMPILER_VERSION:
        pytest.skip(f"d2 {D2_COMPILER_VERSION} is required, found {reported!r}")
    return binary


def _small_png_fixture(width: int = 64, height: int = 48) -> bytes:
    return _png_fixture(width, height)


def _png_fixture(width: int, height: int, *, dpi: int | None = None) -> bytes:
    def chunk(kind: bytes, payload: bytes) -> bytes:
        body = kind + payload
        return struct.pack(">I", len(payload)) + body + struct.pack(">I", zlib.crc32(body))

    pixels = b"".join(b"\x00" + b"\x20\x70\x90\xff" * width for _ in range(height))
    physical_size = (
        chunk(
            b"pHYs",
            struct.pack(">IIB", round(dpi / 0.0254), round(dpi / 0.0254), 1),
        )
        if dpi is not None
        else b""
    )
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
        + physical_size
        + chunk(b"IDAT", zlib.compress(pixels, level=9))
        + chunk(b"IEND", b"")
    )


class _SynchronousTypstProcessRunner:
    """Run the real pinned binary without Snap's lingering asyncio pipe handles."""

    async def run(
        self,
        argv: tuple[str, ...] | list[str],
        *,
        environment: dict[str, str],
        timeout_seconds: float,
        stdout_limit: int,
        stderr_limit: int,
    ) -> TypstProcessResult:
        def invoke() -> TypstProcessResult:
            with tempfile.TemporaryFile() as stdout_file, tempfile.TemporaryFile() as stderr_file:
                process = subprocess.Popen(
                    tuple(argv),
                    stdin=subprocess.DEVNULL,
                    stdout=stdout_file,
                    stderr=stderr_file,
                    env=dict(environment),
                    start_new_session=True,
                )
                try:
                    exit_code = process.wait(timeout=timeout_seconds)
                    timed_out = False
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    exit_code = process.wait(timeout=5)
                    timed_out = True
                stdout_file.seek(0)
                stderr_file.seek(0)
                stdout = stdout_file.read(stdout_limit + 1)
                stderr = stderr_file.read(stderr_limit + 1)
                if timed_out:
                    status = TypstProcessStatus.TIMED_OUT
                    exit_code = None
                elif len(stdout) > stdout_limit:
                    status = TypstProcessStatus.STDOUT_LIMIT
                elif len(stderr) > stderr_limit:
                    status = TypstProcessStatus.STDERR_LIMIT
                else:
                    status = (
                        TypstProcessStatus.SUCCEEDED
                        if exit_code == 0
                        else TypstProcessStatus.NON_ZERO_EXIT
                    )
                return TypstProcessResult(
                    status,
                    exit_code,
                    stdout[:stdout_limit],
                    stderr[:stderr_limit],
                )

        return invoke()


def _write_diagram_figure_review_artifacts(
    *,
    directory: Path,
    pdf_bytes: bytes,
    page_text: list[str],
    rasterizer: str | None,
) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    pdf_path = directory / "diagram-figure-review.pdf"
    pdf_path.write_bytes(pdf_bytes)
    if rasterizer is None:
        return

    diagram_page = next(
        index + 1 for index, text in enumerate(page_text) if "Résolution du C2 iranien" in text
    )
    relationship_page = next(
        index + 1
        for index, text in enumerate(page_text)
        if "Documents, fichiers déposés et infrastructure de résolution documentés" in text
    )
    figure_page = next(
        index + 1
        for index, text in enumerate(page_text)
        if "Capture d'une preuve technique" in text
    )
    for page_number, output_name in (
        (diagram_page, "diagram-bitcoin-flow"),
        (relationship_page, "diagram-relationship"),
        (figure_page, "figure-archived-source"),
    ):
        subprocess.run(
            (
                rasterizer,
                "-f",
                str(page_number),
                "-l",
                str(page_number),
                "-r",
                "144",
                "-png",
                "-singlefile",
                str(pdf_path),
                str(directory / output_name),
            ),
            check=True,
            capture_output=True,
        )
        assert (directory / f"{output_name}.png").is_file()


def _load_review_enrichment(path: str):
    return editorial_enrichment_from_json(json.loads(Path(path).read_text(encoding="utf-8")))


@pytest.fixture
def chp_parity_document() -> PublicationDocumentV4:
    """Use the existing domain-backed V4 fixture and its rich-block helpers."""
    table = _table_at(
        "parity-table",
        "Observed command table",
        EnrichmentPlacementKind.AFTER_LEAD,
    )
    wide_table = replace(
        table,
        columns=(
            PublicationTableColumnV1("command", "Command literal and documented invocation"),
            PublicationTableColumnV1("effect", "Purpose, effect, and evidence scope"),
        ),
        rows=(
            PublicationTableRowV1(
                (
                    "-enc powershell.exe [placeholder invocation from evidence]",
                    "Execution role and observed effect, with limits stated beside the "
                    "mechanism rather than compressed into prose.",
                ),
                table.rows[0].evidence_refs,
            ),
            PublicationTableRowV1(
                (
                    "[second documented command placeholder]",
                    "A longer effect description demonstrates predictable wrapping within "
                    "the content-derived column width.",
                ),
                table.rows[0].evidence_refs,
            ),
        ),
    )
    document = _full_document(
        tables=(wide_table,),
        diagrams=(
            replace(
                _diagram_at(
                    "parity-diagram",
                    "Diagram asset title",
                    EnrichmentPlacementKind.AFTER_SECTION,
                    index=0,
                ),
                caption="Diagram asset caption.",
            ),
        ),
        figures=(
            replace(
                _figure_at(
                    "parity-figure",
                    "Source figure caption.",
                    EnrichmentPlacementKind.END,
                ),
                provenance=(
                    "archived source document 65d67fad-2db8-4e50-a6a0-6fd09e790000; "
                    "/html[1]/body[1]/div[3]/img[3]; anchor: "
                    "https://secret.example/image.png"
                ),
            ),
        ),
    )
    indicators = tuple(
        replace(
            group,
            indicators=tuple(
                replace(
                    indicator,
                    value="https://display.example/path",
                    normalized_value="https://display.example/path",
                )
                for indicator in group.indicators
            ),
        )
        if group.artifact_type is ArtifactType.URL
        else group
        for group in document.indicators
    )
    return replace(
        document,
        title="CHP visual parity fixture",
        indicators=indicators,
        lead=(
            replace(document.lead[0], text="Synthesis lead paragraph for parity coverage."),
            replace(document.lead[1], text="A second lead paragraph."),
        ),
        sections=(
            replace(
                document.sections[0],
                heading="Accès initial",
                paragraphs=(
                    replace(
                        document.sections[0].paragraphs[0],
                        text="Section paragraph describing the observed activity.",
                    ),
                ),
            ),
            replace(
                document.sections[0],
                heading="Persistance",
                paragraphs=(
                    replace(
                        document.sections[0].paragraphs[0],
                        text="The activity maintains access through a documented task.",
                    ),
                ),
            ),
            replace(
                document.sections[0],
                heading="Détection",
                paragraphs=(
                    replace(
                        document.sections[0].paragraphs[0],
                        text="The report identifies the process relationship as observable.",
                    ),
                ),
            ),
        ),
        uncertainties=(
            replace(
                document.uncertainties[0],
                text="extraction_source_skipped:fixture",
            ),
            replace(
                document.uncertainties[0],
                text="synthesis_output_invalid:fixture",
            ),
        ),
    )


def _typst_imports(source: str) -> dict[str, set[str]]:
    imports: dict[str, set[str]] = {}
    for module_path, raw_identifiers in _IMPORT_RE.findall(source):
        identifiers = set(_IDENTIFIER_RE.findall(raw_identifiers))
        imports.setdefault(module_path, set()).update(identifiers)
    return imports


def _resolved_imports(
    source_path: Path, *, importer_path: Path | None = None
) -> dict[Path, set[str]]:
    import_directory = (importer_path or source_path).parent
    return {
        (import_directory / relative_path).resolve(): identifiers
        for relative_path, identifiers in _typst_imports(
            source_path.read_text(encoding="utf-8")
        ).items()
    }


def _normalized_pdf_text(reader: PdfReader) -> tuple[str, str]:
    extracted = "\n".join(page.extract_text() or "" for page in reader.pages)
    normalized = " ".join(extracted.split())
    return normalized, re.sub(r"\s+", "", extracted)


def _page_content_lines(page_text: str) -> list[str]:
    return [
        line.strip()
        for line in page_text.splitlines()
        if line.strip()
        and re.fullmatch(r"\d+\s*/\s*\d+", line.strip()) is None
        and not line.strip().startswith("Bulletin-")
    ]


def _page_body_text_lines(page: Any) -> list[tuple[float, float, str]]:
    positioned: list[tuple[float, float, str]] = []

    def collect(
        text: str,
        ctm: Any,
        text_matrix: Any,
        font_dictionary: Any,
        font_size: float,
    ) -> None:
        del font_dictionary
        if not text.strip() or font_size < 7:
            return
        y = ctm[1] * text_matrix[4] + ctm[3] * text_matrix[5] + ctm[5]
        if 50 <= y <= 785:
            positioned.append((float(y), float(font_size), text.strip()))

    page.extract_text(visitor_text=collect)
    positioned.sort(key=lambda item: item[0], reverse=True)
    lines: list[tuple[float, float, str]] = []
    for y, font_size, text in positioned:
        if lines and abs(lines[-1][0] - y) <= max(2.0, 0.45 * min(lines[-1][1], font_size)):
            prior_y, prior_size, prior_text = lines[-1]
            line_y = prior_y if prior_size >= font_size else y
            lines[-1] = (line_y, max(prior_size, font_size), f"{prior_text} {text}")
        else:
            lines.append((y, font_size, text))
    return lines


def _assert_page_body_text_does_not_overlap(reader: PdfReader) -> None:
    for page_number, page in enumerate(reader.pages, start=1):
        lines = _page_body_text_lines(page)
        for upper, lower in pairwise(lines):
            gap = upper[0] - lower[0]
            minimum_gap = 0.9 * max(upper[1], lower[1])
            assert gap >= minimum_gap, (
                f"page {page_number} has overlapping text lines: "
                f"{upper[2]!r} at y={upper[0]:.2f}pt and "
                f"{lower[2]!r} at y={lower[0]:.2f}pt "
                f"(gap {gap:.2f}pt, need {minimum_gap:.2f}pt)"
            )


def _keep_with_next_sections(
    target: str,
    filler_count: int,
    table: dict[str, object] | None = None,
) -> list[dict[str, object]]:
    filler = [
        {"type": "paragraph", "text": f"Boundary filler {index:03d}."}
        for index in range(filler_count)
    ]
    sections: list[dict[str, object]] = [
        {"type": "references", "timeline": [], "blocks": [], "sources": []}
    ]
    if target in {"table", "long-table"}:
        assert table is not None
        table["title"] = (
            "Vulnérabilités cataloguées par système"
            if target == "table"
            else "Long table pagination probe"
        )
        table["columns"] = ["Système", "Vulnérabilités recherchées"]
        table["column_weights"] = [1.0, 1.0]
        if target == "table":
            table["rows"] = [
                ["Windows", "CVE-2025-001"],
                ["Linux", "CVE-2025-002"],
                ["VPN", "CVE-2025-003"],
                ["Firewall", "CVE-2025-004"],
                ["Hypervisor", "CVE-2025-005"],
            ]
        else:
            long_description = (
                "Description text that wraps across multiple table lines to exercise "
                "repeated headers when the table continues onto another page. "
            ) * 3
            table["rows"] = [
                [f"System {index:02d}", f"Finding {index:02d}. {long_description}"]
                for index in range(1, 31)
            ]
        table.pop("semantic_title", None)
        table.pop("semantic_columns", None)
        table.pop("semantic_cells", None)
        sections.append({"type": "synthesis", "blocks": [*filler, table]})
    else:
        sections.append({"type": "synthesis", "blocks": filler})
    return sections


async def _assert_real_typst_keep_with_next_case(
    *,
    tmp_path: Path,
    typst_binary: str,
    font_bundle_root: Path,
    template_files: tuple[TemplateFile, ...],
    source: TypstRenderSource,
    target: str,
    edition: bool = False,
) -> None:
    """Check real Typst page-boundary behavior and body-line geometry."""
    render_source = source
    control_files = tuple(
        replace(
            file,
            content=file.content.replace(b"sticky: true", b"sticky: false")
            .replace(b"breakable: false", b"breakable: true")
            .replace(b"table.header(repeat: true, ..header-cells),", b"..header-cells,")
            .replace(b"repeat: true", b"repeat: false"),
        )
        for file in template_files
    )
    font_snapshot = load_font_bundle_snapshot(font_bundle_root, _FONT_BUNDLE_LOCK)
    font_root = tmp_path / f"{target}-font-snapshot"
    font_root.mkdir()
    font_paths = materialize_font_bundle(font_snapshot, font_root)

    def make_render_data(filler_count: int) -> bytes:
        data = json.loads(render_source.render_data_bytes)
        publication = data["publications"][0] if edition else data
        table = None
        if target in {"table", "long-table"}:
            table = next(
                block
                for section in publication["content_sections"]
                for block in section.get("blocks", ())
                if block["type"] == "table"
            )
        publication["content_sections"] = _keep_with_next_sections(target, filler_count, table)
        if target == "ioc":
            assert publication["article_format"] is not None
            publication["article_format"]["ioc_categories"] = {
                "ips": [{"value": {"text": f"192.0.2.{index}"}} for index in range(1, 14)],
                "urls": [],
                "domains": [],
                "files": [],
            }
        return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()

    async def prepare_workspace(name: str, files: tuple[TemplateFile, ...]) -> tuple[Path, Path]:
        workspace = tmp_path / name
        _build_workspace(
            workspace,
            bundle_files=files,
            render_data_bytes=make_render_data(0),
            media_refs=render_source.media_refs,
        )
        data_path = workspace / render_source.render_data_relative_path
        if data_path != workspace / "RENDERER" / "render-data.json":
            (workspace / "RENDERER" / "render-data.json").unlink(missing_ok=True)
            data_path.parent.mkdir(parents=True, exist_ok=True)
            data_path.write_bytes(make_render_data(0))
        return workspace, data_path

    fixed_workspace, fixed_data_path = await prepare_workspace(
        f"{target}-sticky-output", template_files
    )

    async def compile_at(workspace: Path, data_path: Path, filler_count: int) -> PdfReader:
        render_data = make_render_data(filler_count)
        _write_test_file_bytes(data_path, render_data)
        output_path = workspace / "keep-with-next.pdf"
        argv = [typst_binary, "compile", "--root", str(workspace)]
        for font_path in font_paths:
            argv.extend(("--font-path", str(font_path)))
        argv.extend(
            (
                "--ignore-system-fonts",
                "--creation-timestamp",
                "0",
                str(workspace / render_source.entrypoint_relative_path),
                str(output_path),
            )
        )
        completed = _run_typst_compile(tuple(argv))
        assert completed.returncode == 0, completed.stderr.decode("utf-8", errors="replace")
        return PdfReader(BytesIO(output_path.read_bytes()), strict=True)

    marker = (
        "Vulnérabilités cataloguées par système"
        if target == "table"
        else "Long table pagination probe"
        if target == "long-table"
        else "IOC"
    )
    following = (
        ("Système", "Windows")
        if target == "table"
        else ("Système", "System 01")
        if target == "long-table"
        else ("Adresses IP :", "192.0.2.1")
    )
    filler_count = 30 if target == "long-table" else 60
    control_page_index: int | None = None
    selected_filler_count = filler_count
    if target == "long-table":
        control_workspace, control_data_path = await prepare_workspace(
            f"{target}-unsticky-control", control_files
        )
        observed_boundaries: list[str] = []
        for candidate_filler_count in range(filler_count + 50, max(-1, filler_count - 20), -1):
            control_reader = await compile_at(
                control_workspace, control_data_path, candidate_filler_count
            )
            for page_index, page in enumerate(control_reader.pages[:-1]):
                page_text = page.extract_text() or ""
                lines = _page_content_lines(page_text)
                next_page_text = control_reader.pages[page_index + 1].extract_text() or ""
                if marker in page_text:
                    header_is_present = all(
                        heading in page_text
                        for heading in ("Système", "Vulnérabilités recherchées")
                    )
                    observed_boundaries.append(
                        f"fill={candidate_filler_count}, page={page_index}, "
                        f"header={header_is_present}, first-row-here={following[-1] in page_text}, "
                        f"first-row-next={following[-1] in next_page_text}, "
                        f"tail={' '.join(lines[-5:])!r}"
                    )
                page_ending = " ".join(lines[-2:])
                header_is_last = all(
                    heading in page_ending for heading in ("Système", "Vulnérabilités recherchées")
                )
                first_row = following[-1]
                if (
                    marker in page_text
                    and header_is_last
                    and first_row not in page_text
                    and first_row in next_page_text
                ):
                    control_page_index = page_index
                    selected_filler_count = candidate_filler_count
                    break
            if control_page_index is not None:
                break
        assert control_page_index is not None, (
            f"could not calibrate a split table {marker!r} at {filler_count} filler blocks; "
            f"title boundaries: {observed_boundaries!r}"
        )

    fixed_reader = await compile_at(fixed_workspace, fixed_data_path, selected_filler_count)
    _assert_page_body_text_does_not_overlap(fixed_reader)
    fixed_page_index = next(
        (
            page_index
            for page_index, page in enumerate(fixed_reader.pages)
            if marker in (page_text := (page.extract_text() or ""))
            and (target != "ioc" or all(item in page_text for item in following))
        ),
        None,
    )
    assert fixed_page_index is not None
    if control_page_index is not None:
        assert fixed_page_index > control_page_index
    else:
        assert fixed_page_index > 0
    fixed_page_text = fixed_reader.pages[fixed_page_index].extract_text() or ""
    assert all(item in fixed_page_text for item in following)
    fixed_page_lines = _page_body_text_lines(fixed_reader.pages[fixed_page_index])
    marker_line_index = next(
        index for index, line in enumerate(fixed_page_lines) if marker in line[2]
    )
    following_lines = fixed_page_lines[marker_line_index + 1 :]
    assert len(following_lines) >= 3, (
        f"{marker!r} has fewer than three following body lines on its page: "
        f"{[line[2] for line in following_lines]!r}"
    )
    if target == "ioc":
        following_text = " ".join(line[2] for line in following_lines)
        assert "Adresses IP" in following_text
        assert all(f"192.0.2.{index}" in following_text for index in range(1, 4))
    elif target == "table":
        table_page_text = fixed_reader.pages[fixed_page_index].extract_text() or ""
        assert all(
            row_label in table_page_text
            for row_label in ("Windows", "Linux", "VPN", "Firewall", "Hypervisor")
        )
        assert "Vulnérabilités recherchées" in table_page_text
        previous_page_lines = _page_content_lines(
            fixed_reader.pages[fixed_page_index - 1].extract_text() or ""
        )
        assert previous_page_lines
        assert "Vulnérabilités recherchées" not in " ".join(previous_page_lines[-2:])
    else:
        assert target == "long-table"
        first_table_page_text = fixed_reader.pages[fixed_page_index].extract_text() or ""
        first_page_rows = [
            f"System {index:02d}"
            for index in range(1, 31)
            if f"System {index:02d}" in first_table_page_text
        ]
        assert len(first_page_rows) >= 2, (
            f"long table starts with fewer than two body rows: {first_page_rows!r}"
        )
        assert "Vulnérabilités recherchées" in first_table_page_text
        continuation_pages = [
            page
            for page in fixed_reader.pages[fixed_page_index + 1 :]
            if re.search(r"System \d{2}", page.extract_text() or "")
        ]
        assert continuation_pages, "30-row table did not continue on a later page"
        for continuation_page in continuation_pages:
            continuation_text = continuation_page.extract_text() or ""
            assert "Vulnérabilités recherchées" in continuation_text
            continuation_rows = [
                f"System {index:02d}"
                for index in range(1, 31)
                if f"System {index:02d}" in continuation_text
            ]
            assert len(continuation_rows) >= 2, (
                f"continuation page has fewer than two body rows: {continuation_rows!r}"
            )
    previous_page_lines = _page_content_lines(
        fixed_reader.pages[fixed_page_index - 1].extract_text() or ""
    )
    assert previous_page_lines
    assert previous_page_lines[-1] != marker
    assert any("Boundary filler" in line for line in previous_page_lines[-3:])


def _embedded_visual_xobject_count(reader: PdfReader) -> int:
    """Count image and form XObjects, including vector SVG forms, across pages."""
    count = 0
    for page in reader.pages:
        resources = page.get("/Resources")
        if resources is None:
            continue
        xobjects = resources.get_object().get("/XObject")
        if xobjects is None:
            continue
        for reference in xobjects.get_object().values():
            subtype = reference.get_object().get("/Subtype")
            if subtype in ("/Image", "/Form"):
                count += 1
    return count


def _legacy_href_compatible(value: Any) -> Any:
    """Add the inert href key that historical templates read for technical-annex rows."""
    if isinstance(value, dict):
        patched = {key: _legacy_href_compatible(item) for key, item in value.items()}
        if "reference_id_spans" in patched and "href" not in patched:
            patched["href"] = "https://example.invalid/"
        return patched
    if isinstance(value, list):
        return [_legacy_href_compatible(item) for item in value]
    return value


def _build_workspace(
    workspace_root: Path,
    *,
    bundle_files: tuple[TemplateFile, ...],
    render_data_bytes: bytes,
    media_refs: tuple[TypstMediaRef, ...],
) -> None:
    for template_file in bundle_files:
        destination = workspace_root / template_file.relative_path
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(template_file.content)

    renderer_root = workspace_root / "RENDERER"
    (renderer_root / "render-data.json").write_bytes(render_data_bytes)
    media_root = renderer_root / "media"
    media_root.mkdir(parents=True, exist_ok=True)
    for media_ref in media_refs:
        destination = workspace_root / "RENDERER" / media_ref.media_path
        destination.parent.mkdir(parents=True, exist_ok=True)
        if media_ref.expected_mime_type == "image/svg+xml":
            destination.write_text(
                '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 480 160">'
                '<rect x="8" y="34" width="180" height="92" rx="8" '
                'fill="#E8EEF3" stroke="#243B53" stroke-width="3"/>'
                '<rect x="292" y="34" width="180" height="92" rx="8" '
                'fill="#E8EEF3" stroke="#243B53" stroke-width="3"/>'
                '<path d="M190 80h96m0 0-14-12m14 12-14 12" '
                'fill="none" stroke="#243B53" stroke-width="4"/>'
                '<text x="26" y="85" font-family="sans-serif" font-size="19" '
                'fill="#243B53">ExampleRAT</text>'
                '<text x="328" y="85" font-family="sans-serif" font-size="19" '
                'fill="#243B53">Execution</text>'
                '<text x="201" y="112" font-family="sans-serif" font-size="13" '
                'fill="#243B53">launches</text></svg>',
                encoding="utf-8",
            )
        elif media_ref.expected_mime_type == "image/png":
            shutil.copyfile(_CHP_TYPST_ROOT / "UTILS" / "chap.png", destination)
        else:
            raise AssertionError(f"Unexpected fixture media type: {media_ref.expected_mime_type}")


def test_direct_v4_composition_is_deliberate_and_shares_chp_visual_modules() -> None:
    """Keep the V4 schema boundary while sharing the human template's CHP identity."""
    production_entry = _CHP_TYPST_ROOT / "RENDERER" / "publication.typ"
    human_entry = _CHP_TYPST_ROOT / "TEMPLATES" / "article.typ"
    # `main.typ` is what applies the document style to the human articles; the
    # TEMPLATES/article.typ fragment is included inside it.
    human_document_entry = _CHP_TYPST_ROOT / "main.typ"
    production_source = production_entry.read_text(encoding="utf-8")
    human_source = human_entry.read_text(encoding="utf-8")
    human_document_source = human_document_entry.read_text(encoding="utf-8")
    production_imports = _resolved_imports(production_entry)
    production_helpers_path = (_CHP_TYPST_ROOT / "RENDERER" / "publication_helpers.typ").resolve()
    production_helpers_source = production_helpers_path.read_text(encoding="utf-8")
    # The template is copied to an article directory before Typst resolves its
    # ../../UTILS imports.
    human_imports = _resolved_imports(
        human_entry,
        importer_path=_CHP_TYPST_ROOT / "articles" / "article01" / "article01.typ",
    )
    human_document_imports = _resolved_imports(human_document_entry)

    document_style = (_CHP_TYPST_ROOT / "UTILS" / "document_style.typ").resolve()
    publication_helpers = (_CHP_TYPST_ROOT / "RENDERER" / "publication_helpers.typ").resolve()
    shared_helpers = (_CHP_TYPST_ROOT / "UTILS" / "helpers.typ").resolve()
    colors = (_CHP_TYPST_ROOT / "UTILS" / "colors.typ").resolve()
    header_footer = (_CHP_TYPST_ROOT / "UTILS" / "header_footer.typ").resolve()
    assert production_imports[document_style] == {"apply-document-style"}
    assert human_document_imports[document_style] == {"apply-document-style"}
    assert production_imports[publication_helpers] == {"render-publication"}
    assert human_imports[shared_helpers] >= {"article", "ioc-list", "styled-table"}
    assert "#apply-document-style(" in production_source
    assert "document-header: publication.at(" in production_source
    assert "brand-logo-available: publication.at(" in production_source
    assert "#render-publication(publication)" in production_source
    assert re.search(r"#apply-document-style\s*\[", human_document_source)
    assert re.search(r"#article\s*\(", human_source)
    assert not re.search(r"\barticle\s*\(", production_source + production_helpers_source)
    assert re.search(
        r"heading\(level:\s*1\).*?publication\.title",
        production_helpers_source,
        re.DOTALL,
    )

    production_helpers_imports = _resolved_imports(production_helpers_path)
    assert production_helpers_imports[shared_helpers] >= {
        "semantic-text",
        "semantic-or-plain",
        "code-font-families",
        "noteAnalyste",
        "tag",
        "publication-url-footnote",
    }
    assert "source-list" not in production_helpers_imports[shared_helpers]
    assert production_helpers_imports[colors] == {
        "accent",
        "grey",
        "purple",
        "purple-light",
    }
    style_imports = _resolved_imports(document_style)
    assert style_imports[header_footer] == {"report-header", "report-footer"}
    assert style_imports[colors] == {"purple"}
    assert _resolved_imports(shared_helpers)[colors] == {"*"}
    assert _resolved_imports(header_footer)[colors] == {"dark", "light-grey"}
    style_source = document_style.read_text(encoding="utf-8")
    helper_source = shared_helpers.read_text(encoding="utf-8")
    color_source = colors.read_text(encoding="utf-8")
    assert re.search(r"paper:\s*\"a4\"", style_source)
    assert re.search(r"font:\s*\"Hanken Grotesk\"", style_source)
    assert re.search(r"header:\s*report-header", style_source)
    assert re.search(r"footer:\s*report-footer", style_source)
    assert re.search(r"show heading\.where\(level:\s*1\).*?fill:\s*purple", style_source, re.DOTALL)
    assert re.search(r"#let article\s*\(.*?fill:\s*purple", helper_source, re.DOTALL)
    assert re.search(r"#let section-title\s*\(.*?fill:\s*purple", helper_source, re.DOTALL)
    assert re.search(r"#let purple\s*=\s*rgb\(\"#[0-9A-Fa-f]{6}\"\)", color_source)
    assert "#let publication-styled-table" in production_helpers_source
    assert "text-size: 8pt" in production_helpers_source
    assert "set text(size: text-size)" in production_helpers_source
    assert 'rgb("#5D7374")' in production_helpers_source
    assert "fill: white" in production_helpers_source
    assert 'stroke: 0.4pt + rgb("#AEB7C0")' in production_helpers_source
    diagram_renderer = production_helpers_source.split("#let render-diagram(", 1)[1]
    assert re.search(
        r"let image-height-fraction = .*?else \{\s*0\.35\s*\}",
        diagram_renderer,
        re.DOTALL,
    )
    assert "max-height-fraction: image-height-fraction" in diagram_renderer
    assert "align(center)[" in production_helpers_source
    assert 'style: "italic"' in production_helpers_source


def test_brief_synthesis_uses_explicit_paragraph_gap_and_article_default() -> None:
    helpers = (_CHP_TYPST_ROOT / "RENDERER" / "publication_helpers.typ").read_text(encoding="utf-8")
    assert "#let render-body-block(" in helpers
    assert "paragraph-gap: 0pt" in helpers
    assert "article-style: false" in helpers
    assert "#if paragraph-gap > 0pt [#v(paragraph-gap)]" in helpers
    synthesis_start = helpers.index('} else if content_section.type == "synthesis" [')
    chronology_start = helpers.index('] else if content_section.type == "chronology" [')
    synthesis = helpers[synthesis_start:chronology_start]
    assert "paragraph-gap: if has-next-paragraph { 1.4em } else { 0pt }" in synthesis
    assert synthesis.count("render-body-block(") == 3
    assert synthesis.count("paragraph-gap: if has-next-paragraph { 1.4em } else { 0pt }") == 2
    assert "paragraph-gap: 1.4em" in synthesis
    assert "legacy-paragraph-spacing: true" in synthesis
    assert "#set par(spacing: 1em)" not in synthesis


@pytest.mark.asyncio
async def test_real_typst_pdf_preserves_chp_publication_structure(
    tmp_path: Path,
    typst_binary: str,
    font_bundle_root: Path,
    chp_parity_document: PublicationDocumentV4,
) -> None:
    template_bundle = load_template_bundle(_CHP_TYPST_ROOT)
    render_source = _render(chp_parity_document, template_bundle)
    workspace_root = tmp_path / "workspace"
    _build_workspace(
        workspace_root,
        bundle_files=template_bundle.files,
        render_data_bytes=render_source.render_data_bytes,
        media_refs=render_source.media_refs,
    )

    font_snapshot = load_font_bundle_snapshot(font_bundle_root, _FONT_BUNDLE_LOCK)
    font_root = tmp_path / "font-snapshot"
    font_root.mkdir()
    request = TypstCompileRequest(
        workspace_root=workspace_root,
        entrypoint_relative_path="RENDERER/publication.typ",
        font_paths=materialize_font_bundle(font_snapshot, font_root),
    )
    compiled = await TypstSubprocessCompiler(binary=str(typst_binary)).compile(request)
    reader = PdfReader(BytesIO(compiled.content), strict=True)
    assert compiled.compiler_version == TYPST_COMPILER_VERSION
    assert len(reader.pages) >= 1
    assert not reader.is_encrypted

    text, _ = _normalized_pdf_text(reader)
    for placeholder in (
        "Bulletin-CODE",
        "Bulletin n°XX",
        "infrastructures X",
        "XX",
        "CODE",
    ):
        assert placeholder not in text

    expected_text = (
        "CHP visual parity fixture",
        "Références",
        "Synthèse",
        "Accès initial",
        "Persistance",
        "Détection",
        "Synthesis lead paragraph for parity coverage.",
        "A second lead paragraph.",
        "Observed command table",
        "Command",
        "Purpose",
        "-enc",
        "Execution",
        "Section paragraph describing the observed activity.",
        "Figure 1 : Diagram asset caption.",
        "Figure 2 : Source figure caption.",
        "Display ip",
        "normalized-domain",
        "https://display.example/path",
        "normalized-hash",
        "Adresses IP :",
        "Noms de domaine :",
        "Fichiers :",
        "IOC",
        "https://example.test/one",
        "https://example.test/two",
    )
    for expected in expected_text:
        assert expected in text
    assert "Source : example.test — p. 1" not in text
    for internal_detail in (
        "Provenance",
        "65d67fad-2db8-4e50-a6a0-6fd09e790000",
        "/html[1]",
        "secret.example",
        "HTML image",
    ):
        assert internal_detail not in text
    assert "synthesis_internal_heading" not in text

    brief_document = replace(
        chp_parity_document,
        title="GTG-30004 brief",
        lead=(
            replace(
                chp_parity_document.lead[0],
                text="Le rapport décrit brièvement une activité documentée.",
            ),
        ),
        sections=(),
        timeline=chp_parity_document.timeline,
        indicators=(),
        tables=(),
        diagrams=(),
        figures=(),
    )
    brief_render_source = _render(brief_document, template_bundle)
    brief_workspace_root = tmp_path / "brief-workspace"
    _build_workspace(
        brief_workspace_root,
        bundle_files=template_bundle.files,
        render_data_bytes=brief_render_source.render_data_bytes,
        media_refs=brief_render_source.media_refs,
    )
    brief_request = TypstCompileRequest(
        workspace_root=brief_workspace_root,
        entrypoint_relative_path="RENDERER/publication.typ",
        font_paths=materialize_font_bundle(font_snapshot, font_root),
    )
    brief_compiled = await TypstSubprocessCompiler(binary=str(typst_binary)).compile(brief_request)
    brief_text, _ = _normalized_pdf_text(PdfReader(BytesIO(brief_compiled.content), strict=True))
    assert "GTG-30004 brief" in brief_text
    assert "Synthèse" in brief_text
    assert "SYNTHÈSE" not in brief_text
    assert "Chronologie" in brief_text
    assert "Références" in brief_text
    assert brief_text.index("Références") < brief_text.index("Chronologie")
    assert all(title not in brief_text for title in ("Accès initial", "Persistance", "Détection"))
    assert "extraction_source_skipped" not in text
    assert "synthesis_output_invalid" not in text
    assert "Attribution remains unresolved" not in text
    assert text.count("Références") == 1
    assert "CHRONOLOGIE" not in brief_text
    assert "Sources complémentaires" not in text
    assert "https://example.test/one" in brief_text
    assert "https://example.test/two" in brief_text
    assert "No display date" not in brief_text
    assert "Several source event" not in brief_text
    assert re.search(r"3 février 2025\s+One source event", brief_text)
    assert brief_text.index("Chronologie") < brief_text.index("Synthèse")
    assert text.count("Synthesis lead paragraph for parity coverage.") == 1
    assert text.count("A second lead paragraph.") == 1
    assert "2 janvier 2025 : Example Lab publie « Primary source »" in text
    assert "https://example.test/one" in text
    assert {media_ref.expected_mime_type for media_ref in render_source.media_refs} == {
        "image/svg+xml",
        "image/png",
    }
    assert _embedded_visual_xobject_count(reader) >= 1


@pytest.mark.asyncio
async def test_real_typst_chronology_keeps_month_only_events_beside_derived_figure(
    tmp_path: Path,
    typst_binary: str,
    font_bundle_root: Path,
) -> None:
    exact_text = "Exact-dated chronology sentinel."
    month_text = "Month-only chronology sentinel."
    render_data = {
        "schema_version": "typst-publication-model-test",
        "language": "fr",
        "title": "Chronology completeness fixture",
        "document_label": "Test",
        "document_header": "Publication",
        "content_sections": [
            {
                "type": "references",
                "show_heading": True,
                "entries": [
                    {
                        "number": 4,
                        "display_date": "1er mai 2026",
                        "text": "Reference sentinel.",
                        "source_urls": ["https://example.invalid/source"],
                        "target_id": "source-4",
                    }
                ],
                "timeline": [],
                "blocks": [],
                "sources": [],
            },
            {
                "type": "chronology",
                "heading": "Chronologie",
                "timeline": [
                    {
                        "display_date": "18 novembre 2025",
                        "text": exact_text,
                        "source_urls": ["https://example.invalid/source"],
                    },
                    {
                        "display_date": "début mai 2026",
                        "text": month_text,
                        "source_urls": ["https://example.invalid/source"],
                    },
                ],
                "derived_timeline_figure": {
                    "figure_id": "figure-timeline",
                    "figure_number": 1,
                    "title": "Événements datés",
                    "caption": "Dates reprises des événements cités dans les sources.",
                    "publication_sha256": "a" * 64,
                    "events": [
                        {
                            "date": "2025-11-18",
                            "text": exact_text,
                            "source_refs": [{"number": 4, "target_id": "source-4"}],
                        }
                    ],
                },
            },
            {
                "type": "synthesis",
                "blocks": [
                    {
                        "type": "paragraph",
                        "text": "Body sentinel.",
                        "anchor_target": None,
                        "semantic_spans": [],
                    }
                ],
            },
        ],
        "article_format": {
            "ioc_categories": {"ips": [], "urls": [], "domains": [], "files": []},
            "timeline_key_events": [
                {
                    "display_date_fr": "18 novembre 2025",
                    "text": exact_text,
                    "source_urls": ["https://example.invalid/source"],
                },
                {
                    "display_date_fr": "début mai 2026",
                    "text": month_text,
                    "source_urls": ["https://example.invalid/source"],
                },
                {
                    "display_date_fr": "1er mai 2026",
                    "text": "Publication de la source.",
                    "source_urls": ["https://example.invalid/source"],
                },
            ],
        },
    }
    template_bundle = load_template_bundle(_CHP_TYPST_ROOT)
    workspace_root = tmp_path / "workspace"
    _build_workspace(
        workspace_root,
        bundle_files=template_bundle.files,
        render_data_bytes=json.dumps(render_data, ensure_ascii=False).encode("utf-8"),
        media_refs=(),
    )
    font_snapshot = load_font_bundle_snapshot(font_bundle_root, _FONT_BUNDLE_LOCK)
    font_root = tmp_path / "font-snapshot"
    font_root.mkdir()
    request = TypstCompileRequest(
        workspace_root=workspace_root,
        entrypoint_relative_path="RENDERER/publication.typ",
        font_paths=materialize_font_bundle(font_snapshot, font_root),
    )

    compiled = await TypstSubprocessCompiler(binary=str(typst_binary)).compile(request)
    text, _ = _normalized_pdf_text(PdfReader(BytesIO(compiled.content), strict=True))

    assert "Chronologie" in text
    assert "CHRONOLOGIE" not in text
    assert "Événements datés" not in text
    assert "18 novembre 2025" in text
    assert "début mai 2026" in text
    assert text.count(exact_text) == 1
    assert month_text in text


@pytest.mark.asyncio
async def test_real_typst_and_poppler_render_v6_opinion_without_changing_v5(
    tmp_path: Path,
    typst_binary: str,
    font_bundle_root: Path,
) -> None:
    snapshot, references, extraction, synthesis = _canonical_inputs()
    enrichment = _enrichment_with(extraction=extraction, synthesis=synthesis)
    base = build_publication_document_v5(
        snapshot=snapshot,
        references=references,
        extraction=extraction,
        synthesis=synthesis,
        editorial_enrichment=enrichment,
    )
    opinion, citation_context = _approved_opinion(base)
    template_bundle = load_template_bundle(_CHP_TYPST_ROOT)
    font_snapshot = load_font_bundle_snapshot(font_bundle_root, _FONT_BUNDLE_LOCK)

    async def compile_document(document: Any, name: str):
        root = tmp_path / name
        workspace_root = root / "workspace"
        root.mkdir(parents=True)
        render_source = _render(document, template_bundle)
        _build_workspace(
            workspace_root,
            bundle_files=template_bundle.files,
            render_data_bytes=render_source.render_data_bytes,
            media_refs=render_source.media_refs,
        )
        font_root = root / "font-snapshot"
        font_root.mkdir()
        output_path = workspace_root / "output.pdf"
        argv = [typst_binary, "compile", "--root", str(workspace_root)]
        for font_path in materialize_font_bundle(font_snapshot, font_root):
            argv.extend(("--font-path", str(font_path)))
        argv.extend(
            (
                "--ignore-system-fonts",
                "--creation-timestamp",
                "0",
                str(workspace_root / "RENDERER" / "publication.typ"),
                str(output_path),
            )
        )
        result = _run_typst_compile(tuple(argv))
        assert result.returncode == 0, result.stderr.decode("utf-8", errors="replace")
        return output_path.read_bytes()

    old_v5_blob = ProductionArtifactStore.canonical_json_bytes(serialize_publication_document(base))
    old_v5_pdf = await compile_document(base, "v5-before")
    augmented = augment_publication_with_opinion(base, opinion, citation_context)
    v6_pdf = await compile_document(augmented, "v6")
    repeated_v5_blob = ProductionArtifactStore.canonical_json_bytes(
        serialize_publication_document(base)
    )
    repeated_v5_pdf = await compile_document(base, "v5-after")

    assert old_v5_blob == repeated_v5_blob
    assert old_v5_pdf == repeated_v5_pdf
    reader = PdfReader(BytesIO(v6_pdf), strict=True)
    assert len(reader.pages) >= 1
    pdftotext = shutil.which("pdftotext")
    pdftoppm = shutil.which("pdftoppm")
    assert pdftotext is not None, "Poppler pdftotext is required for V6 PDF verification"
    assert pdftoppm is not None, "Poppler pdftoppm is required for V6 PDF verification"
    pdf_path = tmp_path / "publication-v6.pdf"
    pdf_path.write_bytes(v6_pdf)
    text_result = _run_blocking(
        (pdftotext, str(pdf_path), "-"),
        capture_output=True,
        check=True,
        timeout=10,
    )
    extracted = text_result.stdout.decode("utf-8", errors="replace")
    normalized_extracted = extracted.upper().replace("\u2019", "'")
    assert "Note de l'analyste" in extracted.replace("\u2019", "'")
    assert "NOTE DE L'ANALYSTE" in normalized_extracted
    assert "1.1 APPORTS DE L'ANALYSE" in normalized_extracted
    assert "APPORTS DE L'ANALYSE" in normalized_extracted
    assert "FAIT ÉTAYÉ" in normalized_extracted
    assert "LE CONSTAT SUPPLÉMENTAIRE EST CORROBORÉ" in normalized_extracted
    assert "RÉFÉRENCES" in normalized_extracted
    assert re.search(r"RÉFÉRENCES\s*:", normalized_extracted) is None
    assert re.search(r"\[[FE]\d+\]", normalized_extracted) is None
    assert "ANNEXE DE TRAÇABILITÉ" not in normalized_extracted
    assert "CONSTATS LOGIQUES CITÉS" not in normalized_extracted
    assert re.search(r"CONFIANCE\s*:\s*\d+\s*%", normalized_extracted) is None

    uris = []
    for page in reader.pages:
        for annotation_ref in page.get("/Annots", ()):
            action = annotation_ref.get_object().get("/A")
            if action is not None and action.get("/URI") is not None:
                uris.append(str(action["/URI"]))
    # Reader PDFs carry no internal citation targets (no autowork:// URI, no UUID).
    assert not any("autowork://" in uri for uri in uris)
    assert not any(str(opinion.blocks[0].finding_refs[0]) in uri for uri in uris)
    page_prefix = tmp_path / "publication-v6-page"
    _run_blocking(
        (
            pdftoppm,
            "-f",
            "1",
            "-l",
            "1",
            "-singlefile",
            "-png",
            str(pdf_path),
            str(page_prefix),
        ),
        capture_output=True,
        check=True,
        timeout=15,
    )
    assert page_prefix.with_suffix(".png").is_file()


@pytest.mark.asyncio
async def test_opinion_paragraph_spacing_matches_b421f486_pdf_baseline(
    tmp_path: Path,
    typst_binary: str,
    font_bundle_root: Path,
) -> None:
    snapshot, references, extraction, synthesis = _canonical_inputs()
    enrichment = _enrichment_with(extraction=extraction, synthesis=synthesis)
    base = build_publication_document_v5(
        snapshot=snapshot,
        references=references,
        extraction=extraction,
        synthesis=synthesis,
        editorial_enrichment=enrichment,
    )
    opinion, citation_context = _approved_opinion(base)
    augmented = augment_publication_with_opinion(base, opinion, citation_context)
    article_opinion = PublicationDocumentV7(
        base_publication=augmented,
        publication_kind=PublicationKind.ARTICLE,
        routing_decision_hash="c" * 64,
        routing_policy_version="test-routing-v1",
    )
    template_bundle = load_template_bundle(_CHP_TYPST_ROOT)
    rendered = _render(article_opinion, template_bundle)
    render_data = json.loads(rendered.render_data_bytes)
    assert render_data["kind"] == "article"
    assert render_data["opinion_document"] is True
    synthesis_section = next(
        item for item in render_data["content_sections"] if item["type"] == "synthesis"
    )
    synthesis_section["blocks"] = [
        {
            "type": "paragraph",
            "text": "First analyst paragraph checks the historical spacing.",
        },
        {
            "type": "paragraph",
            "text": "Second analyst paragraph checks the same paragraph gap.",
        },
    ]
    render_data_bytes = json.dumps(render_data, ensure_ascii=False).encode("utf-8")
    font_snapshot = load_font_bundle_snapshot(font_bundle_root, _FONT_BUNDLE_LOCK)

    baseline_root = Path("/tmp/m19-m7/base")
    baseline_helper = baseline_root / "RENDERER" / "publication_helpers.typ"
    baseline_helper.parent.mkdir(parents=True, exist_ok=True)
    baseline_result = _run_blocking(
        ("git", "show", "b421f486:chpTypst/RENDERER/publication_helpers.typ"),
        cwd=_REPOSITORY_ROOT,
        capture_output=True,
        check=True,
        timeout=10,
    )
    baseline_source = baseline_result.stdout
    baseline_helper.write_bytes(baseline_source)

    async def compile_fixture(name: str, helper_source: bytes | None = None) -> Path:
        root = tmp_path / name
        workspace_root = root / "workspace"
        root.mkdir(parents=True)
        _build_workspace(
            workspace_root,
            bundle_files=template_bundle.files,
            render_data_bytes=render_data_bytes,
            media_refs=rendered.media_refs,
        )
        if helper_source is not None:
            (workspace_root / "RENDERER" / "publication_helpers.typ").write_bytes(helper_source)
            # The historical template still links technical-annex rows through item.href,
            # which current projections intentionally no longer provide.
            render_data_path = workspace_root / "RENDERER" / "render-data.json"
            legacy_data = _legacy_href_compatible(json.loads(render_data_path.read_bytes()))
            render_data_path.write_text(json.dumps(legacy_data), encoding="utf-8")
        font_root = root / "font-snapshot"
        font_root.mkdir()
        pdf_path = root / "opinion-spacing.pdf"
        argv = [typst_binary, "compile", "--root", str(workspace_root)]
        for font_path in materialize_font_bundle(font_snapshot, font_root):
            argv.extend(("--font-path", str(font_path)))
        argv.extend(
            (
                "--ignore-system-fonts",
                "--creation-timestamp",
                "0",
                str(workspace_root / "RENDERER" / "publication.typ"),
                str(pdf_path),
            )
        )
        result = _run_typst_compile(tuple(argv))
        assert result.returncode == 0, result.stderr.decode("utf-8", errors="replace")
        return pdf_path

    baseline_pdf = await compile_fixture("b421-baseline", baseline_source)
    current_pdf = await compile_fixture("current-renderer")

    def paragraph_gap(pdf_path: Path) -> float:
        result = subprocess.run(
            ("pdftotext", "-bbox-layout", str(pdf_path), "-"),
            capture_output=True,
            check=True,
            text=True,
            timeout=10,
        )
        root = ET.fromstring(result.stdout)
        lines = []
        for line in root.findall(".//{http://www.w3.org/1999/xhtml}line"):
            text = " ".join(
                word.text or "" for word in line.findall("{http://www.w3.org/1999/xhtml}word")
            )
            if text:
                lines.append((text, float(line.attrib["yMin"]), float(line.attrib["yMax"])))
        first_index = next(
            index
            for index, (text, _top, _bottom) in enumerate(lines)
            if "First analyst paragraph" in text
        )
        second_index = next(
            index
            for index, (text, _top, _bottom) in enumerate(lines)
            if "Second analyst paragraph" in text
        )
        assert second_index == first_index + 1
        return lines[second_index][1] - lines[first_index][2]

    baseline_gap = paragraph_gap(baseline_pdf)
    current_gap = paragraph_gap(current_pdf)
    # M21-FORMAT: paragraphs are deliberately more spaced than the historical baseline.
    assert current_gap > baseline_gap + 2.0


@pytest.mark.asyncio
async def test_real_typst_renders_safe_opinion_pipe_tables_and_typed_materials(
    tmp_path: Path,
    typst_binary: str,
    font_bundle_root: Path,
) -> None:
    publication, case_metadata, *_case = _frontmatter_v6_case()
    source_ids_by_url = {
        source.canonical_url: source.source_document_id for source in publication.sources
    }
    synthesis = replace(
        case_metadata["synthesis"],
        uncertainties=(
            SynthesisUncertaintyV1(
                "Archive coverage remains uncertain.",
                (
                    source_ids_by_url["https://example.com/report"],
                    source_ids_by_url["https://a.example/report"],
                ),
            ),
            SynthesisUncertaintyV1(
                "Archive coverage needs a second review.",
                (source_ids_by_url["https://a.example/report"],),
            ),
        ),
    )
    domain_group = next(
        group
        for group in publication.original_indicators
        if group.artifact_type is ArtifactType.DOMAIN
    )
    source_document_id = domain_group.indicators[0].source_document_ids[0]
    additional_iocs = tuple(
        PublicationIndicatorV1(
            value=f"fixture-ioc-{index:02d}.example",
            normalized_value=f"fixture-ioc-{index:02d}.example",
            artifact_type=ArtifactType.DOMAIN,
            source_document_ids=(source_document_id,),
        )
        for index in range(25)
    )
    publication = replace(
        publication,
        original_indicators=tuple(
            replace(group, indicators=(*group.indicators, *additional_iocs))
            if group.artifact_type is ArtifactType.DOMAIN
            else group
            for group in publication.original_indicators
        ),
    )
    opinion, _citation_context = _approved_opinion(publication)
    source_opinion_block = opinion.blocks[0]
    table_lines = [
        "| Archive member | SHA-256 | Kind | Context | Path |",
        "| :--- | ---: | :---: | --- | ---: |",
    ]
    row_hashes: list[str] = []
    for index in range(80):
        row_hash = f"{index + 1:064x}"
        row_hashes.append(row_hash)
        if index == 0:
            table_lines.append(
                f'| `sample-{index:03d}.bin` | {row_hash} | #raw("PIPE_TABLE_INJECTION_SENTINEL") '
                "| literal ] bracket | `dir/sample.bin` |"
            )
        else:
            table_lines.append(
                f"| `sample-{index:03d}.bin` | {row_hash} | data | collected | "
                f"`dir/sample-{index:03d}.bin` |"
            )
    valid_table_text = (
        "Inventory fixture intro.\n" + "\n".join(table_lines) + "\nInventory fixture end."
    )
    malformed_table_text = "| Malformed | Table |\n| --- |\n| literal fallback | row |"
    material_sha256 = "e" * 64
    material = ImplantMaterialEditorialV1(
        type=ImplantMaterialType.AES_KEY,
        value="00112233445566778899aabbccddeeff",
        role="Synthetic fixture decryption key",
        sample_location="config/key.bin:0x20-0x2f",
        sample_sha256=material_sha256,
        evidence_observation_id=UUID(int=903),
    )
    blocks = opinion_blocks_with_implant_materials(
        (
            OpinionBlock(
                OpinionBlockType.KEY_FINDINGS,
                valid_table_text,
                finding_refs=source_opinion_block.finding_refs,
                evidence_refs=source_opinion_block.evidence_refs,
                qualification=source_opinion_block.qualification,
                certainty=source_opinion_block.certainty,
            ),
            OpinionBlock(OpinionBlockType.ADDITIONAL_SAMPLES, malformed_table_text),
        ),
        (material,),
    )
    opinion = replace(
        opinion,
        blocks=blocks,
        status=AnalystOpinionStatus.DRAFT,
        reviewer_id=None,
        content_sha256="",
    )
    preview = TypstDraftPreviewDocument(
        base_publication=publication,
        analyst_opinion=opinion,
        synthesis=synthesis,
    )

    template_bundle = load_template_bundle(_CHP_TYPST_ROOT)
    render_source = _render(preview, template_bundle)
    render_data = json.loads(render_source.render_data_bytes)
    assert render_data["brand_logo_available"] is True
    opinion_section = next(
        item for item in render_data["content_sections"] if item["type"] == "analyst_opinion"
    )
    assert opinion_section["blocks"][0]["pipe_table"]["wide"] is True
    assert opinion_section["blocks"][0]["pipe_table"]["prefix"] == "Inventory fixture intro.\n"
    assert opinion_section["blocks"][0]["pipe_table"]["suffix"] == "Inventory fixture end."
    assert opinion_section["blocks"][1]["pipe_table"] is None
    typed_materials = next(
        item for item in render_data["content_sections"] if item["type"] == "technical_materials"
    )
    assert typed_materials["items"][0]["type"] == "aes_key"
    # This short BRIEF omits sample provenance under R5/R6.
    assert "sample_sha256" not in typed_materials["items"][0]
    limitations = next(
        item for item in render_data["content_sections"] if item["type"] == "limitations"
    )
    assert limitations["source_list"] == [
        {"number": 1, "url": "https://a.example/report"},
        {"number": 2, "url": "https://example.com/report"},
    ]
    assert {
        item["text"]: [reference["number"] for reference in item["source_refs"]]
        for item in limitations["items"]
    } == {
        "Archive coverage remains uncertain.": [1, 2],
        "Archive coverage needs a second review.": [1],
    }

    workspace_root = tmp_path / "pipe-table-workspace"
    _build_workspace(
        workspace_root,
        bundle_files=template_bundle.files,
        render_data_bytes=render_source.render_data_bytes,
        media_refs=render_source.media_refs,
    )
    font_snapshot = load_font_bundle_snapshot(font_bundle_root, _FONT_BUNDLE_LOCK)
    font_root = tmp_path / "pipe-table-font-snapshot"
    font_root.mkdir()
    pdf_path = tmp_path / "opinion-pipe-tables.pdf"
    argv = [typst_binary, "compile", "--root", str(workspace_root)]
    for font_path in materialize_font_bundle(font_snapshot, font_root):
        argv.extend(("--font-path", str(font_path)))
    argv.extend(
        (
            "--ignore-system-fonts",
            "--creation-timestamp",
            "0",
            str(workspace_root / "RENDERER" / "publication.typ"),
            str(pdf_path),
        )
    )
    compile_result = _run_typst_compile(tuple(argv))
    assert compile_result.returncode == 0, compile_result.stderr.decode("utf-8", errors="replace")
    reader = PdfReader(pdf_path, strict=True)
    page_texts = [page.extract_text() or "" for page in reader.pages]
    pdftotext = shutil.which("pdftotext")
    assert pdftotext is not None, "Poppler pdftotext is required for pipe-table verification"
    extracted_result = _run_blocking(
        (pdftotext, str(pdf_path), "-"),
        capture_output=True,
        check=True,
        timeout=15,
    )
    extracted = extracted_result.stdout.decode("utf-8", errors="replace")

    limitation_page_text = next(
        page_text for page_text in page_texts if "Limites des preuves" in page_text
    )
    limitation_page_text = limitation_page_text.replace("\u2019", "'")
    limitation_start = limitation_page_text.index("Limites des preuves")
    opinion_start = limitation_page_text.index("Note de l'analyste", limitation_start)
    limitation_section_text = limitation_page_text[limitation_start:opinion_start]
    assert limitation_section_text.count("https://a.example/report") == 1
    assert limitation_section_text.count("https://example.com/report") == 1
    assert "Sources" in limitation_section_text
    assert "Archive coverage remains uncertain." in limitation_section_text
    assert "Archive coverage needs a second review." in limitation_section_text
    linked_uris = {
        str(action.get_object().get("/URI"))
        for page in reader.pages
        for annotation in page.get("/Annots", ())
        if (action := annotation.get_object().get("/A")) is not None
        and action.get_object().get("/URI") is not None
    }
    assert {
        "https://a.example/report",
        "https://example.com/report",
    } <= linked_uris

    table_page_indices = [
        index
        for index, page_text in enumerate(page_texts)
        if all(marker in page_text for marker in ("SHA-256", "Kind", "Context", "Path"))
    ]
    assert len(table_page_indices) >= 2
    assert all(
        float(reader.pages[index].mediabox.width) > float(reader.pages[index].mediabox.height)
        for index in table_page_indices
    )
    assert row_hashes[-1] in extracted
    assert "Inventory fixture intro." in extracted
    assert "Inventory fixture end." in extracted
    assert '#raw("PIPE_TABLE_INJECTION_SENTINEL")' in re.sub(r"\s+", "", extracted)
    assert "literal ] bracket" in extracted
    assert "Malformed" in extracted and "literal fallback" in extracted
    assert "00112233445566778899aabbccddeeff" in extracted
    assert material_sha256 not in extracted
    assert "Clé AES" in extracted
    assert "Synthetic fixture decryption key" in extracted
    assert "config/key.bin:0x20-0x2f" in extracted
    assert "Observation de preuve" not in extracted
    assert re.search(r"\[[FE]\d+\]", extracted) is None
    assert re.search(r"Références\s*:", extracted, flags=re.IGNORECASE) is None
    assert "ANNEXE DE TRAÇABILITÉ" not in extracted
    assert sum(f"fixture-ioc-{index:02d}.example" in extracted for index in range(25)) == 25
    typed_material_page = next(
        index
        for index, page_text in enumerate(page_texts)
        if "Synthetic fixture decryption key" in page_text
    )
    assert float(reader.pages[typed_material_page].mediabox.height) > float(
        reader.pages[typed_material_page].mediabox.width
    )


def test_real_typst_c8_preview_has_anchored_notes_sourced_ioc_lists_and_navigable_refs(
    tmp_path: Path,
    typst_binary: str,
    font_bundle_root: Path,
) -> None:
    publication, *_case = _frontmatter_v6_case()
    main_indicator = next(
        item
        for group in publication.document.indicators
        for item in group.indicators
        if item.value == "core.example"
    )
    original_indicator = next(
        item
        for group in publication.original_indicators
        for item in group.indicators
        if item.value == "original.example"
    )
    main_detail = next(
        item
        for item in publication.ioc_details
        if item.normalized_value == main_indicator.normalized_value
    )
    original_detail = next(
        item
        for item in publication.ioc_details
        if item.normalized_value == original_indicator.normalized_value
    )
    candidate_detail = next(
        item for item in publication.ioc_details if item.value == "contextual.example"
    )
    verified_original_detail = replace(
        original_detail,
        disposition=PublicationIOCDisposition.RETAINED,
        disposition_reason="subject_relation_demonstrated",
    )

    original_group = PublicationIndicatorGroupV1(
        original_indicator.artifact_type,
        (original_indicator,),
    )
    kept_details = (main_detail, verified_original_detail, candidate_detail)
    additional_source_ids = (
        {item.source_document_id for item in publication.references}
        | {
            evidence.source_document_id
            for item in publication.references
            for evidence in item.evidence_refs
        }
        | {
            source_id
            for group in (original_group,)
            for indicator in group.indicators
            for source_id in indicator.source_document_ids
        }
        | {source_id for detail in kept_details for source_id in detail.source_document_ids}
    )
    body_section = PublicationSectionV1(
        kind=PublicationSectionKind.TECHNICAL,
        heading="Technique et portée",
        paragraphs=(
            PublicationParagraphV1(
                text="La seconde source ne confirme pas l'attribution avancée.",
                evidence_refs=publication.document.lead[0].evidence_refs,
            ),
        ),
    )
    chronology_event = PublicationTimelineEntryV1(
        event_date=None,
        date_text="12 juin 2026",
        text="La source situe le premier jalon de l'activité au 12 juin 2026.",
        evidence_refs=publication.document.lead[0].evidence_refs,
    )
    source = next(
        item
        for item in publication.document.sources
        if item.source_document_id in {ref.source_document_id for ref in publication.references}
    )
    document_source_ids = set(additional_source_ids)
    document_source_ids.update(
        ref.source_document_id
        for paragraph in publication.document.lead
        for ref in paragraph.evidence_refs
    )
    document_source_ids.update(
        ref.source_document_id
        for section in (*publication.document.sections, body_section)
        for paragraph in section.paragraphs
        for ref in paragraph.evidence_refs
    )
    document_source_ids.update(
        ref.source_document_id
        for item in publication.document.timeline[:1]
        for ref in item.evidence_refs
    )
    document_source_ids.update(
        source_id
        for group in publication.document.indicators
        for indicator in group.indicators
        for source_id in indicator.source_document_ids
    )
    document_source_ids.update(
        source_id
        for item in publication.document.uncertainties
        for source_id in item.source_document_ids
    )
    documentary_figure = replace(
        _figure_at(
            "c8-documentary-figure",
            "Diagramme documenté, non observé dans l'environnement analysé.",
            EnrichmentPlacementKind.END,
        ),
        source_document_id=source.source_document_id,
        source_url=source.canonical_url,
    )
    document = replace(
        publication.document,
        indicators=(PublicationIndicatorGroupV1(main_indicator.artifact_type, (main_indicator,)),),
        timeline=(chronology_event,),
        sections=(*publication.document.sections, body_section),
        figures=(documentary_figure,),
        sources=tuple(
            item
            for item in publication.document.sources
            if item.source_document_id in document_source_ids
        ),
        additional_source_ids=frozenset(additional_source_ids),
    )
    publication = replace(
        publication,
        document=document,
        semantic_text=SemanticTextV1(
            schema_version=publication.semantic_text.schema_version,
            policy_version=publication.semantic_text.policy_version,
            paragraphs=tuple(
                SemanticParagraphV1(
                    anchor=anchor,
                    spans=(SemanticTextSpanV1(SemanticRole.TEXT, text),),
                )
                for anchor, text in publication_document_text_anchors(
                    document,
                    references=publication.references,
                ).items()
            ),
        ),
        original_indicators=(original_group,),
        ioc_details=kept_details,
    )
    assert len(publication.document.timeline) == 1
    assert len(publication.timeline) == 1

    opinion, citation_context = _approved_opinion(publication)
    anchors = publication_document_text_anchors(
        publication.document,
        references=publication.references,
    )
    lead_anchor = next(anchor for anchor in anchors if anchor.startswith("lead:"))
    section_anchor = next(
        anchor
        for anchor in anchors
        if anchor.startswith(("lead:", "section:")) and anchor != lead_anchor
    )
    observations = (
        AnalystObservationV1(
            id=UUID(int=9301),
            anchor=lead_anchor,
            text="La référence consigne le premier jalon de l'activité.",
            state=AnalystObservationState.INFERRED,
            relation=AnalystObservationRelation.CONFIRMS,
            finding_refs=(citation_context.findings[0].id,),
            evidence_refs=(citation_context.observations[0].id,),
        ),
        AnalystObservationV1(
            id=UUID(int=9302),
            anchor=section_anchor,
            text="La seconde source ne confirme pas l'attribution avancée.",
            state=AnalystObservationState.OBSERVED,
            relation=AnalystObservationRelation.REFUTES,
            finding_refs=(citation_context.findings[0].id,),
            evidence_refs=(citation_context.observations[0].id,),
        ),
    )
    preview_opinion = replace(
        opinion,
        status=AnalystOpinionStatus.DRAFT,
        reviewer_id=None,
        blocks=opinion_blocks_with_observations(opinion.blocks, observations),
        content_sha256="",
    )
    rendered_findings = (
        replace(
            citation_context.findings[0],
            kind=FindingKind.DETECTION,
            assessment=FindingAssessment.SUPPORTED,
            statement="Candidate real_partial avec model_blob_id et rule.test.",
        ),
        *citation_context.findings[1:],
    )
    evidence_observation = citation_context.observations[0]
    infrastructure_graph = InvestigationGraph(
        investigation_id=preview_opinion.investigation_id,
        publication_sha256=publication_document_v5_sha256(publication),
        nodes=(
            InvestigationGraphNode(
                node_id="sample",
                kind=InvestigationGraphNodeKind.FILE_SHA256,
                value="d" * 64,
                label="SHA-256 de l'échantillon",
            ),
            InvestigationGraphNode(
                node_id="domain",
                kind=InvestigationGraphNodeKind.DOMAIN,
                value="observed.example",
                label="observed.example",
            ),
        ),
        edges=(
            InvestigationGraphEdge(
                source_node_id="sample",
                target_node_id="domain",
                relation="observed_contact",
                direction=InvestigationGraphDirection.PIVOT_TO_TARGET,
                source_kind=InvestigationGraphSource.PASSIVE_DNS,
                evidence_basis=InvestigationGraphEvidenceBasis.OBSERVED,
                confidence=InvestigationGraphConfidence.HIGH,
                observed_at=evidence_observation.observed_at,
                evidence_refs=(
                    InvestigationGraphEvidenceRef(
                        observation_id=evidence_observation.id,
                        sha256=evidence_observation.sha256,
                        source_name="Fixture observation",
                        source_version=evidence_observation.source_version,
                        observed_at=evidence_observation.observed_at,
                    ),
                ),
            ),
        ),
    )
    preview = TypstDraftPreviewDocument(
        publication,
        preview_opinion,
        findings=rendered_findings,
        evidence_observations=citation_context.observations,
        infrastructure_graph=infrastructure_graph,
    )

    template_bundle = load_template_bundle(_CHP_TYPST_ROOT)
    render_source = _render(
        preview,
        template_bundle,
        document_label=(
            f"Aperçu de l'avis v{preview.analyst_opinion.version} — BROUILLON non approuvé"
        ),
    )
    render_data = json.loads(render_source.render_data_bytes)
    sections = render_data["content_sections"]
    section_by_type = {section["type"]: section for section in sections}
    synthesis = section_by_type["synthesis"]
    ioc_section = section_by_type["ioc"]
    annex = section_by_type["technical_annex"]
    notes = [block for block in synthesis["blocks"] if block["type"] == "analyst_observation"]
    source_figures = [block for block in synthesis["blocks"] if block["type"] == "figure"]
    graph_figure = section_by_type["analyst_opinion"]["infrastructure_graph_figure"]

    def values(groups: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [item for group in groups for item in group["items"]]

    source_iocs = values(ioc_section["source_indicators"])
    original_iocs = values(ioc_section["original_indicators"])
    candidate_iocs = values(ioc_section["candidate_indicators"])
    assert "D" * 64 not in graph_figure["d2_source"]
    assert "Fichier" in graph_figure["d2_source"]
    assert graph_figure["edges"][0]["source_value"] == "Fichier"
    structural_snapshot = {
        "schema_version": render_data["schema_version"],
        "section_types": [section["type"] for section in sections],
        "chronology_count": sum(section["type"] == "chronology" for section in sections),
        "chronology_events": len(section_by_type.get("chronology", {}).get("timeline", ())),
        "anchored_notes": [
            (
                bool(item.get("anchor_target")),
                len(item["finding_refs"]),
                len(item["evidence_refs"]),
            )
            for item in notes
        ],
        "ioc_values": {
            "source": [item["value"]["text"] for item in source_iocs],
            "original": [item["value"]["text"] for item in original_iocs],
            "candidate": [item["value"]["text"] for item in candidate_iocs],
        },
        "provenance_counts": [
            (len(item["source_refs"]), len(item["evidence"]))
            for item in (*source_iocs, *original_iocs, *candidate_iocs)
        ],
        "documentary_figure_reader_fields": sorted(
            set(source_figures[0]).intersection(
                {"source_note", "attribution", "evidence_classification"}
            )
        ),
        "observed_figure_basis": graph_figure["edges"][0]["evidence_basis_label"],
        "ioc_body_has_table": any(
            block["type"] == "table" for block in ioc_section.get("blocks", ())
        ),
        "annex_has_exhaustive_table": bool(annex["ioc_row_groups"]),
    }
    assert structural_snapshot == {
        "schema_version": "typst-publication-model-v40-m21-opinion-render",
        "section_types": [
            "references",
            "chronology",
            "synthesis",
            "analyst_opinion",
            "ioc",
            "technical_annex",
        ],
        "chronology_count": 1,
        "chronology_events": 1,
        "anchored_notes": [
            (True, 1, 1),
            (True, 1, 1),
        ],
        "ioc_values": {
            "source": ["core.example"],
            "original": ["original.example"],
            "candidate": ["contextual.example"],
        },
        "provenance_counts": [(1, 1), (1, 1), (1, 1)],
        "documentary_figure_reader_fields": [],
        "observed_figure_basis": "fait observé",
        "ioc_body_has_table": False,
        "annex_has_exhaustive_table": True,
    }
    assert all(
        not {"state_label", "relation_label", "anchor_text_sha256"}.intersection(item)
        for item in notes
    )
    body_anchor_targets = {
        block.get("anchor_target") for block in synthesis["blocks"] if block["type"] == "paragraph"
    }
    assert {item["anchor_target"] for item in notes} <= body_anchor_targets
    assert all("target_id" in entry for entry in section_by_type["references"]["entries"])

    workspace = tmp_path / "c8-preview-workspace"
    _build_workspace(
        workspace,
        bundle_files=template_bundle.files,
        render_data_bytes=render_source.render_data_bytes,
        media_refs=render_source.media_refs,
    )
    font_snapshot = load_font_bundle_snapshot(font_bundle_root, _FONT_BUNDLE_LOCK)
    font_root = tmp_path / "c8-font-snapshot"
    font_root.mkdir()
    pdf_path = workspace / "c8-preview-non-approuve.pdf"
    argv = [typst_binary, "compile", "--root", str(workspace)]
    for font_path in materialize_font_bundle(font_snapshot, font_root):
        argv.extend(("--font-path", str(font_path)))
    argv.extend(
        (
            "--ignore-system-fonts",
            "--creation-timestamp",
            "0",
            str(workspace / render_source.entrypoint_relative_path),
            str(pdf_path),
        )
    )
    compile_result = _run_typst_compile(tuple(argv))
    assert compile_result.returncode == 0, compile_result.stderr.decode("utf-8", errors="replace")
    reader = PdfReader(pdf_path, strict=True)
    extracted = _run_blocking(
        ("pdftotext", "-layout", str(pdf_path), "-"),
        capture_output=True,
        check=True,
        timeout=15,
    )
    pdf_text = extracted.stdout.decode("utf-8", errors="replace")
    normalized_text = pdf_text.upper().replace("\u2019", "'")
    assert "real_partial" not in pdf_text
    assert "model_blob_id" not in pdf_text
    assert "rule.test" not in pdf_text
    compact_pdf_text = re.sub(r"\s+", " ", pdf_text).casefold()
    assert "détection — étayé" not in compact_pdf_text
    assert not re.search(r"\[[fe][0-9]+\]", compact_pdf_text)
    assert render_data["document_label"] == (
        f"Aperçu de l'avis v{preview.analyst_opinion.version} — BROUILLON non approuvé"
    )
    assert render_data["title"] in pdf_text
    assert "BROUILLON NON APPROUVÉ" in normalized_text
    assert re.search(r"(?m)^\s*Chronologie\s*$", pdf_text) is not None
    assert "ANNEXES CSV DU DOSSIER DE LIVRAISON" not in normalized_text
    assert "LES INDICATEURS DE COMPROMISSION DE CET AVIS" not in normalized_text
    assert "IOC ORIGINAUX" in normalized_text
    assert "ORIGINAL.EXAMPLE" in normalized_text
    assert "CONTEXTUAL.EXAMPLE" not in normalized_text
    for removed_label in (
        "IOC DE L'ARTICLE",
        "PISTES NON CONFIRMÉES",
        "ANNEXE TECHNIQUE",
        "IDENTIFIANT C2 DE L'IMPLANT",
        "PROVENANCE DE PUBLICATION",
        "IDENTITÉ DE BASE",
        "STATUT INDICATEUR",
        "STATUT RELATION",
        "EMPREINTE DE FICHIER",
    ):
        assert removed_label not in normalized_text
    assert re.search(r"\bHASHES?\b", normalized_text) is None
    assert "CORE.EXAMPLE" in normalized_text
    assert "IOC" in normalized_text
    assert "DOCUMENTÉ, NON OBSERVÉ" in normalized_text
    assert "FAIT OBSERVÉ" not in normalized_text
    assert "D" * 64 not in normalized_text
    assert "OBSERVED_CONTACT" not in normalized_text
    assert "CONTACT OBSERVÉ" not in normalized_text
    assert normalized_text.count("NOTE DE L'ANALYSTE") == 1
    assert normalized_text.count("OBSERVATION DE L'ANALYSTE") == 1
    assert normalized_text.count("INFÉRENCE DE L'ANALYSTE") == 1
    assert "SHA-256 DU PASSAGE" not in normalized_text

    assert "RÉFÉRENCES" in normalized_text
    assert re.search(r"RÉFÉRENCES\s*:", normalized_text) is None
    assert re.search(r"\[[FE]\d+\]", normalized_text) is None
    assert "ANNEXE DE TRAÇABILITÉ" not in normalized_text
    assert "CONSTATS LOGIQUES CITÉS" not in normalized_text
    forbidden_narrative_markers = (
        r"\bFinding\s+[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b",
        r"\bÉvidence\s+[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b",
        r"(?:Source|Preuve)\s+SHA-256",
        r"Publication(?:\s+V5)?\s+SHA-256",
        r"Identité\s+de\s+figure",
        r"Jour\s+\d+",
        r"(?:ancre|passage)\s+SHA-256",
    )
    for marker in forbidden_narrative_markers:
        assert re.search(marker, normalized_text, re.IGNORECASE) is None, marker
    assert re.search(r"\b[0-9a-f]{64}\b", normalized_text, re.IGNORECASE) is None
    for reference in annex["opinion_refs"]:
        assert "note_number" in reference
        assert re.fullmatch(r"\[[FE]\d+\]", reference["label"])
        assert reference["display_label"]
        assert reference["reference_id"].upper() not in re.sub(r"\s+", "", normalized_text)
    assert (
        re.search(
            r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b",
            normalized_text,
            re.IGNORECASE,
        )
        is None
    )

    internal_link_count = 0
    internal_destination_pages: list[int] = []
    external_uris: list[str] = []
    for page in reader.pages:
        for annotation_ref in page.get("/Annots", ()):
            annotation = annotation_ref.get_object()
            action = annotation.get("/A")
            if action is not None and action.get("/S") == "/GoTo":
                internal_link_count += 1
                destination = action.get("/D")
            else:
                destination = annotation.get("/Dest")
            if destination is not None:
                internal_link_count += 1
                resolved_destination = (
                    destination.get_object() if hasattr(destination, "get_object") else destination
                )
                if isinstance(resolved_destination, list) and resolved_destination:
                    page_reference = resolved_destination[0]
                    target_page = (
                        page_reference.get_object()
                        if hasattr(page_reference, "get_object")
                        else page_reference
                    )
                    internal_destination_pages.append(reader.get_page_number(target_page))
            if action is not None and action.get("/URI") is not None:
                external_uris.append(str(action["/URI"]))
    assert internal_link_count > 0
    assert internal_destination_pages
    assert all(0 <= page_number < len(reader.pages) for page_number in internal_destination_pages)
    assert any("https://" in uri for uri in external_uris)
    assert not any("autowork://" in uri for uri in external_uris)


@pytest.mark.asyncio
async def test_real_typst_scales_raster_figures_to_the_available_frame(
    tmp_path: Path,
    typst_binary: str,
    font_bundle_root: Path,
) -> None:
    pdfimages = shutil.which("pdfimages")
    if pdfimages is None:
        pytest.skip("Poppler pdfimages is required for rendered-image width assertions")

    page_width_pt = 21 * 72 / 2.54
    margin_pt = 1.5 * 72 / 2.54
    text_width_pt = page_width_pt - 2 * margin_pt
    source_png = _png_fixture(1744, 924, dpi=623)
    high_resolution_png = _png_fixture(2400, 1200, dpi=300)
    tiny_png = _png_fixture(64, 64, dpi=72)
    entrypoint = """
#import "publication_helpers.typ": render-publication-image
#set page(width: 21cm, height: 29.7cm, margin: 1.5cm)
#set text(font: "Hanken Grotesk", size: 10pt)
#render-publication-image(
  "media/source-figure.png",
  [Archived source figure],
  max-height-fraction: 0.82,
)
#pagebreak()
#render-publication-image(
  "media/high-resolution.png",
  [High-resolution figure],
  max-height-fraction: 0.82,
)
#pagebreak()
#render-publication-image("media/tiny.png", [Tiny figure], max-height-fraction: 0.82)
"""
    helper_shim = """
#let code-font-families = ("Cascadia Mono", "Cascadia Code", "Cascadia Mono PL", "Cascadia Code PL")
#let section-title(body) = body
#let timeline(events) = events
#let styled-table(item) = item
#let ioc-list(title: none, ips: (), domains: (), urls: (), emails: (), hashes: (), note: none) = []
#let semantic-text(role, body) = body
#let semantic-or-plain(text, semantic-spans) = text
#let semantic-technical-literal(body) = body
#let semantic-technical-code-block(lines) = lines.map(line => line.text).join(linebreak())
#let tag(content) = content
#let publication-url-footnote(url) = []
#let noteAnalyste(content) = block(
  fill: rgb("#F1F1EF"),
  radius: 4pt,
  width: 100%,
  inset: 8pt,
  breakable: true,
)[#content]
"""
    production_bundle = load_template_bundle(_CHP_TYPST_ROOT)
    template_bundle = TypstTemplateBundle(
        template_version="raster-figure-sizing-harness-v1",
        sha256="b" * 64,
        files=tuple(
            TemplateFile(
                file.relative_path,
                entrypoint.encode()
                if file.relative_path == "RENDERER/publication.typ"
                else helper_shim.encode()
                if file.relative_path == "UTILS/helpers.typ"
                else file.content,
            )
            for file in production_bundle.files
        ),
    )
    workspace_root = tmp_path / "workspace"
    for template_file in template_bundle.files:
        destination = workspace_root / template_file.relative_path
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(template_file.content)
    media_root = workspace_root / "RENDERER" / "media"
    media_root.mkdir(parents=True, exist_ok=True)
    (media_root / "source-figure.png").write_bytes(source_png)
    (media_root / "high-resolution.png").write_bytes(high_resolution_png)
    (media_root / "tiny.png").write_bytes(tiny_png)

    font_snapshot = load_font_bundle_snapshot(font_bundle_root, _FONT_BUNDLE_LOCK)
    font_paths = materialize_font_bundle(font_snapshot, tmp_path / "fonts")
    compiled = await TypstSubprocessCompiler(binary=str(typst_binary)).compile(
        TypstCompileRequest(
            workspace_root=workspace_root,
            entrypoint_relative_path="RENDERER/publication.typ",
            font_paths=font_paths,
        )
    )
    pdf_path = tmp_path / "raster-figure-sizing.pdf"
    pdf_path.write_bytes(compiled.content)
    with anyio.fail_after(10):
        image_result = await anyio.run_process(
            (pdfimages, "-list", str(pdf_path)),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
        )
    image_listing = image_result.stdout.decode("utf-8", errors="replace")
    image_rows = [
        line.split()
        for line in image_listing.splitlines()
        if re.match(r"^\s*\d+\s+\d+\s+image\s+\d+", line)
    ]
    assert len(image_rows) == 3, image_listing
    rendered_widths_pt = {int(row[0]): int(row[3]) * 72 / float(row[12]) for row in image_rows}

    assert rendered_widths_pt[1] >= 0.85 * text_width_pt
    assert float(image_rows[0][12]) >= 110
    assert rendered_widths_pt[2] <= text_width_pt + 1
    assert rendered_widths_pt[3] <= 64 + 1
    assert float(image_rows[2][12]) >= 72
    pages = PdfReader(BytesIO(compiled.content)).pages
    text = "\n".join(page.extract_text() or "" for page in pages)
    assert "Archived source figure" in text
    assert "High-resolution figure" in text
    assert "Tiny figure" in text


@pytest.mark.asyncio
async def test_real_typst_render_shows_diagram_and_archived_figure_captions(
    tmp_path: Path,
    typst_binary: str,
    d2_binary: str,
    font_bundle_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base_diagram = _diagram_at(
        "bitcoin-resolution",
        "Flux de résolution C2 via Bitcoin",
        EnrichmentPlacementKind.AFTER_LEAD,
        asset_id=UUID(int=8181),
    )
    evidence_refs = base_diagram.nodes[0].evidence_refs
    nodes = (
        DiagramNodeV1(
            "operator",
            "Opérateur",
            evidence_refs,
            DiagramNodeRole.ACTOR,
        ),
        DiagramNodeV1(
            "transaction",
            "Transaction Bitcoin C2",
            evidence_refs,
            DiagramNodeRole.DATA_ARTIFACT,
        ),
        DiagramNodeV1(
            "malware",
            "Malware",
            evidence_refs,
            DiagramNodeRole.MALWARE_TOOL,
        ),
        DiagramNodeV1(
            "offchain",
            "Cycle hors chaîne",
            evidence_refs,
            DiagramNodeRole.TECHNIQUE_STEP,
        ),
    )
    edges = (
        DiagramEdgeV1(
            "operator",
            "transaction",
            "inscrit C2",
            evidence_refs,
            DiagramRelationType.FACTUAL,
        ),
        DiagramEdgeV1(
            "transaction",
            "malware",
            "fournit au malware",
            evidence_refs,
            DiagramRelationType.FACTUAL,
        ),
        DiagramEdgeV1(
            "malware",
            "offchain",
            "reprend hors chaîne",
            evidence_refs,
            DiagramRelationType.FACTUAL,
        ),
    )
    diagram = replace(
        base_diagram,
        kind=EnrichmentDiagramKind.NETWORK_FLOW,
        title="Résolution du C2 iranien via Bitcoin",
        caption=None,
        direction=EnrichmentDiagramDirection.LEFT_TO_RIGHT,
        nodes=nodes,
        edges=edges,
        groups=(),
    )
    enrichment_path = os.environ.get("AUTOWORK_ENRICH_JSON")
    if enrichment_path is None:
        semantic_diagram = DiagramSpecV1(
            key=diagram.key,
            kind=diagram.kind,
            title=diagram.title,
            caption=diagram.caption,
            direction=diagram.direction,
            profile=DiagramProfile.FLOW,
            nodes=diagram.nodes,
            edges=diagram.edges,
            groups=diagram.groups,
            placement=diagram.placement,
        )
    else:
        enrichment = _load_review_enrichment(enrichment_path)
        source_diagram = next(
            item for item in enrichment.diagrams if item.key == "iran_bitcoin_bdd_resolution_flow"
        )
        role_by_id = {
            "iran_nexus_operator": DiagramNodeRole.ACTOR,
            "bitcoin_c2_transaction": DiagramNodeRole.DATA_ARTIFACT,
            "malware_retrieval": DiagramNodeRole.MALWARE_TOOL,
            "offchain_lifecycle": DiagramNodeRole.TECHNIQUE_STEP,
        }
        label_by_id = {
            "iran_nexus_operator": "Opérateur",
            "bitcoin_c2_transaction": "Transaction Bitcoin C2",
            "malware_retrieval": "Malware",
            "offchain_lifecycle": "Cycle hors chaîne",
        }
        edge_labels = ("inscrit C2", "fournit au malware", "reprend hors chaîne")
        diagram = replace(diagram, title="Résolution du C2 iranien via Bitcoin")
        semantic_diagram = replace(
            source_diagram,
            kind=EnrichmentDiagramKind.NETWORK_FLOW,
            title=diagram.title,
            direction=EnrichmentDiagramDirection.LEFT_TO_RIGHT,
            nodes=tuple(
                replace(node, label=label_by_id[node.node_id], role=role_by_id[node.node_id])
                for node in source_diagram.nodes
            ),
            edges=tuple(
                replace(edge, label=edge_labels[index])
                for index, edge in enumerate(source_diagram.edges)
            ),
        )
    compiled_diagram = await D2DiagramCompiler(binary=d2_binary).compile(semantic_diagram)

    relationship_title = "Relations entre document, fichiers et infrastructure"
    relationship_caption = "Documents, fichiers déposés et infrastructure de résolution documentés."
    relationship_diagram = replace(
        _diagram_at(
            "relationship-pivots",
            relationship_title,
            EnrichmentPlacementKind.AFTER_LEAD,
            asset_id=UUID(int=8183),
        ),
        caption=relationship_caption,
    )
    relationship_nodes = (
        DiagramNodeV1("document", "Document Word", evidence_refs, DiagramNodeRole.DATA_ARTIFACT),
        DiagramNodeV1("dll", "sample.dll", evidence_refs, DiagramNodeRole.DATA_ARTIFACT),
        DiagramNodeV1(
            "url", "https://drop.example/a", evidence_refs, DiagramNodeRole.INFRASTRUCTURE
        ),
        DiagramNodeV1("domain", "drop.example", evidence_refs, DiagramNodeRole.INFRASTRUCTURE),
        DiagramNodeV1("ip", "203.0.113.8", evidence_refs, DiagramNodeRole.INFRASTRUCTURE),
    )
    relationship_edges = (
        DiagramEdgeV1("document", "dll", "dépose", evidence_refs),
        DiagramEdgeV1("document", "url", "référence", evidence_refs),
        DiagramEdgeV1("domain", "ip", "résout vers", evidence_refs),
        DiagramEdgeV1(
            "dll",
            "url",
            "pivot possible",
            evidence_refs,
            DiagramRelationType.INFERENCE,
            DiagramRelationDirection.UNDIRECTED,
        ),
    )
    semantic_relationship = DiagramSpecV1(
        key="relationship-pivots",
        kind=EnrichmentDiagramKind.COMPONENT_RELATIONSHIP,
        profile=DiagramProfile.RELATIONSHIP,
        title=relationship_title,
        caption=relationship_diagram.caption,
        direction=EnrichmentDiagramDirection.TOP_TO_BOTTOM,
        nodes=relationship_nodes,
        edges=relationship_edges,
        groups=(DiagramGroupV1("operator-infra", "Infrastructure opérateur", ("domain", "ip")),),
        placement=relationship_diagram.placement,
    )
    compiled_relationship = await D2DiagramCompiler(binary=d2_binary).compile(semantic_relationship)

    png_bytes = _small_png_fixture()
    figure = replace(
        _figure_at(
            "archived-source-visual",
            "Capture d'une preuve technique",
            EnrichmentPlacementKind.AFTER_LEAD,
            asset_id=UUID(int=8282),
        ),
        sha256=hashlib.sha256(png_bytes).hexdigest(),
        byte_size=len(png_bytes),
    )
    document = _full_document(diagrams=(diagram, relationship_diagram), figures=(figure,))
    production_bundle = load_template_bundle(_CHP_TYPST_ROOT)
    # Keep this render focused on the production diagram/figure helpers. The shared
    # general-purpose helper currently has an unrelated Typst syntax error in its
    # timeline URL branch, so this local bundle supplies only those imported stubs.
    test_entrypoint = """
#import "publication_helpers.typ": render-diagram, render-figure
#let publication = json("render-data.json")
#set page(width: 21cm, height: 29.7cm, margin: 1.5cm)
#set text(font: "Hanken Grotesk", size: 10pt)
#heading(level: 1)[#publication.title]
#for section in publication.content_sections {
  if section.type == "synthesis" {
    for item in section.blocks {
      if item.type == "diagram" { render-diagram(item) }
      else if item.type == "figure" { render-figure(item) }
    }
  }
}
"""
    helper_shim = """
#let code-font-families = ("Cascadia Mono", "Cascadia Code", "Cascadia Mono PL", "Cascadia Code PL")
#let section-title(body) = body
#let timeline(events) = events
#let styled-table(item) = item
#let ioc-list(title: none, ips: (), domains: (), urls: (), emails: (), hashes: (), note: none) = []
#let semantic-text(role, body) = body
#let semantic-or-plain(text, semantic-spans) = text
#let semantic-technical-literal(body) = body
#let semantic-technical-code-block(lines) = lines.map(line => line.text).join(linebreak())
#let tag(content) = content
#let publication-url-footnote(url) = []
#let noteAnalyste(content) = block(
  fill: rgb("#F1F1EF"),
  radius: 4pt,
  width: 100%,
  inset: 8pt,
  breakable: true,
)[#content]
"""
    template_bundle = TypstTemplateBundle(
        template_version="review-diagram-figure-harness-v1",
        sha256="a" * 64,
        files=tuple(
            TemplateFile(
                file.relative_path,
                test_entrypoint.encode()
                if file.relative_path == "RENDERER/publication.typ"
                else helper_shim.encode()
                if file.relative_path == "UTILS/helpers.typ"
                else file.content,
            )
            for file in production_bundle.files
        ),
    )
    render_source = _render(document, template_bundle)
    compiled_by_asset_id = {
        UUID(int=8181): compiled_diagram,
        UUID(int=8183): compiled_relationship,
    }
    media = {
        media_ref.asset_id: (
            compiled_by_asset_id[media_ref.asset_id].media_bytes
            if media_ref.expected_mime_type == "image/svg+xml"
            else png_bytes
        )
        for media_ref in render_source.media_refs
    }
    font_bundle = load_font_bundle_snapshot(font_bundle_root, _FONT_BUNDLE_LOCK)
    # Keep process lookup stable for this Snap-backed local compiler.
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    compiler = TypstSubprocessCompiler(
        runner=_SynchronousTypstProcessRunner(),
        binary=typst_binary,
    )
    executor = TypstRenderExecutor(media_asset_store=object(), compiler=compiler)
    executed = await executor.execute(
        render_source=render_source,
        template_bundle=template_bundle,
        font_bundle=font_bundle,
        resolved_media=media,
    )
    pdf_bytes = executed.compiled_document.content
    reader = PdfReader(BytesIO(pdf_bytes), strict=True)
    page_text = [page.extract_text() or "" for page in reader.pages]
    normalized = " ".join(" ".join(text.split()) for text in page_text)
    assert "Figure 1 : Résolution du C2 iranien via Bitcoin" in normalized
    assert f"Figure 2 : {relationship_caption}" in normalized
    assert "Figure 3 : Capture d'une preuve technique" in normalized
    assert "Source : example.test" not in normalized
    assert "Provenance" not in normalized
    assert "HTML image" not in normalized

    review_directory = Path(os.environ.get("AUTOWORK_REVIEW_ARTIFACT_DIR", tmp_path / "review"))
    rasterizer = shutil.which("pdftoppm") if "AUTOWORK_REVIEW_ARTIFACT_DIR" in os.environ else None
    if "AUTOWORK_REVIEW_ARTIFACT_DIR" in os.environ:
        assert rasterizer is not None
    _write_diagram_figure_review_artifacts(
        directory=review_directory,
        pdf_bytes=pdf_bytes,
        page_text=page_text,
        rasterizer=rasterizer,
    )


@pytest.mark.asyncio
async def test_real_typst_keeps_references_when_timeline_is_empty(
    tmp_path: Path,
    typst_binary: str,
    font_bundle_root: Path,
    chp_parity_document: PublicationDocumentV4,
) -> None:
    document = replace(chp_parity_document, timeline=())
    template_bundle = load_template_bundle(_CHP_TYPST_ROOT)
    render_source = _render(document, template_bundle)
    workspace_root = tmp_path / "workspace"
    _build_workspace(
        workspace_root,
        bundle_files=template_bundle.files,
        render_data_bytes=render_source.render_data_bytes,
        media_refs=render_source.media_refs,
    )

    font_snapshot = load_font_bundle_snapshot(font_bundle_root, _FONT_BUNDLE_LOCK)
    font_root = tmp_path / "font-snapshot"
    font_root.mkdir()
    compiled = await TypstSubprocessCompiler(binary=str(typst_binary)).compile(
        TypstCompileRequest(
            workspace_root=workspace_root,
            entrypoint_relative_path="RENDERER/publication.typ",
            font_paths=materialize_font_bundle(font_snapshot, font_root),
        )
    )
    text, _ = _normalized_pdf_text(PdfReader(BytesIO(compiled.content), strict=True))

    assert "Synthèse" in text
    assert "Chronologie" not in text
    assert "Références" in text
    assert "2 janvier 2025 : Example Lab publie « Primary source »" in text
    assert "https://example.test/one" in text


async def test_real_typst_renders_annotated_literal_content_without_evaluating_it(
    tmp_path: Path,
    typst_binary: str,
    font_bundle_root: Path,
    chp_parity_document: PublicationDocumentV4,
) -> None:
    command = '`curl "$x" #import "evil" ] $math$`'
    literal_text = (
        r"NetSync_<username>, %APPDATA%\Microsoft\Network, "
        "# shepherd-persist; and ~/.node_packages"
    )
    lead_text = f"APT Étoile used the literal command {command}. It also used {literal_text}."
    base = replace(
        chp_parity_document,
        title="APT Étoile activity",
        lead=(
            replace(chp_parity_document.lead[0], text=lead_text),
            *chp_parity_document.lead[1:],
        ),
    )
    annotator = SemanticAnnotator(EnglishTermDetector(()))
    proposal = SemanticAnnotationProposalV1(
        paragraph_anchor="lead:0001",
        role=SemanticRole.COMMAND,
        text=command,
    )
    semantic_text = SemanticTextV1(
        schema_version=SEMANTIC_ANNOTATION_SCHEMA_VERSION,
        policy_version=SEMANTIC_ANNOTATION_POLICY_VERSION,
        paragraphs=tuple(
            annotator.annotate_paragraph(
                anchor=anchor,
                text=text,
                entities=((SemanticRole.ACTOR, "APT Étoile"),),
                proposals=(proposal,),
            )
            for anchor, text in publication_document_text_anchors(base).items()
        ),
    )
    document = PublicationDocumentV5(document=base, semantic_text=semantic_text)
    template_bundle = load_template_bundle(_CHP_TYPST_ROOT)
    render_source = _render(document, template_bundle)
    render_data = json.loads(render_source.render_data_bytes)
    synthesis_section = next(
        section for section in render_data["content_sections"] if section["type"] == "synthesis"
    )
    first_paragraph = next(
        block for block in synthesis_section["blocks"] if block["type"] == "paragraph"
    )
    assert any(span["style"] == "semantic-actor" for span in first_paragraph["semantic_spans"])
    assert any(span["style"] == "semantic-command" for span in first_paragraph["semantic_spans"])
    assert b"render-publication" in render_source.source_bytes
    shared_helpers = (_CHP_TYPST_ROOT / "UTILS" / "helpers.typ").read_text(encoding="utf-8")
    assert "#let semantic-command(body)" in shared_helpers
    renderer_helpers = (_CHP_TYPST_ROOT / "RENDERER" / "publication_helpers.typ").read_text(
        encoding="utf-8"
    )
    assert "semantic-or-plain(item.text" in renderer_helpers

    legacy_render_data = json.loads(render_source.render_data_bytes)
    for section in legacy_render_data["content_sections"]:
        if section["type"] in {"references", "chronology", "analyst_opinion"}:
            section.pop("blocks", None)
    legacy_render_data_bytes = json.dumps(
        legacy_render_data, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")

    workspace_root = tmp_path / "semantic-workspace"
    _build_workspace(
        workspace_root,
        bundle_files=template_bundle.files,
        render_data_bytes=legacy_render_data_bytes,
        media_refs=render_source.media_refs,
    )
    font_snapshot = load_font_bundle_snapshot(font_bundle_root, _FONT_BUNDLE_LOCK)
    font_root = tmp_path / "semantic-font-snapshot"
    font_root.mkdir()
    request = TypstCompileRequest(
        workspace_root=workspace_root,
        entrypoint_relative_path="RENDERER/publication.typ",
        font_paths=materialize_font_bundle(font_snapshot, font_root),
    )
    compiled = await TypstSubprocessCompiler(binary=str(typst_binary)).compile(request)
    text, compact_text = _normalized_pdf_text(PdfReader(BytesIO(compiled.content), strict=True))

    assert "APT Étoile" in text
    assert 'curl "$x"' in text
    for literal in (
        "NetSync_<username>",
        r"%APPDATA%\Microsoft\Network",
        "# shepherd-persist;",
        "~/.node_packages",
    ):
        assert literal in text
    for literal in ("#import", "evil", "]", "$math$", "`"):
        assert literal in text or literal.replace(" ", "") in compact_text


@pytest.mark.asyncio
async def test_real_typst_table_follows_anchor_paragraph_in_pdf(
    tmp_path: Path,
    typst_binary: str,
    font_bundle_root: Path,
) -> None:
    from cti_app.application.production_artifact_store import ProductionArtifactStore
    from cti_app.application.production_editorial_enrichment import (
        canonical_synthesis_hash,
    )
    from cti_app.domain.editorial_workspace import bootstrap_block_registry
    from cti_app.domain.production_editorial_enrichment import (
        EnrichmentPlacementKind,
        EnrichmentPlacementV1,
        TableRowV1,
    )
    from cti_app.domain.production_synthesis import (
        extraction_evidence_refs_v1,
        production_synthesis_to_json,
    )
    from cti_app.domain.publication_document import (
        PublicationDocumentV9,
        parse_publication_document,
    )
    from cti_app.infrastructure.typst_compiler import TypstSubprocessCompiler
    from tests.editorial_enrichment_support import build_empty_editorial_enrichment
    from tests.test_publication_assembly import (
        _assemble,
        _canonical_inputs,
        _enrichment_table,
        _run,
        _service,
        _workspace_record_for,
    )

    snapshot, references, extraction, synthesis = _canonical_inputs()
    run = _run(snapshot)
    synthesis_artifact_id = UUID(int=9771)
    anchor = next(
        item
        for item in bootstrap_block_registry(
            artifact_id=synthesis_artifact_id,
            canonical_sha256=canonical_synthesis_hash(synthesis),
            source_stage="synthesis",
            canonical_content=production_synthesis_to_json(synthesis),
        )
        if item.kind.value in {"paragraph", "lead_paragraph"}
    )
    placement = EnrichmentPlacementV1(
        EnrichmentPlacementKind.AFTER_PARAGRAPH,
        anchor_block_id=anchor.block_id,
    )
    first = _enrichment_table(extraction_evidence_refs_v1(extraction)[0], key="z_canonical_first")
    second = _enrichment_table(extraction_evidence_refs_v1(extraction)[0], key="a_canonical_second")
    long_table = _enrichment_table(
        extraction_evidence_refs_v1(extraction)[0], key="m_long_anchored_table"
    )
    assert first.purpose is not None
    assert second.purpose is not None
    assert long_table.purpose is not None
    tables = (
        replace(
            first,
            title="Z canonical first",
            caption="Z first placement caption",
            placement=placement,
            purpose=replace(first.purpose, question="Which first canonical tool is documented?"),
        ),
        replace(
            second,
            title="A canonical second",
            caption="A second placement caption",
            placement=placement,
            purpose=replace(second.purpose, question="Which second canonical tool is documented?"),
        ),
        replace(
            long_table,
            title="Long anchored table",
            caption="T-M5-22 long table caption",
            rows=tuple(
                TableRowV1(first.rows[0].cells, first.rows[0].evidence_refs) for _ in range(80)
            ),
            placement=placement,
            purpose=replace(
                long_table.purpose,
                question="Which documented actor and infrastructure values are cited?",
            ),
        ),
    )
    enrichment = replace(
        build_empty_editorial_enrichment(extraction=extraction, synthesis=synthesis),
        tables=tables,
    )
    workspace_record = _workspace_record_for(
        run=run,
        synthesis=synthesis,
        enrichment=enrichment,
        synthesis_artifact_id=synthesis_artifact_id,
    )
    service, catalog, _artifacts = _service()
    assembly = await _assemble(
        service,
        run=run,
        snapshot=snapshot,
        references=references,
        extraction=extraction,
        synthesis=synthesis,
        editorial_enrichment=enrichment,
        editorial_enrichment_artifact_id=workspace_record.enrichment_artifact_id,
        workspace_snapshot_record=workspace_record,
    )
    document = parse_publication_document(
        await ProductionArtifactStore(catalog).read_json(assembly.artifact.canonical_blob_id)
    )
    assert isinstance(document, PublicationDocumentV9)
    assert [item.element_key for item in document.resolved_placements] == [
        "z_canonical_first",
        "a_canonical_second",
        "m_long_anchored_table",
    ]

    template_bundle = load_template_bundle(_CHP_TYPST_ROOT)
    render_source = _render(document, template_bundle)
    workspace_root = tmp_path / "after-paragraph-v9-workspace"
    _build_workspace(
        workspace_root,
        bundle_files=template_bundle.files,
        render_data_bytes=render_source.render_data_bytes,
        media_refs=render_source.media_refs,
    )
    font_snapshot = load_font_bundle_snapshot(font_bundle_root, _FONT_BUNDLE_LOCK)
    font_root = tmp_path / "after-paragraph-v9-fonts"
    font_root.mkdir()
    compiled = await TypstSubprocessCompiler(binary=typst_binary).compile(
        TypstCompileRequest(
            workspace_root=workspace_root,
            entrypoint_relative_path="RENDERER/publication.typ",
            font_paths=materialize_font_bundle(font_snapshot, font_root),
        )
    )
    pdf_path = tmp_path / "after-paragraph-v9.pdf"
    pdf_path.write_bytes(compiled.content)
    reader = PdfReader(BytesIO(compiled.content), strict=True)
    text, _compact = _normalized_pdf_text(reader)
    normalized = text.casefold()
    lead_position = normalized.index("example finding.")
    first_position = normalized.index("z canonical first")
    second_position = normalized.index("a canonical second")
    long_position = normalized.index("long anchored table")
    caption_position = normalized.index("t-m5-22 long table caption")
    assert lead_position < first_position < second_position < long_position
    assert caption_position > long_position
    pages_with_rows = sum(
        "execution" in (page.extract_text() or "").casefold() for page in reader.pages
    )
    assert pages_with_rows >= 2
    demo_output = os.environ.get("AUTOWORK_TABLE_DEMO_OUTPUT")
    if demo_output:
        _write_pdf(Path(demo_output), compiled.content)


@pytest.mark.asyncio
async def test_real_typst_bar_chart_pdf_has_labels_values_and_anchor(
    tmp_path: Path,
    typst_binary: str,
    font_bundle_root: Path,
) -> None:
    from decimal import Decimal

    from cti_app.application.production_editorial_enrichment import (
        build_editorial_enrichment_evidence_pack,
        canonical_synthesis_hash,
    )
    from cti_app.application.production_synthesis import canonical_extraction_hash
    from cti_app.domain.editorial_workspace import bootstrap_block_registry
    from cti_app.domain.production import ProductionEvidenceBasis
    from cti_app.domain.production_editorial_enrichment import (
        ChartKind,
        ChartPointV1,
        ChartSpecV1,
        EditorialAnalyticPurposeV1,
        EnrichmentPlacementKind,
        EnrichmentPlacementV1,
    )
    from cti_app.domain.production_extraction import ExtractionFactV1
    from cti_app.domain.production_synthesis import production_synthesis_to_json
    from cti_app.domain.publication_document import (
        PublicationDocumentV10,
        parse_publication_document,
    )
    from cti_app.infrastructure.analytic_chart_renderer import AnalyticChartRenderer
    from cti_app.infrastructure.typst_compiler import TypstSubprocessCompiler
    from tests.editorial_enrichment_support import build_empty_editorial_enrichment
    from tests.test_publication_assembly import (
        _assemble,
        _canonical_inputs,
        _run,
        _service,
        _workspace_record_for,
    )

    snapshot, references, extraction, synthesis = _canonical_inputs()
    source = extraction.sources[0]
    quantitative_facts = (
        ExtractionFactV1(
            category="other_technical",
            value="Alpha: 12 endpoints",
            attack_id=None,
            context="Synthetic PDF fixture category Alpha.",
            evidence_quote="The synthetic report records Alpha with 12 endpoints.",
            evidence_basis=ProductionEvidenceBasis.SOURCE_VERIFIED,
            source_document_ids=(source.source_document_id,),
        ),
        ExtractionFactV1(
            category="other_technical",
            value="Beta: 18 endpoints",
            attack_id=None,
            context="Synthetic PDF fixture category Beta.",
            evidence_quote="The synthetic report records Beta with 18 endpoints.",
            evidence_basis=ProductionEvidenceBasis.SOURCE_VERIFIED,
            source_document_ids=(source.source_document_id,),
        ),
    )
    extraction = replace(
        extraction, sources=(replace(source, facts=(*source.facts, *quantitative_facts)),)
    )
    synthesis = replace(synthesis, extraction_hash=canonical_extraction_hash(extraction))
    evidence_pack = build_editorial_enrichment_evidence_pack(snapshot, extraction, synthesis, None)
    refs_by_value = {
        str(record["value"]): evidence_pack.resolve_handle(str(record["handle"]))
        for record in evidence_pack.narrative_evidence
        if record.get("value") in {"Alpha: 12 endpoints", "Beta: 18 endpoints"}
    }
    alpha_ref, beta_ref = refs_by_value["Alpha: 12 endpoints"], refs_by_value["Beta: 18 endpoints"]
    run = _run(snapshot)
    synthesis_artifact_id = UUID(int=9772)
    anchor = next(
        entry
        for entry in bootstrap_block_registry(
            artifact_id=synthesis_artifact_id,
            canonical_sha256=canonical_synthesis_hash(synthesis),
            source_stage="synthesis",
            canonical_content=production_synthesis_to_json(synthesis),
        )
        if entry.kind.value in {"paragraph", "lead_paragraph"}
    )
    placement = EnrichmentPlacementV1(
        EnrichmentPlacementKind.AFTER_PARAGRAPH,
        anchor_block_id=anchor.block_id,
    )
    chart = ChartSpecV1(
        key="synthetic_endpoint_counts",
        kind=ChartKind.BAR,
        title="Comptes synthétiques rapportés",
        caption="Deux valeurs exactes de la fixture, en endpoints.",
        placement=placement,
        purpose=EditorialAnalyticPurposeV1(
            question="Quels comptes d'endpoints sont rapportés pour Alpha et Beta ?",
            available_data="Deux nombres exacts sont cités pour ces catégories.",
            comprehension_gain="La comparaison rend visible l'écart entre les valeurs.",
            scope="Uniquement Alpha et Beta dans cette fixture.",
            evidence_refs=(alpha_ref, beta_ref),
            knowledge_limits="Aucune autre catégorie n'est extrapolée.",
            placement_reason="Après le paragraphe d'ancrage.",
        ),
        points=(
            ChartPointV1("Alpha", None, "endpoints", (alpha_ref,), value=Decimal("12")),
            ChartPointV1("Beta", None, "endpoints", (beta_ref,), value=Decimal("18")),
        ),
        category_axis_label="Catégorie",
        value_axis_label="Nombre rapporté",
        unit="endpoints",
        compiled_asset_id=UUID(int=5771),
    )
    enrichment = replace(
        build_empty_editorial_enrichment(extraction=extraction, synthesis=synthesis),
        charts=(chart,),
    )
    workspace_record = _workspace_record_for(
        run=run,
        synthesis=synthesis,
        enrichment=enrichment,
        synthesis_artifact_id=synthesis_artifact_id,
    )
    service, catalog, _artifacts = _service()
    assembly = await _assemble(
        service,
        run=run,
        snapshot=snapshot,
        references=references,
        extraction=extraction,
        synthesis=synthesis,
        editorial_enrichment=enrichment,
        editorial_enrichment_artifact_id=workspace_record.enrichment_artifact_id,
        workspace_snapshot_record=workspace_record,
    )
    document = parse_publication_document(
        await ProductionArtifactStore(catalog).read_json(assembly.artifact.canonical_blob_id)
    )
    assert isinstance(document, PublicationDocumentV10)
    assert [item.element_key for item in document.resolved_placements] == [chart.key]
    assert document.resolved_placements[0].anchor_block_id == anchor.block_id

    template_bundle = load_template_bundle(_CHP_TYPST_ROOT)
    render_source = _render(document, template_bundle)
    workspace_root = tmp_path / "bar-chart-v10-workspace"
    _build_workspace(
        workspace_root,
        bundle_files=template_bundle.files,
        render_data_bytes=render_source.render_data_bytes,
        media_refs=render_source.media_refs,
    )
    chart_media = next(
        item for item in render_source.media_refs if item.asset_id == chart.compiled_asset_id
    )
    compiled_chart = await AnalyticChartRenderer().compile(chart)
    svg_bytes = compiled_chart.media_bytes
    chart_path = workspace_root / "RENDERER" / chart_media.media_path
    chart_path.parent.mkdir(parents=True, exist_ok=True)
    chart_path.write_bytes(svg_bytes)
    assert all(token in svg_bytes for token in (b"Alpha", b"Beta", b"12", b"18", b"endpoints"))

    font_snapshot = load_font_bundle_snapshot(font_bundle_root, _FONT_BUNDLE_LOCK)
    font_root = tmp_path / "bar-chart-v10-fonts"
    font_root.mkdir()
    compiled = await TypstSubprocessCompiler(binary=typst_binary).compile(
        TypstCompileRequest(
            workspace_root=workspace_root,
            entrypoint_relative_path="RENDERER/publication.typ",
            font_paths=materialize_font_bundle(font_snapshot, font_root),
        )
    )
    reader = PdfReader(BytesIO(compiled.content), strict=True)
    text, _compact = _normalized_pdf_text(reader)
    normalized = text.casefold()
    assert "example finding." in normalized
    assert "deux valeurs exactes de la fixture" in normalized
    for label in ("Alpha", "Beta", "12", "18", "endpoints", "Catégorie", "Nombre rapporté"):
        assert label in text
    assert text.index("Example finding.") < text.index("Comptes synthétiques rapportés")
    assert text.index("Comptes synthétiques rapportés") < text.index(
        "Deux valeurs exactes de la fixture"
    )
    demo_output = os.environ.get("AUTOWORK_BAR_CHART_DEMO_OUTPUT")
    if demo_output:
        _write_pdf(Path(demo_output), compiled.content)


@pytest.mark.asyncio
async def test_real_typst_frontmatter_hides_internal_and_legacy_annex_indicators(
    tmp_path: Path,
    typst_binary: str,
    font_bundle_root: Path,
) -> None:
    source_document, *_case = _frontmatter_v6_case()
    article_document = replace(
        source_document.document,
        sections=(
            PublicationSectionV1(
                kind=PublicationSectionKind.TECHNICAL,
                heading="Contexte technique",
                paragraphs=(
                    PublicationParagraphV1(
                        text="Contexte technique cité dans la publication.",
                        evidence_refs=source_document.document.lead[0].evidence_refs,
                    ),
                ),
            ),
        ),
    )
    source_document = replace(
        source_document,
        document=article_document,
        semantic_text=SemanticTextV1(
            schema_version=source_document.semantic_text.schema_version,
            policy_version=source_document.semantic_text.policy_version,
            paragraphs=tuple(
                SemanticParagraphV1(
                    anchor=anchor,
                    spans=(SemanticTextSpanV1(SemanticRole.TEXT, text),),
                )
                for anchor, text in publication_document_text_anchors(
                    article_document,
                    references=source_document.references,
                ).items()
            ),
        ),
    )
    source_id = source_document.original_indicators[0].indicators[0].source_document_ids[0]
    indicators = tuple(
        PublicationIndicatorV1(
            value=f"original-{index:03d}.example",
            normalized_value=f"original-{index:03d}.example",
            artifact_type=ArtifactType.DOMAIN,
            source_document_ids=(source_id,),
        )
        for index in range(120)
    )
    publication = PublicationDocumentV5(
        document=source_document.document,
        semantic_text=source_document.semantic_text,
        references=source_document.references,
        original_indicators=(PublicationIndicatorGroupV1(ArtifactType.DOMAIN, indicators),),
        ioc_details=source_document.ioc_details,
    )
    template_bundle = load_template_bundle(_CHP_TYPST_ROOT)
    render_source = _render(publication, template_bundle)
    workspace_root = tmp_path / "workspace-frontmatter"
    _build_workspace(
        workspace_root,
        bundle_files=template_bundle.files,
        render_data_bytes=render_source.render_data_bytes,
        media_refs=render_source.media_refs,
    )
    font_snapshot = load_font_bundle_snapshot(font_bundle_root, _FONT_BUNDLE_LOCK)
    font_root = tmp_path / "font-snapshot-frontmatter"
    font_root.mkdir()
    compiled = await TypstSubprocessCompiler(binary=str(typst_binary)).compile(
        TypstCompileRequest(
            workspace_root=workspace_root,
            entrypoint_relative_path="RENDERER/publication.typ",
            font_paths=materialize_font_bundle(font_snapshot, font_root),
        )
    )
    reader = PdfReader(BytesIO(compiled.content), strict=True)
    text, compact_text = _normalized_pdf_text(reader)
    assert len(reader.pages) >= 1
    assert "[Example actor] Décrit une activité documentée" in text
    assert "Références" in text
    assert "Technical IOC feed" in text
    assert "Contexte technique" in text
    assert "IOC" in text
    assert "core.example" in text
    assert "10 janvier 2026" in text
    assert "https://a.example/report" in text
    assert "Missing Date Lab signale un échantillon associé à l\u2019activité." in text
    assert "https://missing.example/article" in text
    assert "Noms de domaine :" in text
    assert "original-000.example" in compact_text
    assert "original-119.example" in compact_text
    for hidden in (
        "IOC de l'article",
        "IOC originaux",
        "Pistes non confirmées",
        "ANNEXE TECHNIQUE",
        "Candidat non confirmé",
        "Indicateur :",
        "Relation :",
    ):
        assert hidden.casefold() not in text.casefold()


@pytest.mark.asyncio
async def test_real_typst_wide_component_cards_keep_filenames_and_paths_readable(
    tmp_path: Path,
    typst_binary: str,
    font_bundle_root: Path,
) -> None:
    template_bundle = load_template_bundle(_CHP_TYPST_ROOT)
    table = _table_at(
        "component-inventory",
        "Composants documentés",
        EnrichmentPlacementKind.AFTER_LEAD,
    )
    path_a = r"C:\Program Files\Vendor\PsProxy.dll"
    path_b = r"C:\ProgramData\Windows\Blackwood.dll"
    table = replace(
        table,
        columns=(
            PublicationTableColumnV1("component", "Composant"),
            PublicationTableColumnV1("path", "Chemin Windows"),
            PublicationTableColumnV1("role", "Rôle"),
            PublicationTableColumnV1("evidence", "Contexte de preuve"),
        ),
        rows=(
            PublicationTableRowV1(
                ("PsProxy.dll", path_a, "Proxy", "Composant décrit par la source."),
                table.rows[0].evidence_refs,
            ),
            PublicationTableRowV1(
                ("Blackwood.dll", path_b, "Loader", "Rôle documenté dans l'analyse."),
                table.rows[0].evidence_refs,
            ),
        ),
    )
    document = _full_document(tables=(table,))
    hash_value = "a" * 64
    hash_indicator = PublicationIndicatorV1(
        value=hash_value,
        normalized_value=hash_value,
        artifact_type=ArtifactType.HASH,
        source_document_ids=(document.sources[0].source_document_id,),
    )
    document = replace(
        document,
        indicators=(PublicationIndicatorGroupV1(ArtifactType.HASH, (hash_indicator,)),),
    )
    render_source = _render(document, template_bundle)
    workspace = tmp_path / "component-cards-workspace"
    _build_workspace(
        workspace,
        bundle_files=template_bundle.files,
        render_data_bytes=render_source.render_data_bytes,
        media_refs=render_source.media_refs,
    )
    font_snapshot = load_font_bundle_snapshot(font_bundle_root, _FONT_BUNDLE_LOCK)
    font_root = tmp_path / "component-cards-fonts"
    font_root.mkdir()
    compiled = await TypstSubprocessCompiler(binary=str(typst_binary)).compile(
        TypstCompileRequest(
            workspace_root=workspace,
            entrypoint_relative_path=render_source.entrypoint_relative_path,
            font_paths=materialize_font_bundle(font_snapshot, font_root),
        )
    )

    reader = PdfReader(BytesIO(compiled.content), strict=True)
    extracted_text = "\n".join(page.extract_text() or "" for page in reader.pages)
    assert any("PsProxy.dll" in line for line in extracted_text.splitlines())
    assert any("Blackwood.dll" in line for line in extracted_text.splitlines())
    assert "Program Files" in extracted_text
    assert "ProgramData" in extracted_text
    ioc_start = extracted_text.index("IOC")
    assert hash_value in re.sub(r"\s+", "", extracted_text[ioc_start:])
    assert hash_value not in re.sub(r"\s+", "", extracted_text[:ioc_start])


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ("table", "long-table", "ioc"))
async def test_real_typst_article_keeps_titles_with_following_content(
    target: str,
    tmp_path: Path,
    typst_binary: str,
    font_bundle_root: Path,
) -> None:
    template_bundle = load_template_bundle(_CHP_TYPST_ROOT)
    tables = (
        (
            _table_at(
                "sticky-title",
                "Migrations recommandées des protocoles OT",
                EnrichmentPlacementKind.AFTER_LEAD,
            ),
        )
        if target in {"table", "long-table"}
        else ()
    )
    render_source = _render(_full_document(tables=tables), template_bundle)
    await _assert_real_typst_keep_with_next_case(
        tmp_path=tmp_path,
        typst_binary=typst_binary,
        font_bundle_root=font_bundle_root,
        template_files=template_bundle.files,
        source=render_source,
        target=target,
    )


@pytest.mark.asyncio
async def test_real_typst_keeps_v57_analyst_note_with_literal_cti_text(
    tmp_path: Path,
    typst_binary: str,
    font_bundle_root: Path,
) -> None:
    v57_note = (
        "Deux fichiers Blackwood.dll.conf, identifiés par les SHA-256 complets "
        "77e8056d432b3aa2ac47cba783cc7912fe7dbfea12c62e654e84d11c80e5f3f8 et "
        "0c75d6000177936adafef1e244dbab16e76362368b5ceb78caa50e0223184545, sont "
        "absents de l\u2019ensemble des quinze échantillons documentés à partir de "
        "l\u2019article et "
        "utilisés pour la comparaison interne, ensemble qui ne doit pas être confondu avec la "
        "liste publique d\u2019IOC ; les infrastructures C2 associées à ces deux fichiers étaient "
        "déjà documentées."
    )
    assert len(v57_note) == 477
    active_typst_text = r"Texte littéral # $ * _ @ < > ` \ [ ] et #pagebreak()."
    passphrase = "y0Da+QH#pwSg38E?=8R;71-jQu8Tqq"
    literal_note = f"Note de test : {active_typst_text}"
    opinion_block = f"Bloc narratif : {active_typst_text}"
    editorial_text = f"Texte éditorial : {active_typst_text}"
    implant_role = f"Rôle : {active_typst_text}"

    render_data = {
        "v57_note": {
            "text": v57_note,
            "text_spans": _opinion_text_spans(v57_note),
            "finding_refs": [],
            "evidence_refs": [],
        },
        "literal_note": {
            "text": literal_note,
            "text_spans": _opinion_text_spans(literal_note),
            "finding_refs": [],
            "evidence_refs": [],
        },
        "opinion_block": {"text": opinion_block},
        "editorial_text": editorial_text,
        "implant": {"role": implant_role, "value": passphrase},
    }
    fixture_entry = TemplateFile(
        relative_path="RENDERER/literal-text-fixture.typ",
        content=(
            b'#import "publication_helpers.typ": render-analyst-observation\n'
            b'#import "../UTILS/helpers.typ": code-font-families\n'
            b'#let data = json("render-data.json")\n'
            b'#set page(paper: "a4", margin: 50pt)\n'
            b"#set text(size: 9pt)\n"
            b"#for index in range(61) [\n"
            b"  Boundary filler keeps the analyst note near the page break.\n"
            b"  #parbreak()\n"
            b"]\n"
            b"#render-analyst-observation(data.v57_note)\n"
            b"#parbreak()\n"
            b"#render-analyst-observation(data.literal_note)\n"
            b"#parbreak()\n"
            b"#text(data.opinion_block.text)\n"
            b"#parbreak()\n"
            b"#text(data.editorial_text)\n"
            b"#parbreak()\n"
            b"#block(breakable: false, width: 100%)[\n"
            b'  #text(size: 8pt, weight: "bold")[#text(data.implant.role)]\n'
            b"  #linebreak()\n"
            b"  #text(size: 7pt)[Valeur : ]\n"
            b"  #box[#text(font: code-font-families, size: 7pt, hyphenate: false)[\n"
            b"    #text(data.implant.value)\n"
            b"  ]]\n"
            b"]\n"
        ),
    )
    template_bundle = load_template_bundle(_CHP_TYPST_ROOT)
    workspace = tmp_path / "literal-opinion-workspace"
    _build_workspace(
        workspace,
        bundle_files=(*template_bundle.files, fixture_entry),
        render_data_bytes=json.dumps(render_data, ensure_ascii=False).encode("utf-8"),
        media_refs=(),
    )
    font_snapshot = load_font_bundle_snapshot(font_bundle_root, _FONT_BUNDLE_LOCK)
    font_root = tmp_path / "literal-opinion-fonts"
    font_root.mkdir()
    compiled = await TypstSubprocessCompiler(binary=str(typst_binary)).compile(
        TypstCompileRequest(
            workspace_root=workspace,
            entrypoint_relative_path=fixture_entry.relative_path,
            font_paths=materialize_font_bundle(font_snapshot, font_root),
        )
    )

    pdf_path = tmp_path / "literal-opinion.pdf"
    pdf_path.write_bytes(compiled.content)
    extracted = await anyio.run_process(
        ("pdftotext", "-layout", str(pdf_path), "-"),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=True,
    )
    pdf_text = extracted.stdout.decode("utf-8", errors="replace")
    pages = [page.extract_text() or "" for page in PdfReader(BytesIO(compiled.content)).pages]

    def compact(value: str) -> str:
        normalized = value.replace("\u2019", "'").replace("\u2018", "'")
        return re.sub(r"\s+", "", normalized).casefold()

    normalized_pdf = re.sub(r"\s+", " ", pdf_text).casefold()
    note_page = next(page for page in pages if compact(v57_note[:72]) in compact(page))
    assert compact("Observation de l'analyste") in compact(note_page)
    assert compact(v57_note) in compact(note_page)
    for expected in (
        literal_note,
        opinion_block,
        editorial_text,
        implant_role,
        passphrase,
    ):
        assert compact(expected) in compact(pdf_text)
    assert "#pagebreak()" in normalized_pdf
