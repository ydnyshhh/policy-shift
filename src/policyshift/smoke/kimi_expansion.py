"""Freeze or verify the offline, approval-pending Kimi v4 expansion plan."""

from argparse import ArgumentParser
from collections import Counter
from decimal import Decimal
from hashlib import sha256
from json import loads
from pathlib import Path

from pydantic import JsonValue

from policyshift.core import unique_json_keys
from policyshift.dataset import PackError, _json_line, _read, _write_tree
from policyshift.experiments.protocol import FrozenPilot
from policyshift.smoke import kimi, kimi_live, kimi_v4, kimi_v4_live
from policyshift.smoke.collector import ENDPOINT, SmokeTask
from policyshift.smoke.kimi_transport import (
    CACHE_PRICE,
    COMPLETION_PRICE,
    MICROS,
    PROMPT_PRICE,
    REQUEST_RESERVE_USD,
)

MODEL_SLOT = 1
PROPOSED_CAP_USD = Decimal("12.00")
SMOKE_FILES = (
    "summary.json",
    "turns.jsonl",
    "trace-audit.json",
    "billing-audit.json",
    "key-settlement.json",
)


def _validate_route(snapshot: dict[str, JsonValue]) -> None:
    if (
        snapshot.get("model") != kimi.MODEL
        or snapshot.get("provider_slug") != kimi.PROVIDER_SLUG
        or snapshot.get("upstream_model") != kimi.UPSTREAM_MODEL
        or snapshot.get("context_tokens") != kimi.CONTEXT_TOKENS
        or snapshot.get("ready") is not True
        or snapshot.get("structured_outputs") is not True
        or snapshot.get("zero_data_retention") is not True
        or snapshot.get("pricing_usd_per_token")
        != {
            "prompt": format(PROMPT_PRICE / MICROS, "f"),
            "completion": format(COMPLETION_PRICE / MICROS, "f"),
            "input_cache_read": format(CACHE_PRICE / MICROS, "f"),
        }
    ):
        raise PackError(
            "The catalog snapshot does not match the approved-route candidate and rates."
        )


def _smoke_evidence(
    cohort: tuple[SmokeTask, ...], smoke: Path, approval: bytes
) -> dict[str, JsonValue]:
    raw = {name: _read(smoke / name) for name in SMOKE_FILES}
    summary = loads(raw["summary.json"], object_pairs_hook=unique_json_keys)
    trace = loads(raw["trace-audit.json"], object_pairs_hook=unique_json_keys)
    billing = loads(raw["billing-audit.json"], object_pairs_hook=unique_json_keys)
    key = loads(raw["key-settlement.json"], object_pairs_hook=unique_json_keys)
    journal = [
        loads(line, object_pairs_hook=unique_json_keys) for line in raw["turns.jsonl"].splitlines()
    ]
    replayed = kimi_live.replay(cohort, smoke / "turns.jsonl", make_context=kimi_v4.PublicProgress)
    usage = [row for row in journal if row["event"] == "usage_observed"]
    charges = {row["generation_id"]: Decimal(row["cost_usd"]) for row in usage}
    bills = {
        row["generation_id"]: Decimal(row["cost_usd"])
        for row in billing["records"]
        if row["matches"]
    }
    observed = sum(charges.values(), Decimal(0))
    count = summary["requests"]
    if (
        summary["binding_sha256"] != sha256(approval).hexdigest()
        or summary["source"] != "openrouter"
        or summary["model"] != kimi.MODEL
        or summary["provider_slug"] != kimi.PROVIDER_SLUG
        or summary["status"] != "completed"
        or summary["review_status"] != "review_pending"
        or summary["failure"] is not None
        or tuple(row["assignment_id"] for row in summary["assignments"])
        != tuple(task.assignment_id for task in cohort)
        or replayed != {row["assignment_id"]: row["evaluation"] for row in summary["assignments"]}
        or len(replayed) != 3
        or any(not row["score_valid"] for row in replayed.values())
        or trace["trace_sha256"] != sha256(raw["turns.jsonl"]).hexdigest()
        or count != summary["settled_requests"]
        or count != len(usage)
        or count != len(charges)
        or count != billing["checked"]
        or count != billing["matched"]
        or count != len(billing["records"])
        or charges != bills
        or not key["matches"]
        or any(
            Decimal(field) != observed
            for field in (
                summary["observed_cost_usd"],
                billing["usage_receipts_total_usd"],
                key["settled_key_usage_delta_usd"],
            )
        )
        or Decimal(key["byok_usage_delta_usd"]) != 0
        or Decimal(summary["unsettled_reservation_usd"]) != 0
    ):
        raise PackError(
            "The completed v4 smoke did not reconcile with its replay and billing evidence."
        )
    return {
        "assignments": [task.assignment_id for task in cohort],
        "terminal_replays": len(replayed),
        "request_count": count,
        "settled_cost_usd": str(observed),
        "evidence_sha256": {name: sha256(contents).hexdigest() for name, contents in raw.items()},
    }


def _assignments(plan: FrozenPilot) -> tuple[list[dict[str, JsonValue]], int]:
    tasks = {task.task_id: task for task in plan.tasks}
    rows: list[dict[str, JsonValue]] = []
    requests = 0
    groups: Counter[tuple[str, int]] = Counter()
    for row in plan.assignments:
        if row.model_slot != MODEL_SLOT or row.phase != "expansion":
            continue
        task = tasks[row.task_id]
        requests += task.action_cap
        groups[(task.pair_id, row.repetition)] += 1
        rows.append(
            {
                **row.model_dump(mode="json"),
                "pair_id": task.pair_id,
                "variant": task.variant,
                "selection": task.selection.model_dump(mode="json"),
                "evaluator": task.evaluator,
                "action_schema_sha256": task.action_schema_sha256,
                "consecutive_invalid_cap": task.consecutive_invalid_cap,
                "action_cap": task.action_cap,
                "renderer": "workflow_public_progress_v4"
                if task.evaluator == "workflow-oracle-1"
                else "legacy_renderer_required",
                "status": "not_run",
            }
        )
    if len(rows) != 69 or len(groups) != 23 or set(groups.values()) != {3}:
        raise PackError("The expansion must contain 23 complete matched triplets.")
    return rows, requests


def plan_files(
    config: Path,
    dataset: Path,
    qa: Path,
    frozen: Path,
    draft: Path,
    approval: Path,
    smoke: Path,
    route: Path,
) -> dict[str, bytes]:
    route_bytes = _read(route)
    snapshot = loads(route_bytes, object_pairs_hook=unique_json_keys)
    _validate_route(snapshot)
    cohort, expected_approval = kimi_v4_live.execution_scope(config, dataset, qa, frozen, draft)
    receipt = _read(approval)
    if receipt != _json_line(expected_approval):
        raise PackError("The completed smoke approval does not match the frozen v4 binding.")
    parent = _read(frozen / "pilot.json")
    plan = FrozenPilot.model_validate_json(parent)
    evidence = _smoke_evidence(cohort, smoke, receipt)
    rows, requests = _assignments(plan)
    unrounded = (
        PROMPT_PRICE * kimi.CONTEXT_TOKENS + COMPLETION_PRICE * kimi.COMPLETION_TOKENS
    ) / MICROS
    matrix = {
        "schema_version": "1.0",
        "expansion_id": "m9-kimi-k3-v4-slot-1-expansion",
        "status": "not_run",
        "review_status": "review_pending",
        "approval_status": "pending",
        "parent_pilot_sha256": sha256(parent).hexdigest(),
        "parent_v4_binding_sha256": sha256(_read(draft)).hexdigest(),
        "smoke_approval_sha256": sha256(receipt).hexdigest(),
        "smoke_evidence": evidence,
        "dataset_sha256": plan.protocol.dataset_sha256,
        "qa_summary_sha256": plan.qa_summary_sha256,
        "runtime_source_sha256": plan.runtime_source_sha256,
        "response_schema_sha256": expected_approval["response_schema_sha256"],
        "model_slot": MODEL_SLOT,
        "model": kimi.MODEL,
        "upstream_model": kimi.UPSTREAM_MODEL,
        "endpoint": ENDPOINT,
        "provider_slug": kimi.PROVIDER_SLUG,
        "pricing_snapshot_sha256": sha256(route_bytes).hexdigest(),
        "settings": {
            "temperature": plan.protocol.temperature,
            "top_p": plan.protocol.top_p,
            "provider_seed": None,
            "reasoning_effort": "low",
            "minimum_start_interval_seconds": kimi_v4_live.START_INTERVAL_SECONDS,
            "input_body_limit_bytes": kimi.MAX_BODY_BYTES,
            "provider_context_tokens": kimi.CONTEXT_TOKENS,
            "max_completion_tokens": kimi.COMPLETION_TOKENS,
            "request_timeout_seconds": plan.protocol.request_timeout_seconds,
            "retries": 0,
            "fallbacks": False,
            "zero_data_retention": True,
        },
        "budget": {
            "currency": "USD",
            "before_tax": True,
            "assigned_request_limit": requests,
            "full_request_envelope_before_rounding_usd": str(unrounded * requests),
            "rounded_full_matrix_reservation_usd": str(REQUEST_RESERVE_USD * requests),
            "reserve_per_request_usd": str(REQUEST_RESERVE_USD),
            "proposed_spend_cap_usd": str(PROPOSED_CAP_USD),
            "approved_spend_cap_usd": "0.00",
            "stop_before_request_if_settled_cost_plus_reservation_exceeds_approved_cap": True,
        },
        "order": "frozen_manifest_order",
        "stop_collection_on": [
            "provider_failure",
            "unverified_or_discrepant_usage",
            "replay_failure",
            "spend_cap",
            "approval_withdrawn",
        ],
        "stop_assignment_on": ["simulator_terminal", "frozen_action_or_consecutive_invalid_cap"],
        "launch_dependencies": [
            "verified_expansion_launcher",
            "offline_legacy_renderer_and_replay",
            "explicit_budget_and_scope_approval",
        ],
        "assignments": rows,
    }
    body = _json_line(matrix)
    return {
        "plan.json": body,
        "pricing.json": route_bytes,
        "SHA256SUMS": (
            f"{sha256(body).hexdigest()}  plan.json\n"
            f"{sha256(route_bytes).hexdigest()}  pricing.json\n"
        ).encode("ascii"),
    }


def main() -> None:
    parser = ArgumentParser(description=__doc__)
    for flag in (
        "config",
        "dataset",
        "qa",
        "frozen",
        "draft",
        "approval",
        "smoke",
        "route",
        "output",
    ):
        parser.add_argument(f"--{flag}", type=Path, required=True)
    parser.add_argument("--verify", action="store_true")
    args = parser.parse_args()
    record = plan_files(
        args.config,
        args.dataset,
        args.qa,
        args.frozen,
        args.draft,
        args.approval,
        args.smoke,
        args.route,
    )
    if args.verify:
        if set(record) != {path.name for path in args.output.iterdir()} or any(
            _read(args.output / name) != content for name, content in record.items()
        ):
            raise PackError("Saved Kimi expansion files differ from the verified plan.")
    else:
        _write_tree(args.output, record)
    print(f"{sha256(record['plan.json']).hexdigest()}  plan.json")


if __name__ == "__main__":
    main()
