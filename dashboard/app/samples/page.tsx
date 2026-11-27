import { Explorer } from "../../components/explorer";
import { PageTitle } from "../../components/ui";
import { loadIndex } from "../../lib/data";

export const metadata = { title: "Samples" };

export default function Samples() {
  return <><PageTitle title="Sample explorer" description="Find a matched variant and inspect its recorded reference and QA evidence." /><Explorer samples={loadIndex().samples} /></>;
}
