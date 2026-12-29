"""独立教练首次排程。自述可耐受范围与原动作库、已执行运动、临床判断分开。"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from hashlib import sha256
import re

from agents.fitness_schedule import _clock_to_minutes
from agents.medical_common import current_model_turn_budget
from agents.safety_redflags import _FAMILY_REFERENCE, _clauses, _positive, safety_alerts
from core.schemas import EvidenceItem, ExpertId, HealthFlag
from tools.activity_timing import timing_for, transition_source
from tools.quoted_numbers import literal_value


def new_independent_plan(context):
    """单聊已有计划和会诊都有自己的授权协议，不从历史提取新许可。"""
    hints = context.memory_hints
    return (hints.get("expert_thread") is True
            and not any(k in hints for k in ("team_assignment", "previous_published_turn",
                                             "follow_up_activity_basis", "meal_time_recheck"))
            and not hints.get("conversation_history") and not context.latest_artifacts
            and not context.active_conflicts and not context.quarantined_claims
            and not context.stale_judgment_ids)


def short_solo_turn(context):
    budget = current_model_turn_budget()
    return bool(budget and budget.limit == 3 and new_independent_plan(context))


# 只核对纲要中标为低速、平地的两条具体活动。MET 仅供能耗估算，不是适用性判断。
_WALK_CODES = {"17151": "散步", "17152": "平地慢走"}
_WALK_FIELDS = {
    "subject": {"type": "string", "enum": ["self"]},
    "status": {"type": "string", "enum": ["currently_tolerated"]},
    "quote": {"type": "string", "minLength": 1, "maxLength": 160,
              "description": "本轮本人明确目前能耐受平地慢行的连续原话，包含路面、步态和肯定表述。"},
    "request_quote": {"type": "string", "minLength": 1, "maxLength": 180,
                      "description": "本轮希望安排步行的连续原话，包含次数、步行和每次分钟数。"},
    "activity_code": {"type": "string", "enum": list(_WALK_CODES),
                      "description": "按自述选 17151 平地散步或 17152 平地慢走。速度不明时说明估算假设。"},
}
_WALK_KEY = "walk_tolerance"
_UNCLEAR = "没有核实本人当前可耐受的平地步行和请求的时长。请确认现在走路是否疼痛、能否负重及已有的活动限制。"
PAST_PLAN = ("原计划只供回顾，不要复述之前的身体情况原话，不得把旧体感当作本轮新授权或医疗许可。"
             "只问旧安排时直接据日期和原动作回答。有新的不适、限制或暂停要求时先核对安全。")


def visible_constraints(values):
    """不把私有复算记录或可能含长引文的伤情依据重复投影给后续模型。"""
    if isinstance(values, dict) and _WALK_KEY in values:
        return {k: v for k, v in values.items() if k not in {_WALK_KEY, "knee_injury_quote"}}
    return values


def pack_report(profile, report):
    """证据已有原话，复算记录只保存来源位置、版本和动作。"""
    raw = profile.raw_text
    result = {"source_sha256": sha256(raw.encode()).hexdigest(), "activity_code": report["activity_code"]}
    for key in ("quote", "request_quote"):
        start = raw.index(report[key])
        result[key + "_span"] = [start, start + len(report[key])]
    return result


def unpack_report(profile, packed):
    raw = profile.raw_text
    if (not isinstance(packed, dict)
            or set(packed) != {"source_sha256", "activity_code", "quote_span", "request_quote_span"}
            or packed["source_sha256"] != sha256(raw.encode()).hexdigest()):
        raise ValueError(_UNCLEAR)
    report = {"subject": "self", "status": "currently_tolerated", "activity_code": packed["activity_code"]}
    for key in ("quote", "request_quote"):
        span = packed[key + "_span"]
        if (not isinstance(span, list) or len(span) != 2 or not all(type(v) is int for v in span)
                or not 0 <= span[0] < span[1] <= len(raw)):
            raise ValueError(_UNCLEAR)
        report[key] = raw[span[0]:span[1]]
    return report


def configure(tools):
    """仅改这一轮新建的工具定义。提交沿用刚核对的声明，避免再生成一次引文。"""
    by_name = {item["name"]: item for item in tools}
    lookup = by_name["lookup_exercises"]
    lookup["parameters"]["properties"][_WALK_KEY] = {
        "type": "object", "additionalProperties": False, "required": list(_WALK_FIELDS),
        "properties": _WALK_FIELDS,
        "description": "仅当本人明确旧膝伤、本轮自述现在可在平地慢行且请求安排该活动时提供。"
                       "有新伤、疼痛、冲突或不确定时不要填，先核实。不能据此解除膝伤或推断医生许可。",
    }
    lookup["description"] += " 本轮明示能耐受平地慢行的旧膝伤，可保留 knee_injury=true 并传 walk_tolerance。"
    commit = by_name["commit_fitness_plan"]
    commit["parameters"]["properties"]["sessions"]["description"] = (
        "严格按实际请求的日期、次数、动作和时长提交。未要求的活动不加练，休息日留空。")
    commit["description"] += " 成功即显示按日排程核对结果。保留查询时的膝伤标记和引文，工具自动复核此前的步行自述。"


PROMPT = (
    "\n独立排程时先识别急症和现有伤痛。有危险先核实并停止。没有明确排程要求时直接答疑。"
    "确需新排程且条件明确时，首批一起调用 lookup_exercises 和 check_available_slots"
    "（带实际场地、所需分钟、日期或 all_dates=true），按需同批查编码。"
    "膝伤未确认恢复时保留 knee_injury=true 和引文。只有本人明确自述目前能耐受平地慢行，"
    "又明确请求安排这种步行且没有新伤疼痛等冲突，才在 lookup_exercises 传 walk_tolerance。"
    "按自述选低速活动，不能替换成快走或坡道，不把耐受表述写成医生许可。"
    "下一次依据候选、转场和空档只调用 commit_fitness_plan，保持膝伤和资源条件。"
    "系统据实展示每天时刻、睡眠和额外消耗。无适合候选或输入缺漏则说明未核实内容，不强排。"
)


class ReportedWalk(dict):
    """仅用于此次筛选和重放的一项原始目录行。不可由外部 JSON 声明。"""


def knee_blocked(item):
    return not item.get("knee_safe", False) and not isinstance(item, ReportedWalk)


# 防止从否定、条件句或他人的原话截取几个字充当许可。模型判断语义，
# 工具只接受完整分句的窄范围表述，无法保守匹配时留待澄清。
_SUBJECT = r"(?:(?:我|本人|现在|目前|平时|日常|正常情况下)\s*){0,3}"
_FLAT = r"(?:在)?(?:平地|平路|平坦的?(?:路面|道路|路|地面)|平整的?(?:路面|地面))(?:上)?"
_STEP = r"(?:(?:慢速|缓慢|慢慢|低速|轻松)(?:地)?(?:步行|行走|走路|走)|慢走|散步)"
_CAPABLE = r"(?:没(?:有)?(?:什么)?问题|可以|没事|没(?:有)?不适|不(?:疼|痛)|无痛|能耐受|可以耐受)"
_ABILITY = re.compile(rf"{_SUBJECT}(?:(?:可以|能|能够){_FLAT}{_STEP}(?:{_CAPABLE})?|{_FLAT}{_STEP}{_CAPABLE})(?:的)?")
_OLD_KNEE = re.compile(r"膝.{0,8}(?:旧伤|老伤|受过伤|伤过|伤病史)|(?:以前|曾经|既往|过去|之前).{0,8}膝.{0,5}(?:受伤|损伤|扭伤)")
_CONFLICT = re.compile(
    r"疼|痛|肿|不适|不舒服|发热|发烧|打软|不稳|卡住|锁住|变形|麻木|头晕|晕厥|胸闷|心悸|气短|气喘|呼吸困难|"
    r"扭|拉伤|挫伤|摔|跌|崴|新伤|急性|刚伤|又伤|受伤了|骨折|手术|术后|拄拐|加重|复发|"
    r"暂停|停止|停练|卧床|静养|休养|制动|休息为主|取消|撤回|说错|改口|不确定|假如|假设|如果|据说|听说|转述|"
    r"(?:不|没(?:有)?)(?:想|愿|需要|打算|安排|排|用)|别(?:排|安排)|只(?:能|准|许|允许|可以)|至多|不超过|最多|上限|"
    r"想了解|只问|问问|咨询|只想知道|只想算|只算|先别|先不|不必|还没决定|不打算|算了|拒绝|"
    r"不(?:能|可|行|要|适合|允许|建议|准|宜|该|会)|无法|没法|禁止|严禁|不让|别走|不能承重|负重受限|"
    r"限制[^，。；,\n]{0,5}(?:活动|运动|走|步行|散步|负重)|(?:避免|避开|不要|别|禁止)[^，。；,\n]{0,8}(?:步行|走路|慢走|散步|负重)"
)
_NUMBER = r"(?<![\d.零一二两三四五六七八九十百])([0-9]{1,3}|[零一二两三四五六七八九十百]{1,5})\s*"
_OTHER = re.compile(r"他人|其他(?:人|用户|患者)|别人|邻居|同学|同伴|小孩|患者|我[爸妈哥姐弟妹]|"
                    r"小[\u4e00-\u9fff](?=说|提到|今天|刚|的膝|膝)|代问|(?<!其)[他她]")
_SYMPTOM = (r"疼|痛|肿|不适|不舒服|发热|打软|不稳|卡住|锁住|扭|受伤|刚伤了|摔倒|跌倒|头晕|胸闷|气短|"
            r"新伤|拉伤|挫伤|骨折|术后|手术|拄拐|加重|复发")
_PAUSE = re.compile(
    r"暂停|停止运动|停练|停掉|静养|制动|卧床|撤回|撤销|收回|说错|取消|不练|不走|不想走|"
    r"(?:不能|不要|先别|先不|禁止|无法|不允许|别|不建议|不再|不想|没法|不适合|不宜|不让)"
    r"(?:再|继续)?(?:给我|我|本人|在平地|平地)?(?:安排|排|走|慢走|步行|散步|练|动|运动|负重|承重)|"
    r"(?:只能|只许|最多|只允许|限制).{0,6}(?:走|步行|散步|运动|负重|分钟)")


def pauses_prior_walk(basis, profile):
    """普通答疑可继续展示历史日程。本人有新的活动禁令、不适或撤回时不自动复挂。"""
    if not basis or not basis.constraints.get(_WALK_KEY):
        return False
    # 复用共用工具的本人、家属、历史和否定判断。转回本人的新情况另起一句。
    raw = _OTHER.sub("家人", profile.raw_text)
    # “撤回之前的请求”中历史修饰语指向旧请求，撤回发生在本轮。
    raw = re.sub(r"(撤回|取消|暂停|收回|更正|停掉|撤销|把)(?:了)?(?:我)?(?:之前|以前|上次|昨天|上周|过去)",
                 r"\1原来", raw)
    raw = re.sub(r"非当前|假设|假如|万一|如果", "以前", raw)
    raw = re.sub(r"昨天(?=[^。！？\n]{0,60}(?:已恢复|已痊愈|已经恢复|已经痊愈|完全好了))", "上次", raw)
    raw = re.sub(r"(?:但|可是|不过|[，,；;])(?=(?:我|本人)(?:今天|现在|目前|刚刚|又|仍))", "。", raw)
    if not _FAMILY_REFERENCE.search(raw):
        raw = re.sub(r"(?:但|可是|不过|[，,；;])(?=(?:其实)?(?:我|本人)?"
                     r"(?:今天|现在|目前|刚刚|又|仍|撤回|撤销|收回|取消|暂停|上次|之前|以前|上周))", "。", raw)
    for text, who in _clauses(raw):
        if who != "self":
            continue
        for clause in text.split("，"):
            if re.search(r"例如|举例|仅作回顾|仅回顾", clause):
                continue
            clause = re.sub(r"(?:没有|没|未|不|别)(?:要|想|要求|需要|会|用|是要|是|曾|再|有必要|必要)?"
                            r"(?:取消|暂停|停止运动|停练|撤回|撤销|收回)", "", clause)
            clause = re.sub(r"没(?:再)?(?=膝|腿|脚|疼|痛|肿|受伤|摔|扭)", "没有", clause)
            if _positive(_SYMPTOM, clause) or _PAUSE.search(clause):
                return True
    return False


def past_sessions(basis, args, source):
    """本人既有安排的只读回顾。不能给新提交、重核、改排或补录出具成功回执。"""
    if (not basis or not basis.constraints.get(_WALK_KEY) or args.get("action") != "retain"
            or set(args) - {"action", "quote", "show_dates"} or not isinstance(args.get("quote"), str)
            or not args["quote"].strip() or args["quote"] not in source):
        return None
    requested = args.get("show_dates", [])
    if not isinstance(requested, list) or not all(d in basis.activity.daily_totals for d in requested):
        return None
    rows = [f"{s.date} {s.start_time}–{s.end_time} {s.label}" for s in basis.activity.exercise_sessions
            if not requested or s.date in requested]
    return "上次的安排为" + ("、".join(rows) or "所查日期未排活动") + "。这是原计划的回顾，本轮未改排或重新确认活动条件。"


def _requested_dose(request):
    minutes = re.findall(_NUMBER + r"(?:分钟|分(?:钟)?(?=$|[，。 ]))", request)
    times = re.findall(_NUMBER + r"(?:个)?(?:次|夜晚|傍晚|晚上|早晨|清晨|早上|上午|午后|下午|晚|回|天)", request)
    if (len(minutes) != 1 or len(times) > 1 or not re.search(r"散步|慢走|步行|走路|慢慢走|缓慢行走", request)
            or not re.search(r"想|请|希望|要|帮|安排|排上|计划|打算", request)):
        raise ValueError(_UNCLEAR)
    duration = literal_value(minutes[0])
    count = literal_value(times[0]) if times else 1
    if not 5 <= duration <= 240 or not 1 <= count <= 7:
        raise ValueError(_UNCLEAR)
    return int(duration), int(count)


def _supported(profile, report, knee_quote):
    raw = profile.raw_text
    if (not isinstance(report, dict) or set(report) != set(_WALK_FIELDS)
            or not all(isinstance(v, str) and v.strip() for v in report.values())
            or report["subject"] != "self" or report["status"] != "currently_tolerated"
            or report["activity_code"] not in _WALK_CODES
            or not (isinstance(knee_quote, str) and knee_quote in raw and _OLD_KNEE.search(knee_quote))
            or report["quote"] not in raw or report["request_quote"] not in raw
            or len(report["quote"]) > 160 or len(report["request_quote"]) > 180
            or not profile.age or not 19 <= profile.age <= 59
            or set(profile.health_flags) - {HealthFlag.KNEE_INJURY} or profile.medications):
        raise ValueError(_UNCLEAR)
    # 不能把“别人能走”“曾经能走”或“我能走吗”拆成当前自述。
    parts = [s.strip() for s in re.split(r"[，,。；;！!\n]", raw)]
    affirmative = [p for p in parts if _ABILITY.fullmatch(p)
                   and (p in report["quote"] or report["quote"] in p and _ABILITY.fullmatch(report["quote"]))]
    if (len(affirmative) != 1 or raw.count(affirmative[0]) != 1 or _FAMILY_REFERENCE.search(raw)
            or not any(who == "self" and affirmative[0] in text for text, who in _clauses(raw))
            or safety_alerts(raw)):
        raise ValueError(_UNCLEAR)
    other = "\n".join([raw, *profile.constraints, *profile.goals]).replace(affirmative[0], "")
    # 只有明确针对跑跳的单项限制才不影响核对步行。任何并列的其他限制仍需核实。
    other = re.sub(r"(?:不能|不可|不要|不宜|禁止|不让|不建议)(?:跑跳|跑步|跳跃)(?=[，。；,;\n]|$)", "", other)
    if (_CONFLICT.search(other) or _OTHER.search(other)
            or re.search(r"说过|当时|以前可以|之前可以|以前能|之前能|但现在|非当前|仅回顾|昨天|去年", other)):
        raise ValueError(_UNCLEAR)
    duration, count = _requested_dose(report["request_quote"])
    # 另一处带有步行时长的表述可能是更严格的限制。只保留无歧义的请求。
    for clause in parts:
        if (re.search(r"散步|行走|步行|走路|走", clause) and re.search(_NUMBER + "分钟", clause)
                and clause not in report["request_quote"] and report["request_quote"] not in clause):
            raise ValueError(_UNCLEAR)
    return duration, count


def scoped_choices(library, context, profile, options, report, knee, knee_quote, *, submission=None):
    """严格缩小到已核原话对应的单项。保留既有伤病状态、禁忌、动作值和缓存。"""
    budget = current_model_turn_budget()
    if (not new_independent_plan(context) or budget is not None and budget.limit != 3
            or not knee or options.get("custom_activities")):
        raise ValueError(_UNCLEAR)
    minutes, count = _supported(profile, report, knee_quote)
    code = report["activity_code"]
    selected = [item for item in library["exercises"]
                if item.get("source_code") == code and item["name"] == _WALK_CODES[code]
                and item.get("intensity") == "low" and item["scene"] == "outdoor"
                and item["equipment"] == "none" and "assumption" not in item]
    if len(selected) != 1 or minutes > selected[0]["duration_min"]:
        raise ValueError(_UNCLEAR)
    if submission is not None:
        sessions = submission.get("sessions")
        if (submission.get("rotation") or not isinstance(sessions, list) or len(sessions) != count
                or not all(isinstance(s, dict) and s.get("exercise") == selected[0]["name"]
                           and type(s.get("duration_min")) is int and s["duration_min"] == minutes for s in sessions)
                or len({s.get("date") for s in sessions}) != count):
            raise ValueError("只能按已核实的平地步行、原定次数和每次时长提交，不能自行加量或换动作。")
    return {**library, "exercises": [ReportedWalk(selected[0])]}


def add_walk_evidence(evidences, judgment, report):
    for suffix, quote in (("tolerance", report["quote"]), ("request", report["request_quote"])):
        key = f"ev_walk_{suffix}"
        evidences.append(EvidenceItem(evidence_id=key, source_type="USER_INPUT",
                                      source_ref="profile.raw_text", snippet=quote,
                                      created_by=ExpertId.FITNESS_SCHEDULE, verification_status="VERIFIED"))
        judgment.evidence_ids.append(key)
    judgment.depends_on_constraints.append("current_self_walk_tolerance")
    judgment.claim += " 只按本人本轮自述可耐受的平地步行和请求量核对安排，未判定膝伤恢复或获得医疗许可。"


@dataclass
class SoloPlan:
    """一次模型工具循环内的核对记录。只给受限的独立首次请求实例化。"""
    report: dict | None = None
    blocked: bool = False
    # 按日期和查询时长保存可选的起点范围。分批查档不覆盖早先已核对的日期。
    starts: dict[tuple[str, int], set[tuple[str, str]]] = field(default_factory=dict)
    receipt_sent: bool = False

    def observe(self, name, args, result):
        if name == "lookup_exercises" and _WALK_KEY in args:
            if result.get("status") != "ok" or result.get("count") != 1:
                self.blocked = True
                self.report = None
            else:
                self.report = dict(args[_WALK_KEY])
        elif name == "check_available_slots" and result.get("status") == "ok":
            for entry in result.get("days", result.get("groups", [])):
                for day in entry.get("dates", [entry.get("date")]):
                    starts = self.starts.setdefault((day, result["duration_min"]), set())
                    starts.update((w["start_time"], w["latest_start_time"]) for w in entry["available_windows"])
        elif name == "check_exercise_red_flags" and result.get("status") == "tool_error":
            self.blocked = True

    def _confirmed(self, day, minutes, start):
        return any(first <= start <= last for first, last in self.starts.get((day, minutes), ()))

    def proposal(self, args, profile):
        if self.blocked:
            raise ValueError(_UNCLEAR)
        if self.report is None:
            if ((_OLD_KNEE.search(profile.raw_text) or HealthFlag.KNEE_INJURY in profile.health_flags)
                    and re.search(r"散步|平地慢走|平路慢走|缓慢行走", profile.raw_text)):
                self.blocked = True
                raise ValueError(_UNCLEAR)
            return args
        if not all(self._confirmed(s["date"], s.get("duration_min"), s["start_time"])
                   for s in args.get("sessions", [])):
            raise ValueError("所选时间不在本轮按步行时长核实的空档内。")
        return {**args, "constraints": {**args["constraints"], _WALK_KEY: pack_report(profile, self.report)}}

    def failure_message(self, trace):
        codes = {code for event in trace for code in event.get("result", {}).get("detail_codes", [])}
        if self.blocked:
            return "本轮没有提交新的活动安排。" + _UNCLEAR
        if any(c.startswith("slot_") for c in codes):
            return "活动与可用时段或转场要求未能同时满足，本轮未提交。请确认有哪些时间可以调整。"
        if self.report:
            return "本轮没有提交安排。还需要核对平地步行的原定次数、每次时长和活动时段。"
        return "拟定的活动或时段未能通过核对，本轮没有提交新安排。"

    def finish(self, results, trace, state, profile):
        if (state.red_flag or self.blocked or not state.artifact or not state.artifact.exercise_sessions
                or state.metadata.get("conflicts") or len(results) != 1
                or results[0]["tool"] != "commit_fitness_plan" or results[0]["result"].get("committed") is not True
                or results[0]["result"].get("status") != "ok"
                or len(state.artifact.daily_totals) > 7 or len(state.artifact.exercise_sessions) > 28
                or any(item.get("kind") == "invalid_tool_request" for item in trace)):
            return None
        # 额外查档失败不等于已选时间失效。必须能从成功查询逐项找回同一天、
        # 同一时长的空档，且最后一批只有独立通过全部硬校验的正式提交。
        failures = [row for row in trace if row.get("result", {}).get("status") in
                    {"tool_error", "blocked", "rejected"}]
        if failures and (not all(_extra_slot_error(row) for row in failures)
                         or not all(self._confirmed(s.date, _minutes(s), s.start_time)
                                    for s in state.artifact.exercise_sessions)):
            return None
        text = _summary(state.artifact, profile)
        if failures:
            text += f"\n另有 {len(failures)} 次空档查询未成功。表中活动的时段已查到空档，并在提交时逐项复核。"
        self.receipt_sent = True
        return text


def _extra_slot_error(row):
    result = row["result"]
    if row.get("tool") != "check_available_slots" or result.get("status") != "tool_error":
        return False
    if any(t.get("source") == "user" for t in row.get("arguments", {}).get("transitions", [])):
        return False
    codes = set(result.get("detail_codes", []))
    return bool(codes) and codes <= {"date_outside_window", "slot_clock", "arguments_duration", "arguments_schema"}


def _minutes(session):
    return _clock_to_minutes(session.end_time) - _clock_to_minutes(session.start_time)


def _weekday(day):
    return "周" + "一二三四五六日"[date.fromisoformat(day).weekday()]


def _overview(days, sessions):
    active = len({s.date for s in sessions})
    kinds = {(s.label, _minutes(s)) for s in sessions}
    if len(kinds) == 1 and active == len(sessions):
        label, minutes = next(iter(kinds))
        return f"这 {len(days)} 天里安排了 {active} 次{label}，每次 {minutes} 分钟。"
    return f"这 {len(days)} 天里有 {active} 天安排了活动，共 {len(sessions)} 项。"


def _fixed_note(plan):
    fixed = sorted((s for s in plan.weekly_schedule_slots if s.is_fixed and s.label != "睡眠"),
                   key=lambda s: s.date or "")
    if not fixed:
        return ""
    if (all(s.date and not s.end_day_of_week for s in fixed)
            and len({(s.start_time, s.end_time) for s in fixed}) == 1):
        weekdays = "、".join(_weekday(s.date) for s in fixed)
        return f"已避开{weekdays} {fixed[0].start_time}–{fixed[0].end_time} 的固定安排。"
    return "已避开登记的固定安排。"


def _summary(plan, profile):
    """实际提交的日期、强度、净消耗和不能核对的项目。没有读取用户原话或猜测目标。"""
    days = sorted(plan.daily_totals)
    rows = ["**排程核对结果 · 专业工具回执**", "", _overview(days, plan.exercise_sessions), "",
            "| 日期 | 已排活动 | 计划睡眠 | 活动净消耗估计 |", "| --- | --- | --- | --- |"]
    transfers, sources = set(), {}
    for day in days:
        total = plan.daily_totals[day]
        sessions = sorted((s for s in plan.exercise_sessions if s.date == day), key=lambda s: s.start_time)
        activities = []
        for s in sessions:
            activities.append(f"{s.start_time}–{s.end_time} {s.label}")
            guide = s.guide
            transfers.add((guide["before_min"], guide["after_min"]))
            code = guide.get("source_code")
            source = f"《2024 成人体力活动纲要》编码 {code}" if code else "本地动作库"
            sources[s.label] = f"{s.label}参照{source}（{guide['effort']}），按 {guide['met']:g} MET 估算。"
        status = "、".join(activities) or "未排训练"
        sleep = f"{total.sleep_hours_per_day:g} 小时" if total.sleep_hours_per_day is not None else "未提供"
        net = total.estimated_exercise_kcal_per_day
        energy = f"{net:g} 千卡" if net is not None else "未估算"
        rows.append(f"| {day}（{_weekday(day)}） | {status} | {sleep} | {energy} |")
    rows.append("")
    if profile.sleep_window and all(t.sleep_hours_per_day is not None for t in plan.daily_totals.values()):
        rows.append(f"睡眠按 {profile.sleep_window} 的计划时段计算。")
    else:
        rows.append("未提供完整睡眠时段，睡眠时长和睡前间隔未核对。")
    if fixed := _fixed_note(plan):
        rows.append(fixed)
    constraints = plan.planning_audit["constraints"]
    if constraints.get(_WALK_KEY):
        rows.append("原有膝部限制仍保留，本次避开跑跳。如有医嘱，请继续遵守。这里只按你自述能耐受的平地慢行排程，"
                    "速度仅作估算假设，不能据此确认膝伤恢复或获得医疗许可。如出现疼痛或肿胀，先暂停并核实。")
    if any(a or b for a, b in transfers):
        rules = constraints.get("transitions", [])
        origins = {"before": set(), "after": set()}
        for session in plan.exercise_sessions:
            rule = timing_for(rules, session.date, "exercise")
            for side in origins:
                if session.guide[side + "_min"]:
                    origins[side].add(transition_source(rule, side))
        provenance = origins["before"] | origins["after"]
        basis = ("按你给的时间" if provenance == {"user"} else
                 "按估算" if provenance == {"estimate"} else "部分按估算")
        if len(transfers) == 1:
            before, after = next(iter(transfers))
            if len(provenance) > 1 and all(len(values) == 1 for values in origins.values()):
                def label(side):
                    return "按你给的时间" if origins[side] == {"user"} else "按计划估计"
                rows.append(f"活动前{label('before')}预留 {before} 分钟，结束后{label('after')}预留 {after} 分钟。"
                            "实际用时仍需确认。")
            else:
                rows.append(f"转场{basis}预留，活动前 {before} 分钟、结束后 {after} 分钟，实际用时仍需确认。")
        else:
            rows.append(f"转场{basis}预留，具体时长见日程明细，实际用时仍需确认。")
    rows.append("")
    if len(sources) <= 3:
        rows.extend(sources.values())
    else:
        rows.append("各项活动的强度和估算依据见日程明细。")
    if all(t.estimated_exercise_kcal_per_day is not None for t in plan.daily_totals.values()):
        age_note = "未提供年龄，暂用" if profile.age is None else "采用"
        rows.append(f"净消耗已扣除静息部分，按（MET − 1）× 3.5 × 体重 {profile.weight_kg:g} 公斤 × 活动分钟数 ÷ 200 粗估。"
                    f"{age_note} 19–59 岁成人参考值，实际消耗因人而异。缺少日常基线，无法估算全天总消耗。")
    else:
        rows.append("体重或适用的成人活动强度依据不足，未估算个人消耗。")
    rows.append("未收到餐单，餐后间隔尚未核对。也未收到独立的运动禁忌评估。")
    return "\n".join(rows)
