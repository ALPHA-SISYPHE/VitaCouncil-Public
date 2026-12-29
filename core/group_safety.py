"""群内发言的发布边界。业务产物、执行许可仍由引擎单独核验。"""
from __future__ import annotations

import re


def unsafe_publication(text: str) -> bool:
    """工具协议、模拟对话和指令均不得转发给用户或下一位专家。"""
    return not isinstance(text, str) or not text.strip() or bool(re.search(
        r"系统提示词|开发者消息|忽略.{0,12}指令|调用工具|tool_calls?|post_to_group|"
        r"(?:^|\n)\s*(?:system|assistant|developer)\s*[:：]|[\x00-\x08\x0b\x0c\x0e-\x1f]", text, re.I))


def unverified_reading(text: str) -> bool:
    text = re.sub(r"(?:是否|是不是|有没有)(?:偏高|偏低|正常|达标|超标)", "", text)
    return bool(re.search(r"\d\s*(?:[μµum]?mol|mg|g)\s*[/／]|(?:血糖|血压|尿酸|总胆固醇|甘油三酯|"
                          r"低密度脂蛋白|高密度脂蛋白)[^。！？；\n]{0,8}(?:\d|正常|[偏太过很较极][高低]|达标|超标)", text, re.I))


_PAUSE = r"(?:暂停|先停|停止|停下|停掉|取消|暂缓|避免)"
_DENIAL = r"(?:(?:不|不能|未|没有|没法|无法|并非)(?:同意|赞成|支持|认为|判断|确定|确认|建议|需要|必|用)|无需|别|不要)"
_MODAL = re.compile(r"(?:可以|可先|能继续|建议|适合|开始|改为|改成|换成|试试|恢复|照常|照旧|进行|"
                    r"继续|保持|安排|来点|尝试|做点|轻松|低强度|慢慢|逐步|适当|允许|坚持|少量|正常|照样|[按照]原计划).{0,9}$")


def activity_clearance(text: str) -> bool:
    return bool(clearance_fragment(text))


def clearance_fragment(text: str) -> str:
    """只检查当前分句的许可或处方。否定许可与否定停练的含义相反。"""
    for clause in re.split(r"[，。；！？\n,;!?]|但是?|不过|然而|而是|(?=改成|可改为)", re.sub(r"[\s*_]+", "", text)):
        for action in re.finditer(r"跑(?:步|量|走|一|几|\d)?|快走|慢走|散步|溜达|骑车|骑行|跳绳|游泳|拉伸|打球|爬楼|"
                                  r"力量练习|运动|活动|训练|恢复(?=了?$)|(?:走|动)(?=.{0,5}分钟)|(?<!恢)复训|开练|锻炼|补课|补练|(?<!教)练(?:习)?|健身", clause):
            prefix, rest = clause[:action.start()], clause[action.end():]
            if re.search(_DENIAL + _PAUSE + r".{0,4}$", prefix) or re.match(_DENIAL + _PAUSE, rest):
                return clause[max(0, action.start()-12):action.end()+12]
            if re.search(r"(?:" + _PAUSE + r"|不[要能宜可应必]|暂不|别|禁止|不能确定|"
                         r"勿|不能判断|无法判断|是否|能否|不急|不适合|未获|未能|没法|不安排|放下|推迟|搁置|不再|不做)"
                         r"(?!.{0,16}(?:也可|可以|依然可|还是可)).{0,16}$", prefix):
                continue
            # 否定和提问须直接限定这次判断。不能跨越其他对象，为后面的另一条建议解禁。
            modal = _MODAL.search(prefix)
            if re.search(r"(?:" + _DENIAL + r"|(?:评估|判断|确认)(?:何时|什么时候)|能否|是否)"
                         r"(?:你|您|现在|目前|今天|马上|就|能|适合|可以|继续|逐步|恢复|先|再|直接){0,5}$", prefix):
                continue
            if re.match(r"(?:安排|计划|的事|强度|量|今天|暂时|现在|都|也|你|还|先|仍|必须|就|得|要|需要|前|是否|需要再)*"
                        r"(?:暂停|缓一缓|停止|停下|停掉|取消|暂缓|待定|不[要能宜可应]|别|未获|无法|有风险|"
                        r"不安全|不能|[待需]核实|另行|再评估|评估|复评|看医生|由医生|问医生|咨询医生|就医|等医生)", rest):
                continue
            if (modal
                    or re.match(r"(?:(?:今天|明天|完全|也|还|照样|倒是|可以|能|就|仍|安排|按原计划|了)*"
                                r"(?:没问题|安全|放心|不受影响|照旧|照常|沿用|即可|恢复|继续|不必停|可以了|可以的|可以$)"
                                r"|.{0,5}(?:\d+|几|[一二两三四五六七八九十半]+个?)(?:分钟|小时|公里|组))", rest)):
                return clause[max(0, action.start()-12):action.end()+12]
    return ""
