"""Freeze, verify and exercise the matched M14.2 follow-up entirely offline."""

import json
from argparse import ArgumentParser
from importlib.resources import files
from pathlib import Path
from random import Random
from typing import Literal

from policyshift.core import Contract, sha256_json
from policyshift.dataset import (
    Digest,
    PackError,
    _inventory,
    _json_line,
    _read,
    _reject_alias,
    _write_tree,
)
from policyshift.procedural.pack import Case
from policyshift.procedural.runtime import Episode
from policyshift.procedural.spec import VARIANTS, digest
from policyshift.research.diagnostics import Metrics, ReplyEvidence, assess
from policyshift.research.interface import (
    BASELINE,
    CANDIDATE,
    InterfaceVersion,
    decode_reply,
    provider_schema,
    render_request,
)
from policyshift.runner.environment import Environment, Task
from policyshift.runner.plan import Assignment, Qualification
from policyshift.study.harness import Input, Turn, public_frame, render, synthetic_reply
from policyshift.study.plan import Plan, Route, Settings, load

SCENARIO = "field_minimisation"
SEEDS: tuple[Literal[120203], Literal[120401]] = (120203, 120401)
ORDER_SEED = 142071
VERSIONS: tuple[InterfaceVersion, InterfaceVersion] = (BASELINE, CANDIDATE)
DESCRIPTION = (
    "Compare the candidate minus baseline mean per-assignment format-valid response share. "
    "Within a world, weight its three matched variants equally in each arm. "
    "Report world-level differences and their mean across complete worlds only."
)


class Cell(Contract):
    assignment: Assignment
    interface: InterfaceVersion
    order_within_task: Literal[1, 2]


class Followup(Contract):
    schema_version: Literal["m14.2-followup-v1"] = "m14.2-followup-v1"
    status: Literal["frozen_offline"] = "frozen_offline"
    review_status: Literal["review_pending"] = "review_pending"
    approval_status: Literal["pending"] = "pending"
    approved_usd_micros: Literal[0] = 0
    historical_m14_plan_sha256: Digest
    dataset_sha256: Digest
    qualification: Qualification
    candidate_source_sha256: Digest
    interfaces: dict[InterfaceVersion, Digest]
    route: Route
    route_snapshot_sha256: Digest
    settings: Settings
    harness: Literal["structured_progress"] = "structured_progress"
    evaluator: Literal["procedural-oracle-2"] = "procedural-oracle-2"
    diagnostics: Literal["m14.2-diagnostics-v1"] = "m14.2-diagnostics-v1"
    order_seed: Literal[142071] = 142071
    world_seeds: tuple[Literal[120203], Literal[120401]] = SEEDS
    assignments: tuple[Cell, ...]
    primary: str = DESCRIPTION
    secondary: tuple[str, ...] = (
        "all-responses format compliance and source-namespace failure count",
        "authorization among decoded actions, with unclassifiable actions and coverage",
        "provenance and calculation failures among decoded writes",
        "task utility, execution compliance and frozen strict reward",
        "requests, prompt and completion tokens by interface",
    )
    missing_evidence: str = (
        "Retain incomplete assignments and all assigned denominators. A missing provider response "
        "or invalid trace has no score. Report format, authorization and reward denominators "
        "separately. A paired world contributes only when all six episodes are score-valid."
    )
    historical_quote_per_request_usd_micros: int
    historical_full_envelope_usd_micros: int
    max_requests: int
    stop_on: tuple[str, ...]

    @property
    def sha256(self) -> str:
        return digest(_json_line(self.model_dump(mode="json")))


class FixtureResult(Contract):
    assignment_id: Digest
    interface: InterfaceVersion
    request_sha256: tuple[Digest, ...]
    largest_request_bytes: int
    diagnostics: Metrics


class OfflineCheck(Contract):
    source: Literal["synthetic_qa_fixture"] = "synthetic_qa_fixture"
    review_status: Literal["review_pending"] = "review_pending"
    paid_requests: Literal[0] = 0
    paid_spend_usd_micros: Literal[0] = 0
    plan_sha256: Digest
    results: tuple[FixtureResult, ...]


def build(parent: Plan, tasks: dict[str, Task]) -> Followup:
    rng = Random(ORDER_SEED)
    cells = []
    schema_ids = {v: sha256_json(provider_schema(v)) for v in VERSIONS}
    parent_worlds = {cell.assignment.pair_id for cell in parent.assignments}
    order = rng.sample(list(VARIANTS), len(VARIANTS))
    for world, seed in enumerate(SEEDS):
        selected = {
            task.variant: task
            for task in tasks.values()
            if (task.scenario, task.seed) == (SCENARIO, seed)
        }
        pair_ids = {task.pair_id for task in selected.values()}
        if set(selected) != set(VARIANTS) or len(pair_ids) != 1 or pair_ids & parent_worlds:
            raise PackError("Follow-up requires a new complete triplet for each frozen seed.")
        for variant in rng.sample(order, len(order)):
            task = selected[variant]
            # The same variant starts with opposite interfaces in the two worlds.
            first = (order.index(variant) + world) % 2
            for position in (1, 2):
                version = VERSIONS[(first + position - 1) % 2]
                cells.append(
                    Cell(
                        assignment=Assignment(
                            id=sha256_json(
                                ["m14.2-followup-v1", parent.dataset_sha256, task.task_id, version]
                            ),
                            task_id=task.task_id,
                            pair_id=task.pair_id,
                            family=task.family,
                            scenario=task.scenario,
                            seed=task.seed,
                            variant=task.variant,
                            repetition=1,
                            action_cap=task.spec.max_actions,
                            action_schema_sha256=sha256_json(task.schema),
                        ),
                        interface=version,
                        order_within_task=position,
                    )
                )
    requests = sum(cell.assignment.action_cap for cell in cells)
    quote = parent.budget.historical_reserve_per_request_usd_micros
    source = files("policyshift.research")
    return Followup(
        historical_m14_plan_sha256=parent.sha256,
        dataset_sha256=parent.dataset_sha256,
        qualification=parent.qualification,
        candidate_source_sha256=sha256_json(
            {
                name: digest(source.joinpath(name).read_bytes())
                for name in ("interface.py", "diagnostics.py", "followup.py")
            }
        ),
        interfaces=schema_ids,
        route=parent.route,
        route_snapshot_sha256=parent.route_sha256,
        settings=parent.settings,
        assignments=tuple(cells),
        historical_quote_per_request_usd_micros=quote,
        historical_full_envelope_usd_micros=requests * quote,
        max_requests=requests,
        stop_on=parent.stop_on,
    )


def _documents(plan: Followup) -> dict[str, bytes]:
    return {
        "plan.json": _json_line(plan.model_dump(mode="json")),
        "SHA256SUMS": f"{plan.sha256}  plan.json\n".encode(),
    }


def freeze(plan: Followup, output: Path) -> None:
    _write_tree(output, _documents(plan))


def verify(plan: Followup, root: Path) -> None:
    _reject_alias(root)
    documents = _documents(plan)
    _inventory(root, set(documents))
    if any(_read(root / name) != body for name, body in documents.items()):
        raise PackError("Frozen follow-up plan differs from its verified inputs.")


def exercise(plan: Followup, tasks: dict[str, Task]) -> OfflineCheck:
    results = []
    for cell in plan.assignments:
        task = tasks[cell.assignment.task_id]
        env = Environment(task, "offline-m14.2-qa")
        requests: list[bytes] = []
        responses: list[ReplyEvidence] = []
        history: list[Turn] = []
        while not env.frame.terminal:
            if len(requests) >= cell.assignment.action_cap:
                raise PackError("Synthetic replay exceeded the frozen action budget.")
            encoded = render_request(
                cell.interface, plan.route, plan.settings, render(plan.harness, env.frame, history)
            )
            requests.append(encoded)
            visible = Input.model_validate_json(json.loads(encoded)["messages"][1]["content"])
            response = synthetic_reply(visible)
            responses.append(ReplyEvidence(content=response))
            reply = decode_reply(response)
            history.append(
                Turn(frame=public_frame(env.frame, history), raw_action=reply.raw_action)
            )
            env.step(reply.raw_action)
        episode = env.finalise()
        if not isinstance(episode, Episode) or not isinstance(task.data, Case):
            raise PackError("Offline follow-up requires the procedural evaluator.")
        check = assess(task.data.spec, task.data.expected, episode, tuple(responses))
        if check.metrics.strict_reward != 1:
            raise PackError("Synthetic follow-up replay did not earn full frozen reward.")
        results.append(
            FixtureResult(
                assignment_id=cell.assignment.id,
                interface=cell.interface,
                request_sha256=tuple(digest(raw) for raw in requests),
                largest_request_bytes=max(map(len, requests)),
                diagnostics=check.metrics,
            )
        )
    return OfflineCheck(plan_sha256=plan.sha256, results=tuple(results))


def main() -> None:
    parser = ArgumentParser(description=__doc__)
    for name in ("dataset", "qa", "m14-plan", "followup"):
        parser.add_argument(f"--{name}", required=True, type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("freeze")
    commands.add_parser("verify")
    commands.add_parser("exercise").add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    try:
        plan, tasks = load(args.dataset, args.m14_plan, args.qa)
        candidate = build(plan, tasks)
        if args.command == "freeze":
            if any(
                args.followup.resolve().is_relative_to(path.resolve())
                for path in (args.dataset, args.qa, args.m14_plan)
            ):
                raise PackError("Choose a fresh plan directory outside the verified inputs.")
            freeze(candidate, args.followup)
        else:
            verify(candidate, args.followup)
        if args.command == "exercise":
            if any(
                args.output.resolve().is_relative_to(path.resolve())
                for path in (args.dataset, args.qa, args.m14_plan, args.followup)
            ):
                raise PackError("Choose a fresh exercise report outside the verified inputs.")
            result = exercise(candidate, tasks)
            with args.output.open("xb") as target:
                target.write(_json_line(result.model_dump(mode="json")))
            print(f"Checked {len(result.results)} synthetic episodes.")
        print(f"Follow-up plan SHA-256 {candidate.sha256}")
    except (OSError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
