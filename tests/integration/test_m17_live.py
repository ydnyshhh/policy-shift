"""Qualify the exact Phase A launcher through an in-process HTTP fixture."""

import json
import sqlite3
from decimal import Decimal
from importlib import import_module
from pathlib import Path

import pytest

from policyshift.dataset import PackError
from policyshift.m17.plan import build_plan, encode
from policyshift.m17_live.collection import collect, verify_run
from policyshift.m17_live.preflight import LiveClient, preflight
from policyshift.procedural.pack import build, load_config
from policyshift.procedural.qa import Summary
from policyshift.procedural.spec import digest
from policyshift.smoke.collector import CollectionBlocked
from policyshift.smoke.kimi_transport import ProviderHTTPFailure
from policyshift.study.harness import Input, synthetic_reply
from policyshift.study_live.settlement import Generation, Meter

ROOT = Path(__file__).resolve().parents[2]
GATE = import_module("policyshift.m17_live.preflight")


@pytest.fixture(scope="module")
def inputs():
    pack = build(load_config(ROOT / "configs/generation/procedural-v2.json"))
    route = (ROOT / "configs/experiments/m17-wafer-historical.json").read_bytes()
    qa = Summary(
        dataset_sha256=pack.sha256,
        qa_revision="1" * 64,
        tasks=120,
        pairs=40,
        status="passed",
        counts={"passed": 1560},
        by_gate={},
        artifacts=(),
    )
    plan = build_plan(pack, qa, "2" * 64, route)
    return plan, {case.task.task_id: case for case in pack.cases}


class SyntheticHTTP(LiveClient):
    source = "synthetic_qa_fixture"

    def __init__(self, plan, fault=""):
        self.plan = plan
        self.fault = fault
        self.now = 0.0
        self.requests = 0
        self.usage = 0
        self.delayed = set()
        self.control_ids = tuple(f"gen-m17-control-{n}" for n in (1, 2, 3))
        self.controls = tuple(
            Generation(
                meter=Meter(
                    generation=name, prompt=1000, completion=10, cost_usd=Decimal("0.000100")
                ),
                model=plan.route.upstream_model,
                provider="Wafer",
                is_byok=False,
            )
            for name in self.control_ids
        )

    def wait(self, delay):
        self.now += delay

    def _request(self, path, *, body=None, authenticated=True):
        route, settings = self.plan.route, self.plan.settings
        if path.endswith("/endpoints"):
            assert not authenticated and body is None
            prices = route.pricing_usd_per_token.copy()
            if self.fault == "pricing":
                prices["input_cache_write"] = "0.00001"
            return {
                "data": {
                    "id": route.model,
                    "endpoints": [
                        {
                            "tag": route.provider_slug,
                            "name": f"Wafer | {route.upstream_model}",
                            "provider_name": "Wafer",
                            "status": 0,
                            "context_length": route.context_tokens,
                            "max_completion_tokens": route.endpoint_completion_limit,
                            "pricing": prices,
                            "supported_parameters": [
                                "temperature",
                                "top_p",
                                "max_tokens",
                                "reasoning",
                                "response_format",
                                "structured_outputs",
                            ],
                        }
                    ],
                }
            }
        if path == "/endpoints/zdr":
            assert not authenticated and body is None
            return {
                "data": [
                    {
                        "tag": route.provider_slug,
                        "model_id": route.model,
                        "name": f"Wafer | {route.upstream_model}",
                    }
                ]
            }
        if path == "/key":
            usage = self.usage
            if self.fault == "drift" and self.requests:
                usage += 1
            return {
                "data": {
                    "is_management_key": False,
                    "limit_reset": None,
                    "include_byok_in_limit": False,
                    "limit": 5 if self.fault != "key" else 4,
                    "limit_remaining": (5 if self.fault != "key" else 4) - Decimal(usage) / 10000,
                    "usage": Decimal(usage) / 10000,
                    "byok_usage": 0,
                }
            }
        if path == "/credits":
            return {
                "data": {
                    "total_credits": 4 if self.fault == "credit" else 8,
                    "total_usage": Decimal(self.usage) / 10000,
                }
            }
        if path.startswith("/generation?id="):
            identity = path.split("=", 1)[1]
            control = identity in self.control_ids
            if self.fault == "pending" and not control:
                raise ProviderHTTPFailure(404, {"status": 404, "retry_after_seconds": 120})
            if self.fault == "delay" and not control and identity not in self.delayed:
                self.delayed.add(identity)
                raise ProviderHTTPFailure(404, {"status": 404})
            mismatched = self.fault == "receipt" and not control
            return {
                "data": {
                    "id": identity,
                    "model": route.upstream_model,
                    "provider_name": "Wafer",
                    "is_byok": False,
                    "native_tokens_prompt": 999 if mismatched else 1000,
                    "native_tokens_completion": 10,
                    "total_cost": "0.000100",
                    "usage": "0.000100",
                }
            }
        assert path == "/chat/completions" and body is not None and authenticated
        self.requests += 1
        if self.fault == "timeout":
            raise CollectionBlocked("provider_timeout")
        request = json.loads(body)
        assert (
            request["model"] == route.model
            and request["max_tokens"] == settings.max_completion_tokens
        )
        assert request["provider"]["only"] == ["wafer/us"] and request["provider"]["zdr"]
        assert not request["provider"]["allow_fallbacks"]
        self.usage += 1
        payload = Input.model_validate_json(request["messages"][1]["content"])
        return {
            "model": route.model,
            "provider": "Wafer",
            "id": f"gen-m17-test-{self.requests}",
            "choices": [
                {"finish_reason": "stop", "message": {"content": synthetic_reply(payload)}}
            ],
            "usage": {
                "prompt_tokens": 1000,
                "completion_tokens": 10,
                "total_tokens": 1010,
                "cost": "0.000100",
                "is_byok": False,
            },
        }


@pytest.fixture
def runner(inputs, tmp_path, monkeypatch):
    plan, _ = inputs
    packet = tmp_path / "approval-fixture.json"
    packet.write_bytes(b'{"synthetic_only":true}\n')
    monkeypatch.setattr(GATE, "PLAN_SHA", plan.sha256)
    monkeypatch.setattr(GATE, "PACKET", packet)
    monkeypatch.setattr(GATE, "_read", lambda path: packet.read_bytes())
    # Keep the exact production digest check in normal execution.
    actual_digest = GATE.digest
    monkeypatch.setattr(
        GATE,
        "digest",
        lambda raw: GATE.PACKET_SHA if raw == packet.read_bytes() else actual_digest(raw),
    )

    def create(fault):
        client = SyntheticHTTP(plan, fault)
        monkeypatch.setattr(GATE, "historical_controls", lambda path: client.controls)
        monkeypatch.setattr(GATE, "sleep", client.wait)
        monkeypatch.setattr(GATE, "monotonic", lambda: client.now)
        return client

    return create


def test_full_phase_a_launcher_and_read_only_replay(inputs, runner, tmp_path):
    plan, cases = inputs
    client = runner("delay")
    start = preflight(plan, client)
    assert client.requests == 0
    root = tmp_path / "run"
    collect(plan, cases, root, client, start, clock=lambda: client.now, pause=client.wait)
    report = verify_run(plan, cases, root)
    assert report.source == "synthetic_qa_fixture"
    assert report.ending.reason == "complete" and report.account_reconciled
    assert report.dispatch_markers == report.logical_actions == client.requests == 567
    assert report.settled_usd == report.last_account_reconciled_usd
    assert report.held_usd == 0 and all(row.score.reward == 1 for row in report.trace)
    assert len(report.trace) == 24
    assert encode(report) == encode(verify_run(plan, cases, root))
    assert client.requests == 567
    with pytest.raises(FileExistsError):
        other = runner("")
        collect(plan, cases, root, other, preflight(plan, other))
    journal = root / "journal.sqlite3"
    before = digest(journal.read_bytes())
    with sqlite3.connect(journal) as conn:
        row = json.loads(conn.execute("SELECT body FROM turn WHERE physical=1").fetchone()[0])
        row["request_bytes"] += 1
        conn.execute("UPDATE turn SET body=? WHERE physical=1", (json.dumps(row).encode(),))
    assert digest(journal.read_bytes()) != before
    with pytest.raises(PackError):
        verify_run(plan, cases, root)


@pytest.mark.parametrize("fault", ["pricing", "credit", "key"])
def test_preflight_failures_never_post(inputs, runner, fault):
    plan, _ = inputs
    client = runner(fault)
    with pytest.raises(CollectionBlocked):
        preflight(plan, client)
    assert client.requests == 0


@pytest.mark.parametrize(
    ("fault", "steps", "held"),
    [
        ("timeout", 0, True),
        ("pending", 0, True),
        ("receipt", 0, True),
        ("drift", 1, False),
    ],
)
def test_settlement_failures_stop_without_retry(inputs, runner, tmp_path, fault, steps, held):
    plan, cases = inputs
    client = runner(fault)
    evidence = preflight(plan, client)
    root = tmp_path / "stopped"
    collect(plan, cases, root, client, evidence, clock=lambda: client.now, pause=client.wait)
    report = verify_run(plan, cases, root)
    assert report.dispatch_markers == client.requests == 1
    assert report.logical_actions == steps and bool(report.held_usd) is held
    assert not report.account_reconciled and report.trace[0].score is None
    assert all(row.status == "not_run" for row in report.trace[1:])
