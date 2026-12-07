# nexus_tools — NEXUS ID06 deterministic helpers

Status: **TESTED** (MUST-55), not ADOPTED. Canonical repository for NEXUS code
is still an open ID01 decision (proposal E1); this location is provisional.

Governance: `00_NEXUS_MANIFEST__CURRENT__2026-09-28`,
`00_NEXUS_BASELINE_INSTRUCTIONS__CURRENT__2026-09-28` (Drive, `_developement/LLM-LOCAL-SSOT/`).

| Module | Purpose | Writes |
|---|---|---|
| `schema.py` | pydantic models: `SourceIdentity`, `KnowledgeClaim`, `Executor`, `RunRecord` | none |
| `tree_query.py` | FTS5 query cache over existing TREE/DIRLIST text exports; hits carry source path, SHA-256, line locator | local cache DB only (DERIVED) |
| `dup_scan.py` | duplicate *candidates* from a file-metadata JSON listing (MUST-157) | none (stdout) |
| `decision_matrix.py` | versioned decision state matrix: goal → decision questions → 3 independent expert assessments → decision → verification | the given JSONL event log only |

## Usage

```bash
pip install pydantic pytest
python -m pytest -q nexus_tools

# tree lists (run where the TREE files live, e.g. G:\Meine Ablage\_INDEX.MASTER)
python -m nexus_tools.tree_query build tree_cache.db TREE-LIST_C_KI-Wissensbasis.txt TREE-LIST_LAUFWERK_D.txt
python -m nexus_tools.tree_query search tree_cache.db "SEILSTATIK" --limit 20

# duplicate candidates from a listing [{"id","title","size","mimeType","parent","md5"?}]
python -m nexus_tools.dup_scan listing.json > dup_candidates.json
```

`tree_cache.db` is a derived, rebuildable cache — not a new canonical index
(MUST-24). Re-running `build` skips files whose SHA-256 is unchanged.

## Decision state matrix

An append-only, hash-chained JSONL event log; the matrix is recomputed from it
on every read. Rules are checked when an event is appended — a violating event
is rejected and nothing is written.

| Rule | Enforced |
|---|---|
| F1 | every decision question (DQ) hangs off the goal G0 or a DECIDED/VERIFIED DQ |
| F2 | options/criteria frozen and hashed; assessments must cite the current `frame_hash` |
| F3 | a FAIL needs an evidence locator and vetoes the option on mandatory criteria |
| F4 | exactly 3 assessors: different disciplines, independent runtimes (model family or human), not the frame author, blind attestation; mandatory disciplines covered; result CONSENSUS / DISSENT / BLOCKED / ALL_VETOED — never an average |
| F5 | UNKNOWN on a mandatory criterion of a surviving option → BLOCKED |
| F6 | only ID01 decides; every rejected option needs a reason; verification reference required |
| F7 | REOPENED marks all descendants STALE |
| F8 | version: MAJOR = goal or frozen frame changed · MINOR = new DQ or decision · PATCH = framing, assessment, verification, reopen |
| F9 | complete when all leaves are VERIFIED and none is STALE / BLOCKED / ALL_VETOED |

```bash
python -m nexus_tools.decision_matrix append decisions.jsonl event.json   # exit 1 + reason if rejected
python -m nexus_tools.decision_matrix view decisions.jsonl [--json]
python -m nexus_tools.decision_matrix validate decisions.jsonl            # hash chain + full replay
```

Event: `{"type": "GOAL_SET|DQ_OPENED|DQ_FRAMED|ASSESSMENT_SUBMITTED|DECIDED|VERIFIED|REOPENED",
"dq_id": "...", "actor": "...", "at": "ISO-8601", "payload": {...}}` — payload fields are the
pydantic models `Frame`, `Assessment`, `Decision` in `decision_matrix.py`.
