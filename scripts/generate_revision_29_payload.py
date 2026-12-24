"""Build and validate immutable GraphConfig Revision 29 Payload based on Revision 28."""

import copy
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

SOURCE_28_PATH = ROOT / "artifacts" / "acceptance" / "current_graph_config_for_gemini.json"
TARGET_PAYLOAD_PATH = ROOT / "src" / "mouse_harness" / "resources" / "graph_config_revision_29_payload.json"
ARTIFACT_PAYLOAD_PATH = ROOT / "artifacts" / "prompts" / "graph_config_revision_29_payload.json"


def build_revision_29_payload(write_paths: bool = True):
    data = json.loads(SOURCE_28_PATH.read_text(encoding="utf-8"))
    content_28 = data["content"]

    content_29 = copy.deepcopy(content_28)
    content_29["name"] = "整片八类行为 · Gemini 3.8 Flash · 高密度全片采集与盲判修订"
    content_29["target_event_count"] = 50

    # Ensure gemini-3.8-flash prompting is updated with generic blind evaluation
    flash_profile = content_29["model_prompting"]["profiles"]["gemini-3.8-flash"]

    blind_standard = """【通用客观盲判规范】
严守纯视觉客观盲判，严禁预设任何特定行为的阳性或阴性先验；不向模型提示或泄露任何关于本视频可能存在或不存在某种行为的先验假设。各类行为是否存在、出现多少，完全由当前视频中的实际视觉动作证据独立决定。不得因全片采集目标（如>=50）而预设原视频一定具备该数量，严禁为迎合数量目标而捏造行为、放宽时长或拆分连续动作。"""

    exhaustive_standard = """【全片独立事件穷尽采集目标】
你的任务是采集授权视频范围内八类目标行为中所有符合冻结定义、人数和持续时长的独立事件。小鼠行为视频分析为密集独立事件采集任务，同类行为在不同时段、不同个体或团簇间会多次独立出现。逐类coverage判定为candidates仅仅是类别状态（表示该类别已发现合格候选），绝不能对同类行为只报1个样本或少量代表案例后就停止。八类覆盖状态不是八条事件额度。目标是整片有效独立合格片段至少50起步；但严禁为迎合数量拆分同一动作、复制片段、放宽时长门槛（坚守Attack>0.5s、Rearing/Grooming/Chasing>0.7s、SocialAggregation/GroupSynchronousMovement>=3s、Huddling/GroupDispersal>=5s）或捏造虚假行为。原片是否出现某种行为、最终出现多少合格片段，完全由当前视频中的实际视觉动作证据独立决定，不以目标>=50作为原片一定有50段的依据。"""

    # Update system prompt
    sys_text = flash_profile["system"]
    # Ensure no prior leakage phrases exist
    assert "用户称这个特定视频存在攻击" not in sys_text
    assert "特定视频存在攻击" not in sys_text

    # Replace old complete target section with updated exhaustive + blind standard without truncating subsequent text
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
    else:
        flash_profile["system"] = sys_text + "\n\n" + exhaustive_standard + "\n\n" + blind_standard

    # Update behavior_detect stage prompt
    detect_text = flash_profile["stages"]["behavior_detect"]
    assert "用户称这个特定视频存在攻击" not in detect_text
    assert "特定视频存在攻击" not in detect_text

    detect_enhancement = """\n\n【全片高密度独立事件穷尽采集指引】
1. 小鼠行为视频包含高密度独立事件。逐类coverage为candidates仅表示该类别发现至少一个合格候选，决不能以此作为该类检索停止的理由。
2. 同一类行为在不同时间段、不同个体或团簇间独立发生的所有事件必须分别作为独立候选登记；绝不按类别截断为每类1个或少量代表片段。
3. 采集目标为全片独立合格片段至少50起步；但坚守客观视觉盲判与冻结时长门槛（Attack>0.5s，Rearing/Grooming/Chasing>0.7s，SocialAggregation/GroupSynchronousMovement>=3s，Huddling/GroupDispersal>=5s），严禁为凑数而捏造虚假候选或拆分连续动作。
4. 单页候选容量上限为100。若当前页候选较多无法完全列出，按已有分页协议推进（设定精确已处理end_seconds并标has_more=true），逐页完成全片检索。"""

    flash_profile["stages"]["behavior_detect"] = detect_text + detect_enhancement

    payload = {
        "expected_revision": 28,
        "content": content_29,
    }

    # Verify against backend schema
    from mouse_harness.graph_api import Publish
    from mouse_harness.graph_definition import validate

    validated_publish = Publish.model_validate(payload)
    assert validated_publish.expected_revision == 28
    validated_content = validate(content_29)
    assert validated_content["target_event_count"] == 50

    # Ensure no forbidden phrases anywhere in payload
    payload_str = json.dumps(payload, ensure_ascii=False)
    for forbidden in [
        "用户称这个特定视频存在攻击",
        "特定视频存在攻击",
        "这个特定视频存在",
    ]:
        assert forbidden not in payload_str, f"Found forbidden leakage: {forbidden}"

    if write_paths:
        TARGET_PAYLOAD_PATH.parent.mkdir(parents=True, exist_ok=True)
        TARGET_PAYLOAD_PATH.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"Successfully generated strictly valid payload at: {TARGET_PAYLOAD_PATH}")

        try:
            ARTIFACT_PAYLOAD_PATH.parent.mkdir(parents=True, exist_ok=True)
            ARTIFACT_PAYLOAD_PATH.write_text(
                json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8"
            )
            print(f"Also updated artifact at: {ARTIFACT_PAYLOAD_PATH}")
        except Exception as exc:
            print(f"Notice: Artifact payload path write skipped/failed: {exc}")

    return payload


if __name__ == "__main__":
    build_revision_29_payload(write_paths=True)
