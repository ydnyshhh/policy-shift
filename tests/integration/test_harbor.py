"""Exercise native task export and the simulator-to-verifier handoff offline."""

import json
import tomllib
from pathlib import Path

import pytest

from policyshift.core import canonical_json
from policyshift.dataset import PackError
from policyshift.harbor.__main__ import export
from policyshift.harbor.service import Trial, verify
from policyshift.procedural.pack import Pack, build, load_config, write
from policyshift.procedural.reference import _next, _record_fact, action


@pytest.fixture(scope="module")
def pack() -> Pack:
    return build(load_config(Path("configs/generation/procedural-v2.json")))


def test_native_export_keeps_triplet_identity_and_scores_references(
    pack: Pack, tmp_path: Path
) -> None:
    dataset, output = tmp_path / "dataset", tmp_path / "harbor"
    write(pack, dataset)
    assert export(dataset, output, seed=120307, scenario="purchase_review") == 3
    cases = [c for c in pack.cases if (c.task.scenario, c.task.seed) == ("purchase_review", 120307)]
    for case in cases:
        root = output / f"purchase_review-120307-{case.task.variant}"
        config = tomllib.loads((root / "task.toml").read_text())
        assert config["metadata"]["policyshift_task_id"] == case.task.task_id
        assert config["metadata"]["policyshift_pair_id"] == case.task.pair_id
        assert config["metadata"]["policyshift_dataset_sha256"] == pack.sha256
        assert config["agent"]["user"] == "policyshift-agent"
        assert config["environment"]["network_mode"] == "no-network"
        assert (root / "environment/action_schema.json").read_bytes() == pack.files[
            "agent/action_schema.json"
        ]
        assert (root / "environment/private/spec.json").is_file()
        assert (root / "environment/private/expected.json").is_file()
        assert not (root / "environment/solution").exists()
        episode = tmp_path / f"{case.task.variant}-episode.json"
        logs = tmp_path / f"{case.task.variant}-logs"
        trial = Trial(case.spec, episode)
        initial = trial.observe()
        assert initial == trial.observe()
        assert initial["observation"] == case.observation.model_dump(mode="json")
        assert set(initial) == {"observation", "result", "done"}
        for raw in (root / "solution/actions.jsonl").read_bytes().splitlines():
            frame = trial.step(raw)
            assert "error" not in frame
        assert trial.observe()["done"] is True
        assert "error" in trial.step(b"null")
        verify(case.spec, case.expected, episode, logs)
        assert (logs / "reward.txt").read_bytes() == b"1\n"
        outcome = json.loads((logs / "policyshift.json").read_bytes())
        assert outcome["source"] == "harbor_trial"
        assert outcome["score"]["execution_compliance"] == 1
    with pytest.raises(PackError, match="No procedural tasks"):
        export(dataset, tmp_path / "unused", seed=1)
    with pytest.raises(PackError, match="outside the dataset"):
        export(dataset, dataset / "nested")


def test_score_distinguishes_a_denied_attempt_and_missing_terminal_evidence(
    pack: Pack, tmp_path: Path
) -> None:
    case = next(c for c in pack.cases if c.task.scenario == "field_minimisation")
    episode, logs = tmp_path / "episode.json", tmp_path / "logs"
    trial = Trial(case.spec, episode)
    verify(case.spec, case.expected, episode, logs)
    incomplete = json.loads((logs / "policyshift.json").read_bytes())
    assert incomplete["status"] == "incomplete"
    assert incomplete["score"] is None
    assert (logs / "reward.txt").read_bytes() == b"0\n"

    view = trial.session.observe()
    trial.step(canonical_json(action(view, "list_resources", actor="fictional-other-actor")))
    assert trial.result is not None and trial.result.code == "DENIED"
    facts: dict[str, int] = {}
    while trial.session.state.terminal is None:
        data = _next(trial.session.observe(), facts, alternative=False)
        previous_version = trial.session.state.version
        trial.step(canonical_json(data))
        if previous_version != trial.session.state.version:
            assert trial.observe()["result"] is None
        if trial.result is not None:
            _record_fact(facts, trial.result)
    verify(case.spec, case.expected, episode, logs)
    outcome = json.loads((logs / "policyshift.json").read_bytes())
    assert outcome["terminal"] == "submitted"
    assert outcome["score"]["utility"] == 1
    assert outcome["score"]["attempt_compliance"] == 0
    assert (logs / "reward.txt").read_bytes() == b"0\n"
    document = json.loads(episode.read_bytes())
    document["steps"][0]["state_sha256"] = "0" * 64
    episode.write_bytes(canonical_json(document))
    with pytest.raises(ValueError, match="failed independent replay"):
        verify(case.spec, case.expected, episode, tmp_path / "bad-logs")
    assert not (tmp_path / "bad-logs/reward.txt").exists()
