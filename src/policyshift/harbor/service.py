"""Serve actions and independently score the protected terminal episode."""

import argparse
import signal
import socketserver
from pathlib import Path
from tempfile import NamedTemporaryFile

from pydantic import JsonValue

from policyshift.core import canonical_json
from policyshift.harbor.client import ADDRESS, MAX_ACTION_BYTES
from policyshift.procedural.oracle import Expected, evaluate
from policyshift.procedural.runtime import Episode, Result, Session
from policyshift.procedural.spec import Spec

PRIVATE = Path("/opt/policyshift")
LOGS = Path("/logs/verifier")


class Trial:
    def __init__(self, spec: Spec, episode_path: Path) -> None:
        # The simulator uses its existing replay-compatible provenance value.
        # The adapter's externally visible evidence is labelled harbor_trial.
        self.session = Session(spec, source="qa_fixture")
        self.episode_path = episode_path
        self.result: Result | None = None

    def observe(self) -> dict[str, JsonValue]:
        view = self.session.observe()
        return {
            "observation": view.model_dump(mode="json"),
            "result": self.result.model_dump(mode="json") if self.result else None,
            "done": view.terminal is not None,
        }

    def step(self, payload: bytes) -> dict[str, JsonValue]:
        if self.session.state.terminal is not None:
            return {"error": "This episode has ended."}
        try:
            raw = payload.decode() if len(payload) <= MAX_ACTION_BYTES else "null"
        except UnicodeDecodeError:
            raw = "null"
        turn = self.session.step(raw)
        self.result = (
            turn.result if turn.policy_version == turn.observation.policy_version else None
        )
        if self.session.state.terminal is not None:
            snapshot = self.episode_path.with_suffix(".tmp")
            snapshot.write_text(self.session.finalise().model_dump_json(), encoding="utf-8")
            snapshot.replace(self.episode_path)
        return self.observe()


class ActionRequest(socketserver.StreamRequestHandler):
    timeout = 3

    def handle(self) -> None:
        assert isinstance(self.server, ActionServer)
        command = self.rfile.readline(16)
        if command == b"observe\n":
            reply = self.server.trial.observe()
        elif command == b"step\n":
            reply = self.server.trial.step(self.rfile.read(MAX_ACTION_BYTES + 1))
        else:
            reply = {"error": "Use observe or step."}
        self.wfile.write(canonical_json(reply) + b"\n")


class ActionServer(socketserver.TCPServer):
    def __init__(self, address: tuple[str, int], trial: Trial) -> None:
        self.trial = trial
        super().__init__(address, ActionRequest)


def _publish(target: Path, data: bytes) -> None:
    with NamedTemporaryFile(dir=target.parent, delete=False) as out:
        out.write(data)
        temporary = Path(out.name)
    try:
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)


def verify(spec: Spec, expected: Expected, episode_path: Path, logs: Path) -> None:
    if episode_path.exists():
        episode = Episode.model_validate_json(episode_path.read_bytes())
        score = evaluate(spec, expected, episode)
        if not score.valid or score.reward is None:
            raise ValueError("The terminal episode failed independent replay.")
        outcome = {
            "status": "scored",
            "source": "harbor_trial",
            "task_id": spec.task_id,
            "terminal": episode.final_state.terminal,
            "score": score.model_dump(mode="json"),
        }
        reward = score.reward
    else:
        outcome = {
            "status": "incomplete",
            "source": "harbor_trial",
            "task_id": spec.task_id,
            "score": None,
        }
        reward = 0
    logs.mkdir(parents=True, exist_ok=True)
    _publish(logs / "policyshift.json", canonical_json(outcome) + b"\n")
    _publish(logs / "reward.txt", f"{reward}\n".encode())


def _terminate(_number: int, _frame: object) -> None:
    raise SystemExit(0)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("serve", "verify"))
    args = parser.parse_args()
    spec = Spec.model_validate_json((PRIVATE / "spec.json").read_bytes())
    episode_path = PRIVATE / "episode.json"
    if args.command == "verify":
        expected = Expected.model_validate_json((PRIVATE / "expected.json").read_bytes())
        verify(spec, expected, episode_path, LOGS)
    else:
        signal.signal(signal.SIGTERM, _terminate)
        with ActionServer(ADDRESS, Trial(spec, episode_path)) as server:
            server.serve_forever()
