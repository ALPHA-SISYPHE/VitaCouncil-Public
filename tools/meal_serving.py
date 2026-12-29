"""把核算用的食材结构投影为能点、能买、能做的餐食。

专家选择食材、做法和原话中的菜名。工具只据所选原料组合菜品，份量与换算可重放。
"""
from __future__ import annotations

from collections import defaultdict
import re

from tools.nutrition_tools import calculate_components, load_foods, load_prices, load_sources, preparation_note


# 以下是表达份量用的可更正假设，不是食物成分、商家规格或个体摄入目标。
_UNITS = {
    "apple": ("苹果", 160, "个"), "banana": ("香蕉", 100, "根"), "orange": ("橙子", 130, "个"),
    "pear": ("梨", 180, "个"), "peach": ("桃子", 140, "个"), "avocado": ("牛油果", 140, "个"),
    "strawberry": ("草莓", 100, "小盒"), "milk": ("纯牛奶", 250, "小盒"),
    "soy_milk": ("无糖豆奶", 250, "小盒"), "yogurt": ("原味酸奶", 150, "杯"),
    "greek_yogurt": ("原味希腊酸奶", 150, "杯"), "cheddar": ("奶酪", 20, "片"),
    "bread": ("全麦面包", 30, "片"), "bagel": ("原味贝果", 90, "个"),
    "oats": ("燕麦粥", 50, "碗"), "rice": ("米饭", 55, "小碗"),
    "brown_rice": ("糙米饭", 55, "小碗"), "cooked_rice": ("米饭", 150, "小碗"),
    "cooked_brown_rice": ("糙米饭", 150, "小碗"), "quinoa": ("藜麦饭", 150, "小碗"),
    "cooked_corn": ("熟玉米", 140, "根"), "corn": ("玉米", 140, "根"),
    "baked_sweet_potato": ("烤红薯", 180, "个"), "sweet_potato": ("蒸红薯", 180, "个"),
    "potato": ("土豆", 160, "个"), "walnut": ("核桃仁", 15, "小把"),
    "peanut": ("熟花生仁", 15, "小把"), "egg": ("鸡蛋", 50, "个"),
    "boiled_egg": ("水煮蛋", 50, "个"), "edamame": ("熟毛豆仁", 80, "小份"),
    "tuna": ("水浸金枪鱼", 80, "小罐"), "cooked_chickpea": ("熟鹰嘴豆", 80, "小份"),
    "cooked_chicken": ("即食鸡胸肉", 100, "包"), "cooked_broccoli": ("熟西兰花", 120, "份"),
    "wheat_noodles": ("细面", 90, "碗"), "dry_rice_noodles": ("米粉", 90, "碗"),
    "rice_noodles": ("米粉", 230, "碗"), "pasta": ("意面", 90, "份"),
    "cooked_pasta": ("意面", 200, "份"), "vermicelli": ("粉丝", 70, "碗"),
    "flour": ("面食", 80, "份"), "wonton_wrapper": ("馄饨皮", 90, "份"),
}
_SHORT = {"tofu": "豆腐", "beef": "牛肉", "cooked_beef": "牛肉片", "pork": "里脊肉",
          "chicken": "鸡胸肉", "cooked_chicken": "鸡胸肉", "tomato": "番茄", "shrimp": "虾仁",
          "egg": "蛋", "salmon": "三文鱼", "cod": "鳕鱼", "cucumber": "黄瓜", "zucchini": "西葫芦",
          "mushroom": "蘑菇", "shiitake": "香菇", "lettuce": "生菜", "baked_sweet_potato": "烤红薯",
          "bean_sprouts": "豆芽",
          "cooked_chickpea": "鹰嘴豆", "fried_tofu": "油豆腐", "bok_choy": "小白菜",
          "kidney_bean": "芸豆", "lentil": "小扁豆", "chickpea": "鹰嘴豆", "soybeans": "黄豆",
          "edamame": "毛豆仁", "tuna": "金枪鱼", "boiled_egg": "水煮蛋",
          "cooked_sprouts": "豆芽", "cooked_broccoli": "西兰花", "corn": "玉米"}
_NOODLES = {"pasta", "cooked_pasta", "wheat_noodles", "rice_noodles", "dry_rice_noodles", "vermicelli"}
_FORM = {"stir_fry": "炒", "steam": "蒸", "boil": "煮", "braise": "炖", "soup": "汤",
         "roast": "烤", "salad": "拌", "sandwich": "夹", "no_cook": "即食"}
PREPARATIONS = tuple(_FORM)
# 只在结构化菜名内核对可识别主料，绝不以这些词分派用户请求或猜测意图。
_NAMED = {
    "牛肉": {"beef", "cooked_beef"}, "猪肉": {"pork"}, "鸡肉": {"chicken", "cooked_chicken"},
    "鸡胸": {"chicken", "cooked_chicken"}, "豆腐": {"tofu", "fried_tofu"},
    "米粉": {"rice_noodles", "dry_rice_noodles"}, "河粉": {"rice_noodles", "dry_rice_noodles"},
    "鸡蛋": {"egg", "boiled_egg"}, "炒蛋": {"egg"}, "番茄": {"tomato"}, "西红柿": {"tomato"},
    "虾": {"shrimp"}, "花生": {"peanut"}, "牛奶": {"milk"}, "核桃": {"walnut"},
    "豆浆": {"soy_milk", "soybeans"}, "豆奶": {"soy_milk", "soybeans"}, "芝麻": {"sesame_oil"},
    "三文鱼": {"salmon"}, "鳕鱼": {"cod"}, "金枪鱼": {"tuna"}, "鱼肉": {"cod", "salmon", "tuna"},
}


def ingredient_references(label, foods):
    """只核实已选菜名或已分类饮食档案中的目录名称，不从聊天推断用餐意图。"""
    matches = [choices for name, choices in _NAMED.items() if name in label]
    for key, food in foods.items():
        name = food["name"].split("（", 1)[0]
        if len(name) > 1 and name in label:
            matches.append({key})
    return matches


def missing_main_ingredients(title, ids):
    return [name for name, choices in _NAMED.items() if name in title and not ids.intersection(choices)]


def check_recipe(recipe, parts, foods):
    ids = {p["food_id"] for p in parts}
    title = recipe.get("dish_name")
    if title is not None:
        if not isinstance(title, str) or not re.fullmatch(r"[\u3400-\u9fffA-Za-z0-9·（）() -]{1,30}", title):
            raise ValueError("菜名只写用户提到的短名称，其他情况按配料生成。")
        missing = missing_main_ingredients(title, ids)
        if missing:
            raise ValueError("菜名与成分不一致，请核实 " + "、".join(missing) + "，或省略菜名。")
    method = recipe.get("preparation")
    if method is not None and method not in PREPARATIONS:
        raise ValueError("请选择可核对的做法。")
    if method in {"salad", "sandwich", "no_cook"}:
        if any(foods[k]["state"] == "raw" and foods[k]["category"] not in {"fruit", "nuts", "seasoning"}
               and k not in {"tomato", "cucumber", "lettuce", "carrot", "cilantro", "onion", "pepper"}
               or k == "tofu" for k in ids):
            raise ValueError("免开火餐不能使用需熟制的原料，请换已熟制品并核对包装。")
    if method == "sandwich" and not ids.intersection({"bread", "bagel"}):
        raise ValueError("做三明治还缺面包。")
    if method == "stir_fry" and not ids.intersection({"oil", "sesame_oil"}):
        raise ValueError("炒菜请计入实际使用的油，或改用不需加油的做法。")


def _basic_quantity(grams, portion, unit):
    """整份和半份的旧口径。保留完整算法供已发布餐单复算。"""
    ratio = grams / portion
    if unit == "小碗" and .2 <= ratio < .875:
        # 盛饭时 55 g 和 110 g 差了一倍。按碗的分数表达，不能都舍入成半碗。
        return min(((.25, "四分之一小碗"), (1 / 3, "三分之一小碗"), (.5, "半小碗"),
                    (2 / 3, "三分之二小碗"), (.75, "四分之三小碗")),
                   key=lambda choice: abs(ratio - choice[0]))[1]
    if ratio < .32:
        return "少量"
    halves = max(1, round(ratio * 2))
    n, half = divmod(halves, 2)
    whole = "零一两三四五六七八九十"[n] if n <= 10 else str(n)
    return "半" + unit if n == 0 else whole + unit + ("半" if half else "")


_BOWL_BASIS = {
    "rice": "生米", "brown_rice": "生米", "cooked_rice": "熟饭", "cooked_brown_rice": "熟饭",
    "quinoa": "熟藜麦", "oats": "燕麦片干重", "wheat_noodles": "面条干重",
    "rice_noodles": "熟粉", "dry_rice_noodles": "干粉", "vermicelli": "粉丝干重",
}
_BOWL_FRACTIONS = ((1 / 4, "四分之一"), (1 / 3, "三分之一"), (1 / 2, "半"),
                   (2 / 3, "三分之二"), (3 / 4, "四分之三"))


def _weight(grams, basis):
    # 与 ingredients 记录的克重精度相同。生米和熟饭不可直接互换。
    amount = f"{grams:.3f}".rstrip("0").rstrip(".")
    if amount == "0" and grams > 0:
        amount = "不足 0.001"
    return f"（{basis} {amount} 克）"


def _quantity(grams, portion, unit, *, basis="用量", legacy_bowls=False):
    """整碗、半碗沿用简写。其余按常用分数近似，旁注本次核算的实际重量。"""
    ratio = grams / portion
    if legacy_bowls or unit not in {"小碗", "碗"} or (ratio * 2).is_integer():
        return _basic_quantity(grams, portion, unit)
    count = int(ratio)
    remainder = round(ratio - count, 10)
    whole = lambda n: "零一两三四五六七八九十"[n] if n <= 10 else str(n)
    if remainder < .2:
        phrase = whole(count) + unit + "多一点" if count else "少量"
    elif remainder > .8:
        phrase = "不到" + whole(count + 1) + unit
    else:
        fraction, label = min(_BOWL_FRACTIONS, key=lambda row: abs(remainder - row[0]))
        if abs(remainder - fraction) > .05 + 1e-9:
            half = whole(count) + unit + "半" if count else "半" + unit
            phrase = "不到" + half if remainder < .5 else half + "多一点"
        elif label == "半":
            phrase = whole(count) + unit + "半" if count else "半" + unit
        else:
            phrase = (whole(count).replace("两", "二") + "又" if count else "") + label + unit
        if 1e-9 < abs(remainder - fraction) <= .05 + 1e-9:
            phrase = "约" + phrase
    return phrase + _weight(grams, basis)


def _unit(fid, foods):
    return _UNITS.get(fid, (_SHORT.get(fid, foods[fid]["name"]), foods[fid]["default_portion_g"], "份"))


def _single(fid, amounts, foods, *, legacy_bowls=False):
    name, nominal, unit = _unit(fid, foods)
    if fid == "egg":
        name = "熟鸡蛋"
    if fid == "tofu":
        name = "熟豆腐"
    return name + _quantity(amounts[fid], nominal, unit, basis=_BOWL_BASIS.get(fid, "用量"),
                            legacy_bowls=legacy_bowls)


def _composition(scene, amounts, foods, recipe, *, recorded=False, legacy_bowls=False):
    """先确定使用了哪些主食、配菜和主料，再按其实际克数映射口头份量。"""
    groups = defaultdict(list)
    for k in amounts:
        groups[foods[k]["category"]].append(k)
    ids = set(amounts)
    simple = lambda key: _SHORT.get(key, _unit(key, foods)[0])
    single = lambda key: _single(key, amounts, foods, legacy_bowls=legacy_bowls)
    prepared = recipe.get("preparation")
    has_oil = bool(ids & {"oil", "sesame_oil"})
    has_broth = bool(groups["broth"])
    noodles = [k for k in groups["grain"] if k in _NOODLES]
    protein = groups["protein"] + groups["legume"]
    veg = [k for k in groups["vegetable"] if k != "cilantro"]
    method = prepared or ("soup" if has_broth else "stir_fry" if has_oil else "boil")
    seasoning = ("蒜香" if "garlic" in ids else "") + ("香辣" if ids & {"chili_powder", "chili"} else "")
    staples = groups["grain"] + groups["starch"]
    extras = groups["dairy"] + groups["nuts"] + groups["fruit"]
    title = recipe.get("dish_name")
    main = []
    if (scene == "convenience" and method != "sandwich") or method == "no_cook":
        main = [single(k) for k in staples + protein + veg + extras]
    elif method == "sandwich":
        bread = next(k for k in staples if k in {"bread", "bagel"})
        sandwiches = _quantity(amounts[bread], 60 if bread == "bread" else 90, "份")
        filling = protein + veg + (["cheddar"] if "cheddar" in ids else [])
        main = [(title or "".join(simple(k) for k in filling[:3]) + "三明治") + sandwiches]
        main += [single(k) for k in staples + extras if k not in {bread, "cheddar"}]
    elif noodles:
        noodle = noodles[0]
        name, nominal, unit = _unit(noodle, foods)
        designation = "".join(simple(k) for k in protein[:2])
        if not designation and veg:
            designation = simple(veg.pop(0))
        if not title:
            designation = designation.replace("牛肉片", "牛肉")
            if method == "stir_fry":
                ending = "炒" + name
            elif has_broth or method == "soup":
                ending = {"米粉": "汤粉", "细面": "汤面"}.get(name, "汤" + name)
            else:
                ending = ("拌" if method == "salad" else "") + name
            title = seasoning + designation + ending
        basis = _BOWL_BASIS.get(noodle, "用量")
        quantity = _quantity(amounts[noodle], nominal, unit, basis=basis, legacy_bowls=legacy_bowls)
        # 一份汤粉里的粉量不能换算成整碗菜的数量，更不是让人点一碗半外卖。
        if recorded and unit == "碗":
            kind = "熟粉" if noodle == "rice_noodles" else "干重"
            main.append(f"{title}（{kind}约 {amounts[noodle]:g} 克）")
        elif unit == "碗" and scene in {"takeaway", "canteen"} and amounts[noodle] < nominal * 1.75:
            size = "，粉面少放" if amounts[noodle] < nominal * .8 else "，粉面加量" if amounts[noodle] > nominal * 1.2 else ""
            weight = "" if legacy_bowls or amounts[noodle] == nominal else _weight(amounts[noodle], basis)
            main.append(title + "一碗" + size + weight)
        else:
            main.append(title + quantity)
        if veg:
            main.append("配" + "和".join(simple(k) for k in veg[:3]) + _quantity(sum(amounts[k] for k in veg), 150, "份"))
        main += [single(k) for k in staples + extras if k not in noodles]
    else:
        # 油、盐、调味品只描述做法，不被说成需要在窗口单点的菜。
        ordered = [k for k in protein if k not in {"boiled_egg", "cooked_chicken", "tuna", "edamame"}]
        ready = [k for k in protein if k not in ordered]
        if not ordered and (veg or has_broth) and ready and not staples:
            ordered, ready = ready, []
        if ordered:
            main_part = ordered[0]
            garnish = veg.pop(0) if veg else None
            p = "和".join(simple(k) for k in ordered[:2])
            v = simple(garnish) if garnish else ""
            if title:
                dish = title
            elif method == "stir_fry":
                dish = seasoning + (v + "炒" + p if v else "清炒" + p)
            elif method == "soup" or (method == "boil" and (v or len(ordered) > 1)):
                filling = "".join("蛋花" if k == "egg" else simple(k) for k in ordered[:2])
                dish = seasoning + v + filling + "汤"
            elif method == "boil" and main_part == "egg":
                dish = "水煮蛋"
            elif method == "salad":
                dish = seasoning + v + "拌" + p
            else:
                dish = seasoning + v + _FORM[method] + p
            if dish == "水煮蛋":
                main.append(dish + _quantity(amounts["egg"], 50, "个"))
            else:
                target = 100 if main_part != "tofu" else 150
                main.append(dish + _quantity(sum(amounts[k] for k in ordered), target, "份"))
        if veg:
            prefix = "清炒" if has_oil and method == "stir_fry" else "凉拌" if method == "salad" else "白灼"
            main.append((title if title and not ordered else prefix + "和".join(simple(k) for k in veg[:3]))
                        + _quantity(sum(amounts[k] for k in veg), 150, "份"))
        if has_broth and not ordered:
            broth = _quantity(sum(amounts[k] for k in groups["broth"]), 200, "小碗",
                              basis="汤底", legacy_bowls=legacy_bowls)
            main.append(("牛肉汤" if "beef_broth" in ids else "鸡汤") + broth)
        main += [single(k) for k in staples + ready + extras]
    if not main:
        main = [single(k) for k in amounts]
    suffix = (r"(?:少量|[零一两三四五六七八九十半分之0-9]+(?:小碗|小盒|小把|小罐|小份|份|碗|个|片|包|杯|根)半?)$"
              if legacy_bowls else
              r"(?:少量|(?:约|不到)?[零一二两三四五六七八九十半分之又0-9]+(?:小碗|小盒|小把|小罐|小份|份|碗|个|片|包|杯|根)半?(?:多一点)?)"
              r"(?:（[\u3400-\u9fff]+ (?:不足 )?\d+(?:\.\d+)? 克）)?$")
    label = title or re.sub(suffix, "", main[0])
    return label, "，".join(main), method


def _instruction(scene, ids, foods, method, title):
    if scene == "convenience":
        return "先看主食和熟食区，选能直接吃的包装或让店员加热。结账前看配料表和总价。", None
    if scene == "takeaway":
        note = "汤和粉面分装，配菜照常" if ids & _NOODLES and method == "soup" else "酱汁分装"
        return f"搜「{title}」，核对主食和配菜，备注「{note}」。下单前看含配送和打包费的总价。", None
    if scene == "canteen":
        return ("先看面档，问清汤底和配菜。" if ids & _NOODLES else "先看家常菜或套餐窗口，按当天供应点，先问价格。"), None
    raw = {key for key in ids if foods[key]["state"] == "raw" and foods[key]["category"] not in {"fruit", "nuts", "seasoning"}}
    grain = ids & {"rice", "brown_rice"}
    long = {k for k in ids if foods[k]["category"] == "legume"}
    lead = []
    if grain:
        lead.append("先淘米并按电饭锅说明煮饭")
    elif ids & {"cooked_rice", "cooked_brown_rice", "quinoa"}:
        lead.append("用备好的熟饭，按需热透")
    if long:
        lead.append("干豆提前浸泡，换水彻底煮熟")
    if ids & _NOODLES:
        lead.append("按包装说明煮面或粉，熟制品按需复热")
    if "oats" in ids:
        lead.append("燕麦加水按包装说明煮成粥")
    if "sweet_potato" in ids:
        lead.append("红薯洗净切块蒸熟")
    if "corn" in ids:
        lead.append("玉米煮熟")
    if "potato" in ids:
        lead.append("土豆去皮切块煮熟")
    primary = [k for k in ids if foods[k]["category"] == "protein"]
    vegetables = [k for k in ids if foods[k]["category"] == "vegetable"]
    show = lambda k: _SHORT.get(k, _unit(k, foods)[0])
    veg = "、".join(map(show, vegetables))
    main = "、".join("鸡蛋" if k == "egg" else show(k) for k in primary)
    if method in {"no_cook", "sandwich", "salad"} or not raw and not (ids & {"tofu", "oil"}):
        ready = []
        if any(foods[k]["category"] == "fruit" for k in ids):
            ready.append("水果洗净后搭配")
        if any(foods[k]["state"] in {"ready_to_eat", "cooked"} for k in ids):
            ready.append("即食和熟制品按包装说明食用")
        prep = {"salad": "洗净可生食的配菜，切块后与熟食拌匀",
                "sandwich": "洗净配菜，切片后将熟食和蔬菜夹进面包"}.get(method, "，".join(ready) or "核实配料和份量")
        duration = 8 if method in {"sandwich", "salad"} else 5
    elif not (main or veg) and lead:
        prep = "按实际盛出的量分装"
        duration = 10
    else:
        item = main or veg or title
        side = f"，再下{veg}翻炒至熟" if main and veg else ""
        remaining = f"，{veg}另焯熟" if main and veg else ""
        prep = {
            "stir_fry": f"热锅下油，把{item}炒熟" + side,
            "steam": f"{item}切块，上汽后蒸透" + remaining,
            "braise": f"{item}切块加水，小火炖至熟软" + remaining,
            "soup": f"汤底煮开，放入{item}煮透" + (f"，再下{veg}煮熟" if main and veg else ""),
            "roast": f"预热烤箱，将{item}分批烤熟" + remaining,
            "boil": f"{item}分批煮熟" + remaining,
        }[method]
        if primary == ["egg"] and method == "stir_fry" and vegetables:
            side = "、".join(map(show, vegetables[1:]))
            prep = f"鸡蛋打散，热锅下油炒至凝固后盛出，{show(vegetables[0])}切好炒熟，再倒回鸡蛋翻匀"
            if side:
                prep += f"，{side}用余油另炒熟"
        elif "egg" in ids and title.endswith("汤"):
            filling = "、".join(show(k) for k in [*primary, *vegetables] if k != "egg")
            prep = (f"水开后先煮熟{filling}，" if filling else "水开后") + "淋入打散的蛋液，煮至完全凝固"
        duration = {"stir_fry": 15, "steam": 20, "braise": 50, "roast": 35}.get(method, 15)
    lead.append(prep)
    return "，".join(lead) + "。", max(duration, 35 if grain else 0, 60 if long else 0,
                                   20 if ids & {"potato", "corn", "sweet_potato"} else 0)


def _replacement(parts, scene, blocked, totals, limit, foods, prices, recipe, *, legacy_bowls=False):
    """只在原用途和场景内挑备选。替换后重算，原方案的金额不会被备选替换。"""
    ids = {p["food_id"] for p in parts}
    pools = {
        "protein": ("chicken", "tofu", "egg", "pork", "beef", "cod", "shrimp", "salmon"),
        "protein_ready": ("boiled_egg", "cooked_chicken", "edamame", "tuna", "cooked_chickpea"),
        "veg": ("bok_choy", "cabbage", "broccoli", "spinach", "cauliflower", "zucchini",
                "napa_cabbage", "mushroom", "tomato", "carrot"),
        "drink": ("milk", "soy_milk", "yogurt", "greek_yogurt"),
        "grain": ("bread", "cooked_corn", "baked_sweet_potato", "bagel"),
        "rice": ("cooked_rice", "cooked_brown_rice", "quinoa"),
        "raw_grain": ("rice", "brown_rice"),
        "noodles": ("rice_noodles", "dry_rice_noodles", "wheat_noodles", "vermicelli"),
        "fruit": ("banana", "apple", "orange", "pear", "peach"),
    }
    if scene == "convenience":
        # 赶车时优先替换整盒饮品、水果和即食主食。不默认店里供应散装豆类。
        pools = {k: pools[k] for k in ("drink", "fruit", "grain")} | {
            "protein_ready": ("boiled_egg", "cooked_chicken")}
    for group, candidates in pools.items():
        old = next((p for p in parts if p["food_id"] in candidates), None)
        if old is None:
            continue
        old_id = old["food_id"]
        choices = []
        for new_id in candidates:
            if (new_id in ids or new_id in blocked or scene not in foods[new_id]["available_scenes"]
                    or any(foods[k].get("family_id", k) == foods[new_id].get("family_id", new_id) for k in ids)):
                continue
            grams = _unit(new_id, foods)[1]
            if new_id == "egg":
                grams = 100
            elif new_id == "bread":
                grams = 90
            if new_id == "tofu":
                grams = 150
            if group in {"rice", "raw_grain", "veg"}:
                grams = old["grams"]
            elif group == "noodles":
                grams = round(grams * old["grams"] / _unit(old_id, foods)[1], 1)
                if not 0 < grams <= 3000:
                    continue
            new = {"food_id": new_id, "grams": grams}
            candidate = [new if part is old else part for part in parts]
            try:
                check_recipe(recipe, candidate, foods)
            except ValueError:
                continue
            updated = calculate_components(candidate, scene, foods, prices)
            if updated["cost_rmb"] is None or limit is not None and updated["cost_rmb"] > limit:
                continue
            difference = abs(updated["energy_kcal"] - totals["energy_kcal"]) + 6 * abs(updated["protein_g"] - totals["protein_g"])
            choices.append((difference, new_id, grams, updated, candidate))
        if choices:
            _, key, grams, updated, candidate = min(choices)
            name = _SHORT.get(old_id, _unit(old_id, foods)[0])
            if old_id == "egg":
                name = "鸡蛋"
            basic = _single(key, {key: grams}, foods, legacy_bowls=legacy_bowls)
            if group == "protein" and key != "egg":
                basic = _SHORT[key] + "一份"
            if scene == "home":
                basic = _unit(key, foods)[0] + f"约 {grams:g} 克"
            math_note = f"替换后这餐约 {updated['cost_rmb']:g} 元"
            if scene in {"canteen", "takeaway"}:
                amounts = defaultdict(float)
                for part in candidate:
                    amounts[part["food_id"]] += part["grams"]
                _, order, _ = _composition(scene, amounts, foods, recipe, legacy_bowls=legacy_bowls)
                return f"没有{name}时，可改点{order}。{math_note}。"
            return f"没有{name}可换{basic}，其他照旧。{math_note}。"
    return ""


def build_serving(parts, scene, totals, recipe, *, blocked=(), limit=None, recorded=False,
                  allow_alternative=True, legacy_bowls=False):
    foods, prices, sources = load_foods(), load_prices(), load_sources()
    check_recipe(recipe, parts, foods)
    amounts = defaultdict(float)
    for part in parts:
        amounts[part["food_id"]] += part["grams"]
    title, order, method = _composition(scene, amounts, foods, recipe, recorded=recorded, legacy_bowls=legacy_bowls)
    if recorded:
        tip, minutes = "按已吃的份量拆算，主食、配料和用油可继续补充。", None
    else:
        tip, minutes = _instruction(scene, amounts.keys(), foods, method, title)
    ref = sources["USDA_SR28"]
    page = ref.get("catalog_page", ref["url"])
    ingredients = []
    for key, grams in amounts.items():
        row = foods[key]
        ingredients.append(dict(food_id=key, name=row["name"], grams=round(grams, 3),
                                basis=preparation_note(row), source_id=row["source_id"],
                                source_code=row["source_food_code"], source_url=page,
                                energy_kcal=round(grams * row["nutrients_per_100g"]["energy_kcal"] / row["basis_g"], 2)))
    credits = [dict(title="美国农业部 SR28 食物成分表", url=page,
                    support="每 100 克可食部成分，按实际用量换算。原始编号 " + "、".join(i["source_code"] for i in ingredients) + "。")]
    notes = []
    if not recorded:
        market = sources["YINGKOU_20260721"]
        credits.append(dict(title=market["publisher"] + " · " + market["version"], url=market["url"],
                            support="历史食材价格仅作参考，加工与场景系数为假设，未取得当天报价。"))
    if recipe.get("dish_name") or set(amounts) & _NOODLES:
        notes.append("按所列主料和份量拆算，实际差异主要来自主食量、汤底与用油。")
    if set(amounts) & {"rice", "brown_rice", "cooked_rice", "cooked_brown_rice"}:
        notes.append("一小碗按约 150 克熟饭估，生米约 55 克，吸水量会有差异。")
    if set(amounts) & {"rice_noodles", "dry_rice_noodles"}:
        notes.append("一碗米粉按约 230 克熟粉或 90 克干粉估，宽粉、细粉吸水量不同。")
    if any(foods[k]["category"] == "broth" for k in amounts):
        notes.append("汤底按实际喝下的量估，餐馆调味和含盐量差异较大。")
    if scene == "convenience":
        notes.append("按常见小包装估，营养与价格以实际标签为准。")
    if scene == "home" and any(foods[k]["category"] == "legume" for k in amounts):
        notes.append("备餐时间不含干豆浸泡。")
    alternative = ""
    if allow_alternative and not recorded and not recipe.get("dish_name"):
        alternative = _replacement(parts, scene, set(blocked), totals, limit, foods, prices, recipe,
                                   legacy_bowls=legacy_bowls)
    return dict(title=title, order=order, alternative=alternative, method=tip, minutes=minutes,
                assumptions=notes, ingredients=ingredients, sources=credits)
