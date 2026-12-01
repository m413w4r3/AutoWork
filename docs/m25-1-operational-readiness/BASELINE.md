# M25.1 — Baseline (2026-12-01)

- main = `5744a06ffa0f8b6008a1f8d771ef41e5fea3dce8`, clean at start; unchanged since. Work on local branches `m25-1/*`, integration branch `m25-1/integration`. Nothing pushed, nothing merged into main.
- Runtime in the main checkout is a deployed M25 stack (`cti-bulletin-*` containers). No deployment, restart or DB write was done by this chantier; tests use dedicated tmpfs Postgres containers (removed afterwards).
- Environment facts: test command that works is `cd backend && UV_CACHE_DIR=/tmp/autowork-uv-cache uv run --python 3.12 pytest ...`; children repeatedly mis-reported the env as unusable. Frontend worktrees need `node_modules` symlinked from the main checkout and `vitest --configLoader runner`.
- Pinned Typst: `~/.local/share/autowork-tools/typst`; `FONT_BUNDLE_ROOT=<main>/chpTypst` (the font bundle is absent from worktrees).
- Pre-existing defects (not from M25.1): `make lint-backend` 11 findings and `make typecheck-backend` 6 errors in unrelated files.
- Environment-flaky tests: `test_analysis_subprocess::test_subprocess_caps_each_stream_while_producing_many_megabytes` (TIMED_OUT instead of OUTPUT_LIMIT; flaky in every worktree, 8/8 green in the main checkout — worktree venvs use the Miniconda interpreter) and `test_investigation_transfers::test_real_sidecar_ack_of_queued_instruction_is_refused` (sandbox socket / session-secret delivery). One frontend test failed once under load and passed on re-run.
- Git: the working tree of the user's checkout was never switched; all branches live in Paseo worktrees under `~/.paseo/worktrees/0y1qsxa1/`.
