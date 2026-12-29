"""本机长期档案。历史与档案独立删除，服务器和当前请求须同时授权。"""
from __future__ import annotations

from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
import logging
from sqlite3 import Error as StorageError
from typing import Callable
from uuid import uuid4

from pydantic import TypeAdapter, ValidationError

from core.local_archive import LocalArchive, LocalSessionStore, RequestScope
from core.memory_notes import (
    Note, NoteInput, Source, apply_proposals, apply_report_notes, catalog, current_report_keys, make_note, project, prompt_for,
)
from tools.report_text import contains_identifier, parse_confirmed_row

# 只有同源 HTTP 边界按请求设置。后台工作线程拿到的是受限的一轮句柄。
requested: ContextVar[str] = ContextVar("vita_memory_request", default="")
_notes = TypeAdapter(list[Note])
logger = logging.getLogger(__name__)


class Changed(Exception):
    """其他页面在本次读取后改过档案。必须重新读取，不能直接覆盖。"""


@dataclass
class Page:
    enabled: bool = False
    revision: str = ""
    notes: list[Note] = field(default_factory=list)

    def find(self, key: str) -> Note:
        for note in self.notes:
            if note.id == key:
                return note
        raise LookupError


class MemoryBook:
    """沿用 LocalArchive 的每次请求独立连接、事务、secure_delete 和工作区命名空间。"""

    def __init__(self, archive: LocalArchive):
        self.archive = archive
        with archive.connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS personal_memory (
                owner TEXT PRIMARY KEY, enabled INTEGER NOT NULL, revision TEXT NOT NULL, notes BLOB NOT NULL
            )""")

    @staticmethod
    def _read(db, owner: str) -> Page:
        if not owner:
            raise LookupError
        row = db.execute("SELECT * FROM personal_memory WHERE owner=?", (owner,)).fetchone()
        return Page(bool(row["enabled"]), row["revision"], _notes.validate_json(row["notes"])) if row else Page()

    def read(self, owner: str) -> Page:
        with self.archive.connect() as db:
            return self._read(db, owner)

    def active(self, owner: str, revision: str) -> bool:
        with self.archive.connect() as db:
            return db.execute("""SELECT 1 FROM personal_memory
                                 WHERE owner=? AND enabled=1 AND revision=?""", (owner, revision)).fetchone() is not None

    def change(self, owner: str, revision: str, update: Callable[[Page], None]) -> Page:
        with self.archive.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            page = self._read(db, owner)
            if page.revision != revision:
                raise Changed
            update(page)
            page.revision = uuid4().hex
            db.execute("""INSERT INTO personal_memory(owner,enabled,revision,notes) VALUES(?,?,?,?)
                          ON CONFLICT(owner) DO UPDATE SET enabled=excluded.enabled,
                          revision=excluded.revision,notes=excluded.notes""",
                       (owner, int(page.enabled), page.revision, _notes.dump_json(page.notes)))
            return page

    def clear(self, owner: str) -> None:
        # 清除后再开启也会生成全新的版本号，不能接受清除前开始的任务。
        with self.archive.connect() as db:
            db.execute("DELETE FROM personal_memory WHERE owner=?", (owner,))

    def view(self, owner: str, page: Page, today: date) -> dict:
        origins = {row["conversation"]: row["title"] for row in self.archive.list(owner)} if page.notes else {}
        entries = []
        for note in reversed(page.notes):
            record = note.model_dump(exclude={"fields", "conversation", "topic"}, exclude_none=True)
            if note.conversation and note.conversation in origins:
                record["origin"] = origins[note.conversation]
                record["conversation"] = note.conversation
            record["state"] = note.status(today)
            entries.append(record)
        return dict(enabled=page.enabled, revision=page.revision, entries=entries, today=today.isoformat())

    def begin(self, scope: RequestScope, source: Source, today: date) -> MemoryTurn | None:
        if not requested.get() or not scope.owner:
            return None
        try:
            page = self.read(scope.owner)
        except (StorageError, ValidationError):
            logger.warning("暂时无法读取长期档案，继续处理本次消息")
            return None
        if not page.enabled:
            return None
        return MemoryTurn(self, scope, source, today, page)


def edit(page: Page, draft: NoteInput, today: date, key: str | None = None) -> None:
    if not page.enabled:
        raise ValueError("开启长期档案后可以添加和更正")
    if contains_identifier(draft.quote):
        raise ValueError("请去掉身份信息")
    old = page.find(key) if key else None
    if old and old.source == "report" and parse_confirmed_row(old.quote):
        parsed = parse_confirmed_row(draft.quote)
        if (not parsed or parsed["date"] != (draft.observed_on or "")
                or draft.kind != "measurement" or draft.scope != "measurement"):
            raise ValueError("报告项目应与记录日期一致")
        if not parsed["date"] or not parsed["unit"]:
            draft = draft.model_copy(update={"certainty": "uncertain"})
    item = make_note(draft, today, datetime.now().astimezone().isoformat(), "manual")
    if old:
        # 明确更正替换旧内容，保留来源指针和更正时刻，不把旧数值另存成可恢复的摘要。
        item.id, item.changed, item.corrected_on = old.id, "correction", today.isoformat()
        item.source, item.conversation = old.source, old.conversation
        item.recorded_at, item.recorded_on = old.recorded_at, old.recorded_on
        item.exception_of = old.exception_of if item.scope == "today" else None
        page.notes.remove(old)
    elif item.scope == "today":
        item.changed = "exception"
    elif item.scope == "measurement":
        item.changed = "measurement"
    page.notes.append(item)


def acknowledge(page: Page, key: str, today: date, action: str) -> None:
    item = page.find(key)
    if (not page.enabled or item.closed or not item.remind_on
            or action != "dismiss" and item.remind_on > today.isoformat()):
        raise Changed
    if action == "shown":
        if item.reminded_on:
            raise Changed
        item.reminded_on = today.isoformat()
    elif action == "later":
        item.remind_on, item.reminded_on = (today + timedelta(days=2)).isoformat(), None
    elif action == "dismiss":
        item.remind_on, item.reminded_on = None, None
    else:
        raise ValueError("无法识别本次操作")


class MemoryTurn:
    """提议只在请求内暂存。每次读取、注入、提交都核对最初授权和版本。"""

    def __init__(self, book: MemoryBook, scope: RequestScope, source: Source, today: date, page: Page):
        self.book, self.scope, self.source, self.today = book, scope, source, today
        self.page = page
        self._initial = deepcopy(page.notes)
        self._index: list[Note] = []
        self._selected: dict[str, set[str]] = {}
        self._allowed: dict[str, str] = {}
        self._report_keys: set[tuple[str, str]] = set()

    def allow(self, raw: str, source_text: str | None = None) -> None:
        if raw in self._allowed:
            return
        self._allowed[raw] = raw if source_text is None else source_text
        # 只处理本次提交的原始报告区块，不从助手题干、拼接的澄清文本或历史重建授权。
        if source_text is None and self.active():
            self._report_keys.update(current_report_keys(raw))
            apply_report_notes(self.page.notes, raw, self.today, datetime.now().astimezone().isoformat(),
                               self.scope.conversation)

    def active(self) -> bool:
        try:
            return self.book.active(self.scope.owner, self.page.revision)
        except StorageError:
            return False

    def prompt(self) -> str:
        if not self.active():
            return ""
        self._index = catalog(self.page.notes, self.today)
        return prompt_for(self._index, self.today, self.source)

    def accept(self, raw: str, candidates, profile) -> None:
        # 题干来自助手，澄清时必须只在用户答案内匹配。不读历史、旧计划、旧档案引用。
        source = self._allowed.get(raw)
        if source is None or raw != profile.raw_text or not self.active():
            self._selected = {}
            return
        self._selected = apply_proposals(self.page.notes, self._index, candidates, source, profile,
                                         self.today, datetime.now().astimezone().isoformat(),
                                         self.source, self.scope.conversation)

    def hints(self, expert) -> dict:
        if not self._selected or not self.active():
            return {}
        role = getattr(expert, "value", expert)
        if self.source != "team" and self.source != role:
            return {}
        return project(self.page.notes, self._selected, role, self.today, self._report_keys)

    def commit(self) -> bool:
        if self.page.notes == self._initial:
            return False

        def apply(page: Page) -> None:
            if not page.enabled:
                raise Changed
            page.notes = self.page.notes

        try:
            self.page = self.book.change(self.scope.owner, self.page.revision, apply)
        except (Changed, StorageError, ValidationError):
            logger.warning("长期档案已变更或暂不可写，跳过旧轮写入")
            return False
        self._initial = deepcopy(self.page.notes)
        return True


class MemorySessionStore(LocalSessionStore):
    """只给明确申请的本机群聊附加本轮句柄。句柄不在 SessionState 数据字段中，不进快照。"""

    def __init__(self, archive, **options):
        super().__init__(archive, **options)
        self.memory = MemoryBook(archive)

    def create(self, profile, *, use_memory: bool, **options):
        state = super().create(profile, use_memory=False, **options)
        scope = self.scopes.get(state.session_id)
        if (scope and not state.eval_mode and not profile.user_id
                and (use_memory or requested.get() == "follow-up")):
            turn = self.memory.begin(scope, "team", state.calendar_today)
            if turn:
                turn.allow(profile.raw_text)
                state._memory = turn
                state.use_memory = True
        return state

    def resolve_clarification(self, state, answers, skip):
        super().resolve_clarification(state, answers, skip)
        turn = getattr(state, "_memory", None)
        if turn and answers and not skip and requested.get():
            text = "；".join(f"{q}：{a}" for q, a in answers.items())
            turn.allow(text, "\n".join(answers.values()))

    def complete(self, state, plan, *, reason):
        turn = getattr(state, "_memory", None)
        super().complete(state, plan, reason=reason)
        # 日程与会话已完成同一事务，长期档案仍按自己的同意和版本独立提交。
        if turn:
            turn.commit()

    def _save(self, state):
        super()._save(state)
        turn = getattr(state, "_memory", None)
        if not turn:
            return
        if state.status == "waiting_clarification":
            turn.commit()
        if state.terminal:
            del state._memory
        elif requested.get() == "condition" and state.pending_conditions:
            turn.allow(state.pending_conditions[-1].update.new_condition_text)
