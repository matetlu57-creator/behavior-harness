"""Explicit local preparation registration and separately confirmed ID-only test."""

import argparse

from mouse_harness.identity_probe import register_prepared, run_probe
from mouse_harness.store import encode


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    register = commands.add_parser("register", help="Local evidence only; no Google calls")
    register.add_argument("directory")
    run = commands.add_parser("run", help="Run only after the exact plan has been authorized")
    run.add_argument("run_id")
    run.add_argument("--authorization-sha256", required=True)
    run.add_argument(
        "--diagnose-rejection",
        action="store_true",
        help="One explicit diagnostic attempt after known HTTP400; consumes remaining original call allowance",
    )
    run.add_argument(
        "--resume-pre-dispatch",
        action="store_true",
        help="Continue only a known TOKEN_LIMIT failure before any generation",
    )
    args = parser.parse_args()
    if args.command == "register":
        print(encode(register_prepared(args.directory)))
    else:
        result = run_probe(
            args.run_id,
            args.authorization_sha256,
            resume_pre_dispatch=args.resume_pre_dispatch,
            diagnose_rejection=args.diagnose_rejection,
        )
        print(encode({"run_id": args.run_id, "identity_revision": result.get("identity", {}).get("id")}))


if __name__ == "__main__":
    main()
