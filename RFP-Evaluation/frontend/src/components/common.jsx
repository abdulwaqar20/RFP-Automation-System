import { useEffect } from "react";
import { pdfUrl } from "../api.js";
import { CheckIcon, CloseIcon } from "./icons.jsx";

/** The white step bar under the top bar (sticky), as in the Resume Shortlister. */
export function TabBar({ tabs, active, right, before }) {
  return (
    <nav className="tabbar" aria-label="Sections">
      <div className="bar-inner">
        <div className="tabs">
          {before}
          {tabs.map((t, i) => (
            <a
              key={t.id}
              href={t.href}
              className={`tab${active === t.id ? " active" : ""}`}
              aria-current={active === t.id ? "page" : undefined}
            >
              {t.numbered !== false && (
                <span className={`tab-mark${t.done ? " done" : ""}`} aria-hidden="true">
                  {t.done ? <CheckIcon /> : i + 1}
                </span>
              )}
              {t.label}
            </a>
          ))}
        </div>
        {right}
      </div>
    </nav>
  );
}

export function Empty({ title, text, action }) {
  return (
    <div className="card empty">
      <strong>{title}</strong>
      {text && <p>{text}</p>}
      {action}
    </div>
  );
}

export function Loading({ text }) {
  return (
    <div className="card loading">
      <span className="spinner" aria-hidden="true" />
      {text}
    </div>
  );
}

/** A small "p.31" button that opens the RFP at that page in the side panel. */
export function PageLink({ source, onOpen, label }) {
  if (!source || !source.pdf_page) return null;
  const printed = source.printed_page || source.page;
  return (
    <button type="button" className="link-btn" onClick={() => onOpen(source)}>
      {label || (printed ? `p.${printed}` : `PDF p.${source.pdf_page}`)}
    </button>
  );
}

export function PageLinks({ sources, onOpen }) {
  const seen = new Set();
  const unique = (sources || []).filter((s) => !seen.has(s.pdf_page) && seen.add(s.pdf_page));
  return (
    <span className="chips">
      {unique.map((s) => (
        <PageLink key={s.pdf_page} source={s} onOpen={onOpen} />
      ))}
    </span>
  );
}

/** The RFP PDF at a page, in a panel sliding in from the right (like the Resume Shortlister's CV viewer). */
export function PdfPanel({ rfpId, source, title, onClose }) {
  useEffect(() => {
    const onKey = (e) => e.key === "Escape" && onClose();
    document.addEventListener("keydown", onKey);
    const overflow = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    return () => {
      document.removeEventListener("keydown", onKey);
      document.body.style.overflow = overflow;
    };
  }, [onClose]);

  const page = source?.pdf_page || 1;
  const printed = source?.printed_page || source?.page;
  return (
    <div className="viewer-backdrop" onMouseDown={(e) => e.target === e.currentTarget && onClose()}>
      <aside className="viewer" role="dialog" aria-modal="true" aria-label="RFP document">
        <div className="viewer-head">
          <div className="viewer-title-row">
            <div className="viewer-who">
              <h2>{title}</h2>
              <span className="viewer-file">
                {printed ? `Page ${printed}` : `PDF page ${page}`}
                {source?.section ? ` · ${source.section}` : ""}
              </span>
            </div>
            <div className="panel-actions">
              <a className="btn secondary small-btn" href={pdfUrl(rfpId, page)} target="_blank" rel="noopener noreferrer">
                Open in new tab
              </a>
              <button type="button" className="icon-btn" onClick={onClose} aria-label="Close">
                <CloseIcon />
              </button>
            </div>
          </div>
          {source?.text && <div className="viewer-quote note">“{source.text}”</div>}
        </div>
        <div className="viewer-body">
          {/* key: a new page must load a new frame; changing only the #page of a loaded PDF does not jump */}
          <iframe key={page} className="viewer-pdf" src={pdfUrl(rfpId, page)} title={`RFP page ${page}`} />
        </div>
      </aside>
    </div>
  );
}
