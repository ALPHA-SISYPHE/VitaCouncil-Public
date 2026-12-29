"""本地报告预览。使用字节流，避免 multipart 的文件名与临时文件。"""
from __future__ import annotations

from ipaddress import ip_address
from urllib.parse import urlsplit
import threading

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from tools.report_extract import MAX_BYTES, ReportError, extract_report_page

router = APIRouter()
_PRIVATE = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}
# 限制每个进程同时驻留的原件。解码器也有独立锁保护 PDFium。
_slot = threading.BoundedSemaphore(2)


def _local(host: str | None) -> bool:
    if host == "localhost":
        return True
    try:
        return ip_address(host or "").is_loopback
    except ValueError:
        return False


def _error(status: int, message: str) -> HTTPException:
    return HTTPException(status_code=status, detail=message, headers=_PRIVATE)


@router.post("/api/reports/extract")
async def extract(
    request: Request,
    page: int = Query(default=1, ge=1, le=9999),
    rotate: int = Query(default=0, ge=0, le=270, multiple_of=90),
    ocr: bool = False,
) -> JSONResponse:
    """仅读当前页，响应包含脱离文档执行环境的像素预览与待校对的字段。"""
    origin = request.headers.get("origin")
    if origin:
        try:
            source = urlsplit(origin)
            same_host = source.netloc.casefold() == request.headers.get("host", "").casefold()
            permitted = (source.scheme in ("http", "https") and source.scheme == request.url.scheme
                         and same_host and _local(source.hostname))
        except ValueError:
            permitted = False
        if not permitted:
            raise _error(403, "请在本机打开健康工作台后再添加报告。")
    if request.client and not _local(request.client.host):
        raise _error(403, "报告仅支持本机识别。")
    if request.headers.get("content-type", "").split(";")[0].lower() != "application/octet-stream":
        raise _error(415, "请从体检报告入口选择图片或 PDF。")
    length = request.headers.get("content-length")
    if length and (not length.isdecimal() or len(length) > 10 or int(length) > MAX_BYTES):
        raise _error(413, "文件超过 16 MB。请裁剪到需要的项目，或仅截取相关页面。")
    if not _slot.acquire(blocking=False):
        raise _error(429, "已有报告正在读取，请稍后重试。")
    try:
        payload = bytearray()
        async for chunk in request.stream():
            if len(payload) + len(chunk) > MAX_BYTES:
                raise _error(413, "文件超过 16 MB。请裁剪到需要的项目，或仅截取相关页面。")
            payload.extend(chunk)
        if not payload:
            raise _error(422, "文件为空，请重新选择。")
        result = await run_in_threadpool(extract_report_page, bytes(payload), page, rotate, ocr=ocr)
        return JSONResponse(result, headers=_PRIVATE)
    except ReportError as error:
        raise _error(error.status, str(error)) from None
    except HTTPException:
        raise
    except Exception:
        # 原生库异常可能携带原件片段或本机路径，禁止拼入日志或界面。
        raise _error(422, "无法读取这一页，请改用清晰截图，也可以手动录入。") from None
    finally:
        _slot.release()
