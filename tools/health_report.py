"""Use only the structured, confirmed report protocol for visit notes and checks."""
from __future__ import annotations

from unicodedata import normalize

from core.report_state import effective_report_rows
from core.schemas import UserHealthProfile
from tools.report_text import contains_identifier, parse_confirmed_row, report_changes, without_report_rows


def _label(name: str) -> str:
    return "".join(normalize("NFKC", name).casefold().split())


def visit_labs(profile: UserHealthProfile) -> list[dict]:
    """Preserve entered precision, unknown units, non-scalar results and collection dates."""
    rows = effective_report_rows(profile)
    selected = [{
        "name": row["name"], "date": row["date"] or None, "value": row["value"],
        "unit": row["unit"], "reference_range": row["reference"] or None,
    } for row in rows]
    # A scalar projection (LabMetric) has no collection date. Do not repeat a
    # report item as an undated lab. Independent manual entries remain intact.
    covered = {_label(row["name"]) for row in rows}
    return selected + [item.model_dump(mode="json") for item in profile.labs
                       if _label(item.name) not in covered]


def visit_sources(source_texts: list[str]) -> list[str]:
    """Only surrounding user statements may be quoted as the reason for a visit."""
    # Some older sessions include a constraint payload split after the first separator.
    # Its header has already been removed, so exclude it using the exact parent record.
    fragments = {text.split("｜", 1)[1].strip() for text in source_texts
                 if "｜" in text and (report_changes(text) or parse_confirmed_row(text))}
    return [content for text in source_texts
            if text not in fragments and not parse_confirmed_row(text) and (content := without_report_rows(text))]


# Only structured lab labels are normalized here. The subject, time, testing
# context and whether an utterance is a correction are the expert's decisions.
LAB_DOMAINS = {
    "uric_acid": {"尿酸", "血尿酸", "血清尿酸", "尿酸(ua)", "血尿酸(ua)", "尿酸(sua)", "ua", "sua", "uricacid"},
    "glucose": {"血糖", "空腹血糖", "葡萄糖", "血清葡萄糖", "空腹血浆葡萄糖", "空腹葡萄糖",
                "血糖(glu)", "葡萄糖(glu)", "空腹血糖(glu)", "空腹血糖(fpg)", "glu", "fpg", "fbg", "glucose"},
    "blood_pressure": {"血压", "血压(bp)", "bp", "收缩压", "舒张压", "sbp", "dbp"},
}


def lab_domain(name: str) -> str | None:
    """Resolve an exact structured project label, without parsing conversation text."""
    token = "".join(normalize("NFKC", name).casefold().split())
    return next((key for key, labels in LAB_DOMAINS.items() if token in labels), None)


def replaced_domains(text: str) -> set[str]:
    return {domain for row in report_changes(text) if row["action"] != "add"
            for label in (row["original_name"], row["name"]) if (domain := lab_domain(label))}


def relocate_observation(previous: dict, profile: UserHealthProfile, observation: dict) -> dict | None:
    """Only rebind a shifted index when the complete source record still exists."""
    path = observation.get("source_path") or ""
    parts = path.split(".")
    root = parts[0]
    if root not in {"labs", "constraints"} or len(parts) < 2 or not parts[1].isascii() or not parts[1].isdigit():
        return observation
    index = int(parts[1])
    prior = previous.get("fields", {}).get(root, [])
    if index >= len(prior):
        return observation
    old = prior[index]
    now = ([row.model_dump(mode="json") for row in profile.labs] if root == "labs" else profile.constraints)
    if index < len(now) and old == now[index]:
        return observation
    matches = [i for i, record in enumerate(now) if record == old]
    if len(matches) != 1:
        return None
    parts[1] = str(matches[0])
    return {**observation, "source_path": ".".join(parts)}


def report_transition(previous: dict, profile: UserHealthProfile) -> bool:
    """Compare effective report rows, including amendments received during a team turn."""
    def records(lines):
        return [item for item in lines if parse_confirmed_row(item)]
    earlier = records(previous.get("fields", {}).get("constraints", []))
    current = records(profile.constraints)
    if earlier != current:
        return True
    if not report_changes(profile.raw_text):
        return False
    from hashlib import sha256
    return previous.get("raw_text_sha256") != sha256(profile.raw_text.encode("utf-8")).hexdigest()


def matches_lab_display(value: object, lab: dict) -> bool:
    """Check an exact display serialization of a complete three- or four-field lab.

    This is an equality check against the current source, never a parser of
    free-form text. A non-null flag or extension cannot be silently dropped.
    """
    if not isinstance(value, str) or value.count("｜") not in (2, 3):
        return False
    fields = {"name", "unit", "value", "reference_range"}
    if any(v is not None for key, v in lab.items() if key not in fields):
        return False
    if any("｜" in (lab.get(field) or "") for field in ("name", "unit", "reference_range")):
        return False
    result = lab["value"]
    numbers = {str(result)}
    if result.is_integer():
        numbers.add(str(int(result)))
    interval = lab.get("reference_range")
    suffix = "｜参考区间 " + interval if interval else ""
    return any(value == "｜".join((lab["name"], number, lab["unit"])) + suffix for number in numbers)


def lab_retry_fields(profile: UserHealthProfile, item: dict) -> dict | None:
    """Point a failed report citation back to a single unambiguous current row."""
    if item.get("subject") != "self" or item.get("domain") not in ("uric_acid", "glucose"):
        return None
    if not (item.get("source_path") or "").startswith("labs."):
        return None
    choices = [(i, lab) for i, lab in enumerate(profile.labs) if lab_domain(lab.name) == item["domain"]]
    if len(choices) != 1:
        return None
    index, lab = choices[0]
    if not any(_label(row["name"]) == _label(lab.name) for row in effective_report_rows(profile)):
        return None
    return {"domain": item["domain"], "name": lab.name, "source_path": f"labs.{index}.value",
            "source_value": lab.value, "value": lab.value, "unit": lab.unit}


def visit_receipt(profile: UserHealthProfile, args: dict, source_texts: list[str]) -> dict:
    """Separate a verified user quote from an explicitly confirmed lab record."""
    concern = args.get("concern")
    if not isinstance(concern, str) or not concern.strip():
        raise ValueError("concern必填")
    sources = visit_sources(source_texts)
    identified = not contains_identifier(concern) and any(concern in text for text in sources)
    notes = [quote for quote in args.get("notes", []) if quote.strip() and quote != concern
             and not contains_identifier(quote) and any(quote in text for text in sources)]
    grounded = identified or bool(notes)
    labs = [lab for lab in visit_labs(profile)
            if not any(contains_identifier(v) for v in lab.values() if isinstance(v, str))]
    report_only = not grounded and bool(labs) and bool(effective_report_rows(profile))
    ready = grounded or report_only
    result = {"status": "ready" if ready else "unverified", "brief": {
        "user_concern": concern if identified else None,
        "provided_labs": labs,
        "provided_medications": [med for med in profile.medications if not contains_identifier(med)],
        "notes": notes,
        "questions_to_clarify": [q.strip() for q in args.get("questions", [])
                                 if q.strip() and not contains_identifier(q)] if grounded else [],
        "boundary": "就诊前请对照原始报告、当前药盒或处方核实，未记录的项目仍待补充。",
    }}
    if report_only:
        result["scope"] = "confirmed_records_only"
        result["brief"]["boundary"] = "只整理了已核对的检查和已提供的用药。主诉和备注未能与原话核对，就诊前请补充并携带原件。"
        result["message"] = ("已生成可复制的检查资料清单。没有采用改述的主诉、备注或问题。"
                            "如需补充请用用户当轮就诊请求中的连续短引作为 concern，再调用一次。没有建立个人档案或预约。")
    elif not ready:
        result["message"] = ("未生成清单。请将 concern 换成用户本人就诊请求中的一小段连续原话后重试，"
                             "不要改写，不要摘录报告结果。无法核对时说明清单尚未生成。")
    else:
        result["message"] = "就诊要点可在「提醒」查看。仅保留有对应原话的主诉与备注，未建立个人档案或预约。"
    return result
