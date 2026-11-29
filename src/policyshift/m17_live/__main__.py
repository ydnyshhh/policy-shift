"""Run fresh Phase A preflight, initial collection or read-only verification."""

import argparse
import os
import sqlite3
from pathlib import Path

from policyshift.dataset import PackError, _reject_alias
from policyshift.m17.plan import encode, load_inputs, verify_plan
from policyshift.m17_live.collection import collect, verify_run
from policyshift.m17_live.preflight import PACKET_SHA, TARGET, LiveClient, preflight
from policyshift.smoke.collector import CollectionBlocked


def _save(path: Path, raw: bytes) -> None:
    _reject_alias(path.parent)
    with path.open("xb") as out:
        out.write(raw)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    cmd = parser.add_subparsers(dest="mode", required=True)
    cmd.add_parser("preflight").add_argument("--output", type=Path, required=True)
    cmd.add_parser("collect").add_argument("--approval-packet-sha256", required=True)
    cmd.add_parser("verify")
    args = parser.parse_args()
    try:
        plan, cases = load_inputs(
            Path("artifacts/m12-v2/dataset"),
            Path("artifacts/m12-v2/qa-final"),
            Path("configs/experiments/m17-wafer-historical.json"),
        )
        verify_plan(plan, Path("artifacts/m17/plan"))
        if args.mode in ("preflight", "collect"):
            if args.mode == "collect" and (
                TARGET.exists() or args.approval_packet_sha256 != PACKET_SHA
            ):
                raise PackError(
                    "A fresh initial Phase A directory and exact packet binding are required."
                )
            client = LiveClient(os.environ.get("OPENROUTER_API_KEY", ""))
            evidence = preflight(plan, client)
            print(
                f"Read-only preflight passed · three matching receipts · "
                f"key headroom USD {evidence.after.key_remaining_usd} · "
                f"prepaid headroom USD {evidence.after.credit_remaining} · cap USD 5.000000",
                flush=True,
            )
            if args.mode == "preflight":
                _save(args.output, encode(evidence))
                return 0
            collect(
                plan, cases, TARGET, client, evidence, progress=lambda msg: print(msg, flush=True)
            )
        report = verify_run(plan, cases, TARGET)
        print(
            f"Disposition {report.ending.reason} · dispatch markers {report.dispatch_markers} · "
            f"settled USD {report.settled_usd} · held USD {report.held_usd} · "
            f"reconciled {report.account_reconciled}",
            flush=True,
        )
        if args.mode == "collect":
            _save(TARGET / "summary.json", encode(report))
        elif (TARGET / "summary.json").is_file() and (
            TARGET / "summary.json"
        ).read_bytes() != encode(report):
            raise PackError("Retained summary is not byte-identical to independent replay.")
        return 0 if report.ending.reason == "complete" and report.account_reconciled else 2
    except (CollectionBlocked, PackError, OSError, sqlite3.Error) as exc:
        parser.exit(1, f"M17.1 blocked: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
