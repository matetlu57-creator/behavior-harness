"""Bounded developer probe; no integration with application jobs or credential storage."""

import argparse
import base64
import hashlib
import json
import sqlite3
import struct
import time
import zlib
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import httpx

MODEL = "gemini-3.8-flash"
BASE = "https://generativelanguage.googleapis.com/v1beta/models/" + MODEL
MAX_CALLS = 4
BUDGET_USD = 0.02
INPUT_RATE = 0.75 / 1_000_000
OUTPUT_RATE = 3.75 / 1_000_000
PRICE_SOURCE = "https://ai.google.dev/gemini-api/docs/pricing"


def stamp():
    return datetime.now(timezone.utc).isoformat()


def safe_json(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2)


@contextmanager
def connect(directory):
    directory.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(directory / "requests.sqlite3", timeout=10)
    db.row_factory = sqlite3.Row
    db.execute("""CREATE TABLE IF NOT EXISTS attempts(
        id INTEGER PRIMARY KEY, stage TEXT UNIQUE, status TEXT, reserved_usd REAL,
        settled_usd REAL, report TEXT, created_at TEXT)""")
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def reserve(directory, stage, input_tokens, output_tokens, *, input_rate=INPUT_RATE, output_rate=OUTPUT_RATE):
    amount = (input_tokens * input_rate + output_tokens * output_rate) * 1.2
    with connect(directory) as db:
        db.execute("BEGIN IMMEDIATE")
        count, held = db.execute(
            "SELECT COUNT(*),COALESCE(SUM(COALESCE(settled_usd,reserved_usd)),0) FROM attempts"
        ).fetchone()
        if count >= MAX_CALLS or held + amount > BUDGET_USD:
            raise ValueError("Probe call/budget limit reached; unknown reservations are retained.")
        db.execute(
            "INSERT INTO attempts(stage,status,reserved_usd,created_at) VALUES(?,?,?,?)",
            (stage, "reserved_before_dispatch", amount, stamp()),
        )
    return amount


def estimate_usage(usage, *, input_rate=INPUT_RATE, output_rate=OUTPUT_RATE):
    if not isinstance(usage.get("promptTokenCount"), int) or not isinstance(
        usage.get("candidatesTokenCount"), int
    ):
        return None
    if usage.get("toolUsePromptTokenCount", 0) or usage.get("cachedContentTokenCount", 0):
        return None
    # totalTokenCount already includes these categories; never add total again.
    return (
        usage["promptTokenCount"] * input_rate
        + (usage["candidatesTokenCount"] + usage.get("thoughtsTokenCount", 0)) * output_rate
    )


def extract_response(response):
    candidates = response.get("candidates", [])
    first = candidates[0] if candidates else {}
    return {
        "response_id": response.get("responseId"),
        "returned_model_version": response.get("modelVersion"),
        "finish_reason": first.get("finishReason"),
        "text": "".join(
            p.get("text", "") for p in first.get("content", {}).get("parts", []) if not p.get("thought")
        ),
        "usage_metadata": response.get("usageMetadata", {}),
    }


FONT = {
    "K": ["10001", "10010", "10100", "11000", "10100", "10010", "10001"],
    "P": ["11110", "10001", "10001", "11110", "10000", "10000", "10000"],
    "R": ["11110", "10001", "10001", "11110", "10100", "10010", "10001"],
    "M": ["10001", "11011", "10101", "10101", "10001", "10001", "10001"],
    "2": ["01110", "10001", "00001", "00010", "00100", "01000", "11111"],
    "4": ["00010", "00110", "01010", "10010", "11111", "00010", "00010"],
    "7": ["11111", "00001", "00010", "00100", "01000", "01000", "01000"],
    "8": ["01110", "10001", "10001", "01110", "10001", "10001", "01110"],
}


def make_fixture(directory, variant):
    width, height = 640, 300
    pixels = bytearray([255]) * (width * height * 3)
    colors = {"red": (230, 35, 35), "green": (20, 165, 65), "blue": (30, 80, 230)}
    code = "K7P4" if variant == "a" else "R2M8"
    objects = (
        [
            {"shape": "square", "color": "red"},
            {"shape": "circle", "color": "blue"},
            {"shape": "triangle", "color": "green"},
        ]
        if variant == "a"
        else [
            {"shape": "circle", "color": "green"},
            {"shape": "triangle", "color": "red"},
            {"shape": "square", "color": "blue"},
        ]
    )

    def pixel(x, y, color):
        offset = (y * width + x) * 3
        pixels[offset : offset + 3] = bytes(color)

    for i, character in enumerate(code):
        for y, row in enumerate(FONT[character]):
            for x, bit in enumerate(row):
                if bit == "1":
                    for dy in range(7):
                        for dx in range(7):
                            pixel(230 + i * 45 + x * 7 + dx, 25 + y * 7 + dy, (15, 15, 15))
    for i, obj in enumerate(objects):
        cx, cy = 120 + i * 200, 190
        for y in range(cy - 55, cy + 56):
            for x in range(cx - 55, cx + 56):
                inside = (
                    obj["shape"] == "square"
                    or (obj["shape"] == "circle" and (x - cx) ** 2 + (y - cy) ** 2 <= 55**2)
                    or (obj["shape"] == "triangle" and abs(x - cx) <= (y - cy + 55) / 2)
                )
                if inside:
                    pixel(x, y, colors[obj["color"]])

    def chunk(name, data):
        return (
            struct.pack(">I", len(data))
            + name
            + data
            + struct.pack(">I", zlib.crc32(name + data) & 0xFFFFFFFF)
        )

    scanlines = b"".join(b"\x00" + pixels[y * width * 3 : (y + 1) * width * 3] for y in range(height))
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
    png += chunk(b"IDAT", zlib.compress(scanlines)) + chunk(b"IEND", b"")
    path = directory / f"fixture_{variant}.png"
    path.write_bytes(png)
    truth = {"code": code, "objects": objects}
    (directory / f"fixture_{variant}.truth.json").write_text(safe_json(truth), encoding="utf-8")
    return path, truth


def build_payload(stage, directory):
    if stage.startswith("image_"):
        variant = "a" if stage.startswith("image_a") else "b"
        path, expected = make_fixture(directory, variant)
        parts = [
            {
                "text": "Read the code at the top and preserve its EXACT uppercase letters and digits. Identify the three large colored shapes from left to right. Return JSON with code and objects (each has shape and color). Use lowercase English names ONLY for shape and color."
            },
            {
                "inlineData": {
                    "mimeType": "image/png",
                    "data": base64.b64encode(path.read_bytes()).decode("ascii"),
                }
            },
        ]
        maximum = 512
    elif stage == "text_original":
        parts = [{"text": "Compute 2+2. Return status ok and sum."}]
        expected, maximum = {"status": "ok", "sum": 4}, 128
    else:
        parts = [{"text": "Reply with exactly OK and nothing else."}]
        expected, maximum = "OK", 512
    config = {"maxOutputTokens": maximum, "thinkingConfig": {"thinkingLevel": "low"}}
    if stage == "text_original":
        config.update(
            {
                "responseMimeType": "application/json",
                "responseSchema": {
                    "type": "OBJECT",
                    "properties": {"status": {"type": "STRING", "enum": ["ok"]}, "sum": {"type": "INTEGER"}},
                    "required": ["status", "sum"],
                },
            }
        )
    elif stage.startswith("image_"):
        config["responseMimeType"] = "application/json"
    return {"contents": [{"role": "user", "parts": parts}], "generationConfig": config}, expected


def run(args):
    directory = args.output_dir.resolve()
    directory.mkdir(parents=True, exist_ok=True)
    if args.stage.startswith("image_"):
        with connect(directory) as db:
            if not db.execute(
                "SELECT 1 FROM attempts WHERE stage LIKE 'text_%' AND status='passed'"
            ).fetchone():
                raise ValueError("Text generation must pass before image probes.")
    key = args.key_file.read_text(encoding="utf-8-sig").strip()
    if not key or any(c.isspace() for c in key):
        raise ValueError("Credential file must contain one token.")
    payload, expected = build_payload(args.stage, directory)
    timeout = httpx.Timeout(connect=10, read=args.timeout, write=20, pool=10)
    headers = {"x-goog-api-key": key, "Content-Type": "application/json"}
    report = {
        "stage": args.stage,
        "started_at": stamp(),
        "model": MODEL,
        "read_timeout_seconds": args.timeout,
        "application_live_enabled": False,
        "price_source": PRICE_SOURCE,
        "price_checked_on": "2026-10-24",
        "automatic_retries": 0,
        "image_uploaded": args.stage.startswith("image_"),
        "research_material_uploaded": False,
        "network_route": "environment_proxy",
    }
    with httpx.Client(timeout=timeout, follow_redirects=False, trust_env=True) as client:
        # Include the complete request so schema/system tokens participate in the input estimate.
        counter = client.post(
            BASE + ":countTokens",
            headers=headers,
            json={"generateContentRequest": {"model": "models/" + MODEL, **payload}},
        )
        if counter.status_code != 200:
            raise ValueError(f"Token preflight failed: HTTP {counter.status_code}; no generation dispatched.")
        input_tokens = counter.json()["totalTokens"]
        report["input_token_estimate"] = input_tokens
        report["reserved_usd"] = reserve(
            directory, args.stage, input_tokens, payload["generationConfig"]["maxOutputTokens"]
        )
        report["request_sha256"] = hashlib.sha256(safe_json(payload).encode()).hexdigest()
        (directory / f"{args.stage}.json").write_text(
            safe_json({**report, "state": "reserved_before_dispatch"}), encoding="utf-8"
        )
        print(
            safe_json(
                {
                    "stage": args.stage,
                    "state": "dispatching_once",
                    "input_tokens": input_tokens,
                    "reserved_usd": report["reserved_usd"],
                }
            ),
            flush=True,
        )
        start = time.monotonic()
        phase = "response_headers"
        result = None
        try:
            streaming = args.stage == "text_stream" or args.stream
            report["streaming"] = streaming
            suffix = ":streamGenerateContent?alt=sse" if streaming else ":generateContent"
            with client.stream("POST", BASE + suffix, headers=headers, json=payload) as response:
                report["http_status"] = response.status_code
                report["headers_seconds"] = round(time.monotonic() - start, 3)
                phase = "response_body"
                if streaming and response.status_code == 200:
                    combined, text = {}, ""
                    for line in response.iter_lines():
                        if time.monotonic() - start > 150:
                            raise TimeoutError("Total stream deadline reached")
                        if line.startswith("data:") and line[5:].strip() not in {"", "[DONE]"}:
                            report.setdefault("first_data_seconds", round(time.monotonic() - start, 3))
                            packet = extract_response(json.loads(line[5:]))
                            text += packet.pop("text")
                            combined.update({k: v for k, v in packet.items() if v})
                    result = {**combined, "text": text}
                else:
                    blocks, size = [], 0
                    for block in response.iter_bytes():
                        report.setdefault("first_data_seconds", round(time.monotonic() - start, 3))
                        size += len(block)
                        if size > 1024 * 1024:
                            raise ValueError("Probe response exceeds limit")
                        blocks.append(block)
                    body = json.loads(b"".join(blocks))
                    if response.status_code == 200:
                        result = extract_response(body)
                    else:
                        report["error"] = body.get("error", {})
            report["elapsed_seconds"] = round(time.monotonic() - start, 3)
            report["state"] = "response_received"
        except (httpx.HTTPError, OSError, ValueError) as exc:
            report.update(
                {
                    "state": "outcome_unknown_no_retry",
                    "failed_phase": phase,
                    "error_type": type(exc).__name__,
                    "elapsed_seconds": round(time.monotonic() - start, 3),
                }
            )
        if result:
            report.update(result)
            text = result.get("text", "").strip()
            try:
                actual = json.loads(text) if isinstance(expected, dict) else text
            except ValueError:
                actual = None
            report["content_valid"] = actual == expected
        report["passed"] = bool(
            result
            and report.get("http_status") == 200
            and report.get("finish_reason") == "STOP"
            and report.get("content_valid")
        )
        cost = estimate_usage(report.get("usage_metadata", {}))
        report["estimated_usage_cost_usd"] = cost
        report["cost_is_provider_invoice"] = False
        redacted = safe_json(report).replace(key, "[REDACTED]")
        with connect(directory) as db:
            db.execute(
                "UPDATE attempts SET status=?,settled_usd=?,report=? WHERE stage=?",
                ("passed" if report["passed"] else report["state"], cost, redacted, args.stage),
            )
        (directory / f"{args.stage}.json").write_text(redacted, encoding="utf-8")
        print(redacted, flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--key-file", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument(
        "--stage",
        choices=["text_original", "text_minimal", "text_stream", "image_a", "image_b", "image_b_nonstream"],
        required=True,
    )
    parser.add_argument("--timeout", type=float, default=120)
    parser.add_argument("--stream", action="store_true")
    args = parser.parse_args()
    if not 35 <= args.timeout <= 120:
        parser.error("Read timeout must be between 35 and 120 seconds")
    run(args)


if __name__ == "__main__":
    main()
