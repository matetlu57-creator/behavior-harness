"""Read-only workflow descriptions and ledger facts, never synthetic execution stages."""

import json

from .conversation_store import TERMINAL, require_conversation
from .provider_profile import current_profile
from .store import connect

TARGET_STAGES = [
    {
        "id": "input",
        "title": "上传与校验",
        "status": "implemented",
        "detail": "视频、tracks、metadata；来源哈希与源帧时间核验已接通。",
    },
    {
        "id": "identity_repair",
        "title": "动态浏览 · AI修ID",
        "status": "implemented",
        "detail": "新计划执行动态身份提案，按真实观测分段；不覆盖原始轨迹。",
    },
    {
        "id": "identity_commit",
        "title": "身份校验与提交",
        "status": "implemented",
        "detail": "独立AI复核、完整观测覆盖和同帧冲突校验后提交局部版本；未决阻止行为阶段。",
    },
    {
        "id": "behavior",
        "title": "按要求动态识别",
        "status": "implemented",
        "detail": "基于当前已提交局部身份及逐行为系统提示词识别；结果仍待人工复核。",
    },
    {
        "id": "refine",
        "title": "边界与参与者精查",
        "status": "implemented",
        "detail": "独立精查真实事件与裁剪范围；有界工具补证或身份疑点返回身份阶段。",
    },
    {
        "id": "export",
        "title": "采集与四文件导出",
        "status": "implemented",
        "detail": "核验当前身份和连续原帧后输出视频及三个JSON；保留原视觉ID和全部观测。",
    },
]


def _stage(identifier, title, passed, running=False, failed=False, detail=""):
    return {
        "id": identifier,
        "title": title,
        "status": "passed" if passed else "running" if running else "failed" if failed else "pending",
        "detail": detail,
    }


def workflow_status(conversation_id=None):
    with connect() as db:
        from .graph_store import config_view

        policy = config_view(db)["content"].get("identity_policy", "repair")
        raw = policy == "preserve_visual_ids"
        if conversation_id is not None:
            require_conversation(db, conversation_id)
            row = db.execute(
                "SELECT * FROM analysis_runs WHERE conversation_id=? ORDER BY rowid DESC LIMIT 1",
                (conversation_id,),
            ).fetchone()
        else:
            row = db.execute("SELECT * FROM analysis_runs ORDER BY rowid DESC LIMIT 1").fetchone()
        beta_verified = db.execute(
            "SELECT COUNT(*) FROM analysis_runs WHERE state='completed' AND json_extract(record,'$.execution_mode')='vertex_ai' AND json_extract(snapshot,'$.provider_profile.api_version')='v1beta1' AND json_extract(snapshot,'$.provider_profile.media_processing')='AGENTIC'"
        ).fetchone()[0]
        result = {
            "identity_policy": policy,
            "configured_profile": current_profile(),
            "native_agentic_live_runs_completed": beta_verified,
            "full_identity_workflow_ready": True,
            "multi_turn_video_continuation_ready": True,
            "target_stages": [
                TARGET_STAGES[0],
                {
                    "id": "behavior",
                    "title": "按提示词识别行为",
                    "status": "implemented",
                    "detail": "结合视频与原始跟踪ID，应用各行为专用说明，不修ID。",
                },
                {
                    "id": "refine",
                    "title": "按提示词精查裁剪边界",
                    "status": "implemented",
                    "detail": "明确动作区间和实际裁剪区间；具体边界优先于默认展示时长。",
                },
                {
                    "id": "export",
                    "title": "工具裁剪与四文件导出",
                    "status": "implemented",
                    "detail": "按明确源帧裁剪，原始ID及全部对应观测保留；结果待人工复核。",
                },
            ]
            if raw
            else TARGET_STAGES,
            "return_rules": [
                "身份冲突或新增画面：先返回身份复核，再恢复原阶段。",
                "身份映射改变：受影响行为失效并重算。",
                "证据不足、预算停止和未处理范围保留未决。",
            ],
            "candidate_path": [
                "素材核验与私有上传",
                "动态身份提案",
                "独立复核与身份提交",
                "按定义识别行为",
                "裁剪精查",
                "四文件导出",
            ],
            "last_run": None,
        }
        if raw:
            result["return_rules"] = [
                "新增证据后返回行为识别，不返回身份阶段。",
                "原始跟踪ID只作可追溯线索，不作为已确认个体身份。",
                "证据不足或裁剪越界时保留未决，不生成虚假结果。",
            ]
            result["candidate_path"] = [
                "准备视频与原始轨迹",
                "按行为提示词识别",
                "按裁剪提示词精查",
                "工具裁剪及四文件导出",
            ]
        if row is None:
            return result
        record, snapshot = json.loads(row["record"]), json.loads(row["snapshot"])
        attempts = [
            dict(item)
            for item in db.execute(
                "SELECT state,record,reserved_usd FROM analysis_attempts WHERE run_id=? ORDER BY chunk_no",
                (row["id"],),
            )
        ]
        new_workflow = bool(snapshot["plan"].get("workflow"))
        if new_workflow:
            attempts += [
                dict(item)
                for item in db.execute(
                    "SELECT state,record,reserved_usd FROM harness_calls WHERE run_id=? ORDER BY ordinal",
                    (row["id"],),
                )
            ]
        details = [json.loads(item["record"]) for item in attempts]
        artifacts = db.execute(
            "SELECT COUNT(*) FROM conversation_artifacts WHERE run_id=?", (row["id"],)
        ).fetchone()[0]
        state = row["state"]
        terminal = state in TERMINAL
        evidence_ready = any(item.get("evidence_sha256") for item in details)
        uploaded_states = {
            "uploaded",
            "token_counted",
            "reserved",
            "generation_dispatched",
            "response_saved",
            "responded",
            "validated",
            "failed_http_response",
            "cancelled_before_dispatch",
        }
        uploaded = any(
            detail.get("upload_verified") or detail.get("file_uri") and item["state"] in uploaded_states
            for item, detail in zip(attempts, details, strict=True)
        )
        paid_dispatch = any(
            detail.get("dispatch_started") or item["state"] == "generation_dispatched"
            for item, detail in zip(attempts, details, strict=True)
        )
        budget_reserved = paid_dispatch or any(
            item["reserved_usd"] > 0 or item["state"] in {"reserved", "cancelled_before_dispatch"}
            for item in attempts
        )
        validated = any(detail.get("coverage") for detail in details)
        model_status = (
            "passed"
            if validated
            else "unknown"
            if state == "outcome_unknown" and paid_dispatch
            else "failed"
            if terminal and paid_dispatch
            else "running"
            if state == "analyzing"
            else "pending"
        )
        stages = [
            _stage(
                "input",
                "素材登记",
                snapshot["input_report"].get("valid", False),
                detail="依据创建任务时冻结的输入报告。",
            ),
            _stage(
                "media",
                "媒体核验与证据",
                evidence_ready,
                state in {"validating", "preparing"},
                terminal and not evidence_ready,
                "证据文件哈希仅在本地准备及核验完成后登记。",
            ),
            _stage(
                "upload",
                "私有文件上传",
                uploaded,
                state == "uploading",
                terminal and evidence_ready and not uploaded,
                "已派发上传与收到有效上传回执分别判断。",
            ),
            _stage(
                "budget",
                "预检与预算预留",
                budget_reserved,
                not terminal and state == "uploading" and uploaded,
                state == "budget_paused",
                "派发前须完成计数与原子预留；动态请求的静态基线不是实际用量。",
            ),
            {
                "id": "candidate",
                "title": "模型候选与校验",
                "status": model_status,
                "detail": "依据派发标记、响应及候选契约校验；没有执行身份修复。",
            },
            _stage(
                "export",
                "四文件导出",
                artifacts > 0,
                state == "exporting",
                bool(record.get("export_error_type")),
                "无候选时不生成片段；产物数量依据真实索引。",
            ),
        ]
        identity_count = 0
        refined = False
        if new_workflow:
            checkpoints = [
                dict(c)
                for c in db.execute(
                    "SELECT stage,state,record FROM harness_checkpoints WHERE run_id=? ORDER BY rowid",
                    (row["id"],),
                )
            ]
            identity_count = db.execute(
                "SELECT COUNT(*) FROM harness_identities WHERE run_id=?", (row["id"],)
            ).fetchone()[0]
            refined = any(
                c["stage"] == "event_refine" and c["state"] in {"validated", "skipped_no_candidates"}
                for c in checkpoints
            )
            titles = [
                ("input", "素材与证据"),
                (
                    "identity_repair",
                    "静态视频身份提案"
                    if snapshot.get("provider_profile", {}).get("media_processing") == "STATIC"
                    else "动态身份提案",
                ),
                ("identity_commit", "独立复核与提交"),
                ("behavior_detect", "行为识别"),
                ("event_refine", "裁剪精查"),
                ("export_files", "四文件导出"),
            ]
            stages = [
                _stage(
                    key,
                    title,
                    uploaded
                    if key == "input"
                    else any(
                        c["stage"] == key
                        and c["state"] in {"validated", "committed", "published", "skipped_no_candidates"}
                        for c in checkpoints
                    ),
                    running=not terminal
                    and any(c["stage"] == key and c["state"] == "started" for c in checkpoints),
                    detail="由阶段检查点、身份提交和导出收据读取；AI复核不等于人审。",
                )
                for key, title in titles
            ]
        run_raw = snapshot["plan"].get("identity_policy") == "preserve_visual_ids"
        if run_raw:
            node_types = {n["id"]: n["type"] for n in snapshot["graph_config"]["nodes"]}
            steps = [
                dict(s)
                for s in db.execute(
                    "SELECT node,status FROM graph_steps WHERE run_id=? ORDER BY rowid", (row["id"],)
                )
            ]
            refined = any(
                node_types.get(s["node"]) == "event_refine" and s["status"] == "completed" for s in steps
            )
            stages = []
            for key, title in [
                ("prepare_evidence", "准备视频与轨迹"),
                ("behavior_detect", "提示词识别"),
                ("event_refine", "裁剪边界精查"),
                ("export_files", "工具裁剪与导出"),
            ]:
                completed = any(
                    node_types.get(s["node"]) == key and s["status"] == "completed" for s in steps
                )
                started = any(node_types.get(s["node"]) == key and s["status"] == "started" for s in steps)
                stage = _stage(
                    key,
                    title,
                    completed,
                    not terminal and started,
                    terminal and started and not completed,
                    "依据本次LangGraph实际节点记录；原始ID不修正。",
                )
                if key == "event_refine" and state == "completed" and not refined:
                    stage.update(status="skipped", detail="没有可导出的行为候选，未执行裁剪精查。")
                stages.append(stage)
        result["last_run"] = {
            "identity_policy": snapshot["plan"].get("identity_policy", "repair"),
            "id": row["id"],
            "state": state,
            "phase_label": record.get("phase_label"),
            "execution_mode": record.get("execution_mode"),
            "provider_profile": snapshot.get("provider_profile") or record.get("executed_provider_profile"),
            "profile_recorded": bool(
                snapshot.get("provider_profile") or record.get("executed_provider_profile")
            ),
            "provider_calls": record.get("provider_calls", 0),
            "coverage_seconds": record.get("coverage_seconds", 0),
            "requested_seconds": record.get("requested_seconds", 0),
            "estimated_cost_usd": row["cost_usd"],
            "reserved_usd": row["reserved_usd"],
            "artifacts": artifacts,
            "stages": stages,
            "error_message": record.get("error_message"),
            "workflow_version": snapshot["plan"].get("workflow", {}).get("version"),
            "identity_repaired": identity_count > 0,
            "application_refine_loop_executed": refined,
        }
        return result
