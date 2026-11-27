"""Host-side Codex defaults: default model, reasoning effort, egress profile.

Offline and rootless: the fake ``codex`` and the explicit ``bwrap`` stub from
the H4 profile suite answer the preflight; no model, auth file, login or
network call is made.  The egress oracle loads the checked-in host profile with
the real supervisor loader; the 0600 copy only compensates for git's inability
to record a file mode.
"""

from __future__ import annotations

import dataclasses
import json
import os
import tomllib
from pathlib import Path

import pytest
from sidecars.workspace_agent.sessions import egress, process
from sidecars.workspace_agent.sessions import supervisor as sessions
from sidecars.workspace_agent.sessions.adapters.codex import (
    DEFAULT_MODEL_ENV,
    REASONING_EFFORT_ENV,
    CodexProfile,
    CodexProfileConfigError,
)

from tests.workspace_agent.test_codex_profile import (
    _after_bwrap_separator,
    _install_fake_codex,
    _install_stub_bwrap,
    _make_context,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
HOST_EGRESS_PROFILE = REPO_ROOT / "infra" / "host-agent" / "egress-profile.json"
DEFAULT_MODEL = "gpt-6-luna"
CODEX_HOSTS = frozenset({"chatgpt.com", "auth.openai.com", "api.openai.com"})


@pytest.fixture(autouse=True)
def _clean_knobs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Never inherit a real deployment's host knobs into these oracles."""
    monkeypatch.delenv(DEFAULT_MODEL_ENV, raising=False)
    monkeypatch.delenv(REASONING_EFFORT_ENV, raising=False)


def _profile(tmp_path: Path, **kwargs: object) -> CodexProfile:
    return CodexProfile(
        binary=_install_fake_codex(tmp_path),
        bwrap=_install_stub_bwrap(tmp_path),
        **kwargs,
    )


def _environment_profile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> CodexProfile:
    monkeypatch.setenv("AUTOWORK_CODEX_BINARY", str(_install_fake_codex(tmp_path)))
    monkeypatch.setenv("AUTOWORK_CODEX_BWRAP", str(_install_stub_bwrap(tmp_path)))
    return CodexProfile.from_environment()


def _context(base: Path, *, model: str | None) -> sessions.LaunchContext:
    context = _make_context(base)
    return dataclasses.replace(context, record=dataclasses.replace(context.record, model=model))


def _cli(plan: process.LaunchPlan) -> list[str]:
    return _after_bwrap_separator(plan.argv)


def _config_text(context: sessions.LaunchContext) -> str:
    config_path = Path(context.config_directory) / "codex" / "config.toml"
    return config_path.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# AUTOWORK_CODEX_DEFAULT_MODEL
# ---------------------------------------------------------------------------


def test_default_model_from_environment_is_emitted_as_m(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(DEFAULT_MODEL_ENV, DEFAULT_MODEL)
    profile = _environment_profile(tmp_path, monkeypatch)
    plan = profile.build_launch_plan(_context(tmp_path, model=None))
    cli = _cli(plan)
    assert cli[cli.index("-m") + 1] == DEFAULT_MODEL
    assert "-c" not in plan.argv


def test_explicit_session_model_wins_over_the_host_default(tmp_path: Path) -> None:
    profile = _profile(tmp_path, default_model=DEFAULT_MODEL)
    plan = profile.build_launch_plan(_context(tmp_path, model="gpt-5.1-codex-mini"))
    cli = _cli(plan)
    assert cli[cli.index("-m") + 1] == "gpt-5.1-codex-mini"
    assert DEFAULT_MODEL not in cli


@pytest.mark.parametrize("bad_model", ["has space", "-leading-dash", "x" * 129])
def test_invalid_default_model_refuses_the_profile(
    bad_model: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(DEFAULT_MODEL_ENV, bad_model)
    with pytest.raises(CodexProfileConfigError) as refusal:
        CodexProfile.from_environment()
    assert refusal.value.knob == DEFAULT_MODEL_ENV


# ---------------------------------------------------------------------------
# AUTOWORK_CODEX_REASONING_EFFORT
# ---------------------------------------------------------------------------


def test_reasoning_effort_is_written_to_the_session_config_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(REASONING_EFFORT_ENV, "xhigh")
    profile = _environment_profile(tmp_path, monkeypatch)
    context = _context(tmp_path, model="fake-model")
    plan = profile.build_launch_plan(context)
    text = _config_text(context)
    assert 'model_reasoning_effort = "xhigh"' in text.splitlines()
    assert tomllib.loads(text)["model_reasoning_effort"] == "xhigh"
    # The no-`-c` guarantee survives the new knob.
    assert "-c" not in plan.argv
    assert not any(token.startswith("--config") for token in plan.argv)


@pytest.mark.parametrize("bad_effort", ["extreme", "High", "max"])
def test_invalid_reasoning_effort_refuses_the_profile(
    bad_effort: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(REASONING_EFFORT_ENV, bad_effort)
    with pytest.raises(CodexProfileConfigError) as refusal:
        CodexProfile.from_environment()
    assert refusal.value.knob == REASONING_EFFORT_ENV


# ---------------------------------------------------------------------------
# Non-regression: no knobs means the previous behaviour
# ---------------------------------------------------------------------------


def test_absent_knobs_keep_the_existing_behaviour(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile = _environment_profile(tmp_path, monkeypatch)
    context = _context(tmp_path, model=None)
    plan = profile.build_launch_plan(context)
    assert "-m" not in plan.argv
    assert "model_reasoning_effort" not in _config_text(context)


# ---------------------------------------------------------------------------
# Checked-in host egress profile
# ---------------------------------------------------------------------------


def test_checked_in_host_egress_profile_is_accepted_by_the_real_loader(
    tmp_path: Path,
) -> None:
    source = HOST_EGRESS_PROFILE.read_bytes()
    document = json.loads(source.decode("utf-8"))
    assert document["schema"] == egress.EGRESS_PROFILE_SCHEMA
    assert document["profiles"]["codex"]["hosts"]
    # Git records only 0644/0755; the deployment installs this file 0600.
    path = tmp_path / "egress-profile.json"
    path.write_bytes(source)
    os.chmod(path, 0o600)
    profile = egress.load_egress_profile(path, adapter_kind="codex")
    assert profile.adapter_kind == "codex"
    assert profile.hosts == CODEX_HOSTS
    # The only host attested by the H0 ChatGPT-auth spike.
    assert "chatgpt.com" in profile.hosts
