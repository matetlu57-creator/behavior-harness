"""Local human review endpoints; model tools cannot submit decisions or publish."""

import json
from pathlib import Path
from typing import Literal

from fastapi import APIRouter
from fastapi.responses import Response
from pydantic import Field, StrictInt

from .delivery import verified_file_response, verify_immutable_file
from .dataset_outputs import LABELS, ROLES, role_observations
from .domain import DomainError
from .graph_api import require_run
from .graph_definition import Strict
from .graph_runtime import trace
from .output_review import persist_review, targets, reviewed_overlap
from .store import connect, encode, now
from .workflow_contract import ParticipantRole
from .workflow_prompts import digest

router = APIRouter(prefix="/api/v1")


class Decision(Strict):
    output_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    audit_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    decision: Literal["accept", "reject"]
    mouse_ids: list[StrictInt] = Field(max_length=100)
    participants: list[ParticipantRole] = Field(max_length=2)


class Review(Strict):
    graph_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    interrupt_id: str = Field(min_length=1, max_length=160)
    review_kind: Literal["offline_software", "human_behavior"]
    reviewer_label: str = Field(min_length=1, max_length=100)
    note: str = Field(min_length=1, max_length=1600)
    confirm_review: bool = Field(strict=True)
    decisions: list[Decision] = Field(min_length=1, max_length=100)


@router.get("/conversations/{conversation_id}/runs/{run_id}/output-review")
def get_outputs(conversation_id: str, run_id: str):
    with connect() as db:
        row = require_run(db, conversation_id, run_id)
        snapshot = json.loads(row["snapshot"])
    return {
        "outputs": targets(run_id),
        "execution_mode": snapshot["execution_mode"],
        "role_names": ROLES,
        "review_kind": "offline_software" if snapshot["execution_mode"] != "vertex_ai" else "human_behavior",
    }


@router.post("/conversations/{conversation_id}/runs/{run_id}/output-review")
def submit_review(conversation_id: str, run_id: str, payload: Review):
    if not payload.confirm_review or not payload.reviewer_label.strip() or not payload.note.strip():
        raise DomainError("请填写审核人、说明并明确核对本批片段。", "OUTPUT_REVIEW_REQUIRED")
    signature = digest(payload.model_dump())
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row = require_run(db, conversation_id, run_id)
        snapshot = json.loads(row["snapshot"])
        old = db.execute(
            "SELECT record FROM dataset_review_sets WHERE interrupt_id=? AND run_id=?",
            (payload.interrupt_id, run_id),
        ).fetchone()
        if old:
            saved = json.loads(old[0])
            if saved["request_sha256"] != signature:
                raise DomainError("此审核断点已经记录了其他决定。", "OUTPUT_REVIEW_CONFLICT", 409)
            return {"review_set_id": saved["id"], "recorded": True}
        if (
            row["state"] != "awaiting_confirmation"
            or row["cancel_requested"]
            or payload.graph_digest != snapshot["graph_digest"]
        ):
            raise DomainError("当前运行不在对应的输出审核点。", "OUTPUT_REVIEW_CONFLICT", 409)
        actual = trace(run_id)
        gate = next(
            (
                i
                for i in actual["interrupts"]
                if i["id"] == payload.interrupt_id and i["value"].get("kind") == "human_event_review"
            ),
            None,
        )
        if gate is None:
            raise DomainError("输出审核断点已变化。", "GRAPH_INTERRUPT_STALE", 409)
        software = snapshot["execution_mode"] != "vertex_ai" or snapshot["input_report"].get(
            "is_synthetic_fixture", False
        )
        if (payload.review_kind == "human_behavior") == software:
            raise DomainError(
                "合成素材只能记录软件验收，真实行为人审需对应真实素材。", "OUTPUT_REVIEW_KIND", 409
            )
        expected = {t["output_id"]: t for t in gate["value"]["events"]}
        if len(payload.decisions) != len(expected) or {d.output_id for d in payload.decisions} != set(
            expected
        ):
            raise DomainError("须逐片决定，不能遗漏、重复或加入其他样本。", "OUTPUT_REVIEW_INCOMPLETE")
        for choice in payload.decisions:
            target = expected[choice.output_id]
            if choice.audit_sha256 != target["audit"]["sha256"] or not target["audit"]["passed"]:
                raise DomainError("审核回执不匹配或未通过，不能继续。", "OUTPUT_REVIEW_CONFLICT", 409)
            if choice.decision == "reject":
                continue
            output = db.execute(
                "SELECT draft FROM dataset_outputs WHERE id=? AND run_id=?", (choice.output_id, run_id)
            ).fetchone()
            bundle = json.loads(output[0])
            tracks = json.loads((Path(bundle["path"]) / "tracks.json").read_text(encoding="utf-8"))
            observed = {d["track_id"] for f in tracks for d in f["detections"] if d["track_id"] is not None}
            definition = next(
                b["content"]
                for b in snapshot["plan"]["behaviors"]
                if LABELS[b["content"]["behavior_id"]] == target["behavior"]
            )
            count = definition["participant_count"]
            if (
                not choice.mouse_ids
                or len(choice.mouse_ids) != len(set(choice.mouse_ids))
                or set(choice.mouse_ids) - observed
                or (count["min"] is not None and len(choice.mouse_ids) < count["min"])
                or (count["max"] is not None and len(choice.mouse_ids) > count["max"])
            ):
                raise DomainError(
                    "审核参与者必须在实际观测中且满足冻结人数条件。", "OUTPUT_PARTICIPANTS_INVALID"
                )
            role_observations(
                target["behavior"],
                choice.mouse_ids,
                [p.model_dump() for p in choice.participants],
                required=True,
            )
        if snapshot["plan"].get("clip_overlap_policy"):
            reviewed_overlap(
                {**snapshot, "run_id": run_id},
                [d.model_dump() for d in payload.decisions],
                payload.review_kind,
            )
        saved = persist_review(
            db,
            run_id=run_id,
            chunk_no=gate["value"]["chunk_no"],
            interrupt_id=payload.interrupt_id,
            choices=[d.model_dump() for d in payload.decisions],
            reviewer=payload.reviewer_label,
            note=payload.note,
            review_kind=payload.review_kind,
            signature=signature,
        )
        record = json.loads(row["record"])
        record.update(
            dataset_review_set_id=saved["id"],
            confirmed_interrupt_id=payload.interrupt_id,
            phase_label="输出审核已记录，等待工具生成审核版本",
        )
        db.execute(
            "UPDATE analysis_runs SET state='queued',record=?,updated_at=? WHERE id=?",
            (encode(record), now(), run_id),
        )
        return {"review_set_id": saved["id"], "recorded": True}


def output_bundle(conversation_id, run_id, output_id, version):
    with connect() as db:
        require_run(db, conversation_id, run_id)
        row = db.execute(
            "SELECT * FROM dataset_outputs WHERE id=? AND run_id=?", (output_id, run_id)
        ).fetchone()
    if row is None:
        raise DomainError("输出审核样本不存在。", "NOT_FOUND", 404)
    if version == "reviewed":
        publication = json.loads(row["publication"]) if row["publication"] else None
        if not publication or publication["decision"] != "accepted":
            raise DomainError("此样本尚无通过审核的版本。", "OUTPUT_REVIEW_REQUIRED", 409)
        bundle = publication["bundle"]
    else:
        bundle = json.loads(row["draft"])
    for name, sha in bundle["hashes"].items():
        verify_immutable_file(Path(bundle["path"]) / name, sha)
    return bundle


@router.api_route(
    "/conversations/{conversation_id}/runs/{run_id}/output-review/{output_id}/download",
    methods=["GET", "HEAD"],
)
def download(
    conversation_id: str, run_id: str, output_id: str, version: Literal["draft", "reviewed"] = "draft"
):
    bundle = output_bundle(conversation_id, run_id, output_id, version)
    return verified_file_response(
        bundle["archive_path"],
        bundle["archive_sha256"],
        filename=f"{output_id}.{version}.zip",
        media_type="application/zip",
    )


@router.get("/conversations/{conversation_id}/runs/{run_id}/output-review/{output_id}/json-preview")
def json_preview(
    conversation_id: str, run_id: str, output_id: str, version: Literal["draft", "reviewed"] = "draft"
):
    bundle = output_bundle(conversation_id, run_id, output_id, version)
    text = "\n\n".join(
        f"```json:{name}\n{(Path(bundle['path']) / name).read_text(encoding='utf-8').strip()}\n```"
        for name in ("annotation.json", "metadata.json", "tracks.json")
    )
    return Response(text, media_type="text/markdown; charset=utf-8")


@router.get("/conversations/{conversation_id}/runs/{run_id}/output-review/{output_id}/overlay")
def overlay(conversation_id: str, run_id: str, output_id: str):
    bundle = output_bundle(conversation_id, run_id, output_id, "draft")
    root = Path(bundle["path"])
    clip = json.loads((root / "metadata.json").read_text(encoding="utf-8"))["clip"]
    tracks = json.loads((root / "tracks.json").read_text(encoding="utf-8"))
    return {
        **{k: clip[k] for k in ("fps", "width", "height")},
        "frames": [
            {"detections": [{"track_id": d["track_id"], "box": d["box"]} for d in f["detections"]]}
            for f in tracks
        ],
    }
