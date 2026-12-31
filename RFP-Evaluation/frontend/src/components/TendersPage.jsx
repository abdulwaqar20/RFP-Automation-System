import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "../api.js";
import { VERDICT, fileExt, fileSize, fmtDate, fmtNum, fmtRange } from "../format.js";
import { notify } from "../toast.js";
import { Empty, Loading, TabBar } from "./common.jsx";
import { DocIcon, ListIcon, UploadIcon } from "./icons.jsx";

export const TOP_TABS = [
  { id: "tenders", label: "Tenders", href: "#/", numbered: false },
  { id: "profile", label: "Company profile", href: "#/profile", numbered: false },
];

const busy = (r) => r.status === "queued" || r.status === "processing";

export default function TendersPage() {
  const [rfps, setRfps] = useState(null);
  const [error, setError] = useState("");

  const load = useCallback(async () => {
    try {
      setRfps(await api.listRfps());
      setError("");
    } catch (err) {
      setError(err.message);
    }
  }, []);

  useEffect(() => {
    load();
  }, [load]);

  // while something is being read, refresh every 2 s
  const anyBusy = (rfps || []).some(busy);
  useEffect(() => {
    if (!anyBusy) return undefined;
    const timer = setInterval(load, 2000);
    return () => clearInterval(timer);
  }, [anyBusy, load]);

  return (
    <>
      <TabBar tabs={TOP_TABS} active="tenders" />
      <main className="content">
        {error && (
          <div className="alert" role="alert">
            {error}
          </div>
        )}
        <section className="panel">
          <div className="panel-head">
            <div>
              <h1>Tenders</h1>
              <p>Upload an RFP. Its requirements are extracted with page references and turned into questions for the company.</p>
            </div>
          </div>
          <div className="grid-2">
            <UploadCard />
            <AboutCard />
          </div>
          {rfps === null && !error ? <Loading text="Loading tenders…" /> : <TenderTable rfps={rfps || []} onChange={load} />}
        </section>
      </main>
    </>
  );
}

function UploadCard() {
  const inputRef = useRef(null);
  const [file, setFile] = useState(null);
  const [ocr, setOcr] = useState(true);
  const [dragging, setDragging] = useState(false);
  const [uploading, setUploading] = useState(false);
  const [warning, setWarning] = useState("");

  function choose(f) {
    if (!f) return;
    if (!f.name.toLowerCase().endsWith(".pdf")) {
      setWarning("Only PDF files can be read.");
      return;
    }
    setWarning("");
    setFile(f);
  }

  async function upload() {
    setUploading(true);
    try {
      const rfp = await api.upload(file, ocr);
      window.location.hash = `#/tender/${rfp.id}`;
    } catch (err) {
      setWarning(err.message);
      setUploading(false);
    }
  }

  return (
    <section className="card">
      <div className="card-header">
        <div className="card-title">
          <span className="card-icon" aria-hidden="true">
            <DocIcon />
          </span>
          <h3>RFP document</h3>
        </div>
        <span className={`count-pill${file ? " filled" : ""}`}>{file ? "1 file" : "PDF"}</span>
      </div>

      {file ? (
        <div className="file-row file-row-lg">
          <span className="file-icon">{fileExt(file.name)}</span>
          <span className="file-name" title={file.name}>
            {file.name}
          </span>
          <span className="muted small">{fileSize(file.size)}</span>
          <button type="button" className="link-btn" onClick={() => setFile(null)} disabled={uploading}>
            Remove
          </button>
        </div>
      ) : (
        <button
          type="button"
          className={`dropzone${dragging ? " dragging" : ""}`}
          onClick={() => inputRef.current?.click()}
          onDragOver={(e) => {
            e.preventDefault();
            setDragging(true);
          }}
          onDragLeave={() => setDragging(false)}
          onDrop={(e) => {
            e.preventDefault();
            setDragging(false);
            choose(e.dataTransfer.files?.[0]);
          }}
        >
          <UploadIcon />
          <strong>Drop the RFP or click to choose</strong>
          <span>PDF · digital or scanned</span>
        </button>
      )}
      <input
        ref={inputRef}
        type="file"
        accept="application/pdf,.pdf"
        hidden
        data-testid="rfp-file"
        onChange={(e) => {
          choose(e.target.files?.[0]);
          e.target.value = "";
        }}
      />

      <label className="toggle">
        <input type="checkbox" checked={ocr} onChange={(e) => setOcr(e.target.checked)} disabled={uploading} />
        <span className="toggle-track" aria-hidden="true" />
        Read scanned pages (OCR)
      </label>
      <p className="hint">
        A scanned page takes about 8–10 seconds the first time (an 80-page scan ≈ 13 minutes). The same file again is instant.
      </p>
      {warning && <p className="warning">{warning}</p>}
      <button type="button" className="btn accent" onClick={upload} disabled={!file || uploading}>
        {uploading ? "Uploading…" : "Analyse tender"}
      </button>
    </section>
  );
}

function AboutCard() {
  return (
    <section className="card">
      <div className="card-header">
        <div className="card-title">
          <span className="card-icon" aria-hidden="true">
            <ListIcon />
          </span>
          <h3>What you get</h3>
        </div>
      </div>
      <ul className="info-list">
        <li>Eligibility criteria, scored criteria with their marks, bid security, validity, deadlines and documents, each with its RFP page.</li>
        <li>Contradictions inside the RFP are flagged for you to decide, never silently picked.</li>
        <li>Short questions that ask for real values (turnover per financial year, staff, projects); one answer settles pass/fail and marks.</li>
        <li>A live verdict and an estimated technical score while you answer; answers are remembered for the next tender.</li>
      </ul>
      <p className="note">Federal EPADS tenders and Bid Data Sheets laid out as “ITB 16.1 · value” (Sindh, PPRA, World Bank style) are read in full.</p>
    </section>
  );
}

function StatusCell({ r }) {
  if (r.status === "ready") return <span className="badge tone-good">Ready</span>;
  if (r.status === "failed")
    return (
      <div className="status-cell">
        <span className="badge tone-bad" style={{ alignSelf: "flex-start" }}>
          Failed
        </span>
        <span className="cell-sub">{r.error}</span>
      </div>
    );
  const pct = r.total ? Math.round((100 * r.done) / r.total) : 0;
  return (
    <div className="status-cell">
      <span className="cell-sub">
        <span className="spinner" aria-hidden="true" /> {r.status === "queued" ? "Queued" : r.stage}
        {r.total > 1 ? ` ${r.done}/${r.total}` : ""} {r.note}
      </span>
      <span className="progress-line" role="progressbar" aria-valuenow={pct} aria-valuemin={0} aria-valuemax={100}>
        <span style={{ width: `${pct}%` }} />
      </span>
    </div>
  );
}

function TenderTable({ rfps, onChange }) {
  async function remove(r) {
    if (!window.confirm(`Delete "${r.title || r.filename}" and its answers?`)) return;
    try {
      await api.deleteRfp(r.id);
      onChange();
    } catch (err) {
      notify(err.message);
    }
  }

  async function retry(r) {
    try {
      await api.retry(r.id);
      onChange();
    } catch (err) {
      notify(err.message);
    }
  }

  if (!rfps.length) return <Empty title="No tenders yet" text="Upload an RFP above to start." />;

  return (
    <section className="card table-card">
      <div className="table-toolbar">
        <span className="table-title">
          Tenders <span className="muted">· {rfps.length}</span>
        </span>
      </div>
      <div className="table-wrap">
        <table className="results">
          <thead>
            <tr>
              <th>Tender</th>
              <th>Status</th>
              <th className="hide-sm">Bid deadline</th>
              <th>Verdict</th>
              <th>Technical Score</th>
              <th className="col-actions">
                <span className="sr-only">Actions</span>
              </th>
            </tr>
          </thead>
          <tbody>
            {rfps.map((r) => {
              const open = () => (window.location.hash = `#/tender/${r.id}`);
              return (
                <tr key={r.id} className="clickable" onClick={open}>
                  <td>
                    <div className="cell-title">{r.title || r.filename}</div>
                    <div className="cell-sub">
                      {[r.reference, r.title ? r.filename : null, r.page_count ? `${r.page_count} pages` : null].filter(Boolean).join(" · ")}
                    </div>
                    {r.conflicts > 0 && (
                      <span className="flag flag-check">
                        {r.conflicts} conflict{r.conflicts > 1 ? "s" : ""} to decide
                      </span>
                    )}
                  </td>
                  <td>
                    <StatusCell r={r} />
                  </td>
                  <td className="hide-sm">{r.deadline ? fmtDate(r.deadline) : <span className="muted">—</span>}</td>
                  <td>
                    {r.verdict ? (
                      <>
                        <span className={`verdict-chip ${r.verdict}`}>
                          <span className="kpi-dot" aria-hidden="true" />
                          {VERDICT[r.verdict]}
                        </span>
                        <div className="cell-sub">
                          {r.answered} of {r.total_questions} answered
                        </div>
                      </>
                    ) : (
                      <span className="muted">—</span>
                    )}
                  </td>
                  <td>
                    {r.score ? (r.score.lots?.length ? r.score.lots : [r.score]).map((s) => (
                    <div key={s.lot ?? ""}>{s.lot ? `${s.lot}: ` : ""}{fmtRange(s.min, s.max)} / {fmtNum(s.total)}</div>
                  )) : <span className="muted">—</span>}
                  </td>
                  <td className="col-actions" onClick={(e) => e.stopPropagation()}>
                    {r.status === "failed" && (
                      <button type="button" className="btn secondary small-btn" onClick={() => retry(r)}>
                        Retry
                      </button>
                    )}{" "}
                    <a className="btn secondary small-btn" href={`#/tender/${r.id}`}>
                      Open
                    </a>{" "}
                    {!busy(r) && (
                      <button type="button" className="btn ghost small-btn danger" onClick={() => remove(r)}>
                        Delete
                      </button>
                    )}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </section>
  );
}