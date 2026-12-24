"""Pure-video AGENTIC prompts and behavior guides for Gemini Helium."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from .video_only_state import RULES

PROMPT_VERSION = "pure-video-agentic-v2.1"
DEFAULT_MEDIA_PROCESSING = "AGENTIC"

_ARENA_IMAGING_HYGIENE = (
    "【俯拍成像共性与计数防误报】\n"
    "- 画面可能为彩色俯拍（灰/白底配白色光滑高围墙）或红外灰度夜视俯拍（底板中央可能有反光亮斑），"
    "鼠群可包含纯白、纯黑及黑白混养。\n"
    "- 白墙镜面重影警示：贴墙小鼠（尤以白鼠明显）会在光滑内壁形成模糊倒影，"
    "严禁将“单鼠+墙面倒影”误算为双鼠接触/互殴，或将镜像多算成第 3 只鼠。\n"
    "- 局部子群原则：需 ≥3 只的群体行为只需箱内任意局部 ≥3 只子群满足条件即可，"
    "不要求全箱所有小鼠一致参与；墙角静止旁观鼠或远处其他鼠不构成否定理由。"
)

PURE_VIDEO_BEHAVIOR_GUIDE: dict[str, dict[str, Any]] = {
    "Attack": {
        "crop_mode": "core_only",
        "definition": (
            "两只鼠之间可见指向对方的攻击性动作与对方可见躲闪、抵抗或挣脱响应，俯拍高频包含三类形态："
            "① 短促爆发型翻滚缠斗（突发加速扑撞后瞬间锁死成紧密翻滚团块、剧烈甩尾，常以一方弹开急逃收尾）；"
            "② 贴墙/墙角压制骑跨与啃咬（顶死在墙角或侧壁做背部骑跨叠压或死咬颈侧/腰腹/臀部，"
            "整体质心位移可很小，核心是持续叠压/咬锁/抓扭对抗而非全箱大位移）；"
            "③ 墙角鼠堆边缘爆发驱逐（局部双鼠突然咬合扭打滚脱出堆，或猛力将对方弹射驱离）。"
            "不要求先有长距离高速追逐或看清咬噬，也不得在遮挡下臆测咬噬。"
        ),
        "detect": (
            "单独做攻击接触转换专项复查：重点排查墙角/侧壁原地叠压骑跨、鼠堆边缘突发翻扭与弹射驱逐、"
            "开阔区短促翻滚肉球以及追逐终止附近的近身对抗转换。不要因为双鼠停在墙角、质心位移小"
            "就漏检持续压制/啃咬型攻击；也不预设本片必有或必无攻击。"
        ),
        "refine": (
            "仅裁剪连续攻击核心，不把接近、追逐或接触后静止计入攻击核心时长；"
            "若随后转为持续纵向尾随则切出按 Chasing 计。不达核心时长下限的明确动作仅作线索排除，"
            "绝不补前后画面凑足。同一对鼠在不同时段重复发生的独立合格攻击须分别保留。"
        ),
        "onset_rule": "攻击鼠骤然加速扑击/顶撞、双鼠突然锁死叠压/咬合，或鼠堆边缘骤然爆发剧烈翻扭的瞬间。",
        "offset_rule": "双鼠彻底解开咬锁与叠压——被击者爆发弹开急逃、双方退离恢复松弛姿态，或转为纵向追随的首个时点。",
        "required_evidence": [
            "定向攻击性动作（扑撞/翻滚缠斗/持续压制骑跨或驱逐）及对方可见躲闪/挣扎/弹开响应。",
            "连续攻击核心严格达标。",
        ],
        "exclusions": [
            "普通互嗅（躯干平展、边界分明、仅鼻尖轻探）、擦身、偶然碰撞、安静并排贴靠及互理毛。",
            "单鼠加墙面镜像倒影、平滑减速接近或仅纵向单列追跑而无咬锁叠压。",
        ],
    },
    "Rearing": {
        "crop_mode": "core_only",
        "definition": (
            "一只鼠真实由后肢支撑并抬高前躯：贴墙支撑直立（最常见）表现为鼠体中轴线垂直侧壁、"
            "后肢锚定墙根、尾巴在底板向后撑地，俯视躯干明显纵向缩短且头部与前躯向上越过"
            "“底板-白墙交界线”伸入白墙区（前爪/吻部常与墙面倒影贴近）；"
            "开阔区无支撑直立表现为后肢原地支撑、躯干投影骤缩且头颈昂起向外探索。"
        ),
        "detect": (
            "持续跟踪同一只鼠的连续姿态，核对前躯是否真实抬升越过墙底交界线或原地昂首缩身；"
            "专门反查大体型鼠贴墙、沿墙平行四足行走、低头嗅墙与转身造成的轮廓缩短错觉。"
        ),
        "refine": (
            "仅保留实际站立核心，不带前后移动或靠墙静止；"
            "仅见单帧缩短轮廓、起落被遮挡或无法确认前躯抬升支撑时不得强行保留。"
        ),
        "onset_rule": "靠墙停步转向墙面、前躯抬升越过底板边线攀上白墙（或开阔区原地立起缩身）的首个时点。",
        "offset_rule": "前躯从墙面落回底板、身体重新拉平四足着地或转身离开墙面的首个时点。",
        "required_evidence": [
            "同一个体的前躯真实抬升及后肢支撑变化（贴墙态见前躯跨入墙面区）。",
            "连续站立核心与可核验起止。",
        ],
        "exclusions": [
            "沿墙平行行走、贴边嗅探（身体留于底板且拉长平移、头未越墙底交界线）。",
            "大体型、仰头、转身单帧缩短或低头蜷缩的理毛。",
        ],
    },
    "Grooming": {
        "crop_mode": "core_only",
        "definition": (
            "一只鼠原地停定并由行走态细长梭形明显团缩为紧凑圆球、水滴或 C 形豆状"
            "（俯视长度常缩至行走态约 40%–55%），吻部内藏不向前伸出尖吻，头部深埋胸腹洗脸"
            "或侧弯埋入自身肋腹/后躯舔毛搔抓，并伴随持续、细微且有节律的头部点头、肩背耸动或外轮廓微变。"
            "坐姿直起不等于后肢站立，仍须看清自我清理微动。"
        ),
        "detect": (
            "确认哪一只可见鼠在原地团缩并出现朝向自身的持续节律清理微动；"
            "重点与完全凝滞的静止（头肩无周期微动、身偏平展或尖吻外露警戒）区分。"
        ),
        "refine": (
            "全程须持续具备自我清理节律证据；小幅重心或姿态调整不机械切断，"
            "但不得跨越明确平移行走、真实站立或长时间完全凝滞来拼接两个短片段。"
        ),
        "onset_rule": "停步坐定、躯干团缩收圆且头部内埋/侧弯开始出现节律性清理微动的瞬间。",
        "offset_rule": "节律微动终止，抬头伸吻舒展躯干重新行走，或转为完全凝滞静止的首个时点。",
        "required_evidence": [
            "质心基本固定且躯干明显团缩、吻部朝向自身胸腹/侧躯。",
            "连续可辨认的节律清理微动。",
        ],
        "exclusions": [
            "完全凝滞静止（无周期头肩微动、偏平展卧伏或尖吻外露警戒）。",
            "连续平移行走、奔跑、面向白墙向上攀升的直立及他体社交嗅探。",
        ],
    },
    "Chasing": {
        "crop_mode": "core_only",
        "definition": (
            "两只鼠形成严格单列首尾串联（head-to-tail tandem）：双鼠均呈拉长行进态，"
            "后鼠吻部持续贴近前鼠臀部或尾根（典型间距 0–0.5 体长，偶至约 1 体长），"
            "同步持续跨距前移并在前鼠转向/过墙角时复刻同一路径。"
            "真实追逐不要求极端运动模糊或狂奔，连贯、紧咬尾根的中高速小跑或快步持续尾随亦成立；"
            "核心判据是双鼠连续跨距移动 + 路径复刻 + 持续吻对尾根。"
        ),
        "detect": (
            "沿侧壁直线、90° 墙角及开阔区斜穿路线检查单列尾随；"
            "不要仅因没有夸张运动模糊就漏检稳健的中高速持续尾随。关系被遮挡时不得臆测连续。"
        ),
        "refine": (
            "仅保留双方连续快速推进且保持定向尾随的核心，不含慢速接近、停顿或无关缓冲；"
            "追上发生扑咬/骑跨/扭打时切出按 Attack 计，角色反转处必须拆分为独立事件。"
        ),
        "onset_rule": "前鼠持续撤离/快移且后鼠同步提速将吻部锁至其臀尾后方形成单列跟随的瞬间。",
        "offset_rule": "前鼠抵墙停下或被扑咬转入 Attack，或后鼠减速转向、间距拉开脱离路径复刻的瞬间。",
        "required_evidence": [
            "双方均处于连贯中高速快移/奔跑并跨过明显距离（无需极端模糊）。",
            "持续单列吻对尾根跟随并复刻前鼠转向路径。",
        ],
        "exclusions": [
            "目标鼠静止的单向接近、几乎原地的吻臀嗅探（位移极小无转弯跟随）。",
            "错身/交叉/各自散开的自由移动，以及并排同行或无明确目标的乱跑。",
        ],
    },
    "Huddling": {
        "crop_mode": "core_only",
        "definition": (
            "局部至少三只明确参与鼠以真实身体接触或轻微叠压组成致密连通团块，整体质心基本锚定且低运动，"
            "成员间几乎无可见底板缝隙（多见于墙角/侧壁，也可直接出现在开阔底板中央）。"
            "允许团内个别小鼠原地轻微蠕动、换姿或钻挤，也允许边缘偶有 1 只鼠短暂进出，"
            "只要核心 ≥3 只持续保持原地紧密躯干接触。"
        ),
        "detect": (
            "用头吻、躯干与尾巴数清真实鼠数 ≥3 只（警惕白墙倒影凑数）；"
            "既检查墙角也检查开阔区中心，不要因团内温和换姿蠕动就误判否定。"
        ),
        "refine": (
            "仅保留团簇已紧贴锚定且核心 ≥3 只维持低运动的连续核心，不把形成聚集过程或散开过程放入片段；"
            "若局部爆发剧烈翻滚扭打、甩尾或弹射驱逐，冲突段切出按 Attack 计。"
        ),
        "onset_rule": "核心 ≥3 只已完成合拢、躯干紧密贴合并停止场地迁移的首个时点。",
        "offset_rule": "团块松解散开导致核心紧密躯干接触不足 3 只，或整体起身离开原位的首个时点。",
        "required_evidence": [
            "至少三只真实躯干紧贴且几乎无底板缝隙的致密团块。",
            "整个裁剪片段质心锚定且持续低运动。",
        ],
        "exclusions": [
            "仅 2 只紧贴久卧，或 ≥3 只同处一区但留有清晰底板空隙松散游移。",
            "各自隔开静止、聚集形成或离开过程、外围旁观者及剧烈攻击扭打。",
        ],
    },
    "SocialAggregation": {
        "crop_mode": "pre_transition_post",
        "definition": (
            "局部至少三只实际参与鼠从明显分离的前态（典型间距约 1–3 倍体长）"
            "由 2 个及以上不同方位向同一汇聚焦点持续向心收拢，间距显著压缩，"
            "最终确实合拢成躯干紧贴或极近邻的共同团簇并减速停稳。"
            "地点既包括墙角和侧壁中段，也包括开阔底板中央；其余旁观鼠可不参与。"
        ),
        "detect": (
            "按分离前态→多方位向心靠拢→合拢停稳后态逐项确认；除墙角外务必排查开阔区中央多向汇合成紧团的片段。"
        ),
        "refine": (
            "core [start, end) 仅计向心汇聚转变本身且须独立达标；"
            "crop [left, right) 须保留可见分散前态、完整汇聚转变与成团停稳后态，前后态不计入核心时长。"
            "若停稳后继续原地紧密静卧达标，应将后续静态维持段另记 Huddling，勿全并入本类。"
        ),
        "onset_rule": "≥3 只分离个体开始各自转向/启动朝同一共同焦点（或已有双鼠焦点）靠拢的瞬间。",
        "offset_rule": "≥3 只确已合拢成紧团并明显减速停稳的首个时点。",
        "required_evidence": [
            "可见分离前态与多方位向心压缩过程。",
            "所列参与者实际合拢成同一团簇并停稳的后态。",
        ],
        "exclusions": [
            "仅 2 只靠拢，或 3 只短暂交叉嗅探（不足时长）即刻散开未停稳成团。",
            "原本已聚团、同向平行迁移（属同步运动）、不同目的地或中途终止。",
        ],
    },
    "GroupSynchronousMovement": {
        "crop_mode": "core_only",
        "definition": (
            "局部至少三只明确参与鼠在同一连续时段朝大致共享的主导方向平动迁移（允许轻度航向容差与前后错位），"
            "高频呈现两类形态：① 沿箱壁鱼贯/列队推进（间距约 0–2 倍体长，单列或沿壁双排错位）；"
            "② 开阔区松散并行/斜穿流（彼此不必接触，典型间距可达 1–3.5 倍体长，中慢速平稳步行或小跑即可）。"
            "核心锚点是 ≥3 只邻近个体呈现肉眼一致的群体平动流向与同向重心迁移，无需高速齐跑或紧贴方阵。"
        ),
        "detect": (
            "重点排查沿箱壁鱼贯列队推进以及开阔区松散并行/斜穿流；"
            "切勿误要求“全箱所有小鼠一致运动”“高速狂奔”或“躯干紧贴队形”。"
        ),
        "refine": (
            "仅保留 ≥3 只同时朝同一主导方向连续位移的核心运动段，不加长段静止前摇或停顿后尾；"
            "不得把不同时间或不同位置的单体移动强行拼接。"
        ),
        "onset_rule": "局部 ≥3 只同时进入同一主导方向并形成连续平动流的瞬间。",
        "offset_rule": "该子群抵墙/抵角停步聚拢，或队形瓦解、多数成员转向不同方向导致共同流向消失的瞬间。",
        "required_evidence": [
            "至少三只在同一连续时段持续移动。",
            "呈现一致的群体主导平动方向与同向重心迁移。",
        ],
        "exclusions": [
            "仅 1–2 只移动（哪怕快速长距），或 ≥3 只航向杂乱、相向错身、交叉游走。",
            "多方位向心合拢（属社交聚集）、多方向发散解体（属群体分散）或严格双鼠吻对尾根追逐。",
        ],
    },
    "GroupDispersal": {
        "crop_mode": "pre_transition_post",
        "definition": (
            "局部至少三只明确参与鼠起初同处一个相对紧凑的共同团簇（其余小鼠可已在别处），"
            "随后成员同时或分批/逐只朝不同发散方向持续撤离剥离，原团块明显解体并拉开清晰空旷底板间隙"
            "（≥1–2 倍体长）进入独立位置或慢速探索活动。真实分散多为渐进式剥离与解体后中慢速漫游，"
            "不要求瞬间爆炸式四散狂奔，也不要求全箱零偶发双鼠接触或完全无角落小残团。"
        ),
        "detect": (
            "按同一聚团起点→同时或渐进分批多方向外离→团块瓦解拉开底板间隙逐项核对；"
            "切勿误要求“全箱瞬间炸散”或“零成对近邻”。不得由末尾散落倒推共同起点。"
        ),
        "refine": (
            "core [start, end) 计从本次解体的首次成员外离至该原团块明显解体、参与者拉开清晰间隙完成分离，"
            "须独立达标；crop [left, right) 须保留可见共同成团前态、完整解体过程与散开后态，前后等待不计入核心时长。"
            "若起始本就全箱分散且未见团块解体前态，或原参与团块完全未解体，不得强行标注。"
        ),
        "onset_rule": "确认来自同一共同团簇且确有解体结果后，取聚团松动、首批成员明确朝不同方向撤离的瞬间。",
        "offset_rule": "原团块已瓦解、所列参与者均脱离原团并拉开清晰空旷底板间隙进入独立位置/活动的首个时点。",
        "required_evidence": [
            "可见至少三只同处同一共同团簇的前态。",
            "同时或渐进多方向剥离过程及明显解体散开的后态。",
        ],
        "exclusions": [
            "仅 1 只独处而主团稳固不动（孤立）、全箱全程原地凝滞静止（静止）或仅 1–2 只路过。",
            "整团同向平移（属群体同步运动）、开头已分散无共同团簇前态，或原主体团簇未发生解体。",
        ],
    },
}

_RECHECK_TRAP_NOTES: dict[str, str] = {
    "Attack": "重点复查墙角/侧壁原地叠压骑跨、鼠堆边缘翻扭弹射与短促翻滚肉球（不要求全箱大位移或长距追逐）。",
    "Chasing": "重点复查沿壁/拐角/斜穿的稳健中高速单列吻对尾根跟随（无需极端运动模糊）。",
    "Rearing": "重点复查躯干垂直侧壁、前躯越过底板-白墙交界线伸入墙面区的贴墙直立。",
    "Grooming": "重点复查原地团缩圆球/C 形、吻部内藏且伴随节律头肩微动的自我清理（区分凝滞静止）。",
    "GroupSynchronousMovement": "重点复查局部 ≥3 只沿壁鱼贯列队（0–2 体长）或开阔区松散并行斜穿（1–3.5 体长、中慢速平稳步行即可，不要求全箱齐动）。",
    "GroupDispersal": "重点复查聚团同时或分批渐进多方向剥离解体（不要求瞬间爆炸狂奔或全箱零偶发双鼠接触）。",
    "SocialAggregation": "重点复查墙角与开阔区中央 ≥3 只从分离多方位向心合拢停稳（勿将长段静卧全并入）。",
    "Huddling": "重点复查 ≥3 只致密紧贴团块（允许温和换姿蠕动与边缘单鼠短暂进出；警惕白墙镜像凑数）。",
}


def _format_media_stream_header(media: Mapping[str, Any] | None) -> list[str]:
    """Append strictly ffprobe-probed technical stream specs (never external JSON)."""
    if not media:
        return []
    width = media.get("width")
    height = media.get("height")
    fps = media.get("fps_fraction", media.get("fps"))
    frame_count = media.get("frame_count")
    duration = media.get("duration_seconds")
    if duration is None and isinstance(frame_count, int) and media.get("fps"):
        try:
            duration = float(frame_count) / float(media["fps"])
        except (TypeError, ValueError, ZeroDivisionError):
            duration = None

    lines = ["【自动探测视频流技术参数（仅 ffprobe 画面头信息，不含外部辅助文件）】"]
    if width is not None:
        lines.append(f"- width: {width}")
    if height is not None:
        lines.append(f"- height: {height}")
    if fps is not None:
        lines.append(f"- fps: {fps}")
    if frame_count is not None:
        lines.append(f"- frame_count: {frame_count}")
    if duration is not None:
        lines.append(f"- duration_seconds: {float(duration):.6f}")
    lines.append(
        "所有输出帧号必须为整数且满足 0 <= left <= start < end <= right <= frame_count，"
        "checked_ranges 区间须满足 0 <= start < end <= frame_count。"
    )
    return lines


def _format_behavior_lines(
    behaviors: Iterable[str],
    rules: Mapping[str, tuple[str, int, bool]],
) -> list[str]:
    lines: list[str] = []
    for behavior in behaviors:
        cn_name, tenths, inclusive = rules[behavior]
        op = ">=" if inclusive else ">"
        guide = PURE_VIDEO_BEHAVIOR_GUIDE.get(behavior)
        lines.append(f"- {behavior} ({cn_name}) | 核心时长 {op} {tenths / 10:.1f}s")
        if guide:
            crop_note = (
                "crop 保留可见前态+转变+已完成后态，时长仅计 [start, end)"
                if guide["crop_mode"] == "pre_transition_post"
                else "crop 仅取连续核心，不加前后无关缓冲"
            )
            lines.append(f"  定义：{guide['definition']}")
            lines.append(f"  检索：{guide['detect']}")
            lines.append(f"  精查与裁剪：{crop_note}；{guide['refine']}")
            lines.append(f"  起点：{guide['onset_rule']} 终点：{guide['offset_rule']}")
            lines.append(f"  必要证据：{'；'.join(guide['required_evidence'])}")
            lines.append(f"  排除项：{'；'.join(guide['exclusions'])}")
    return lines


_OUTPUT_SCHEMA_INSTRUCTION = (
    "只输出严格 JSON 对象，必须包含 events 与 checked_ranges，并建议附带诊断字段：\n"
    "{\n"
    '  "events": [{"behavior": "...", "start": int, "end": int, "left": int, "right": int}],\n'
    '  "checked_ranges": [[start, end]],\n'
    '  "coverage": [{"behavior": "...", "status": "found|no_event_observed|unresolved", '
    '"candidate_count": int, "notes": "..."}],\n'
    '  "excluded_clues": [{"behavior": "...", "start": int, "end": int, "reason": "..."}],\n'
    '  "unresolved": [{"behavior": "...", "start": int, "end": int, "reason": "..."}]\n'
    "}。\n"
    "严禁在 JSON 外输出解释文本；未观察到、短于时长、已排除与未决须在诊断字段中如实区分。"
)


def build_pure_video_prompt(
    rules: Mapping[str, tuple[str, int, bool]] = RULES,
    *,
    media: Mapping[str, Any] | None = None,
) -> str:
    lines = [
        f"提示词版本：{PROMPT_VERSION}",
        "【核心任务】请完整浏览整段视频（从第 0 帧到视频末尾），找出视频中所有符合以下八类规定行为的"
        "全部独立事件；八类行为逐一全量检出，达到 50 个后仍须继续检完整个视频，绝不可提前停止或只挑代表片段。",
        "仅依据原始视频画面像素独立完成小鼠行为全量检索与边界精查，不使用任何外部辅助数据。",
        _ARENA_IMAGING_HYGIENE,
        "【AGENTIC 动态浏览与多遍全量检索纪律】",
        "1. 使用原生 AGENTIC 动态视频浏览沿授权时间轴完成至少三遍覆盖（不得把摘要冒充再次观看，"
        "也不得声称已执行均匀逐帧验证）：第一遍建立全部可见个体与团簇的候选和线索；"
        "第二遍重新浏览同一时间轴补查首遍遗漏的独立事件与其他位置动物；"
        "第三遍再次查漏短暂动作、局部接触与其余团簇。",
        "2. 三遍后，将当前仍无合格候选的类别合并做一次额外专项动态浏览；"
        "仍无合格证据则保持零候选，严禁捏造阳性。",
        "3. 统一执行攻击接触转换专项复查（开阔区、箱壁、角落、团簇边缘及追逐与近身互动转换处）；"
        "不预设攻击存在或不存在，攻击不要求长距离高速追逐、翻滚或看清咬噬。",
        "4. 找出视频里全部满足冻结定义与核心时长的独立事件（全片有效独立片段采集目标至少 50 个起步，"
        "不设单类上限，绝不能每类只取 1 段代表样本；同一行为在不同时间段或不同个体/团簇间独立发生且达标时，"
        "在不违反同行为裁剪不重叠前提下分别列出）。"
        "但绝不得拆碎连续事件、复制切片、放松门槛、延长缓冲或伪造事件凑数，不足时如实报告。",
        "5. 使用 0-based 半开帧区间：核心行为 [start, end)，导出裁剪 [left, right)，"
        "满足 0 <= left <= start < end <= right <= frame_count。"
        "核心时长门槛仅检验 [start, end)，任何裁剪缓冲或前后态均不计入核心时长。",
        "6. 裁剪原则：SocialAggregation 与 GroupDispersal 的 [left, right) 须保留可见前态、"
        "连续转变及已完成后态（但时长仍只计转变 [start, end)）；其余六类仅裁剪连续核心，不加无关缓冲。",
        "7. 仅在 checked_ranges 中如实填写本轮实际动态浏览检查过的帧区间，未检查范围不得虚报为已覆盖。",
        "8. 【硬约束：同行为裁剪不重叠】同一行为类别的导出裁剪半开区间 [left, right) 严禁重叠"
        "（任意两条排序后须满足 prev_right <= cur_left；首尾相接 prev_right == cur_left 允许；"
        "不同行为类别之间允许时间重叠）。严禁输出同行为重叠的裁剪边界，须在输出前自行解决且不得依赖后台静默合并或删除。",
    ]
    lines.extend(_format_media_stream_header(media))
    lines.append("【八类冻结行为定义、核验与排除规则】")
    lines.extend(_format_behavior_lines(rules.keys(), rules))
    lines.append(_OUTPUT_SCHEMA_INSTRUCTION)
    return "\n".join(lines)


def build_zero_candidate_recheck_prompt(
    missing_behaviors: Iterable[str],
    rules: Mapping[str, tuple[str, int, bool]] = RULES,
    *,
    media: Mapping[str, Any] | None = None,
    pass1_summary: Mapping[str, Any] | None = None,
) -> str:
    """Build a focused AGENTIC specialist re-check prompt for zero-candidate behaviors only."""
    targets = [b for b in missing_behaviors if b in rules]
    if not targets:
        raise ValueError("missing_behaviors 不能为空")

    lines = [
        f"提示词版本：{PROMPT_VERSION}（零候选类别专项复查）",
        "第一遍全片检索后，以下行为类别尚无任何合格事件。请使用原生 AGENTIC 动态视频浏览，"
        "重新沿完整视频时间轴对【仅以下指定类别】进行一次独立专项查漏：",
        "目标零候选类别：" + ", ".join(targets),
        _ARENA_IMAGING_HYGIENE,
        "【常见保守漏检纠偏（严禁降低冻结门槛，仅防过严误拒）】",
    ]
    for behavior in targets:
        note = _RECHECK_TRAP_NOTES.get(behavior)
        if note:
            lines.append(f"- {behavior}: {note}")
    lines.extend(
        [
            "【专项复查硬性约束】",
            "1. events 数组只允许输出上述目标零候选类别，严禁重复输出或修改第一遍已有类别。",
            "2. 严格维持冻结核心时长与定义，绝不为凑数而放宽门槛、拆分事件、补长缓冲或捏造阳性。",
            "3. 若经专项复查仍无合格证据，events 返回 []，并在 coverage / excluded_clues / unresolved "
            "中如实记录检查范围、接近但被排除的时间线索（含短于门槛）或证据不足未决区间。",
            "4. 遵循 0-based 半开帧区间 0 <= left <= start < end <= right <= frame_count，"
            "以及同行为裁剪区间 [left, right) 严禁重叠（prev_right <= cur_left；首尾相接允许）。",
            "5. 仅在 checked_ranges 中如实填写本次专项复查实际浏览过的帧区间，不得虚报全覆盖。",
        ]
    )
    if pass1_summary:
        checked = pass1_summary.get("checked_ranges")
        if checked:
            lines.append(f"第一遍报告已查区间（仅供参考，本轮须独立重看原视频）：{checked}")
        unresolved = pass1_summary.get("unresolved")
        if unresolved:
            lines.append(f"第一遍待核未决线索：{unresolved}")
    lines.extend(_format_media_stream_header(media))
    lines.append("【目标零候选行为定义、核验与排除规则】")
    lines.extend(_format_behavior_lines(targets, rules))
    lines.append(_OUTPUT_SCHEMA_INSTRUCTION)
    return "\n".join(lines)
