from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from nexus_tools import decision_matrix as dm
from nexus_tools.decision_matrix import Event, RuleViolation

T = "2026-12-07T00:00:00Z"
CRITERIA = [
    {"id": "c1", "text": "auditable", "discipline": "audit"},
    {"id": "c2", "text": "maintainable", "discipline": "software"},
    {"id": "c3", "text": "engineering fit", "discipline": "structural"},
]
ASSESSORS = [("ID07", "software", "deepseek"), ("ID04", "audit", "gemini"),
             ("HUM1", "structural", "human:reviewer")]


def ev(type_: str, dq: str = "G0", actor: str = "ID01", **payload: Any) -> Event:
    return Event(type=type_, dq_id=dq, actor=actor, at=T, payload=payload)


def votes(spec: dict[str, str], ev_: str = "doc#p1") -> dict[str, Any]:
    """spec: option -> verdict for all criteria."""
    return {o: {c["id"]: {"verdict": v, "evidence": ev_ if v == "FAIL" else None} for c in CRITERIA}
            for o, v in spec.items()}


def assessment(log: Path, dq: str, who: tuple[str, str, str], spec: dict[str, str],
               preferred: str, frame_hash: str | None = None) -> dict[str, Any]:
    fh = frame_hash or dm.replay(dm.load_log(log)).dqs[dq].frame_hash
    return dm.append(log, ev("ASSESSMENT_SUBMITTED", dq, who[0],
                             assessor={"id": who[0], "discipline": who[1], "runtime_family": who[2]},
                             frame_hash=fh, blind_attestation=True,
                             votes=votes(spec), preferred=preferred))


def framed(tmp_path: Path, options: tuple[str, ...] = ("A", "B")) -> Path:
    log = tmp_path / "dm.jsonl"
    dm.append(log, ev("GOAL_SET", text="auditable AEC knowledge system"))
    dm.append(log, ev("DQ_OPENED", "DQ-01", question="registry format?", parent="G0"))
    dm.append(log, ev("DQ_FRAMED", "DQ-01", "ID06", author="ID06", options=list(options),
                      criteria=CRITERIA))
    return log


def state(log: Path, dq: str = "DQ-01") -> dm.DQ:
    return dm.replay(dm.load_log(log)).dqs[dq]


def test_happy_path_consensus_decide_verify_complete(tmp_path: Path) -> None:
    log = framed(tmp_path)
    for who in ASSESSORS:
        assessment(log, "DQ-01", who, {"A": "PASS", "B": "RISK"}, "A")
    assert state(log).state == dm.S.CONSENSUS and state(log).aggregate["option"] == "A"
    dm.append(log, ev("DECIDED", "DQ-01", by="ID01", option="A", rejected={"B": "higher risk"},
                      verification="test://replay"))
    dm.append(log, ev("VERIFIED", "DQ-01", "ID06", ref="test://replay", passed=True, evidence="CI#1"))
    st = dm.status(dm.replay(dm.load_log(log)))
    assert st["complete"] is True and st["version"] == "1.2.1"  # 1.0.0 goal, 1.1.0 DQ, +4 patch, 1.2.0 decide, 1.2.1 verify


def test_veto_needs_evidence_and_removes_option(tmp_path: Path) -> None:
    log = framed(tmp_path)
    bad = votes({"A": "PASS", "B": "FAIL"})
    bad["B"]["c1"]["evidence"] = None
    with pytest.raises(RuleViolation, match="F3"):
        dm.append(log, ev("ASSESSMENT_SUBMITTED", "DQ-01", "ID07",
                          assessor={"id": "ID07", "discipline": "software", "runtime_family": "x"},
                          frame_hash=state(log).frame_hash, blind_attestation=True, votes=bad))
    for who in ASSESSORS:
        assessment(log, "DQ-01", who, {"A": "PASS", "B": "FAIL" if who[0] == "ID04" else "PASS"}, "B")
    agg = state(log).aggregate
    assert agg["surviving"] == ["A"] and agg["result"] == "DISSENT"   # prefs point at vetoed B
    with pytest.raises(RuleViolation, match="F3"):
        dm.append(log, ev("DECIDED", "DQ-01", by="ID01", option="B", rejected={"A": "x"},
                          verification="t"))


@pytest.mark.parametrize("who,match", [
    (("ID06", "software", "claude"), "author"),
    (("ID09", "software", "other"), "disciplines must differ"),
    (("ID09", "structural", "deepseek"), "independent"),
    (("ID09", "marketing", "other"), "not used by any criterion"),
])
def test_assessor_selection_rules(tmp_path: Path, who: tuple[str, str, str], match: str) -> None:
    log = framed(tmp_path)
    assessment(log, "DQ-01", ASSESSORS[0], {"A": "PASS", "B": "PASS"}, "A")
    with pytest.raises(RuleViolation, match=match):
        assessment(log, "DQ-01", who, {"A": "PASS", "B": "PASS"}, "A")


def test_stale_frame_hash_and_frozen_frame(tmp_path: Path) -> None:
    log = framed(tmp_path)
    with pytest.raises(RuleViolation, match="stale frame_hash"):
        assessment(log, "DQ-01", ASSESSORS[0], {"A": "PASS", "B": "PASS"}, "A", frame_hash="sha256:x")
    assessment(log, "DQ-01", ASSESSORS[0], {"A": "PASS", "B": "PASS"}, "A")
    with pytest.raises(RuleViolation, match="F2"):
        dm.append(log, ev("DQ_FRAMED", "DQ-01", "ID06", author="ID06", options=["A", "C"],
                          criteria=CRITERIA))


def test_unknown_blocks_and_all_vetoed(tmp_path: Path) -> None:
    log = framed(tmp_path)
    for who in ASSESSORS:
        assessment(log, "DQ-01", who, {"A": "UNKNOWN" if who[0] == "HUM1" else "PASS", "B": "FAIL"}, "A")
    assert state(log).state == dm.S.BLOCKED
    log2 = framed(tmp_path / "b") if (tmp_path / "b").mkdir() is None else None
    assert log2 is not None
    for who in ASSESSORS:
        assessment(log2, "DQ-01", who, {"A": "FAIL", "B": "FAIL"}, "A")
    assert state(log2).state == dm.S.ALL_VETOED


def test_only_decider_and_rejection_reasons(tmp_path: Path) -> None:
    log = framed(tmp_path)
    for who, pref in zip(ASSESSORS, "ABA"):
        assessment(log, "DQ-01", who, {"A": "PASS", "B": "PASS"}, pref)
    assert state(log).state == dm.S.DISSENT
    with pytest.raises(RuleViolation, match="only ID01"):
        dm.append(log, ev("DECIDED", "DQ-01", "ID02", by="ID02", option="A", rejected={"B": "x"},
                          verification="t"))
    with pytest.raises(RuleViolation, match="rejection reason"):
        dm.append(log, ev("DECIDED", "DQ-01", by="ID01", option="A", rejected={}, verification="t"))


def _decide(log: Path, dq: str) -> None:
    for who in ASSESSORS:
        assessment(log, dq, who, {"A": "PASS", "B": "PASS"}, "A")
    dm.append(log, ev("DECIDED", dq, by="ID01", option="A", rejected={"B": "x"}, verification="t"))


def test_reopen_cascades_stale_and_reframe_is_major(tmp_path: Path) -> None:
    log = framed(tmp_path)
    _decide(log, "DQ-01")
    dm.append(log, ev("DQ_OPENED", "DQ-02", question="sub?", parent="DQ-01"))
    dm.append(log, ev("DQ_FRAMED", "DQ-02", "ID06", author="ID06", options=["A", "B"], criteria=CRITERIA))
    dm.append(log, ev("REOPENED", "DQ-01", reason="new evidence"))
    m = dm.replay(dm.load_log(log))
    assert m.dqs["DQ-01"].state == dm.S.OPEN and m.dqs["DQ-02"].state == dm.S.STALE
    with pytest.raises(RuleViolation, match="not settled"):
        dm.append(log, ev("DQ_FRAMED", "DQ-02", "ID06", author="ID06", options=["A", "B"], criteria=CRITERIA))
    major = m.version[0]
    dm.append(log, ev("DQ_FRAMED", "DQ-01", "ID06", author="ID06", options=["A", "B", "C"], criteria=CRITERIA))
    assert dm.replay(dm.load_log(log)).version[0] == major + 1
    assert dm.status(dm.replay(dm.load_log(log)))["complete"] is False


def test_tamper_detection_and_atomic_reject(tmp_path: Path) -> None:
    log = framed(tmp_path)
    before = log.read_bytes()
    with pytest.raises(RuleViolation):
        dm.append(log, ev("DECIDED", "DQ-01", by="ID01", option="A", rejected={"B": "x"}, verification="t"))
    assert log.read_bytes() == before                      # rejected event not written
    lines = log.read_text().splitlines()
    rec = json.loads(lines[1]); rec["payload"]["question"] = "changed"
    log.write_text("\n".join([lines[0], json.dumps(rec), *lines[2:]]) + "\n")
    with pytest.raises(RuleViolation, match="tampered"):
        dm.replay(dm.load_log(log))


def test_replay_is_deterministic_and_cli(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    log = framed(tmp_path)
    h1 = dm.status(dm.replay(dm.load_log(log)))["matrix_hash"]
    h2 = dm.status(dm.replay(dm.load_log(log)))["matrix_hash"]
    assert h1 == h2
    assert dm.main(["validate", str(log)]) == 0
    evf = tmp_path / "e.json"
    evf.write_text(ev("DECIDED", "DQ-01", by="ID01", option="A", rejected={"B": "x"},
                      verification="t").model_dump_json())
    assert dm.main(["append", str(log), str(evf)]) == 1
    assert "REJECTED" in capsys.readouterr().err
