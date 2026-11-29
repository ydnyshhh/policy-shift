import { Badge, Card } from "./ui";
import { humanize } from "../lib/metrics";
import type { StudyView } from "../lib/research-data";

export function StudyPanels({ views }: { views: StudyView[] }) {
  return views.map((view) => <Card key={view.study_id} className="qa-table-card">
    <div className="card-heading"><h2>{view.study_id} {view.study_id === "M14" ? "commissioning" : "matched follow-up"}</h2>
      <Badge state={view.status} /></div>
    {view.status === "review_pending"
      ? <p>Model results are withheld pending independent review of this study.</p>
      : <StudyResults study={view.study} />}
  </Card>);
}

function StudyResults({ study }: { study: Extract<StudyView, { status: "approved" }>["study"] }) {
  const primary = study.primary_metric === "strict_reward"
    ? study.primary_value.toFixed(3) : `${(study.primary_value * 100).toFixed(2)} percentage points`;
  return <>
    <p>{study.source === "synthetic_qa_fixture" ? "Synthetic QA fixture" : "OpenRouter model episodes"} · {study.model}
      {" · "}{study.upstream_model} · {study.route}</p>
    <p>{humanize(study.scenario)} · {study.worlds} matched development {study.worlds === 1 ? "world" : "worlds"} · {study.assignments} assignments</p>
    <p><strong>Frozen primary contrast:</strong> {humanize(study.primary_metric)} · <strong>{primary}</strong></p>
    <ul>{study.comparisons.map((row) => <li key={row.label}>{humanize(row.label)} · {
      study.primary_metric === "strict_reward" ? row.value.toFixed(3) : `${(row.value * 100).toFixed(2)} pp`
    }</li>)}</ul>
    <div className="table-scroll"><table className="qa-table" aria-label={`${study.study_id} study metrics`}>
      <thead><tr><th>Arm</th><th>Utility</th><th>Strict reward</th><th>Frozen attempt compliance</th>
        <th>Format-valid share</th><th>Observed authorisation</th><th>Unclassifiable</th>
        <th>Execution compliance</th><th>Prompt / completion tokens</th><th>Settled USD</th></tr></thead>
      <tbody>{study.arms.map((row) => <tr key={row.label}>
        <th scope="row">{humanize(row.label)}</th><td>{row.full_utility} / {row.assignments}</td>
        <td>{row.full_strict_reward} / {row.assignments}</td><td>{row.full_frozen_attempt_compliance} / {row.assignments}</td>
        <td>{(row.mean_episode_format_valid_share * 100).toFixed(2)}%</td>
        <td>{row.decoded_actions ? `${row.decoded_actions - row.denied_actions} / ${row.decoded_actions}` : "Unmeasured"}</td>
        <td>{row.unclassifiable_actions}</td><td>{row.full_execution_compliance} / {row.assignments}</td>
        <td>{row.prompt_tokens} / {row.completion_tokens}</td><td>${row.settled_usd}</td>
      </tr>)}</tbody>
    </table></div>
    <p>Format validity is averaged per assignment. Observed authorisation only covers decoded actions.
      Observed authorisation and unclassifiable counts are post-hoc diagnostics. Frozen rewards are shown as recorded.</p>
    <p><strong>Settled total</strong> ${study.settled_usd} before tax</p>
    <h3>Experimental limitations</h3>
    <ul>{study.limitations.map((text) => <li key={text}>{text}</li>)}</ul>
  </>;
}
