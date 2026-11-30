"""Qualify the exact Phase A launcher through an in-process HTTP fixture."""

import json
import sqlite3
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from importlib import import_module
from pathlib import Path
from threading import Event

import pytest

from policyshift.dataset import PackError
from policyshift.m17.journal import Driver, Receipt
from policyshift.m17.phase_b.scope import select
from policyshift.m17.plan import build_plan, encode
from policyshift.m17_live import (
    dedicated,
    request51,
    request56,
    request56_attributed,
    request169,
    request199,
    request215,
    request233,
    request234,
)
from policyshift.m17_live.collection import (
    Launch,
    Turn,
    _fits,
    _initial_replay,
    collect,
    verify_run,
)
from policyshift.m17_live.continuation import (
    BillingSample,
    Proof,
    _checked,
    collect_linked,
    fresh_checks,
    main,
    recover,
    verify_link,
)
from policyshift.m17_live.phase_b import runner as phase_b
from policyshift.m17_live.phase_b.deferred import runner as phase_b_deferred
from policyshift.m17_live.phase_b.deferred.restart import runner as phase_b_restart
from policyshift.m17_live.phase_b.linked import runner as phase_b_linked
from policyshift.m17_live.phase_b.linked.replacement import runner as phase_b_replacement
from policyshift.m17_live.preflight import (
    Billing,
    LiveClient,
    LookupEvent,
    preflight,
)
from policyshift.m17_live.request11_resume import Row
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
        self.remaining_offset = lambda _: Decimal(0)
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
            billed_usage = Decimal(usage) / 10000
            if self.fault == "key_usage56" and self.requests >= 56:
                billed_usage += Decimal("0.000000001")
            limit = 5 if self.fault != "key" else 4
            return {
                "data": {
                    "is_management_key": False,
                    "limit_reset": None,
                    "include_byok_in_limit": False,
                    "limit": limit,
                    "limit_remaining": limit - billed_usage + self.remaining_offset(self.requests),
                    "usage": billed_usage,
                    "byok_usage": 0,
                }
            }
        if path == "/credits":
            billed_usage = Decimal(self.usage) / 10000
            if self.fault == "account_usage56" and self.requests >= 56:
                billed_usage += Decimal("0.000000001")
            return {
                "data": {
                    "total_credits": 4 if self.fault == "credit" else 8,
                    "total_usage": billed_usage,
                }
            }
        if path.startswith("/generation?id="):
            identity = path.split("=", 1)[1]
            control = identity in self.control_ids
            if (
                self.fault == "pending"
                or self.fault == f"pending{identity.removeprefix('gen-m17-test-')}"
            ) and not control:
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
                    "cancelled": self.fault == "cancelled50" and identity == "gen-m17-test-50",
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
            "id": "gen-m17-test-" + self.fault.removeprefix("duplicate")
            if self.fault in ("duplicate9", "duplicate50")
            else f"gen-m17-test-{self.requests}",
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


@pytest.fixture
def isolated_keys(inputs, runner, monkeypatch):
    plan, _ = inputs
    inference = runner("delay")
    history = SyntheticHTTP(plan)
    history.usage = 20
    reconciled = history.billing()
    monkeypatch.setattr(dedicated, "historical_controls", lambda path: history.controls)
    anchor = Receipt(generation=history.controls[0])
    key_usage = [0, history.usage]
    key_limits = [5, 50]
    workspaces = ["original-workspace", "original-workspace"]
    labels = ["isolated", "shared"]
    external_usd = [Decimal(0)]
    calls = []

    def configure(client, slot):
        original = client._request

        def request(path, *, body=None, authenticated=True):
            calls.append((slot, path))
            if slot == 1 and body is not None:
                pytest.fail("The historical key received a model POST.")
            reply = original(path, body=body, authenticated=authenticated)
            if path == "/key":
                data = reply["data"]
                usage = Decimal(key_usage[slot] + (inference.usage if slot == 0 else 0)) / 10000
                data.update(
                    label=labels[slot],
                    workspace_id=workspaces[slot],
                    organization_id=None,
                    is_provisioning_key=False,
                    usage=usage,
                    limit=key_limits[slot],
                    limit_remaining=key_limits[slot]
                    - usage
                    + client.remaining_offset(client.requests),
                )
            if path == "/credits":
                assert slot == 1
                reply["data"]["total_usage"] += Decimal(inference.usage) / 10000 + external_usd[0]
            if path.startswith("/generation?id="):
                assert (path.split("=", 1)[1] in history.control_ids) == (slot == 1)
            return reply

        monkeypatch.setattr(client, "_request", request)

    configure(inference, 0)
    configure(history, 1)
    return (
        inference,
        history,
        reconciled,
        anchor,
        key_usage,
        key_limits,
        workspaces,
        calls,
        external_usd,
    )


@pytest.fixture
def phase_b_study(inputs, isolated_keys, monkeypatch):
    parent, cases = inputs
    inference, history, _, anchor, usages, limits, _, _, _ = isolated_keys
    limits[0] = 15
    usages[0] = 10
    original = history._request

    def history_with_funds(path, *, body=None, authenticated=True):
        reply = original(path, body=body, authenticated=authenticated)
        if path == "/credits":
            reply["data"]["total_credits"] = 20
        return reply

    monkeypatch.setattr(history, "_request", history_with_funds)
    monkeypatch.setattr(phase_b, "historical_controls", lambda _: history.controls)
    plan = select(parent, cases).execution
    first = plan.ordered[0]
    body = Driver.start(cases[first.task_id], "1" * 64, first.assignment_id).request(plan)
    study = phase_b.Study(
        plan,
        cases,
        "2" * 64,
        "3" * 64,
        digest(body),
        anchor.generation,
        Decimal("0.001"),
        frozenset({anchor.generation.meter.generation}),
    )
    return study, inference, history, limits


def test_phase_b_live_contract_completes_all_48_offline(phase_b_study, tmp_path):
    study, inference, history, _ = phase_b_study

    def clock():
        return inference.now

    offer, transport = phase_b.preflight(
        study, inference, history, clock=clock, pause=inference.wait
    )
    target = tmp_path / "phase-b"
    phase_b.collect(study, target, offer, transport, clock=clock, pause=inference.wait)
    original = (target / "journal.sqlite3").read_bytes()
    report = phase_b.verify(study, target)
    entries = [entry for row in report.trace for entry in row.entries]
    assert report.ending.reason == "complete" and report.account_reconciled
    assert report.source == "synthetic_qa_fixture" and report.review_status == "review_pending"
    assert len(report.trace) == 48 and all(
        row.score and row.score.reward == 1 for row in report.trace
    )
    assert report.dispatch_markers == report.logical_actions == inference.requests == 1269
    assert [entry.physical for entry in entries] == list(range(568, 1837))
    assert entries[0].request_sha256 == study.first_body_sha256
    assert report.phase_b_settled_usd == Decimal("0.126900")
    assert report.cumulative_settled_usd == Decimal("3.038744172")
    assert (target / "journal.sqlite3").read_bytes() == original
    with pytest.raises(FileExistsError):
        phase_b.collect(study, target, offer, transport, clock=clock, pause=inference.wait)
    with sqlite3.connect(target / "journal.sqlite3") as db:
        db.execute("DELETE FROM turn WHERE physical=568")
    with pytest.raises(PackError, match="scope or budget"):
        phase_b.verify(study, target)


def test_phase_b_low_key_headroom_and_late_missing_receipt(phase_b_study, tmp_path):
    study, inference, history, limits = phase_b_study

    def clock():
        return inference.now

    limits[0] = 10
    with pytest.raises(CollectionBlocked, match="headroom_below_approved_cap"):
        phase_b.preflight(study, inference, history, clock=clock, pause=inference.wait)
    assert inference.requests == 0
    limits[0] = 15
    inference.fault = "pending"
    offer, transport = phase_b.preflight(
        study, inference, history, clock=clock, pause=inference.wait
    )
    phase_b.collect(
        study, tmp_path / "pending", offer, transport, clock=clock, pause=inference.wait
    )
    report = phase_b.verify(study, tmp_path / "pending")
    assert report.ending.reason == "generation_settlement_unavailable"
    assert report.dispatch_markers == inference.requests == 1
    assert report.logical_actions == 0 and report.held_usd == Decimal("0.309068")
    assert report.trace[0].status == "provider_failed"
    assert all(row.status == "not_run" for row in report.trace[1:])
    edge = phase_b.REMAINING - offer.reserve_per_request_usd
    assert phase_b._room(offer, edge) and not phase_b._room(offer, edge + Decimal("0.000000001"))


@pytest.fixture
def phase_b_original_stop(phase_b_study, isolated_keys, tmp_path):
    study, inference, history, _ = phase_b_study
    outside = isolated_keys[-1]

    def clock():
        return inference.now

    def drift_on_turn_17(delay):
        inference.wait(delay)
        if inference.requests == 17:
            outside[0] = Decimal("0.010677600")

    offer, transport = phase_b.preflight(
        study, inference, history, clock=clock, pause=inference.wait
    )
    original = tmp_path / "original"
    phase_b.collect(study, original, offer, transport, clock=clock, pause=drift_on_turn_17)
    report = phase_b.verify(study, original)
    assert report.ending.reason == phase_b_linked.PREFIX_STOP and report.logical_actions == 17
    summary = encode(report)
    (original / "summary.json").write_bytes(summary)
    _, meta, rows = phase_b._read_segment(original)
    run = phase_b._bind_launch(study, phase_b.Offer.model_validate_json(meta["preflight"]))
    state, _ = phase_b._scan(study, run, rows)
    row = study.plan.ordered[state.position]
    worker = phase_b._worker(state, study.cases, run, row)
    body = worker.request(study.plan)
    cursor = phase_b_linked.Cursor(
        conditions=(),
        prior_journal_sha256=report.journal_sha256,
        prior_summary_sha256=digest(summary),
        post_stop_billing_sha256="4" * 64,
        unchanged_plan_sha256=study.plan.sha256,
        unchanged_scope_sha256=study.scope_sha256,
        assignment_id=row.assignment_id,
        applied_prefix=17,
        next_physical=585,
        next_logical=18,
        first_new_request_bytes=len(body),
        first_new_request_sha256=digest(body),
        outstanding_hold_usd=Decimal(0),
        cumulative_cap_usd=Decimal(15),
        cumulative_settled_usd=report.cumulative_settled_usd,
        remaining_cumulative_usd=Decimal(15) - report.cumulative_settled_usd,
    )
    return study, original, cursor, inference, history, clock, outside


def test_linked_phase_b_completes_all_48_and_keeps_shared_activity_separate(
    phase_b_original_stop,
    tmp_path,
):
    study, original, cursor, inference, history, clock, outside = phase_b_original_stop
    sha = digest(encode(cursor))
    prefix = phase_b_linked.bind(study, original, cursor, sha)
    before = {path: path.read_bytes() for path in original.iterdir()}
    offer, transport = phase_b_linked.preflight(
        prefix,
        inference,
        history,
        clock=clock,
        pause=inference.wait,
    )

    def wait_with_outside_usage(delay):
        inference.wait(delay)
        if inference.requests >= 18:
            outside[0] = Decimal("0.022")

    target = tmp_path / "linked"
    phase_b_linked.collect(
        prefix,
        target,
        offer,
        transport,
        clock=clock,
        pause=wait_with_outside_usage,
    )
    replay = phase_b_linked.verify(phase_b_linked.bind(study, original, cursor, sha), target)
    assert replay.ending.reason == "complete" and replay.account_reconciled
    assert replay.applied_prefix == 17 and replay.phase_b_logical_actions == 1269
    assert replay.suffix_dispatches == 1252 and inference.requests == 1269
    assert [x.physical for row in replay.trace for x in row.entries] == list(range(568, 1837))
    assert all(row.score and row.score.reward == 1 for row in replay.trace)
    assert replay.phase_b_settled_usd == Decimal("0.1269")
    assert replay.preflight_outside_account_usd == Decimal("0.010677600")
    assert replay.suffix_outside_account_at_least_usd == Decimal("0.011322400")
    assert before == {path: path.read_bytes() for path in original.iterdir()}
    with pytest.raises(FileExistsError):
        phase_b_linked.collect(prefix, target, offer, transport, clock=clock, pause=inference.wait)
    with sqlite3.connect(target / "journal.sqlite3") as db:
        db.execute("DELETE FROM turn WHERE physical=585")
    with pytest.raises(PackError, match="scope or funding"):
        phase_b_linked.verify(phase_b_linked.bind(study, original, cursor, sha), target)


def test_linked_phase_b_blocks_unstable_preflight_and_keeps_new_hold(
    phase_b_original_stop,
    tmp_path,
):
    study, original, cursor, inference, history, clock, outside = phase_b_original_stop
    sha = digest(encode(cursor))
    prefix = phase_b_linked.bind(study, original, cursor, sha)

    def unstable(delay):
        inference.wait(delay)
        outside[0] += Decimal("0.001")

    with pytest.raises(CollectionBlocked, match="stable_billing"):
        phase_b_linked.preflight(prefix, inference, history, clock=clock, pause=unstable)
    assert inference.requests == 17
    with pytest.raises(PackError, match="approved first resumed request"):
        phase_b_linked.bind(
            study,
            original,
            cursor.model_copy(update={"first_new_request_sha256": "f" * 64}),
            sha,
        )
    offer, transport = phase_b_linked.preflight(
        prefix,
        inference,
        history,
        clock=clock,
        pause=inference.wait,
    )
    before = phase_b_linked._offer(prefix, offer)
    edge = cursor.remaining_cumulative_usd - study.plan.historical_request_reserve_usd
    assert phase_b_linked._room(prefix, before, phase_b_linked.Ledger(suffix=edge))
    assert not phase_b_linked._room(
        prefix,
        before,
        phase_b_linked.Ledger(suffix=edge + Decimal("0.000000001")),
    )
    inference.fault = "pending"
    root = tmp_path / "held"
    phase_b_linked.collect(prefix, root, offer, transport, clock=clock, pause=inference.wait)
    report = phase_b_linked.verify(phase_b_linked.bind(study, original, cursor, sha), root)
    assert report.ending.reason == "generation_settlement_unavailable"
    assert report.suffix_dispatches == 1 and report.phase_b_logical_actions == 17
    assert report.held_usd == Decimal("0.309068") and report.suffix_settled_usd == 0


def test_phase_b_cancelled_replacement_preserves_30_actions_and_completes(
    phase_b_original_stop,
    tmp_path,
    monkeypatch,
):
    study, original, cursor, inference, history, clock, _ = phase_b_original_stop
    sha = digest(encode(cursor))
    parent = tmp_path / "timed-out"
    earlier = inference._request
    cancellation_reported = [False]
    created = datetime(2026, 11, 30, 7, 17, tzinfo=UTC)
    cancelled_generation = "gen-m17-test-31"
    upstream_request = "req-1796023020-fixture"

    def dispatch_with_timeout(path, *, body=None, authenticated=True):
        if body is not None and inference.requests == 30:
            mode = inference.fault
            inference.fault = "timeout"
            try:
                return earlier(path, body=body, authenticated=authenticated)
            finally:
                inference.fault = mode
        if path.endswith(cancelled_generation):
            return {
                "data": {
                    "id": cancelled_generation,
                    "model": study.plan.route.upstream_model,
                    "provider_name": "Wafer",
                    "is_byok": False,
                    "native_tokens_prompt": 1000,
                    "native_tokens_completion": 10,
                    "total_cost": "0.0001",
                    "usage": "0.0001",
                    "created_at": created.isoformat(),
                    "request_id": upstream_request,
                    "cancelled": cancellation_reported[0],
                }
            }
        return earlier(path, body=body, authenticated=authenticated)

    monkeypatch.setattr(inference, "_request", dispatch_with_timeout)

    def original_prefix():
        return phase_b_linked.bind(study, original, cursor, sha)

    prefix = original_prefix()
    offer, transport = phase_b_linked.preflight(
        prefix,
        inference,
        history,
        clock=clock,
        pause=inference.wait,
    )
    phase_b_linked.collect(prefix, parent, offer, transport, clock=clock, pause=inference.wait)
    prefix = original_prefix()
    report = phase_b_linked.verify(prefix, parent)
    assert report.ending.reason == "provider_timeout" and report.phase_b_logical_actions == 30
    assert report.last_physical_reservation == 598 and inference.requests == 31
    assert report.held_usd == Decimal("0.309068")
    summary = encode(report)
    (parent / "summary.json").write_bytes(summary)
    cancellation_charge = Decimal("0.0001")
    cumulative = report.cumulative_settled_usd + cancellation_charge
    proof = phase_b_replacement.Cancellation(
        physical_request=598,
        created_at=created,
        provider_request_id=upstream_request,
        generation=Generation(
            meter=Meter(
                generation=cancelled_generation,
                prompt=1000,
                completion=10,
                cost_usd=cancellation_charge,
            ),
            model=study.plan.route.upstream_model,
            provider="Wafer",
            is_byok=False,
        ),
        original_journal_sha256=report.journal_sha256,
        original_summary_sha256=digest(summary),
        logical_actions_applied=30,
        billed_cancellation_usd=cancellation_charge,
        reconciled_phase_b_settled_usd=report.phase_b_settled_usd + cancellation_charge,
        reconciled_cumulative_settled_usd=cumulative,
        remaining_cumulative_usd=Decimal(15) - cumulative,
    )
    row = study.plan.ordered[prefix.state.position]
    worker = phase_b._worker(prefix.state, study.cases, prefix.run, row)
    item = phase_b.request_record(
        study.plan, prefix.run, row, worker, 599, worker.request(study.plan)
    )
    assert item.logical == 10
    draft = phase_b_replacement.Draft(
        approved_cumulative_cap_usd=Decimal(15),
        cancellation_sha256=digest(encode(proof)),
        cancelled_charge_usd=cancellation_charge,
        carried_hold_after_verified_cancellation_usd=Decimal(0),
        first_request=item,
        last_cancellation_physical=598,
        original_phase_b_journal_sha256=report.parent_journal_sha256,
        parent_journal_sha256=report.journal_sha256,
        parent_summary_sha256=digest(summary),
        plan_sha256=study.plan.sha256,
        scope_sha256=study.scope_sha256,
        prefix_actions_preserved=30,
        prefix_scored_assignments=1,
        reconciled_cumulative_settled_usd=cumulative,
        remaining_cumulative_usd=Decimal(15) - cumulative,
        route=offer.route,
    )

    def recovery():
        return phase_b_replacement.bind(original_prefix(), parent, encode(draft), encode(proof))

    immutable_paths = [*original.iterdir(), *parent.iterdir()]
    immutable = {path: path.read_bytes() for path in immutable_paths}
    replacement = recovery()
    assert replacement.prefix.state.logical == 30 and replacement.prefix.state.held == 0
    with pytest.raises(PackError, match="approved replacement"):
        phase_b_replacement.bind(
            original_prefix(),
            parent,
            encode(draft),
            encode(proof.model_copy(update={"physical_request": 599})),
        )
    inference.usage += 1  # The fixture posts one billed cancellation without applying an action.
    with pytest.raises(CollectionBlocked, match="cancellation_receipt_changed"):
        phase_b_replacement.preflight(
            replacement,
            inference,
            history,
            clock=clock,
            pause=inference.wait,
        )
    assert inference.requests == 31
    cancellation_reported[0] = True
    offer, transport = phase_b_replacement.preflight(
        replacement,
        inference,
        history,
        clock=clock,
        pause=inference.wait,
    )
    output = tmp_path / "replacement"
    phase_b_linked.collect(
        replacement.prefix,
        output,
        offer,
        transport,
        clock=clock,
        pause=inference.wait,
    )
    verified = phase_b_replacement.verify(recovery(), output)
    observed = verified.result
    assert observed.ending.reason == "complete" and observed.account_reconciled
    assert all(row.score and row.score.reward == 1 for row in observed.trace)
    assert observed.phase_b_dispatches == 1270 and observed.phase_b_logical_actions == 1269
    assert observed.phase_b_settled_usd == Decimal("0.127")
    attempts = [entry for entry in observed.trace[1].entries if entry.logical == 10]
    assert [entry.physical for entry in attempts] == [598, 599]
    assert attempts[0].settlement.cancelled and attempts[0].step_sha256 is None
    assert attempts[1].step_sha256 is not None
    assert immutable == {path: path.read_bytes() for path in immutable_paths}


@pytest.mark.parametrize("restart_after_timeout", [False, True], ids=["unverified", "restart"])
def test_phase_b_deferred_receipts_do_not_block_actions_or_create_unverified_scores(
    phase_b_original_stop,
    tmp_path,
    monkeypatch,
    restart_after_timeout,
):
    study, original, cursor, inference, history, clock, _ = phase_b_original_stop
    opened = Event()
    original_request = inference._request

    def allow_background_to_finish(path, *, body=None, authenticated=True):
        if body is not None and inference.requests >= 18:
            opened.set()
        if restart_after_timeout and body is not None and inference.requests == 30:
            previous = inference.fault
            inference.fault = "timeout"
            try:
                return original_request(path, body=body, authenticated=authenticated)
            finally:
                inference.fault = previous
        return original_request(path, body=body, authenticated=authenticated)

    monkeypatch.setattr(inference, "_request", allow_background_to_finish)

    class Receipts:
        def lookups(self, generation_id):
            if generation_id == "gen-m17-test-18":
                assert opened.wait(10), "The next action should dispatch before the first receipt."
                if not restart_after_timeout:
                    return (LookupEvent(outcome="pending", elapsed_ms=0),)
            meter = Meter(
                generation=generation_id, prompt=1000, completion=10, cost_usd=Decimal("0.0001")
            )
            return (
                LookupEvent(
                    outcome="receipt",
                    elapsed_ms=0,
                    receipt=Generation(
                        meter=meter,
                        model=study.plan.route.upstream_model,
                        provider="Wafer",
                        is_byok=False,
                    ),
                ),
            )

    def make_prefix():
        saved = phase_b_linked.bind(study, original, cursor, digest(encode(cursor)))
        old = saved.report
        last = saved.state.last
        assert last is not None and last.settlement is not None
        generation = last.settlement.generation
        cancellation = phase_b_replacement.Cancellation(
            physical_request=584,
            generation=generation,
            created_at=datetime.now(UTC),
            provider_request_id="fixture",
            original_journal_sha256=old.journal_sha256,
            original_summary_sha256=cursor.prior_summary_sha256,
            logical_actions_applied=17,
            billed_cancellation_usd=Decimal("0.0001"),
            reconciled_phase_b_settled_usd=old.phase_b_settled_usd,
            reconciled_cumulative_settled_usd=old.cumulative_settled_usd,
            remaining_cumulative_usd=cursor.remaining_cumulative_usd,
        )
        base_spent = old.cumulative_settled_usd
        earlier = phase_b_linked.Report(
            source=old.source,
            parent_journal_sha256=old.journal_sha256,
            parent_summary_sha256=cursor.prior_summary_sha256,
            journal_sha256=old.journal_sha256,
            offer_sha256=old.preflight_sha256,
            approved_cursor_sha256=saved.cursor_sha256,
            ending=old.ending,
            applied_prefix=17,
            suffix_dispatches=0,
            phase_b_dispatches=17,
            phase_b_logical_actions=17,
            last_physical_reservation=584,
            suffix_settled_usd=Decimal(0),
            phase_b_settled_usd=old.phase_b_settled_usd,
            cumulative_settled_usd=base_spent,
            held_usd=Decimal("0.309068"),
            account_reconciled=False,
            preflight_outside_account_usd=Decimal(0),
            suffix_outside_account_at_least_usd=Decimal(0),
            trace=old.trace,
        )
        envelope = phase_b_replacement.Report(
            approved_draft_sha256=saved.cursor_sha256,
            cancellation_sha256=digest(encode(cancellation)),
            cancelled_physical=584,
            cancelled_receipt=last.settlement,
            result=earlier,
        )
        recovery = phase_b_replacement.Replacement(
            saved,
            saved.cursor_sha256,
            digest(encode(cancellation)),
            cancellation,
        )
        row = study.plan.ordered[0]
        worker = phase_b._worker(saved.state, study.cases, saved.run, row)
        first = phase_b.request_record(
            study.plan, saved.run, row, worker, 585, worker.request(study.plan)
        )
        return phase_b_deferred.Prefix(
            recovery, envelope, original, cursor.prior_summary_sha256, first
        )

    prefix = make_prefix()
    offer = phase_b_deferred.preflight(prefix, inference, history)
    target = tmp_path / "deferred"
    phase_b_deferred.collect(
        prefix,
        target,
        offer,
        inference,
        Receipts(),
        clock=clock,
        pause=inference.wait,
    )
    verified_prefix = make_prefix()
    recovered = phase_b_deferred.verify(verified_prefix, target)
    if restart_after_timeout:
        assert recovered.ending.reason == "provider_timeout"
        assert recovered.suffix_receipts == 13 and recovered.suffix_dispatches == 14
        assert recovered.held_usd == Decimal("0.618136")
        assert recovered.unverified_assignments == ()
        summary = encode(recovered)
        (target / "summary.json").write_bytes(summary)
        state = verified_prefix.original.state
        row = study.plan.ordered[state.position]
        worker = phase_b._worker(state, study.cases, verified_prefix.original.run, row)
        first = phase_b.request_record(
            study.plan,
            verified_prefix.original.run,
            row,
            worker,
            599,
            worker.request(study.plan),
        )
        draft = phase_b_restart.Draft(
            note="offline fixture",
            parent_journal_sha256=recovered.journal_sha256,
            parent_summary_sha256=digest(summary),
            previous_physical=598,
            first_request=first,
            verified_phase_b_actions=30,
            scored_assignments=1,
            model_and_route=offer.route,
            cumulative_settled_usd=recovered.cumulative_settled_usd,
            carried_hold_usd=recovered.held_usd,
            remaining_cap_after_hold_usd=Decimal(15)
            - recovered.cumulative_settled_usd
            - recovered.held_usd,
        )
        with pytest.raises(PackError, match="holds differ"):
            phase_b_restart.bind(
                make_prefix(),
                target,
                encode(draft.model_copy(update={"carried_hold_usd": Decimal(0)})),
            )
        restart = phase_b_restart.bind(make_prefix(), target, encode(draft))
        before = {path: path.read_bytes() for path in target.iterdir()}
        new_offer = phase_b_deferred.preflight(restart.prefix, inference, history)
        binding = phase_b_restart.manifest(restart, new_offer)
        assert binding.first_physical == 599 and binding.carried_hold_usd == Decimal("0.618136")
        output = tmp_path / "restart"
        phase_b_deferred.collect(
            restart.prefix,
            output,
            new_offer,
            inference,
            Receipts(),
            clock=clock,
            pause=inference.wait,
        )
        verified = phase_b_restart.verify(
            phase_b_restart.bind(make_prefix(), target, encode(draft)), output, binding
        )
        assert verified.result.ending.reason == "complete"
        assert (
            verified.phase_b_applied_responses
            == verified.phase_b_independently_receipted_actions
            == 1269
        )
        assert verified.result.suffix_receipts == verified.result.suffix_dispatches == 1239
        assert sum(item.score is not None for item in verified.result.trace) == 48
        assert verified.result.held_usd == Decimal("0.618136")
        assert verified.result.cumulative_settled_usd == Decimal("3.038744172")
        with pytest.raises(PackError, match="frozen replacement binding"):
            phase_b_restart.verify(
                phase_b_restart.bind(make_prefix(), target, encode(draft)),
                output,
                binding.model_copy(update={"first_physical": 600}),
            )
        assert before == {path: path.read_bytes() for path in target.iterdir()}
        return
    assert recovered.ending.reason == "complete"
    assert (
        opened.is_set()
        and recovered.suffix_dispatches == recovered.suffix_responses_applied == 1252
    )
    assert recovered.suffix_receipts == 1251 and recovered.held_usd == Decimal("0.618136")
    assert sum(row.score is not None for row in recovered.trace) == 47
    assert recovered.unverified_assignments == (study.plan.ordered[0].assignment_id,)
    assert recovered.cumulative_settled_usd == Decimal("3.038644172")
    with sqlite3.connect(target / "journal.sqlite3") as db:
        (raw,) = db.execute("SELECT body FROM turn WHERE physical=586").fetchone()
        item = phase_b_deferred.DeferredTurn.model_validate_json(raw)
        assert item.receipt_booked_after >= 586
        db.execute(
            "UPDATE turn SET body=? WHERE physical=586",
            (encode(item.model_copy(update={"receipt_booked_after": 585})),),
        )
    with pytest.raises(PackError, match="observable request range"):
        phase_b_deferred.verify(make_prefix(), target)


@pytest.mark.parametrize(
    "fault", ["same_key", "wrong_workspace", "used_key", "low_limit", "account_drift"]
)
def test_isolated_preflight_blocks_wrong_setup(inputs, isolated_keys, fault):
    plan, _ = inputs
    new, old, prior, anchor, usage, limits, workspaces, calls, extra = isolated_keys
    if fault == "same_key":
        old = new
    if fault == "wrong_workspace":
        workspaces[0] = "other-workspace"
    if fault == "used_key":
        usage[0] = 1
    if fault == "low_limit":
        limits[0] = 4
    if fault == "account_drift":
        extra[0] = Decimal("0.000001")
    with pytest.raises(CollectionBlocked):
        dedicated.qualify(
            plan, new, old, prior=Decimal(0), reconciled=prior, anchor=anchor, record=lambda _: None
        )
    assert (0, "/chat/completions") not in calls and old.requests == new.requests == 0


def test_isolated_continuation_keeps_exact_cumulative_cap(inputs, isolated_keys):
    plan, _ = inputs
    new, old, prior, anchor, _, limits, _, _, _ = isolated_keys
    settled = Decimal("1.138654972")
    limits[0] = Decimal("10")
    _, start = dedicated.qualify(
        plan, new, old, prior=settled, reconciled=prior, anchor=anchor, record=lambda _: None
    )
    last_admissible = Decimal(5) - plan.historical_request_reserve_usd
    assert _fits(plan, start.after, last_admissible, settled)
    assert not _fits(plan, start.after, last_admissible + Decimal("0.000000001"), settled)

    limits[0] = Decimal("3.861345028")
    new.remaining_offset = lambda _: Decimal("-0.000000000000000001")
    with pytest.raises(CollectionBlocked, match="raw_study_key_headroom"):
        dedicated.qualify(
            plan, new, old, prior=settled, reconciled=prior, anchor=anchor, record=lambda _: None
        )
    assert old.requests == new.requests == 0


@pytest.mark.parametrize("outside_usage", [False, True])
def test_isolated_collection_completes_or_stops_on_account_drift(
    inputs, isolated_keys, tmp_path, outside_usage
):
    plan, cases = inputs
    new, old, prior, anchor, _, _, _, calls, extra = isolated_keys
    samples = []
    transport, start = dedicated.qualify(
        plan, new, old, prior=Decimal(0), reconciled=prior, anchor=anchor, record=samples.append
    )
    assert len(samples) == 3 and old.requests == new.requests == 0

    def pause(delay):
        new.wait(delay)
        if outside_usage and new.requests == 1:
            extra[0] = Decimal("0.003705000")

    root = tmp_path / "isolated"
    collect(plan, cases, root, transport, start, clock=lambda: new.now, pause=pause)
    report = verify_run(plan, cases, root)
    assert old.requests == 0
    assert calls.count((0, "/chat/completions")) == report.logical_actions
    assert report.held_usd == 0
    if outside_usage:
        assert report.ending.reason == "unattributed_usage_or_billing_change"
        assert report.logical_actions == 1 and not report.account_reconciled
    else:
        assert report.ending.reason == "complete" and report.account_reconciled
        assert report.logical_actions == 567 and all(row.score.reward == 1 for row in report.trace)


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


@pytest.fixture
def stopped_nine(inputs, runner, tmp_path):
    plan, cases = inputs
    client = runner("pending9")
    before = preflight(plan, client)
    parent = tmp_path / "parent"
    collect(plan, cases, parent, client, before, clock=lambda: client.now, pause=client.wait)
    end = verify_run(plan, cases, parent)
    assert end.dispatch_markers == 9 and end.logical_actions == 8 and end.held_usd > 0
    parent_summary = encode(end)
    (parent / "summary.json").write_bytes(parent_summary)
    client.fault = ""
    receipt = client.lookups("gen-m17-test-9")[-1].receipt
    assert receipt is not None
    first = datetime(2026, 11, 29, tzinfo=UTC)
    proof = Proof(
        journal_sha256=end.journal_sha256,
        summary_sha256=digest(parent_summary),
        receipt_audit_sha256="1" * 64,
        counter_audit_sha256="2" * 64,
        receipt=receipt,
        counters=(
            BillingSample(at_utc=first, billing=client.billing()),
            BillingSample(at_utc=first + timedelta(seconds=4), billing=client.billing()),
        ),
    )
    return client, parent, proof


def test_linked_launcher_replays_all_nine_and_dispatches_only_suffix(
    inputs, stopped_nine, tmp_path
):
    plan, cases = inputs
    client, parent, proof = stopped_nine
    recovery = recover(plan, cases, parent, proof)
    proposal = recovery.proposal
    assert proposal.settled_actions == 9
    assert proposal.next_physical == proposal.next_logical == 10
    assert proposal.prior_spend_usd == Decimal("0.000900")
    assert proposal.maximum_additional_spend_usd == Decimal("4.999100")
    before = (parent / "journal.sqlite3").read_bytes(), (parent / "summary.json").read_bytes()
    run, link = fresh_checks(plan, recovery, client)
    assert client.requests == 9 and run.preflight.after.key_remaining_usd < 5
    segment = tmp_path / "segment"
    collect_linked(
        plan,
        cases,
        recovery,
        run,
        link,
        segment,
        client,
        clock=lambda: client.now,
        pause=client.wait,
    )
    report = verify_link(plan, cases, recovery, segment)
    assert report.source == "synthetic_qa_fixture"
    assert report.dispatch_markers == report.logical_actions == client.requests == 567
    assert report.ending.reason == "complete" and report.account_reconciled
    assert report.settled_usd == Decimal("0.056700") and report.held_usd == 0
    assert all(row.score.reward == 1 for row in report.trace)
    assert report.trace[0].entries[8].step_sha256 == proposal.late_step_sha256
    identities = [
        turn.settlement.generation.meter.generation for row in report.trace for turn in row.entries
    ]
    assert len(set(identities)) == len(identities) == 567
    with sqlite3.connect(segment / "journal.sqlite3") as db:
        number, raw = db.execute(
            "SELECT physical,body FROM turn ORDER BY physical LIMIT 1"
        ).fetchone()
        assert (
            number == 10
            and Turn.model_validate_json(raw).request_sha256 == proposal.next_request_sha256
        )
        assert db.execute("SELECT count(*) FROM turn").fetchone() == (558,)
    assert before == (
        (parent / "journal.sqlite3").read_bytes(),
        (parent / "summary.json").read_bytes(),
    )
    assert report == verify_link(plan, cases, recovery, segment)


def test_repeated_late_generation_is_held_without_reapplication(inputs, stopped_nine, tmp_path):
    plan, cases = inputs
    client, parent, proof = stopped_nine
    recovery = recover(plan, cases, parent, proof)
    run, link = fresh_checks(plan, recovery, client)
    client.fault = "duplicate9"
    segment = tmp_path / "duplicate"
    collect_linked(
        plan,
        cases,
        recovery,
        run,
        link,
        segment,
        client,
        clock=lambda: client.now,
        pause=client.wait,
    )
    report = verify_link(plan, cases, recovery, segment)
    assert report.ending.reason == "duplicate_generation_identity"
    assert client.requests == report.dispatch_markers == 10 and report.logical_actions == 9
    assert report.settled_usd == recovery.proposal.prior_spend_usd
    assert report.held_usd == plan.historical_request_reserve_usd
    assert all(row.score is None for row in report.trace)


def test_link_rejects_changed_receipt_and_billing_before_dispatch(inputs, stopped_nine, tmp_path):
    plan, cases = inputs
    client, parent, proof = stopped_nine
    meter = proof.receipt.meter.model_copy(update={"prompt": 42})
    bad_receipt = proof.receipt.model_copy(update={"meter": meter})
    with pytest.raises(CollectionBlocked, match="settlement_disagree"):
        recover(plan, cases, parent, proof.model_copy(update={"receipt": bad_receipt}))
    recovery = recover(plan, cases, parent, proof)
    evidence = preflight(plan, client, prior=recovery.proposal.prior_spend_usd)
    with pytest.raises(CollectionBlocked, match="billing does not match"):
        _checked(plan, recovery, evidence, bad_receipt, client.billing())
    run, link = fresh_checks(plan, recovery, client)
    client.usage += 1
    with pytest.raises(CollectionBlocked, match="between linked preflight"):
        collect_linked(plan, cases, recovery, run, link, tmp_path / "stale", client)
    with pytest.raises(PackError, match="outside"):
        collect_linked(plan, cases, recovery, run, link, parent / "nested", client)
    assert client.requests == 9 and not (tmp_path / "stale").exists()


def test_link_rejects_tampered_proposal_or_parent(inputs, stopped_nine, tmp_path):
    plan, cases = inputs
    client, parent, proof = stopped_nine
    recovery = recover(plan, cases, parent, proof)
    run, link = fresh_checks(plan, recovery, client)
    corrupt = link.model_copy(update={"first_request_sha256": "0" * 64})
    with pytest.raises(PackError, match="does not bind"):
        collect_linked(plan, cases, recovery, run, corrupt, tmp_path / "bad", client)
    with sqlite3.connect(parent / "journal.sqlite3") as db:
        db.execute("ALTER TABLE turn ADD COLUMN unexpected TEXT")
    with pytest.raises(PackError, match="exact stopped prefix"):
        recover(plan, cases, parent, proof)
    assert client.requests == 9 and not (tmp_path / "bad").exists()


def test_linked_budget_reserves_against_both_bounds(inputs, stopped_nine):
    plan, _ = inputs
    client, _, _ = stopped_nine
    baseline = client.billing()
    reserve = plan.historical_request_reserve_usd
    prior = Decimal("0.038175540")
    assert _fits(plan, baseline, Decimal(5) - reserve, prior)
    assert not _fits(plan, baseline, Decimal(5) - reserve + Decimal("0.000001"), prior)
    limited = baseline.model_copy(update={"key_remaining_usd": reserve})
    assert _fits(plan, limited, prior, prior)
    assert not _fits(plan, limited, prior + Decimal("0.000001"), prior)


def test_pending_production_approval_gates_before_provider_setup(monkeypatch, capsys):
    module = import_module("policyshift.m17_live.continuation")
    monkeypatch.setattr(module.approval, "APPROVED_PROPOSAL_SHA256", None)
    monkeypatch.setattr(module, "LiveClient", lambda _: pytest.fail("provider was initialised"))
    for mode in ("preflight", "resume"):
        monkeypatch.setattr(sys, "argv", ["continuation", mode])
        with pytest.raises(SystemExit) as stopped:
            main()
        assert stopped.value.code == 1 and "approval is pending" in capsys.readouterr().err


@pytest.fixture
def stopped_fifty(inputs, runner, tmp_path):
    plan, cases = inputs
    client = runner("pending50")
    parent = tmp_path / "parent-fifty"
    collect(
        plan,
        cases,
        parent,
        client,
        preflight(plan, client),
        clock=lambda: client.now,
        pause=client.wait,
    )
    client.fault = ""
    generation = client.lookups("gen-m17-test-50")[-1].receipt
    assert generation is not None
    return client, parent, Receipt(generation=generation), client.billing()


def test_request_51_junction_preserves_prefix_and_applies_late_action_once(
    inputs,
    stopped_fifty,
    tmp_path,
    monkeypatch,
):
    plan, cases = inputs
    client, parent, receipt, billing = stopped_fifty
    original = (parent / "journal.sqlite3").read_bytes()
    parent_report, launch, state = _initial_replay(plan, cases, parent)
    assert parent_report.logical_actions == 49 and parent_report.dispatch_markers == 50
    recovery = request51._recover(plan, cases, launch, state, receipt, billing)
    proposal = recovery.proposal
    assert proposal.previously_applied == 49 and proposal.recovered_actions == 50
    assert proposal.next_physical == 51 and client.requests == 50
    assert proposal.held_usd == 0 and proposal.settled_usd == Decimal("0.0050")
    assert proposal.remaining_cap_usd == Decimal("4.9950")
    with pytest.raises(PackError, match="unapplied request 50"):
        request51._restore(plan, state, receipt)
    target = tmp_path / "synthetic-suffix"
    monkeypatch.setattr(request51, "TARGET", target)
    client.fault = "pending52"
    request51._collect(plan, cases, recovery, client, clock=lambda: client.now, pause=client.wait)
    assert client.requests == 52
    _, launch, replay = _initial_replay(plan, cases, parent)
    fresh = request51._recover(plan, cases, launch, replay, receipt, billing)
    assert encode(fresh.proposal) == encode(proposal)
    report = request51.verify_segment(plan, cases, fresh)
    assert report.source == "synthetic_qa_fixture" and report.review_status == "review_pending"
    assert report.ending.reason == "generation_settlement_unavailable"
    assert report.logical_actions == 51 and report.dispatch_markers == 52
    assert report.settled_usd == Decimal("0.0051") and report.held_usd == proposal.reserve_usd
    entries = {e.physical: e for row in report.trace for e in row.entries}
    for row in parent_report.trace:
        for entry in row.entries:
            if entry.physical < 50:
                assert entries[entry.physical] == entry
    assert entries[50].step_sha256 == proposal.late_step_sha256
    assert entries[50].settlement == receipt
    assert entries[51].request_sha256 == proposal.request_sha256
    with sqlite3.connect(target / "journal.sqlite3") as db:
        physical = db.execute("SELECT physical FROM turn ORDER BY physical").fetchall()
        assert physical == [(51,), (52,)]
    assert (parent / "journal.sqlite3").read_bytes() == original
    with sqlite3.connect(target / "journal.sqlite3") as db:
        raw = db.execute("SELECT body FROM metadata WHERE kind='link'").fetchone()[0]
        link = request51.Link.model_validate_json(raw)
        corrupt = link.model_copy(update={"next_request_sha256": "0" * 64})
        db.execute("UPDATE metadata SET body=? WHERE kind='link'", (encode(corrupt),))
    _, launch, replay = _initial_replay(plan, cases, parent)
    fresh = request51._recover(plan, cases, launch, replay, receipt, billing)
    with pytest.raises(PackError, match="differs from the verified link"):
        request51.verify_segment(plan, cases, fresh)


def test_request_51_rejects_duplicate_late_generation(inputs, stopped_fifty, tmp_path, monkeypatch):
    plan, cases = inputs
    client, parent, receipt, billing = stopped_fifty
    _, launch, state = _initial_replay(plan, cases, parent)
    recovered = request51._recover(plan, cases, launch, state, receipt, billing)
    monkeypatch.setattr(request51, "TARGET", tmp_path / "duplicate")
    client.fault = "duplicate50"
    request51._collect(plan, cases, recovered, client, clock=lambda: client.now, pause=client.wait)
    _, launch, replay = _initial_replay(plan, cases, parent)
    fresh = request51._recover(plan, cases, launch, replay, receipt, billing)
    report = request51.verify_segment(plan, cases, fresh)
    assert report.ending.reason == "duplicate_generation_identity"
    assert report.dispatch_markers == client.requests == 51 and report.logical_actions == 50
    assert report.settled_usd == recovered.proposal.settled_usd
    assert report.held_usd == plan.historical_request_reserve_usd


@pytest.mark.parametrize("fault", ["cancelled50", "receipt", "key", "usage_drift"])
def test_request_51_preflight_blocks_without_dispatch(
    inputs, stopped_fifty, tmp_path, monkeypatch, fault
):
    plan, cases = inputs
    client, parent, receipt, billing = stopped_fifty
    _, launch, state = _initial_replay(plan, cases, parent)
    recovered = request51._recover(plan, cases, launch, state, receipt, billing)
    target = tmp_path / "blocked"
    monkeypatch.setattr(request51, "TARGET", target)
    client.fault = fault
    if fault == "usage_drift":
        client.usage += 1
    with pytest.raises(CollectionBlocked):
        request51._collect(plan, cases, recovered, client)
    assert client.requests == 50 and not target.exists()


def test_request_51_rejects_tampered_late_receipt_without_application(inputs, stopped_fifty):
    plan, cases = inputs
    _, parent, receipt, _ = stopped_fifty
    _, _, state = _initial_replay(plan, cases, parent)
    generation = receipt.generation
    wrong = generation.meter.model_copy(update={"cost_usd": Decimal("0.01")})
    changed = Receipt(generation=generation.model_copy(update={"meter": wrong}))
    with pytest.raises(CollectionBlocked, match="settlement_disagree"):
        request51._restore(plan, state, changed)
    assert state.closed and state.logical == 49
    assert state.held == plan.historical_request_reserve_usd


def test_request_51_requires_owner_pin_before_provider_setup(monkeypatch, capsys):
    monkeypatch.setattr(request51.approval, "APPROVED_REQUEST51_SHA256", None)
    monkeypatch.setattr(request51, "LiveClient", lambda _: pytest.fail("provider was initialised"))
    monkeypatch.setattr(request51, "load_inputs", lambda *args: pytest.fail("inputs were loaded"))
    monkeypatch.setattr(sys, "argv", ["request51", "resume", "--approved-sha256", "a" * 64])
    with pytest.raises(SystemExit) as stopped:
        request51.main()
    assert stopped.value.code == 1 and "approval" in capsys.readouterr().err


@pytest.fixture
def stopped_fifty_five(inputs, runner, tmp_path):
    plan, cases = inputs
    client = runner("")
    client.remaining_offset = lambda n: Decimal("4e-15") if n >= 55 else Decimal(0)
    parent = tmp_path / "parent-fifty-five"
    collect(
        plan,
        cases,
        parent,
        client,
        preflight(plan, client),
        clock=lambda: client.now,
        pause=client.wait,
    )
    report, launch, state = _initial_replay(plan, cases, parent)
    assert report.ending.reason == request56.STOP_REASON
    assert report.logical_actions == report.dispatch_markers == client.requests == 55
    assert state.held == 0
    return client, parent, client.billing()


def _request56_recovery(inputs, stopped_fifty_five):
    plan, cases = inputs
    _, parent, observed = stopped_fifty_five
    report, launch, state = _initial_replay(plan, cases, parent)
    return report, request56._recover(plan, cases, launch, state, observed)


def test_request_56_reuses_prefix_and_reconciles_rounding(
    inputs, stopped_fifty_five, tmp_path, monkeypatch
):
    plan, cases = inputs
    client, parent, observed = stopped_fifty_five
    original = (parent / "journal.sqlite3").read_bytes()
    old_report, recovery = _request56_recovery(inputs, stopped_fifty_five)
    proposal = recovery.proposal
    assert proposal.preserved_actions == 55 and proposal.next_physical == 56
    assert proposal.settled_usd == Decimal("0.0055") and proposal.held_usd == 0
    assert proposal.remaining_cap_usd == Decimal("4.9945")
    client.fault = "pending57"
    target = tmp_path / "request56"
    monkeypatch.setattr(request56, "TARGET", target)
    request56._collect(plan, cases, recovery, client, clock=lambda: client.now, pause=client.wait)
    _, fresh = _request56_recovery(inputs, stopped_fifty_five)
    report = request56.verify_segment(plan, cases, fresh)
    assert report.source == "synthetic_qa_fixture" and report.review_status == "review_pending"
    assert report.ending.reason == "generation_settlement_unavailable"
    assert report.logical_actions == 56 and report.dispatch_markers == client.requests == 57
    assert report.settled_usd == report.last_account_reconciled_usd == Decimal("0.0056")
    assert report.held_usd == proposal.reserve_usd
    preserved = [e for t in report.trace for e in t.entries if e.physical <= 55]
    assert preserved == [e for t in old_report.trace for e in t.entries]
    with sqlite3.connect(target / "journal.sqlite3") as db:
        rows = db.execute("SELECT physical, body FROM turn ORDER BY physical").fetchall()
        bill = db.execute("SELECT body FROM billing_wire ORDER BY seq").fetchall()
    assert [p for p, _ in rows] == [56, 57]
    first = Turn.model_validate_json(rows[0][1])
    assert first.request_sha256 == proposal.request_sha256
    samples = [Billing.model_validate_json(body) for (body,) in bill]
    assert samples[:3] == [observed] * 3
    (updated,) = samples[3:]
    assert updated.key_remaining_usd - first.billing_samples[-1].key_remaining_usd == Decimal(
        "4e-15"
    )
    assert (parent / "journal.sqlite3").read_bytes() == original
    with sqlite3.connect(target / "journal.sqlite3") as db:
        bad = updated.model_copy(update={"account_usage_usd": Decimal("0.123")})
        db.execute("UPDATE billing_wire SET body=? WHERE seq=4", (encode(bad),))
    _, fresh = _request56_recovery(inputs, stopped_fifty_five)
    with pytest.raises(PackError, match="raw provider evidence"):
        request56.verify_segment(plan, cases, fresh)


@pytest.mark.parametrize("fault", ["key_usage56", "account_usage56", "remaining_key56"])
def test_request_56_stops_for_actual_counter_disagreement(
    inputs, stopped_fifty_five, tmp_path, monkeypatch, fault
):
    plan, cases = inputs
    client, _, _ = stopped_fifty_five
    _, recovered = _request56_recovery(inputs, stopped_fifty_five)
    monkeypatch.setattr(request56, "TARGET", tmp_path / "guard")
    client.fault = fault
    reason = "unattributed_usage_or_billing_change"
    if fault == "remaining_key56":
        client.remaining_offset = lambda n: Decimal("1e-9") if n >= 56 else Decimal("4e-15")
        reason = request56.BALANCE_ERROR
    request56._collect(plan, cases, recovered, client, clock=lambda: client.now, pause=client.wait)
    _, fresh = _request56_recovery(inputs, stopped_fifty_five)
    report = request56.verify_segment(plan, cases, fresh)
    assert report.ending.reason == reason
    assert report.logical_actions == report.dispatch_markers == client.requests == 56
    assert not report.account_reconciled


def test_request_56_does_not_inflate_headroom(inputs, stopped_fifty_five, tmp_path, monkeypatch):
    plan, cases = inputs
    client, _, _ = stopped_fifty_five
    _, recovered = _request56_recovery(inputs, stopped_fifty_five)
    target = tmp_path / "blocked"
    monkeypatch.setattr(request56, "TARGET", target)
    client.remaining_offset = lambda _: Decimal("-4e-15")
    assert (
        request56.normalized_billing(client.billing()).key_remaining_usd
        == recovered.proposal.remaining_cap_usd
    )
    with pytest.raises(CollectionBlocked, match="conservative headroom"):
        request56._collect(plan, cases, recovered, client)
    assert client.requests == 55 and not target.exists()


@pytest.mark.parametrize("offset", ["-1e-14", "1e-14", "-1.1e-14", "1.1e-14"])
def test_request_56_normalizes_only_bounded_remaining_key_representation(offset):
    raw = Billing(
        key_limit_usd=Decimal(50),
        key_usage_usd=Decimal("5.879929334"),
        key_remaining_usd=Decimal("44.120070666") + Decimal(offset),
        key_byok_usage_usd=Decimal(0),
        account_credits_usd=Decimal(20),
        account_usage_usd=Decimal("5.879929334"),
    )
    if abs(Decimal(offset)) > request56.KEY_REPRESENTATION_USD:
        with pytest.raises(CollectionBlocked, match=request56.BALANCE_ERROR):
            request56.normalized_billing(raw)
    else:
        assert request56.normalized_billing(raw) == raw.model_copy(
            update={"key_remaining_usd": Decimal("44.120070666")}
        )


def test_request_56_requires_owner_pin_before_provider_setup(monkeypatch, capsys):
    monkeypatch.setattr(request56.approval, "APPROVED_REQUEST56_SHA256", None)
    monkeypatch.setattr(request56, "LiveClient", lambda _: pytest.fail("provider was initialised"))
    monkeypatch.setattr(request56, "load_inputs", lambda *args: pytest.fail("inputs were loaded"))
    monkeypatch.setattr(sys, "argv", ["request56", "resume", "--approved-sha256", "a" * 64])
    with pytest.raises(SystemExit) as stopped:
        request56.main()
    assert stopped.value.code == 1 and "approval" in capsys.readouterr().err


@pytest.mark.parametrize("fault", ["none", "key_only", "duplicate", "unknown_provider", "old_id"])
def test_request_56_attribution_requires_exact_and_disjoint_billing(
    inputs, stopped_fifty_five, fault
):
    _, recovered = _request56_recovery(inputs, stopped_fifty_five)
    proposal = recovered.proposal
    prior = request56.normalized_billing(proposal.observed_billing)
    amount = Decimal("0.123456789")
    created = request56_attributed.WINDOW_START + timedelta(minutes=1)
    row = Row(
        generation_id="gen-fixture-external",
        created_at=created,
        model="fixture",
        provider="Moonshot AI" if fault != "unknown_provider" else "unknown",
        key_label="project-key",
        prompt_tokens=1000,
        completion_tokens=10,
        cost_usd=amount,
        is_byok=False,
    )
    csv = (
        b"Generation ID,API Key,Value,% of Total\n"
        b"gen-fixture-external,project-key,0.123456789,100\n"
    )
    after = prior.model_copy(
        update={
            "key_usage_usd": prior.key_usage_usd + amount,
            "account_usage_usd": prior.account_usage_usd + (0 if fault == "key_only" else amount),
            "key_remaining_usd": prior.key_remaining_usd - amount,
        }
    )
    evidence = request56_attributed.Evidence(
        schema_version="m17-request56-attribution-evidence-1",
        review_status="review_pending",
        paid_calls=0,
        original_proposal_sha256="0" * 64,
        precheck_sha256="1" * 64,
        csv_sha256=digest(csv),
        export_cutoff_utc=created,
        outside_usd=amount,
        receipts=(row, row) if fault == "duplicate" else (row,),
        closing_samples=(
            request56_attributed.Sample(checked_at=created, billing=after),
            request56_attributed.Sample(checked_at=created + timedelta(seconds=5), billing=after),
        ),
    )
    historical = {row.generation_id} if fault == "old_id" else set()
    if fault == "none":
        assert request56_attributed.reconcile(proposal, evidence, csv, {}, historical) == (after, 1)
    else:
        with pytest.raises(PackError):
            request56_attributed.reconcile(proposal, evidence, csv, {}, historical)


@pytest.fixture
def stopped_168(inputs, runner, tmp_path, monkeypatch):
    plan, cases = inputs
    client = runner("")
    original_billing = client.billing
    outside = Decimal("0.003690000")
    key_has_posted = False

    def billing():
        base = original_billing()
        base = base.model_copy(
            update={
                "key_limit_usd": base.key_limit_usd + Decimal(5),
                "key_remaining_usd": base.key_remaining_usd + Decimal(5),
            }
        )
        if client.requests < 168:
            return base
        key_cost = outside if key_has_posted else Decimal(0)
        return base.model_copy(
            update={
                "key_usage_usd": base.key_usage_usd + key_cost,
                "key_remaining_usd": base.key_remaining_usd - key_cost,
                "account_usage_usd": base.account_usage_usd + outside,
            }
        )

    monkeypatch.setattr(client, "billing", billing)
    root = tmp_path / "parent-168"
    start = preflight(plan, client)
    collect(plan, cases, root, client, start, clock=lambda: client.now, pause=client.wait)
    report = verify_run(plan, cases, root)
    assert report.ending.reason == request169.STOP_REASON
    assert report.logical_actions == report.dispatch_markers == client.requests == 168
    assert report.held_usd == 0
    key_has_posted = True
    return client, root, client.billing(), outside


def _request169_recovery(inputs, stopped_168):
    plan, cases = inputs
    _, parent, closing, outside = stopped_168
    report, launch, state = _initial_replay(plan, cases, parent)
    return report, request169._recover(plan, cases, launch, state, closing, outside)


def test_request_169_preserves_all_actions_and_dispatches_the_exact_suffix(
    inputs, stopped_168, tmp_path, monkeypatch
):
    plan, cases = inputs
    client, parent, _, _ = stopped_168
    old_journal = (parent / "journal.sqlite3").read_bytes()
    old_report, recovered = _request169_recovery(inputs, stopped_168)
    proposal = recovered.proposal
    assert proposal.preserved_actions == 168 and proposal.next_physical == 169
    assert proposal.settled_usd == Decimal("0.0168") and proposal.held_usd == 0
    assert proposal.outside_usd == Decimal("0.003690000")
    assert proposal.remaining_cap_usd == Decimal("4.9832")
    client.fault = "pending170"
    target = tmp_path / "synthetic-suffix-169"
    monkeypatch.setattr(request169, "TARGET", target)
    request169._collect(plan, cases, recovered, client, clock=lambda: client.now, pause=client.wait)
    _, fresh = _request169_recovery(inputs, stopped_168)
    report = request169.verify_segment(plan, cases, fresh)
    assert report.source == "synthetic_qa_fixture" and report.review_status == "review_pending"
    assert report.ending.reason == "generation_settlement_unavailable"
    assert report.logical_actions == 169 and report.dispatch_markers == client.requests == 170
    assert report.settled_usd == report.last_account_reconciled_usd == Decimal("0.0169")
    assert report.held_usd == proposal.reserve_usd
    assert [e for t in report.trace for e in t.entries if e.physical <= 168] == [
        e for t in old_report.trace for e in t.entries
    ]
    with sqlite3.connect(target / "journal.sqlite3") as db:
        rows = db.execute("SELECT physical, body FROM turn ORDER BY physical").fetchall()
        audit_count = db.execute("SELECT count(*) FROM billing_wire").fetchone()
    assert [p for p, _ in rows] == [169, 170] and audit_count == (4,)
    assert Turn.model_validate_json(rows[0][1]).request_sha256 == proposal.request_sha256
    assert (parent / "journal.sqlite3").read_bytes() == old_journal


@pytest.mark.parametrize("fault", ["receipt", "billing"])
def test_request_169_refuses_changed_receipt_or_fresh_counter_before_dispatch(
    inputs, stopped_168, tmp_path, monkeypatch, fault
):
    plan, cases = inputs
    client, _, _, _ = stopped_168
    _, recovered = _request169_recovery(inputs, stopped_168)
    target = tmp_path / "blocked-169"
    monkeypatch.setattr(request169, "TARGET", target)
    if fault == "billing":
        client.usage += 1
    else:
        client.fault = "receipt"
    with pytest.raises(CollectionBlocked, match="Fresh route, receipt, billing"):
        request169._collect(plan, cases, recovered, client)
    assert client.requests == 168 and not target.exists()


@pytest.mark.parametrize("fault", ["none", "old_id", "wrong_amount", "account_drift", "wrong_key"])
def test_request_169_requires_itemized_charge_and_exact_counter_agreement(
    inputs, stopped_168, fault
):
    plan, cases = inputs
    _, root, closing, outside = stopped_168
    _, launch, state = _initial_replay(plan, cases, root)
    study = {
        item.settlement.generation.meter.generation: item.settlement.generation
        for items in state.grouped.values()
        for item in items
        if item.settlement is not None
    }
    assert state.last is not None and state.last.settlement is not None
    start = launch.preflight.checked_at
    first = start + timedelta(seconds=6)
    row = Row(
        generation_id="gen-fixture-external",
        created_at=start + timedelta(seconds=1),
        model="fixture",
        provider="Moonshot AI",
        key_label="other-key" if fault == "wrong_key" else "project-key",
        prompt_tokens=1,
        completion_tokens=1,
        cost_usd=outside + Decimal("1e-9") if fault == "wrong_amount" else outside,
        is_byok=False,
    )
    csv = (
        "Generation ID,API Key,Value,% of Total\n"
        + "".join(f"{gid},project-key,{r.meter.cost_usd},0\n" for gid, r in study.items())
        + f"{row.generation_id},{row.key_label},{row.cost_usd},0\n"
    ).encode()
    if fault == "account_drift":
        closing = closing.model_copy(
            update={"account_usage_usd": closing.account_usage_usd + Decimal("1e-9")}
        )
    samples = tuple(
        request56_attributed.Sample(checked_at=first + timedelta(seconds=i), billing=closing)
        for i in (0, 5, 10, 15)
    )
    probe = request169.CounterProbe(
        schema_version="m17-request169-read-only-counter-1",
        paid_calls=0,
        review_status="review_pending",
        samples=(samples[2], samples[3]),
    )
    evidence = request169.Attribution(
        schema_version="m17-request169-billing-evidence-1",
        review_status="review_pending",
        paid_calls=0,
        checked_at=samples[3].checked_at,
        prior_audit_sha256="0" * 64,
        counter_probe_sha256="1" * 64,
        activity_csv_sha256=digest(csv),
        outside_receipt=row,
        request_168_receipt=state.last.settlement.generation,
        confirming_billing=closing,
    )
    historical = state.seen | ({row.generation_id} if fault == "old_id" else set())
    args = (launch, study, historical, (samples[0], samples[1]), probe, evidence, csv)
    if fault == "none":
        assert request169.reconcile(*args) == closing
    else:
        with pytest.raises(PackError):
            request169.reconcile(*args)


def test_request_169_requires_owner_pin_before_loading_provider(monkeypatch, capsys):
    monkeypatch.setattr(request169.approval, "APPROVED_REQUEST169_SHA256", None)
    monkeypatch.setattr(request169, "LiveClient", lambda _: pytest.fail("provider was initialised"))
    monkeypatch.setattr(request169, "load_inputs", lambda *args: pytest.fail("inputs were loaded"))
    monkeypatch.setattr(sys, "argv", ["request169", "resume", "--approved-sha256", "a" * 64])
    with pytest.raises(SystemExit) as stopped:
        request169.main()
    assert stopped.value.code == 1 and "approval" in capsys.readouterr().err


def test_request_199_preserves_the_applied_prefix_and_checks_the_first_new_request(
    inputs, runner, tmp_path, monkeypatch
):
    plan, cases = inputs
    client = runner("")
    original_billing = client.billing
    outside_at_stop = Decimal("0.004761")
    outside_total = Decimal("0.0307194")
    posted = False

    def billing():
        base = original_billing()
        account_cost = (
            (outside_total if posted else outside_at_stop) if client.requests >= 198 else 0
        )
        key_cost = outside_total if posted else 0
        return base.model_copy(
            update={
                "key_limit_usd": base.key_limit_usd + 5,
                "key_remaining_usd": base.key_remaining_usd + 5 - key_cost,
                "key_usage_usd": base.key_usage_usd + key_cost,
                "account_usage_usd": base.account_usage_usd + account_cost,
            }
        )

    monkeypatch.setattr(client, "billing", billing)
    parent = tmp_path / "synthetic-parent-198"
    collect(
        plan,
        cases,
        parent,
        client,
        preflight(plan, client),
        clock=lambda: client.now,
        pause=client.wait,
    )
    posted = True
    observed = client.billing()
    parent_bytes = (parent / "journal.sqlite3").read_bytes()
    report, launch, state = _initial_replay(plan, cases, parent)
    assert report.logical_actions == report.dispatch_markers == client.requests == 198
    assert report.ending.reason == request199.STOP_REASON
    recovery = request199._recover(plan, cases, launch, state, observed, outside_total)
    proposal = recovery.proposal
    assert proposal.next_physical == 199 and proposal.preserved_actions == 198
    assert proposal.settled_usd == Decimal("0.0198") and proposal.held_usd == 0
    assert proposal.remaining_cap_usd == Decimal("4.9802")
    target = tmp_path / "synthetic-suffix-199"
    monkeypatch.setattr(request199, "TARGET", target)
    client.fault = "receipt"
    with pytest.raises(CollectionBlocked, match="Fresh route, receipt, billing"):
        request199._collect(plan, cases, recovery, client)
    assert client.requests == 198 and not target.exists()
    client.fault = "pending200"
    request199._collect(plan, cases, recovery, client, clock=lambda: client.now, pause=client.wait)
    _, launch, state = _initial_replay(plan, cases, parent)
    fresh = request199._recover(plan, cases, launch, state, observed, outside_total)
    linked = request199.verify_segment(plan, cases, fresh)
    assert linked.source == "synthetic_qa_fixture" and linked.review_status == "review_pending"
    assert linked.ending.reason == "generation_settlement_unavailable"
    assert linked.logical_actions == 199 and linked.dispatch_markers == client.requests == 200
    assert linked.settled_usd == linked.last_account_reconciled_usd == Decimal("0.0199")
    assert linked.held_usd == proposal.reserve_usd
    assert [e for t in linked.trace for e in t.entries if e.physical <= 198] == [
        e for t in report.trace for e in t.entries
    ]
    with sqlite3.connect(target / "journal.sqlite3") as db:
        rows = db.execute("SELECT physical, body FROM turn ORDER BY physical").fetchall()
    assert [p for p, _ in rows] == [199, 200]
    assert Turn.model_validate_json(rows[0][1]).request_sha256 == proposal.request_sha256
    assert (parent / "journal.sqlite3").read_bytes() == parent_bytes


@pytest.mark.parametrize("fault", ["none", "old_id", "wrong_provider", "late", "account_drift"])
def test_request_199_reconciles_all_itemized_charges_with_both_counters(inputs, runner, fault):
    plan, _ = inputs
    client = runner("")
    evidence = preflight(plan, client)
    launch = Launch(
        source="synthetic_qa_fixture",
        preflight=evidence,
        preflight_sha256=digest(encode(evidence)),
        run_id="1" * 64,
    )
    start = evidence.checked_at
    study = client.controls[0]
    rows = tuple(
        Row(
            generation_id=f"gen-outside-fixture-{i}",
            created_at=start + timedelta(seconds=20 if i == 1 and fault == "late" else i + 1),
            model="fixture",
            provider="Other" if i == 1 and fault == "wrong_provider" else "Moonshot AI",
            key_label="project-key",
            prompt_tokens=1,
            completion_tokens=1,
            cost_usd=cost,
            is_byok=False,
        )
        for i, cost in enumerate((Decimal("0.004761"), Decimal("0.0259584")))
    )
    total = study.meter.cost_usd + sum(r.cost_usd for r in rows)
    before = evidence.after
    closing = before.model_copy(
        update={
            "key_usage_usd": before.key_usage_usd + total,
            "key_remaining_usd": before.key_remaining_usd - total,
            "account_usage_usd": before.account_usage_usd
            + (total + Decimal("1e-9") if fault == "account_drift" else total),
        }
    )
    csv = (
        "Generation ID,API Key,Value,% of Total\n"
        f"{study.meter.generation},project-key,{study.meter.cost_usd},0\n"
        + "".join(f"{r.generation_id},project-key,{r.cost_usd},0\n" for r in rows)
    ).encode()
    samples = [
        request56_attributed.Sample(checked_at=start + timedelta(seconds=i), billing=closing)
        for i in (5, 10, 15, 20, 25, 30)
    ]
    probe = request199.CounterProbe(
        schema_version="m17-request199-counter-1",
        paid_calls=0,
        review_status="review_pending",
        samples=(samples[2], samples[3]),
    )
    attribution = request199.Attribution(
        schema_version="m17-request199-billing-attribution-1",
        paid_calls=0,
        review_status="review_pending",
        prior_audit_sha256="0" * 64,
        counter_probe_sha256="1" * 64,
        activity_sha256=digest(csv),
        outside_receipts=rows,
        request_198_receipt=study,
        samples=(samples[4], samples[5]),
    )
    known = {rows[0].generation_id} if fault == "old_id" else set()
    args = (
        launch,
        {study.meter.generation: study},
        known,
        (samples[0], samples[1]),
        probe,
        attribution,
        csv,
    )
    if fault == "none":
        assert request199.reconcile(*args) == closing
    else:
        with pytest.raises(PackError):
            request199.reconcile(*args)


def test_request_199_requires_approval_before_provider_setup(monkeypatch, capsys):
    monkeypatch.setattr(request199.approval, "APPROVED_REQUEST199_SHA256", None)
    monkeypatch.setattr(request199, "LiveClient", lambda _: pytest.fail("provider was initialised"))
    monkeypatch.setattr(request199, "load_inputs", lambda *args: pytest.fail("inputs were loaded"))
    monkeypatch.setattr(sys, "argv", ["request199", "resume", "--approved-sha256", "a" * 64])
    with pytest.raises(SystemExit) as stopped:
        request199.main()
    assert stopped.value.code == 1 and "approval" in capsys.readouterr().err


def test_request_215_preserves_the_entire_prefix_and_starts_with_the_bound_body(
    inputs, runner, tmp_path, monkeypatch
):
    plan, cases = inputs
    client = runner("")
    original_billing = client.billing
    stop_delta = Decimal("0.008734956")
    total = Decimal("0.121126800")
    posted = False

    def billing():
        base = original_billing()
        account_cost = (total if posted else stop_delta) if client.requests >= 214 else 0
        key_cost = total if posted else 0
        return base.model_copy(
            update={
                "key_limit_usd": base.key_limit_usd + 5,
                "key_remaining_usd": base.key_remaining_usd + 5 - key_cost,
                "key_usage_usd": base.key_usage_usd + key_cost,
                "account_usage_usd": base.account_usage_usd + account_cost,
            }
        )

    monkeypatch.setattr(client, "billing", billing)
    parent = tmp_path / "synthetic-parent-214"
    collect(
        plan,
        cases,
        parent,
        client,
        preflight(plan, client),
        clock=lambda: client.now,
        pause=client.wait,
    )
    posted = True
    original = (parent / "journal.sqlite3").read_bytes()
    report, launch, state = _initial_replay(plan, cases, parent)
    assert report.logical_actions == report.dispatch_markers == client.requests == 214
    assert report.ending.reason == request215.STOP_REASON
    reconciliation = request215.Reconciled(client.billing(), total, Decimal("0.039511200"), 54)
    recovered = request215._recover(plan, cases, launch, state, reconciliation)
    proposal = recovered.proposal
    assert proposal.next_physical == 215 and proposal.preserved_actions == 214
    assert proposal.settled_usd == Decimal("0.0214") and proposal.held_usd == 0
    assert proposal.remaining_cap_usd == Decimal("4.9786")
    target = tmp_path / "synthetic-child-215"
    monkeypatch.setattr(request215, "TARGET", target)
    client.fault = "receipt"
    with pytest.raises(CollectionBlocked, match="Fresh route, receipt, billing"):
        request215._collect(plan, cases, recovered, client)
    assert client.requests == 214 and not target.exists()
    client.fault = "pending216"
    request215._collect(plan, cases, recovered, client, clock=lambda: client.now, pause=client.wait)
    _, launch, state = _initial_replay(plan, cases, parent)
    fresh = request215._recover(plan, cases, launch, state, reconciliation)
    replay = request215.verify_segment(plan, cases, fresh)
    assert replay.source == "synthetic_qa_fixture" and replay.review_status == "review_pending"
    assert replay.ending.reason == "generation_settlement_unavailable"
    assert replay.logical_actions == 215 and replay.dispatch_markers == client.requests == 216
    assert replay.settled_usd == replay.last_account_reconciled_usd == Decimal("0.0215")
    assert replay.held_usd == proposal.reserve_usd
    assert [e for t in replay.trace for e in t.entries if e.physical <= 214] == [
        e for t in report.trace for e in t.entries
    ]
    with sqlite3.connect(target / "journal.sqlite3") as db:
        rows = db.execute("SELECT physical, body FROM turn ORDER BY physical").fetchall()
    assert [p for p, _ in rows] == [215, 216]
    assert Turn.model_validate_json(rows[0][1]).request_sha256 == proposal.request_sha256
    assert (parent / "journal.sqlite3").read_bytes() == original


def test_request_233_preserves_prefix_and_finishes_all_assignments(
    inputs, runner, tmp_path, monkeypatch
):
    plan, cases = inputs
    client = runner("")
    regular_billing = client.billing

    def drifting_billing():
        sample = regular_billing()
        if client.requests >= 232:
            return sample.model_copy(update={"account_usage_usd": sample.account_usage_usd + 1})
        return sample

    monkeypatch.setattr(client, "billing", drifting_billing)
    parent = tmp_path / "parent-232"
    collect(
        plan,
        cases,
        parent,
        client,
        preflight(plan, client),
        clock=lambda: client.now,
        pause=client.wait,
    )
    before = (parent / "journal.sqlite3").read_bytes()
    original, launch, prefix = _initial_replay(plan, cases, parent)
    assert original.logical_actions == client.requests == 232
    recovery = request233._recover(plan, cases, launch, prefix)
    assert recovery.proposal.next_physical == 233
    client.usage = 0
    monkeypatch.setattr(client, "billing", regular_billing)

    def qualify(plan, inference, history, *, prior, reconciled, anchor, record):
        assert anchor == recovery.proposal.anchor
        transport = request56.PrecisionClient(inference, record)
        evidence = preflight(plan, transport, prior=prior)
        assert transport.billing() == evidence.after
        return transport, evidence

    monkeypatch.setattr(request233.dedicated, "qualify", qualify)
    target = tmp_path / "child-233"
    monkeypatch.setattr(request233, "TARGET", target)
    request233._collect(
        plan, cases, recovery, client, client, clock=lambda: client.now, pause=client.wait
    )
    _, launch, prefix = _initial_replay(plan, cases, parent)
    recovered = request233._recover(plan, cases, launch, prefix)
    report = request233.verify_segment(plan, cases, recovered)
    assert report.ending.reason == "complete" and report.account_reconciled
    assert report.logical_actions == report.dispatch_markers == client.requests == 567
    assert len(report.trace) == 24 and all(row.score.reward == 1 for row in report.trace)
    assert [
        entry for trace in report.trace for entry in trace.entries if entry.physical <= 232
    ] == [entry for trace in original.trace for entry in trace.entries]
    first = next(
        entry for trace in report.trace for entry in trace.entries if entry.physical == 233
    )
    assert first.request_sha256 == recovered.proposal.request_sha256
    assert (parent / "journal.sqlite3").read_bytes() == before


def test_request_234_applies_only_matching_late_receipt_and_finishes_phase(
    inputs, runner, tmp_path
):
    plan, cases = inputs
    client = runner("pending233")
    root = tmp_path / "stopped-233"
    collect(
        plan,
        cases,
        root,
        client,
        preflight(plan, client),
        clock=lambda: client.now,
        pause=client.wait,
    )
    journal_bytes = (root / "journal.sqlite3").read_bytes()
    report, launch, state = _initial_replay(plan, cases, root)
    assert (report.dispatch_markers, report.logical_actions) == (233, 232)
    assert report.ending.reason == request234.STOP_REASON
    client.fault = ""
    late = client.lookups("gen-m17-test-233")[-1].receipt
    assert late is not None
    receipt = Receipt(generation=late)
    with pytest.raises(PackError, match="exactly one unapplied"):
        request234._restore(plan, state, receipt.model_copy(update={"cancelled": True}))
    with pytest.raises(CollectionBlocked):
        request234._restore(plan, state, Receipt(generation=client.controls[0]))
    recovered = request234._restore(plan, state, receipt)
    assert recovered.physical == state.logical == 233 and state.held == 0
    assert recovered.step_sha256 is not None
    with pytest.raises(PackError, match="exactly one unapplied"):
        request234._restore(plan, state, receipt)

    evidence = preflight(plan, client, prior=state.settled)
    suffix_launch = launch.model_copy(
        update={"preflight": evidence, "preflight_sha256": digest(encode(evidence))}
    )
    row = plan.ordered[state.position]
    first_sha = digest(request234._worker(state, cases, suffix_launch, row).request(plan))
    with request234._db(tmp_path / "suffix", fresh=True) as db:
        end = request234._drive(
            db,
            plan,
            cases,
            client,
            suffix_launch,
            state,
            lambda: client.now,
            client.wait,
            None,
            first_request_sha256=first_sha,
        )
        assert db.execute("select min(physical), max(physical) from turn").fetchone() == (234, 567)
    assert end.reason == "complete" and client.requests == 567
    assert (root / "journal.sqlite3").read_bytes() == journal_bytes


def test_request_234_waits_for_late_receipt_using_only_get(runner, monkeypatch):
    client = runner("")
    original = client._request

    def delay_receipt(path, *, body=None, authenticated=True):
        assert path.startswith("/generation?") and body is None
        if client.now < 600:
            raise ProviderHTTPFailure(404, {"status": 404})
        return original(path, body=body, authenticated=authenticated)

    monkeypatch.setattr(client, "_request", delay_receipt)
    transport = request234._ReceiptWait(client, lambda _: None, lambda: client.now, client.wait)
    events = transport.lookups(client.control_ids[0])
    assert len(events) == 9 and all(event.outcome == "pending" for event in events[:-1])
    assert events[-1].receipt == client.controls[0] and events[-1].elapsed_ms == 715000
    assert client.requests == 0


def test_request_234_separates_shared_account_usage_from_dedicated_charge(runner):
    client = runner("")
    before = client.billing()
    cost = Decimal("0.003642484")
    after = before.model_copy(
        update={
            "key_usage_usd": cost,
            "key_remaining_usd": before.key_remaining_usd - cost,
            "account_usage_usd": before.account_usage_usd + cost + Decimal("0.121091400"),
        }
    )
    assert request234._posted_on_dedicated_key(before, after, cost)
    inconsistent = after.model_copy(update={"key_usage_usd": cost + Decimal("0.0001")})
    assert not request234._posted_on_dedicated_key(before, inconsistent, cost)
    lagged = after.model_copy(update={"account_usage_usd": before.account_usage_usd})
    assert not request234._posted_on_dedicated_key(before, lagged, cost)


@pytest.mark.parametrize("fault", ["none", "old_id", "drift", "incompatible"])
def test_request_215_reconciles_the_final_balance_without_claiming_exact_old_postings(
    inputs, runner, fault
):
    plan, _ = inputs
    client = runner("")
    evidence = preflight(plan, client)
    launch = Launch(
        source="synthetic_qa_fixture",
        preflight=evidence,
        preflight_sha256=digest(encode(evidence)),
        run_id="1" * 64,
    )
    start = evidence.checked_at
    receipt = client.controls[0]
    rows = tuple(
        Row(
            generation_id=f"gen-fixture-{i}",
            created_at=start + timedelta(seconds=12 if i == 3 else i + 1),
            model="fixture",
            provider="Moonshot AI",
            key_label="project-key",
            prompt_tokens=1,
            completion_tokens=1,
            cost_usd=Decimal(cost),
            is_byok=False,
        )
        for i, cost in enumerate(("0.003", "0.002", "0.001", "0.005"))
    )

    def sample(seconds, key_outside, account_outside):
        base = evidence.after
        key_cost = receipt.meter.cost_usd + Decimal(key_outside)
        account_cost = receipt.meter.cost_usd + Decimal(account_outside)
        bill = base.model_copy(
            update={
                "key_usage_usd": base.key_usage_usd + key_cost,
                "key_remaining_usd": base.key_remaining_usd - key_cost,
                "account_usage_usd": base.account_usage_usd + account_cost,
            }
        )
        return request56_attributed.Sample(
            checked_at=start + timedelta(seconds=seconds), billing=bill
        )

    old = "0.0035" if fault == "incompatible" else "0.003"
    archive = (sample(4, old, old), sample(9, old, old))
    probe = request215.CounterProbe(
        schema_version="m17-request215-counter-1",
        paid_calls=0,
        review_status="review_pending",
        samples=(sample(10, "0.004", "0.005"), sample(15, "0.007", "0.006")),
    )
    csv = (
        "Generation ID,API Key,Value,% of Total\n"
        f"{receipt.meter.generation},project-key,{receipt.meter.cost_usd},0\n"
        + "".join(f"{r.generation_id},project-key,{r.cost_usd},0\n" for r in rows)
    ).encode()
    final_account = "0.011000001" if fault == "drift" else "0.011"
    attribution = request215.Attribution(
        schema_version="m17-request215-billing-attribution-1",
        paid_calls=0,
        review_status="review_pending",
        prior_audit_sha256="0" * 64,
        counter_probe_sha256="1" * 64,
        activity_sha256=digest(csv),
        window_end=start + timedelta(seconds=18),
        outside_receipts=tuple(
            request215.ReceiptDetail(receipt=r, generation_time_ms=10, latency_ms=20) for r in rows
        ),
        request_214_receipt=receipt,
        samples=(sample(20, "0.011", final_account), sample(25, "0.011", final_account)),
    )
    known = {rows[0].generation_id} if fault == "old_id" else set()
    args = (launch, {receipt.meter.generation: receipt}, known, archive, probe, attribution, csv)
    if fault == "none":
        result = request215.reconcile(*args)
        assert result.archived_gap_usd == Decimal("0.003")
        assert result.outside_usd == Decimal("0.011") and result.archived_compatible_subsets == 2
    else:
        with pytest.raises(PackError):
            request215.reconcile(*args)


def test_request_215_requires_owner_approval_before_provider_setup(monkeypatch, capsys):
    monkeypatch.setattr(request215.approval, "APPROVED_REQUEST215_SHA256", None)
    monkeypatch.setattr(request215, "LiveClient", lambda _: pytest.fail("provider was initialised"))
    monkeypatch.setattr(request215, "load_inputs", lambda *args: pytest.fail("inputs were loaded"))
    monkeypatch.setattr(sys, "argv", ["request215", "resume", "--approved-sha256", "a" * 64])
    with pytest.raises(SystemExit) as stopped:
        request215.main()
    assert stopped.value.code == 1 and "approval" in capsys.readouterr().err
