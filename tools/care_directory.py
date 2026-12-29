"""Public department and physician profiles. Local selection, no appointment API.

Names and short areas of focus were checked on department and physician sites.
The date is a historical observation, not the date of the user's consultation.
"""
from __future__ import annotations

from dataclasses import dataclass

CHECKED_AT = "2026-12-25"
HOSPITALS = {
    "hs": ("上海", "复旦大学附属华山医院", "https://www.huashan.org.cn"),
    "rj": ("上海", "上海交通大学医学院附属瑞金医院", "https://www.rjh.com.cn"),
    "df": ("上海", "上海市东方医院", "https://www.easthospital.cn"),
    "cy": ("北京", "首都医科大学附属北京朝阳医院", "https://www.bjcyh.com.cn"),
    "bj": ("北京", "北京医院", "https://www.bjhmoh.cn"),
}

# 只核对模型提交的地区短引与目录城市是否相符；不用详细地址，不推断当前位置。
# https://www.beijing.gov.cn/renwen/index.html
# https://www.shanghai.gov.cn/cmsres/a2/a29e8e1ead694bc3b5fcfa2c8f25acb1/e23ff47a54e4002e1357b799a1c502fb.pdf
_DISTRICTS = {
    "北京": ("东城区", "西城区", "朝阳区", "海淀区", "丰台区", "石景山区", "门头沟区", "房山区",
           "通州区", "顺义区", "昌平区", "大兴区", "怀柔区", "平谷区", "密云区", "延庆区"),
    "上海": ("黄浦区", "徐汇区", "长宁区", "静安区", "普陀区", "虹口区", "杨浦区", "闵行区",
           "宝山区", "嘉定区", "浦东新区", "金山区", "松江区", "青浦区", "奉贤区", "崇明区"),
}


def matching_city(region: str, place: str, current: str, sources: list[str]) -> bool:
    districts = _DISTRICTS.get(region, ())
    if not districts:
        return False
    # 地名须来自用户，且只允许市、区两个层级。两地同名的区不能单独证明城市。
    if not any(place in text for text in sources):
        return False
    if not any(place == prefix + district for prefix in ("", region, region+"市")
               for district in ("", *districts)):
        return False
    if place in {"朝阳区", "通州区", "普陀区", "宝山区"} and not any(region in t for t in sources):
        return False
    # 本轮提供了另一个城市时，不可再从上一轮取旧城市。
    if place not in current and any(city in current for city in _DISTRICTS):
        return False
    return True


@dataclass(frozen=True)
class Department:
    hospital: str
    name: str
    path: str
    # Official doctor profile ID, public name, concise factual specialty.
    doctors: tuple[tuple[int, str, str], ...] = ()


def _huashan(name, page, *doctors):
    return Department("hs", name, "/info/" + page + ".htm", doctors)


def _ruijin(name, page):
    return Department("rj", name, "/2018RJPortal/rjksyzj/" + page + "/index.shtml")


def _chaoyang(name, page, *doctors):
    return Department("cy", name, f"/Html/Departments/Main/Index_{page}.html", doctors)


def _beijing(name, page):
    return Department("bj", name, "/ksjs/lcks_hgjlczdzk_/" + page + ".htm")


# Only a user-requested directory lookup can select these rows. Department
# selection and discussion of fit remain with the expert. No ratings or fees.
DEPARTMENTS = {
    "内分泌科": (
        _huashan("内分泌科", "4871/217101",
                 (64, "李益明", "肥胖与体重管理、糖尿病神经病变、妊娠期内分泌问题"),
                 (127, "叶红英", "垂体疾病、内分泌性高血压、血糖和体重管理")),
        Department("df", "内分泌科", "/department/content/id/283/pid/272/fid/78.shtml"),
        _chaoyang("内分泌科", 240,
                  (577, "王广", "糖尿病、肥胖、甲状腺疾病与高脂血症"),
                  (596, "徐援", "糖尿病、骨质疏松、脂代谢与甲状腺疾病")),
        Department("bj", "内分泌科", "/mfmk/"),
    ),
    "风湿免疫科": (
        _huashan("风湿职业病科", "4871/217121",
                 (2049, "邹和建", "痛风与高尿酸血症、硬皮病、类风湿关节炎"),
                 (2266, "万伟国", "类风湿关节炎、痛风、强直性脊柱炎")),
        _ruijin("风湿免疫科", "fsmyk"),
        _chaoyang("风湿免疫科", 234,
                  (424, "孟娟", "结缔组织病、脊柱关节炎与难治性痛风"),
                  (490, "路跃武", "痛风、类风湿关节炎、血管炎及复杂风湿病")),
        Department("bj", "风湿免疫科", "/fsmyk/"),
    ),
    "心血管内科": (
        _huashan("心血管内科", "4871/217111",
                 (1887, "李勇", "高血压、血脂异常、冠心病与心律失常"),
                 (2050, "施海明", "冠心病介入治疗与起搏器植入")),
        _ruijin("心内科", "xnk"),
        _chaoyang("心内科", 251,
                  (1356, "李红", "心力衰竭、高血压、血脂异常与心律失常"),
                  (1357, "赵林", "复杂冠心病的介入治疗")),
        _beijing("心血管内科", "xxgnk"),
    ),
    "运动医学科": (
        _huashan("运动医学科", "4861/217351",
                 (1758, "陈世益", "膝、肩、踝及跟腱损伤的关节镜诊疗"),
                 (553, "华英汇", "踝关节扭伤与不稳、跟腱及膝关节韧带损伤")),
        _chaoyang("运动医学外科/康复医学科", 1377,
                  (1389, "周敬滨", "膝、肩、髋、踝关节损伤与疼痛"),
                  (1388, "曲峰", "足踝疼痛、运动损伤与韧带修复")),
    ),
    "骨科": (
        _huashan("骨科", "4861/217381",
                 (321, "姜建元", "颈椎、腰椎退变及脊柱损伤"),
                 (1483, "夏军", "人工膝、髋关节置换及关节疾病")),
        _ruijin("骨科", "gk"),
        _chaoyang("骨科", 228,
                  (297, "王志为", "中老年膝髋关节炎、股骨头坏死"),
                  (716, "田庆显", "骨科创伤、颈肩腰腿问题与骨质疏松")),
        _beijing("骨科", "gk"),
    ),
    "康复医学科": (
        _huashan("康复医学科", "4861/217361",
                 (20332, "陆蓉蓉", "骨关节损伤、踝扭伤、脑卒中后康复"),
                 (1796, "吴毅", "脑卒中、吞咽障碍及运动创伤后康复")),
        Department("rj", "康复医学科", "/2018RJPortal/kfyxk/index.shtml"),
        _chaoyang("运动医学外科/康复医学科", 1377),
        _beijing("康复医学科", "kfyxk"),
    ),
    "肾内科": (
        _huashan("肾病一科", "4871/217141"),
        _ruijin("肾脏科", "szk"),
        _chaoyang("肾内科", 239,
                  (1249, "孙倩美", "肾小球病、糖尿病肾病与老年肾脏病"),
                  (543, "赵素梅", "肾小球病、肾小管间质疾病及肾功能不全")),
        _beijing("肾脏内科", "sznk"),
    ),
    "消化内科": (
        _huashan("消化科", "4871/217091",
                 (3140, "刘杰", "消化系统疑难问题、消化道癌前病变"),
                 (558, "钟良", "消化道息肉与胆道疾病的内镜诊疗")),
        _ruijin("消化科", "xhk"),
        _chaoyang("消化内科", 233,
                  (450, "郝建宇", "消化系统疑难问题与消化内镜"),
                  (453, "尚占民", "胃食管反流、功能性消化不良及慢性便秘")),
        _beijing("消化内科", "xhnk"),
    ),
    "血液科": (
        _huashan("血液科", "4871/217061",
                 (2018, "王小钦", "贫血的诊断和治疗"),
                 (2292, "陈彤", "白血病、淋巴瘤及骨髓瘤")),
        _ruijin("血液内科", "xynk"),
        _chaoyang("血液科", 235,
                  (1220, "主鸿鹄", "贫血、白血病及其他血液病"),
                  (523, "陈文明", "多发性骨髓瘤")),
        _beijing("血液内科", "xynk"),
    ),
    "神经内科": (
        _huashan("神经内科", "4871/217191",
                 (2222, "董强", "脑血管病与颅内外血管狭窄")),
        _ruijin("神经内科", "sjnk"),
        _chaoyang("神经内科", 237,
                  (464, "胡文立", "缺血性脑血管病与脑小血管病"),
                  (1402, "王朝东", "帕金森病与肌张力障碍")),
        _beijing("神经内科", "sjnk"),
    ),
    "临床营养科": (
        _huashan("临床营养科", "4881/217471"),
        _ruijin("临床营养科", "lcyyk"),
        _chaoyang("营养科", 134,
                  (439, "贾凯", "临床常见疾病营养诊疗与危重患者营养支持"),
                  (1130, "赵玲", "减重、糖尿病及孕期营养")),
        Department("bj", "临床营养科", "/ksjs/yjksjqtjg/lcyyk.htm"),
    ),
    "皮肤科": (
        _huashan("皮肤科", "4871/217181",
                 (478, "徐金华", "荨麻疹、湿疹及特应性皮炎"),
                 (1995, "杨勤萍", "脱发、痤疮、银屑病及湿疹")),
        _ruijin("皮肤科", "pfk"),
        _chaoyang("皮肤性病与医学美容科", 213,
                  (620, "刘方", "真菌病、荨麻疹及特应性皮炎"),
                  (615, "兰东", "色素性及血管性皮肤病的激光治疗")),
        _beijing("皮肤科", "pfk"),
    ),
    "全科医学科": (
        _huashan("全科医学科", "4871/217011"),
        _ruijin("全科医学科", "qkyxk"),
        _chaoyang("全科医学科", 1318),
    ),
}


def candidates(region: str, department: str, *, include_doctors: bool) -> list[dict[str, str]]:
    """Build only the requested subset. A listed profile never implies availability."""
    clinics, specialists = [], []
    for clinic in DEPARTMENTS[department]:
        city, hospital, base = HOSPITALS[clinic.hospital]
        if city != region:
            continue
        common = dict(region=region, hospital=hospital, organization=hospital, department=clinic.name,
                      status="directory", checked_at=CHECKED_AT)
        clinics.append(dict(
            common, id=f"{clinic.hospital}_{clinic.name}", kind="department",
            title=hospital + " · " + clinic.name, url=base + clinic.path,
            steps="打开科室介绍核实接诊范围，再向院方确认院区和方便的时段。",
            scope="院方公开科室目录，未查询排班、余号、距离或费用。",
        ))
        if not include_doctors:
            continue
        for code, name, focus in clinic.doctors:
            path = (f"/zhuanjia/doctorinfo/{code}.html" if clinic.hospital == "hs"
                    else f"/Html/Doctors/Main/Index_{code}.html")
            specialists.append(dict(
                common, id=f"{clinic.hospital}_doctor_{code}", kind="doctor", doctor=name,
                title=name + " · " + clinic.name, specialty=focus, url=base + path,
                steps="院方介绍涉及" + focus + "。", scope="仅供比较方向。当前出诊和余号须在官方渠道另行确认。",
            ))
    return clinics + specialists


def directory_snapshot() -> dict[str, dict[str, list[dict[str, str]]]]:
    """Static public metadata for explicit local browsing. Never takes user input."""
    return {
        city: {department: candidates(city, department, include_doctors=True)
               for department in DEPARTMENTS}
        for city in ("上海", "北京")
    }
