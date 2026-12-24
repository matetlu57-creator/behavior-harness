"""Known-ID overlap checks for one immutable source and one output collection."""

import json
from dataclasses import dataclass
from pathlib import Path

from .domain import DomainError
from .store import connect

POLICY = "same_behavior_shared_id_v1"


@dataclass(frozen=True)
class ClipSelection:
    selection_id: str
    source_sha256: str
    behavior: str
    mouse_ids: tuple[int, ...]
    start_frame: int
    end_frame: int
    participants_complete: bool


def inspect_selections(selections):
    conflicts = []
    for index, a in enumerate(selections):
        for b in selections[index + 1 :]:
            if a.source_sha256 != b.source_sha256 or a.behavior != b.behavior:
                continue
            shared = sorted(set(a.mouse_ids) & set(b.mouse_ids))
            start, end = max(a.start_frame, b.start_frame), min(a.end_frame, b.end_frame)
            if shared and start < end:
                conflicts.append(
                    {
                        "a": a.selection_id,
                        "b": b.selection_id,
                        "behavior": a.behavior,
                        "shared_ids": shared,
                        "overlap_frames_half_open": [start, end],
                    }
                )
    unresolved = [s.selection_id for s in selections if not s.mouse_ids or not s.participants_complete]
    return {
        "policy": POLICY,
        "comparison_basis": "source_sha256_behavior_any_shared_visual_id_actual_crop_half_open",
        "selection_count": len(selections),
        "conflicts": conflicts,
        "unresolved_participants": unresolved,
        "known_id_overlap_free": not conflicts,
        "fully_verifiable": not conflicts and not unresolved,
        "status": "conflict" if conflicts else "participants_unresolved" if unresolved else "verified",
    }


def require_nonoverlap(report):
    if report["conflicts"]:
        first = report["conflicts"][0]
        raise DomainError(
            f"同一行为的实际裁剪区间重叠：{first['a']} / {first['b']}，共享ID {first['shared_ids']}，源帧{first['overlap_frames_half_open']}。请精查边界或拒绝重复候选后再导出。",
            "CROP_OVERLAP_DETECTED",
        )
    return report


def stored_selections(snapshot, *, actual=False):
    """Historical test versions are separate; an explicit set may span multiple runs."""
    plan = snapshot["plan"]
    collection = plan.get("export_set_id")
    with connect() as db:
        rows = db.execute(
            "SELECT a.id,a.summary,a.video_path,o.publication FROM conversation_artifacts a JOIN analysis_runs r ON r.id=a.run_id LEFT JOIN dataset_outputs o ON o.artifact_id=a.id WHERE json_extract(r.snapshot,'$.plan.export_set_id')=?"
            if collection
            else "SELECT a.id,a.summary,a.video_path,o.publication FROM conversation_artifacts a LEFT JOIN dataset_outputs o ON o.artifact_id=a.id WHERE a.run_id=?",
            (collection or snapshot["run_id"],),
        ).fetchall()
    result = []
    for row in rows:
        publication = json.loads(row["publication"]) if row["publication"] else None
        if publication and publication["decision"] == "rejected":
            continue
        if actual or publication and publication["decision"] == "accepted":
            folder = Path(publication["bundle"]["path"]) if publication else Path(row["video_path"]).parent
            annotation = json.loads((folder / "annotation.json").read_text(encoding="utf-8"))
            metadata = json.loads((folder / "metadata.json").read_text(encoding="utf-8"))
            result.append(selection_from_values(annotation, metadata, row["id"]))
            continue
        value = json.loads(row["summary"]).get("clip_selection")
        if value:
            value["mouse_ids"] = tuple(value["mouse_ids"])
            result.append(ClipSelection(**value))
    return result


def selection_from_values(annotation, metadata, identifier):
    from .dataset_outputs import LABELS

    provenance = metadata["provenance"]
    source = next(f["sha256"] for f in provenance["input_files"] if Path(f["path"]).suffix.lower() != ".json")
    span = provenance.get("input_frame_range") or provenance["offsets"]["source_clip_local_half_open"]
    origin = annotation.get("analysis_provenance") or provenance.get("analysis_provenance") or {}
    complete = bool(annotation.get("confidence") == "human_confirmed" or origin.get("participants_complete"))
    return ClipSelection(
        identifier,
        source,
        LABELS.get(annotation["behavior"], annotation["behavior"]),
        tuple(sorted(annotation["mouse_ids"])),
        span["start"],
        span["end"],
        complete,
    )
