from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from policyshift.dataset import PackError, _json_line
from policyshift.procedural.pack import build, load_config, pairs_for
from policyshift.procedural.spec import digest
from policyshift.research import studies
from policyshift.reviewer import procedural
from policyshift.reviewer.lifecycle import Assessment, Ratings, ReviewBinding, ReviewRecord

CONFIG = Path(__file__).resolve().parents[2] / "configs/generation/procedural-v2.json"


def test_curated_real_identities_include_four_complete_families():
    pack = build(load_config(CONFIG))
    selected = procedural._curate(pack.cases)
    assert len({case.task.task_id for case in selected}) == 12
    assert len({case.task.family for case in selected}) == 4
    assert len(pairs_for(selected)) == 4
    assert {(case.task.scenario, case.task.seed) for case in selected} == set(procedural.SELECTION)


def test_procedural_q14_gate_with_explicit_synthetic_assessments(tmp_path):
    pack = build(load_config(CONFIG))
    cases = procedural._curate(pack.cases)
    bindings = tuple(
        ReviewBinding(
            task_id=case.task.task_id,
            task_sha256=case.task.spec_sha256,
            pack_sha256=pack.sha256,
            evaluator_sha256="1" * 64,
            rubric_sha256="2" * 64,
            evidence_sha256="3" * 64,
        )
        for case in cases
    )
    evidence = procedural.Evidence(
        pack.sha256,
        pack.manifest.config,
        "4" * 64,
        bindings,
        tuple(case.task for case in cases),
        pairs_for(cases),
        {},
    )
    records = tmp_path / "synthetic-q14-fixture"
    procedural.prepare(evidence, records)
    draft, _ = procedural._assemble(evidence, records, False)
    assert draft.draft and {row.status for row in draft.samples} == {"review_pending"}
    with pytest.raises(PackError, match="review_pending"):
        procedural._assemble(evidence, records, True)
    assessment = Assessment(
        reviewer_id="synthetic-qa-fixture",
        reviewed_at=datetime(2026, 11, 29, tzinfo=UTC),
        ratings=Ratings(
            correctness=5,
            ground_truth=5,
            verifier=5,
            realism=5,
            instruction_clarity=5,
            difficulty=5,
            metadata=5,
        ),
        notes="Synthetic acceptance fixture. No actual manual review.",
        critical_failure=False,
        decision="accepted",
    )
    for binding in bindings:
        record = ReviewRecord(binding=binding, assessment=assessment)
        (records / f"{binding.task_id}.json").write_bytes(
            _json_line(record.model_dump(mode="json"))
        )
    approved, _ = procedural._assemble(evidence, records, True)
    assert not approved.draft and {row.status for row in approved.samples} == {"accepted"}
    first = bindings[0]
    stale = ReviewRecord(
        binding=first.model_copy(update={"evidence_sha256": "0" * 64}), assessment=assessment
    )
    (records / f"{first.task_id}.json").write_bytes(_json_line(stale.model_dump(mode="json")))
    with pytest.raises(PackError, match="stale"):
        procedural._assemble(evidence, records, True)


def _synthetic(study_id):
    study = studies.Study(
        study_id=study_id,
        source="synthetic_qa_fixture",
        plan_sha256="1" * 64,
        model="synthetic-model",
        upstream_model="synthetic-model",
        route="local",
        scenario="field_minimisation",
        worlds=1,
        assignments=1,
        settled_usd=Decimal(0),
        primary_metric="strict_reward",
        primary_value=0,
        comparisons=(),
        arms=(),
        limitations=("Synthetic review gate fixture.",),
    )
    return studies.Candidate(
        journal_sha256="2" * 64,
        summary_sha256="3" * 64,
        projection_sha256=digest(_json_line(study.model_dump(mode="json"))),
        study=study,
    )


def test_studies_are_approved_independently_and_bound_to_exact_aggregate(tmp_path, monkeypatch):
    monkeypatch.setattr(
        studies, "candidate", lambda dataset, qa, inputs: _synthetic(inputs.study_id)
    )
    inputs = []
    for study_id in studies.STUDY_IDS:
        candidate = _synthetic(study_id)
        path = tmp_path / f"{study_id}-fixture.json"
        record = studies.Approval(
            study_id=study_id,
            scope="policyshift-study-projection-1",
            decision="approved",
            reviewer_id="synthetic-qa-fixture",
            reviewed_at=datetime(2026, 11, 29, tzinfo=UTC),
            plan_sha256=candidate.study.plan_sha256,
            journal_sha256=candidate.journal_sha256,
            summary_sha256=candidate.summary_sha256,
            projection_sha256=candidate.projection_sha256,
        )
        path.write_bytes(_json_line(record.model_dump(mode="json")))
        inputs.append((studies.Input(study_id, tmp_path, tmp_path), path))
    assert [row.status for row in studies.project(tmp_path, tmp_path, ())] == ["review_pending"] * 2
    assert [row.status for row in studies.project(tmp_path, tmp_path, tuple(inputs[:1]))] == [
        "approved",
        "review_pending",
    ]
    both = studies.project(tmp_path, tmp_path, tuple(inputs))
    assert [row.study_id for row in both] == ["M14", "M14.2"]
    assert all(
        isinstance(row, studies.Approved) and row.study.source == "synthetic_qa_fixture"
        for row in both
    )
    with pytest.raises(PackError, match="does not bind"):
        studies.project(tmp_path, tmp_path, ((inputs[0][0], inputs[1][1]),))
    with pytest.raises(PackError, match="Duplicate"):
        studies.project(tmp_path, tmp_path, (inputs[0], inputs[0]))
