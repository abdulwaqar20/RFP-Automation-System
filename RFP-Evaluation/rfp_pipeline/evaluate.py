"""Part C (plan.md stage 16): answers -> per-requirement status, eligibility verdict, estimated technical score.

Status per question: met | not_met | partial | unknown | na | needs_review
Verdict:  not_eligible  if any mandatory question is not_met
          needs_review  if none is not_met but some are unknown / partial / needs_review / unconfirmed na
          eligible      otherwise
Score: each scored criterion gives a (min, max) range — exact when the answer falls in a slab, 0..max when unknown,
and a rough range for committee-judged items. The total is compared with the passing marks.
"""
from __future__ import annotations

READINESS = {"ready": (0.6, 1.0), "partly": (0.2, 0.6), "not_ready": (0.0, 0.0)}   # share of max marks (rough)


def _number(v) -> float | None:
    if v is None or v == "":
        return None
    try:
        return float(str(v).replace(",", ""))
    except ValueError:
        return None


def _value(q: dict, answer: dict) -> float | None:
    """The single number a question's rule and slabs are compared with."""
    if q["type"] == "number_series":
        values = answer.get("values") or {}
        nums = [_number(values.get(f)) for f in q["fields"]]
        if any(n is None for n in nums):
            return None
        kind = (q.get("rule") or {}).get("kind", "sum_min")
        return sum(nums) / len(nums) if kind.startswith("avg") else sum(nums)
    return _number(answer.get("value"))


def _slab_points(scoring: dict, value: float) -> float:
    v = value - scoring.get("offset", 0)
    for s in sorted(scoring["slabs"], key=lambda s: -s["points"]):
        lo, hi = s["min"], s["max"]
        if lo is None:
            continue
        # slab bounds are written as whole numbers ("44-47", "PKR 250 to 299 million"): accept anything below hi+1
        if v >= lo and (hi is None or v < hi + (1 if hi < 1e5 else 1e6)):
            return s["points"]
    return 0.0


def evaluate_question(q: dict, answer: dict | None) -> dict:
    answer = answer or {}
    option = answer.get("option")
    out = {"qid": q["qid"], "status": "unknown", "value": None, "points": None, "note": ""}
    scoring = q.get("scoring")
    if scoring:
        out["points"] = {"min": 0.0, "max": scoring["max"] or 0.0}

    if option in (None, "", "unsure"):
        out["note"] = "not answered yet" if not option else "marked unsure"
        return out
    if option == "na":
        out.update(status="na", note="marked not applicable — reviewer to confirm")
        if scoring:
            out["points"] = {"min": 0.0, "max": 0.0}
        return out

    if q["type"] == "checklist":
        out["status"] = {"have": "met", "need": "not_met"}.get(option, "unknown")
        return out

    if q["type"] == "readiness":
        lo, hi = READINESS.get(option, (0.0, 1.0))
        m = scoring["max"] or 0.0
        out.update(status="met" if option == "ready" else "partial" if option == "partly" else "not_met",
                   points={"min": round(lo * m, 1), "max": round(hi * m, 1)},
                   note="rough estimate; the committee decides")
        return out

    if q["type"] == "yes_no":
        out["status"] = {"yes": "met", "no": "not_met", "partial": "partial"}.get(option, "unknown")
        if scoring and out["status"] == "not_met":
            out["points"] = {"min": 0.0, "max": 0.0}
        elif scoring and scoring.get("exact") and out["status"] == "met":   # all of the listed items: full marks
            out["points"] = {"min": scoring["max"], "max": scoring["max"]}
        return out

    value = _value(q, answer)
    if value is None:
        out["note"] = "value missing"
        return out
    out["value"] = value
    rule = q.get("rule")
    if rule and rule.get("threshold") is not None:
        out["status"] = "met" if value >= rule["threshold"] else "not_met"
        if rule.get("set_by") == "reviewer":
            out["note"] = f"minimum of {rule['threshold']:g} set by a reviewer (the RFP is unclear)"
    elif q["mandatory"]:
        out.update(status="needs_review", note="the RFP threshold is unclear — a reviewer must decide")
    else:
        out["status"] = "met"
    if scoring and not scoring.get("judged"):
        p = _slab_points(scoring, value)
        out["points"] = {"min": p, "max": p}
    return out


def evaluate(questions: list[dict], answers: dict[str, dict], method: dict | None = None) -> dict:
    results = {q["qid"]: evaluate_question(q, answers.get(q["qid"])) for q in questions}
    mandatory = [q for q in questions if q["mandatory"] and q["group"] != "documents"]

    def verdict_of(qs):
        statuses = [results[q["qid"]]["status"] for q in qs]
        if "not_met" in statuses:
            return "not_eligible"
        return "needs_review" if any(s != "met" for s in statuses) else "eligible"

    # with lots, a bidder needs to pass only one of them (plus the requirements common to all)
    lot_verdicts = {lot: verdict_of([q for q in mandatory if q.get("lot") in (None, lot)])
                    for lot in dict.fromkeys(q["lot"] for q in mandatory if q.get("lot"))}
    if lot_verdicts:
        verdict = next(v for v in ("eligible", "needs_review", "not_eligible") if v in lot_verdicts.values())
    else:
        verdict = verdict_of(mandatory)
    # bid rules alone can't show that a company is eligible
    no_criteria = not any(q["group"] == "eligibility" for q in questions)
    if no_criteria and verdict == "eligible":
        verdict = "needs_review"

    totals: dict = {}   # lot (None when the RFP has none) -> [min, max]
    seen = set()
    for q in questions:
        sc, pts = q.get("scoring"), results[q["qid"]]["points"]
        if sc and pts and sc["criterion"] not in seen:
            seen.add(sc["criterion"])
            t = totals.setdefault(sc.get("lot"), [0.0, 0.0])
            t[0], t[1] = t[0] + pts["min"], t[1] + pts["max"]
    passing = (method or {}).get("passing_marks")
    total = (method or {}).get("technical_marks")

    def scored(lot, lo, hi):
        outlook = None
        if passing is not None:
            outlook = "likely_pass" if lo >= passing else "likely_fail" if hi < passing else "uncertain"
        return {**({"lot": lot} if lot else {}), "min": round(lo, 1), "max": round(hi, 1), "total": total, "passing": passing,
                "outlook": outlook}

    # each lot is marked on its own: the top-level figures are the first lot's, never the sum of all lots
    lots = [scored(lot, *t) for lot, t in totals.items()]
    score = ({**lots[0], "lots": lots} if len(lots) > 1 else lots[0]) if lots else None

    def answered_q(q):
        return (answers.get(q["qid"]) or {}).get("option") not in (None, "")

    # everything that keeps the verdict from "eligible", except questions nobody has answered yet
    gaps = [{"qid": q["qid"], "text": q["text"], "status": results[q["qid"]]["status"],
             "page": q["source"]["page"], "note": results[q["qid"]]["note"]}
            for q in mandatory if results[q["qid"]]["status"] != "met" and answered_q(q)]
    docs_needed = [q["text"] for q in questions if q["group"] == "documents" and results[q["qid"]]["status"] != "met"]
    answered = sum(1 for q in questions if answered_q(q))
    return {"verdict": verdict, "lot_verdicts": lot_verdicts, "no_criteria": no_criteria, "score": score, "gaps": gaps, "documents_to_prepare": docs_needed,
            "answered": answered, "total_questions": len(questions), "results": results}