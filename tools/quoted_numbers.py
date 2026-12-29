"""核验原话里连续的数字，保留原文坐标，由调用方核对单位、主体和用途。"""
import re


_DIGIT = r"[0-9零一二三四五六七八九两]"
_FRACTION = re.compile(
    rf"\s*[元块]\s*(?:(?P<jiao>{_DIGIT})\s*[毛角](?:\s*(?P<fen>{_DIGIT})\s*分?)?"
    rf"|(?P<only_fen>{_DIGIT})\s*分|(?P<short>{_DIGIT})(?P<second>{_DIGIT})?)"
    r"(?=$|[\s，。！？、；,.!?;]|钱|左右|以内|以下|上下|吧|啊|呢|了|整|一共|封顶)"
)
_DIGITS = str.maketrans("零一二三四五六七八九两", "01234567892")


def literal_value(number):
    if number[0].isdigit():
        return float(number)
    from cn2an import cn2an
    return cn2an(number.replace("两", "二"), "strict")


def quoted_amount(number, tail):
    """Return the amount in yuan and any suffix consumed beyond the integer.

    「二十块三毛」和「二十块三」都是 20.3；「二十块三人吃」里的三不是角。
    """
    value = literal_value(number)
    fraction = _FRACTION.match(tail)
    if not fraction:
        return value, 0
    if "." in number or "点" in number:
        raise ValueError("请核对同一金额的小数与角分。")
    jiao = fraction["jiao"] or fraction["short"] or "0"
    fen = fraction["fen"] or fraction["only_fen"] or fraction["second"] or "0"
    return (value * 100 + int((jiao + fen).translate(_DIGITS))) / 100, fraction.end()
