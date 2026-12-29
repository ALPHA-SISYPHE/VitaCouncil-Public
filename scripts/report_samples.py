r"""生成报告识别的开发样本。全部为排版测试数字，无医学含义或个人资料。

用法：python scripts/report_samples.py --output reports
可选 --font 传入本机已有的中文字库路径。脚本不复制或分发字体文件。
"""
from __future__ import annotations

import argparse
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont

ROWS = [
    ("空腹血糖", "5.62", "mmol/L", "3.90-6.10"),
    ("总胆固醇", "6.31", "mmol/L", "3.10-5.20"),
    ("甘油三酯", "1.90", "mmol/L", "0.45-1.70"),
    ("尿酸", "456", "μmol/L", "208-428"),
    ("血红蛋白", "146", "g/L", "130-175"),
]
DATE = "2026-12-15"
HEADER = ("检验项目", "结果", "单位", "参考区间")


def screenshot(font: str = "msyh.ttc", *, extra: bool = False) -> Image.Image:
    image = Image.new("RGB", (1280, 810), "white")
    draw = ImageDraw.Draw(image)
    face = ImageFont.truetype(font, 36)
    draw.text((80, 30), "体检报告（合成示例）", font=face, fill="black")
    draw.text((80, 125), "报告日期  " + DATE, font=face, fill="black")
    if extra:
        draw.text((710, 125), "姓名  合成样本", font=face, fill="black")
    for index, row in enumerate([HEADER, *ROWS]):
        for column, value in zip((80, 490, 720, 960), row):
            draw.text((column, 228 + 85 * index), value, font=face, fill="black")
    return image


def photograph(font: str) -> Image.Image:
    # 从同一套合成表格生成轻微透视、斜拍、照度不均及压缩的输入。
    screen = screenshot(font, extra=True)
    image = Image.new("RGB", (1450, 970), "#c4bbb0")
    image.paste(screen, (80, 72))
    image = image.transform(image.size, Image.Transform.PERSPECTIVE,
                            (1.002, 0.015, -8, -0.021, 1.012, 16, 0.000013, -0.000012),
                            Image.Resampling.BICUBIC, fillcolor="#c4bbb0")
    light = Image.linear_gradient("L").resize(image.size).point(lambda y: 237 - y // 5)
    shadow = Image.new("RGB", image.size, "#2f251d")
    return Image.composite(image, shadow, light)


def scanned_pdf(images: list[Image.Image]) -> bytes:
    pdf = BytesIO()
    images[0].save(pdf, format="PDF", save_all=True, append_images=images[1:], resolution=136, quality=94)
    return pdf.getvalue()


def text_pdf() -> bytes:
    """生成两页带文字层的最小 PDF，使用阅读器提供的标准字体。"""
    def page(rows, stamp):
        commands = []

        def write(x, y, content):
            if content.isascii():
                commands.append(f"BT /Latin 15 Tf {x} {y} Td ({content}) Tj ET")
            else:
                chars = content.encode("utf-16-be").hex()
                commands.append(f"BT /Chinese 15 Tf {x} {y} Td <{chars}> Tj ET")

        write(45, 495, "体检报告（合成样本）")
        write(45, 450, "检查日期")
        write(145, 450, stamp)
        write(350, 450, "编号")
        write(430, 450, "SAMPLE123456789")
        for index, row in enumerate([HEADER, *rows]):
            for column, value in zip((45, 228, 342, 462), row):
                write(column, 394 - 48 * index, value)
        content = "\n".join(commands).encode("ascii")
        return b"<< /Length %d >>\nstream\n" % len(content) + content + b"\nendstream"

    descriptor = (b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 620 560] "
                  b"/Resources << /Font << /Chinese 3 0 R /Latin 5 0 R >> >> /Contents %d 0 R >>")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Count 2 /Kids [6 0 R 8 0 R] >>",
        b"<< /Type /Font /Subtype /Type0 /BaseFont /STSong-Light /Encoding /UniGB-UCS2-H /DescendantFonts [4 0 R] >>",
        b"<< /Type /Font /Subtype /CIDFontType0 /BaseFont /STSong-Light "
        b"/CIDSystemInfo << /Registry (Adobe) /Ordering (GB1) /Supplement 4 >> >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        descriptor % 7, page(ROWS, DATE),
        descriptor % 9, page([("肌酐", "75", "umol/L", "53-106"), ("丙氨酸氨基转移酶", "31", "U/L", "9-50")], "2026-12-18"),
    ]
    output = bytearray(b"%PDF-1.7\n")
    offsets = []
    for index, obj in enumerate(objects, 1):
        offsets.append(len(output))
        output.extend(b"%d 0 obj\n" % index + obj + b"\nendobj\n")
    xref = len(output)
    output.extend(b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1))
    for offset in offsets:
        output.extend(b"%010d 00000 n \n" % offset)
    output.extend(b"trailer << /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref))
    return bytes(output)


def samples(output: Path, font: str):
    output.mkdir(parents=True, exist_ok=True)
    image = screenshot(font)
    image.save(output / "lab.png")
    photo = photograph(font)
    photo.save(output / "photo.jpg", quality=76)
    photo.filter(ImageFilter.GaussianBlur(8)).save(output / "blurred.jpg", quality=66)
    image.transpose(Image.Transpose.ROTATE_90).save(output / "sideways.jpg", quality=90)
    (output / "scan.pdf").write_bytes(scanned_pdf([image, photo]))
    (output / "text.pdf").write_bytes(text_pdf())


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--font", default="msyh.ttc")
    args = parser.parse_args()
    samples(args.output, args.font)
