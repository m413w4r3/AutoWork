from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from uuid import UUID

import pytest

from cti_app.application.source_media_collection import SourceMediaPolicy
from cti_app.application.source_media_extraction import extract_source_media_observations
from cti_app.domain.source_media import SourceMediaReasonCode

_DOCUMENT_ID = UUID("00000000-0000-0000-0000-000000000201")


@dataclass(frozen=True, slots=True)
class _Source:
    source_document_id: UUID
    source_url: str
    mime_type: str
    sha256: str
    byte_size: int
    content: bytes


def _extract(html: str, *, source_url: str = "https://research.example.com/post"):
    content = html.encode()
    source = _Source(
        source_document_id=_DOCUMENT_ID,
        source_url=source_url,
        mime_type="text/html",
        sha256=hashlib.sha256(content).hexdigest(),
        byte_size=len(content),
        content=content,
    )
    policy = SourceMediaPolicy()
    return extract_source_media_observations(
        (source,),
        boilerplate_pattern=policy.boilerplate_pattern,
        landmark_pattern=policy.landmark_pattern,
        tracking_pattern=policy.tracking_pattern,
        related_content_heading_pattern=policy.related_content_heading_pattern,
    )


def test_figure_on_research_host_and_uploads_directory_is_not_excluded() -> None:
    html = (
        '<html><body><section class="a"><div class="b"><figure>'
        '<img src="https://research.example.com/wp-content/uploads/2026/11/'
        'Figure-1-2048x670.png" alt="Activity timeline.">'
        "<figcaption>Figure 1 - Activity timeline.</figcaption>"
        "</figure></div></section></body></html>"
    )

    (observation,) = _extract(html)

    assert observation.pre_exclusion_reason is None
    assert observation.caption_text == "Figure 1 - Activity timeline."


def test_article_body_image_inside_has_share_box_container_is_not_excluded() -> None:
    html = (
        '<html><body><article class="single-entry single-entry--has-share-box '
        'single-entry-container"><div>'
        '<img src="https://blog.example.com/wp-content/uploads/2026/11/Figure-1-1-scaled.png" '
        'alt="Activity timeline.">'
        "</div></article></body></html>"
    )

    (observation,) = _extract(html)

    assert observation.in_article_body is True
    assert observation.pre_exclusion_reason is None


@pytest.mark.parametrize(
    ("html", "reason"),
    [
        (
            '<img src="/img/site-logo.png" alt="Process diagram">',
            SourceMediaReasonCode.BOILERPLATE_PATTERN,
        ),
        (
            '<nav><img src="/a.png" alt="Process diagram"></nav>',
            SourceMediaReasonCode.NAVIGATION_LANDMARK,
        ),
        (
            '<img src="/x/tracking-pixel.gif" alt="Process diagram">',
            SourceMediaReasonCode.TRACKING_PIXEL,
        ),
        (
            '<div class="social-share"><img src="/s.png" alt="Process diagram"></div>',
            SourceMediaReasonCode.DECORATIVE_ASSET,
        ),
    ],
)
def test_real_page_chrome_is_still_excluded(html: str, reason: SourceMediaReasonCode) -> None:
    (observation,) = _extract(html)

    assert observation.pre_exclusion_reason is reason


@pytest.mark.parametrize(
    "image_url",
    [
        "https://research.example.com/wp-content/uploads/2026/11/fig-1.png",
        "https://searchlight.example.net/assets/share-buttons/fig-2.png",
    ],
)
def test_host_and_directory_names_never_trigger_boilerplate(image_url: str) -> None:
    (observation,) = _extract(f'<img src="{image_url}" alt="Process diagram">')

    assert observation.pre_exclusion_reason is None


def test_article_body_image_ignores_page_wrapper_landmark_classes() -> None:
    html = (
        '<html><body class="site-wrapper header-1">'
        '<div id="page" class="site-header-wrapper related-wrap">'
        '<article class="post"><div class="entry-content">'
        '<img src="https://blog.example.com/wp-content/uploads/2026/11/'
        'Figure-1-1-scaled.png" alt="Activity timeline.">'
        "</div></article></div></body></html>"
    )

    (observation,) = _extract(html)

    assert observation.in_article_body is True
    assert observation.pre_exclusion_reason is None


@pytest.mark.parametrize(
    ("html", "reason"),
    [
        (
            '<article><aside class="widget"><img src="/a.png" alt="Process diagram">'
            "</aside></article>",
            SourceMediaReasonCode.NAVIGATION_LANDMARK,
        ),
        (
            '<article><div class="sidebar-widget"><img src="/b.png" alt="Process diagram">'
            "</div></article>",
            SourceMediaReasonCode.NAVIGATION_LANDMARK,
        ),
        (
            '<article><div class="related-posts"><h3>Related articles</h3>'
            '<img src="/c.png" alt="Process diagram"></div></article>',
            SourceMediaReasonCode.RELATED_CONTENT_CARD,
        ),
        (
            '<body><nav><img src="/d.png" alt="Process diagram"></nav></body>',
            SourceMediaReasonCode.NAVIGATION_LANDMARK,
        ),
        (
            '<body class="header-1"><div><img src="/e.png" alt="Process diagram"></div></body>',
            SourceMediaReasonCode.NAVIGATION_LANDMARK,
        ),
    ],
)
def test_in_article_scoping_still_excludes_real_chrome(
    html: str, reason: SourceMediaReasonCode
) -> None:
    (observation,) = _extract(html)

    assert observation.pre_exclusion_reason is reason


def test_policy_boilerplate_pattern_uses_word_boundaries() -> None:
    pattern = re.compile(SourceMediaPolicy().boilerplate_pattern, re.IGNORECASE)

    assert pattern.search("site-logo.png")
    assert pattern.search("tracking-pixel.gif")
    assert pattern.search("alt text for a logo")
    assert not pattern.search("https://research.example.com/wp-content/uploads/figure-1.png")
    assert not pattern.search("searchlight")


def test_bounded_policy_pattern_produces_a_new_policy_identity() -> None:
    old = SourceMediaPolicy(
        version="source-media-collection-v4-aspect-ratio-warning",
        boilerplate_pattern=(
            r"(?:logo|favicon|brand|avatar|social|share|modal|close|profile|author-photo|"
            r"menu|navbar|navigation|breadcrumb|search|subscribe|header|footer|banner|"
            r"icon|pixel|beacon|tracking|spacer)"
        ),
    )
    current = SourceMediaPolicy()

    assert current.version != old.version
    assert current.sha256 != old.sha256
