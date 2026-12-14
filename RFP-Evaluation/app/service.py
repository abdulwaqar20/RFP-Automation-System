"""Answers, company profile pre-fill (plan stage 14) and profile updates (stage 17).

Profile values by question type:
    number_series  {"FY 2024-25": 120000000, ...}   per financial year: never goes stale, merged across RFPs
    count / number {"value": 18}                     pre-filled only if confirmed in the last 180 days
    yes_no         {"option": "yes"}                 180 days
    checklist      {"option": "have"}                365 days (documents such as certificates expire)
Readiness answers are specific to one RFP and are not stored in the profile.
Pre-filled answers are suggestions: they count only after the manager confirms them.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from rfp_pipeline.evaluate import evaluate

from .store import Store

FRESH_DAYS = {"count": 180, "number": 180, "yes_no": 180, "checklist": 365}


class AnswerError(ValueError):
    pass


def _fresh(updated_at: str, days: int) -> bool:
    return datetime.fromisoformat(updated_at) >= datetime.now(timezone.utc) - timedelta(days=days)


def prefill(q: dict, profile: dict[str, dict]) -> dict | None:
    entry = profile.get(q.get("profile_key") or "")
    if not entry:
        return None
    v = entry["value"]
    if q["type"] == "number_series":
        values = {fy: v[fy] for fy in q["fields"] if isinstance(v, dict) and fy in v}
        if not values:
            return None
        return {"option": "value", "values": values, "missing": [fy for fy in q["fields"] if fy not in values],
                "updated_at": entry["updated_at"]}
    days = FRESH_DAYS.get(q["type"])
    if days is None or not _fresh(entry["updated_at"], days):
        return None
    if q["type"] in ("count", "number") and "value" in v:
        return {"option": "value", "value": v["value"], "updated_at": entry["updated_at"]}
    if "option" in v and v["option"] in q["options"]:
        return {"option": v["option"], "updated_at": entry["updated_at"]}
    return None


def clean_answer(q: dict, body: dict) -> dict:
    """Validates an answer against its question; raises AnswerError with a readable message."""
    option = body.get("option")
    if option not in q["options"]:
        raise AnswerError(f"option must be one of {q['options']}")
    answer = {"option": option, "comment": str(body.get("comment") or "")[:2000],
              "from_profile": bool(body.get("from_profile"))}
    if option == "value":
        if q["type"] == "number_series":
            values = body.get("values") or {}
            cleaned = {}
            for fy in q["fields"]:
                raw = values.get(fy)
                if raw in (None, ""):
                    continue
                try:
                    cleaned[fy] = float(str(raw).replace(",", ""))
                except ValueError:
                    raise AnswerError(f"{fy}: '{raw}' is not a number") from None
                if cleaned[fy] < 0:
                    raise AnswerError(f"{fy}: amount cannot be negative")
            answer["values"] = cleaned
        else:
            try:
                answer["value"] = float(str(body.get("value")).replace(",", ""))
            except (TypeError, ValueError):
                raise AnswerError("value must be a number") from None
            if answer["value"] < 0:
                raise AnswerError("value cannot be negative")
    return answer


def method_of(result: dict) -> dict | None:
    m = next((f for f in result["findings"] if f["category"] == "EVAL_METHOD" and "technical_marks" in f["data"]),
             None)
    return m["data"] if m else None


# ---- reviewer decisions ---------------------------------------------------------------------------------------
# When the RFP does not state a clear minimum (CDNS eligibility 4: "similar implementation ... for at least three (3)
# years": three projects, or three years?), the app does not guess: a reviewer reads the RFP and sets the minimum.
# The decision is stored apart from the company's answer (it is about the RFP, not the company), is logged in the
# question's history, and is never copied to the company profile.

def decidable(q: dict) -> bool:
    """A mandatory number question whose minimum the RFP does not state clearly."""
    return (q["mandatory"] and q["type"] in ("count", "number", "number_series")
            and (q.get("rule") or {}).get("threshold") is None)


def _unclear_minimum(flag: str) -> bool:
    return "minimum" in flag and ("not clear" in flag or "not found" in flag)


def _apply_decisions(questions: list[dict], decisions: dict[str, dict]) -> list[dict]:
    """The questions as the evaluator should see them: a reviewer's minimum becomes the rule."""
    for q in questions:
        q["decidable"] = decidable(q)
        q["decision"] = decisions.get(q["qid"]) if q["decidable"] else None
        if q["decision"]:
            kind = (q.get("rule") or {}).get("kind") or ("sum_min" if q["type"] == "number_series" else "min")
            q["rule"] = {**(q.get("rule") or {}), "kind": kind, "threshold": q["decision"]["threshold"],
                         "set_by": "reviewer"}
            # the warning is answered by the decision; the decision itself stays visible on the question
            q["flags"] = [f for f in q["flags"] if not _unclear_minimum(f)]
    return questions


def _load(store: Store, rfp_id: str) -> tuple[list[dict], dict]:
    questions = store.load_json(rfp_id, "questions.json") or []
    result = store.load_json(rfp_id, "result.json") or {"findings": []}
    return _apply_decisions(questions, store.decisions(rfp_id)), result


def questions_view(store: Store, rfp_id: str) -> dict:
    questions, result = _load(store, rfp_id)
    answers = store.answers(rfp_id)
    profile = store.profile()
    for q in questions:
        q["answer"] = answers.get(q["qid"])
        q["prefill"] = None if q["answer"] else prefill(q, profile)
    return {"questions": questions, "evaluation": evaluate(questions, answers, method_of(result))}


def save_answer(store: Store, rfp_id: str, qid: str, body: dict) -> dict:
    questions, result = _load(store, rfp_id)
    q = next((x for x in questions if x["qid"] == qid), None)
    if q is None:
        raise KeyError(qid)
    store.save_answer(rfp_id, qid, clean_answer(q, body))
    return evaluate(questions, store.answers(rfp_id), method_of(result))


def save_decision(store: Store, rfp_id: str, qid: str, body: dict) -> dict:
    """body {"threshold": 3, "note": "..."} sets the minimum; {"threshold": null} removes the decision.
    Returns the whole questions view, since the question's rule and warnings change too."""
    questions = store.load_json(rfp_id, "questions.json") or []
    q = next((x for x in questions if x["qid"] == qid), None)
    if q is None:
        raise KeyError(qid)
    if not decidable(q):
        raise AnswerError("this question's minimum is stated in the RFP and cannot be changed")
    raw = body.get("threshold")
    if raw in (None, ""):
        store.save_decision(rfp_id, qid, None)
    else:
        try:
            threshold = float(str(raw).replace(",", ""))
        except ValueError:
            raise AnswerError(f"'{raw}' is not a number") from None
        if threshold < 0:
            raise AnswerError("the minimum cannot be negative")
        store.save_decision(rfp_id, qid, {"threshold": threshold, "note": str(body.get("note") or "")[:500]})
    return questions_view(store, rfp_id)


def save_to_profile(store: Store, rfp_id: str) -> int:
    """Stage 17: writes this RFP's confirmed answers into the company profile. Returns how many were saved."""
    questions = store.load_json(rfp_id, "questions.json") or []
    answers = store.answers(rfp_id)
    profile = store.profile()
    saved = 0
    for q in questions:
        a, key = answers.get(q["qid"]), q.get("profile_key")
        if not a or not key or q["type"] == "readiness" or a["option"] in ("unsure", "na"):
            continue
        if q["type"] == "number_series":
            if not a.get("values"):
                continue
            merged = dict(profile.get(key, {}).get("value") or {})
            merged.update(a["values"])
            store.save_profile(key, merged, rfp_id)
        elif q["type"] in ("count", "number"):
            if "value" not in a:
                continue
            store.save_profile(key, {"value": a["value"]}, rfp_id)
        else:
            store.save_profile(key, {"option": a["option"]}, rfp_id)
        saved += 1
    return saved
