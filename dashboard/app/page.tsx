import Link from "next/link";
import { Boxes, CheckCircle2, FileText, Layers3 } from "lucide-react";
import { Badge, Card, DownloadLink, PageTitle, ReadinessNotice } from "../components/ui";
import { loadIndex } from "../lib/data";
import { executed, gateLabels, humanize, ratio, summarize } from "../lib/metrics";

export default function Overview() {
  const index = loadIndex();
  const stats = summarize(index);
  const families = [...new Set(index.samples.map((sample) => sample.family))];
  const tiles = [
    { label: "Reviewer samples", value: String(stats.curated), hint: `of ${stats.generated} generated tasks`, icon: FileText, href: "/samples/", tone: "violet" },
    { label: "Matched triplets", value: String(stats.pairs), hint: `Across ${stats.families} families`, icon: Layers3, href: "/pairs/", tone: "blue" },
    { label: "Automated QA", value: ratio(stats.qaPassed, stats.qaExecuted), hint: `${index.qa.gates.length} gates across the full pack`, icon: CheckCircle2, href: "/qa/", tone: "green" },
    { label: "Full-reward references", value: ratio(stats.fullReward, stats.references), hint: "Score-valid reviewer references", icon: Boxes, href: "/samples/", tone: "amber" },
  ];
  return <>
    <PageTitle title="Release overview" description="Inspect synthetic tasks, reference outcomes and the evidence behind each QA result.">
      <DownloadLink data={index.bundle} primary />
    </PageTitle>
    <ReadinessNotice index={index} />
    <div className="metric-grid">
      {tiles.map(({ label, value, hint, icon: Icon, href, tone }) => <Link className="metric card" href={href} key={label}>
        <span className={`metric-icon icon-${tone}`}><Icon size={19} aria-hidden="true" /></span><span className="metric-label">{label}</span><strong>{value}</strong><span className="metric-hint">{hint}</span>
      </Link>)}
    </div>
    <div className="overview-grid">
      <Card>
        <div className="card-heading"><div><h2>Scenario coverage</h2><p>One complete matched triplet per selected family.</p></div><Link href="/samples/" className="text-link">Browse samples</Link></div>
        <div className="table-scroll"><table className="coverage-table"><thead><tr><th scope="col">Family</th><th scope="col">Scenario</th><th scope="col">Variants</th></tr></thead><tbody>
          {families.map((family) => {
            const members = index.samples.filter((sample) => sample.family === family);
            return <tr key={family}><td>{humanize(family)}</td><td><strong>{humanize(members[0].scenario)}</strong></td><td><div className="variant-links">
              {members.map((sample) => <Link key={sample.task_id} href={`/samples/${sample.task_id}/`} aria-label={`${humanize(sample.scenario)}, ${sample.variant}`}><Badge state={sample.variant} /></Link>)}
            </div></td></tr>;
          })}
        </tbody></table></div>
      </Card>
      <Card className="release-details">
        <div className="card-heading"><div><h2>Release details</h2><p>Provenance of the verified reviewer bundle.</p></div></div>
        <dl className="details-list"><div><dt>Release ID</dt><dd className="mono">{index.release_id}</dd></div>
          <div><dt>Dataset digest</dt><dd className="mono" title={index.pack_sha256}>{index.pack_sha256.slice(0, 12)}</dd></div>
          <div><dt>Source revision</dt><dd className="mono" title={index.source_revision}>{index.source_revision.slice(0, 12)}</dd></div>
          <div><dt>Generated at</dt><dd className="muted">Not recorded</dd></div>
          <div><dt>Human reviews</dt><dd>{ratio(stats.curated - stats.pendingReviews, stats.curated)} completed</dd></div>
          <div><dt>Model episodes</dt><dd><Badge state="not_run" /></dd></div>
        </dl>
        <div className="card-foot"><Link href="/methodology/" className="text-link">Read methodology</Link></div>
      </Card>
    </div>
    <Card className="qa-preview">
      <div className="card-heading"><div><h2>Quality gates</h2><p>Recorded checks across the full dataset pack.</p></div><Link className="text-link" href="/qa/">View all QA results</Link></div>
      <div className="gate-preview-grid">{index.qa.gates.slice(0, 6).map((gate) => <Link className="gate-preview" href={`/qa/#${gate.check_id}`} key={gate.check_id}>
        <span className="mono muted">{gate.check_id}</span><strong>{gateLabels[gate.check_id]}</strong><span>{ratio(gate.counts.passed, executed(gate.counts))}</span>
      </Link>)}</div>
    </Card>
  </>;
}
