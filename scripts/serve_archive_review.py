"""Serve one existing archive for local human review; no cloud or worker startup."""

import argparse
import hashlib
from pathlib import Path

import uvicorn

from mouse_harness.archive_review import (
    DEFAULT_UVICORN_KEEP_ALIVE_S,
    build_review_uvicorn_kwargs,
    create_archive_review_app,
)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--reviews-dir", type=Path)
    parser.add_argument("--port", type=int, default=8772)
    parser.add_argument(
        "--keep-alive",
        type=int,
        default=DEFAULT_UVICORN_KEEP_ALIVE_S,
        help="HTTP/1.1 keep-alive timeout in seconds (default: %(default)s)",
    )
    parser.add_argument(
        "--access-log",
        action="store_true",
        help="Enable per-request Uvicorn access logs on stdout",
    )
    args = parser.parse_args()
    archive = args.archive.resolve()
    fingerprint = hashlib.sha256((archive / "manifest.json").read_bytes()).hexdigest()
    review_dir = (
        args.reviews_dir or Path(__file__).resolve().parents[1] / "outputs/archive_reviews" / fingerprint
    )
    app = create_archive_review_app(archive, review_dir)
    print(f"Review: http://127.0.0.1:{args.port}  Records: {review_dir.resolve()}", flush=True)
    uvicorn.run(
        **build_review_uvicorn_kwargs(
            app,
            port=args.port,
            timeout_keep_alive=args.keep_alive,
            access_log=args.access_log,
        )
    )


if __name__ == "__main__":
    main()
