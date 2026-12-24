"""Explicit live SDK protocol acceptance using synthetic text, never research media."""

import argparse
import json
import time
from pathlib import Path

from mouse_harness.candidate_provider import cloud_settings, pricing_snapshot, usage_cost
from mouse_harness.interactions_provider import SdkInteractionProvider, response_body
from mouse_harness.provider_profile import current_profile
from mouse_harness.store import encode
from mouse_harness.workflow_prompts import digest
from mouse_harness.gcs_transport import TransportError


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--authorize-live", action="store_true", required=True)
    parser.add_argument("--background", action="store_true")
    parser.add_argument("--empty-values", action="store_true")
    parser.add_argument("--json-envelope", action="store_true")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=False)
    pricing = pricing_snapshot()
    receipt = {
        "scope": "synthetic_text_tool_roundtrip",
        "model": "gemini-3.8-flash",
        "pricing": pricing,
        "calls": [],
        "passed": False,
    }
    (args.output / "authorization.json").write_text(
        encode(
            {
                "authorized": True,
                "max_creates": 2,
                "background": args.background,
                "research_media": False,
                "empty_values": args.empty_values,
                "json_envelope": args.json_envelope,
            }
        ),
        encoding="utf-8",
    )
    with SdkInteractionProvider(cloud_settings(), profile=current_profile()) as provider:
        request = {
            "model": "gemini-3.8-flash",
            "background": args.background,
            "store": True,
            "input": "Call read_probe exactly once to obtain the acceptance nonce. Then return JSON containing nonce and ok:true. Do not invent the nonce."
            + (
                " Also return facts_json as a JSON string encoding facts exactly as received, preserving the empty events array, null unknown, and empty object. If tool_result_json is supplied, parse that JSON string to read the original result."
                if args.empty_values
                else ""
            ),
            "tools": [
                {
                    "type": "function",
                    "name": "read_probe",
                    "description": "Read synthetic acceptance nonce.",
                    "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
                }
            ],
            "generation_config": {
                "thinking_level": "medium",
                "max_output_tokens": 2048,
                "thinking_summaries": "none",
            },
            "response_format": {
                "type": "text",
                "mime_type": "application/json",
                "schema": {
                    "type": "object",
                    "properties": {
                        "nonce": {"type": "string"},
                        "ok": {"type": "boolean"},
                        **({"facts_json": {"type": "string"}} if args.empty_values else {}),
                    },
                    "required": ["nonce", "ok"] + (["facts_json"] if args.empty_values else []),
                },
            },
        }
        for index in range(2):
            folder = args.output / str(index)
            folder.mkdir()
            (folder / "request.json").write_text(encode(request), encoding="utf-8")
            started = time.monotonic()
            entry = {
                "index": index,
                "request_sha256": digest(request),
                "state": "dispatched",
                "cost_usd": None,
            }
            receipt["calls"].append(entry)
            (args.output / "receipt.json").write_text(encode(receipt), encoding="utf-8")
            try:
                raw = provider.sdk.create(request)
            except TransportError as exc:
                entry.update(
                    state=exc.state,
                    http_status=exc.http_status,
                    cause_type=exc.cause_type,
                    elapsed_seconds=time.monotonic() - started,
                )
                (args.output / "receipt.json").write_text(encode(receipt), encoding="utf-8")
                print(encode(entry), flush=True)
                break
            (folder / "create.json").write_text(encode(raw), encoding="utf-8")
            deadline = time.monotonic() + 180
            while raw["status"] in {"queued", "in_progress"} and time.monotonic() < deadline:
                time.sleep(2)
                raw = provider.sdk.get(raw["id"])
                (folder / "poll.json").write_text(encode(raw), encoding="utf-8")
            normalized = response_body(raw, "protocol-probe", digest(request), request=request)
            entry.update(
                state=raw["status"],
                interaction_id=raw.get("id"),
                model=raw.get("model"),
                elapsed_seconds=time.monotonic() - started,
                usage=raw.get("usage"),
                cost_usd=usage_cost(normalized, pricing),
                errors=raw.get("errors", []),
            )
            (args.output / "receipt.json").write_text(encode(receipt), encoding="utf-8")
            print(encode(entry), flush=True)
            if index == 0 and raw["status"] == "requires_action":
                calls = [s for s in raw.get("steps", []) if s["type"] == "function_call"]
                if len(calls) != 1 or calls[0]["name"] != "read_probe":
                    break
                value = {"nonce": "harness-protocol-7319"}
                if args.empty_values:
                    value["facts"] = {"events": [], "unknown": None, "object": {}}
                if args.json_envelope:
                    value = {"tool_result_json": encode(value)}
                request = {
                    **request,
                    "previous_interaction_id": raw["id"],
                    "input": [
                        {
                            "type": "function_result",
                            "call_id": calls[0]["id"],
                            "name": "read_probe",
                            "result": [{"type": "text", "text": encode(value)}],
                            "is_error": False,
                        }
                    ],
                }
            elif index == 1 and raw["status"] == "completed":
                text = "".join(p.get("text", "") for p in normalized["candidates"][0]["content"]["parts"])
                result = json.loads(text)
                if args.empty_values:
                    result["facts"] = json.loads(result.pop("facts_json"))
                receipt["passed"] = result == {
                    "nonce": "harness-protocol-7319",
                    "ok": True,
                    **({"facts": {"events": [], "unknown": None, "object": {}}} if args.empty_values else {}),
                }
            else:
                break
        (args.output / "receipt.json").write_text(encode(receipt), encoding="utf-8")
        print(encode({"passed": receipt["passed"]}), flush=True)
        return 0 if receipt["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
