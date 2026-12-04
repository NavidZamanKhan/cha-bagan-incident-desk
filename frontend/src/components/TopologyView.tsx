import type { TopologyViewProps } from "../state/f456Contracts.ts";
import { buildTopologyGraph } from "../state/sliViewModel.ts";
import { EmptyState, StatusBadge } from "./StatusStates.tsx";

const KIND_LABELS: Record<"route" | "service" | "target" | "infrastructure", string> = {
  route: "Route",
  service: "Service",
  target: "Target Entity",
  infrastructure: "Infrastructure",
};

export function TopologyView({
  scope,
  attribution,
  plans,
  degradedSources,
}: TopologyViewProps) {
  const graph = buildTopologyGraph(scope, attribution, plans, degradedSources);
  const nodeById = new Map(graph.nodes.map((node) => [node.id, node]));

  const groups = [
    { label: "Affected routes", nodes: graph.nodes.filter((node) => node.kind === "route") },
    { label: "Observed services & infrastructure", nodes: graph.nodes.filter((node) => node.kind === "service" || node.kind === "infrastructure") },
    { label: "Suspected or planned targets", nodes: graph.nodes.filter((node) => node.provenance === "inferred") },
  ];
  const relations: Record<string, string> = {
    observed_route_target: "Routes to",
    observed_service_subset: "Includes subset",
    observed_service_pod: "Runs on pod",
    observed_cluster_member: "Runs in cluster",
    inferred_attribution_target: "Suspected cause",
    inferred_plan_target: "Recovery target",
  };

  return (
    <section className="f4-panel" aria-labelledby="f4-topology-heading">
      <header className="f4-panel-header">
        <div className="f4-panel-title-group">
          <h3 id="f4-topology-heading" className="f4-panel-title">
            Topology &amp; Dependency Provenance
          </h3>
          <p className="f4-panel-subtitle">
            Observed entities come strictly from backend scope; inferred targets come strictly from
            backend attribution and recovery plans.
          </p>
        </div>

        <div className="f4-badge-row" aria-label="Provenance legend">
          <StatusBadge label="Observed" tone="success" />
          <StatusBadge label="Inferred" tone="warning" />
          {degradedSources.length > 0 ? (
            <StatusBadge
              label={`${degradedSources.length} Degraded`}
              tone="warning"
            />
          ) : null}
        </div>
      </header>

      <div className="f4-topology-nodes" aria-label="Reported topology and suspected targets">
        {groups.map((group) => (
          <section key={group.label} className="f4-subcard">
            <h4 className="f4-subcard-title">{group.label}</h4>
            {group.nodes.length ? (
              <ul className="topology-node-list">
                {group.nodes.map((node) => (
                  <li key={node.id}>
                    <strong className="f4-node-label mono">{node.label}</strong>
                    <span className="f4-node-source">{KIND_LABELS[node.kind]} · {node.sourceLabel}</span>
                    {node.degraded ? <StatusBadge label="Degraded" tone="warning" /> : null}
                  </li>
                ))}
              </ul>
            ) : <p className="f4-empty-note">None reported.</p>}
          </section>
        ))}
      </div>

      <details className="f4-subcard">
        <summary className="f4-subcard-title">Dependency connections ({graph.edges.length})</summary>

        {graph.edges.length === 0 ? (
          <EmptyState
            title="No dependency edges reported"
            description="No observed scope relationships or inferred attribution/plan target dependencies were reported by the backend. Connections are never fabricated client-side."
          />
        ) : (
          <div className="f4-table-wrap">
            <table className="f4-table">
              <thead>
                <tr>
                  <th scope="col">From</th>
                  <th scope="col">Relation</th>
                  <th scope="col">To</th>
                  <th scope="col">Provenance</th>
                  <th scope="col">Backend Source</th>
                </tr>
              </thead>
              <tbody>
                {graph.edges.map((edge) => {
                  const fromNode = nodeById.get(edge.fromId);
                  const toNode = nodeById.get(edge.toId);
                  const isObserved = edge.provenance === "observed";
                  return (
                    <tr key={edge.id}>
                      <td className="mono f4-cell-strong">
                        {fromNode ? fromNode.label : edge.fromId}
                      </td>
                      <td>{relations[edge.relation] ?? edge.relation}</td>
                      <td className="mono f4-cell-strong">
                        {toNode ? toNode.label : edge.toId}
                      </td>
                      <td className="f4-cell-nowrap">
                        <StatusBadge
                          label={isObserved ? "Observed" : "Inferred"}
                          tone={isObserved ? "success" : "warning"}
                        />
                      </td>
                      <td>{edge.evidenceNote}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </details>
    </section>
  );
}
