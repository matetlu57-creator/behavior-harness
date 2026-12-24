"""CLI entry point for local runtime baseline preservation, verification, and isolated restore."""

import argparse
import json
import sys
from pathlib import Path

from mouse_harness.baseline import create_baseline, restore_baseline_isolated, verify_baseline


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    create_p = subparsers.add_parser("create", help="Create a new baseline archive and manifest")
    create_p.add_argument("--repo-root", type=Path, default=Path.cwd())
    create_p.add_argument("--output-dir", type=Path, required=True)
    create_p.add_argument("--baseline-id", type=str, default="baseline_20261101_v1")
    create_p.add_argument(
        "--verification-level",
        type=str,
        default="protocol_test_passed",
        choices=["historical_fragment", "candidate_revision", "protocol_test_passed", "whole_video_pending"],
    )

    verify_p = subparsers.add_parser("verify", help="Verify baseline archive and file hashes")
    verify_p.add_argument("--baseline-dir", type=Path, required=True)

    restore_p = subparsers.add_parser("restore", help="Restore baseline into an isolated empty directory")
    restore_p.add_argument("--baseline-dir", type=Path, required=True)
    restore_p.add_argument("--target-dir", type=Path, required=True)
    restore_p.add_argument("--current-repo-root", type=Path, default=Path.cwd())

    args = parser.parse_args()

    if args.command == "create":
        res = create_baseline(
            args.repo_root,
            args.output_dir,
            baseline_id=args.baseline_id,
            verification_level=args.verification_level,
        )
        print(f"Created baseline {res['baseline_id']} in {args.output_dir}:")
        print(f"Total files: {res['total_source_files']}, Archive SHA256: {res['archive_sha256']}")
        return 0

    if args.command == "verify":
        res = verify_baseline(args.baseline_dir)
        print(json.dumps(res, indent=2))
        return 0 if res["verified"] else 1

    if args.command == "restore":
        res = restore_baseline_isolated(
            args.baseline_dir,
            args.target_dir,
            current_repo_root=args.current_repo_root,
        )
        print(json.dumps(res, indent=2))
        return 0 if res["restored"] else 1


if __name__ == "__main__":
    sys.exit(main())
