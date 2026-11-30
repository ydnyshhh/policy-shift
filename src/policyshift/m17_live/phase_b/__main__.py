"""Preflight and collect the approved live M17.2 scope, or independently verify it."""

import argparse
import os
import sqlite3

from policyshift.dataset import PackError, _read
from policyshift.m17.plan import encode
from policyshift.m17_live.phase_b.runner import (
    APPROVED_PROPOSAL,
    TARGET,
    collect,
    load,
    preflight,
    verify,
)
from policyshift.m17_live.preflight import LiveClient
from policyshift.m17_live.request233 import KEY_ENV
from policyshift.smoke.collector import CollectionBlocked


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("preflight", "collect", "verify"))
    parser.add_argument("--approval-proposal-sha256")
    args = parser.parse_args()
    try:
        if args.mode == "collect" and (
            args.approval_proposal_sha256 != APPROVED_PROPOSAL or TARGET.exists()
        ):
            raise CollectionBlocked(
                "the exact approved proposal and an unused journal path are required"
            )
        study = load()
        if args.mode in ("preflight", "collect"):
            offer, transport = preflight(
                study,
                LiveClient(os.environ.get(KEY_ENV, "")),
                LiveClient(os.environ.get("OPENROUTER_API_KEY", "")),
            )
            print(
                f"Live preflight passed | {offer.route.provider} | four verified receipts | "
                f"dedicated headroom USD {offer.after.key_remaining_usd} | "
                f"prepaid headroom USD {offer.after.credit_remaining}",
                flush=True,
            )
            if args.mode == "preflight":
                return 0
            collect(study, TARGET, offer, transport, progress=lambda line: print(line, flush=True))
        report = verify(study, TARGET)
        path = TARGET / "summary.json"
        if args.mode == "collect":
            with path.open("xb") as stream:
                stream.write(encode(report))
        elif path.exists() and _read(path) != encode(report):
            raise PackError("The saved Phase B summary differs from independent replay.")
        valid = sum(row.score is not None for row in report.trace)
        print(
            f"{report.ending.reason} | {valid}/48 valid scores | "
            f"{report.logical_actions} applied actions | "
            f"Phase B settled USD {report.phase_b_settled_usd} | "
            f"study cumulative USD {report.cumulative_settled_usd} | held USD {report.held_usd}",
            flush=True,
        )
        return 0 if report.ending.reason == "complete" and report.account_reconciled else 2
    except (CollectionBlocked, PackError, OSError, sqlite3.Error) as exc:
        parser.exit(1, f"M17.2 blocked: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
