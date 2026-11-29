import Link from "next/link";
import { notFound } from "next/navigation";
import { ProceduralPair } from "../../../components/procedural";
import { Badge, Card, JsonPreview, PageTitle } from "../../../components/ui";
import { compareTriplet } from "../../../lib/comparison";
import { loadIndex, loadSample } from "../../../lib/data";
import { humanize } from "../../../lib/metrics";
import { loadProcedural } from "../../../lib/procedural-data";
import { variants } from "../../../lib/schema";

export const dynamicParams = false;
export const metadata = { title: "Matched comparison" };

export function generateStaticParams() {
  return [...loadIndex().pairs.map(({ pair_id }) => ({ id: pair_id })),
    ...(loadProcedural()?.release.pairs.map(({ pair_id }) => ({ id: pair_id })) ?? [])];
}

export default async function PairPage({ params }: { params: Promise<{ id: string }> }) {
  const { id } = await params;
  const procedural = loadProcedural()?.release.pairs.find(({ pair_id }) => pair_id === id);
  if (procedural) return <ProceduralPair pair={procedural} />;
  const index = loadIndex();
  const pair = index.pairs.find((entry) => entry.pair_id === id);
  if (!pair) notFound();
  const details = variants.map((variant) => {
    const sample = index.samples.find(({ task_id }) => task_id === pair.task_ids[variant]);
    if (!sample) throw new Error(`Missing ${variant} sample in matched triplet ${id}.`);
    return loadSample(sample);
  });
  return <>
    <p className="breadcrumb"><Link className="text-link" href="/pairs/">Matched triplets</Link>
      <span aria-hidden="true">/</span><span>{humanize(pair.scenario)}</span></p>
    <PageTitle title="Matched comparison" description={`${humanize(pair.scenario)} · ${humanize(pair.family)} · Seed ${details[0].task.selection.seed}`} />
    <Card className="shared-fixture">
      <div className="card-heading">
        <div><h2>Shared initial records</h2><p>Canonical SHA-256 of the source records in all three reviewer projections.</p></div>
        <Badge state="reviewer">Reviewer only</Badge>
      </div>
      <div className="card-body"><code className="mono hash">{pair.records_sha256}</code></div>
      <details className="disclosure">
        <summary>Inspect shared records</summary>
        <div className="disclosure-content"><JsonPreview value={details[0].task.records} /></div>
      </details>
    </Card>
    <Card className="comparison-card">
      <div className="card-heading"><div><h2>Variant evidence</h2>
        <p>Changed values are marked relative to the control. Missing fields are marked in each variant.</p></div></div>
      <div className="table-scroll" role="region" aria-label="Scrollable variant comparison" tabIndex={0}>
        <table className="comparison-table" aria-label="Variant evidence comparison">
          <thead><tr><th scope="col">Field</th>{variants.map((variant) => <th scope="col" key={variant}>
            <Badge state={variant} />
          </th>)}</tr></thead>
          <tbody>
            <tr><th scope="row">Recorded evidence</th>
              {details.map(({ task, receipts }) => <td key={task.task_id}><div className="comparison-links">
                <Link className="text-link" href={`/samples/${task.task_id}/`}>Sample detail</Link>
                <Link className="text-link" href={`/trajectories/${task.task_id}/`}>Reference trajectory</Link>
                <Link className="text-link" href={`/samples/${task.task_id}/#receipt-Q06`}>Q06 policy semantics</Link>
                <Link className="text-link" href={`/samples/${task.task_id}/#receipt-Q10`}>Q10 matched variants</Link>
                <Badge state={receipts.find(({ check_id }) => check_id === "Q10")?.status ?? "not_run"} />
              </div></td>)}
            </tr>
          </tbody>
          {compareTriplet(details).map(({ title, rows }) => <tbody key={title}>
            <tr className="comparison-section"><th scope="rowgroup" colSpan={4}>{title}</th></tr>
            {rows.map(({ name, values, changed }) => <tr key={name}>
              <th scope="row">{name}</th>
              {values.map((value, i) => <td key={variants[i]} className={changed[i] ? "changed-field" : undefined}>
                {changed[i] && <span className="field-change">Changed</span>}
                <span>{value === undefined ? "Absent" : value === null ? "N/A"
                  : Array.isArray(value) ? value.join(", ") || "None" : String(value)}</span>
              </td>)}
            </tr>)}
          </tbody>)}
        </table>
      </div>
    </Card>
  </>;
}
