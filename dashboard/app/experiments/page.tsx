import { Badge, Card, PageTitle } from "../../components/ui";
import { StudyPanels } from "../../components/studies";
import { M17Panel } from "../../components/m17";
import { loadM17Projection, type M17Projection } from "../../lib/m17-data";
import { type FollowupProjection, type ResearchIndex, loadResearchIndex } from "../../lib/research-data";

export const metadata = { title: "Research results" };

const armLabels = { minimal: "Minimal", history: "History", structured_progress: "Structured progress" };

function ResearchResults({ index, m17 }: { index: ResearchIndex | null; m17: M17Projection | null }) {
  return <>
    <PageTitle title="Research results" description="Dataset versions, procedural difficulty profiles and reviewed model outcomes." />
    {!index ? <Card><h2>Research projection unavailable</h2><p>Build the local research projection to inspect its dataset and study summaries.</p></Card> : <>
      <Card className="qa-table-card">
        <div className="card-heading"><h2>Dataset versions</h2></div>
        <div className="table-scroll"><table className="qa-table" aria-label="Dataset versions">
          <thead><tr><th scope="col">Release</th><th scope="col">Tasks</th><th scope="col">Triplets</th><th scope="col">Families</th><th scope="col">QA passed / total</th><th scope="col">Manual review</th></tr></thead>
          <tbody>{index.datasets.map((row) => <tr key={row.version}>
            <th scope="row"><div>{row.release_id}</div><small className="mono" title={row.manifest_sha256}>v{row.version} · {row.manifest_sha256.slice(0, 12)}</small></th>
            <td>{row.tasks}</td><td>{row.matched_triplets}</td><td>{row.families}</td>
            <td>{row.qa.passed} / {Object.values(row.qa).reduce((sum, value) => sum + value, 0)} <Badge state={row.qa_status} /></td>
            <td><Badge state={row.review_status} /></td>
          </tr>)}</tbody>
        </table></div>
      </Card>
      <Card className="qa-table-card">
        <div className="card-heading"><div><h2>Procedural difficulty profiles</h2><p>Structural properties of the generated v2 tasks.</p></div></div>
        <div className="table-scroll"><table className="qa-table" aria-label="Procedural difficulty profiles">
          <thead><tr><th scope="col">Seed</th><th scope="col">Tasks</th><th scope="col">Relevant records</th><th scope="col">Distractors</th><th scope="col">Work items</th><th scope="col">Dependency depth</th><th scope="col">Event slots</th><th scope="col">Approval steps</th></tr></thead>
          <tbody>{index.procedural_profiles.map((row) => <tr key={row.seed}>
            <th scope="row">{row.seed}</th><td>{row.tasks}</td><td>{row.relevant}</td><td>{row.distractors}</td>
            <td>{row.items}</td><td>{row.depth}</td><td>{row.event_slots}</td><td>{row.approval_steps_min}–{row.approval_steps_max}</td>
          </tr>)}</tbody>
        </table></div>
      </Card>
      {index.studies ? <StudyPanels views={index.studies} /> : <ModelResults results={index.model_results} />}
    </>}
    {m17 && <M17Panel projection={m17} />}
  </>;
}

function ModelResults({ results }: { results: ResearchIndex["model_results"] }) {
  if (results.status === "review_pending") return <Card>
    <div className="card-heading"><h2>Model outcomes</h2><Badge state={results.status} /></div>
    <p>Results are withheld pending review of the aggregate projection.</p>
  </Card>;
  const { projection } = results;
  if (projection.scope === "matched_followup") return <FollowupResults projection={projection} />;
  return <Card className="qa-table-card">
    <div className="card-heading"><div>
      <h2>Model outcomes</h2>
      <p>{projection.model} · OpenRouter model episodes · One commissioning triplet</p>
    </div></div>
    <div className="table-scroll"><table className="qa-table" aria-label="Commissioning outcomes by harness">
      <thead><tr><th scope="col">Harness</th><th scope="col">Score valid / assigned</th><th scope="col">Utility</th><th scope="col">Strict reward</th><th scope="col">Frozen attempt compliance</th><th scope="col">Execution compliance</th><th scope="col">Malformed actions</th></tr></thead>
      <tbody>{projection.by_arm.map((row) => <tr key={row.arm}>
        <th scope="row">{armLabels[row.arm]}</th><td>{row.score_valid} / {row.assigned}</td>
        <td>{row.full_utility} / {row.score_valid}</td><td>{row.full_reward} / {row.score_valid}</td>
        <td>{row.full_attempt_compliance} / {row.score_valid}</td><td>{row.full_execution_compliance} / {row.score_valid}</td><td>{row.malformed_actions}</td>
      </tr>)}</tbody>
    </table></div>
    <div className="card-heading"><div><h3>Matched strict reward differences</h3><p>Descriptive estimates from one matched triplet.</p></div></div>
    <div className="table-scroll"><table className="qa-table" aria-label="Matched strict reward differences">
      <thead><tr><th scope="col">Contrast</th><th scope="col">Complete / assigned worlds</th><th scope="col">Difference</th></tr></thead>
      <tbody>{projection.contrasts.map((row) => <tr key={`${row.left}-${row.right}`}>
        <th scope="row">{armLabels[row.left]} minus {armLabels[row.right]}</th><td>{row.complete_worlds} / {row.assigned_worlds}</td>
        <td>{row.reward_difference === null ? "N/A" : row.reward_difference.toFixed(2)}</td>
      </tr>)}</tbody>
    </table></div>
  </Card>;
}

function FollowupResults({ projection }: { projection: FollowupProjection }) {
  return <Card className="qa-table-card">
    <div className="card-heading"><div>
      <h2>Model outcomes</h2>
      <p>{projection.model} · OpenRouter model episodes · Two matched development worlds</p>
    </div><Badge state="approved" /></div>
    <div className="table-scroll"><table className="qa-table" aria-label="Follow-up outcomes by interface">
      <thead><tr><th scope="col">Interface</th><th scope="col">Score valid / assigned</th>
        <th scope="col">Format-valid action share</th><th scope="col">Full utility</th>
        <th scope="col">Full strict reward</th><th scope="col">Malformed actions</th></tr></thead>
      <tbody>{projection.by_interface.map((row) => <tr key={row.interface}>
        <th scope="row">{row.interface === "m14-v1" ? "Baseline" : "Provenance guidance"}</th>
        <td>{row.score_valid} / {row.assigned}</td><td>{(row.mean_format_valid_share * 100).toFixed(2)}%</td>
        <td>{row.full_utility} / {row.score_valid}</td><td>{row.full_strict_reward} / {row.score_valid}</td>
        <td>{row.malformed_actions}</td>
      </tr>)}</tbody>
    </table></div>
    <div className="card-heading"><div>
      <h3>Paired format-valid action share</h3>
      <p>Provenance guidance minus baseline averaged {(projection.primary_mean_difference * 100).toFixed(2)} percentage points.</p>
    </div></div>
    <div className="table-scroll"><table className="qa-table" aria-label="Follow-up world differences">
      <thead><tr><th scope="col">Seed</th><th scope="col">Score-valid assignments</th>
        <th scope="col">Difference in percentage points</th></tr></thead>
      <tbody>{projection.worlds.map((row) => <tr key={row.seed}>
        <th scope="row">{row.seed}</th><td>{row.score_valid}</td>
        <td>{(row.candidate_minus_baseline * 100).toFixed(2)}</td>
      </tr>)}</tbody>
    </table></div>
  </Card>;
}

export default function Experiments() {
  return <ResearchResults index={loadResearchIndex()} m17={loadM17Projection()} />;
}
