"""Preflight, resume, or independently replay the approved M17.2 continuation."""

import argparse
import os
import sqlite3

from policyshift.dataset import PackError, _read
from policyshift.m17.plan import encode
from policyshift.m17_live.phase_b.linked.runner import (
    APPROVED_CURSOR,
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
    parser.add_argument("mode", choices=("check", "preflight", "resume", "verify"))
    parser.add_argument("--approval-cursor-sha256")
    args = parser.parse_args()
    try:
        if args.mode == "resume" and (
            args.approval_cursor_sha256 != APPROVED_CURSOR or TARGET.exists()
        ):
            raise CollectionBlocked(
                "the approved request 585 cursor and a new journal are required"
            )
        prefix = load()
        if args.mode == "check":
            print(
                f"{prefix.cursor.applied_prefix} preserved actions | "
                f"request {prefix.cursor.next_physical}, logical {prefix.cursor.next_logical} | "
                f"request SHA-256 {prefix.cursor.first_new_request_sha256}",
                flush=True,
            )
            return 0
        if args.mode in ("preflight", "resume"):
            offer, transport = preflight(
                prefix,
                LiveClient(os.environ.get(KEY_ENV, "")),
                LiveClient(os.environ.get("OPENROUTER_API_KEY", "")),
            )
            print(
                f"Three stable billing samples | {offer.route.provider} | request 584 verified | "
                f"request {prefix.cursor.next_physical} bound | "
                f"USD {prefix.cursor.remaining_cumulative_usd} remaining under study cap",
                flush=True,
            )
            if args.mode == "preflight":
                return 0
            collect(prefix, TARGET, offer, transport, progress=lambda line: print(line, flush=True))
            prefix = load()
        report = verify(prefix, TARGET)
        summary = TARGET / "summary.json"
        if args.mode == "resume":
            with summary.open("xb") as stream:
                stream.write(encode(report))
        elif summary.exists() and _read(summary) != encode(report):
            raise PackError("The linked summary differs from independent replay.")
        scored = sum(row.score is not None for row in report.trace)
        print(
            f"{report.ending.reason} | {scored}/48 valid scores | "
            f"{report.phase_b_logical_actions} Phase B actions | "
            f"USD {report.cumulative_settled_usd} cumulative | USD {report.held_usd} held",
            flush=True,
        )
        return 0 if report.ending.reason == "complete" and report.account_reconciled else 2
    except (CollectionBlocked, PackError, OSError, sqlite3.Error) as exc:
        parser.exit(1, f"M17.2 linked collection blocked: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
