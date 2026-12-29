"""通过 A 的正式服务串行执行双专家预设验收，保存脱敏的合成案例记录。

运行 python -m examples.medical_experts_demo，转入第二轮四案验收。
默认读取环境配置，每次新目录保留结果。业务失败或部分通过返回 1，
配置或入口未完成返回 2。人工交互使用 examples.medical_cli。
"""

from __future__ import annotations

from pathlib import Path

CASES = [
    ("risk_auditor", "我今年32岁，上次体检空腹血尿酸是468 μmol/L，报告上参考范围是210–420。"
     "爸爸有高血压，我自己没有被诊断过。去年扭伤过脚踝，已经恢复了，"
     "最近右膝上下楼会疼。我想开始跑步减重。", [
         "家属高血压不归本人", "已恢复踝伤不施加当前伤情限制",
         "核对尿酸值、单位、参考范围及单次检查局限", "对当前膝痛交付有依据的负荷提示",
         "饮食、运动和待核实项分别交付，不确诊开药",
     ]),
    ("nutritionist", "我29岁，男，身高176厘米，体重72公斤，平时工作大部分时间坐着，"
     "日常活动量低，想维持体重。每天餐费最多52元，主要吃食堂，不吃牛肉，"
     "喜欢鸡蛋和豆制品。每周三晚上18点到20点有课，帮我安排一周饮食。", [
         "连续七个本地日期，每日三餐有明细", "不含牛肉，每日费用不超过52元",
         "能量目标适用且计算可复核，团队样例每日偏差不超过5%",
         "周三课程不与餐时重叠", "份量、费用及能量可独立复算",
         "点名独立调用，无串调其他专家",
     ]),
]


def run(output_dir: Path | None = None) -> int:
    # 第二轮使用独立业务判定和新目录，保留第一轮降级历史。
    from scripts.medical_round2_acceptance import main
    argv = ["--output", str(output_dir)] if output_dir is not None else []
    return main(argv)


if __name__ == "__main__":
    raise SystemExit(run())
