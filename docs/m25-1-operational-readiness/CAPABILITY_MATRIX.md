# M25.1 — Capability matrix (source at 5744a06f; M25 ran on 50d9f9ce)

Verified by a read-only Luna xhigh scout (code + M25 report). "Exercised" = recorded in M25 reports, not re-run here. Rows still to complete: Office/OOXML parsers, tshark, Workspace Agent, Codex/DeepSeek profiles (scout output truncated).

| Capability | Implemented | Default config | Announced | Executable | Exercised M25 | Note |
|---|---|---|---|---|---|---|
| native.inspect | schema/adapter only | off | not exposed | NO runner | no | must not be recommended (UI-82) |
| FLOSS / CAPA / SMDA | yes (confined runners) | worker deps | via extraction/static tools | yes in source | attempted, FAILED | reproduce on controlled fixtures (L4.4) |
| Ghidra | tools + service image | optional compose profile, off | ghidra.* listed | conditional | unavailable | |
| MWCP | runner + package | parser allowlist required | conditional | conditional | no evidence | effective config unknown |
| YARA | yara-python runner, 8 rule.* tools | workbench enabled | yes | runner yes, CLI absent | proposal refused (P09 provenance), rule.test not run | UI-85 |
| Suricata | pinned binary + rules | in image | conditional network tools | yes in image | N/A (no PCAP) | not proven |
| Typst | pinned 0.15.1 | PATH `typst` | n/a | pinned binary OK; snap fails on pytest tmp dirs | n/a | L0b: preflight + test default + identity log |
| task.get (new) | yes (L1a) | in manifest | yes | yes | not yet in live | sessions prepared before deploy keep old manifest -> typed tool_not_in_manifest |
