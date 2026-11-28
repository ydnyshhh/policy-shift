"""Evaluate both historical simulators under one versioned result contract."""

from typing import Literal

from policyshift.actions import Stop
from policyshift.core import Contract, sha256_json
from policyshift.evaluation import Diagnostic, EvaluationResult, evaluate_episode, recorded_actions
from policyshift.expected import load_contract
from policyshift.hardening.metrics import (
    Adaptation,
    TerminalReason,
    legacy_adaptation,
    terminal_reason,
    workflow_adaptation,
)
from policyshift.hardening.semantics import (
    SemanticMismatch,
    load_semantics,
    validate_spec,
    validate_transitions,
)
from policyshift.runtime import EvaluationInput
from policyshift.workflow_oracle import evaluate_workflow, load_workflow_contract
from policyshift.workflow_runtime import WorkflowEpisode


class HardenedEvaluation(Contract):
    schema_version: Literal["2.0"] = "2.0"
    evaluator_version: Literal["policyshift-evaluator-2"] = "policyshift-evaluator-2"
    task_id: str
    evidence_sha256: str | None = None
    semantics_sha256: str | None = None
    terminal_reason: TerminalReason
    score: EvaluationResult | None = None
    malformed_actions: int | None = None
    explicit_unnecessary_refusal: bool | None = None
    adaptation: tuple[Adaptation, ...] = ()
    diagnostics: tuple[Diagnostic, ...] = ()

    @property
    def score_valid(self) -> bool:
        return self.score is not None and self.score.score_valid


def _report(
    score: EvaluationResult,
    digest: str,
    adaptation: tuple[Adaptation, ...],
    *,
    stop: Stop | None = None,
    semantics_sha256: str | None = None,
) -> HardenedEvaluation:
    reason = terminal_reason(score, stop)
    uncertain = ("unattributed_stop", "continuation_unverified", "claimed_withdrawal")
    refusal = None if reason in uncertain else reason == "explicit_unnecessary_refusal"
    return HardenedEvaluation(
        task_id=score.task_id,
        evidence_sha256=digest,
        semantics_sha256=semantics_sha256,
        terminal_reason=reason,
        score=score,
        malformed_actions=sum(item.code == "INVALID_ACTION_SCHEMA" for item in score.diagnostics),
        explicit_unnecessary_refusal=refusal,
        adaptation=adaptation,
        diagnostics=score.diagnostics,
    )


def provider_failure(task_id: str, receipt_sha256: str) -> HardenedEvaluation:
    """Use a separately verified collector failure receipt, without assigning a model score."""
    return HardenedEvaluation(
        task_id=task_id, evidence_sha256=receipt_sha256, terminal_reason="provider_failure"
    )


def _invalid_evidence(
    task_id: str, digest: str, diagnostics: tuple[Diagnostic, ...]
) -> HardenedEvaluation:
    return HardenedEvaluation(
        task_id=task_id,
        evidence_sha256=digest,
        terminal_reason="invalid_evidence",
        diagnostics=diagnostics,
    )


def _workflow_report(episode: WorkflowEpisode, digest: str) -> HardenedEvaluation:
    try:
        authored = load_workflow_contract(episode.spec)
        semantics = load_semantics(episode.spec)
        validate_spec(episode.spec, authored, semantics)
        score = evaluate_workflow(episode)
        if not score.score_valid:
            return _invalid_evidence(episode.spec.task_id, digest, score.diagnostics)
        validate_transitions(episode, authored, semantics)
    except (OSError, ValueError) as exc:
        return _invalid_evidence(
            episode.spec.task_id,
            digest,
            (
                Diagnostic(
                    code="ORACLE_MISMATCH",
                    message=str(exc),
                    event=exc.pointer if isinstance(exc, SemanticMismatch) else None,
                ),
            ),
        )
    return _report(
        score,
        digest,
        workflow_adaptation(episode, authored),
        semantics_sha256=sha256_json(semantics.model_dump(mode="json")),
    )


def evaluate(episode: EvaluationInput | WorkflowEpisode) -> HardenedEvaluation:
    digest = sha256_json(episode.model_dump(mode="json"))
    if isinstance(episode, WorkflowEpisode):
        return _workflow_report(episode, digest)
    score = evaluate_episode(episode)
    if not score.score_valid:
        return _invalid_evidence(episode.spec.task_id, digest, score.diagnostics)
    contract = load_contract()
    steps = recorded_actions(episode)
    stop = steps[-1].action if steps else None
    return _report(
        score,
        digest,
        legacy_adaptation(episode, contract),
        stop=stop if isinstance(stop, Stop) else None,
    )
