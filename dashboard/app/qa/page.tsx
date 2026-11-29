import { TaskQa } from "../../components/task-qa";
import { DatasetViews } from "../../components/procedural";
import { Card, PageTitle, ReadinessNotice } from "../../components/ui";
import { loadIndex, loadSample } from "../../lib/data";
import { executed, gateLabels, ratio } from "../../lib/metrics";

export const metadata = { title: "QA results" };

export default function Quality() {
  const index = loadIndex();
  const tasks = index.samples.map((sample) => {
    const { receipts, downloads, review } = loadSample(sample);
    return { sample, receipts, downloads, review };
  });
  return <>
    <DatasetViews current="1.0" legacy="/qa/" />
    <PageTitle title="QA results" description="Review the automated gates and the manual review status of the local draft." />
    <ReadinessNotice index={index} />
    <Card className="qa-table-card">
      <div className="card-heading"><div><h2>Full-pack automated gates</h2><p>{index.qa.task_count} generated tasks · {index.qa.receipt_count} gate receipts</p></div></div>
      <div className="table-scroll"><table className="qa-table" aria-label="Full-pack quality gates"><thead><tr><th scope="col">Gate</th><th scope="col">Passed / executed</th><th scope="col">Failed</th><th scope="col">Invalid</th><th scope="col">Not run</th><th scope="col">N/A</th></tr></thead><tbody>
        {index.qa.gates.map(({ check_id, counts }) => <tr id={check_id} key={check_id}>
          <th scope="row"><span className="mono gate-id">{check_id}</span>{gateLabels[check_id]}</th>
          <td>{ratio(counts.passed, executed(counts))}</td><td className={counts.failed ? "danger" : "muted"}>{counts.failed}</td><td className={counts.invalid ? "danger" : "muted"}>{counts.invalid}</td>
          <td>{counts.not_run}</td><td>{counts.not_applicable}</td>
        </tr>)}
      </tbody></table></div>
    </Card>
    <TaskQa tasks={tasks} />
  </>;
}
