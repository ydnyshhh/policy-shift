import Link from "next/link";
import { Card, PageTitle } from "../components/ui";

export default function NotFound() {
  return <><PageTitle title="Page unavailable" description="This route is outside the current reviewer draft." /><Card><div className="empty"><Link className="button button-primary" href="/samples/">Browse available samples</Link></div></Card></>;
}
