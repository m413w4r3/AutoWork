# M25.1 — Capability matrix (source at 5744a06f; M25 ran on 50d9f9ce)

Verified by a read-only Luna xhigh scout (code + M25 report). "Exercised" = recorded in M25 reports, not re-run here. Rows still to complete: Office/OOXML parsers, tshark, Workspace Agent, Codex/DeepSeek profiles (scout output truncated).

## État courant — 2026-12-03 (ajout)

Observation datée, sans remplacement des lignes M25 ci-dessous : Ghidra / `native.inspect` sont activés (`GHIDRA_ENABLED=true`, `NATIVE_ANALYSIS_ENABLED=true`, `NATIVE_ANALYSIS_PROVIDER=ghidra_mcp`, valeurs résolues depuis `.env`). Le script synthétique passe sur un ELF généré de 126 octets ; ce n’est pas un échantillon réel et aucun opérateur n’a appelé `native.inspect`. L’image `analysis-worker` a été reconstruite. Voir [HANDOVER_2026-12-03.md](HANDOVER_2026-12-03.md) et [DAILY_USE.md](DAILY_USE.md). Les SHA qui y figurent restent des observations datées.

| Capability | Implemented | Default config | Announced | Executable | Exercised M25 | Note |
|---|---|---|---|---|---|---|
| native.inspect | schema/adapter only | off | not exposed | NO runner | no | must not be recommended (UI-82) |
| FLOSS / CAPA / SMDA | yes (confined runners) | worker deps | via extraction/static tools | yes in source | attempted, FAILED | M25 cause remains unattributed. Probable environment issue: CAPA/FLOSS entrypoints are absent when PATH omits the venv (MISSION04 state); the former CAPA probe accepted package metadata without checking its CLI. Other reproduced causes are timeout, low RLIMIT_AS, output cap, unsupported ZIP input and malformed tool output. SMDA runs through the worker Python package and JSON wrapper, so package/interpreter or output failures are separate from CLI PATH. Local backend venv: FLOSS 3.1.1 CLI succeeded on the synthetic PE (2 strings, marker found); CAPA 9.4.0 package execution with a temporary synthetic signature root succeeded (1 rule), while the direct CLI failed because its default signature tree is absent locally. These results and L4.1 diagnostics do not attribute M25 or establish an M25 PASS. The Dockerfile declares the analysis group and venv PATH for non-root `analysis`; its built image entrypoints were not run. |
| Ghidra | tools + service image | optional compose profile, off | ghidra.* listed | conditional | unavailable | |
| MWCP | runner + package | parser allowlist required | conditional | conditional | no evidence | effective config unknown |
| YARA | yara-python runner, 8 rule.* tools | workbench enabled | yes | runner yes, CLI absent | proposal refused (P09 provenance), rule.test not run | UI-85 |
| Suricata | pinned binary + rules | in image | conditional network tools | yes in image | N/A (no PCAP) | not proven |
| Typst | pinned 0.15.1 | PATH `typst` | n/a | pinned binary OK; snap fails on pytest tmp dirs | n/a | L0b: preflight + test default + identity log |
| task.get (new) | yes (L1a) | in manifest | yes | yes | not yet in live | sessions prepared before deploy keep old manifest -> typed tool_not_in_manifest |
