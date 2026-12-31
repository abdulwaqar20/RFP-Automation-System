import { useCallback, useEffect, useState } from "react";
import { api } from "../api.js";
import { fmtDate, profileLabel, profileValue } from "../format.js";
import { notify } from "../toast.js";
import { Empty, Loading, TabBar } from "./common.jsx";
import { CloseIcon } from "./icons.jsx";
import { TOP_TABS } from "./TendersPage.jsx";

export default function ProfilePage() {
  const [profile, setProfile] = useState(null);
  const [error, setError] = useState("");

  const load = useCallback(async () => {
    try {
      setProfile(await api.profile());
    } catch (err) {
      setError(err.message);
    }
  }, []);

  useEffect(() => {
    load();
  }, [load]);

  async function remove(key) {
    try {
      await api.deleteProfile(key);
      load();
    } catch (err) {
      notify(err.message);
    }
  }

  const keys = profile ? Object.keys(profile) : [];
  return (
    <>
      <TabBar tabs={TOP_TABS} active="profile" />
      <main className="content">
        {error && (
          <div className="alert" role="alert">
            {error}
          </div>
        )}
        <section className="panel">
          <div className="panel-head">
            <div>
              <h1>Company profile</h1>
              <p>
                Answers saved from earlier tenders, offered as suggestions on new ones. Turnover per year never expires; counts and yes/no answers after 6 months;
                documents after a year.
              </p>
            </div>
          </div>
          {profile === null && !error ? (
            <Loading text="Loading…" />
          ) : keys.length === 0 ? (
            <Empty
              title="Nothing saved yet"
              text="Answer a tender's questions, then press “Save answers to profile”."
              action={
                <a className="btn secondary" href="#/">
                  Go to tenders
                </a>
              }
            />
          ) : (
            <section className="card table-card">
              <div className="table-toolbar">
                <span className="table-title">
                  Saved answers <span className="muted">· {keys.length}</span>
                </span>
              </div>
              <div className="table-wrap">
                <table className="results">
                  <thead>
                    <tr>
                      <th>Item</th>
                      <th>Value</th>
                      <th className="hide-sm">Saved</th>
                      <th className="col-page">
                        <span className="sr-only">Remove</span>
                      </th>
                    </tr>
                  </thead>
                  <tbody>
                    {keys.map((k) => (
                      <tr key={k}>
                        <td className="cell-title">{profileLabel(k)}</td>
                        <td>{profileValue(profile[k].value)}</td>
                        <td className="hide-sm">{fmtDate(profile[k].updated_at.slice(0, 10), false)}</td>
                        <td className="col-page" style={{ textAlign: "right" }}>
                          <button type="button" className="icon-btn" onClick={() => remove(k)} aria-label={`Remove ${profileLabel(k)}`} title="Remove">
                            <CloseIcon />
                          </button>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </section>
          )}
        </section>
      </main>
    </>
  );
}
