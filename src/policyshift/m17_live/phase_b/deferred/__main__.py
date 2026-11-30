"""Start and audit the authorized Phase B segment with deferred receipts."""

import argparse
import os
import sqlite3

from policyshift.dataset import PackError, _read
from policyshift.m17.plan import encode
from policyshift.m17_live.phase_b.deferred.runner import (
    TARGET,
    collect,
    load,
    preflight,
    receipt_worker,
    verify,
)
from policyshift.m17_live.preflight import LiveClient
from policyshift.m17_live.request233 import KEY_ENV
from policyshift.smoke.collector import CollectionBlocked


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("check", "resume", "verify"))
    parser.add_argument("--approved-background-settlement", action="store_true")
    args = parser.parse_args()
    try:
        if args.mode == "resume" and (TARGET.exists() or not args.approved_background_settlement):
            raise CollectionBlocked(
                "the background-settlement approval and a fresh journal are required"
            )
        prefix = load()
        if args.mode == "check":
            print(
                f"Preserved {prefix.report.result.phase_b_logical_actions} actions | "
                f"request {prefix.first.physical}, logical {prefix.first.logical} | "
                f"{prefix.first.request_sha256}"
            )
            return 0
        if args.mode == "resume":
            key = os.environ.get(KEY_ENV, "")
            client = LiveClient(key)
            offer = preflight(prefix, client, LiveClient(os.environ.get("OPENROUTER_API_KEY", "")))
            print(
                f"Route {offer.route.provider} verified | first request {prefix.first.physical} | "
                f"USD {prefix.report.result.held_usd} carried hold | receipt checks in background",
                flush=True,
            )
            collect(
                prefix,
                TARGET,
                offer,
                client,
                receipt_worker(key),
                progress=lambda line: print(line, flush=True),
            )
            prefix = load()
        result = verify(prefix, TARGET)
        summary = TARGET / "summary.json"
        if args.mode == "resume":
            with summary.open("xb") as stream:
                stream.write(encode(result))
        elif summary.exists() and _read(summary) != encode(result):
            raise PackError("Deferred summary differs from independent replay.")
        scored = sum(row.score is not None for row in result.trace)
        print(
            f"{result.ending.reason} | {scored}/48 valid scores | "
            f"{result.suffix_receipts}/{result.suffix_dispatches} new receipts | "
            f"USD {result.cumulative_settled_usd} cumulative | USD {result.held_usd} held",
            flush=True,
        )
        return 0 if result.ending.reason == "complete" and scored == 48 else 2
    except (CollectionBlocked, PackError, OSError, sqlite3.Error) as exc:
        parser.exit(1, f"M17.2 continuation stopped: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
