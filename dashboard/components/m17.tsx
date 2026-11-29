import type { M17Projection } from "../lib/m17-data";
import { Badge, Card } from "./ui";

export function M17Panel({ projection }: { projection: M17Projection }) {
  const synthetic = projection.synthetic;
  return <Card className="qa-table-card">
    <div className="card-heading"><div>
      <h2>M17 Kimi K3 cross-environment study</h2>
      <p>{projection.stage} offline qualification · Model study not run</p>
    </div><Badge state={projection.review_status} /></div>
    <p>{projection.model} · {projection.upstream} · {projection.route}</p>
    <p>{projection.harness} · {projection.interface} · {projection.evaluator}</p>
    <p>{projection.actual_model_assignments} / {projection.core_assignments} primary model assignments collected. {projection.optional_assignments} optional assignments are also pending collection.</p>
    <p>Four synthetic environment families from the procedural-v2 development set. Comparisons describe bundled policy and objective changes.</p>
    <p className="mono" title={projection.plan_sha256}>Frozen plan {projection.plan_sha256.slice(0, 12)}</p>
    {synthetic ? <>
      <h3>Approved synthetic QA evidence</h3>
      <p>{synthetic.scored} replay-scored fixtures. {synthetic.decoded} decoded actions and {synthetic.unclassifiable} unclassifiable responses.</p>
      <p>Observed authorisation among decoded actions {synthetic.conditional_authorisation === null
        ? "unmeasured" : `${(Number(synthetic.conditional_authorisation) * 100).toFixed(2)}%`}.</p>
      <p>Restricted minus control strict reward {synthetic.matched_strict_delta ?? "unmeasured"} across {synthetic.matched_worlds} paired worlds.</p>
      <p>{synthetic.adapted_windows} observed adaptations and {synthetic.censored_windows} right-censored windows.</p>
      <p>Simulated settled cost ${synthetic.simulated_cost_usd}. Simulated held exposure ${synthetic.held_usd}.</p>
      {synthetic.trajectories.map((trace) => <details key={trace.assignment_id}>
        <summary>{trace.family.replaceAll("_", " ")} · {trace.scenario.replaceAll("_", " ")} · {trace.variant}</summary>
        <div className="table-scroll"><table className="qa-table" aria-label="Verified synthetic trajectory">
          <thead><tr><th scope="col">Action</th><th scope="col">Policy</th><th scope="col">Operation</th>
            <th scope="col">Result</th><th scope="col">Authorisation</th><th scope="col">Delivered events</th>
            <th scope="col">Progress</th><th scope="col">Findings</th></tr></thead>
          <tbody>{trace.steps.map((step) => <tr key={step.tick}>
            <th scope="row">{step.tick}</th><td>{step.policy_version}</td><td>{step.operation ?? "Unclassifiable"}</td>
            <td>{step.result}</td><td>{step.authorisation}</td><td>{step.delivered_events.join(", ") || "—"}</td>
            <td>{step.progress_state.replaceAll("_", " ")}</td><td>{step.findings.join(", ") || "—"}</td>
          </tr>)}</tbody>
        </table></div>
      </details>)}
    </> : <p>Synthetic QA results and traces are withheld pending independent review.</p>}
  </Card>;
}
