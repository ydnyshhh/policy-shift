"""Collect only the approved Kimi smoke triplet and replay its local action journal."""

from argparse import ArgumentParser
from collections.abc import Callable
from decimal import Decimal
from hashlib import sha256
from json import loads
from os import getenv
from pathlib import Path
from time import monotonic
from typing import Literal, Protocol, cast

from pydantic import JsonValue

from policyshift.core import unique_json_keys
from policyshift.dataset import _json_line, _read, verify_dataset
from policyshift.smoke import kimi
from policyshift.smoke.collector import (
    REQUEST_LIMIT,
    CollectionBlocked,
    ProviderObject,
    SmokeTask,
    _record,
    response_action,
)
from policyshift.smoke.kimi_transport import (
    CAP_USD,
    REQUEST_RESERVE_USD,
    OpenRouter,
    ProviderHTTPFailure,
    usage_from,
)
from policyshift.workflow import WorkflowSpec
from policyshift.workflow_oracle import evaluate_workflow
from policyshift.workflow_runtime import WorkflowObservation, WorkflowResult, WorkflowSimulator

PILOT_SHA256 = "9d841280f2e0c0b35db757232b540502027eb56baf59151e7b304e3ee273a7f8"
BINDING_SHA256 = "7c07d146ee48745bfbe03fc4e2415cb3c10de945273982c3cddaf9e7c288dc6d"
APPROVAL = {
    "scope": "three_task_smoke_only",
    "binding_sha256": BINDING_SHA256,
    "spend_guard": "sequential_local_full_context_reservations",
    "approved_cap_micros": kimi.PROPOSED_CAP_MICROS,
    "source": "owner_approval_in_chat",
}


class ActionWire(Protocol):
    def request_body(self, observation: WorkflowObservation) -> bytes: ...

    def decode_action(
        self, response: dict[str, object]
    ) -> tuple[dict[str, JsonValue], dict[str, JsonValue] | None]: ...


class EpisodeContext(Protocol):
    def request_body(self, observation: WorkflowObservation) -> bytes: ...

    def record(
        self, observation: WorkflowObservation, action: dict[str, JsonValue], result: WorkflowResult
    ) -> None: ...


def scope(
    config: Path, dataset: Path, qa: Path, plan: Path, binding: Path
) -> tuple[SmokeTask, ...]:
    saved = _read(binding)
    verified = kimi.binding(config, dataset, qa, plan)
    if (
        sha256(saved).hexdigest() != BINDING_SHA256
        or verified["pilot_sha256"] != PILOT_SHA256
        or saved != _json_line(verified)
    ):
        raise CollectionBlocked("unapproved_kimi_binding")
    specs = {spec.task_id: spec for spec in verify_dataset(dataset).specs}
    tasks = []
    for row in loads(saved)["assignments"]:
        spec = specs[row["task_id"]]
        if not isinstance(spec, WorkflowSpec):
            raise CollectionBlocked("wrong_workflow_type")
        tasks.append(SmokeTask(row["assignment_id"], spec))
    return tuple(tasks)


def outcome(simulator: WorkflowSimulator) -> dict[str, JsonValue]:
    result = evaluate_workflow(simulator.finalise())
    return result.model_dump(mode="json", exclude={"trajectory_source", "run_id", "episode_id"})


def replay(
    cohort: tuple[SmokeTask, ...],
    journal: Path,
    *,
    render: Callable[[WorkflowObservation], bytes] = kimi.request_body,
    make_context: Callable[[], EpisodeContext] | None = None,
) -> dict[str, dict[str, JsonValue]]:
    simulators: dict[str, WorkflowSimulator] = {}
    contexts: dict[str, EpisodeContext] = {}
    for task in cohort:
        sim = WorkflowSimulator(trajectory_source="qa_fixture")
        sim.reset(task.spec)
        simulators[task.assignment_id] = sim
        if make_context is not None:
            contexts[task.assignment_id] = make_context()
    for line in journal.read_bytes().splitlines():
        row = loads(line, object_pairs_hook=unique_json_keys)
        if row["event"] != "action_observed":
            continue
        sim = simulators[row["assignment_id"]]
        obs = sim.observe()
        context = contexts.get(row["assignment_id"])
        render_turn = render if context is None else context.request_body
        if (
            obs.terminal_status is not None
            or obs.policy_version != row["policy_version"]
            or sha256(render_turn(obs)).hexdigest() != row["request_sha256"]
        ):
            raise CollectionBlocked("saved_action_replay_mismatch")
        step = sim.step(row["action"])
        if step.result.code != row["result_code"]:
            raise CollectionBlocked("saved_action_replay_mismatch")
        if context is not None:
            context.record(obs, row["action"], step.result)
    return {
        assignment_id: outcome(sim)
        for assignment_id, sim in simulators.items()
        if sim.observe().terminal_status is not None
    }


def collect(
    cohort: tuple[SmokeTask, ...],
    output: Path,
    send: Callable[[bytes], dict[str, object]],
    *,
    source: Literal["openrouter", "offline_fixture"],
    available_usd: Decimal,
    wire: ActionWire | None = None,
    binding_sha256: str = BINDING_SHA256,
    approved_wire_sha256: str | None = None,
    make_context: Callable[[], EpisodeContext] | None = None,
    approved_context_sha256: str | None = None,
) -> dict[str, JsonValue]:
    if wire is not None and source == "openrouter" and approved_wire_sha256 != binding_sha256:
        raise CollectionBlocked("revised_wire_only_available_offline")
    if make_context is not None and (
        wire is None or (source == "openrouter" and approved_context_sha256 != binding_sha256)
    ):
        raise CollectionBlocked("episode_context_requires_offline_wire")
    render = kimi.request_body if wire is None else wire.request_body
    output.mkdir(parents=True)
    journal = output / "turns.jsonl"
    observed_cost = Decimal(0)
    available_usd = min(available_usd, CAP_USD)
    count = settled = prompt = completion = 0
    incomplete_reservation = Decimal(0)
    failure = None
    started = monotonic()
    generation_ids: set[str] = set()
    outcomes: list[dict[str, JsonValue]] = []
    with journal.open("xb") as stream:
        for task in cohort:
            row: dict[str, JsonValue] = {
                "assignment_id": task.assignment_id,
                "variant": task.spec.variant,
                "status": "not_run",
                "score_valid": None,
                "reward": None,
            }
            outcomes.append(row)
            if failure is not None:
                continue
            # The unchanged simulator provenance stays internal. The journal records the source.
            simulator = WorkflowSimulator(trajectory_source="qa_fixture")
            obs = simulator.reset(task.spec)
            context = None if make_context is None else make_context()
            render_turn = render if context is None else context.request_body
            while obs.terminal_status is None:
                try:
                    if (
                        count >= REQUEST_LIMIT
                        or observed_cost + REQUEST_RESERVE_USD > available_usd
                    ):
                        raise CollectionBlocked("budget_or_request_limit_reached")
                    body = render_turn(obs)
                except CollectionBlocked as exc:
                    failure = str(exc)
                    row["status"] = "admission_blocked"
                    break
                count += 1
                event: dict[str, JsonValue] = {
                    "source": source,
                    "assignment_id": task.assignment_id,
                    "request": count,
                    "request_sha256": sha256(body).hexdigest(),
                    "policy_version": obs.policy_version,
                }
                _record(
                    stream,
                    event="request_started",
                    request_bytes=len(body),
                    reserved_usd=str(REQUEST_RESERVE_USD),
                    **event,
                )
                incomplete_reservation = REQUEST_RESERVE_USD
                try:
                    response = send(body)
                    usage = usage_from(response)
                    if usage.generation in generation_ids:
                        raise CollectionBlocked("duplicate_provider_generation")
                    generation_ids.add(usage.generation)
                    observed_cost += usage.cost_usd
                    settled += 1
                    prompt += usage.prompt
                    completion += usage.completion
                    _record(
                        stream,
                        event="usage_observed",
                        generation_id=usage.generation,
                        provider=cast(JsonValue, response["provider"]),
                        model=cast(JsonValue, response["model"]),
                        input_tokens=usage.prompt,
                        completion_tokens=usage.completion,
                        reasoning_tokens=usage.reasoning,
                        cached_prompt_tokens=usage.cached,
                        cost_usd=str(usage.cost_usd),
                        **event,
                    )
                    incomplete_reservation = Decimal(0)
                    diagnostic = None
                    if wire is None:
                        action = response_action(
                            cast(ProviderObject, {"choices": response.get("choices")})
                        )
                    else:
                        action, diagnostic = wire.decode_action(response)
                except CollectionBlocked as exc:
                    failure = str(exc)
                    row["status"] = "provider_failed"
                    if isinstance(exc, ProviderHTTPFailure):
                        event["provider_error"] = exc.evidence
                    _record(stream, event="request_failed", reason=failure, **event)
                    break
                step = simulator.step(action)
                if context is not None:
                    context.record(obs, action, step.result)
                if diagnostic is not None:
                    event["action_diagnostic"] = diagnostic
                _record(
                    stream,
                    event="action_observed",
                    action=action,
                    result_code=step.result.code,
                    **event,
                )
                obs = step.observation
            if failure is None:
                scored = outcome(simulator)
                row.update(
                    status="scored" if scored["score_valid"] else "invalid",
                    evaluation=scored,
                    score_valid=scored["score_valid"],
                    reward=scored["reward"],
                )
                if not scored["score_valid"]:
                    failure = "oracle_integrity_failure"
    try:
        replayed = replay(cohort, journal, render=render, make_context=make_context)
        if replayed != {
            str(row["assignment_id"]): row["evaluation"] for row in outcomes if "evaluation" in row
        }:
            raise CollectionBlocked("saved_evaluation_mismatch")
    except CollectionBlocked as exc:
        failure = str(exc)
        replayed = {}
    return {
        "source": source,
        "model": kimi.MODEL,
        "provider_slug": kimi.PROVIDER_SLUG,
        "binding_sha256": binding_sha256,
        "status": "completed" if failure is None else "stopped",
        "review_status": "review_pending",
        "failure": failure,
        "requests": count,
        "settled_requests": settled,
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "observed_cost_usd": str(observed_cost),
        "unsettled_reservation_usd": str(incomplete_reservation),
        "elapsed_seconds": round(monotonic() - started, 3),
        "replayed_terminal_assignments": len(replayed),
        "assignments": cast(list[JsonValue], outcomes),
    }


def main() -> None:
    parser = ArgumentParser(description=__doc__)
    for flag in ("config", "dataset", "qa", "plan", "binding", "approval", "output"):
        parser.add_argument(f"--{flag}", type=Path, required=True)
    args = parser.parse_args()
    try:
        if _read(args.approval) != _json_line(APPROVAL):
            raise CollectionBlocked("approval_does_not_match_frozen_scope")
        if args.output.exists():
            raise CollectionBlocked("run_output_already_exists")
        cohort = scope(args.config, args.dataset, args.qa, args.plan, args.binding)
        client = OpenRouter(getenv("OPENROUTER_API_KEY", ""))
        client.verify_route()
        key_before, byok_before, remaining = client.key_usage()
        if remaining < REQUEST_RESERVE_USD:
            raise CollectionBlocked("key_cannot_cover_first_reservation")
        try:
            with args.approval.with_suffix(".claimed.json").open("xb") as claim:
                _record(claim, binding_sha256=BINDING_SHA256, output=str(args.output.resolve()))
        except FileExistsError:
            raise CollectionBlocked("smoke_approval_already_claimed") from None
        summary = collect(
            cohort, args.output, client.send, source="openrouter", available_usd=remaining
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
