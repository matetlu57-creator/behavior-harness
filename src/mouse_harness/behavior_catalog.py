"""Editable ethogram starting points, never detector rules or validated findings."""

import json

from .config import SPEC
from .behavior_prompts import prompt_defaults

CATALOG_VERSION = "2026-10-31.1"

# Operational drafts for this workspace. Counts, distances and timing thresholds
# must be calibrated by the researcher; none are silently substituted with zero.
ENTRIES = [
    {
        "id": "Grooming",
        "name": "理毛",
        "category": "个体行为",
        "summary": "个体用前爪、口鼻或后肢对自身被毛和身体部位进行重复清理。",
        "distinction": "这里指自我理毛；对另一只小鼠的梳理应另设社会理毛类别。",
        "definition": "个体对自身出现重复、具有清理指向的舔舐、前爪擦拭或后肢搔抓动作，可涉及头面、躯干、腹侧或尾部。需由连续画面确认动作对象为自身及其重复性，不以单帧姿态推断。",
        "evidence": [
            "连续画面可见口鼻或肢体朝向自身身体，出现舔舐、擦拭或搔抓",
            "记录发起个体、清理部位及动作连续性；必要时补充局部清晰画面",
            "身体整体位置变化与局部重复动作分开观察",
        ],
        "exclusions": [
            "仅低速、静止或头部低垂不能确认理毛",
            "排除进食、饮水、嗅探和普通转头",
            "对其他个体的理毛不纳入本类；遮挡时保留未决",
        ],
        "onset": "首次出现可确认指向自身的清理动作；若起始被遮挡则记录不确定边界。",
        "offset": "最后一次可确认的清理动作结束并转入其他活动；短暂停顿是否合并由后续标定决定。",
        "participants": "单个发起个体；分别记录每只小鼠的事件。",
    },
    {
        "id": "Rearing",
        "name": "站立",
        "category": "个体行为",
        "summary": "以后肢支撑、前躯抬起的直立姿态，可包含扶壁站立。",
        "distinction": "站立强调垂直姿态；质心移动小、身体拉长或仰头本身不足以确认。",
        "definition": "个体主要以后肢支撑身体，前躯明显向上抬起，前肢离开地面或扶在笼壁等支撑物上。分别保留扶壁与非扶壁的观察描述；俯视画面不足以判断高度时不强行确认。",
        "evidence": [
            "连续画面可见前躯抬高及后肢支撑，或明确的扶壁前肢接触",
            "检查身体轮廓、前后躯相对位置和支撑变化",
            "需要时补充能判断高度的视角或局部证据",
        ],
        "exclusions": [
            "排除四足站立、普通行走和仅抬头嗅探",
            "排除跳跃、攀爬或踩在其他个体身上造成的高度变化",
            "单个俯视检测框变窄、伸长或关键点缺失不构成证据",
        ],
        "onset": "首次出现明确的后肢支撑和前躯抬高。",
        "offset": "前肢重新落地、前躯回落，或明确转入攀爬、跳跃等其他动作。",
        "participants": "单个站立个体；扶壁情况作为描述保留。",
    },
    {
        "id": "Chasing",
        "name": "追逐",
        "category": "双体互动",
        "summary": "一只个体以视觉上快速的运动持续定向追随另一只正在移动或避让的个体。",
        "distinction": "快速运动与追逐者 → 被追逐者的定向追随关系必须同时成立；速度快不是充分条件，追逐本身不等同于攻击。",
        "definition": "视觉上快速运动与连续定向追随同为必要条件：后方个体快速追随另一只正在移动或避让的个体，其路径随目标位置或转向调整。速度快不是充分条件，必须有指向特定个体的追随关系。以源视频真实时间进程和连续画面确认快速动作，轨迹只作辅助；不自行设定未标定的数字速度阈值。保留发起方和受体的角色，不推断逃跑或攻击动机。",
        "evidence": [
            "连续画面可见后方个体快速运动，并与前方个体形成持续定向追随关系",
            "追逐者的移动随受体的位置或转向而调整",
            "结合视频观察受体移动或避让，并检查双方身份是否连续",
        ],
        "exclusions": [
            "速度快不是充分条件；距离近或瞬间同向运动也不足以确认追逐",
            "排除慢速跟随、普通靠近、独立并行、偶然交叉和没有特定追随对象的快速跑动",
            "未见攻击性接触不能直接标攻击；身份交换或长遮挡保留未决",
        ],
        "onset": "首次同时满足视觉上快速运动和连续定向追随的位置；此前静止、慢走或普通靠近不计入事件。",
        "offset": "任一必要条件终止的首个时点：快速动作变为慢走或静止、定向追随解除、追逐者脱离或转入其他互动；角色互换需分段记录，遮挡无法判断时保留边界不确定。",
        "participants": "有方向的双体关系：追逐者 → 被追逐者。多对关系分别记录。",
    },
    {
        "id": "Huddling",
        "name": "扎堆",
        "category": "群体状态",
        "summary": "多个个体身体接触或明显贴靠，形成低运动的紧密团簇。",
        "distinction": "强调接触、紧密和低运动的维持状态；与形成团簇的社会聚集过程分别记录。",
        "definition": "多个个体以可见身体接触或明显贴靠形成紧密团簇，并在连续画面中保持较低的整体运动。记录实际成员及进入、离开变化。最少成员数、低运动阈值和持续时间需按实验条件标定。",
        "evidence": [
            "可见多只个体的身体接触或贴靠，而非仅检测框重叠",
            "团簇在连续画面内维持，成员整体运动较低",
            "记录可确认的成员、接触关系及成员变化，遮挡成员标记未决",
        ],
        "exclusions": [
            "仅空间距离近、轨迹点聚在一起或框重叠不能确认扎堆",
            "排除短暂路过、拥挤碰撞、攻击缠斗和共同快速移动",
            "靠近相同资源不能单凭位置解释为社会偏好或亲和关系",
        ],
        "onset": "接触或贴靠的紧密团簇首次形成并开始满足低运动维持证据。",
        "offset": "紧密接触团簇解体，或转入持续移动；成员改变时保留成员分段信息。",
        "participants": "记录团簇全部可确认成员；最少成员数待实验方案确定。",
    },
    {
        "id": "SocialAggregation",
        "name": "社会聚集",
        "category": "群体过程",
        "summary": "多个个体由相对分散逐步靠拢，并形成空间聚集。",
        "distinction": "强调分散 → 靠拢的动态过程，允许无直接身体接触；标签不推断社会动机。",
        "definition": "多个个体从相对分散的位置朝共同邻域靠拢，连续画面与轨迹共同支持群体空间紧凑程度增加并形成聚集。记录参与成员及接近顺序，区分共同资源、空间限制等可能背景，不仅凭单帧相邻判断。",
        "evidence": [
            "有聚集前、聚集过程及形成后的连续时间证据",
            "成员间距离或群体空间范围相对起始状态收缩，且轨迹与视频一致",
            "记录实际加入成员、接近过程及附近食物、水口、巢区等背景",
        ],
        "exclusions": [
            "一开始已在一起且无靠拢过程不能标为新发生的聚集",
            "排除偶然交叉、短暂接近和检测漏失造成的伪收缩",
            "共同资源吸引不能单独证明社会吸引；不把聚集直接等同于扎堆",
        ],
        "onset": "首次出现可连续确认的多个成员由分散向共同邻域靠拢。",
        "offset": "聚集形成且接近过程结束，或接近中止并转为分散；后续扎堆可另记状态。",
        "participants": "记录参与靠拢的全部可确认成员；成员数和空间阈值待标定。",
    },
    {
        "id": "GroupDispersal",
        "name": "群体分散",
        "category": "群体过程",
        "summary": "原本聚集的成员向外离开，群体空间范围随之扩大。",
        "distinction": "需有原先聚集的参照状态；普通独立运动或一只小鼠路过不代表群体分散。",
        "definition": "一个已有可确认成员的聚集群体，在连续时间内由多个成员离开原聚集邻域而逐步松散，成员间距离或空间范围相对起始状态扩大。保留原群体、离开成员、留存成员及事件先后，不把成员消失当作离开。",
        "evidence": [
            "事件前确有聚集群体，且成员可与后续轨迹对应",
            "多个成员的可见离开与群体空间扩张在时间上对应",
            "检查离开方向、留存成员、遮挡及画面边界",
        ],
        "exclusions": [
            "原本就分散的个体运动不属于新的群体分散",
            "排除身份切换、漏检、遮挡和镜头变化造成的距离跳变",
            "单个成员离开是否构成群体事件需由方案确认；不直接推断恐惧或回避动机",
        ],
        "onset": "原聚集群体中首次出现有连续证据支持的成员向外离开，并进入群体松散过程。",
        "offset": "可确认的离开过程结束并形成新的空间状态，或原群体重新聚集。",
        "participants": "关联原群体及其可确认的离开、留存成员；数量条件待实验方案确定。",
    },
    {
        "id": "GroupSynchronousMovement",
        "name": "群体同步运动",
        "category": "群体过程",
        "summary": "多个成员在连续时间内呈现相近的运动方向及协调的启停或速度变化。",
        "distinction": "使用实际运动方向判断同步，身体朝向另行保留；同步不等于追逐。",
        "definition": "多个可确认成员在同一时间段内共同移动，实际位移方向较一致，并在速度变化、启停或转向上出现持续的时间协调。联合轨迹与画面评估，身体朝向与运动方向分开记录；同步程度、窗口和人数条件待标定。",
        "evidence": [
            "成员轨迹覆盖同一时间段，时间基准与身份连续",
            "连续运动方向与启停、速度变化或转向的时间关系有一致证据",
            "检查成员相对位置，区分共同移动与有方向的追逃互动",
        ],
        "exclusions": [
            "单帧同向、身体朝向相似或全部静止不能确认同步运动",
            "排除偶然同时移动、追逐、摄像机位移和时间对齐错误",
            "不要把轨迹平滑、插值或缺失补全造成的一致性当成可见行为证据",
        ],
        "onset": "多个成员首次进入有连续证据支持的共同移动和时间协调状态。",
        "offset": "共同运动终止，或方向、启停及速度变化的协调关系持续解除。",
        "participants": "记录同步运动的全部可确认成员；保留运动方向与身体朝向的区别。",
    },
]


def behavior_presets():
    attack = json.loads((SPEC / "configs/behavior.template.json").read_text(encoding="utf-8"))
    attack["participant_count"] = {"min": 2, "max": 2}
    attack["clip_duration_s"] = None
    attack["behavior_prompts"] = prompt_defaults("Attack")
    result = [
        {
            "id": "Attack",
            "category": "双体互动",
            "summary": attack["definition"],
            "distinction": "攻击需有可见动作和交互证据；不能仅凭速度或追逐推断。",
            "participant_rule": "攻击者 → 被攻击者；保留有方向的角色。",
            "content": attack,
        }
    ]
    for entry in ENTRIES:
        roles = (
            [{"role_key": "actor", "role_name": "Chaser"}, {"role_key": "recipient", "role_name": "Chased"}]
            if entry["id"] == "Chasing"
            else [{"role_key": "participant", "role_name": "Participant"}]
        )
        result.append(
            {
                "id": entry["id"],
                "category": entry["category"],
                "summary": entry["summary"],
                "distinction": entry["distinction"],
                "participant_rule": entry["participants"],
                "content": {
                    "schema_version": "2.0",
                    "behavior_id": entry["id"],
                    "display_name": entry["name"],
                    "definition_status": "draft_requires_user_review",
                    "definition": entry["definition"],
                    "behavior_prompts": prompt_defaults(entry["id"]),
                    "required_evidence": list(entry["evidence"]),
                    "exclusions": list(entry["exclusions"]),
                    "onset_rule": entry["onset"],
                    "offset_rule": entry["offset"],
                    "min_duration_s": None,
                    "merge_gap_s": None,
                    "context_before_s": 2,
                    "context_after_s": 2,
                    "clip_duration_s": None,
                    "participant_count": (
                        {"min": 2, "max": 2}
                        if entry["id"] == "Chasing"
                        else {"min": 1, "max": 1}
                        if entry["category"] == "个体行为"
                        else {"min": None, "max": None}
                    ),
                    "roles": roles,
                    "participant_rule": entry["participants"],
                    "scope": "all_relevant_participants",
                    "role_key_binding": "map_to_existing_behavior_registry_before_legacy_export",
                    "uncertain_policy": "request_evidence_or_unresolved",
                    "catalog_version": CATALOG_VERSION,
                    "notes": "操作性定义草案，未做识别效果或生物学效度验证。单体与双体的默认数量可修改；群体数量、距离、持续时间和合并间隔待实验标定，null 表示未设定。角色命名需与接收程序映射后才能兼容导出。",
                },
            }
        )
    return result
