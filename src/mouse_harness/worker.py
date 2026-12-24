"""Single offline worker. It exercises persistence, never claims model inference."""

import time

from .store import audit, connect, initialize, job_dict, now

STEPS = [
    ("prepare_evidence", "已读取冻结的导入报告；没有提取或上传视频。", 0),
    ("identity_guard", "模拟身份门禁：仅演练分支，不产生已确认身份。", 0),
    ("identity_repair", "MOCK 身份请求；未连接供应商，未修复真实轨迹。", 0.001),
    ("identity_validate", "模拟契约分支检查；身份结果仍不适用于真实分析。", 0),
    ("behavior_detect", "MOCK 行为请求；返回未决，不生成科研事件或阴性结论。", 0.001),
    ("scope_pending", "离线演练完成。真实分析待 API 与素材；覆盖时长仍为 0。", 0),
]


def tick():
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("INSERT OR REPLACE INTO runtime VALUES('worker_heartbeat',?)", (now(),))
        row = db.execute(
            "SELECT * FROM jobs WHERE state IN ('queued','running') ORDER BY created_at LIMIT 1"
        ).fetchone()
        if row is None:
            return False
        job = job_dict(row)
        node, message, cost = STEPS[job["step"]]
        snapshot = job["snapshot"]
        if node == "behavior_detect" and snapshot.get("prompt_composition"):
            target = snapshot["prompt_composition"]["behavior_id"]
            message = f"已读取冻结的 {target} 专用提示词配置；MOCK 未发送模型请求，结果仍未决。"
        calls = sum(1 for _, _, c in STEPS[: job["step"]] if c)
        limit = snapshot["workflow"]["content"]["limits"]["max_model_calls_per_scope"]
        transition_limit = snapshot["workflow"]["content"]["limits"]["max_graph_transitions_per_scope"]
        if job["step"] >= transition_limit or (
            cost and (job["simulated_usd"] + cost > snapshot["budget_usd"] + 1e-10 or calls >= limit)
        ):
            db.execute("UPDATE jobs SET state='budget_paused',updated_at=? WHERE id=?", (now(), job["id"]))
            db.execute(
                "INSERT INTO job_logs(job_id,node,message,created_at) VALUES(?,?,?,?)",
                (job["id"], node, "模拟预算、调用或转移上限不足；保留未决，停止后续演练。", now()),
            )
            audit(db, "mock_budget_paused", job["id"], {"step": job["step"]})
            return True
        step = job["step"] + 1
        state = "completed_mock" if step == len(STEPS) else "running"
        db.execute(
            "UPDATE jobs SET step=?,state=?,simulated_usd=simulated_usd+?,updated_at=? WHERE id=?",
            (step, state, cost, now(), job["id"]),
        )
        db.execute(
            "INSERT INTO job_logs(job_id,node,message,created_at) VALUES(?,?,?,?)",
            (job["id"], node, message, now()),
        )
        audit(db, "mock_step", job["id"], {"node": node, "state": state})
        return True


def main():
    initialize()
    while True:
        tick()
        time.sleep(1)


if __name__ == "__main__":
    main()
