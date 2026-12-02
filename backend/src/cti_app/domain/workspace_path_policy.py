"""Pure policy for workspace paths exposed to model-backed sessions."""

from __future__ import annotations

MODEL_SESSION_FORBIDDEN_TOP_LEVEL_PATHS = frozenset({"images"})


def is_model_session_forbidden_workspace_path(path: object) -> bool:
    """Whether a workspace grant names a human-only top-level directory."""
    if not isinstance(path, str):
        return False
    top_level = path.replace("\\", "/").partition("/")[0]
    return top_level in MODEL_SESSION_FORBIDDEN_TOP_LEVEL_PATHS
