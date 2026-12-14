import { useEffect, useState } from "react";
import { onNotify } from "./toast.js";
import TendersPage from "./components/TendersPage.jsx";
import TenderPage from "./components/TenderPage.jsx";
import ProfilePage from "./components/ProfilePage.jsx";

const LOGO_LIGHT = `${import.meta.env.BASE_URL}brand/logo-light.png`;

// #/                      tenders (upload + list)
// #/tender/<id>/<tab>     one tender: questions | findings | report
// #/profile               company profile
function parseRoute(hash) {
  const parts = hash.replace(/^#\/?/, "").split("/").filter(Boolean);
  if (parts[0] === "tender" && parts[1]) return { page: "tender", id: parts[1], tab: parts[2] || "questions" };
  if (parts[0] === "profile") return { page: "profile" };
  return { page: "tenders" };
}

export default function App() {
  const [route, setRoute] = useState(() => parseRoute(window.location.hash));
  const [toast, setToast] = useState("");

  useEffect(() => {
    const onHash = () => {
      setRoute(parseRoute(window.location.hash));
      window.scrollTo(0, 0);
    };
    window.addEventListener("hashchange", onHash);
    return () => window.removeEventListener("hashchange", onHash);
  }, []);

  useEffect(() => {
    let timer;
    const off = onNotify((message) => {
      setToast(message);
      clearTimeout(timer);
      timer = setTimeout(() => setToast(""), 3500);
    });
    return () => {
      off();
      clearTimeout(timer);
    };
  }, []);

  return (
    <div className="app">
      <header className="topbar">
        <div className="bar-inner">
          <a className="brand" href="#/" aria-label="RFP Evaluation home">
            <img src={LOGO_LIGHT} alt="Sapphire Consulting Services" width="203" height="51" />
            <span className="brand-divider" aria-hidden="true" />
            <span className="brand-app">RFP Evaluation</span>
          </a>
        </div>
      </header>

      {route.page === "tender" && <TenderPage key={route.id} id={route.id} tab={route.tab} />}
      {route.page === "profile" && <ProfilePage />}
      {route.page === "tenders" && <TendersPage />}

      <footer className="footer">
        <div className="bar-inner">
          <span>Sapphire Consulting Services</span>
          <span>Extracted automatically, every item with its RFP page. The official RFP is the binding document.</span>
        </div>
      </footer>

      {toast && (
        <div className="toast" role="status">
          {toast}
        </div>
      )}
    </div>
  );
}
