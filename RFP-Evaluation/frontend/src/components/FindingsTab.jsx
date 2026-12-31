import { useState } from "react";
import { Empty, PageLink, PageLinks } from "./common.jsx";

function Table({ title, count, columns, children, toolbar }) {
  return (
    <section className="card table-card">
      <div className="table-toolbar">
        <span className="table-title">
          {title} <span className="muted">· {count}</span>
        </span>
        {toolbar}
      </div>
      <div className="table-wrap">
        <table className="results">
          <thead>
            <tr>
              {columns.map((c) => (
                <th key={c.label} className={c.className}>
                  {c.label}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>{children}</tbody>
        </table>
      </div>
    </section>
  );
}

function SimpleTable({ title, findings, onOpenPdf, note }) {
  if (!findings.length) return null;
  return (
    <Table title={title} count={findings.length} columns={[{ label: "Item" }, { label: "Page", className: "col-page" }]}>
      {findings.map((f) => (
        <tr key={f.id}>
          <td>
            {f.summary}
            {note && note(f)}
          </td>
          <td className="col-page">
            <PageLinks sources={f.sources} onOpen={onOpenPdf} />
          </td>
        </tr>
      ))}
    </Table>
  );
}

export default function FindingsTab({ result, onOpenPdf }) {
  const [onlyRejections, setOnlyRejections] = useState(false);
  const F = result.findings;
  const by = (...cats) => F.filter((f) => cats.includes(f.category));
  const flagged = F.filter((f) => f.flags.length);
  const eligibility = F.filter((f) => f.data.requirement).sort((a, b) => a.data.number - b.data.number);
  const method = F.find((f) => f.category === "EVAL_METHOD" && f.data.technical_marks !== undefined);
  const evals = by("EVAL_TECH");
  const bds = F.find((f) => f.data.bds_entries);
  const scope = F.find((f) => f.data.positions);
  const otherInfo = by("OTHER", "EVAL_METHOD").filter((f) => !f.data.technical_marks && !f.data.bds_entries && !f.data.positions);
  const candidates = result.candidates.filter((c) => !c.boilerplate && (!onlyRejections || c.disqualification));
  const overridden = (f) =>
    (f.data.overridden || []).map((o) => (
      <div key={o.display} className="cell-sub">
        Standard text elsewhere says “{o.display}” (p.{o.pages.join(", ")}); set aside because the tender-specific value prevails.
      </div>
    ));

  if (!F.length && !result.candidates.length) {
    return <Empty title="Nothing was extracted" text="The document may not be a tender, or its layout is not recognised yet." />;
  }

  return (
    <>
      {flagged.length > 0 && (
        <Table title="Needs a human decision" count={flagged.length} columns={[{ label: "Item" }, { label: "Page", className: "col-page" }]}>
          {flagged.map((f) => (
            <tr key={f.id}>
              <td>
                <div>{f.summary}</div>
                <div className="flags" style={{ marginTop: 6 }}>
                  {f.flags.map((x) => (
                    <span key={x} className={`flag ${x.startsWith("conflict") ? "flag-bad" : "flag-check"}`}>
                      {x}
                    </span>
                  ))}
                </div>
              </td>
              <td className="col-page">
                <PageLinks sources={f.sources} onOpen={onOpenPdf} />
              </td>
            </tr>
          ))}
        </Table>
      )}

      {eligibility.length > 0 && (
        <Table
          title="Eligibility criteria"
          count={eligibility.length}
          columns={[{ label: "#", className: "col-num" }, { label: "Requirement" }, { label: "Proof", className: "hide-sm" }, { label: "Page", className: "col-page" }]}
        >
          {eligibility.map((f) => (
            <tr key={f.id}>
              <td className="col-num">{f.data.label || f.data.number}</td>
              <td>
                {f.data.requirement}
                {f.data.also_scored_in && <div className="cell-sub">Also scored: technical criterion {f.data.also_scored_in}</div>}
              </td>
              <td className="hide-sm">{f.data.document_required ? <span className="badge tone-info">Required</span> : ""}</td>
              <td className="col-page">
                <PageLinks sources={f.sources} onOpen={onOpenPdf} />
              </td>
            </tr>
          ))}
        </Table>
      )}

      {(method || evals.length > 0) && (
        <Table
          title="Technical evaluation"
          count={evals.length}
          toolbar={
            method && (
              <span className="toolbar-filters">
                <span className="muted small">{method.summary}</span>
                <span className={`badge ${Object.values(method.data.checks).every(Boolean) ? "tone-good" : "tone-bad"}`}>
                  {Object.values(method.data.checks).every(Boolean) ? "Marks add up" : "Marks do not add up"}
                </span>
              </span>
            )
          }
          columns={[{ label: "#", className: "col-num" }, { label: "Criterion" }, { label: "Max" }, { label: "How it is scored" }, { label: "Page", className: "col-page" }]}
        >
          {evals.map((f) => (
            <tr key={f.id}>
              <td className="col-num">{f.data.number}</td>
              <td>{f.data.criterion}</td>
              <td>
                <strong>{f.data.max_marks ?? "?"}</strong>
              </td>
              <td>
                {f.data.slabs.length ? (
                  <ul className="slabs" style={{ margin: 0 }}>
                    {f.data.slabs.map((s) => (
                      <li key={s.condition}>
                        {s.condition} → <strong>{s.points}</strong>
                      </li>
                    ))}
                  </ul>
                ) : (
                  <span className="muted">{f.data.scored_by}</span>
                )}
              </td>
              <td className="col-page">
                <PageLinks sources={f.sources} onOpen={onOpenPdf} />
              </td>
            </tr>
          ))}
        </Table>
      )}

      <SimpleTable title="Key dates" findings={by("DATES").filter((f) => !f.flags.length)} onOpenPdf={onOpenPdf} />
      <SimpleTable
        title="Bid rules and securities"
        findings={by("ELIG_STRUCT", "BID_RULES", "SECURITY").filter((f) => f.data.number === undefined && !f.flags.length)}
        onOpenPdf={onOpenPdf}
        note={overridden}
      />
      <SimpleTable title="Other key terms" findings={by("TECH_COMPLIANCE", "COMMERCIAL")} onOpenPdf={onOpenPdf} />
      <SimpleTable title="Documents to submit" findings={by("DOC_REQ")} onOpenPdf={onOpenPdf} />
      {scope && (
        <section className="card">
          <h3>Scope</h3>
          <ol className="bullets">
            {scope.data.positions.map((p) => (
              <li key={p.number}>{p.title}</li>
            ))}
          </ol>
        </section>
      )}
      <SimpleTable title="Other information" findings={otherInfo} onOpenPdf={onOpenPdf} />

      {bds && (
        <Table title="Bid Data Sheet" count={bds.data.bds_entries.length} columns={[{ label: "Clause" }, { label: "Value" }, { label: "Page", className: "col-page" }]}>
          {bds.data.bds_entries.map((e, i) => (
            <tr key={`${e.clause}-${i}`}>
              <td style={{ whiteSpace: "nowrap" }}>{e.clause}</td>
              <td>{e.text}</td>
              <td className="col-page">
                <PageLink source={e} onOpen={onOpenPdf} />
              </td>
            </tr>
          ))}
        </Table>
      )}

      {result.candidates.some((c) => !c.boilerplate) && (
        <Table
          title="Other requirement-like paragraphs to review"
          count={candidates.length}
          toolbar={
            <span className="toolbar-filters">
              <button type="button" className={`chip-btn${onlyRejections ? " active" : ""}`} onClick={() => setOnlyRejections((v) => !v)}>
                Rejection clauses only
              </button>
            </span>
          }
          columns={[{ label: "Kind" }, { label: "Text" }, { label: "Page", className: "col-page" }]}
        >
          {candidates.map((c, i) => (
            <tr key={`${c.pdf_page}-${i}`}>
              <td>
                <span className={`flag ${c.disqualification ? "flag-bad" : "flag-neutral"}`}>{c.disqualification ? "Rejection" : c.category}</span>
              </td>
              <td className="small">{c.text}</td>
              <td className="col-page">
                <PageLink source={c} onOpen={onOpenPdf} />
              </td>
            </tr>
          ))}
        </Table>
      )}
    </>
  );
}
