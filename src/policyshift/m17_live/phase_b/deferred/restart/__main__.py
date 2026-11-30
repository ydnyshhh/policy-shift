"""Start request 1013 with asynchronous receipt verification or check its replay."""

import argparse
import os
import sqlite3

from policyshift.dataset import PackError, _read
from policyshift.m17.plan import encode
from policyshift.m17_live.phase_b.deferred import runner as deferred
from policyshift.m17_live.phase_b.deferred.restart.runner import (
    APPROVED,
    MANIFEST,
    TARGET,
    Manifest,
    load,
    manifest,
    verify,
)
from policyshift.m17_live.preflight import LiveClient
from policyshift.m17_live.request233 import KEY_ENV
from policyshift.smoke.collector import CollectionBlocked


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("check", "resume", "verify"))
    parser.add_argument("--approval-sha256")
    args = parser.parse_args()
    try:
        if args.mode == "resume" and (
            args.approval_sha256 != APPROVED or TARGET.exists() or MANIFEST.exists()
        ):
            raise CollectionBlocked("the exact request 1013 approval and fresh output are required")
        restart = load()
        if args.mode == "check":
            first = restart.prefix.first
            print(
                f"{restart.draft.verified_phase_b_actions} preserved actions | request "
                f"{first.physical}, logical {first.logical} | {first.request_sha256}",
                flush=True,
            )
            return 0
        if args.mode == "resume":
            key = os.environ.get(KEY_ENV, "")
            inference = LiveClient(key)
            offer = deferred.preflight(
                restart.prefix,
                inference,
                LiveClient(os.environ.get("OPENROUTER_API_KEY", "")),
            )
            binding = manifest(restart, offer)
            with MANIFEST.open("xb") as out:
                out.write(encode(binding))
            print(
                f"Route {offer.route.provider} verified | request {binding.first_physical} | "
                f"USD {binding.carried_hold_usd} carried | background receipts",
                flush=True,
            )
            deferred.collect(
                restart.prefix,
                TARGET,
                offer,
                inference,
                deferred.receipt_worker(key),
                progress=lambda msg: print(msg, flush=True),
            )
            restart = load()
        raw = _read(MANIFEST)
        binding = Manifest.model_validate_json(raw)
        if raw != encode(binding):
            raise PackError("The replacement binding is noncanonical.")
        report = verify(restart, TARGET, binding)
        result = report.result
        summary = TARGET / "summary.json"
        if args.mode == "resume":
            with summary.open("xb") as out:
                out.write(encode(report))
        elif summary.exists() and _read(summary) != encode(report):
            raise PackError("The stored summary differs from independent replay.")
        valid = sum(row.score is not None for row in result.trace)
        print(
            f"{result.ending.reason} | {valid}/48 valid scores | "
            f"{report.phase_b_independently_receipted_actions} verified Phase B actions | "
            f"USD {result.cumulative_settled_usd} cumulative | USD {result.held_usd} held",
            flush=True,
        )
        return 0 if result.ending.reason == "complete" and valid == 48 else 2
    except (CollectionBlocked, PackError, OSError, sqlite3.Error) as exc:
        parser.exit(1, f"M17.2 replacement blocked: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
