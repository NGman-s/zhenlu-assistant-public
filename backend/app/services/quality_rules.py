"""Conservative review prompts. No rule writes medical content or infers a diagnosis."""
from __future__ import annotations

import re
from decimal import Decimal

from app.constants import FIELD_LABELS, UNMENTIONED
from app.models import ConsultationSession, new_id
from app.providers.dialogue import explicit_role

_MEASUREMENT = re.compile(
    r"(?<![\d./／~～-])(\d{1,8}(?:\.\d{1,6})?)\s*(°C|℃|度|毫克|mg|克|g|毫升|ml|片|粒|天|周|小时|分钟|次|%)"
    r"(?![a-z]|\s*[/／])",
    re.IGNORECASE,
)
_UNITS = {"°c": "℃", "度": "℃", "mg": "毫克", "g": "克", "ml": "毫升"}


def _measurements(text: str) -> dict[str, set[Decimal]]:
    result: dict[str, set[Decimal]] = {}
    for match in _MEASUREMENT.finditer(text):
        number, unit = match.groups()
        if unit == "度" and not re.search(r"体温|发烧|发热|高烧|低烧", text[max(0, match.start() - 12):match.start()]):
            continue
        unit = _UNITS.get(unit.lower(), unit)
        value = Decimal(number)
        if unit == "克":
            unit, value = "毫克", value * 1000
        result.setdefault(unit, set()).add(value)
    return result


def _polarity(key: str, text: str) -> int:
    if re.search(r"不详|不清|不记得|不确定|可能|待核|不肯定|不知|待查|疑似|[?？]", text):
        return 0
    if re.search(r"家属|家人|家族|父亲|母亲|爸爸|妈妈|我爸|我妈|孩子|儿子|女儿|配偶|丈夫|妻子|医生说", text):
        return 0
    if key == "allergy_history":
        if text.count("过敏") > 1:
            return 0
        if re.search(r"(?:否认|没有|无|未发现|没|未见).{0,6}过敏|不过敏|^无[。.]?$", text):
            return -1
        if "过敏" in text:
            return 1
    if key == "medication_history":
        if re.search(r"未停|没(?:有)?停|不停|不能停|不建议停|停药后.{0,5}恢复|准备停|计划停", text):
            return 0
        stopped = re.search(r"停(?:了|用|药|服)|(?:不再|没(?:有)?|未)(?:服用|用药|吃药|服药)|^无[。.]?$", text)
        ongoing = re.search(r"(?:目前|仍|现|还|一直|规律|每天|正在|继续|长期|每日)[^不没未无]{0,5}(?:服用|服药|用药|吃药)|服用中", text)
        if bool(stopped) != bool(ongoing):
            return -1 if stopped else 1
    return 0


def issue(key: str, kind: str, message: str, draft_value: str, evidence: list[dict], *,
          origin: str = "rules") -> dict:
    return {"id": new_id(), "field_key": key, "label": FIELD_LABELS[key],
            "kind": kind, "origin": origin, "message": message, "draft_value": draft_value,
            "evidence": evidence, "resolution": None}


def _quote(segment) -> dict:
    return {"kind": "segment", "segment_id": segment.id, "seq": segment.seq, "text": segment.text}


def check_fields(session: ConsultationSession, previous: dict | None) -> list[dict]:
    segments = {s.id: s for s in session.transcript.segments}
    prior = {f["key"]: f["value"] for f in previous["fields"]} if previous else {}
    issues = []
    for field in session.draft.fields:
        key, value = field.field_key, field.value.strip()
        if key not in FIELD_LABELS:
            continue
        if not value or value == UNMENTIONED:
            issues.append(issue(key, "missing", "本项未提及，请确认是否需要补问。", value, []))
            continue
        ids = field.source_segment_ids or []
        sources = [segments[sid] for sid in ids if sid in segments]
        if not sources or len(sources) != len(ids):
            issues.append(issue(key, "missing_source", "缺少可定位的原文来源，请核实记录依据。", value, []))

        # Compare like units only. Different numbers can be valid at different times.
        measurements = [(s, _measurements(s.text)) for s in sources]
        for unit, recorded in _measurements(value).items():
            matching = [(s, values[unit]) for s, values in measurements if unit in values]
            if matching and not recorded.issubset(set.union(*(values for _, values in matching))):
                issues.append(issue(key, "number_mismatch", f"草稿中的数值（{unit}）与引用句不一致，请核对单位和时间。",
                                    value, [_quote(s) for s, _ in matching[:2]]))

        if key not in ("allergy_history", "medication_history"):
            continue
        polarity = _polarity(key, value)
        if polarity:
            for segment in segments.values():
                if (explicit_role(segment.speaker, segment.text) == "患者"
                        and _polarity(key, segment.text) == -polarity):
                    issues.append(issue(key, "statement_conflict", "患者陈述与草稿表述可能有出入，请核对对象及时间。",
                                        value, [_quote(segment)]))
                    break
        old = prior.get(key, "").strip()
        if old and old not in (UNMENTIONED, value):
            # A change of medication is not necessarily an error.
            evidence = {"kind": "previous", "text": old, "field_key": key,
                        "session_id": previous["session_id"], "record_id": previous["record_id"],
                        "version": previous["version"], "confirmed_at": previous["confirmed_at"]}
            opposite = polarity and _polarity(key, old) == -polarity
            issues.append(issue(key, "history_conflict" if opposite else "history_change",
                                "与上次确认记录的表述可能矛盾，请核对。" if opposite else
                                "与上次确认记录的文字有变化，请核实本次情况。",
                                value, [evidence, *[_quote(s) for s in sources[:1]]]))
    return issues
