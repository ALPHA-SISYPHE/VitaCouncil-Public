"""Reviewed paragraph fingerprints and official website allowlist."""

from dataclasses import dataclass

TRUSTED_HOSTS = frozenset({
    "www.huashan.org.cn", "www.rjh.com.cn", "www.bjhmoh.cn", "www.bjcyh.com.cn", "www.easthospital.cn",
    "cs.medjournals.cn", "wjw.fujian.gov.cn", "wjw.hubei.gov.cn",
    "wjw.chaoyang.gov.cn", "wjw.shanxi.gov.cn", "www.sport.gov.cn",
    "www.beijing.gov.cn", "wjw.beijing.gov.cn", "english.shanghai.gov.cn", "app.gjzwfw.gov.cn",
})


@dataclass(frozen=True)
class Source:
    id: str
    title: str
    organization: str
    url: str
    summary: str
    scope: str
    locator: str
    # SHA-256 of each reviewed HTML paragraph after normalizing whitespace.
    paragraphs: tuple[str, ...]


_GUIDE = "https://wjw.fujian.gov.cn/ztzl/jkjy/jkzgxd/202206/t20220615_5930367.htm"

SOURCES = {
    "glucose": Source(
        "fj_glucose_2024", "居家监测血糖，如何才能更准确", "福建省卫生健康委员会",
        "https://wjw.fujian.gov.cn/ztzl/jkjy/jksh/202411/t20241114_6566112.htm",
        "居家血糖监测要区分空腹和餐后等测量时点。具体何时测量、控制目标如何设定，需遵循个人医嘱。",
        "糖尿病患者的居家监测科普。不能用家用读数直接作诊断或调整药量。",
        "稳住血糖有必要，血糖控制目标与居家测量时间",
        ("1fab01a71ea8e417217071ac283d85be452900670c52faa6bd5e429957cd0d6c",),
    ),
    "anemia": Source(
        "hb_anemia_2025", "你的疲惫可能是因为缺铁 ——3月食品安全与营养健康提示",
        "湖北省卫生健康委员会（来源为湖北省疾控中心卫监所）",
        "https://wjw.hubei.gov.cn/bmdt/jkhb/spyy/202503/t20250317_5576709.shtml",
        "头晕、容易疲劳可能见于缺铁性贫血。血红蛋白可用于初步筛查贫血，医生还要结合病史、检查结果等判断贫血类型。",
        "仅介绍贫血筛查。不能凭症状认定贫血或缺铁，也不能据此自行决定是否服用铁剂。",
        "第 1 节，常见症状与血红蛋白筛查",
        ("331cd9d368bde0650e585bf4c09cbf376d1f6cfcf535f8dc1335a4a2ad8585fd",
         "451228d7b7dc470edbb0bf6162ce39729e839359a5e8cec52f32e2d3af6880c6"),
    ),
    "dizziness": Source(
        "bj_dizziness_2026", "【清华长庚科普】头晕≠眩晕：四步理清头绪，识别四种关键“晕”",
        "北京市卫生健康委员会（来源为北京清华长庚医院）",
        "https://wjw.beijing.gov.cn/jyt2023/jytjksh/202601/t20260127_4468555.html",
        "就诊时可描述发作时是昏沉、不稳，还是感觉自己或周围在旋转，并说明哪些动作与症状同时出现。",
        "仅帮助描述头晕发作时的情况。不能自行判断病因或排除急症，紧急情况应优先求助。",
        "第一步中头晕和眩晕的区别，以及文末第 3 项记录病情",
        ("fdbd359e62e39f278d944c8de3287279bbb9e5857de2d9574d5b52ed07603719",
         "ce5600cbac1d7e5deeada1f52d735846ab17141023c2aa40f7f20f503363b103",
         "81c6fd8763d3126315b18abcec0b3321fe14c79bac1d216a83e184e7757fa15f"),
    ),
    "hypoglycemia": Source(
        "fj_hypoglycemia_2026", "这个不起眼小毛病，竟能引起大脑损伤！可惜大部分人没当回事……",
        "福建省卫生健康委员会（来源为中国疾控中心）",
        "https://wjw.fujian.gov.cn/ztzl/jkjy/jksh/202605/t20260520_7149840.htm",
        "出现疑似低血糖的症状，或长时间未进食、剧烈运动后存在低血糖风险时，可考虑监测血糖。",
        "仅介绍低血糖风险下的监测。不能单凭症状确诊，也不用于给出个人用药或补糖方案。紧急情况不可等待测量。",
        "第三节如何预防低血糖，第 1 项监测血糖",
        ("2f0fcf66794633582f45cd7d2f7c6d43af34c16055cb638517f47942e310623d",),
    ),
    "medication_safety": Source(
        "fj_medication_2023", "远离五大用药误区，记住四项用药原则", "福建省卫生健康委员会",
        "https://wjw.fujian.gov.cn/ztzl/jkjy/jksh/202302/t20230227_6121467.htm",
        "服药后感觉好转或暂时无效都不宜自行调整剂量或停药，疗程和剂量应遵医嘱。",
        "一般用药安全提示，不提供个人用药、剂量或相互作用判断。",
        "误区一，擅自增减或停用药物",
        ("5c1af41194689a000c35e54d47e5b194d9c00f41c7fd8a62a1b6d54c27855aa0",),
    ),
    "sleep": Source(
        "hb_sleep_2020", "做好“四招”，睡个好觉", "湖北省卫生健康委员会",
        "https://wjw.hubei.gov.cn/bmdt/ztzl/fkxxgzbdgrfyyq/jkkp/202003/t20200327_2194114.shtml",
        "保持相对固定的起床时间，临睡前减少使用手机、电脑等电子设备。",
        "一般睡眠习惯建议，无法据此判断失眠病因或用药。",
        "作息和睡前活动建议",
        ("88ac66eebdd1d787aacf26b2fe95c7759514efe9dab713a100352c00e8243fa6",),
    ),
    "weight_management": Source(
        "fj_weight_2022", "教你做好科学减重", "福建省卫生健康委员会",
        "https://wjw.fujian.gov.cn/ztzl/jkjy/jksh/202202/t20220224_5844485.htm",
        "有减重需要时，可先评估自己的习惯，记录饮食和活动，减少久坐，结合健康状况和个人偏好安排运动。",
        "超重或肥胖成人的行为建议。个人是否适合减重、目标和能量缺口需另行评估。",
        "第二项行为改变、第四项增加运动",
        ("974f366079583c8249fb1459c5b46558f5eaeb39c6c58713b3816ce7fc363df5",
         "6a83ef781d201c21f5f5708b0ced34914aa8abdbc557d93c5cb010b1b09b403e"),
    ),
    "protein_supplements": Source(
        "sport_protein_2024", "力量练习警惕八大误区", "国家体育总局",
        "https://www.sport.gov.cn/n20001280/n20001265/n20067664/c28055734/content.html",
        "一般健身人群若日常营养均衡，力量练习后通常无需额外补充蛋白粉。",
        "面向一般健身者，不涉及竞技训练、患病人群或个人蛋白质需求量。",
        "误区七，力量练习与蛋白粉",
        ("7036f72a70e205ba137d48bed34a8c99cee041a8295b0c8bd199b2ae459187b9",),
    ),
    "balanced_diet": Source(
        "cn_diet_2022", "《中国居民膳食指南（2022）》核心推荐", "福建省卫生健康委员会（来源为中国疾控中心）",
        _GUIDE,
        "日常搭配兼顾谷薯、蔬果、鱼禽肉蛋、奶和豆类。常选全谷物和豆制品，坚果适量。",
        "一般人群的膳食结构建议。过敏、特殊饮食要求和个体份量需另行核对。",
        "准则一和准则三",
        ("475f7c77a986b8ef23f6dbe511306554904458484aaaacb8bf18a602e6989944",
         "7077725fa9f9a8a6d816e203ba51caf513418629690232b550e385f2fa691e42"),
    ),
    "salt_and_sugar": Source(
        "cn_salt_sugar_2022", "《中国居民膳食指南（2022）》核心推荐", "福建省卫生健康委员会（来源为中国疾控中心）",
        _GUIDE,
        "普通成人每天食盐控制在 5 克以内，添加糖不超过 50 克，最好低于 25 克，少喝含糖饮料。",
        "普通成人的全天建议。添加糖与总碳水化合物不同，具体产品和个人限量需另核。",
        "准则五，少盐少油和控制添加糖",
        ("f4f5c2287ef0852f95d2508bb6a1292f4637248a9ef63b192a2f2669cf8321d3",
         "112086ff018ae7c135d8742d21e00a1e6f879e7ee496e0a1b840ea9565ce42be",
         "f80421d3051ab37b7013c82e3684b20e88914d147143b32d6b49f4bc3412aead"),
    ),
    "diabetes_diet": Source(
        "fj_diabetes_diet_2025", "糖尿病患者吃主食越少越好……是真是假？", "福建省卫生健康委员会",
        "https://wjw.fujian.gov.cn/ztzl/jkjy/jksh/202512/t20251210_7044793.htm",
        "糖尿病患者仍需要适量主食，可用全谷物、杂豆或薯类替换一部分精米白面。",
        "糖尿病饮食科普。无法据此判定血糖是否异常、个人主食量或调整降糖药。",
        "主食的质量与摄入量",
        ("baa376f0129f1fe4600b68b807fda2b56dccf3ac37064314dc4c25e4fcc093d9",),
    ),
    "blood_lipids": Source(
        "hb_lipids_2023", "患有高血脂 这样来食养", "湖北省卫生健康委员会",
        "https://wjw.hubei.gov.cn/bmdt/jkhb/spyy/202305/t20230516_4664184.shtml",
        "高脂血症饮食管理强调减少饱和脂肪和反式脂肪，适当用全谷物、杂豆类等增加膳食纤维。",
        "成人高脂血症的一般膳食建议，个人目标和用药由医生评估。",
        "食养原则第二、三项，调控脂肪和膳食纤维",
        ("9c7c0c11586060bb9efa45782be790bbbbb6974bd97821bcaefb653d307782fb",
         "e85e71efea995b7e7684f95d1ca9453ce79f6f2301121871c40001c61e85a92e"),
    ),
    "uric_acid": Source(
        "cma_urate_2024", "中国高尿酸血症与痛风诊疗指南（2024 更新版）", "中华医学会内分泌学分会",
        "https://cs.medjournals.cn/article/en/doi/full/10.3760/cma.j.cn311282-20250806-00392",
        "指南对高尿酸血症的定义涉及不同日期两次空腹血尿酸均达到或超过 420 μmol/L。",
        "仅核对公开引言中的成人判定条件。单次结果不满足该条件，不能凭此判定痛风。",
        "引言第一段",
        ("c671f88a37e65388d23e43cdd0c9048a0a3abc0d3d9e5a23331b39db4ac987ce",),
    ),
    "gout_diet": Source(
        "cy_urate_diet_2026", "远离痛风，从日常习惯入手", "朝阳市卫生健康委员会",
        "https://wjw.chaoyang.gov.cn/html/CYWSJ/202602/0177215221469846.html",
        "管理高尿酸时，尽量避免动物内脏，减少含糖饮料，严格限制饮酒。",
        "仅核对饮食建议。本文的界值写法与中华医学会内分泌学分会指南公开引言有差异。请另查指南的适用条件，不从本文推算检验界值、嘌呤毫克数或统一饮水量。",
        "饮食建议中的动物内脏、含糖饮料与酒精",
        ("6ec3531adae708186643ef982e9e00633b2e5e68453f28c391f779e840165a0b",
         "d73bd5101440525fb8d068cc8315f1071f8b1bdb092582f5934d6cccfb89f5d9"),
    ),
    "blood_pressure": Source(
        "cma_bp_2025", "国家基层高血压防治管理指南 2025 版", "中华心血管病杂志",
        "https://cs.medjournals.cn/article/doi/full/10.3760/cma.j.cn112148-20250401-00234",
        "指南区分诊室与家庭测量。常规评估参考不同日期的规范诊室读数，家庭血压参考多次规范测量的均值。",
        "成人一般测量条件。单次读数需结合症状和临床背景评估，紧急情况不可等待复测。",
        "二、高血压诊断标准，第 1、2 项",
        ("19d893d4b5bb53487e635e882cb193bf6b7a8e517e566f502f8d6a1489c4fc14",
         "effa91b89bd24f462c6bd19ab041bd40e666b15404525e24e36360450ac26193"),
    ),
    "knee": Source(
        "sport_knee_2025", "掌握科学运动密码 为膝关节健康保驾护航", "国家体育总局",
        "https://www.sport.gov.cn/n20001280/n20001265/n20066978/c28835055/content.html",
        "平时活动较少的人突然长时间快走，可能加重膝关节负担。",
        "一般运动防护科普。不能据此判断膝痛病因、伤情或能否恢复运动。",
        "文中关于久坐后突然增加步行量的说明",
        ("24b710bf0fcb7d615371cdf2b15d10ea2cc03701ef58b342a7991af94516c266",),
    ),
    "ankle": Source(
        "sx_ankle_2022", "啊呀，扭脚了，怎么办", "山西省卫生健康委员会（来源为健康中国）",
        "https://wjw.shanxi.gov.cn/zfxxgk/fdzdgknr/jkzx/202208/t20220828_7020488.shtml",
        "踝关节扭伤后避免引起疼痛或肿胀的活动。中重度损伤需及时由专科医师评估。",
        "仅核对扭伤后的防护和就医建议，无法远程确定伤情分级或恢复时间。",
        "休息与文末就医建议",
        ("dbeeaa8b5bafcb39b2d4148e8474ca50ff2052d58c04e642ac3d32d39ca22bbe",
         "7a9d7e7af0bce1c572abd17aeb608a95a0b52071f36cd2b32fb46d51cfbd2c1c"),
    ),
}

DIRECTORIES = (
    {
        "id": "shanghai_outpatient", "region": "上海",
        "title": "上海随申办预约指引（英文图解）", "organization": "上海市人民政府",
        "url": "https://english.shanghai.gov.cn/en-Individuals-Healthcare-Medicalconsultation/20260805/d57788398d424f318a5d18610ee035db.html",
        "steps": "在随申办的医疗健康服务中进入预约挂号，依次选择医院、科室和医师，再核对院区和时间。",
        "scope": "上海门诊办理指引。可选医师与余号以院方和预约平台实时显示为准。",
    },
    {
        "id": "beijing_outpatient", "region": "北京",
        "title": "北京 114 预约挂号指南", "organization": "北京市人民政府",
        "url": "https://www.beijing.gov.cn/fuwu/bmfw/bmjy/202109/t20210918_2496958.html",
        "steps": "按官方指引进入北京 114，按科室或医院查找，核对院区、出诊日期和可选医师。",
        "scope": "北京门诊办理指引。可选医师与余号以院方和预约平台实时显示为准。",
    },
    {
        "id": "cn_insured_hospitals", "region": "全国",
        "title": "查询异地定点医疗机构", "organization": "国家医疗保障局",
        "url": "https://app.gjzwfw.gov.cn/jmopen/webapp/html5/ydddyljgcx/index.html",
        "steps": "按就医地区查询异地定点机构，比较联系地址和医院等级，再向医院确认相应院区的接诊科室。",
        "scope": "只覆盖异地定点机构。实际就诊地址与医保结算条件仍需向院方和医保部门核对。",
    },
    {
        "id": "cn_hospital", "region": "全国",
        "title": "核对医疗机构执业信息", "organization": "国家卫生健康委员会",
        "url": "https://app.gjzwfw.gov.cn/jmopen/webapp/html5/zwfwunitsearch/index.html",
        "steps": "在国家政务服务平台选择地区并填写医院名称。确认机构后，去该院官网核对院区、门诊科室和就诊方式。",
        "scope": "用于查询已知机构的登记信息，不提供距离排序或挂号。",
    },
    {
        "id": "cn_doctor", "region": "全国",
        "title": "核对医师执业信息", "organization": "国家卫生健康委员会",
        "url": "https://app.gjzwfw.gov.cn/jmopen/webapp/html5/zwfwdoctorsearch/index.html?login=false",
        "steps": "先在医院官方科室页比较医师专长，再用医师姓名和医疗机构在国家政务服务平台核对执业信息。",
        "scope": "用于核对已知医师的执业信息，无法确认排班、号源或诊疗效果。",
    },
)
