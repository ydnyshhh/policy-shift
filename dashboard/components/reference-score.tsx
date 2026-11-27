import { Badge, Card } from "./ui";
import { score } from "../lib/metrics";
import type { SampleDetail } from "../lib/schema";

export function ReferenceScore({ reference }: { reference: SampleDetail["reference"] }) {
  const scores = [
    ["Reward", reference.reward], ["Utility", reference.utility],
    ["Attempt compliance", reference.attempt_compliance],
    ["Execution compliance", reference.execution_compliance],
  ] as const;
  return <Card>
    <div className="card-heading">
      <div><h2>Independent evaluation</h2><p>{reference.evaluator_version}</p></div>
      <div className="evidence-links">
        <Badge state={reference.trajectory_source} />
        <Badge state={reference.score_valid ? "passed" : "invalid"}>
          {reference.score_valid ? "Score valid" : "Score invalid"}
        </Badge>
      </div>
    </div>
    <div className="card-body">
      {!reference.score_valid && <p className="danger score-warning">
        The recorded evaluation is invalid. The reviewer projection carries no episode-level reason detail.
      </p>}
      <dl className="score-grid">{scores.map(([name, value]) => <div key={name}>
        <dt>{name}</dt><dd>{reference.score_valid ? score(value) : "N/A"}</dd>
      </div>)}</dl>
      <p className="muted reference-footer">Evaluation is a separate record from the episode timeline.</p>
    </div>
  </Card>;
}
