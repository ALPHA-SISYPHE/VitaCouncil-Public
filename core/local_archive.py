"""设备本机的普通会话档案。只存服务端生成的 JSON，不执行或反序列化客户端状态。"""
from __future__ import annotations

from contextlib import ExitStack, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
import json
import re
import sqlite3
import threading
import time
from typing import Iterator, get_type_hints
import zlib

from pydantic import create_model

from core import agenda
from core.service import _USER_STOP
from core.session import InvalidSessionState, SessionNotFound, SessionState, SessionStore

# 早期索引把首问压成单行后只保留 42 字，此时已经不能用完整报告解析器识别。
# 只处理校对区块的标志，保留普通问题、用户备注和正文中原样可回看的内容。
_REPORT_TITLE = re.compile(
    r"体检报告（(?:已核对|更正|撤回)）\s*·\s*(?:原)?项目"
    r"|·\s*(?:原)?项目\s+[^｜\r\n]{1,64}｜(?:原)?日期\s"
)
# 自由输入中的检验读数也会出现在首问。历史列表仅做隐私遮挡，既不判定指标含义，
# 也不将旧读数写回或从标题提取健康事实。对旧索引只在读取时遮挡。
_CONCENTRATION = re.compile(
    r"\d(?:[.,]\d+)?\s*(?:[μµumn]?mol|[μµumn]?g)\s*[/／]\s*(?:d?l|ml|升)(?![a-z])"
    r"|\d\s*(?:毫摩尔|微摩尔|毫克|微克)\s*(?:每|[/／])\s*(?:分升|毫升|升)", re.I
)


def _safe_title(title: str) -> str:
    return "体检报告解读" if _REPORT_TITLE.search(title) or _CONCENTRATION.search(title) else title


@dataclass(frozen=True)
class RequestScope:
    owner: str
    conversation: str


# 仅由 HTTP 入口设置。后台工作线程用已登记的会话归属，不依赖 request 生命周期。
current_scope: ContextVar[RequestScope | None] = ContextVar("vita_local_request", default=None)


def scope_for(token: str, conversation: str) -> RequestScope:
    return RequestScope(sha256(token.encode("ascii")).hexdigest() if token else "", conversation)


# 引擎维护状态，LangGraph 只推进本轮。锁、线程、计时器和正在运行的工具都不能恢复。
_state_fields = {k: (t, ...) for k, t in get_type_hints(SessionState).items()
                 if k not in {"finished", "expert_activity", "clarification_timer"}}
_SavedTurn = create_model("_SavedTurn", **_state_fields)


def encode_turn(state: SessionState) -> bytes:
    return _SavedTurn.model_construct(**{k: getattr(state, k) for k in _state_fields}).model_dump_json().encode()


def decode_turn(body: bytes) -> SessionState:
    values = dict(_SavedTurn.model_validate_json(body))
    entry = values.pop("entry_profile")
    state = SessionState(**values)
    state.entry_profile = entry
    if state.terminal:
        state.finished.set()
    return state


def _team_safety(stop, reassess, alerts, source) -> tuple[bool, bool]:
    # 代问也有即时提醒。只有已采纳的停练结果或引擎确认的本人复评要求，才显示运动暂停。
    # 一般改期的 activity_paused 只是暂时隐藏待核对的候选，不是停练结论。
    return bool(stop or reassess), bool(alerts or reassess or source == "safety")


def _intake_incomplete(status, source, logs) -> bool:
    """图已收尾不代表接待成功。沿用服务端决策回执，不从正文猜测故障类型。"""
    if status != "completed" or source != "checked_summary" or not logs:
        return False
    last = logs[-1]
    decision = last.get("coordination") if isinstance(last, dict) else getattr(last, "coordination", None)
    return (decision or {}).get("adoption") == "rejected" and not any(
        step.get("target_expert") if isinstance(step, dict) else step.target_expert for step in logs)


def expert_safety(kind: str, audit: dict, emergency_proof: bool) -> tuple[bool, bool]:
    """单聊只索引当前结果和已核实的既往本人紧急提醒，不转存病情或提示正文。"""
    held = emergency_proof or audit.get("pause_reason") == "prior_self_emergency"
    red_flag = audit.get("reason") == "red_flag"
    paused = kind == "fitness_schedule" and (held or red_flag or audit.get("reason") == "follow_up_paused")
    return paused, held or red_flag or audit.get("mode") == "safety_check" or audit.get("pending_emergency") is True


class LocalArchive:
    """单进程本地部署。事务更新索引与正文，临时对话不创建任何行。"""

    def __init__(self, path: Path):
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = path
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS turns(
                    key TEXT PRIMARY KEY, owner TEXT NOT NULL, conversation TEXT NOT NULL,
                    kind TEXT NOT NULL, parent TEXT, initial_turn TEXT,
                    created INTEGER NOT NULL, updated INTEGER NOT NULL, status TEXT NOT NULL,
                    title TEXT NOT NULL, pinned INTEGER NOT NULL DEFAULT 0, data BLOB NOT NULL
                );
                CREATE INDEX IF NOT EXISTS timeline ON turns(owner,conversation,created);
                CREATE INDEX IF NOT EXISTS receipts ON turns(owner,initial_turn);
                CREATE INDEX IF NOT EXISTS lineage ON turns(parent);
            """)
            agenda.install(db)
            columns = {row["name"] for row in db.execute("PRAGMA table_info(turns)")}
            if not {"planned", "latest_turn", "exercise_paused", "safety_notice",
                    "user_stopped", "intake_incomplete"}.issubset(columns):
                # 只迁移本机索引。原文、产物、回执以及更新时间都不改写。
                db.execute("BEGIN IMMEDIATE")
                if "planned" not in columns:
                    db.execute("ALTER TABLE turns ADD COLUMN planned INTEGER NOT NULL DEFAULT 0")
                if "latest_turn" not in columns:
                    db.execute("ALTER TABLE turns ADD COLUMN latest_turn TEXT")
                if "exercise_paused" not in columns:
                    db.execute("ALTER TABLE turns ADD COLUMN exercise_paused INTEGER NOT NULL DEFAULT 0")
                if "safety_notice" not in columns:
                    db.execute("ALTER TABLE turns ADD COLUMN safety_notice INTEGER NOT NULL DEFAULT 0")
                if "user_stopped" not in columns:
                    db.execute("ALTER TABLE turns ADD COLUMN user_stopped INTEGER NOT NULL DEFAULT 0")
                if "intake_incomplete" not in columns:
                    db.execute("ALTER TABLE turns ADD COLUMN intake_incomplete INTEGER NOT NULL DEFAULT 0")
                for row in db.execute("SELECT key,kind,data FROM turns"):
                    saved = json.loads(zlib.decompress(row["data"]))
                    plan = saved.get("final_plan") or {}
                    conversation = saved.get("conversation") or {}
                    prev = conversation.get("previous") or {}
                    artifact = prev.get("structured_artifact") or {}
                    meal = (plan.get("meal_plan") or {}) if row["kind"] == "team" else artifact
                    action = (plan.get("exercise_and_schedule") or {}) if row["kind"] == "team" else artifact
                    audit = meal.get("planning_audit") or {}
                    planned = bool(plan.get("prior_plan_session_id") or action.get("exercise_sessions") or action.get("activity_log") or (
                        audit.get("validation_status") != "needs_revision"
                        and any(d.get("meals") for d in (meal.get("daily_plans") or {}).values())))
                    if row["kind"] == "team":
                        prior = saved.get("follow_up") or {}
                        reassess = (saved.get("self_immediate_alert") is True
                                    or prior.get("exercise_reassessment_required") is True)
                        paused, notice = _team_safety(plan.get("exercise_stop"), reassess,
                                                      saved.get("immediate_alerts"), plan.get("reply_source"))
                    else:
                        paused, notice = expert_safety(row["kind"], artifact.get("assessment_metadata") or audit,
                                                       bool(conversation.get("emergency_proof")))
                    stopped = saved.get("status") == "failed" and saved.get("stop_reason") == _USER_STOP
                    incomplete = row["kind"] == "team" and _intake_incomplete(
                        saved.get("status"), plan.get("reply_source"), saved.get("dispatch_logs"))
                    db.execute("""UPDATE turns SET planned=?,latest_turn=?,exercise_paused=?,
                               safety_notice=?,user_stopped=?,intake_incomplete=? WHERE key=?""",
                               (planned, saved.get("last_turn"), paused, notice, stopped, incomplete, row["key"]))
            db.execute("CREATE INDEX IF NOT EXISTS recent ON turns(owner,kind,latest_turn)")
            # 只修复标题列，不重写压缩正文或更改更新时间，重复启动也安全。
            db.create_function("safe_title", 1, _safe_title)
            db.execute("""UPDATE turns SET title=safe_title(title)
                          WHERE title LIKE '%·%项目%' AND title<>safe_title(title)""")

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, timeout=10.0)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA secure_delete=ON")
            with db:
                yield db
        finally:
            db.close()

    @contextmanager
    def writer(self):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    def put(self, scope: RequestScope, key: str, kind: str, title: str, status: str, body: bytes,
            *, parent: str | None = None, initial: str | None = None, planned: bool = False, transaction=None,
            latest_turn: str | None = None, exercise_paused: bool = False,
            safety_notice: bool = False, user_stopped: bool = False, intake_incomplete: bool = False) -> None:
        if not scope.owner:
            return
        now = time.time_ns() // 1_000_000
        data = zlib.compress(body, level=1)
        with (nullcontext(transaction) if transaction is not None else self.writer()) as db:
            # 标题和置顶只在用户显式修改时变更。新轮使用对话的原标题。
            previous = db.execute("SELECT title,pinned FROM turns WHERE owner=? AND conversation=? LIMIT 1",
                                  (scope.owner, scope.conversation)).fetchone()
            db.execute("""
                INSERT INTO turns(key,owner,conversation,kind,parent,initial_turn,created,updated,
                                  status,title,pinned,data,planned,latest_turn,exercise_paused,safety_notice,user_stopped,
                                  intake_incomplete)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(key) DO UPDATE SET updated=excluded.updated,status=excluded.status,
                    data=excluded.data,planned=excluded.planned,latest_turn=excluded.latest_turn,
                    exercise_paused=excluded.exercise_paused,safety_notice=excluded.safety_notice,
                    user_stopped=excluded.user_stopped,intake_incomplete=excluded.intake_incomplete
                WHERE turns.owner=excluded.owner AND turns.conversation=excluded.conversation
            """, (key, scope.owner, scope.conversation, kind, parent, initial, now, now, status,
                  previous["title"] if previous else " ".join(_safe_title(title).split())[:42] or "新对话",
                  previous["pinned"] if previous else 0, data, int(planned), latest_turn, int(exercise_paused),
                  int(safety_notice), int(user_stopped), int(intake_incomplete)))

    def latest_keys(self, owner: str, kind: str, turn: str) -> set[str]:
        with self.connect() as db:
            return {row["key"] for row in db.execute(
                "SELECT key FROM turns WHERE owner=? AND kind=? AND latest_turn=?", (owner, kind, turn))}

    def get(self, key: str, owner: str | None = None):
        with self.connect() as db:
            row = db.execute("SELECT * FROM turns WHERE key=? AND (? IS NULL OR owner=?)",
                             (key, owner, owner)).fetchone()
        if row is None:
            return None
        return dict(row) | {"data": zlib.decompress(row["data"])}

    def initial_key(self, owner: str, kind: str, turn: str) -> str | None:
        with self.connect() as db:
            row = db.execute("SELECT key FROM turns WHERE owner=? AND kind=? AND initial_turn=?",
                             (owner, kind, turn)).fetchone()
            return row["key"] if row else None

    def list(self, owner: str, conv: str | None = None) -> list[dict]:
        with self.connect() as db:
            query = """SELECT key,conversation,kind,created,updated,status,title,pinned,parent,planned,
                              exercise_paused,safety_notice,user_stopped,intake_incomplete
                       FROM turns WHERE owner=?"""
            params = (owner,)
            if conv is not None:
                query += " AND conversation=?"
                params = (owner, conv)
            rows = db.execute(query + " ORDER BY created, rowid", params)
            return [dict(row) | {"title": _safe_title(row["title"])} for row in rows]

    def earlier_bodies(self, owner: str, conv: str, keys: list[str]) -> Iterator[tuple[str, bytes]]:
        """旧轮逐个读取，复用连接，不把完整的多轮产物留在活动会话仓库。"""
        if not keys:
            return
        with self.connect() as db:
            for key in keys:
                row = db.execute("""SELECT data FROM turns
                    WHERE key=? AND owner=? AND conversation=? AND kind='team'
                    AND status IN ('completed', 'failed')""", (key, owner, conv)).fetchone()
                if not row:
                    raise SessionNotFound(key)
                yield key, zlib.decompress(row["data"])

    def annotate(self, owner: str, conv: str, title: str | None, pinned: bool | None) -> bool:
        with self.connect() as db:
            return db.execute("""
                UPDATE turns SET title=coalesce(?,title), pinned=coalesce(?,pinned)
                WHERE owner=? AND conversation=?
            """, (_safe_title(title) if title is not None else None, pinned, owner, conv)).rowcount > 0

    def has_other_child(self, parent: str, removed: list[str]) -> bool:
        with self.connect() as db:
            return any(row["key"] not in removed for row in db.execute(
                "SELECT key FROM turns WHERE parent=?", (parent,)))

    def delete_conversation(self, scope: RequestScope) -> bool:
        with self.writer() as db:
            deleted = db.execute("DELETE FROM turns WHERE owner=? AND conversation=?",
                                 (scope.owner, scope.conversation)).rowcount > 0
            if deleted:
                agenda.erase(db, scope.owner, conversation=scope.conversation)
            return deleted

    def delete(self, *keys: str):
        with self.writer() as db:
            for key in keys:
                row = db.execute("SELECT owner,conversation FROM turns WHERE key=?", (key,)).fetchone()
                if row:
                    agenda.erase(db, row["owner"], source=key)
                    db.execute("DELETE FROM turns WHERE key=?", (key,))
                    if not db.execute("SELECT 1 FROM turns WHERE owner=? AND conversation=? LIMIT 1",
                                      (row["owner"], row["conversation"])).fetchone():
                        agenda.erase(db, row["owner"], conversation=row["conversation"])


class LocalSessionStore(SessionStore):
    def __init__(self, archive: LocalArchive, **options):
        super().__init__(**options)
        self.archive = archive
        self.scopes: dict[str, RequestScope] = {}
        self._saved: dict[str, bytes] = {}

    def create(self, *args, **kwargs):
        state = super().create(*args, **kwargs)
        scope = current_scope.get()
        if scope and scope.owner and not state.eval_mode:
            self.scopes[state.session_id] = RequestScope(scope.owner, scope.conversation or state.session_id)
            agenda.bind(state, self.archive, self.scopes[state.session_id])
        return state

    def complete(self, state, plan, *, reason):
        scope = self.scopes.get(state.session_id)
        if not scope:
            return super().complete(state, plan, reason=reason)
        # 已持有本轮锁。先验证版本再提交日程与对话，以免只有聊天声称保存成功。
        with self.archive.writer() as db:
            agenda.publish_team(db, scope, state, plan)
            state._completion_db = db
            try:
                super().complete(state, plan, reason=reason)
            finally:
                del state._completion_db

    def checkpoint(self, state: SessionState):
        # 首次提交有可能发生在会话锁外，不能把刚刚删除的旧对象重新写回。
        lock = self._locks.get(state.session_id)
        if lock is None:
            return
        with lock:
            if self._sessions.get(state.session_id) is state:
                self._save(state)

    def _save(self, state: SessionState):
        scope = self.scopes.get(state.session_id)
        if not scope:
            return
        parent = state.follow_up.parent_session_id if state.follow_up else None
        if parent and parent in self.scopes and scope != self.scopes[parent]:
            scope = self.scopes[state.session_id] = self.scopes[parent]
            agenda.bind(state, self.archive, scope)
        plan = state.final_plan
        planned = bool(plan and (getattr(plan, "prior_plan_session_id", None)
                                 or plan.meal_plan and any(d.meals for d in plan.meal_plan.daily_plans.values())
                                 or plan.exercise_and_schedule and (plan.exercise_and_schedule.exercise_sessions
                                      or getattr(plan.exercise_and_schedule, "activity_log", None))))
        paused, notice = _team_safety(getattr(plan, "exercise_stop", None) or state.entry_profile.get("hold_activity"),
                                      state.exercise_reassessment_required,
                                      state.immediate_alerts, getattr(plan, "reply_source", None))
        body = encode_turn(state)
        # 相同状态的重复检查点不再压缩、改写 SQLite 或变更列表时间。
        # 锁、计时器和专家实时进度不参加比较。
        digest = sha256(body).digest()
        if self._saved.get(state.session_id) == digest:
            return
        self.archive.put(scope, state.session_id, "team", state.profile.raw_text,
                         state.status, body, parent=parent, planned=planned or bool(state.entry_profile.get("agenda_changes")),
                         transaction=getattr(state, "_completion_db", None),
                         exercise_paused=paused, safety_notice=notice,
                         intake_incomplete=_intake_incomplete(state.status, getattr(plan, "reply_source", None),
                                                              state.dispatch_logs),
                         user_stopped=state.status == "failed" and state.stop_reason == _USER_STOP)
        self._saved[state.session_id] = digest

    def lock(self, session_id: str):
        request = current_scope.get()
        if session_id not in self._locks:
            with self._guard:
                if session_id not in self._locks:
                    row = self.archive.get(session_id, request.owner if request else None)
                    if not row or row["kind"] != "team":
                        raise SessionNotFound(session_id)
                    state = decode_turn(row["data"])
                    self._sessions[session_id] = state
                    self._saved[session_id] = sha256(row["data"]).digest()
                    self.scopes[session_id] = RequestScope(row["owner"], row["conversation"])
                    self._locks[session_id] = threading.RLock()
                    if not state.terminal:
                        agenda.bind(state, self.archive, self.scopes[session_id])
                    # 恢复从不调用模型。中断的工作可在原对话继续，不能把候选当成已发布计划。
                    if state.status == "running":
                        from core.schemas import SessionError
                        message = "本机服务重启，本轮已停止。可以继续提问，不会自动重发。"
                        self.append(state, "error", SessionError(message=message))
                        self.fail(state, message)
        scope = self.scopes.get(session_id)
        if request and request.owner != (scope.owner if scope else ""):
            raise SessionNotFound(session_id)
        return super().lock(session_id)

    def has_dependants(self, key: str, removed: list[str]) -> bool:
        return super().has_dependants(key, removed) or self.archive.has_other_child(key, removed)

    def forget_conversation(self, scope: RequestScope) -> bool:
        """历史页删除整个对话的所有分支。原按单轮删除的入口仍保留兄弟分支。"""
        with self._guard, ExitStack() as locks:
            keys = {key for key in self._sessions if self.scopes.get(key) == scope}
            for key in keys:
                # 新建追问持有父轮锁时也会取 _guard，不能在此等待相反方向的锁。
                lock = self._locks[key]
                if not lock.acquire(blocking=False):
                    raise InvalidSessionState("对话正在处理中，请稍后删除")
                locks.callback(lock.release)
                if self._sessions[key].status == "running":
                    raise InvalidSessionState("本轮会诊仍在运行，请在结束后删除")
            # 已关联父轮但新请求还没写下第一个检查点时，也不能留下孤立分支。
            if any(s.follow_up and s.follow_up.parent_session_id in keys and s.session_id not in keys
                   for s in self._sessions.values()):
                raise InvalidSessionState("新追问正在处理中，请稍后删除")
            if not self.archive.delete_conversation(scope):
                return False
            for key in keys:
                state = self._sessions.pop(key)
                if state.clarification_timer:
                    state.clarification_timer.cancel()
                    state.clarification_timer = None
                state.finished.set()
                del self._locks[key], self.scopes[key]
                self._saved.pop(key, None)
            return True

    def forget(self, session_id: str) -> list[str]:
        removed = super().forget(session_id)
        self.archive.delete(*removed)
        for key in removed:
            self.scopes.pop(key, None)
            self._saved.pop(key, None)
        return removed
