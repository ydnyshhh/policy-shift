"""Prepare and verify the local Kimi K3 smoke binding and request bytes."""

from argparse import ArgumentParser
from hashlib import sha256
from pathlib import Path

from pydantic import JsonValue

from policyshift.core import canonical_json
from policyshift.dataset import PackError, _json_line, _read
from policyshift.experiments.protocol import expected_plan, plan_files, verify
from policyshift.smoke.collector import (
    APPROVED_ASSIGNMENTS,
    ENDPOINT,
    PLAN_SHA256,
    REQUEST_LIMIT,
    SOURCE_COMMIT,
    CollectionBlocked,
    messages_for,
)
from policyshift.workflow_runtime import WorkflowObservation

MODEL = "moonshotai/kimi-k3"
UPSTREAM_MODEL = "moonshotai/kimi-k3-20260715"
PROVIDER = "Wafer"
PROVIDER_SLUG = "wafer/us"
CONTEXT_TOKENS = 1_048_576
COMPLETION_TOKENS = 2_048
MAX_BODY_BYTES = 12 * 1024
PROPOSED_CAP_MICROS = 2_250_000
PROMPT_USD_PER_MILLION = 0.276
COMPLETION_USD_PER_MILLION = 9.60


def request_body(observation: WorkflowObservation) -> bytes:
    """Return the exact bytes admitted by the local limit for this binding."""
    body = canonical_json(
        {
            "model": MODEL,
            "messages": messages_for(observation),
            "temperature": 0,
            "top_p": 1,
            "reasoning": {"effort": "low"},
            "max_tokens": COMPLETION_TOKENS,
            "response_format": {"type": "json_object"},
            "stream": False,
            "provider": {
                "only": [PROVIDER_SLUG],
                "allow_fallbacks": False,
                "require_parameters": True,
                "zdr": True,
                "max_price": {
                    "prompt": PROMPT_USD_PER_MILLION,
                    "completion": COMPLETION_USD_PER_MILLION,
                    "request": 0,
                },
            },
        }
    )
    if len(body) > MAX_BODY_BYTES:
        raise CollectionBlocked("request_body_exceeds_byte_limit")
    return body


def binding(config: Path, dataset: Path, qa: Path, frozen: Path) -> dict[str, JsonValue]:
    plan = expected_plan(config, dataset, qa, SOURCE_COMMIT)
    verify(plan, frozen)
    protocol = plan.protocol
    if (
        protocol.protocol_id != "policyshift-pilot-v2"
        or protocol.max_input_tokens_per_call != CONTEXT_TOKENS
        or protocol.max_output_tokens_per_call != COMPLETION_TOKENS
        or protocol.request_timeout_seconds != 60
    ):
        raise PackError("The frozen plan does not match the Kimi smoke settings.")
    smoke = tuple(row for row in plan.assignments if row.phase == "smoke")
    if tuple(row.task_id for row in smoke) != tuple(task_id for _, task_id in APPROVED_ASSIGNMENTS):
        raise PackError("The Kimi smoke requires the same three tasks in order as the v1 smoke.")
    return {
        "schema_version": "1.0",
        "binding_id": "m9-kimi-k3-smoke-v2",
        "parent_pilot_sha256": PLAN_SHA256,
        "pilot_sha256": sha256(plan_files(plan)["pilot.json"]).hexdigest(),
        "request_tooling_sha256": {
            name: sha256(_read(Path(__file__).with_name(name))).hexdigest()
            for name in ("kimi.py", "collector.py")
        },
        "model": MODEL,
        "upstream_model": UPSTREAM_MODEL,
        "endpoint": ENDPOINT,
        "provider": PROVIDER,
        "provider_slug": PROVIDER_SLUG,
        "reasoning_effort": "low",
        "input_admission": "canonical_request_bytes",
        "max_request_body_bytes": MAX_BODY_BYTES,
        "metered_input_tokens": "provider_usage",
        "provider_context_tokens": CONTEXT_TOKENS,
        "max_completion_tokens": COMPLETION_TOKENS,
        "request_limit": REQUEST_LIMIT,
        "pricing_date": "2026-11-28",
        "pricing_usd_per_million": {
            "prompt": PROMPT_USD_PER_MILLION,
            "cached_prompt": 0.13,
            "completion": COMPLETION_USD_PER_MILLION,
        },
        "spend_guard": "dedicated_openrouter_key_limit_without_reset_including_byok",
        "proposed_cap_micros": PROPOSED_CAP_MICROS,
        "approved_cap_micros": 0,
        "status": "not_run",
        "review_status": "review_pending",
        "assignments": [
            {"assignment_id": row.assignment_id, "task_id": row.task_id} for row in smoke
        ],
    }


def main() -> None:
    parser = ArgumentParser(description=__doc__)
    for flag in ("config", "dataset", "qa", "plan", "binding"):
        parser.add_argument(f"--{flag}", type=Path, required=True)
    parser.add_argument("--verify", action="store_true")
    args = parser.parse_args()
    payload = _json_line(binding(args.config, args.dataset, args.qa, args.plan))
    if args.verify:
        if _read(args.binding) != payload:
            raise PackError("The saved binding differs from the verified Kimi smoke setup.")
    else:
        with args.binding.open("xb") as stream:
            stream.write(payload)
    print(payload.decode("utf-8").rstrip())


if __name__ == "__main__":
    main()
