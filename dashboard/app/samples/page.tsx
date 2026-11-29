import { Explorer } from "../../components/explorer";
import { DatasetViews } from "../../components/procedural";
import { PageTitle } from "../../components/ui";
import { loadIndex } from "../../lib/data";

export const metadata = { title: "Samples" };

export default function Samples() {
  return <><DatasetViews current="1.0" legacy="/samples/" /><PageTitle title="Sample explorer" description="Find a legacy matched variant and inspect its recorded reference and QA evidence." /><Explorer samples={loadIndex().samples} /></>;
}
