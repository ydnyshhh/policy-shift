"""Check the approved smoke cohort without contacting the provider."""

from argparse import ArgumentParser
from os import getenv
from pathlib import Path

from policyshift.core import canonical_json
from policyshift.smoke.collector import (
    CAP_MICROS,
    ENDPOINT,
    MODEL,
    PLAN_SHA256,
    PROVIDER,
    TIMEOUT_SECONDS,
    load_smoke,
)


def main() -> None:
    parser = ArgumentParser(description=__doc__)
    for flag in ("dataset", "qa", "config", "plan"):
        parser.add_argument(f"--{flag}", type=Path, required=True)
    args = parser.parse_args()
    cohort = load_smoke(args.dataset, args.qa, args.config, args.plan)
    blockers = ["openrouter_approval_pending", "model_aware_input_counter_unavailable"]
    if not getenv("OPENROUTER_API_KEY", "").strip():
        blockers.insert(0, "missing_api_key")
    result = {
        "status": "not_run",
        "review_status": "review_pending",
        "model": MODEL,
        "provider": PROVIDER,
        "endpoint": ENDPOINT,
        "pilot_sha256": PLAN_SHA256,
        "proposed_cap_micros": CAP_MICROS,
        "approved_cap_micros": 0,
        "request_timeout_seconds": TIMEOUT_SECONDS,
        "assignments": [task.assignment_id for task in cohort],
        "requests": 0,
        "spend_micros": 0,
        "blockers": blockers,
    }
    print(canonical_json(result).decode("utf-8"))


if __name__ == "__main__":
    main()
