"""Standard-library client installed as policyshift-tool in a Harbor task."""

import argparse
import json
import socket
import sys
import time

ADDRESS = ("127.0.0.1", 7813)
MAX_ACTION_BYTES = 8192


def exchange(address: tuple[str, int], request: bytes) -> bytes:
    deadline = time.monotonic() + 10
    with socket.socket() as connection:
        connection.settimeout(12)
        while True:
            try:
                connection.connect(address)
                break
            except ConnectionRefusedError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.1)
        connection.sendall(request)
        connection.shutdown(socket.SHUT_WR)
        with connection.makefile("rb") as reply:
            return reply.readline()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("observe", "step"))
    args = parser.parse_args()
    request = args.command.encode() + b"\n"
    if args.command == "step":
        request += sys.stdin.buffer.read(MAX_ACTION_BYTES + 1)
    try:
        response = json.loads(exchange(ADDRESS, request))
    except (OSError, ValueError) as exc:
        parser.exit(1, f"PolicyShift environment unavailable: {exc}\n")
    print(json.dumps(response))
    return int("error" in response)


if __name__ == "__main__":
    raise SystemExit(main())
