"""Run the owner's approved Kimi v4 smoke with bounded sequential requests."""

from argparse import ArgumentParser
from collections.abc import Callable
from hashlib import sha256
from json import loads
from os import getenv
from pathlib import Path
from time import monotonic, sleep

from pydantic import JsonValue

from policyshift.dataset import _json_line, _read, verify_dataset
from policyshift.smoke import kimi, kimi_live, kimi_v3, kimi_v4
from policyshift.smoke.collector import CollectionBlocked, SmokeTask, _record
from policyshift.smoke.kimi_transport import REQUEST_RESERVE_USD, OpenRouter
from policyshift.workflow import WorkflowSpec

DRAFT_BINDING_SHA256 = "e39daead8cf0bca713db45e6b5caf59e4fa707da44330d4b85d5ad3155d8cb15"
START_INTERVAL_SECONDS = 4


def paced_sender(
    send: Callable[[bytes], dict[str, object]],
    *,
    clock: Callable[[], float] = monotonic,
    wait: Callable[[float], None] = sleep,
) -> Callable[[bytes], dict[str, object]]:
    next_start = clock()

    def send_when_due(body: bytes) -> dict[str, object]:
        nonlocal next_start
        remaining = next_start - clock()
        if remaining > 0:
            wait(remaining)
        next_start = clock() + START_INTERVAL_SECONDS
        return send(body)

    return send_when_due


def execution_scope(
    config: Path, dataset: Path, qa: Path, plan: Path, frozen_draft: Path
) -> tuple[tuple[SmokeTask, ...], dict[str, JsonValue]]:
    raw = _read(frozen_draft)
    if sha256(raw).hexdigest() != DRAFT_BINDING_SHA256:
        raise CollectionBlocked("unapproved_v4_draft")
    original = loads(raw)
    rebuilt = kimi_v4.binding(config, dataset, qa, plan)
    old_sources = original.pop("tooling_sha256")
    sources = rebuilt.pop("tooling_sha256")
    assert isinstance(sources, dict)
    if original != rebuilt or {
        key: value for key, value in old_sources.items() if key != "kimi_live.py"
    } != {key: value for key, value in sources.items() if key != "kimi_live.py"}:
        raise CollectionBlocked("v4_plan_or_frozen_request_changed")
    specs = {spec.task_id: spec for spec in verify_dataset(dataset).specs}
    cohort = []
    for row in original["assignments"]:
        spec = specs[row["task_id"]]
        if not isinstance(spec, WorkflowSpec):
            raise CollectionBlocked("wrong_workflow_type")
        cohort.append(SmokeTask(row["assignment_id"], spec))
    return tuple(cohort), {
        "schema_version": "1.0",
        "source": "owner_approval_in_chat",
        "scope": "three_task_v4_smoke_only",
        "draft_binding_sha256": DRAFT_BINDING_SHA256,
        "pilot_sha256": rebuilt["pilot_sha256"],
        "response_schema_sha256": rebuilt["response_schema_sha256"],
        "route": kimi.PROVIDER_SLUG,
        "model": kimi.MODEL,
        "approved_cap_micros": kimi.PROPOSED_CAP_MICROS,
        "minimum_start_interval_seconds": START_INTERVAL_SECONDS,
        "assignments": rebuilt["assignments"],
        "tooling_sha256": {
            **sources,
            "kimi_v4_live.py": sha256(_read(Path(__file__))).hexdigest(),
        },
    }


def main() -> None:
    parser = ArgumentParser(description=__doc__)
    for flag in ("config", "dataset", "qa", "plan", "binding", "approval", "output"):
        parser.add_argument(f"--{flag}", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.output.exists():
            raise CollectionBlocked("run_output_already_exists")
        cohort, approval = execution_scope(
            args.config, args.dataset, args.qa, args.plan, args.binding
        )
        record = _json_line(approval)
        if _read(args.approval) != record:
            raise CollectionBlocked("approval_does_not_match_frozen_v4_scope")
        digest = sha256(record).hexdigest()
        client = OpenRouter(getenv("OPENROUTER_API_KEY", ""))
        client.verify_route(structured_outputs=True)
        key_before, byok_before, remaining = client.key_usage()
        if remaining < REQUEST_RESERVE_USD:
            raise CollectionBlocked("key_cannot_cover_first_reservation")
        try:
            with args.approval.with_suffix(".claimed.json").open("xb") as claim:
                _record(claim, execution_sha256=digest, output=str(args.output.resolve()))
        except FileExistsError:
            raise CollectionBlocked("smoke_approval_already_claimed") from None
        summary = kimi_live.collect(
            cohort,
            args.output,
            paced_sender(client.send),
            source="openrouter",
            available_usd=remaining,
            wire=kimi_v3,
            binding_sha256=digest,
            approved_wire_sha256=digest,
            make_context=kimi_v4.PublicProgress,
            approved_context_sha256=digest,
        )
        summary.update(
            draft_binding_sha256=DRAFT_BINDING_SHA256,
            key_usage_before_run_usd=str(key_before),
            key_byok_usage_before_run_usd=str(byok_before),
            structured_outputs_advertised=True,
            minimum_start_interval_seconds=START_INTERVAL_SECONDS,
        )
        try:
            key_after, byok_after, _ = client.key_usage()
            summary["account_key_usage_change_usd"] = str(key_after - key_before)
            summary["account_byok_usage_change_usd"] = str(byok_after - byok_before)
        except CollectionBlocked as exc:
            summary["account_usage_check_failure"] = str(exc)
        payload = _json_line(summary)
        with (args.output / "summary.json").open("xb") as stream:
            stream.write(payload)
        print(payload.decode("utf-8").rstrip())
    except CollectionBlocked as exc:
        print(_json_line({"status": "not_run", "failure": str(exc)}).decode().rstrip())
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
