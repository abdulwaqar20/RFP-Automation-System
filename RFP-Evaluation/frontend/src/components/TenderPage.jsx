import { useCallback, useEffect, useState } from "react";
import { api, handoffToStage2 } from "../api";
import { VERDICT, fmtDate, fmtNum, fmtRange } from "../format.js";
import { notify } from "../toast.js";
import { Empty, Loading, PdfPanel, TabBar } from "./common.jsx";
import { BackIcon } from "./icons.jsx";
import QuestionsTab, { needsAttention } from "./QuestionsTab.jsx";
import FindingsTab from "./FindingsTab.jsx";
import ReportTab from "./ReportTab.jsx";

const STAGE2_STATE = { not_started: "not started", in_progress: "in progress", running: "writing", failed: "stopped", finished: "ready" };

export default function TenderPage({ id, tab }) {
  const [rfp, setRfp] = useState(null);
  const [data, setData] = useState(null); // { result, questions, evaluation }
  const [error, setError] = useState("");
  const [pdf, setPdf] = useState(null); // the source shown in the side panel
  const [filter, setFilter] = useState("all");
  const [s2, setS2] = useState(null); // Stage 2 job of this RFP: { job_id, state, url, download_url }

  const loadRfp = useCallback(async () => {
    try {
      const r = await api.getRfp(id);
      setRfp(r);
      setError("");
      return r;
    } catch (err) {
      setError(err.message);
      return null;
    }
  }, [id]);

  const loadData = useCallback(async () => {
    try {
      const [result, view] = await Promise.all([api.result(id), api.questions(id)]);
      setData({ result, questions: view.questions, evaluation: view.evaluation });
    } catch (err) {
      setError(err.message);
    }
  }, [id]);

  useEffect(() => {
    loadRfp().then((r) => r?.status === "ready" && loadData());
  }, [loadRfp, loadData]);

  // while the tender is being read, follow its progress
  const waiting = rfp && (rfp.status === "queued" || rfp.status === "processing");
  useEffect(() => {
    if (!waiting) return undefined;
    const timer = setInterval(async () => {
      const r = await loadRfp();
      if (r?.status === "ready") loadData();
    }, 2000);
    return () => clearInterval(timer);
  }, [waiting, loadRfp, loadData]);

  const hasJob = !!rfp?.stage2_job_id;
  useEffect(() => {
    if (!hasJob) return undefined;
    let stop = false;
    const load = () => api.stage2(id).then((r) => !stop && setS2(r)).catch(() => {});
    load();
    const timer = setInterval(load, 5000);
    return () => {
      stop = true;
      clearInterval(timer);
    };
  }, [hasJob, id]);

  const openPdf = useCallback((source) => setPdf(source || { pdf_page: 1 }), []);
  const closePdf = useCallback(() => setPdf(null), []);

  async function answer(q, payload) {
    // show the answer at once; the server's evaluation replaces the verdict when it arrives
    setData((d) => ({ ...d, questions: d.questions.map((x) => (x.qid === q.qid ? { ...x, answer: payload, prefill: null } : x)) }));
    try {
      const evaluation = await api.answer(id, q.qid, payload);
      setData((d) => ({ ...d, evaluation }));
    } catch (err) {
      notify(`${q.qid}: ${err.message}`);
    }
  }

  async function decide(q, threshold) {
    try {
      const view = await api.decide(id, q.qid, threshold);
      setData((d) => ({ ...d, questions: view.questions, evaluation: view.evaluation }));
      notify(threshold === null ? `${q.qid}: reviewer minimum removed` : `${q.qid}: minimum set to ${fmtNum(threshold)}`);
    } catch (err) {
      notify(`${q.qid}: ${err.message}`);
    }
  }

  async function saveProfile() {
    try {
      const r = await api.saveToProfile(id);
      notify(r.saved ? `Saved ${r.saved} answer${r.saved > 1 ? "s" : ""} to the company profile` : "Nothing to save yet: answer some questions first");
    } catch (err) {
      notify(err.message);
    }
  }

  const ev = data?.evaluation;
  const title = rfp?.title || rfp?.filename || "Tender";
  const tabs = [
    { id: "questions", label: "Questions", href: `#/tender/${id}/questions`, done: ev && ev.answered === ev.total_questions && ev.total_questions > 0 },
    { id: "findings", label: "Findings", href: `#/tender/${id}/findings` },
    { id: "report", label: "Report & files", href: `#/tender/${id}/report` },
  ];
  const back = (
    <a className="tab" href="#/">
      <BackIcon /> Tenders
    </a>
  );
  const chip = ev ? (
    <span className={`verdict-chip ${ev.verdict}`} title={`${ev.answered} of ${ev.total_questions} answered`}>
      <span className="kpi-dot" aria-hidden="true" />
      {VERDICT[ev.verdict]}
    </span>
  ) : null;

  return (
    <>
      <TabBar before={back} tabs={rfp?.status === "ready" ? tabs : []} active={tab} right={chip} />
      <main className="content">
        {error && (
          <div className="alert" role="alert">
            {error}
          </div>
        )}
        {!rfp && !error && <Loading text="Loading…" />}
        {rfp && rfp.status !== "ready" && <Processing rfp={rfp} onRetry={async () => { await api.retry(id); loadRfp(); }} />}
        {rfp?.status === "ready" && !data && !error && <Loading text="Loading the findings…" />}
        {rfp?.status === "ready" && data && (
          <section className="panel">
            <div className="panel-head">
              <div>
                <h1>{title}</h1>
                <p>
                  {[rfp.reference, rfp.filename, `${rfp.page_count} pages`].filter(Boolean).join(" · ")}
                  {rfp.deadline ? ` · bid deadline ${fmtDate(rfp.deadline)}` : ""}
                </p>
              </div>
              <div className="panel-actions">
                <button type="button" className="btn secondary" onClick={() => openPdf({ pdf_page: 1 })}>
                  Open RFP
                </button>
                <button type="button" className="btn primary" onClick={saveProfile}>
                  Save answers to profile
                </button>
                {rfp.stage2_job_id ? (
                  <>
                    {s2?.state === "finished" && s2.download_url && (
                      <a className="btn secondary" href={s2.download_url}>
                        Download proposal (.docx)
                      </a>
                    )}
                    <a className="btn" href={`/stage2/?job=${encodeURIComponent(rfp.stage2_job_id)}`}>
                      Open technical solution{s2 ? ` (${STAGE2_STATE[s2.state] || s2.state})` : ""}
                    </a>
                  </>
                ) : (
                  <button
                    type="button"
                    className="btn"
                    disabled={ev?.verdict !== "eligible" || ev.total_questions === 0}
                    title={ev?.verdict !== "eligible" ? "Only eligible RFPs can continue to Stage 2" : ""}
                    onClick={async () => {
                      try {
                        await handoffToStage2(id);
                      } catch (err) {
                        notify(err.message);
                      }
                    }}
                  >
                    Generate technical solution
                  </button>
                )}
              </div>
            </div>

            {rfp.conflicts > 0 && tab !== "findings" && (
              <div className="alert" role="status" style={{ background: "var(--moderate-soft)", color: "var(--moderate)" }}>
                The RFP contradicts itself in {rfp.conflicts} place{rfp.conflicts > 1 ? "s" : ""}.{" "}
                <a href={`#/tender/${id}/findings`}>See “Needs a human decision” in Findings</a>.
              </div>
            )}

            {tab === "questions" && (
              <>
                <Kpis ev={ev} result={data.result} questions={data.questions} filter={filter} onFilter={setFilter} />
                <QuestionsTab
                  rfpId={id}
                  questions={data.questions}
                  evaluation={ev}
                  filter={filter}
                  onFilter={setFilter}
                  onAnswer={answer}
                  onDecide={decide}
                  onOpenPdf={openPdf}
                />
              </>
            )}
            {tab === "findings" && <FindingsTab result={data.result} onOpenPdf={openPdf} />}
            {tab === "report" && <ReportTab rfp={rfp} result={data.result} questions={data.questions} />}
            {!["questions", "findings", "report"].includes(tab) && (
              <Empty title="Unknown section" action={<a className="btn secondary" href={`#/tender/${id}`}>Go to questions</a>} />
            )}
          </section>
        )}
      </main>
      {pdf && <PdfPanel rfpId={id} source={pdf} title={title} onClose={closePdf} />}
    </>
  );
}

function Processing({ rfp, onRetry }) {
  if (rfp.status === "failed") {
    return (
      <Empty
        title="This tender could not be read"
        text={rfp.error || "Unknown error"}
        action={
          <button type="button" className="btn primary" onClick={onRetry}>
            Try again
          </button>
        }
      />
    );
  }
  const pct = rfp.total ? Math.round((100 * rfp.done) / rfp.total) : 0;
  return (
    <section className="panel">
      <div className="panel-head">
        <div>
          <h1>{rfp.filename}</h1>
          <p>Reading the tender. This page updates by itself.</p>
        </div>
      </div>
      <div className="kpis" style={{ gridTemplateColumns: "minmax(0, 1fr)" }}>
        <div className="kpi kpi-primary">
          <span className="kpi-label">{rfp.status === "queued" ? "Waiting to start" : rfp.stage}</span>
          <span className="kpi-value">{rfp.total > 1 ? `${rfp.done} / ${rfp.total}` : rfp.status === "queued" ? "Queued" : "Working…"}</span>
          <span className="kpi-progress" role="progressbar" aria-valuenow={pct} aria-valuemin={0} aria-valuemax={100}>
            <span style={{ width: `${pct}%` }} />
          </span>
          <span className="kpi-sub">{rfp.note}</span>
        </div>
      </div>
    </section>
  );
}

function Kpis({ ev, result, questions, filter, onFilter }) {
  const score = ev.score;
  const method = result.findings.find((f) => f.category === "EVAL_METHOD" && f.data.method);
  // the same questions the "Gaps & warnings" filter shows: unmet or unclear answers, and RFP warnings
  const gaps = questions.filter((q) => needsAttention(q, ev.results[q.qid])).length;
  const unanswered = ev.total_questions - ev.answered;
  const pct = ev.total_questions ? Math.round((100 * ev.answered) / ev.total_questions) : 0;
  const toggle = (name) => onFilter(filter === name ? "all" : name);
  const outlook = { likely_pass: "likely to pass", likely_fail: "likely to fail", uncertain: "not certain yet" };
  // a bidder that fails a knock-out criterion is not scored at all, so "likely to pass" would mislead
  const knockedOut = ev.verdict === "not_eligible";
  const scoreTone = !score || knockedOut ? "" : score.outlook === "likely_pass" ? "tone-good" : score.outlook === "likely_fail" ? "tone-bad" : "tone-warn";
  return (
    <div className="kpis">
      <div className="kpi kpi-primary">
        <span className="kpi-label">Verdict</span>
        <span className="kpi-value">{VERDICT[ev.verdict]}</span>
        <span className="kpi-progress" role="progressbar" aria-valuenow={pct} aria-valuemin={0} aria-valuemax={100}>
          <span style={{ width: `${pct}%` }} />
        </span>
        <span className="kpi-sub">
          {ev.answered} of {ev.total_questions} answered
          {Object.entries(ev.lot_verdicts || {}).map(([lot, v]) => ` · ${lot}: ${VERDICT[v]}`).join("")}
          {ev.no_criteria ? " · no eligibility criteria read, check the RFP" : ""}
        </span>
      </div>
      <div className={`kpi ${scoreTone}`}>
        <span className="kpi-label">
          <span className="kpi-dot" aria-hidden="true" />
          Technical score
        </span>
        <span className="kpi-value">{score ? fmtRange(score.min, score.max) : "—"}</span>
        <span className="kpi-sub">
          {score?.lots?.length
            ? `${score.lots.map((l) => `${l.lot}: ${fmtRange(l.min, l.max)} of ${fmtNum(l.total)}`).join(" · ")}${score.passing != null ? ` · pass ≥ ${fmtNum(score.passing)} each` : ""}${knockedOut ? " · not eligible, so the scores do not count" : ""}`
            : score && knockedOut
            ? `of ${fmtNum(score.total)} · not eligible, so the score does not count`
            : score
            ? `of ${fmtNum(score.total)}${score.passing != null ? ` · pass ≥ ${fmtNum(score.passing)}` : ""}${score.outlook ? ` · ${outlook[score.outlook]}` : ""}`
            : method
              ? "No technical marks: lowest evaluated bid"
              : "No scored criteria found"}
        </span>
      </div>
      <button type="button" className={`kpi kpi-filter ${gaps ? "tone-bad" : "tone-good"}${filter === "attention" ? " selected" : ""}`} onClick={() => toggle("attention")} aria-pressed={filter === "attention"}>
        <span className="kpi-label">
          <span className="kpi-dot" aria-hidden="true" />
          Gaps & warnings
        </span>
        <span className="kpi-value">{gaps}</span>
        <span className="kpi-sub">not met, unsure, N/A, or flagged in the RFP</span>
      </button>
      <button type="button" className={`kpi kpi-filter${filter === "unanswered" ? " selected" : ""}`} onClick={() => toggle("unanswered")} aria-pressed={filter === "unanswered"}>
        <span className="kpi-label">Unanswered</span>
        <span className="kpi-value">{unanswered}</span>
        <span className="kpi-sub">click to show only these</span>
      </button>
      <button type="button" className={`kpi kpi-filter ${ev.documents_to_prepare.length ? "tone-warn" : "tone-good"}${filter === "documents" ? " selected" : ""}`} onClick={() => toggle("documents")} aria-pressed={filter === "documents"}>
        <span className="kpi-label">
          <span className="kpi-dot" aria-hidden="true" />
          Documents to prepare
        </span>
        <span className="kpi-value">{ev.documents_to_prepare.length}</span>
        <span className="kpi-sub">not confirmed as ready</span>
      </button>
    </div>
  );
}