"""本机工作台。只投影生效安排，聊天、专业证据和修改授权不跨会话。"""
from __future__ import annotations

from datetime import date
import json
from uuid import NAMESPACE_URL, uuid4, uuid5

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from core.schemas import Clock, DateKey, ScheduleSlot

_DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_LABELS = {"breakfast": "早餐", "lunch": "午餐", "dinner": "晚餐"}
_VERSION = "工作台已更新，这次改动没有写入。请刷新后确认当前安排，再继续调整。"
_PUBLIC = ("id", "kind", "label", "date", "start_time", "end_time")


class AgendaConflict(ValueError):
    """公开可见的版本或时段冲突。"""


class _Change(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, strict=True)
    action: str
    id: str | None = None
    date: DateKey | None = None
    start_time: Clock | None = None
    end_time: Clock | None = None
    label: str | None = Field(default=None, min_length=1, max_length=80)


def install(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS agenda_settings(
            owner TEXT PRIMARY KEY, enabled INTEGER NOT NULL, revision INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS agenda_entries(
            owner TEXT NOT NULL, conversation TEXT NOT NULL, id TEXT NOT NULL,
            source TEXT NOT NULL, data TEXT NOT NULL, PRIMARY KEY(owner,id)
        );
        CREATE INDEX IF NOT EXISTS local_agenda ON agenda_entries(owner,conversation);
    """)


def _settings(db, owner):
    row = db.execute("SELECT enabled,revision FROM agenda_settings WHERE owner=?", (owner,)).fetchone()
    return (bool(row[0]), row[1]) if row else (True, 0)


def _advance(db, owner, enabled, revision):
    db.execute("""INSERT INTO agenda_settings VALUES(?,?,?) ON CONFLICT(owner)
                  DO UPDATE SET enabled=excluded.enabled,revision=excluded.revision""",
               (owner, int(enabled), revision + 1))


def _visible(db, scope):
    enabled, revision = _settings(db, scope.owner)
    entries = {}
    for record in db.execute("""SELECT id,conversation,source,data FROM agenda_entries
                               WHERE owner=? AND (conversation=? OR ?)""",
                             (scope.owner, scope.conversation, int(enabled))):
        entries[record["id"]] = dict(json.loads(record["data"]), id=record["id"],
                                      conversation=record["conversation"], source=record["source"])
    return enabled, revision, entries


def _view(rows, conversation):
    items = []
    for row in rows.values():
        local = row["conversation"] == conversation
        item = {k: row[k] for k in _PUBLIC}
        item.update(local=local, details=row.get("details", []))
        if local and row.get("source"):
            item["source"] = row["source"]
        items.append(item)
    return sorted(items, key=lambda row: (row["date"], row["start_time"], row["id"]))


def _save(db, scope, before, after, enabled, revision):
    if before == after:
        return
    for key in before.keys() - after.keys():
        db.execute("DELETE FROM agenda_entries WHERE owner=? AND id=?", (scope.owner, key))
    for key, row in after.items():
        if before.get(key) == row:
            continue
        record = {k: v for k, v in row.items() if k not in ("id", "source", "conversation")}
        db.execute("""INSERT INTO agenda_entries VALUES(?,?,?,?,?) ON CONFLICT(owner,id)
                      DO UPDATE SET source=excluded.source,data=excluded.data""",
                   (scope.owner, row["conversation"], key, row["source"], json.dumps(record, ensure_ascii=False)))
    _advance(db, scope.owner, enabled, revision)


def erase(db, owner, *, conversation=None, source=None):
    if conversation is not None:
        deleted = db.execute("DELETE FROM agenda_entries WHERE owner=? AND conversation=?", (owner, conversation))
    else:
        deleted = db.execute("DELETE FROM agenda_entries WHERE owner=? AND source=?", (owner, source))
    if deleted.rowcount:
        _advance(db, owner, *_settings(db, owner))


def _collision(rows, touched):
    days = {}
    for item in sorted(rows.values(), key=lambda r: r["start_time"]):
        by_day = days.setdefault(item["date"], [])
        for prior in by_day:
            if (item["id"] in touched or prior["id"] in touched) and prior["end_time"] > item["start_time"]:
                raise AgendaConflict(
                    f'{item["date"]} 的{prior["label"]}（{prior["start_time"]}–{prior["end_time"]}）'
                    f'与{item["label"]}（{item["start_time"]}–{item["end_time"]}）重叠。请先选择要调整的安排。')
        by_day.append(item)


def _fixed(rows, changes, conversation, source):
    if not isinstance(changes, list) or not 1 <= len(changes) <= 366:
        raise ValueError("请指定要新增、改期或取消的固定事项。")
    result, touched, notes = dict(rows), set(), []
    for index, raw in enumerate(changes):
        try:
            cmd = _Change.model_validate(raw)
        except ValidationError:
            raise ValueError("请提供事项、日期和准确的起止时间。") from None
        if cmd.action == "add":
            if cmd.id is not None or not all((cmd.date, cmd.start_time, cmd.end_time, cmd.label)):
                raise ValueError("新增固定事项需要名称、日期和起止时间。")
            # 同一轮预览和提交共享稳定编号。表单没有轮号，只提交一次。
            key = uuid5(NAMESPACE_URL, f"{source}/fixed/{index}").hex if source else uuid4().hex
            item = dict(id=key, kind="fixed", conversation=conversation)
        else:
            key = cmd.id
            if not key or key in touched or key not in rows or rows[key]["kind"] != "fixed":
                raise AgendaConflict("找不到这次固定事项，请刷新后选择具体日期。")
            item = dict(rows[key])
        touched.add(key)
        if cmd.action == "cancel":
            if any((cmd.date, cmd.start_time, cmd.end_time, cmd.label)):
                raise ValueError("取消时只需指定这一次固定事项。")
            del result[key]
            verb = "取消"
        elif cmd.action in ("add", "move"):
            changeset = cmd.model_dump(exclude_none=True, exclude={"id", "action"})
            if not changeset or bool(cmd.start_time) != bool(cmd.end_time):
                raise ValueError("请说明改到哪天或新的起止时间。")
            item.update(changeset)
            if item["start_time"] >= item["end_time"] or not item["label"].isprintable():
                raise ValueError("请填写单行名称和同一天内先后有序的时段。")
            # 改动别处的某次事项不迁移它的归属，也不附带另一段聊天的标识。
            item["source"] = source if conversation == item["conversation"] else ""
            result[key] = item
            verb = "添加" if cmd.action == "add" else "更新"
        notes.append(f'{verb} {item["date"]} {item["start_time"]}–{item["end_time"]} {item["label"]}')
    _collision(result, touched)
    return result, notes


def agenda_request(archive, scope, *, revision=None, enabled=None, changes=None):
    if not scope or not scope.owner:
        raise PermissionError
    with archive.connect() as db:
        db.execute("BEGIN" if revision is None else "BEGIN IMMEDIATE")
        sharing, current, rows = _visible(db, scope)
        if revision is not None and current != revision:
            raise AgendaConflict(_VERSION)
        if enabled is not None and sharing != enabled:
            _advance(db, scope.owner, enabled, current)
        if changes is not None:
            updated, _ = _fixed(rows, changes, scope.conversation, "")
            _save(db, scope, rows, updated, sharing, current)
        if revision is not None:
            sharing, current, rows = _visible(db, scope)
        return {"enabled": sharing, "revision": current, "entries": _view(rows, scope.conversation)}


def _inputs(rows, conversation, today):
    # 模型只收到当前或未来的时段，没有用户身份、聊天原文、菜品、诊断或旧版。
    return {k: {**{name: row[name] for name in _PUBLIC},
                "local": row["conversation"] == conversation}
            for k, row in rows.items() if row["date"] >= today.isoformat()}


def begin(archive, scope, today):
    with archive.connect() as db:
        db.execute("BEGIN")
        _, revision, rows = _visible(db, scope)
    return revision, _inputs(rows, scope.conversation, today)


def bind(state, archive, scope):
    revision, rows = begin(archive, scope, state.calendar_today)
    # 运行时快照不作为下轮输入。每轮重新按工作区的当前设置裁剪。
    state._agenda_rows = rows
    state.entry_profile.setdefault("agenda_revision", revision)


def inherit_temporary(parent, state):
    if "agenda_revision" not in state.entry_profile and getattr(parent, "_temporary_agenda", None):
        state._temporary_agenda = parent._temporary_agenda
        state._agenda_rows = _inputs(state._temporary_agenda, "", state.calendar_today)


def _active(state):
    return getattr(state, "_agenda_staged", getattr(state, "_agenda_rows", {}))


def agenda_dates(state):
    return sorted({row["date"] for row in _active(state).values()})


def agenda_context(state):
    # 入口只需定位可独立改期的固定事项。餐单、活动仅按已确定的规划日期交给后续专家。
    return [{name: row[name] for name in _PUBLIC}
            for row in sorted(_active(state).values(), key=lambda r: (r["date"], r["start_time"]))
            if row["kind"] == "fixed"]


def prepare_fixed(state, changes):
    """只准备经过总控授权的精确操作，真正生效与最终快照在同一事务。"""
    if state.terminal or state.eval_mode:
        raise ValueError("本次会话不能修改日程。")
    base = {k: dict(row, conversation="") for k, row in getattr(state, "_agenda_rows", {}).items()}
    result, notes = _fixed(base, changes, "", state.session_id)
    if any(row["date"] < state.calendar_today.isoformat() for row in result.values()):
        raise ValueError("这次安排的日期已过去，请确认日期。")
    state._agenda_staged = result
    state.entry_profile["agenda_changes"] = changes
    suffix = "已写入工作台" if "agenda_revision" in state.entry_profile else "仅本次临时会话有效，不保存"
    return f"固定日程（{suffix}）" + "，".join(notes[:4]) + (f"等 {len(notes)} 项。" if len(notes) > 4 else "。")


def discard_fixed(state):
    state.entry_profile.pop("agenda_changes", None)
    state.entry_profile.pop("fixed_receipt", None)
    if hasattr(state, "_agenda_staged"):
        del state._agenda_staged


def without_occupancy(profile):
    kept = [slot for slot in profile.fixed_schedule if not getattr(slot, "agenda_id", None)]
    return profile if len(kept) == len(profile.fixed_schedule) else profile.model_copy(update={"fixed_schedule": kept})


def occupied_profile(profile, rows, *, own_kinds=(), original=(), extra_dates=()):
    """只为当前规划窗口投影有日期的占用。排他占用不等于给另一位专家改表权。"""
    profile = without_occupancy(profile)
    if not rows and not original:
        return profile
    first = date.fromisoformat(profile.plan_start_date).toordinal()
    final = first + (profile.plan_days or 7)
    def identity(r):
        return r["date"], r["start_time"], r["end_time"], r["label"]
    # 这次输入可能既被抽取为时段，也被授权写入固定事项。只留下版本化的一份。
    bound = {identity(r) for r in (*original, *rows.values()) if r["kind"] == "fixed"}
    slots = [s for s in profile.fixed_schedule if (s.date, s.start_time, s.end_time, s.label) not in bound]
    for row in sorted(rows.values(), key=lambda r: (r["date"], r["start_time"])):
        if row["kind"] in own_kinds and row.get("local"):
            continue
        day = date.fromisoformat(row["date"])
        if first <= day.toordinal() < final or row["date"] in extra_dates:
            slots.append(ScheduleSlot(
                date=row["date"], day_of_week=_DAYS[day.weekday()], is_fixed=True, label=row["label"],
                start_time=row["start_time"], end_time=row["end_time"], agenda_id=row["id"]))
    return profile.model_copy(update={"fixed_schedule": slots}) if slots != profile.fixed_schedule else profile


def apply_occupancy(state):
    if not getattr(state, "_agenda_rows", None) and not _active(state):
        return
    state.profile_manager.profile = occupied_profile(state.profile, _active(state),
        own_kinds=("meal", "activity"), original=getattr(state, "_agenda_rows", {}).values(),
        extra_dates=getattr(state, "_agenda_dates", ()))


def _plans(meal, activity, meal_changes=None):
    """既有成果界面与日历同一口径。无餐次、留空、已记录和待核时段不排进日历。"""
    for day, menu in (meal.daily_plans.items() if meal else ()):
        for i, m in enumerate(menu.meals):
            slot = getattr(m, "meal_slot", None)
            if meal_changes is not None and (day, slot) not in meal_changes:
                continue
            label = _LABELS.get(slot) or (tuple(_LABELS.values())[i] if len(menu.meals) == 3 else "用餐")
            if (getattr(m, "meal_kind", "catalog") != "catalog" or not m.foods
                    or m.foods[0] in ("未安排餐位", "外部餐食（详情未知）")
                    or getattr(m, "pending_time", None) or getattr(m, "recorded", False)
                    or any(slot in group.get("meal_slots", []) for group in getattr(menu, "payment_groups", []))):
                continue
            details = [(getattr(m, "serving", None) or {}).get("order") or "、".join(m.foods)]
            if m.meal_kcal is not None:
                details.append(f"约 {m.meal_kcal:g} 千卡")
            if m.cost_rmb is not None:
                details.append(f"约 {m.cost_rmb:g} 元")
            yield dict(kind="meal", label=label, date=day, start_time=m.start_time, end_time=m.end_time,
                       details=details)
    if not activity:
        return
    done = {(item.get("date"), item.get("replaces_start_time")) for item in getattr(activity, "activity_log", [])}
    for item in activity.exercise_sessions:
        if item.is_fixed or item.end_day_of_week or getattr(item, "pending_time", None):
            continue
        days = [d for d in activity.daily_totals if _DAYS[date.fromisoformat(d).weekday()] == item.day_of_week]
        day = item.date or (days[0] if len(days) == 1 else None)
        if day not in days or (day, item.start_time) in done:
            continue
        details = [] if item.exercise_kcal is None else [f"预计消耗 {item.exercise_kcal:g} 千卡"]
        yield dict(kind="activity", label=item.label, date=day, start_time=item.start_time,
                   end_time=item.end_time, details=details)


def clear(archive, scope, revision):
    with archive.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if _settings(db, scope.owner)[1] != revision:
            raise AgendaConflict(_VERSION)
        db.execute("DELETE FROM agenda_entries WHERE owner=?", (scope.owner,))
        _advance(db, scope.owner, True, revision)
    return {"enabled": True, "revision": revision + 1, "entries": []}


def _publish(db, scope, source, revision, *, changes=None, meal=None, activity=None,
             hold_activity=False, retire=(), meal_changes=None):
    incoming = list(_plans(meal, activity, meal_changes))
    if not (incoming or changes or hold_activity or retire):
        return
    sharing, current, rows = _visible(db, scope)
    if current != revision:
        raise AgendaConflict(_VERSION)
    updated = dict(rows)
    meal_slots = {(r["date"], r["label"]) for r in incoming if r["kind"] == "meal"}
    activity_days = {r["date"] for r in incoming if r["kind"] == "activity"}
    for key, row in rows.items():
        if row["kind"] == "fixed":
            continue
        same_meal = row["kind"] == "meal" and (row["date"], row["label"]) in meal_slots
        if row["conversation"] != scope.conversation:
            if same_meal:
                raise AgendaConflict(f'{row["date"]} 的{row["label"]}已在另一段对话中排好。请回原对话调整。')
            continue
        if (same_meal or row["source"] in retire
                or row["kind"] == "activity" and (hold_activity or row["date"] in activity_days)):
            del updated[key]
    if changes:
        updated, _ = _fixed(updated, changes, scope.conversation, source)
    touched = set()
    for item in incoming:
        key = uuid4().hex
        updated[key] = dict(item, id=key, conversation=scope.conversation, source=source)
        touched.add(key)
    _collision(updated, touched)
    _save(db, scope, rows, updated, sharing, current)


def publish_team(db, scope, state, plan):
    entry = state.entry_profile
    changes = entry.get("agenda_changes")
    meal = plan.meal_plan if state.published_menu_id else None
    activity = plan.exercise_and_schedule if state.published_activity_basis else None
    pause = bool(getattr(plan, "exercise_stop", None) or entry.get("hold_activity")
                 or state.exercise_reassessment_required)
    retire = set()
    if state.follow_up and (entry.get("calendar_hold") or entry.get("redated_menu")):
        retire.update(row.get("session_id") for row in (
            state.follow_up.meal_basis, state.follow_up.activity_basis) if row)
    if (entry.get("team_scope") or {}).get("ask_only") is True:
        meal = activity = None
    try:
        if state.follow_up and (changes or meal or activity):
            # 旧页面可以追问和回看，但已被新决定取代的分支不能凭最新版本号重新写入。
            earlier = db.execute("""SELECT key FROM turns WHERE owner=? AND conversation=?
                                  AND key<>? ORDER BY created DESC, rowid DESC LIMIT 1""",
                                 (scope.owner, scope.conversation, state.session_id)).fetchone()
            if earlier and earlier["key"] != getattr(state, "_agenda_parent", state.follow_up.parent_session_id):
                raise AgendaConflict(_VERSION)
        _publish(db, scope, state.session_id, entry.get("agenda_revision"), changes=changes, meal=meal,
                 activity=activity, hold_activity=pause, retire=retire)
    except AgendaConflict as exc:
        # 不把落后于用户决定的版本当作新成果。专业讨论仍可回看。
        if not (changes or meal or activity):
            return
        discard_fixed(state)
        state.published_menu_id = state.published_activity_basis = None
        plan.meal_plan = plan.exercise_and_schedule = None
        plan.summary_markdown = "本轮安排未写入工作台。" + str(exc)
        plan.reply_source = "checked_summary"
        for field in ("fixed_receipt", "service_offer", "prior_plan_session_id"):
            if plan.model_extra:
                plan.model_extra.pop(field, None)
        for event in state.events:
            if event.type == "plan_updated":
                event.payload = plan


def publish_single(db, scope, source, revision, artifact, pause):
    from core.schemas import FitnessArtifact, NutritionArtifact
    audit = getattr(artifact, "planning_audit", None) or {}
    committing = (not audit.get("retained_from") and not audit.get("uncommitted_constraint_update")
                  and audit.get("turn_outcome") != "answer_only" and audit.get("reason") != "consultation")
    # 全窗口完整性不代表本轮交付。单餐也可独立核验，只同步工具确认的净变更。
    meal = (artifact if isinstance(artifact, NutritionArtifact) and committing
            and audit.get("turn_outcome") in (None, "revised")
            and audit.get("delivery_verified") is True and audit.get("publishable") is True
            and audit.get("validation_status") in ("passed", "incomplete", "unverified") else None)
    meal_changes = {(r["date"], r["meal_slot"]) for r in audit.get("changed_meals", [])} if meal else set()
    activity = (artifact if isinstance(artifact, FitnessArtifact) and committing
                and audit.get("mode") == "model_tool_loop" and not pause else None)
    _publish(db, scope, source, revision, meal=meal, meal_changes=meal_changes, activity=activity, hold_activity=pause)


def complete_temporary(state):
    if state.entry_profile.get("agenda_changes") and "agenda_revision" not in state.entry_profile:
        state._temporary_agenda, _ = _fixed(getattr(state, "_temporary_agenda", {}),
                                          state.entry_profile["agenda_changes"], "", state.session_id)


def temporary_rows(state):
    return _view(getattr(state, "_temporary_agenda", {}), "")
