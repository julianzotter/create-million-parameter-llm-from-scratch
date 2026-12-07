"""Versioned decision state matrix with three independent expert assessments.

The matrix is a *derived view* over an append-only, hash-chained event log
(JSONL). Every rule is enforced when an event is appended (fail-closed): an
event that violates a rule is rejected and never written.

Rules (see README):
  F1 every decision question (DQ) has a parent: the goal G0 or another DQ
  F2 options and criteria are frozen (hashed) before the first assessment
  F3 a FAIL with evidence on a mandatory criterion vetoes the option
  F4 aggregation is deterministic: CONSENSUS | DISSENT | ALL_VETOED | BLOCKED,
     never an average
  F5 UNKNOWN on a mandatory criterion of a surviving option -> BLOCKED
  F6 only the decider (default ID01) decides; rejected options need reasons
  F7 reopening a DQ marks every descendant STALE
  F8 version MAJOR.MINOR.PATCH is computed from the event stream
  F9 the design is complete when all leaves are VERIFIED and none is STALE

Usage:
    python -m nexus_tools.decision_matrix append LOG.jsonl EVENT.json
    python -m nexus_tools.decision_matrix view LOG.jsonl [--json]
    python -m nexus_tools.decision_matrix validate LOG.jsonl
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field, field_validator

GOAL_ID = "G0"
DECIDER = "ID01"
N_ASSESSORS = 3


class RuleViolation(Exception):
    """An event breaks a matrix rule; it must not be written."""


# --- payload models ------------------------------------------------------------

class Verdict(str, Enum):
    PASS = "PASS"
    RISK = "RISK"
    FAIL = "FAIL"
    UNKNOWN = "UNKNOWN"


class Criterion(BaseModel):
    id: str
    text: str
    discipline: str
    mandatory: bool = True


class Frame(BaseModel):
    author: str
    options: list[str] = Field(min_length=2, max_length=4)
    criteria: list[Criterion] = Field(min_length=1)

    @field_validator("options")
    @classmethod
    def _unique_options(cls, v: list[str]) -> list[str]:
        if len(set(v)) != len(v):
            raise ValueError("option ids must be unique")
        return v

    def frame_hash(self) -> str:
        return "sha256:" + _sha(self.model_dump(mode="json"))


class Cell(BaseModel):
    verdict: Verdict
    evidence: Optional[str] = None


class Assessor(BaseModel):
    id: str
    discipline: str
    runtime_family: str = Field(description="model family, or 'human:<name>'")


class Assessment(BaseModel):
    assessor: Assessor
    frame_hash: str
    blind_attestation: bool = Field(description="did not see other votes before submitting")
    votes: dict[str, dict[str, Cell]]          # option -> criterion -> cell
    preferred: Optional[str] = None


class Decision(BaseModel):
    by: str
    option: str
    rejected: dict[str, str]                    # option -> reason
    conditions: list[str] = []
    verification: str


EventType = Literal["GOAL_SET", "DQ_OPENED", "DQ_FRAMED", "ASSESSMENT_SUBMITTED",
                    "DECIDED", "VERIFIED", "REOPENED"]


class Event(BaseModel):
    type: EventType
    dq_id: str = GOAL_ID
    actor: str
    at: str
    payload: dict[str, Any] = {}


# --- hashing -------------------------------------------------------------------

def _canon(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()


def _sha(obj: Any) -> str:
    return hashlib.sha256(_canon(obj)).hexdigest()


def seal(event: Event, prev_hash: str, seq: int) -> dict[str, Any]:
    """Return the stored record: event + seq + prev_hash + own hash (hash chain)."""
    rec = {**event.model_dump(mode="json"), "seq": seq, "prev_hash": prev_hash}
    rec["hash"] = _sha(rec)
    return rec


# --- state -----------------------------------------------------------------------

class S(str, Enum):
    OPEN = "OPEN"
    FRAMED = "FRAMED"
    ASSESSING = "ASSESSING"
    CONSENSUS = "CONSENSUS"
    DISSENT = "DISSENT"
    ALL_VETOED = "ALL_VETOED"
    BLOCKED = "BLOCKED"
    DECIDED = "DECIDED"
    VERIFIED = "VERIFIED"
    STALE = "STALE"


SETTLED = {S.DECIDED, S.VERIFIED}


@dataclass
class DQ:
    dq_id: str
    parent: str
    question: str
    state: S = S.OPEN
    frame: Optional[Frame] = None
    frame_hash: Optional[str] = None
    framings: int = 0
    assessments: dict[str, Assessment] = field(default_factory=dict)
    aggregate: dict[str, Any] = field(default_factory=dict)
    decision: Optional[Decision] = None
    verification: Optional[dict[str, Any]] = None


@dataclass
class Matrix:
    goal: Optional[dict[str, Any]] = None
    dqs: dict[str, DQ] = field(default_factory=dict)
    version: list[int] = field(default_factory=lambda: [0, 0, 0])

    def bump(self, part: str) -> None:
        i = {"major": 0, "minor": 1, "patch": 2}[part]
        self.version[i] += 1
        for j in range(i + 1, 3):
            self.version[j] = 0

    def children(self, dq_id: str) -> list[str]:
        return [d.dq_id for d in self.dqs.values() if d.parent == dq_id]

    def descendants(self, dq_id: str) -> list[str]:
        out, todo = [], self.children(dq_id)
        while todo:
            cur = todo.pop()
            out.append(cur)
            todo.extend(self.children(cur))
        return out


def _need(cond: bool, rule: str, msg: str) -> None:
    if not cond:
        raise RuleViolation(f"{rule}: {msg}")


def _dq(m: Matrix, e: Event) -> DQ:
    _need(e.dq_id in m.dqs, "F1", f"unknown DQ {e.dq_id}")
    return m.dqs[e.dq_id]


def _invalidate(d: DQ, state: S) -> None:
    """Reset working state; the old assessments/decision remain in the event log."""
    d.state, d.assessments, d.aggregate, d.decision, d.verification = state, {}, {}, None, None


def _parent_settled(m: Matrix, parent: str) -> bool:
    if parent == GOAL_ID:
        return m.goal is not None
    return parent in m.dqs and m.dqs[parent].state in SETTLED


# --- event handlers ------------------------------------------------------------

def _goal_set(m: Matrix, e: Event) -> None:
    _need(e.actor == DECIDER, "F6", "only the decider sets the goal G0")
    _need(bool(e.payload.get("text")), "F1", "goal text required")
    changed = m.goal is not None
    m.goal = {"text": e.payload["text"], "acceptance": e.payload.get("acceptance", [])}
    m.bump("major")
    if changed:
        for d in m.dqs.values():
            _invalidate(d, S.STALE)


def _dq_opened(m: Matrix, e: Event) -> None:
    _need(e.dq_id != GOAL_ID and e.dq_id not in m.dqs, "F1", f"DQ id {e.dq_id} not new")
    parent, question = e.payload.get("parent"), e.payload.get("question", "")
    _need(bool(question), "F1", "question required")
    _need(_parent_settled(m, parent), "F1",
          f"parent {parent} must be G0 (set) or a DECIDED/VERIFIED DQ")
    m.dqs[e.dq_id] = DQ(e.dq_id, parent, question)
    m.bump("minor")


def _dq_framed(m: Matrix, e: Event) -> None:
    d = _dq(m, e)
    _need(d.state in {S.OPEN, S.STALE, S.FRAMED}, "F2",
          f"cannot frame in state {d.state.value}; reopen first")
    _need(not d.assessments, "F2", "frame is frozen once an assessment exists")
    _need(_parent_settled(m, d.parent), "F1", f"parent {d.parent} not settled")
    frame = Frame.model_validate(e.payload)
    _need(e.actor == frame.author, "F2", "actor must be the frame author")
    mand = {c.discipline for c in frame.criteria if c.mandatory}
    _need(len(mand) <= N_ASSESSORS, "F2",
          f"{len(mand)} mandatory disciplines cannot be covered by {N_ASSESSORS} assessors")
    _need(len({c.id for c in frame.criteria}) == len(frame.criteria), "F2", "criterion ids must be unique")
    m.bump("major" if d.framings else "patch")
    d.frame, d.frame_hash, d.framings = frame, frame.frame_hash(), d.framings + 1
    d.state, d.aggregate = S.FRAMED, {}


def _check_votes(d: DQ, a: Assessment) -> None:
    frame = d.frame
    assert frame is not None
    crit_ids = {c.id for c in frame.criteria}
    _need(set(a.votes) == set(frame.options), "F2", "votes must cover exactly the frozen options")
    for opt, cells in a.votes.items():
        _need(set(cells) == crit_ids, "F2", f"option {opt}: votes must cover exactly the frozen criteria")
        for cid, cell in cells.items():
            _need(cell.verdict != Verdict.FAIL or bool(cell.evidence), "F3",
                  f"{opt}/{cid}: FAIL needs an evidence locator")
    _need(a.preferred is None or a.preferred in frame.options, "F4", "preferred must be a frozen option")


def _assessment(m: Matrix, e: Event) -> None:
    d = _dq(m, e)
    _need(d.state in {S.FRAMED, S.ASSESSING}, "F2", f"no assessments in state {d.state.value}")
    a = Assessment.model_validate(e.payload)
    frame = d.frame
    assert frame is not None
    _need(e.actor == a.assessor.id, "F4", "actor must be the assessor")
    _need(a.frame_hash == d.frame_hash, "F2", "assessment refers to a stale frame_hash")
    _need(a.assessor.id != frame.author, "F4", "the frame author may not assess")
    _need(a.blind_attestation, "F4", "assessor must attest blind submission")
    _need(a.assessor.discipline in {c.discipline for c in frame.criteria}, "F4",
          f"discipline {a.assessor.discipline} not used by any criterion")
    prior = list(d.assessments.values())
    _need(a.assessor.id not in d.assessments, "F4", "assessor already submitted")
    _need(all(p.assessor.discipline != a.assessor.discipline for p in prior), "F4", "disciplines must differ")
    _need(all(p.assessor.runtime_family != a.assessor.runtime_family for p in prior), "F4",
          "assessors must be independent (different model family or human)")
    _check_votes(d, a)
    if len(prior) == N_ASSESSORS - 1:
        covered = {p.assessor.discipline for p in prior} | {a.assessor.discipline}
        missing = {c.discipline for c in frame.criteria if c.mandatory} - covered
        _need(not missing, "F4", f"mandatory disciplines not covered: {sorted(missing)}")
    d.assessments[a.assessor.id] = a
    d.state = S.ASSESSING
    if len(d.assessments) == N_ASSESSORS:
        d.aggregate = aggregate(d)
        d.state = S(d.aggregate["result"])
    m.bump("patch")


def aggregate(d: DQ) -> dict[str, Any]:
    """Deterministic: veto (F3) -> blocked (F5) -> consensus/dissent (F4). No averages."""
    frame = d.frame
    assert frame is not None
    mand = [c.id for c in frame.criteria if c.mandatory]
    vetoed: dict[str, list[str]] = {}
    unknown: dict[str, list[str]] = {}
    for aid, a in sorted(d.assessments.items()):
        for opt in frame.options:
            for cid in mand:
                v = a.votes[opt][cid].verdict
                if v == Verdict.FAIL:
                    vetoed.setdefault(opt, []).append(f"{aid}:{cid}")
                elif v == Verdict.UNKNOWN:
                    unknown.setdefault(opt, []).append(f"{aid}:{cid}")
    surviving = [o for o in frame.options if o not in vetoed]
    blocking = {o: unknown[o] for o in surviving if o in unknown}
    prefs = {aid: a.preferred for aid, a in sorted(d.assessments.items())}
    out: dict[str, Any] = {"vetoed": vetoed, "surviving": surviving, "unknown": blocking,
                           "preferences": prefs}
    if not surviving:
        out["result"] = S.ALL_VETOED.value
    elif blocking:
        out["result"] = S.BLOCKED.value
    elif len(set(prefs.values())) == 1 and next(iter(prefs.values())) in surviving:
        out["result"], out["option"] = S.CONSENSUS.value, next(iter(prefs.values()))
    else:
        out["result"] = S.DISSENT.value
    return out


def _decided(m: Matrix, e: Event) -> None:
    d = _dq(m, e)
    _need(e.actor == DECIDER, "F6", f"only {DECIDER} decides")
    _need(d.state in {S.CONSENSUS, S.DISSENT}, "F6", f"cannot decide in state {d.state.value}")
    dec = Decision.model_validate(e.payload)
    _need(dec.by == e.actor, "F6", "decision.by must be the actor")
    _need(dec.option in d.aggregate["surviving"], "F3", "chosen option was vetoed")
    others = set(d.frame.options) - {dec.option} if d.frame else set()
    _need(set(dec.rejected) == others and all(r.strip() for r in dec.rejected.values()), "F6",
          "every other option needs a rejection reason")
    _need(bool(dec.verification.strip()), "F6", "verification reference required")
    d.decision = dec
    d.aggregate["overrides_consensus"] = (d.state == S.CONSENSUS and dec.option != d.aggregate.get("option"))
    d.state = S.DECIDED
    m.bump("minor")


def _verified(m: Matrix, e: Event) -> None:
    d = _dq(m, e)
    _need(d.state == S.DECIDED and d.decision is not None, "F9", "only DECIDED DQs can be verified")
    ref, passed = e.payload.get("ref"), e.payload.get("passed")
    _need(ref == d.decision.verification, "F9", "ref must match the decision's verification")
    _need(isinstance(passed, bool) and bool(e.payload.get("evidence")), "F9", "passed + evidence required")
    d.verification = {"ref": ref, "passed": passed, "evidence": e.payload["evidence"], "by": e.actor}
    if passed:
        d.state = S.VERIFIED
    m.bump("patch")


def _reopened(m: Matrix, e: Event) -> None:
    d = _dq(m, e)
    allowed = {DECIDER} | ({d.frame.author} if d.frame and d.state not in SETTLED else set())
    _need(e.actor in allowed, "F6", "reopen: decider, or frame author before a decision")
    _need(bool(e.payload.get("reason")), "F7", "reopen needs a reason")
    _invalidate(d, S.OPEN)
    for sub in m.descendants(d.dq_id):
        _invalidate(m.dqs[sub], S.STALE)
    m.bump("patch")


HANDLERS = {"GOAL_SET": _goal_set, "DQ_OPENED": _dq_opened, "DQ_FRAMED": _dq_framed,
            "ASSESSMENT_SUBMITTED": _assessment, "DECIDED": _decided,
            "VERIFIED": _verified, "REOPENED": _reopened}


def apply(m: Matrix, e: Event) -> None:
    _need(e.type == "GOAL_SET" or m.goal is not None, "F1", "set the goal G0 first")
    HANDLERS[e.type](m, e)


# --- log: load, verify, replay, append ---------------------------------------------

GENESIS = "0" * 64


def load_log(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def replay(records: list[dict[str, Any]]) -> Matrix:
    """Verify the hash chain and re-apply every event; any break raises RuleViolation."""
    m, prev = Matrix(), GENESIS
    for i, rec in enumerate(records):
        body = {k: v for k, v in rec.items() if k != "hash"}
        _need(rec.get("seq") == i, "LOG", f"record {i}: seq gap")
        _need(rec.get("prev_hash") == prev, "LOG", f"record {i}: broken hash chain")
        _need(_sha(body) == rec.get("hash"), "LOG", f"record {i}: content hash mismatch (tampered)")
        ev = Event.model_validate({k: rec[k] for k in ("type", "dq_id", "actor", "at", "payload")})
        try:
            apply(m, ev)
        except RuleViolation as exc:
            raise RuleViolation(f"record {i} ({ev.type} {ev.dq_id}): {exc}") from exc
        prev = rec["hash"]
    return m


def append(path: Path, event: Event) -> dict[str, Any]:
    """Validate against the replayed state, then write atomically (tmp -> replace)."""
    import copy
    records = load_log(path)
    m = replay(records)
    probe = copy.deepcopy(m)
    apply(probe, event)                      # raises -> nothing written
    rec = seal(event, records[-1]["hash"] if records else GENESIS, len(records))
    tmp = path.with_suffix(path.suffix + ".tmp")
    lines = [json.dumps(r, ensure_ascii=False, sort_keys=True) for r in records + [rec]]
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return rec


# --- view ----------------------------------------------------------------------------

def rows(m: Matrix) -> list[dict[str, Any]]:
    out = []
    for d in sorted(m.dqs.values(), key=lambda x: x.dq_id):
        row = {
            "dq_id": d.dq_id, "parent": d.parent, "question": d.question, "state": d.state.value,
            "frame_hash": (d.frame_hash or "")[:19],
            "assessors": [f"{a.assessor.id}/{a.assessor.discipline}->{a.preferred}"
                          for a in d.assessments.values()],
            "aggregate": d.aggregate.get("result", ""),
            "decision": d.decision.option if d.decision else "",
            "verification": d.decision.verification if d.decision else "",
        }
        row["row_hash"] = _sha(row)[:16]
        out.append(row)
    return out


def status(m: Matrix) -> dict[str, Any]:
    rs = rows(m)
    leaves = [d for d in m.dqs.values() if not m.children(d.dq_id)]
    open_items = [d.dq_id for d in m.dqs.values() if d.state in {S.STALE, S.BLOCKED, S.ALL_VETOED}]
    complete = bool(leaves) and all(d.state == S.VERIFIED for d in leaves) and not open_items
    return {
        "version": ".".join(map(str, m.version)),
        "goal": m.goal,
        "matrix_hash": _sha({"goal": m.goal, "rows": sorted(r["row_hash"] for r in rs)})[:16],
        "complete": complete,
        "attention": open_items,
        "rows": rs,
    }


def to_markdown(st: dict[str, Any]) -> str:
    head = (f"# Decision State Matrix v{st['version']} · hash {st['matrix_hash']} · "
            f"complete={st['complete']}\n\nG0: {st['goal']['text'] if st['goal'] else '-'}\n\n")
    cols = ["dq_id", "parent", "question", "state", "assessors", "aggregate", "decision", "row_hash"]
    lines = ["| " + " | ".join(cols) + " |", "|" + "---|" * len(cols)]
    for r in st["rows"]:
        cells = [", ".join(r[c]) if isinstance(r[c], list) else str(r[c]) for c in cols]
        lines.append("| " + " | ".join(x.replace("|", "\\|") for x in cells) + " |")
    att = f"\n\nAttention: {', '.join(st['attention'])}" if st["attention"] else ""
    return head + "\n".join(lines) + att + "\n"


# --- CLI -----------------------------------------------------------------------------

def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Versioned decision state matrix")
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("append")
    a.add_argument("log", type=Path)
    a.add_argument("event", type=Path, help="JSON file with one event")
    for name in ("view", "validate"):
        p = sub.add_parser(name)
        p.add_argument("log", type=Path)
        p.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    try:
        if args.cmd == "append":
            ev = Event.model_validate_json(args.event.read_text(encoding="utf-8"))
            rec = append(args.log, ev)
            print(json.dumps({"appended": rec["seq"], "hash": rec["hash"][:16]}))
            return 0
        st = status(replay(load_log(args.log)))
    except RuleViolation as exc:
        print(f"REJECTED {exc}", file=sys.stderr)
        return 1
    if args.cmd == "validate":
        print(json.dumps({"valid": True, "events": len(load_log(args.log)),
                          "version": st["version"], "matrix_hash": st["matrix_hash"]}))
    else:
        print(json.dumps(st, ensure_ascii=False, indent=1) if args.json else to_markdown(st))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
