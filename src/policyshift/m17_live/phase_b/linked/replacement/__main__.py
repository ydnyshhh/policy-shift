"""Preflight, dispatch, or replay the exact approved request 599 replacement."""

import argparse
import os
import sqlite3

from policyshift.dataset import PackError, _read
from policyshift.m17.plan import encode
from policyshift.m17_live.phase_b.linked.replacement.runner import (
    APPROVED,
    TARGET,
    load,
    preflight,
    verify,
)
from policyshift.m17_live.phase_b.linked.runner import collect
from policyshift.m17_live.preflight import LiveClient
from policyshift.m17_live.request233 import KEY_ENV
from policyshift.smoke.collector import CollectionBlocked


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("check", "preflight", "resume", "verify"))
    parser.add_argument("--approval-sha256")
    args = parser.parse_args()
    try:
        if args.mode == "resume" and (args.approval_sha256 != APPROVED or TARGET.exists()):
            raise CollectionBlocked(
                "the exact approved request 599 draft and a fresh journal are required"
            )
        recovery = load()
        cursor = recovery.prefix.cursor
        if args.mode == "check":
            print(
                f"{cursor.applied_prefix} preserved actions | request {cursor.next_physical} "
                f"logical {cursor.next_logical} | {cursor.first_new_request_sha256}",
                flush=True,
            )
            return 0
        if args.mode in ("preflight", "resume"):
            offer, transport = preflight(
                recovery,
                LiveClient(os.environ.get(KEY_ENV, "")),
                LiveClient(os.environ.get("OPENROUTER_API_KEY", "")),
            )
            print(
                f"Cancellation verified | {offer.route.provider} | stable fresh billing | "
                f"USD {cursor.remaining_cumulative_usd} remaining under study cap",
                flush=True,
            )
            if args.mode == "preflight":
                return 0
            collect(
                recovery.prefix,
                TARGET,
                offer,
                transport,
                progress=lambda line: print(line, flush=True),
            )
            recovery = load()
        report = verify(recovery, TARGET)
        summary = TARGET / "summary.json"
        if args.mode == "resume":
            with summary.open("xb") as stream:
                stream.write(encode(report))
        elif summary.exists() and _read(summary) != encode(report):
            raise PackError("The request 599 summary differs from independent replay.")
        result = report.result
        valid = sum(row.score is not None for row in result.trace)
        print(
            f"{result.ending.reason} | {valid}/48 valid scores | "
            f"{result.phase_b_logical_actions} applied Phase B actions | "
            f"USD {result.cumulative_settled_usd} cumulative | USD {result.held_usd} held",
            flush=True,
        )
        return 0 if result.ending.reason == "complete" and result.account_reconciled else 2
    except (CollectionBlocked, PackError, OSError, sqlite3.Error) as exc:
        parser.exit(1, f"M17.2 replacement stopped: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
