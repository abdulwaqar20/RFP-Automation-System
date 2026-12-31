"""Part B (plan.md stages 10-13): turn findings into questions a company manager can answer quickly.

Templates first (plan §2.3): when a requirement has a measurable value the question asks for the company's actual
value (turnover per financial year, number of staff, number of projects, years of operation) and the system does the
comparison — the manager never has to interpret the threshold. A knock-out criterion that is also scored becomes ONE
question that settles both. Every question keeps the verbatim RFP text and page. When a threshold cannot be read
with confidence the question says so instead of guessing (e.g. CDNS eligibility #4: "3 years" or "3 systems"?).

Requirements that fit no template get a plain yes/no question; the optional LLM step can reword those.
"""
from __future__ import annotations

import re
from datetime import date

from .normalize import WORD_NUMBERS, format_pkr, parse_durations, search_text

ANSWER_OPTIONS = {
    "yes_no": ["yes", "no", "partial", "unsure", "na"],
    "number": ["value", "unsure", "na"],
    "number_series": ["value", "unsure", "na"],
    "count": ["value", "unsure", "na"],
    "readiness": ["ready", "partly", "not_ready", "unsure"],
    "checklist": ["have", "need", "na"],
}
_NUMWORD = "|".join(WORD_NUMBERS)


# ---- helpers ---------------------------------------------------------------------------------------------------
def last_financial_years(n: int, reference: date) -> list[str]:
    """Pakistani FY runs 1 July - 30 June. The last n *completed* FYs before `reference`, oldest first."""
    end_year = reference.year if reference.month >= 7 else reference.year - 1   # FY ending 30 June end_year
    return [f"FY {y - 1}-{str(y)[2:]}" for y in range(end_year - n + 1, end_year + 1)]


def _source(f: dict) -> dict:
    s = f["sources"][0] if f["sources"] else {}
    return {"text": s.get("text", ""), "page": s.get("printed_page") or s.get("pdf_page"),
            "pdf_page": s.get("pdf_page"), "section": s.get("section")}


def _count_threshold(s: str, nouns: str) -> int | None:
    """"at least one (01) similar-nature contract" -> 1; "minimum of 16 full-time staff" -> 16.
    Numbers followed by years/months are durations, not counts."""
    m = re.search(rf"(?:at least|minimum of|not less than|no less than|minimum)\s+(?:({_NUMWORD})\s*)?\(?(\d+)?\)?"
                  rf"\s*(?![\s(]*\d*\)?\s*(?:years?|months?))(?:[\w/-]+\s+){{0,4}}?(?:{nouns})", s)
    if not m:
        return None
    if m.group(2):
        return int(m.group(2))
    return WORD_NUMBERS.get(m.group(1) or "")


_PLACE = re.compile(r"\bin\s+((?:the\s+)?(?:Sindh|Punjab|Balochistan|Khyber Pakhtunkhwa|KPK|KP|Gilgit[- ]Baltistan|"
                    r"Azad Jammu (?:and|&) Kashmir|AJK|Islamabad|Karachi|Lahore|Pakistan)(?:\s+Province)?)\b", re.I)


def _place(text: str) -> str:
    """' in Sindh Province' when the requirement limits it to a place, else ''."""
    m = _PLACE.search(text)
    return f" in {m.group(1)}" if m else ""


AFFIDAVIT_POINTS = [
    (r"blacklist", "not blacklisted"),
    (r"litigation", "not in litigation"),
    (r"bankrupt|liquidation|insolven", "not bankrupt or in liquidation"),
    (r"fraud|corruption|collusion|money laundering", "no conviction for fraud or corruption"),
    (r"conflict of interest", "no conflict of interest"),
]


def _affidavit_points(s: str) -> list[str]:
    """What an affidavit asks the bidder to confirm, in the order of the list above."""
    return [text for pattern, text in AFFIDAVIT_POINTS if re.search(pattern, s)]


def _years(s: str) -> int | None:
    years = [d["value"] for d in parse_durations(s) if d["unit"] == "year"]
    return min(years) if years else None


def _last_n(s: str) -> int | None:
    """"during last two provide evidence" (the word "years" missing in the RFP) -> 2."""
    m = re.search(rf"\blast\s+(?:({_NUMWORD})|(\d+))\b", s)
    if not m:
        return None
    return int(m.group(2)) if m.group(2) else WORD_NUMBERS.get(m.group(1))


def _slab_offset(slabs: list[dict]) -> int:
    """CDNS-style slabs "Five years or more beyond three years" are counted beyond a base: returns 3 here."""
    m = re.search(rf"beyond\s+(?:({_NUMWORD})|(\d+))\s+years?", search_text(slabs[0]["condition"])) if slabs else None
    if not m:
        return 0
    return int(m.group(2)) if m.group(2) else WORD_NUMBERS.get(m.group(1), 0)


def _scoring(t: dict | None) -> dict | None:
    if not t:
        return None
    d = t["data"]
    slabs = [{"min": s["range"]["min"] if s["range"] else None, "max": s["range"]["max"] if s["range"] else None,
              "points": s["points"], "condition": s["condition"]} for s in d["slabs"]]
    return {"criterion": d["number"], "lot": d.get("lot"), "finding_id": t["id"], "max": d["max_marks"], "slabs": slabs,
            "offset": _slab_offset(d["slabs"]), "judged": not slabs or any(s["min"] is None for s in slabs)}


# ---- builder ---------------------------------------------------------------------------------------------------
class QuestionBuilder:
    def __init__(self, result: dict, today: date | None = None):
        self.result = result
        self.findings = result["findings"]
        self.by_id = {f["id"]: f for f in self.findings}
        self.facts = {f["data"]["key"]: f for f in self.findings if "key" in f["data"]}
        self.evals = {f["data"]["number"]: f for f in self.findings if f["category"] == "EVAL_TECH"}
        deadline = self.facts.get("submission_deadline", {}).get("data", {}).get("value")
        self.reference = date.fromisoformat(deadline[:10]) if isinstance(deadline, str) else (today or date.today())
        self.questions: list[dict] = []

    def _add(self, group: str, f: dict | list[dict], text: str, qtype: str, *, mandatory: bool,
             rule: dict | None = None, scoring: dict | None = None, fields: list[str] | None = None,
             unit: str | None = None, profile_key: str | None = None, flags: list[str] | None = None,
             help_text: str = "") -> dict:
        fs = f if isinstance(f, list) else [f]
        flags = list(flags or [])
        for x in fs:   # warnings on the findings (OCR confidence, conflicts) belong on the question too
            flags += [fl for fl in x.get("flags", []) if fl not in flags]
        q = {
            "qid": f"Q-{len(self.questions) + 1:02d}", "group": group, "mandatory": mandatory,
            "category": fs[0]["category"], "finding_ids": [x["id"] for x in fs], "text": text, "type": qtype,
            "options": ANSWER_OPTIONS[qtype], "fields": fields or [], "unit": unit, "rule": rule, "scoring": scoring,
            "profile_key": profile_key, "source": _source(fs[0]), "flags": flags, "help": help_text.strip(),
        }
        if lot := fs[0].get("data", {}).get("lot"):
            q["lot"] = lot
        self.questions.append(q)
        return q

    def build(self) -> list[dict]:
        elig = sorted((f for f in self.findings if "number" in f["data"] and "requirement" in f["data"]),
                      key=lambda f: f["data"]["number"])
        linked = set()
        for f in elig:
            t = self.evals.get(f["data"].get("also_scored_in"))
            if t:
                linked.add(t["data"]["number"])
            self._eligibility(f, t)
        self._bid_rules()
        self._forms()
        for n, t in sorted(self.evals.items()):
            if n not in linked:
                self._scored_only(t)
        for f in self.findings:
            if f["category"] == "DOC_REQ":
                self._add("documents", f, f["summary"], "checklist", mandatory=True,
                          profile_key=f"document:{search_text(f['summary'])}",
                          help_text=f["data"].get("group") or "")
        # numbered in the order the app shows them (group by group), so Q-01, Q-02, ... always read downwards
        order = ["eligibility", "bid_rules", "scoring", "documents"]
        self.questions.sort(key=lambda q: order.index(q["group"]) if q["group"] in order else len(order))
        for i, q in enumerate(self.questions, 1):
            q["qid"] = f"Q-{i:02d}"
        return self.questions

    # ---- eligibility (knock-out), optionally also scored --------------------------------------------------------
    def _eligibility(self, f: dict, t: dict | None) -> None:
        before = len(self.questions)
        self._eligibility_question(f, t)
        evidence = f["data"].get("evidence")
        for q in self.questions[before:]:   # the RFP's own list of proof for this criterion
            if evidence and "Proof:" not in q["help"]:
                q["help"] = f"{q['help']} Proof: {evidence}.".strip()

    def _eligibility_question(self, f: dict, t: dict | None) -> None:
        req = f["data"]["requirement"]
        s = search_text(req)
        scoring = _scoring(t)
        also = (f" Also scored: technical criterion {t['data']['number']} (up to {t['data']['max_marks']:g} marks)."
                if t else "")
        amounts = [a["value"] for a in f["data"].get("amounts", [])]
        ai = bool(re.search(r"\bai\b|artificial intelligence", s))

        if f["data"].get("lot"):
            self._lot_item(f, t)
            return

        if amounts and re.search(r"turnover|revenue|net worth|sales", s):
            n = _years(s) or _last_n(s) or 1
            fys = last_financial_years(n, self.reference)
            basis = "sum" if "cumulative" in s or "total" in s else "avg" if "average" in s or "annual" in s else None
            what = "AI-related turnover" if ai else "net worth" if "net worth" in s else "turnover"
            flags = [] if basis else ["unclear whether the amount is a total or a yearly average — check the RFP"]
            rule = {"kind": f"{basis or 'sum'}_min", "threshold": amounts[0], "unit": "PKR"}
            basis_text = {"sum": "in total over", "avg": "on average per year over"}.get(basis or "sum")
            self._add("eligibility", [f] + ([t] if t else []),
                      f"What was the company's {what} in each of these financial years (PKR)?", "number_series",
                      mandatory=True, rule=rule, scoring=scoring, fields=fys, unit="PKR",
                      profile_key=f"{what.lower()}:by_fy", flags=flags,
                      help_text=f"Needed: at least {format_pkr(amounts[0])} {basis_text} {n} year(s) "
                                f"({', '.join(fys)}).{also}")
            return

        staff = _count_threshold(s, r"staff|members|employees|personnel|professionals|engineers")
        if staff is not None or re.search(r"\bstaff\b|employ", s):
            flags = [] if staff is not None else ["minimum number of staff not found in the text — check the RFP"]
            self._add("eligibility", [f] + ([t] if t else []),
                      "How many full-time staff does the company have who meet ALL the conditions in this "
                      "requirement (degree and experience)?", "count", mandatory=True,
                      rule={"kind": "min", "threshold": staff} if staff is not None else None, scoring=scoring,
                      unit="staff", profile_key=f"staff:{'ai' if ai else 'general'}", flags=flags,
                      help_text=(f"Needed: at least {staff} staff." if staff is not None else "") + also)
            return

        if re.search(r"similar|implementation|projects?\b|contracts?\b|assignments?", s):
            need = _count_threshold(s, r"(?:similar[\w\s-]*?)?(?:projects?|systems?|contracts?|assignments?|"
                                       r"implementations?)")
            years = _years(s)
            window = f" in the last {years} years" if years and "last" in s else ""
            flags = []
            if need is None:
                flags.append("the minimum number of similar projects is not clear in the RFP text "
                             f"(it mentions {years} years) — confirm before relying on the verdict"
                             if years else "minimum number of similar projects not found — check the RFP")
            self._add("eligibility", [f] + ([t] if t else []),
                      f"How many similar projects/systems has the company completed{window} that meet the conditions "
                      "in this requirement, with proof (contract / work order and completion certificate)?", "count",
                      mandatory=True, rule={"kind": "min", "threshold": need} if need is not None else None,
                      scoring=scoring, unit="projects", profile_key=f"similar_projects:{'ai' if ai else 'general'}",
                      flags=flags, help_text=(f"Needed: at least {need}." if need is not None else "") + also)
            return

        years = _years(s)
        if years and re.search(r"presence|operat|in business|established|experience|industry", s):
            field = " in the IT industry" if "it industry" in s else ""
            place = _place(req)
            if "experience" in s and not field:
                text = ("How many full years of experience does the company have in the kind of work described in "
                        f"this requirement{place}, counted up to the bid deadline?")
                key = "years_experience:" + ("ai" if ai else "general")
            else:
                text = f"How many full years has the company been operating{field}, counted up to the bid deadline?"
                key = f"years_operating:{field.strip() or 'general'}"
            self._add("eligibility", [f] + ([t] if t else []), text, "count", mandatory=True,
                      rule={"kind": "min", "threshold": years}, scoring=scoring, unit="years", profile_key=key,
                      help_text=f"Needed: at least {years} years.{also}")
            return

        if "bid security" in s:
            self._bid_security(f)
            return

        criterion = f["data"].get("criterion")
        points = _affidavit_points(s)
        if re.search(r"affidavit|blacklist|litigation", s):
            text = (f"Can the company truthfully sign an affidavit confirming: {'; '.join(points)}?" if points
                    else "Can the company truthfully sign the required affidavit?")
        elif re.search(r"\batl\b|active taxpayer|tax", s):
            text = "Is the company registered with the tax authorities and on the Active Taxpayer List (ATL) as required?"
        elif re.search(r"undertaking|declaration|integrity pact|compliance statement", s):
            m = re.search(r"((?:[A-Z][\w&-]*\s+(?:and\s+|of\s+)?)*(?:Undertaking|Declaration|Integrity Pact))", req)
            name = re.sub(r"^(?:Signed|Duly signed|A signed)\s+", "", m.group(1)) if m else "undertaking"
            text = f"Will the company sign and submit the {name} as required?"
        elif re.search(r"regist|secp|pec\b|pseb|license|licence", s):
            text = "Does the company hold the registration(s) required here?"
        elif criterion:
            text = f"Does the company meet the “{criterion}” requirement?"
        else:
            text = "Does the company meet this requirement?"
        self._add("eligibility", f, text, "yes_no", mandatory=True, rule={"kind": "yes"}, scoring=scoring,
                  profile_key=f"req:{search_text(req)[:120]}", help_text=also.strip())

    # ---- one lot's item: an eligibility requirement that is marked by the same list of criteria (HEMIS) ----------------
    def _lot_item(self, f: dict, t: dict | None) -> None:
        """One question settles the knock-out and the marks of an item; an item made of sub-items (past performance)
        keeps its knock-out as one yes/no and gets one scored question per sub-item."""
        lot, title, req = f["data"]["lot"], f["data"]["criterion"], f["data"]["requirement"]
        s = search_text(req)
        td = t["data"] if t else {}
        marks = td.get("max_marks")
        src = [f] + ([t] if t else [])
        key = f"req:{search_text(req)[:120]}"
        slabs = [{"min": x["range"]["min"], "max": x["range"]["max"], "points": x["points"],
                  "condition": x["condition"]} for x in td.get("slabs", [])]

        def scoring(**extra):
            return {"criterion": td["number"], "lot": lot, "finding_id": t["id"], "max": marks, "slabs": [],
                    "offset": 0, "judged": False, **extra} if t else None

        def ask(text, qtype="yes_no", **kw):
            kw.setdefault("profile_key", key)
            return self._add("eligibility", src, f"{lot}: {text}", qtype, mandatory=True, **kw)

        labels = [re.sub(r"[\s=]+[\d+ ]*Marks?\b.*$", "", b.lstrip("• ")).strip() for b in td.get("breakdown", [])]
        if slabs:   # years of experience: the number decides both the pass and the marks
            years = _years(s) or int(min(x["min"] for x in slabs))
            ask("How many full years of relevant experience does the company have in the work described here, "
                "counted up to the bid deadline?", "count", rule={"kind": "min", "threshold": years},
                scoring=scoring(slabs=slabs), unit="years", profile_key="years_experience:general",
                help_text=f"Needed: at least {years} years. Marks: "
                          + "; ".join(f"{x['condition']}" for x in td["slabs"]) + ".")
        elif td.get("parts"):   # past performance / execution capacity
            window = f" of the last {_years(s)} years" if _years(s) else ""
            ask(f"Do the company's completed similar contracts{window} and its ongoing contracts each add up to at "
                "least the quoted bid price, with proof (Annexure-B and C)?", rule={"kind": "yes"})
            for i, p in enumerate(td["parts"], 1):
                what = p["name"]
                sc = scoring(criterion=f"{td['number']}.{i}", max=p["marks"])
                if p["per_unit"]:
                    u = p["per_unit"]
                    sc["slabs"] = [{"min": n, "max": n if n < u["max_count"] else None, "points": n * u["each"],
                                    "condition": f"{n}{'+' if n == u['max_count'] else ''} {u['what']}"}
                                   for n in range(u["max_count"] + 1)]
                    q = self._add("scoring", t, f"{lot}: How many {u['what']}s can the company show for “{what}” "
                                                "(each with value at least the bid price, with proof)?", "count",
                                  mandatory=False, scoring=sc, unit="projects", profile_key=f"count:{what.lower()[:60]}",
                                  help_text=f"{u['each']:g} marks for each, up to {u['max_count']} "
                                            f"(max {p['marks']:g} marks).")
                else:
                    sc["judged"] = True
                    q = self._add("scoring", t, f"{lot}: How ready is the company for “{what}” "
                                                f"({p['marks']:g} marks)?", "readiness", mandatory=False, scoring=sc,
                                  help_text=" ".join([f"Up to {p['marks']:g} marks, judged by the committee.",
                                                      *p["bullets"]]))
                q["source"]["text"] = f"{p['id']} {what}: " + " ".join(p["bullets"])
        elif re.search(r"documentation", search_text(title)):
            ask("Will the company submit the complete technical proposal with all required forms, annexures, "
                "undertakings and supporting documents?", rule={"kind": "yes"}, scoring=scoring(exact=True))
        elif re.search(r"affidavit|blacklist|litigation", s) or re.search(r"undertaking", search_text(title)):
            if re.search(r"blacklist", search_text(title)):
                text = "Can the company truthfully sign the undertaking (Rs.100 judicial stamp paper) that it has not " \
                       "been blacklisted by any government or organization in the last 5 years?"
            else:
                text = f"Will the company sign and submit the {title.split(':')[0].strip()} (Rs.100 judicial stamp " \
                       "paper) as required?"
            ask(text, rule={"kind": "yes"}, scoring=scoring(exact=True))
        else:   # registration, financial soundness: a list of documents, each with its own marks
            what = "; ".join(l for l in labels if l)
            ask(f"Does the company have all of these: {what}?" if what
                else f"Does the company meet the “{title}” requirement?", rule={"kind": "yes"},
                scoring=scoring(exact=True))

    def _forms(self) -> None:
        """An affidavit form the bidder must sign, when no eligibility question already covers it."""
        for f in self.findings:
            if f["category"] != "DOC_REQ" or f["data"].get("form") != "affidavit":
                continue
            if any(re.search(r"affidavit|blacklist", q["text"] + " " + q["source"]["text"], re.I)
                   for q in self.questions if q["group"] != "documents"):
                continue
            src = _source(f)
            points = _affidavit_points(search_text(src["text"]))
            what = f": {'; '.join(points)}" if points else " everything it states"
            self._add("bid_rules", f, f"Can the company truthfully sign the {f['data']['document']} (form on page "
                                      f"{src['page']}), confirming{what}?", "yes_no",
                      mandatory=True, rule={"kind": "yes"}, profile_key="form:affidavit",
                      help_text="Signed by every bidder and submitted with the bid. The form's text is quoted on the "
                                "right.")

    # ---- bid rules -------------------------------------------------------------------------------------------
    def _bid_security(self, f: dict | None) -> None:
        fact = self.facts.get("bid_security_amount")
        if fact is None and f is None:
            return
        flags = list(fact["flags"]) if fact else []
        if fact and "values" in fact["data"]:
            amount = " / ".join(v["display"] for v in fact["data"]["values"]) + " (the RFP is contradictory)"
        elif fact:
            amount = fact["summary"]
        else:
            amount = "as required"
        src = [x for x in (f, fact) if x]
        self._add("bid_rules", src, f"Can the company arrange the bid security ({amount}) and deliver it in the "
                                    "required form before the deadline?", "yes_no", mandatory=True,
                  rule={"kind": "yes"}, flags=flags)

    def _bid_rules(self) -> None:
        facts = self.facts
        if "bid_security_amount" in facts and not any("bid security" in q["text"] for q in self.questions):
            self._bid_security(None)
        if facts.get("jv_allowed", {}).get("data", {}).get("value") is False:
            self._add("bid_rules", facts["jv_allowed"], "Will the company bid alone, without a joint venture or "
                                                        "consortium partner?", "yes_no", mandatory=True,
                      rule={"kind": "yes"})
        if "performance_guarantee_pct" in facts:
            pg = facts["performance_guarantee_pct"]
            pct = pg["data"].get("value")
            amount = f"of {pct:g}% of the contract value" if isinstance(pct, (int, float)) else "(see the RFP)"
            self._add("bid_rules", pg, f"If awarded, can the company provide a performance guarantee {amount}?",
                      "yes_no", mandatory=True, rule={"kind": "yes"}, flags=list(pg["flags"]))

    # ---- scored-only criteria -------------------------------------------------------------------------------
    def _scored_only(self, t: dict) -> None:
        d = t["data"]
        scoring = _scoring(t)
        if scoring["judged"]:
            first = re.split(r"(?<=[a-z)])\.\s", d["criterion"])[0]
            self._add("scoring", t, f"How ready is the company for scored item {d['number']}: {first}?", "readiness",
                      mandatory=False, scoring=scoring,
                      help_text=" ".join([f"Up to {d['max_marks']:g} marks, judged by the evaluation committee.",
                                         *d.get("breakdown", [])]))
            return
        last = d["slabs"][-1]["condition"]
        phrase = re.sub(rf"^(?:{_NUMWORD}|\d+)\s+(?:or more\s+)?", "", last, flags=re.I).strip()
        self._add("scoring", t, f"How many {phrase} can the company show?", "count", mandatory=False,
                  scoring=scoring, unit="count", profile_key=f"count:{search_text(phrase)[:80]}",
                  help_text=f"Up to {d['max_marks']:g} marks.")


def build_questions(result: dict, today: date | None = None) -> list[dict]:
    return QuestionBuilder(result, today).build()