"""Durable asynchronous Batch transport rehearsal; no business-stage routing.

LangGraph suspends each model node with an interrupt. This queue only groups
ready requests and returns immutable transport receipts to those exact nodes.
"""

import copy
import hashlib
import json
from pathlib import Path

from langgraph.types import interrupt

from .config import data_root
from .domain import DomainError
from .offline_fixture import OfflineProvider
from .store import audit, connect, encode, now, uid
from .vertex_batch import fixture_request, input_jsonl, parse_output, request_hash
from .workflow_prompts import digest


def _response(row):
    if row["state"] == "response_saved":
        body = json.loads(row["response"])
        if digest(body) != row["response_sha256"]:
            raise DomainError("Batch 响应回执已改变。", "GRAPH_STATE_INVALID")
        return body
    if row["state"] == "row_failed":
        raise DomainError("Batch 此行失败；未记为未识别到行为，也未自动重试。", "BATCH_ROW_FAILED")
    if row["state"] == "outcome_unknown":
        raise DomainError("Batch 此行缺失或回执未知，禁止自动重发。", "GRAPH_OUTCOME_UNKNOWN")
    if row["state"] == "cancelled":
        raise DomainError("批次已取消。", "RUN_CANCELLED")
    return None


def exchange(snapshot, call_id, stage, payload):
    if (
        snapshot.get("execution_mode") != "offline_fixture"
        or snapshot.get("batch_transport") != "vertex_batch_fixture_v1"
    ):
        raise DomainError("当前 Batch 队列仅允许独立合成验收素材。", "OFFLINE_ONLY")
    wire = fixture_request(payload, call_id)
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        link = db.execute(
            "SELECT 1 FROM batch_run_items WHERE run_id=? AND round_id=?",
            (snapshot["run_id"], snapshot["batch_round_id"]),
        ).fetchone()
        if not link:
            raise DomainError("Batch 请求与冻结批次不对应。", "BATCH_REQUEST_INVALID")
        db.execute(
            "INSERT OR IGNORE INTO vertex_batch_requests VALUES(?,?,?,?,'queued',?,?,NULL,NULL,NULL,NULL,?)",
            (
                call_id,
                snapshot["run_id"],
                snapshot["batch_round_id"],
                stage,
                encode(wire),
                request_hash(wire),
                now(),
            ),
        )
        row = db.execute("SELECT * FROM vertex_batch_requests WHERE id=?", (call_id,)).fetchone()
        if row["request_sha256"] != request_hash(wire) or row["run_id"] != snapshot["run_id"]:
            raise DomainError("已排队 Batch 请求被改变。", "BATCH_REQUEST_INVALID")
        body = _response(row)
    # Always execute the same interrupt on node replay, including when the
    # asynchronously saved response has arrived since the previous invocation.
    answer = interrupt(
        {
            "kind": "batch_result",
            "call_id": call_id,
            "stage": stage,
            "round_id": snapshot["batch_round_id"],
            "request_sha256": request_hash(wire),
            "message": "等待离线 Batch 传输回执；没有调用谷歌服务。",
        }
    )
    if answer != {"batch_call_id": call_id}:
        raise DomainError("Batch 恢复回执与当前断点不一致。", "BATCH_RESUME_INVALID")
    with connect() as db:
        row = db.execute("SELECT * FROM vertex_batch_requests WHERE id=?", (call_id,)).fetchone()
        body = _response(row)
    if body is None:
        raise DomainError("Batch 结果尚未到达，未推进工作流。", "BATCH_RESULT_PENDING")
    return body


def resume_value(run_id, current_interrupt):
    value = current_interrupt.value
    with connect() as db:
        row = db.execute(
            "SELECT * FROM vertex_batch_requests WHERE id=? AND run_id=?", (value.get("call_id"), run_id)
        ).fetchone()
        if (
            not row
            or row["request_sha256"] != value.get("request_sha256")
            or row["round_id"] != value.get("round_id")
        ):
            raise DomainError("Batch 回执不能恢复此 LangGraph 断点。", "BATCH_RESUME_INVALID")
        result = _response(row)
    return {"batch_call_id": row["id"]} if result is not None else None


def _write_once(path, value):
    if path.exists():
        if path.read_bytes() != value:
            raise DomainError("不可变 Batch 收据文件已存在且内容不同。", "BATCH_RECEIPT_CONFLICT")
        return
    temporary = path.with_suffix(".tmp")
    temporary.write_bytes(value)
    temporary.replace(path)


def _queue_group():
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        first = db.execute(
            "SELECT q.* FROM vertex_batch_requests q JOIN analysis_runs r ON r.id=q.run_id WHERE q.state='queued' AND r.cancel_requested=0 ORDER BY q.created_at,q.id LIMIT 1"
        ).fetchone()
        if first is None:
            return False
        rows = list(
            db.execute(
                "SELECT q.* FROM vertex_batch_requests q JOIN analysis_runs r ON r.id=q.run_id WHERE q.state='queued' AND q.round_id=? AND q.stage=? AND r.cancel_requested=0 ORDER BY q.created_at,q.id LIMIT 100",
                (first["round_id"], first["stage"]),
            )
        )
        selected, requests, size = [], [], 0
        for row in rows:
            request = json.loads(row["wire_request"])
            if request_hash(request) != row["request_sha256"]:
                raise DomainError("Batch 排队请求已被改变。", "BATCH_REQUEST_INVALID")
            item_size = len(encode({"request": request}).encode("utf-8")) + 1
            if selected and size + item_size > 50_000_000:
                break
            size += item_size
            selected.append(row)
            requests.append(request)
        identifier = uid()
        root = data_root() / "batch_jobs" / identifier
        root.mkdir(parents=True)
        contents = input_jsonl(requests)
        _write_once(root / "input.jsonl", contents)
        record = {
            "execution_mode": "offline_fixture",
            "cloud_dispatched": False,
            "row_count": len(selected),
            "input_file": str(root / "input.jsonl"),
            "input_sha256": hashlib.sha256(contents).hexdigest(),
            "output_file": str(root / "output.jsonl"),
            "request_ids": [r["id"] for r in selected],
        }
        db.execute(
            "INSERT INTO vertex_batch_jobs VALUES(?,?,?,'prepared',?,?,?)",
            (identifier, first["round_id"], first["stage"], encode(record), now(), now()),
        )
        for row in selected:
            db.execute(
                "UPDATE vertex_batch_requests SET state='pending',job_id=? WHERE id=?",
                (identifier, row["id"]),
            )
        audit(db, "prepare_offline_batch_job", identifier, {"rows": len(selected), "cloud_dispatched": False})
    return True


def _complete(job, provider):
    record = json.loads(job["record"])
    input_path, output_path = Path(record["input_file"]), Path(record["output_file"])
    if hashlib.sha256(input_path.read_bytes()).hexdigest() != record["input_sha256"]:
        raise DomainError("Batch 输入收据已改变。", "BATCH_RECEIPT_CONFLICT")
    with connect() as db:
        rows = list(
            db.execute("SELECT * FROM vertex_batch_requests WHERE job_id=? ORDER BY id", (job["id"],))
        )
        source_calls = {
            r["id"]: json.loads(
                db.execute("SELECT record FROM graph_calls WHERE id=?", (r["id"],)).fetchone()[0]
            )
            for r in rows
        }
    if not output_path.exists():
        output = []
        # Deliberately reverse order, so normal execution exercises row matching.
        for row in reversed(rows):
            request = json.loads(row["wire_request"])
            if request_hash(request) != row["request_sha256"]:
                raise DomainError("Batch 请求哈希变化，未生成模拟输出。", "BATCH_REQUEST_INVALID")
            source = source_calls[row["id"]]
            if digest(source["payload"]) != source["request_sha256"]:
                raise DomainError("原始模型请求已改变。", "GRAPH_STATE_INVALID")
            with connect() as db:
                cancelled = db.execute(
                    "SELECT cancel_requested FROM analysis_runs WHERE id=?", (row["run_id"],)
                ).fetchone()[0]
            if cancelled:
                output.append(
                    encode(
                        {
                            "request": request,
                            "status": {"code": 1, "message": "cancelled_locally_before_simulation"},
                        }
                    )
                )
            else:
                response = provider.generate(copy.deepcopy(source["payload"]))
                output.append(encode({"request": request, "response": response, "status": ""}))
        _write_once(output_path, ("\n".join(output) + "\n").encode("utf-8"))
    contents = output_path.read_bytes()
    results = parse_output(contents, {r["request_sha256"]: r["id"] for r in rows})
    record["output_sha256"] = hashlib.sha256(contents).hexdigest()
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        for result in results:
            row = next(r for r in rows if r["id"] == result["id"])
            cancelled = db.execute(
                "SELECT cancel_requested FROM analysis_runs WHERE id=?", (row["run_id"],)
            ).fetchone()[0]
            if cancelled:
                db.execute("UPDATE vertex_batch_requests SET state='cancelled' WHERE id=?", (result["id"],))
                db.execute(
                    "UPDATE analysis_runs SET state='cancelled',updated_at=? WHERE id=? AND state='awaiting_batch'",
                    (now(), row["run_id"]),
                )
                continue
            response = result["response"]
            db.execute(
                "UPDATE vertex_batch_requests SET state=?,response=?,response_sha256=?,error=? WHERE id=?",
                (
                    result["state"],
                    encode(response) if response is not None else None,
                    digest(response) if response is not None else None,
                    encode(result["status"]),
                    result["id"],
                ),
            )
        all_cancelled = all(
            r[0] == "cancelled"
            for r in db.execute("SELECT state FROM vertex_batch_requests WHERE job_id=?", (job["id"],))
        )
        db.execute(
            "UPDATE vertex_batch_jobs SET state=?,record=?,updated_at=? WHERE id=?",
            ("cancelled" if all_cancelled else "completed", encode(record), now(), job["id"]),
        )
        for run_id in {r["run_id"] for r in rows}:
            db.execute(
                "UPDATE analysis_runs SET state='queued',updated_at=? WHERE id=? AND state='awaiting_batch' AND cancel_requested=0",
                (now(), run_id),
            )
    return True


def process_one(provider=None):
    """A single queue tick, called by the existing single analysis worker."""
    with connect() as db:
        job = db.execute(
            "SELECT * FROM vertex_batch_jobs WHERE state IN ('prepared','running') ORDER BY created_at,id LIMIT 1"
        ).fetchone()
    if job is None:
        return _queue_group()
    if job["state"] == "prepared":
        with connect() as db:
            db.execute(
                "UPDATE vertex_batch_jobs SET state='running',updated_at=? WHERE id=?", (now(), job["id"])
            )
        return True
    try:
        return _complete(job, provider or OfflineProvider())
    except Exception as exc:
        # There is no real dispatch in this queue. Preserve the same conservative
        # unknown-outcome policy that a future authorized transport must follow.
        with connect() as db:
            db.execute("BEGIN IMMEDIATE")
            record = json.loads(job["record"])
            record["error"] = exc.code if isinstance(exc, DomainError) else type(exc).__name__
            db.execute(
                "UPDATE vertex_batch_jobs SET state='outcome_unknown',record=?,updated_at=? WHERE id=?",
                (encode(record), now(), job["id"]),
            )
            rows = list(
                db.execute("SELECT DISTINCT run_id FROM vertex_batch_requests WHERE job_id=?", (job["id"],))
            )
            db.execute(
                "UPDATE vertex_batch_requests SET state='outcome_unknown',error=? WHERE job_id=? AND state='pending'",
                (record["error"], job["id"]),
            )
            for row in rows:
                db.execute(
                    "UPDATE analysis_runs SET state='queued',updated_at=? WHERE id=? AND state='awaiting_batch' AND cancel_requested=0",
                    (now(), row["run_id"]),
                )
        return True
