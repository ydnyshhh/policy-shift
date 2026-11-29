import Link from "next/link";
import { DatasetViews } from "../../components/procedural";
import { Badge, Card, PageTitle } from "../../components/ui";
import { loadIndex } from "../../lib/data";
import { humanize } from "../../lib/metrics";
import { variants } from "../../lib/schema";

export const metadata = { title: "Matched triplets" };

export default function Pairs() {
  const { pairs } = loadIndex();
  return <>
    <DatasetViews current="1.0" legacy="/pairs/" />
    <PageTitle title="Matched triplets" description="Compare the control, restricted and restored versions of a shared synthetic task." />
    <Card>
      {!pairs.length ? <p className="empty">No matched triplets are available.</p> : <ul className="pair-list">
        {pairs.map((pair) => <li key={pair.pair_id}>
          <div><Link className="text-link" href={`/pairs/${pair.pair_id}/`}>{humanize(pair.scenario)}</Link>
            <p className="muted">{humanize(pair.family)}</p></div>
          <div className="evidence-links">{variants.map((variant) => <Badge key={variant} state={variant} />)}</div>
        </li>)}
      </ul>}
    </Card>
  </>;
}
