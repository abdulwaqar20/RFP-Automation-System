// Display helpers and labels shared by the pages.

export function fmtPKR(n) {
  if (n === null || n === undefined || n === "" || Number.isNaN(Number(n))) return "";
  const v = Number(n);
  if (Math.abs(v) >= 1e6) return `PKR ${(v / 1e6).toLocaleString("en-PK", { maximumFractionDigits: 2 })} million`;
  return `PKR ${v.toLocaleString("en-PK")}`;
}

export function fmtNum(n) {
  return Number(n).toLocaleString("en-PK", { maximumFractionDigits: 2 });
}

export function fmtRange(min, max) {
  return min === max ? fmtNum(min) : `${fmtNum(min)}–${fmtNum(max)}`;
}

export function fmtDate(iso, withTime = true) {
  if (!iso) return "";
  const d = new Date(iso.length === 10 ? `${iso}T00:00` : iso);
  if (Number.isNaN(d.getTime())) return iso;
  const opts = { weekday: "short", day: "numeric", month: "short", year: "numeric" };
  if (withTime && iso.length > 10) Object.assign(opts, { hour: "numeric", minute: "2-digit" });
  return d.toLocaleString("en-GB", opts);
}

export function fileExt(name) {
  return (name.split(".").pop() || "").toUpperCase().slice(0, 4);
}

export function fileSize(bytes) {
  if (bytes < 1024) return "<1 KB";
  if (bytes < 1024 * 1024) return `${Math.round(bytes / 1024)} KB`;
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
}

/** Parses what a person types as an amount: "150,000,000", "150 000 000" -> 150000000. */
export function parseAmount(text) {
  const clean = String(text).replace(/[,\s]/g, "");
  if (clean === "" || !/^\d+(\.\d+)?$/.test(clean)) return null;
  return Number(clean);
}

export const VERDICT = {
  eligible: "Eligible",
  not_eligible: "Not eligible",
  needs_review: "Needs review",
};

export const STATUS = {
  met: { label: "Met", tone: "tone-good" },
  not_met: { label: "Not met", tone: "tone-bad" },
  partial: { label: "Partly met", tone: "tone-warn" },
  needs_review: { label: "Needs review", tone: "tone-warn" },
  na: { label: "Not applicable", tone: "tone-info" },
  unknown: { label: "Not answered", tone: "tone-none" },
};

export const DOC_STATUS = {
  met: { label: "We have it", tone: "tone-good" },
  not_met: { label: "To prepare", tone: "tone-warn" },
  na: { label: "Not applicable", tone: "tone-info" },
  unknown: { label: "Not answered", tone: "tone-none" },
};

export const OPTION = {
  yes: { label: "Yes", tone: "yes" },
  no: { label: "No", tone: "no" },
  partial: { label: "Partly", tone: "maybe" },
  unsure: { label: "Unsure", tone: "maybe" },
  na: { label: "N/A", tone: "" },
  ready: { label: "Ready", tone: "yes" },
  partly: { label: "Partly ready", tone: "maybe" },
  not_ready: { label: "Not ready", tone: "no" },
  have: { label: "We have it", tone: "yes" },
  need: { label: "Need to prepare", tone: "maybe" },
};

export const GROUPS = [
  { id: "eligibility", title: "Eligibility", hint: "Knock-out requirements: failing one usually means the bid is rejected." },
  { id: "bid_rules", title: "Bid rules", hint: "Conditions for submitting a valid bid." },
  { id: "scoring", title: "Scored items", hint: "These earn technical marks but are not pass/fail." },
  { id: "documents", title: "Documents checklist", hint: "Documents to include with the bid." },
];

const PROFILE_LABELS = [
  [/^ai-related turnover:by_fy$/, "AI-related turnover, by financial year"],
  [/^turnover:by_fy$/, "Turnover, by financial year"],
  [/^net worth:by_fy$/, "Net worth, by financial year"],
  [/^staff:ai$/, "Qualified full-time staff (AI)"],
  [/^staff:general$/, "Qualified full-time staff"],
  [/^similar_projects:ai$/, "Similar AI projects completed"],
  [/^similar_projects:general$/, "Similar projects completed"],
  [/^years_operating:(.*)$/, (m) => `Years operating${m[1] && m[1] !== "general" ? ` (${m[1]})` : ""}`],
  [/^years_experience:(.*)$/, (m) => `Years of experience${m[1] === "ai" ? " (AI)" : ""}`],
  [/^document:(.*)$/, (m) => `Document: ${m[1]}`],
  [/^count:(.*)$/, (m) => `Count: ${m[1]}`],
  [/^req:(.*)$/, (m) => `Requirement: ${m[1]}`],
];

export function profileLabel(key) {
  for (const [re, label] of PROFILE_LABELS) {
    const m = key.match(re);
    if (m) return typeof label === "function" ? label(m) : label;
  }
  return key;
}

export function profileValue(v) {
  if (v === null || typeof v !== "object") return String(v);
  if (v.value !== undefined) return fmtNum(v.value);
  if (v.option !== undefined) return OPTION[v.option]?.label || v.option;
  return Object.entries(v).map(([fy, amount]) => `${fy}: ${fmtPKR(amount)}`).join(" · ");
}
