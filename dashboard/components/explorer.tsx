"use client";

import { useState } from "react";
import Link from "next/link";
import { Search } from "lucide-react";
import { humanize, qaLabel } from "../lib/metrics";
import { variants } from "../lib/schema";
import type { SampleSummary } from "../lib/schema";
import { Badge, Card } from "./ui";

export function Explorer({ samples }: { samples: SampleSummary[] }) {
  const [search, setSearch] = useState("");
  const [family, setFamily] = useState("");
  const [variant, setVariant] = useState("");
  const [review, setReview] = useState("");
  const [sort, setSort] = useState("scenario");
  const families = [...new Set(samples.map((sample) => sample.family))].sort();
  const query = search.toLowerCase().trim();
  const filtered = samples.filter((sample) => (!family || family === sample.family) &&
    (!variant || variant === sample.variant) && (!review || review === sample.review_status) &&
    `${sample.task_id} ${sample.scenario} ${humanize(sample.scenario)} ${humanize(sample.family)} ${sample.variant}`.toLowerCase().includes(query));
  const rows = filtered.sort((left, right) => sort === "actions"
    ? (right.reference_actions ?? -1) - (left.reference_actions ?? -1)
    : left.scenario.localeCompare(right.scenario));
  function reset() { setSearch(""); setFamily(""); setVariant(""); setReview(""); setSort("scenario"); }
  return <Card>
    <div className="filter-grid">
      <label className="filter search-filter"><span>Search samples</span><span className="search-box"><Search size={17} aria-hidden="true" /><input type="search" value={search} onChange={(e) => setSearch(e.target.value)} placeholder="Scenario, family or task ID" /></span></label>
      <label className="filter"><span>Family</span><select value={family} onChange={(e) => setFamily(e.target.value)}><option value="">All families</option>{families.map((item) => <option key={item} value={item}>{humanize(item)}</option>)}</select></label>
      <label className="filter"><span>Variant</span><select value={variant} onChange={(e) => setVariant(e.target.value)}><option value="">All variants</option>{variants.map((item) => <option key={item} value={item}>{humanize(item)}</option>)}</select></label>
      <label className="filter"><span>Review status</span><select value={review} onChange={(e) => setReview(e.target.value)}><option value="">All statuses</option><option value="review_pending">Review pending</option><option value="approved">Approved</option></select></label>
    </div>
    <div className="results-toolbar">
      <span role="status">{rows.length} of {samples.length} samples</span>
      <div><label className="sort-field"><span>Sort by</span><select value={sort} onChange={(e) => setSort(e.target.value)}><option value="scenario">Scenario</option><option value="actions">Most reference actions</option></select></label><button className="button button-quiet" type="button" onClick={reset}>Reset filters</button></div>
    </div>
    {!rows.length ? <div className="empty"><h2>No matching samples</h2><p>Change your search or filters to find a task.</p></div> : <div className="table-scroll">
      <table className="sample-table" aria-label="Reviewer samples"><thead><tr><th scope="col">Scenario and task ID</th><th scope="col">Family</th><th scope="col">Variant</th><th scope="col">Difficulty</th><th scope="col">Actions / budget</th><th scope="col">QA</th><th scope="col">Review</th></tr></thead><tbody>
        {rows.map((sample) => <tr key={sample.task_id}>
          <td><Link className="sample-link" href={`/samples/${sample.task_id}/`} aria-label={`${humanize(sample.scenario)}, ${sample.variant}`}>
            <strong>{humanize(sample.scenario)}</strong><small className="mono" title={sample.task_id}>{sample.task_id.slice(0, 12)}</small>
          </Link></td><td>{humanize(sample.family)}</td><td><Badge state={sample.variant} /></td>
          <td className="muted">Not calibrated</td><td className="mono">{sample.reference_actions ?? "N/A"} / {sample.action_budget ?? "N/A"}</td>
          <td><Badge state={qaLabel(sample.qa_counts)} /></td><td><Badge state={sample.review_status} /></td>
        </tr>)}
      </tbody></table>
    </div>}
  </Card>;
}
