import { useEffect, useState } from "react";
import { DOC_STATUS, GROUPS, OPTION, STATUS, fmtDate, fmtNum, fmtPKR, fmtRange, parseAmount } from "../format.js";
import { Empty, PageLink } from "./common.jsx";
import { WarnIcon } from "./icons.jsx";

const FILTERS = [
  { id: "all", label: "All" },
  { id: "unanswered", label: "Unanswered" },
  { id: "attention", label: "Gaps & warnings" },
  { id: "documents", label: "Documents to prepare" },
];

// warnings from the RFP, or an answered question that is not "met" (not met, partly, unsure, not applicable, unclear)
export function needsAttention(q, result) {
  if (q.flags.length > 0) return true;
  if (!q.answer) return false;
  if (q.group === "documents" || !q.mandatory) return ["not_met", "partial", "needs_review"].includes(result.status);
  return result.status !== "met";
}

function matches(filter, q, result) {
  if (filter === "unanswered") return !q.answer;
  if (filter === "attention") return needsAttention(q, result);
  if (filter === "documents") return q.group === "documents" && result.status !== "met";
  return true;
}

export default function QuestionsTab({ questions, evaluation, filter, onFilter, onAnswer, onDecide, onOpenPdf }) {
  const results = evaluation.results;
  const shown = questions.filter((q) => matches(filter, q, results[q.qid]));

  if (!questions.length) {
    return (
      <Empty
        title="No questions for this tender"
        text="No eligibility or scoring requirements were recognised. Check the Findings tab and the RFP itself."
      />
    );
  }

  return (
    <>
      <div className="toolbar-filters">
        {FILTERS.map((f) => (
          <button key={f.id} type="button" className={`chip-btn${filter === f.id ? " active" : ""}`} onClick={() => onFilter(f.id)}>
            {f.label}
          </button>
        ))}
        <span className="muted small">
          {shown.length} of {questions.length}
        </span>
      </div>

      {GROUPS.map((g) => {
        const qs = shown.filter((q) => q.group === g.id);
        if (!qs.length) return null;
        return (
          <section key={g.id} className="panel" aria-labelledby={`group-${g.id}`}>
            <div className="group-head">
              <h2 id={`group-${g.id}`}>
                {g.title} <span className="muted small">· {qs.length}</span>
              </h2>
              <p>{g.hint}</p>
            </div>
            {g.id === "documents" ? (
              <div className="card">
                {qs.map((q) => (
                  <DocRow key={q.qid} q={q} result={results[q.qid]} onAnswer={onAnswer} onOpenPdf={onOpenPdf} />
                ))}
              </div>
            ) : (
              qs.map((q) => (
                <QuestionCard key={q.qid} q={q} result={results[q.qid]} onAnswer={onAnswer} onDecide={onDecide} onOpenPdf={onOpenPdf} />
              ))
            )}
          </section>
        );
      })}
      {!shown.length && <Empty title="Nothing here" text="No question matches this filter." />}
    </>
  );
}

function Options({ q, value, only, onPick }) {
  return (
    <div className="segmented" role="radiogroup" aria-label={`Answer to ${q.qid}`}>
      {(only || q.options).map((o) => (
        <button
          key={o}
          type="button"
          role="radio"
          aria-checked={value === o}
          className={`${value === o ? "active" : ""} ${OPTION[o]?.tone || ""}`}
          onClick={() => onPick(o)}
        >
          {OPTION[o]?.label || o}
        </button>
      ))}
    </div>
  );
}

function describe(q, a) {
  if (a.values) return q.fields.filter((f) => a.values[f] !== undefined).map((f) => `${f}: ${fmtPKR(a.values[f])}`).join(" · ");
  if (a.value !== undefined) return `${fmtNum(a.value)} ${q.unit || ""}`.trim();
  return OPTION[a.option]?.label || a.option;
}

function QuestionCard({ q, result, onAnswer, onDecide, onOpenPdf }) {
  const a = q.answer || {};
  const [comment, setComment] = useState(a.comment || "");
  const commit = (payload) => onAnswer(q, { ...payload, comment });
  const status = STATUS[result.status] || STATUS.unknown;

  function applyPrefill() {
    const p = { option: q.prefill.option, from_profile: true };
    if (q.prefill.values) p.values = q.prefill.values;
    if (q.prefill.value !== undefined) p.value = q.prefill.value;
    commit(p);
  }

  return (
    <article className="card q-card" id={q.qid}>
      <div className="q-main">
        <div className="q-meta">
          <span className="q-id">{q.qid}</span>
          {q.mandatory ? <span className="badge tone-bad">Mandatory</span> : <span className="badge tone-info">Scored</span>}
          {q.scoring && <span className="badge tone-info">up to {fmtNum(q.scoring.max)} marks</span>}
          {q.scoring && q.mandatory && <span className="chip">also technical criterion {q.scoring.criterion}</span>}
        </div>
        <div className="q-text">{q.text}</div>
        {q.llm?.rewritten && (
          <div className="q-ai" title={`Template wording: ${q.llm.template_text}`}>
            Wording made specific by the AI model; numbers checked against the RFP.
          </div>
        )}
        {q.help && <div className="q-help">{q.help}</div>}
        {q.flags.map((f) => (
          <div key={f} className={`q-flag${f.startsWith("conflict") ? " bad" : ""}`}>
            <WarnIcon />
            <span>{f}</span>
          </div>
        ))}
        {q.decidable && <DecisionBox q={q} onDecide={onDecide} />}
        {q.prefill && !q.answer && (
          <div className="q-prefill">
            <span>
              From the company profile ({fmtDate(q.prefill.updated_at.slice(0, 10), false)}): <strong>{describe(q, q.prefill)}</strong>
              {q.prefill.missing?.length ? ` · still needed: ${q.prefill.missing.join(", ")}` : ""}
            </span>
            <button type="button" className="btn secondary small-btn" onClick={applyPrefill}>
              Use this answer
            </button>
          </div>
        )}

        <div className="q-inputs">
          {(q.type === "yes_no" || q.type === "readiness") && <Options q={q} value={a.option} onPick={(o) => commit({ option: o })} />}
          {(q.type === "count" || q.type === "number") && <CountInput q={q} answer={a} onCommit={commit} />}
          {q.type === "number_series" && <SeriesInput q={q} answer={a} result={result} onCommit={commit} />}
        </div>

        <textarea
          className="text-input"
          rows={1}
          placeholder="Comment (optional), e.g. where the proof is"
          value={comment}
          onChange={(e) => setComment(e.target.value)}
          onBlur={() => q.answer && comment !== (q.answer.comment || "") && commit({ ...q.answer })}
          aria-label={`Comment on ${q.qid}`}
        />

        <div className="q-status">
          <span className={`badge ${status.tone}`}>{status.label}</span>
          {q.scoring && result.points && (
            <span className="marks">
              Marks {fmtRange(result.points.min, result.points.max)} of {fmtNum(q.scoring.max)}
            </span>
          )}
          {q.type === "number_series" && result.value != null && (
            <span className="muted">
              {q.rule?.kind === "avg_min" ? "Average" : "Total"}: {fmtPKR(result.value)}
            </span>
          )}
          {result.note && result.status !== "met" && <span className="muted">{result.note}</span>}
        </div>
        {q.scoring?.slabs?.length > 0 && (
          <details>
            <summary>How the marks are given</summary>
            <ul className="slabs">
              {q.scoring.slabs.map((s) => (
                <li key={s.condition}>
                  {s.condition} → <strong>{fmtNum(s.points)}</strong>
                </li>
              ))}
            </ul>
          </details>
        )}
      </div>

      <aside className="source">
        <div className="source-head">
          <strong>In the RFP</strong>
          <span className="muted">{[q.source.page ? `page ${q.source.page}` : null, q.source.section].filter(Boolean).join(" · ")}</span>
          <PageLink source={q.source} onOpen={onOpenPdf} label="Open page" />
        </div>
        <blockquote>{q.source.text}</blockquote>
      </aside>
    </article>
  );
}

// The RFP does not state a clear minimum for this question: a reviewer reads it and sets one, or the item stays
// "needs review". The decision is about the RFP, not the company, so it is kept apart from the answer.
function DecisionBox({ q, onDecide }) {
  const current = q.decision ? q.decision.threshold : null;
  const shown = current !== null ? String(current) : "";
  const [text, setText] = useState(shown);
  const [warning, setWarning] = useState("");
  useEffect(() => setText(shown), [shown]);

  function save() {
    if (text.trim() === "") {
      if (current !== null) onDecide(q, null);
      return;
    }
    const n = parseAmount(text);
    if (n === null) {
      setWarning("Type a number, e.g. 3");
      return;
    }
    setWarning("");
    if (n !== current) onDecide(q, n);
  }

  return (
    <div className={`q-decision${current !== null ? " set" : ""}`}>
      <span className="q-decision-label">
        {current !== null
          ? `Minimum set by a reviewer: ${fmtNum(current)} ${q.unit || ""}`.trim()
          : "The RFP does not state a clear minimum. Reviewer: read the RFP text and set the minimum to apply."}
      </span>
      <div className="q-number">
        <input
          className="text-input"
          inputMode="decimal"
          placeholder="e.g. 3"
          value={text}
          onChange={(e) => setText(e.target.value)}
          onBlur={save}
          onKeyDown={(e) => e.key === "Enter" && save()}
          aria-label={`${q.qid} minimum set by reviewer`}
        />
        <span className="muted">{q.unit}</span>
        {current !== null && (
          <button type="button" className="btn secondary small-btn" onClick={() => onDecide(q, null)}>
            Clear
          </button>
        )}
      </div>
      {current !== null && q.decision.updated_at && (
        <span className="field-hint">Set {fmtDate(q.decision.updated_at.slice(0, 10), false)}; recorded in the answer history.</span>
      )}
      {warning && <span className="warning">{warning}</span>}
    </div>
  );
}

function CountInput({ q, answer, onCommit }) {
  const [text, setText] = useState(answer.value !== undefined ? String(answer.value) : "");
  const [warning, setWarning] = useState("");
  useEffect(() => {
    setText(answer.value !== undefined ? String(answer.value) : "");
  }, [answer.value]);

  function save() {
    if (text.trim() === "") return;
    const n = parseAmount(text);
    if (n === null) {
      setWarning("Type a number, e.g. 12");
      return;
    }
    setWarning("");
    if (n !== answer.value) onCommit({ option: "value", value: n });
  }

  return (
    <>
      <div className="q-number">
        <input
          className="text-input"
          inputMode="decimal"
          placeholder={q.unit || "number"}
          value={text}
          onChange={(e) => setText(e.target.value)}
          onBlur={save}
          onKeyDown={(e) => e.key === "Enter" && save()}
          aria-label={`${q.qid} value`}
        />
        <span className="muted">{q.unit}</span>
        <Options q={q} value={answer.option === "value" ? null : answer.option} only={["unsure", "na"]} onPick={(o) => onCommit({ option: o })} />
      </div>
      {warning && <span className="warning">{warning}</span>}
    </>
  );
}

function SeriesInput({ q, answer, onCommit }) {
  const initial = () => Object.fromEntries(q.fields.map((f) => [f, answer.values?.[f] !== undefined ? String(answer.values[f]) : ""]));
  const [values, setValues] = useState(initial);
  const [warning, setWarning] = useState("");
  useEffect(() => {
    setValues(initial());
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [JSON.stringify(answer.values)]);

  function save() {
    const filled = Object.entries(values).filter(([, v]) => v.trim() !== "");
    if (!filled.length) return;
    const bad = filled.find(([, v]) => parseAmount(v) === null);
    if (bad) {
      setWarning(`${bad[0]}: type an amount in PKR, e.g. 150,000,000`);
      return;
    }
    setWarning("");
    const parsed = Object.fromEntries(filled.map(([k, v]) => [k, parseAmount(v)]));
    if (JSON.stringify(parsed) !== JSON.stringify(answer.values || {})) onCommit({ option: "value", values: parsed });
  }

  return (
    <>
      <div className="fy-grid">
        {q.fields.map((f) => (
          <label key={f} className="field">
            {f}
            <input
              className="text-input"
              inputMode="decimal"
              placeholder="PKR"
              value={values[f]}
              onChange={(e) => setValues((v) => ({ ...v, [f]: e.target.value }))}
              onBlur={save}
              onKeyDown={(e) => e.key === "Enter" && save()}
            />
            <span className="field-hint">{parseAmount(values[f]) !== null ? fmtPKR(parseAmount(values[f])) : ""}</span>
          </label>
        ))}
      </div>
      <Options q={q} value={answer.option === "value" ? null : answer.option} only={["unsure", "na"]} onPick={(o) => onCommit({ option: o })} />
      {warning && <span className="warning">{warning}</span>}
    </>
  );
}

function DocRow({ q, result, onAnswer, onOpenPdf }) {
  const status = DOC_STATUS[result.status] || DOC_STATUS.unknown;
  return (
    <div className="doc-row">
      <span className="doc-name">
        {q.text}
        <span className="doc-sub">
          {q.help} · <PageLink source={q.source} onOpen={onOpenPdf} />
          {q.prefill && !q.answer ? ` · profile says: ${OPTION[q.prefill.option]?.label}` : ""}
        </span>
      </span>
      <Options q={q} value={q.answer?.option} onPick={(o) => onAnswer(q, { option: o })} />
      <span className={`badge ${status.tone}`}>{status.label}</span>
    </div>
  );
}
