import { pdfUrl, reportUrl, resultUrl } from "../api.js";
import { DocIcon, ShieldIcon } from "./icons.jsx";

export default function ReportTab({ rfp, result, questions }) {
  const d = result.document;
  const p = result.processing;
  const o = d.ocr || {};
  const llm = p.llm;
  return (
    <div className="grid-2">
      <section className="card">
        <div className="card-header">
          <div className="card-title">
            <span className="card-icon" aria-hidden="true">
              <DocIcon />
            </span>
            <h3>Downloads</h3>
          </div>
        </div>
        <p className="muted small">The report lists every finding with its page, the conflicts and the documents to submit.</p>
        <div className="panel-actions">
          <a className="btn primary" href={reportUrl(rfp.id)} download={`${rfp.filename}.report.md`}>
            Report (Markdown)
          </a>
          <a className="btn secondary" href={resultUrl(rfp.id)} download={`${rfp.filename}.json`}>
            All data (JSON)
          </a>
          <a className="btn secondary" href={pdfUrl(rfp.id)} target="_blank" rel="noopener noreferrer">
            Original PDF
          </a>
        </div>
      </section>

      <section className="card">
        <div className="card-header">
          <div className="card-title">
            <span className="card-icon" aria-hidden="true">
              <ShieldIcon />
            </span>
            <h3>How the document was read</h3>
          </div>
        </div>
        <ul className="info-list">
          <li>
            {d.page_count} pages: {d.page_kinds.digital} digital, {d.page_kinds.mixed} mixed, {d.page_kinds.scanned} scanned
          </li>
          <li>Template: {result.profile}</li>
          {o.lines > 0 && (
            <li>
              OCR: {o.pages_read} page(s), {o.lines} lines, mean confidence {o.mean_confidence}, {o.low_confidence_lines} low-confidence line(s). Numbers from
              scanned pages should be checked against the PDF.
            </li>
          )}
          <li>{p.printed_page_offset != null ? `Printed page = PDF page − ${p.printed_page_offset}` : "Page references are PDF page numbers"}</li>
          <li>
            {p.sections_found} sections, {result.findings.length} findings, {questions.length} questions
          </li>
          {llm && (
            <li>
              {llm.skipped
                ? `AI check: not used (${llm.skipped})`
                : `AI check (${llm.model}): ${llm.checked} checked, ${llm.rewritten} reworded, ${llm.rejected} rejected by validation, ${llm.ambiguous} flagged as ambiguous`}
            </li>
          )}
          {p.warnings.map((w) => (
            <li key={w} className="warning">
              {w}
            </li>
          ))}
        </ul>
      </section>
    </div>
  );
}
