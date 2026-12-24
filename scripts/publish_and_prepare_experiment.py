"""Minimal merge of GraphConfig Revision 29 into new revision, and Video22 autonomous experiment preview preparation.

Mechanical execution entry points for host.
Does NOT automatically confirm or dispatch cloud calls.
"""

import copy
import json
from mouse_harness.graph_definition import validate
from mouse_harness.graph_store import config_view, save_config
from mouse_harness.store import connect

VIDEO22_INPUT_ID = "b7ebf2a672be404a977c410687f1d16b"


def build_merged_config(base_content: dict) -> dict:
    content = copy.deepcopy(base_content)
    content["name"] = "整片八类行为 · Gemini 3.8 Flash · 两阶段计数列表与高密度全片采集"
    content["target_event_count"] = 50
    content["category_count_policy"] = "count_before_list_v1"

    flash_profile = content["model_prompting"]["profiles"]["gemini-3.8-flash"]

    blind_standard = """【通用客观盲判规范】
严守纯视觉客观盲判，严禁预设任何特定行为的阳性或阴性先验；不向模型提示或泄露任何关于本视频可能存在或不存在某种行为的先验假设。各类行为是否存在、出现多少，完全由当前视频中的实际视觉动作证据独立决定。不得因全片采集目标（如>=50）而预设原视频一定具备该数量，严禁为迎合数量目标而捏造行为、放宽时长或拆分连续动作。"""

    exhaustive_standard = """【全片独立事件穷尽采集目标】
你的任务是采集授权视频范围内八类目标行为中所有符合冻结定义、人数和持续时长的独立事件。小鼠行为视频分析为密集独立事件采集任务，同类行为在不同时段、不同个体或团簇间会多次独立出现。逐类coverage判定为candidates仅仅是类别状态（表示该类别已发现合格候选），绝不能对同类行为只报1个样本或少量代表案例后就停止。八类覆盖状态不是八条事件额度。目标是整片有效独立合格片段至少50起步；但严禁为迎合数量拆分同一动作、复制片段、放宽时长门槛（坚守Attack>0.5s、Rearing/Grooming/Chasing>0.7s、SocialAggregation/GroupSynchronousMovement>=3s、Huddling/GroupDispersal>=5s）或捏造虚假行为。原片是否出现某种行为、最终出现多少合格片段，完全由当前视频中的实际视觉动作证据独立决定，不以目标>=50作为原片一定有50段的依据。"""

    sys_text = flash_profile["system"]
    assert "用户称这个特定视频存在攻击" not in sys_text
    assert "特定视频存在攻击" not in sys_text

    old_marker = "【完整采集目标：全部独立事件，不选代表片段】"
    next_marker = "【多轮浏览与高召回采集目标】"
    if old_marker in sys_text:
        idx_old = sys_text.find(old_marker)
        if next_marker in sys_text:
            idx_next = sys_text.find(next_marker)
            flash_profile["system"] = (
                sys_text[:idx_old]
                + exhaustive_standard
                + "\n\n"
                + blind_standard
                + "\n"
                + sys_text[idx_next:]
            )
        else:
            flash_profile["system"] = sys_text[:idx_old] + exhaustive_standard + "\n\n" + blind_standard
    elif "【全片独立事件穷尽采集目标】" not in sys_text:
        flash_profile["system"] = sys_text + "\n\n" + exhaustive_standard + "\n\n" + blind_standard

    detect_text = flash_profile["stages"]["behavior_detect"]
    assert "用户称这个特定视频存在攻击" not in detect_text
    assert "特定视频存在攻击" not in detect_text

    count_list_contract = """【两阶段先计数再列表与全片高密度穷尽采集指引】
1. 两阶段“先计数再列表”：模型输出契约包含total_detected_count_per_category（八类目标行为均有独立字段/键：Attack, Chasing, Grooming, GroupDispersal, GroupSynchronousMovement, Huddling, Rearing, SocialAggregation）以及具体事件数组candidates。
2. 明确完成边界机械核对：在全片检索明确完成边界（has_more=false），程序将机械核对每类计数total_detected_count_per_category与全片全部独立列表累计数量是否完全一致。发现输出被截断或计数不符时，程序将保留已知结果并交回Gemini补齐或分页，绝不静默成功或盲重试未知请求。
3. 不允许本页count伪装全片total，不把未经完整浏览的数量当事实。分页仍须可累积，不能默认每类只保留1个代表片段，不能用一页未完结果冒充总数。
4. 采集目标为全片独立合格片段至少50起步；但坚守客观视觉盲判与冻结时长门槛（Attack>0.5s，Rearing/Grooming/Chasing>0.7s，SocialAggregation/GroupSynchronousMovement>=3s，Huddling/GroupDispersal>=5s；同源同行为共享任一ID不重叠），严禁为凑数而捏造虚假候选或拆分连续动作。
5. 至少3遍完整覆盖授权时间轴，零候选类别再额外复查一遍；每遍实际覆盖范围和新线索在analysis_progress.notes如实记录，可审计，不以最初摘要或轨迹JSON查询冒充视频浏览。
6. 单页候选容量上限为100。若当前页候选较多无法完全列出，按已有分页协议推进（设定精确已处理end_seconds并标has_more=true），逐页完成全片检索。"""

    old_detect_marker = "【全片高密度独立事件穷尽采集指引】"
    if old_detect_marker in detect_text:
        idx_det = detect_text.find(old_detect_marker)
        flash_profile["stages"]["behavior_detect"] = detect_text[:idx_det] + count_list_contract
    elif "【两阶段先计数再列表与全片高密度穷尽采集指引】" not in detect_text:
        flash_profile["stages"]["behavior_detect"] = detect_text + "\n\n" + count_list_contract

    return validate(content)


def publish_revision(expected_revision: int = 29, client=None) -> dict:
    if client is not None:
        resp = client.get("/api/v1/graph/config")
        assert resp.status_code == 200, f"Failed to get current config: {resp.text}"
        current = resp.json()
    else:
        with connect() as db:
            current = config_view(db)

    assert current["revision"] == expected_revision, (
        f"Expected revision {expected_revision}, but current is {current['revision']}"
    )

    new_content = build_merged_config(current["content"])

    if client is not None:
        put_resp = client.put(
            "/api/v1/graph/config",
            json={"expected_revision": expected_revision, "content": new_content},
        )
        assert put_resp.status_code == 200, f"Failed to publish config: {put_resp.text}"
        return put_resp.json()
    else:
        return save_config(expected_revision, new_content)


def find_video22_conversation_and_upload(input_id: str = VIDEO22_INPUT_ID):
    with connect() as db:
        conv_row = db.execute(
            "SELECT id FROM conversations WHERE input_id=? ORDER BY updated_at DESC LIMIT 1",
            (input_id,),
        ).fetchone()
        conversation_id = conv_row["id"] if conv_row else None

        upload_row = db.execute(
            "SELECT a.id, a.run_id FROM harness_calls a "
            "JOIN analysis_runs r ON r.id = a.run_id "
            "JOIN conversation_plans p ON p.id = r.plan_id "
            "WHERE a.stage='evidence_upload' AND p.input_id=? "
            "AND json_extract(a.record, '$.upload_verified')=1 "
            "ORDER BY a.created_at DESC LIMIT 1",
            (input_id,),
        ).fetchone()
        upload_call_id = upload_row["id"] if upload_row else None

    return conversation_id, upload_call_id


def prepare_video22_preview(
    conversation_id: str = None,
    expected_config_revision: int = 30,
    client=None,
) -> dict:
    db_conv_id, upload_call_id = find_video22_conversation_and_upload(VIDEO22_INPUT_ID)
    target_conv_id = conversation_id or db_conv_id
    if not target_conv_id:
        raise RuntimeError(f"No conversation found for input {VIDEO22_INPUT_ID}")

    preview_payload = {
        "input_id": VIDEO22_INPUT_ID,
        "expected_config_revision": expected_config_revision,
        "budget_usd": None,
        "independent_retest": True,
        "enable_gemini_supervisor": True,
        "reuse_upload_call_id": upload_call_id,
        "thinking_level": "MEDIUM",
        "enable_protocol_repair": True,
    }

    if client is not None:
        resp = client.post(
            f"/api/v1/conversations/{target_conv_id}/autonomous-agent/preview",
            json=preview_payload,
        )
        assert resp.status_code == 200, f"Preview failed: {resp.text}"
        result = resp.json()
    else:
        from fastapi.testclient import TestClient
        from mouse_harness.api import app

        local_client = TestClient(app)
        resp = local_client.post(
            f"/api/v1/conversations/{target_conv_id}/autonomous-agent/preview",
            json=preview_payload,
        )
        assert resp.status_code == 200, f"Preview failed: {resp.text}"
        result = resp.json()

    result["conversation_id"] = target_conv_id
    return result


def build_confirm_payload(
    plan_id: str,
    preview_sha256: str,
    request_id: str = "video22-exhaustive-rev30",
) -> dict:
    """Constructs the explicit confirmation payload for host mechanical execution.
    Does NOT call confirm automatically."""
    return {
        "plan_id": plan_id,
        "preview_sha256": preview_sha256,
        "authorize_cloud": True,
        "request_id": request_id,
        "accept_duplicate_charge_risk": True,
    }


if __name__ == "__main__":
    print("Publishing config revision...")
    pub = publish_revision(expected_revision=29)
    print(f"Published revision {pub['revision']} with sha256 {pub['sha256']}")
    print("Preparing experiment preview...")
    prev = prepare_video22_preview(expected_config_revision=pub["revision"])
    print(f"Preview prepared: plan_id={prev['plan_id']}, preview_sha256={prev['preview_sha256']}")
    conf = build_confirm_payload(prev["plan_id"], prev["preview_sha256"])
    print("Ready for mechanical confirmation by host:")
    print(json.dumps(conf, indent=2, ensure_ascii=False))
