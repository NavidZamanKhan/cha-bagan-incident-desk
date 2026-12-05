import { useEffect, useState } from "react";
import type { DeskApiClient, IncidentAnalytics } from "@/api/index.ts";
import { Badge } from "@/components/shadcn/badge";
import { SectionCard } from "../shared/SectionCard.tsx";
import { StateMessage } from "../shared/StateMessage.tsx";
import { formatPercent, humanize } from "../../lib/format.ts";

interface AnalyticsTopologySectionProps {
  client: DeskApiClient;
  incidentId: string;
  version: number;
  onOpenEvidence: (ref: string) => void;
}

export function AnalyticsTopologySection({
  client,
  incidentId,
  version,
  onOpenEvidence,
}: AnalyticsTopologySectionProps) {
  const [analytics, setAnalytics] = useState<IncidentAnalytics | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    const ac = new AbortController();
    setLoading(true);
    setError(null);
    client
      .getIncidentAnalytics(incidentId, { signal: ac.signal })
      .then((res) => {
        if (!ac.signal.aborted) {
          setAnalytics(res);
          setLoading(false);
        }
      })
      .catch((err: unknown) => {
        if (!ac.signal.aborted) {
          setError(err instanceof Error ? err.message : "Analytics unavailable.");
          setLoading(false);
        }
      });
    return () => ac.abort();
  }, [client, incidentId, version]);

  return (
    <SectionCard
      title="Analytics & service topology"
      description="SLI time-series buckets and observed causal dependency graph from backend telemetry."
    >
      {loading && !analytics ? <StateMessage kind="loading" title="Loading analytics and topology…" /> : null}
      {error ? <StateMessage kind="error" title="Analytics unavailable" description={error} /> : null}

      {analytics ? (
        <div className="flex flex-col gap-4">
          {analytics.topology.nodes.length > 0 || analytics.topology.edges.length > 0 ? (
            <div>
              <h3 className="mb-2 text-[14px] font-semibold">Service dependency topology</h3>
              <div className="mb-2 flex flex-wrap gap-1.5">
                {analytics.topology.nodes.map((n) => (
                  <Badge key={n.id} variant="secondary" className="h-6 px-2.5 text-[12px]">
                    {n.label} <span className="ml-1 opacity-70">({n.role})</span>
                  </Badge>
                ))}
              </div>
              {analytics.topology.edges.length > 0 ? (
                <ul className="flex flex-col gap-2">
                  {analytics.topology.edges.map((edge, idx) => (
                    <li key={`${edge.source}-${edge.target}-${idx}`} className="rounded-lg border border-border p-2.5 text-[13px]">
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <span className="font-mono text-[12px] font-semibold">
                          {edge.source} → {edge.target}
                        </span>
                        <Badge variant="outline" className="h-5 px-2 text-[11px]">
                          {humanize(edge.observation_type)}
                        </Badge>
                      </div>
                      {edge.rationale ? <p className="mt-1 text-muted-foreground">{edge.rationale}</p> : null}
                      <div className="mt-1 flex flex-wrap items-center gap-2 text-[12px] text-muted-foreground">
                        {typeof edge.error_count === "number" ? <span>Errors: {edge.error_count}</span> : null}
                        {edge.change_ref ? <code className="font-mono">Change: {edge.change_ref}</code> : null}
                        {edge.evidence_refs.map((ref) => (
                          <button
                            key={ref}
                            type="button"
                            onClick={() => onOpenEvidence(ref)}
                            className="rounded bg-secondary px-1.5 py-0.5 font-mono text-[11px] hover:bg-secondary/80"
                          >
                            {ref}
                          </button>
                        ))}
                      </div>
                    </li>
                  ))}
                </ul>
              ) : null}
            </div>
          ) : (
            <p className="text-[13px] text-muted-foreground">No topology edges observed for this run.</p>
          )}

          {analytics.time_series.length > 0 ? (
            <div>
              <h3 className="mb-2 text-[14px] font-semibold">SLI time series ({analytics.time_series.length} buckets)</h3>
              <div className="overflow-x-auto rounded-lg border border-border">
                <table className="w-full text-left text-[12px]">
                  <thead className="bg-secondary/70 text-muted-foreground">
                    <tr>
                      <th className="px-2.5 py-1.5 font-medium">Timestamp</th>
                      <th className="px-2.5 py-1.5 font-medium">Total</th>
                      <th className="px-2.5 py-1.5 font-medium">Errors</th>
                      <th className="px-2.5 py-1.5 font-medium">Error rate</th>
                      <th className="px-2.5 py-1.5 font-medium">p95 latency</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-border tabular-nums">
                    {analytics.time_series.slice(0, 12).map((pt) => (
                      <tr key={pt.timestamp}>
                        <td className="px-2.5 py-1.5 font-mono">{pt.timestamp}</td>
                        <td className="px-2.5 py-1.5">{pt.total}</td>
                        <td className="px-2.5 py-1.5">{pt.errors}</td>
                        <td className="px-2.5 py-1.5">{formatPercent(pt.error_rate, 2)}</td>
                        <td className="px-2.5 py-1.5">
                          {pt.p95_latency_ms !== null && pt.p95_latency_ms !== undefined
                            ? `${Math.round(pt.p95_latency_ms)} ms`
                            : "n/a"}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          ) : (
            <p className="text-[13px] text-muted-foreground">No time-series buckets recorded.</p>
          )}

          {analytics.gaps.length > 0 ? (
            <p className="text-[12px] text-muted-foreground">
              Telemetry gaps: <code className="font-mono">{analytics.gaps.join(", ")}</code>
            </p>
          ) : null}
        </div>
      ) : null}
    </SectionCard>
  );
}
