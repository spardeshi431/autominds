import { useQuery } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { getFloor } from "../api";
import { floorHealth, useNow } from "../floor";
import { Badge } from "./Badge";

/** Our Factory Floor tile's health in one badge, linking to the run's Reporting page. */
export function FloorBadge({ runId, link = true }: { runId: string; link?: boolean }) {
  const q = useQuery({ queryKey: ["floor", runId], queryFn: () => getFloor(runId), refetchInterval: 5000 });
  const now = useNow(1000);
  if (!q.data) return null;
  const h = floorHealth(q.data, now);
  const badge = <Badge tone={h.tone}>{h.label}</Badge>;
  return link ? <Link to={`/runs/${encodeURIComponent(runId)}/reporting`} className="floor-badge" title="Factory Floor reporting">{badge}</Link> : badge;
}
