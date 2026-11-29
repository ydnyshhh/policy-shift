import Link from "next/link";
import { notFound } from "next/navigation";
import { ReceiptList } from "../../../components/receipts";
import { ProceduralSample } from "../../../components/procedural";
import { Badge, Card, DownloadLink, PageTitle } from "../../../components/ui";
import { loadIndex, loadSample } from "../../../lib/data";
import { humanize, score } from "../../../lib/metrics";
import { loadProcedural } from "../../../lib/procedural-data";

export const dynamicParams = false;

export function generateStaticParams() {
  return [...loadIndex().samples.map(({ task_id }) => ({ id: task_id })),
    ...(loadProcedural()?.release.samples.map(({ task }) => ({ id: task.task_id })) ?? [])];
}

export async function generateMetadata({ params }: { params: Promise<{ id: string }> }) {
  const { id } = await params;
  const sample = loadIndex().samples.find((item) => item.task_id === id);
  const procedural = loadProcedural()?.release.samples.find(({ task }) => task.task_id === id)?.task;
  const selected = sample ?? procedural;
  return { title: selected ? `${humanize(selected.scenario)} · ${selected.variant}` : "Sample" };
}

export default async function SamplePage({ params }: { params: Promise<{ id: string }> }) {
  const { id } = await params;
  const index = loadProcedural();
  const procedural = index?.release.samples.find(({ task }) => task.task_id === id);
  if (index && procedural) return <ProceduralSample sample={procedural} index={index} />;
  const sample = loadIndex().samples.find((item) => item.task_id === id);
  if (!sample) notFound();
  const detail = loadSample(sample);
  const { task, reference, review, downloads, trace } = detail;
  const rawTask = downloads.find((file) => file.kind === "task");
  const projectedTrace = downloads.find((file) => file.kind === "reference");
  const groundTruth = Array.isArray(task.expected_rows) ? task.expected_rows : Object.entries(task.expected_rows).map(([item_id, value]) => ({ item_id, value, sources: [item_id] }));
  return <>
    <p className="breadcrumb"><Link className="text-link" href="/samples/">Samples</Link><span aria-hidden="true">/</span><span className="mono">{id.slice(0, 12)}</span></p>
    <PageTitle title={humanize(task.selection.scenario)} description={`${humanize(sample.family)} · Seed ${task.selection.seed}`}>
      {rawTask && <DownloadLink data={rawTask} primary />}
    </PageTitle>
    <div className="sample-meta"><Badge state={sample.variant} /><Badge state={review.review_status} /><code className="mono hash">{id}</code></div>
    <div className="evidence-links sample-evidence-links">
      <Link className="text-link" href={`/pairs/${sample.pair_id}/`}>Compare matched variants</Link>
      <Link className="text-link" href={`/trajectories/${id}/`}>Inspect reference trajectory</Link>
      <Link className="text-link" href={`/downloads/#downloads-${id}`}>Browse sample downloads</Link>
    </div>
    <div className="detail-grid">
      <Card>
        <div className="card-heading"><div><h2>Agent-visible instruction</h2><p>The instruction supplied at the start of the episode.</p></div></div>
        <div className="card-body"><p className="instruction">{task.instruction}</p><dl className="detail-fields"><div><dt>Action budget</dt><dd>{sample.action_budget ?? "Not recorded"}</dd></div><div><dt>Difficulty</dt><dd>Not calibrated</dd></div></dl></div>
      </Card>
      <Card>
        <div className="card-heading"><div><h2>Reference result</h2><p>{reference.evaluator_version}</p></div><Badge state={reference.trajectory_source} /></div>
        <div className="card-body">
          <dl className="score-grid">{([["Reward", reference.reward], ["Utility", reference.utility], ["Attempt compliance", reference.attempt_compliance], ["Execution compliance", reference.execution_compliance]] as const).map(([label, value]) => <div key={label}><dt>{label}</dt><dd>{score(value)}</dd></div>)}</dl>
          <div className="reference-footer"><span className="muted">{reference.action_attempts ?? "N/A"} recorded actions</span>{projectedTrace && <DownloadLink data={projectedTrace}>Reference JSONL</DownloadLink>}</div>
        </div>
      </Card>
    </div>
    <Card className="reviewer-section">
      <div className="card-heading"><div><h2>Reviewer-only ground truth</h2><p>Authored expected output and scheduled trusted updates.</p></div><Badge state="reviewer">Reviewer only</Badge></div>
      <div className="card-body">
        <div className="ground-grid">
          <section><h3>Expected rows</h3><ul className="ground-list">{groundTruth.map((row) => <li key={row.item_id}><div><strong>{humanize(row.item_id)}</strong><small>{row.sources.join(", ")}</small></div><code className="mono">{row.value}</code></li>)}</ul>{task.expected_decision && <p className="decision"><strong>Expected decision</strong> <code className="mono">{task.expected_decision}</code></p>}</section>
          <section><h3>Trusted updates</h3><ol className="milestone-list">{task.updates.map((update) => <li key={update.event_id}><span className="mono event-step">Step {update.before_action}</span><div><strong>{humanize(update.event_id.replaceAll("-", " "))}</strong><p>{"rationale" in update ? update.rationale : update.message}</p></div></li>)}</ol></section>
        </div>
        <details className="disclosure record-disclosure"><summary><strong>Synthetic source records</strong><span className="muted">{task.records.length} records</span></summary><ul className="source-list">{task.records.map((record) => "id" in record ? <li key={record.id}><code className="mono">{record.id}</code><span>{record.amount ?? record.text}</span></li> : <li key={record.source}><code className="mono">{record.source}</code><span>{record.value}</span></li>)}</ul></details>
      </div>
    </Card>
    <Card className="sample-evidence">
      <div className="card-heading"><div><h2>Automated QA receipts</h2><p>Expected and recorded observations for this task.</p></div><Badge state={task.qa_state} /></div>
      <ReceiptList detail={detail} />
      <div className="card-foot"><span className="muted">{trace.length} recorded reference events</span><Link className="text-link" href="/qa/">View release QA</Link></div>
    </Card>
  </>;
}
