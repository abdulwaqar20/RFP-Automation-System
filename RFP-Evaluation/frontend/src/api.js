// Calls to the FastAPI backend. Every error becomes an Error with a readable message.
const API_URL = import.meta.env.VITE_API_URL || "";
const BASE = "/stage1/api";

async function request(method, path, body, isForm = false) {
  let res;
  try {
    res = await fetch(`${API_URL}${path}`, {
      method,
      headers: body !== undefined && !isForm ? { "Content-Type": "application/json" } : undefined,
      body: body === undefined ? undefined : isForm ? body : JSON.stringify(body),
    });
  } catch {
    throw new Error("Cannot reach the backend. Make sure it is running (python -m app).");
  }
  if (res.status === 204) return null;
  const type = res.headers.get("content-type") || "";
  const data = type.includes("json") ? await res.json() : await res.text();
  if (!res.ok) {
    const detail = data && typeof data === "object" ? data.detail : null;
    throw new Error(typeof detail === "string" ? detail : `Request failed (${res.status})`);
  }
  return data;
}

export const api = {
  listRfps: () => request("GET", `${BASE}/rfps`),
  getRfp: (id) => request("GET", `${BASE}/rfps/${id}`),
  upload: (file, ocr) => {
    const form = new FormData();
    form.append("file", file);
    form.append("ocr", ocr ? "true" : "false");
    return request("POST", `${BASE}/rfps`, form, true);
  },
  deleteRfp: (id) => request("DELETE", `${BASE}/rfps/${id}`),
  retry: (id) => request("POST", `${BASE}/rfps/${id}/retry`),
  result: (id) => request("GET", `${BASE}/rfps/${id}/result`),
  questions: (id) => request("GET", `${BASE}/rfps/${id}/questions`),
  answer: (id, qid, payload) => request("PUT", `${BASE}/rfps/${id}/answers/${qid}`, payload),
  // a reviewer's minimum where the RFP is unclear; threshold null removes it. Returns the whole questions view.
  decide: (id, qid, threshold) => request("PUT", `${BASE}/rfps/${id}/decisions/${qid}`, { threshold }),
  saveToProfile: (id) => request("POST", `${BASE}/rfps/${id}/profile`),
  profile: () => request("GET", `${BASE}/profile`),
  stage2: (id) => request("GET", `${BASE}/tenders/${id}/stage2`),
  deleteProfile: (key) => request("DELETE", `${BASE}/profile/${encodeURIComponent(key)}`),
};

// Throws (with the backend's message) when the RFP is not eligible, so the page only leaves on success.
export async function handoffToStage2(tenderId) {
  const data = await request("POST", `${BASE}/tenders/${tenderId}/handoff`);
  window.location.assign(`${API_URL}${data.redirect_url}`);
  return data;
}

export const pdfUrl = (id, page) => `${API_URL}${BASE}/rfps/${id}/pdf${page ? `#page=${page}` : ""}`;
export const reportUrl = (id) => `${API_URL}${BASE}/rfps/${id}/report`;
export const resultUrl = (id) => `${API_URL}${BASE}/rfps/${id}/result`;