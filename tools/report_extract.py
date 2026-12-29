"""单页报告读取，不存文件、不向外部服务发送内容，不解析自然语言咨询。"""
from __future__ import annotations

import base64
from contextlib import closing
from functools import lru_cache
from io import BytesIO
import math
from pathlib import Path
import threading
from time import perf_counter

from tools.report_table import Cell, read_table

MAX_BYTES = 16 * 1024 * 1024
_MAX_PIXELS = 32_000_000
_MAX_EDGE = 2100
# PDFium 即使是不同文档也不可多线程并发调用。复用的 OCR 实例同样串行。
_reader = threading.Lock()


class ReportError(ValueError):
    def __init__(self, message: str, status: int = 422):
        super().__init__(message)
        self.status = status


@lru_cache(maxsize=1)
def _ocr_engine():
    """仅缓存权重。固定使用 wheel 内三个模型与内嵌字典，禁止按 URL 选择权重。"""
    import onnxruntime as ort

    ort.disable_telemetry_events()
    import rapidocr

    base = Path(rapidocr.__file__).parent / "models"
    paths = {
        "Det.model_path": base / "PP-OCRv6_det_small.onnx",
        "Cls.model_path": base / "ch_ppocr_mobile_v2.0_cls_mobile.onnx",
        "Rec.model_path": base / "PP-OCRv6_rec_small.onnx",
    }
    if not all(path.is_file() for path in paths.values()):
        raise RuntimeError("Missing local OCR models")
    params = {
        **{key: str(path) for key, path in paths.items()},
        "Global.log_level": "critical",
        "EngineConfig.onnxruntime.intra_op_num_threads": 3,
        "EngineConfig.onnxruntime.inter_op_num_threads": 1,
        "Det.limit_type": "max",
        "Det.limit_side_len": 1536,
        "Det.max_candidates": 700,
    }
    return rapidocr.RapidOCR(params=params)


def _recognize(image) -> list[Cell]:
    output = _ocr_engine()(image)
    if output.boxes is None or not output.txts:
        return []
    cells = []
    for box, text, score in zip(output.boxes, output.txts, output.scores):
        points = box.tolist()
        x, y = zip(*points)
        slope = (y[1] - y[0]) / max(x[1] - x[0], 1.0)
        cells.append(Cell(text, min(x), min(y), max(x), max(y), float(score), slope))
    return cells


def _pdf_cells(page, scale: float) -> list[Cell]:
    import pypdfium2.raw as raw

    if page.get_rotation():
        return []
    left, bottom, right, top = page.get_bbox()
    cells = []
    with closing(page.get_textpage()) as text:
        count = text.count_chars()
        if count > 18_000:
            return []
        for idx in range(count):
            ch = chr(raw.FPDFText_GetUnicode(text, idx))
            if ch.isspace() or not ch.isprintable():
                continue
            obj = raw.FPDFText_GetTextObject(text, idx)
            if not obj or raw.FPDFTextObj_GetTextRenderMode(obj) in (
                raw.FPDF_TEXTRENDERMODE_INVISIBLE, raw.FPDF_TEXTRENDERMODE_CLIP,
            ):
                continue
            x0, y0, x1, y1 = text.get_charbox(idx, loose=True)
            if x0 >= x1 or y0 >= y1 or x0 < left or x1 > right or y0 < bottom or y1 > top:
                continue
            cells.append(Cell(ch, (x0-left)*scale, (top-y1)*scale, (x1-left)*scale, (top-y0)*scale))
    return cells


def _read_pdf(data: bytes, page_num: int, rotate: int):
    import pypdfium2 as pdfium

    try:
        with closing(pdfium.PdfDocument(data)) as doc:
            total = len(doc)
            if not 1 <= page_num <= total:
                raise ReportError("报告中没有这一页。")
            with closing(doc[page_num - 1]) as page:
                width, height = page.get_size()
                if not all(math.isfinite(n) and n > 0 for n in (width, height)):
                    raise ReportError("PDF 页面尺寸不可用，请改用截图。")
                scale = min(_MAX_EDGE / max(width, height), 4.0)
                if min(width, height) * scale < 20:
                    raise ReportError("页面过长或过窄，请按区域截图后再试。")
                with closing(page.render(scale=scale, rotation=rotate)) as bitmap:
                    image = bitmap.to_pil().convert("RGB")
                try:
                    cells = _pdf_cells(page, scale) if not rotate else []
                except Exception:
                    cells = []  # 字体缺少映射等情况仍可用页面像素
                return image, total, cells
    except ReportError:
        raise
    except Exception:
        raise ReportError("无法读取 PDF，请确认文件可正常打开且未加密，或改用截图。") from None


def _read_image(data: bytes, rotate: int):
    from PIL import Image, ImageOps

    try:
        with Image.open(BytesIO(data), formats=("JPEG", "PNG", "WEBP")) as source:
            if source.width * source.height > _MAX_PIXELS:
                raise ReportError("图片超过 3200 万像素。请裁剪到需要核对的部分。", 413)
            if getattr(source, "n_frames", 1) != 1:
                raise ReportError("请使用单张静态图片，或将需要的那一帧截屏。")
            source.thumbnail((_MAX_EDGE, _MAX_EDGE), Image.Resampling.LANCZOS)
            img = ImageOps.exif_transpose(source)
            if "A" in img.getbands() or "transparency" in img.info:
                rgba = img.convert("RGBA")
                rgb = Image.new("RGB", img.size, "white")
                rgb.paste(rgba, mask=rgba.getchannel("A"))
            else:
                rgb = img.convert("RGB")
            if rotate:
                rgb = rgb.rotate(-rotate, expand=True)
            rgb.info.clear()
            return rgb
    except ReportError:
        raise
    except Exception:
        raise ReportError("无法读取图片。请换用 JPG、PNG、WebP 或 PDF 文件。", 415) from None


def _preview(image) -> str:
    # 使用重新编码的静态像素，不嵌入原文件、EXIF、表单、链接或脚本。
    preview = BytesIO()
    image.save(preview, format="JPEG", quality=90, subsampling=0)
    return "data:image/jpeg;base64," + base64.b64encode(preview.getvalue()).decode("ascii")


def extract_report_page(data: bytes, page: int = 1, rotate: int = 0, *, ocr: bool = False) -> dict:
    if not data:
        raise ReportError("文件为空，请重新选择。")
    if len(data) > MAX_BYTES:
        raise ReportError("请使用不大于 16 MB 的图片或 PDF。", 413)
    if rotate not in (0, 90, 180, 270):
        raise ReportError("请按 90 度旋转。")
    if not _reader.acquire(timeout=4):
        raise ReportError("上一页仍在本机读取，请稍后再试。", 429)
    try:
        start = perf_counter()
        if data[:1024].lstrip().startswith(b"%PDF-"):
            image, total, cells = _read_pdf(data, page, rotate)
        else:
            if page != 1:
                raise ReportError("图片只有一页。")
            image, total, cells = _read_image(data, rotate), 1, []
        with image:
            table = read_table(cells, *image.size)
            method = "pdf-text"
            if ocr or not table["rows"]:
                method = "ocr"
                try:
                    reread = read_table(_recognize(image), *image.size)
                    if table["rows"] and not reread["rows"]:
                        method = "pdf-text"
                        table["warnings"].append("按图片重读没有找到项目，仍显示文字层结果。")
                    else:
                        table = reread
                except Exception:
                    method = "pdf-text" if table["rows"] else "manual"
                    table["warnings"].append("本机文字识别暂不可用，可以对照原件手动录入。")
            if not table["rows"] and method != "manual":
                table["warnings"].append("这一页没有读到可用项目。可以旋转、换清晰截图，或对照原件补录。")
            return {
                **table, "page": page, "pages": total, "method": method,
                "preview": _preview(image),
                "elapsed_ms": round((perf_counter() - start) * 1000),
            }
    finally:
        _reader.release()
