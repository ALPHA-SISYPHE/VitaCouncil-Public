"""自愿开启的个人档案 API，仅挂在带本机历史存储的应用上。"""
from __future__ import annotations

from sqlite3 import Error as StorageError
from typing import Annotated, Literal

from fastapi import APIRouter, FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from core.local_archive import current_scope
from core.memory import Changed, MemoryBook, acknowledge, edit
from core.memory_notes import NoteInput

Key = Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]


class Mutation(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    revision: str = Field(max_length=32)


class Consent(Mutation):
    op: Literal["consent"]
    enabled: bool


class Save(Mutation):
    op: Literal["save"]
    note: NoteInput
    key: Key | None = None


class Action(Mutation):
    op: Literal["delete", "shown", "later", "dismiss"]
    key: Key


class PrivateMemoryRoute(APIRoute):
    """禁用健康原文回显。错误不泄露另一个身份是否存在指定条目。"""
    def get_route_handler(self):
        call = super().get_route_handler()

        async def handle(request: Request):
            scope = current_scope.get()
            if not scope or not scope.owner:
                raise HTTPException(404, "找不到本机工作区")
            if len(await request.body()) > 8192:
                raise HTTPException(413, "内容过长，请分条填写")
            try:
                return await call(request)
            except (RequestValidationError, ValueError) as exc:
                if isinstance(exc, ValidationError):
                    raise HTTPException(503, "无法读取本机档案，请稍后重试") from None
                raise HTTPException(422, "请去掉身份信息，核对内容与日期。跟进日期应在未来一年内。") from None
            except LookupError:
                raise HTTPException(404, "找不到该条记录") from None
            except Changed:
                raise HTTPException(409, "档案已更新，请核对后重试") from None
            except StorageError:
                raise HTTPException(503, "长期档案暂时不可用，请稍后重试") from None
        return handle


def mount_memory(app: FastAPI, book: MemoryBook, clock):
    router = APIRouter(prefix="/api/local/memory", include_in_schema=False, route_class=PrivateMemoryRoute)

    @router.get("")
    def read():
        owner = current_scope.get().owner
        return book.view(owner, book.read(owner), clock())

    @router.patch("")
    def update(command: Annotated[Consent | Save | Action, Field(discriminator="op")]):
        owner, today = current_scope.get().owner, clock()

        def apply(page):
            if isinstance(command, Consent):
                page.enabled = command.enabled
            elif isinstance(command, Save):
                edit(page, command.note, today, command.key)
            elif command.op == "delete":
                page.notes.remove(page.find(command.key))
            else:
                acknowledge(page, command.key, today, command.op)

        return book.view(owner, book.change(owner, command.revision, apply), today)

    @router.delete("", status_code=204)
    def clear():
        book.clear(current_scope.get().owner)
        return Response(status_code=204)

    app.include_router(router)
