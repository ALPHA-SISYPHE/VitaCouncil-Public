"""模型选择运动，工具核对场地、器具和已知限制，输出与实际动作一致的执行说明。"""

from __future__ import annotations

import re

from core.schemas import ExpertId, HealthFlag, RiskArtifact
from tools.activity_reference import get_reference, intensity
from tools.activity_timing import timing_for

_PLACES = {"home": "房间里腾出一块空地", "outdoor": "附近安全、平整的空地或步道",
           "gym": "有相应设施的训练场馆", "court": "可用的球场或球馆", "any": "具备相应条件的场地"}
_GEAR = {
    "none": "无需专用器械", "bicycle": "自行车和头盔", "pool": "开放的泳池和泳具",
    "machine": "椭圆机", "band": "弹力带", "dumbbell": "哑铃", "mat": "防滑垫",
    "treadmill": "跑步机", "rower": "划船机", "spin_bike": "固定单车",
    "rope": "跳绳", "racket": "球拍和对应的球", "ball": "相应球类",
    "disc": "飞盘", "hoop": "呼啦圈", "special": "已确认可用的专用设施和防护装备",
}
_LEVEL = {"low": "轻松，呼吸自然", "medium": "中等用力，还能说完整句子", "high": "较费力，勿勉强追求速度"}
_IMPACT = {
    "开合跳", "波比跳", "跳绳", "深蹲跳", "高抬腿", "登山跑", "跑步", "跑步机慢跑", "跑走交替", "慢跑",
    "团体尊巴", "居家尊巴", "有氧广场舞", "现代舞或爵士舞",
}
_RISK_GROUPS = {
    "跳跃": _IMPACT, "高冲击运动": _IMPACT, "跑步": {"跑步", "跑步机慢跑", "跑走交替", "慢跑"},
}
_CUES = {
    "快走": "选一段来回路线，先慢走热身，结束前放慢。",
    "平地骑行": "先检查刹车和头盔，选熟悉的平路。",
    "游泳": "选有救生员的场地，短段游，累了靠边休息。",
    "椭圆机": "用低阻力起步，脚掌贴住踏板。",
    "弹力带划船": "坐稳，弹力带绕稳双脚，肘贴近身体往后拉，慢慢还原。",
    "坐姿哑铃推举": "先用轻重量，坐稳后慢慢推起再放下，别憋气。",
    "墙面俯卧撑": "双手撑墙，身体保持一条直线，屈肘靠近再推回。",
    "平板支撑": "前臂撑垫，背部保持平直，分短组做。",
    "死虫式": "仰卧，慢慢伸出对侧手脚，收回后换边。",
    "温和瑜伽": "选熟悉的轻柔体式，配合呼吸，不压到疼。",
    "水中行走": "在有救生员、能站稳的浅水区小步走。",
    "坐姿踏步": "坐稳靠背椅，双脚轮流轻抬、轻放，保持呼吸。",
    "整理拉伸": "肩颈、背部和腿分段轻轻伸展，感到轻微牵拉即可。",
    "轻柔拉伸": "慢慢舒展，不弹振，伸到轻微牵拉就好。",
    "弹力带推胸": "带子贴上背，双手从胸前缓慢推出再回收。",
    "靠墙天使": "后背贴墙，双臂沿墙上下滑动，肩膀保持放松。",
    "原地摆臂踏步": "轻抬脚，落脚放轻，手臂自然前后摆动。",
    "站姿提踵": "扶稳椅背或墙面，慢慢踮脚后放下。",
    "臀桥": "仰卧屈膝，缓慢抬髋再落下，别过度挺腰。",
    "鸟狗式": "四点支撑，伸出对侧手脚，保持平稳再换边。",
    "猫牛式": "四点支撑，配合呼吸小幅拱背和回落。",
    "太极": "先练熟悉的几式，移动重心时放慢。",
    "八段锦": "挑熟悉的动作，放慢节奏，配合呼吸。",
    "哑铃弯举": "上臂靠近身体，用轻重量慢慢弯曲再放下。",
    "羽毛球": "先和同伴轻松对拉，分短局打，等场时间另算。",
    "乒乓球": "和同伴从定点对练开始，再按体力决定要不要打局。",
    "飞盘": "在开阔空地与同伴短距离传接，避免追入车道。",
    "篮球投篮": "从近距离定点投篮开始，按组歇一歇。",
    "散步": "选平坦的往返路线，走到一半就折返。",
}


def expanded_bans(names):
    """分类限制也在提交时作为禁用动作报告，不能和未收录项目混淆。"""
    return sorted({name for ban in names for name in (ban, *_RISK_GROUPS.get(ban, ()))})


def preference_schema(scenes, equipment):
    return {
        "quiet": {"type": "boolean", "description": "需要安静、无跳跃和落地冲击时填 true。"},
        "exclude": {"type": "array", "maxItems": 40, "uniqueItems": True,
                    "items": {"type": "string", "minLength": 1},
                    "description": "逐项列明确不想做的动作原名。"},
        "custom_activities": {
            "type": "array", "maxItems": 5,
            "description": "未收录的兴趣项目可按已查证的相近编码排程，须给用户原名、可用资源和类比依据。",
            "items": {"type": "object", "additionalProperties": False,
                      "required": ["name", "activity_code", "scene", "equipment", "assumption"],
                      "properties": {
                          "name": {"type": "string", "minLength": 2, "maxLength": 24},
                          "activity_code": {"type": "string", "pattern": "^[0-9]{5}$"},
                          "scene": {"type": "string", "enum": [s for s in scenes if s != "any"]},
                          "equipment": {"type": "string", "enum": [s for s in equipment if s != "any"]},
                          "assumption": {"type": "string", "minLength": 4, "maxLength": 100},
                      }},
        },
    }


def injury_notice(profile, context):
    """未确认恢复的伤情不可仅因过期或新一轮无提及就视为解除。"""
    risk = context.latest_artifacts.get(ExpertId.RISK_AUDITOR)
    assessment = risk.structured_artifact if risk else None
    flags = set(profile.health_flags)
    if isinstance(assessment, RiskArtifact):
        flags.update(assessment.risk_flags)
        if (getattr(assessment, "assessment_metadata", {}) or {}).get("reason") == "red_flag":
            return "已有需优先处理的安全提醒，先暂停训练，按健康顾问的提醒处理。"
    if HealthFlag.ANKLE_SPRAIN in flags:
        return "先暂停跑跳、快走和球类训练。现在脚踝走路还疼，或还有明显肿胀吗？无法承重或症状加重时请及时就医。"
    if flags.intersection((HealthFlag.SHOULDER_INJURY, HealthFlag.LUMBAR_STRAIN)):
        return "当前伤情还需要核实，先暂缓训练。现在活动时还会疼吗？"
    notes = context.memory_hints.get("personal_context")
    if isinstance(notes, list) and any(
        isinstance(n, dict) and n.get("kind") == "injury" and n.get("subject") == "self"
        and n.get("state") in ("active", "review", "today") and n.get("quote")
        for n in notes
    ):
        return "上次提到的伤还没有确认近况，先不恢复训练。现在日常活动还疼或受限吗？"
    return None


def prepare_choices(library, options, sources, bans, *, previous=None):
    """所有增补都用独立列表。单个用户的兴趣项目绝不进入进程共享动作库。"""
    previous = previous or {}
    names = {item["name"] for item in library["exercises"]}
    quiet, exclude = options.get("quiet", False), options.get("exclude", [])
    custom = options.get("custom_activities", [])
    if (type(quiet) is not bool or not isinstance(exclude, list) or len(exclude) > 40
            or not all(isinstance(v, str) and v for v in exclude)
            or not isinstance(custom, list) or len(custom) > 5):
        raise ValueError("请核对安静要求、排除项目与新增运动条件。")
    excluded = set(exclude)
    if quiet:
        excluded.update(_IMPACT)
    added = []
    for row in custom:
        if not isinstance(row, dict) or set(row) != {"name", "activity_code", "scene", "equipment", "assumption"}:
            raise ValueError("新增运动须有原名、参考编码、场地、器械和类比说明。")
        name, reason = row["name"], row["assumption"]
        if (not isinstance(name, str) or not re.fullmatch(r"[\u3400-\u9fffA-Za-z0-9· -]{2,24}", name)
                or not name.strip() or name in names or not isinstance(reason, str) or not 4 <= len(reason) <= 100
                or re.search(r"[<>\[\]{}\x00-\x1f]|://", reason)
                or row not in previous.get("custom_activities", []) and not any(name in text for text in sources)):
            raise ValueError("请保留用户实际提出的运动原名，已收录的项目直接使用原名。")
        source = get_reference(row["activity_code"])
        if (row["scene"] not in _PLACES or row["scene"] == "any" or row["equipment"] not in _GEAR):
            raise ValueError("新增运动须确认具体场地和器材。")
        if (source.get("equipment") not in (None, row["equipment"])
                or source.get("scene") not in (None, "any", row["scene"])):
            raise ValueError("场地或器材与所选参考运动不一致，请重新核对。")
        if bans or quiet:
            raise ValueError("有运动禁忌或安静要求时不能用类比热量绕过动作核验。")
        names.add(name)
        added.append({"name": name, "duration_min": 15, "intensity": intensity(source["met"]),
                      "scene": row["scene"], "equipment": row["equipment"], "met": source["met"],
                      "knee_safe": False, "source_code": source["code"], "source_url": source["url"],
                      "effort": source["effort"], "assumption": f"按{source['name']}类比。{reason}"})
    rows = [row for row in [*library["exercises"], *added] if row["name"] not in excluded]
    opts = {key: options[key] for key in ("quiet", "exclude", "custom_activities") if key in options}
    return {**library, "exercises": rows}, opts


_TRANSIT = {"gym": (15, 20), "court": (15, 20), "outdoor": (5, 10)}


def activity_venue(exercise, resources):
    """按所选动作计算，不把所有可选场地的转场加到同一日。"""
    scene = exercise.get("scene")
    if scene and scene != "any":
        return scene
    venues = {site for site, gear in resources
              if site != "any" and gear in ("any", exercise.get("equipment"))}
    if len(venues) == 1:
        return next(iter(venues))
    return "gym" if exercise.get("equipment") == "pool" else "any"


def venue_transit(rows, sessions, library, resources, *, enabled):
    """对每个实际有训练的日期估算，用户给的转场分钟数始终优先。"""
    if not enabled:
        return rows
    by_name = {item["name"]: item for item in library["exercises"]}
    venues = {}
    for item in sessions:
        if not isinstance(item, dict) or not isinstance(item.get("date"), str):
            continue
        name = item.get("exercise")
        if not isinstance(name, str) or name not in by_name:
            continue
        day = item["date"]
        scene = activity_venue(by_name[name], resources)
        if scene in _TRANSIT and not timing_for(rows, day, "exercise"):
            venues[day] = max(venues.get(day, (0, 0)), _TRANSIT[scene])
    return [*rows, *({"scope": "exercise", "source": "estimate", "date": day,
                       "before_min": before, "after_min": after}
                      for day, (before, after) in sorted(venues.items()))]


def change_minutes(source, destination, rule):
    """同地热身和主项之间不重复计转场。只有确定跨场地才核算。"""
    if source == destination or "any" in (source, destination):
        return 0
    if rule.get("source") == "user":
        return max(rule["before_min"], rule["after_min"])
    return max(_TRANSIT.get(source, (0, 0))[1], _TRANSIT.get(destination, (0, 0))[0])


def with_default_transit(rows, scene, *, enabled):
    """无明确分钟数时的可更正预留。室内短练不挤占用户明确可用的短窗口。"""
    if not enabled:
        return rows
    before, after = _TRANSIT.get(scene, (0, 0))
    if not before and not after or any(r["scope"] == "exercise" and "date" not in r for r in rows):
        return rows
    return [*rows, {"scope": "exercise", "source": "estimate", "before_min": before, "after_min": after}]


def execution_guide(exercise, allowed, transitions, day):
    name, gear, scene = exercise["name"], exercise["equipment"], exercise["scene"]
    place = "有救生员的泳池" if gear == "pool" else _PLACES[scene]
    spare = [row for row in allowed
             if row["name"] != name and row["met"] <= exercise["met"]
             and row["scene"] in (scene, "home") and row["equipment"] == "none"
             and row["intensity"] != "high"]
    spare.sort(key=lambda r: (r["scene"] != scene, r["met"]))
    fallback = f"临时做不了，可在同一时段换成{spare[0]['name']}。" if spare else "场地或器材不可用就先休息，不必补练。"
    if scene == "court":
        cue = "先确认场地和同伴，从轻松对练开始，局间留休息。"
    elif gear == "pool":
        cue = "选有救生员的泳池，分短段进行，累了就靠边休息。"
    elif scene == "outdoor":
        cue = "选熟悉的安全路线，开头和结尾放慢，按体感调整。"
    else:
        cue = "动作做慢，分短组完成，保持自然呼吸，疼痛时停下。"
    timing = timing_for(transitions, day, "exercise")
    guide = {"place": place, "equipment": _GEAR[gear],
             "effort": exercise.get("effort", _LEVEL[exercise["intensity"]]),
             "cue": _CUES.get(name, cue), "fallback": fallback, "met": exercise["met"],
             "before_min": timing.get("before_min", 0), "after_min": timing.get("after_min", 0)}
    if "source_code" in exercise:
        guide.update(source_url=exercise["source_url"], source_code=exercise["source_code"],
                     assumption=exercise.get("assumption", "按 19–59 岁成人标准值粗估，实际消耗因人而异。"))
    else:
        guide.update(assumption="按本地动作样例强度粗估，并非个人实测。")
    return guide
