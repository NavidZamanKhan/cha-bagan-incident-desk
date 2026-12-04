import type { TopologyViewProps } from "../state/f456Contracts.ts";
import { buildTopologyGraph } from "../state/sliViewModel.ts";
import { DegradedBadge, EmptyState, StatusBadge } from "./StatusStates.tsx";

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

      {degradedSources.length > 0 ? (
        <DegradedBadge
          status="Degraded Telemetry Sources"
          reason={degradedSources.join(", ")}
        />
      ) : null}

      <section className="f4-subcard" aria-labelledby="f4-routes-heading">
        <div className="f4-subcard-header">
          <h4 id="f4-routes-heading" className="f4-subcard-title">
            Affected Routes
          </h4>
          <span className="f4-count-label tabular-nums">
            {graph.affectedRoutes.length} route
            {graph.affectedRoutes.length === 1 ? "" : "s"}
          </span>
        </div>

        {graph.affectedRoutes.length === 0 ? (
          <p className="f4-empty-note">
            No affected routes reported in backend scope.
          </p>
        ) : (
          <ul className="f4-route-list">
            {graph.affectedRoutes.map((route) => (
              <li key={route} className="f4-route-chip mono">
                {route}
              </li>
            ))}
          </ul>
        )}
      </section>

      <section className="f4-subcard" aria-labelledby="f4-nodes-heading">
        <div className="f4-subcard-header">
          <h4 id="f4-nodes-heading" className="f4-subcard-title">
            Reported Entities
          </h4>
          <span className="f4-count-label tabular-nums">
            {graph.nodes.length} node{graph.nodes.length === 1 ? "" : "s"}
          </span>
        </div>

        {graph.nodes.length === 0 ? (
          <EmptyState
            title="No topology entities reported"
            description="Backend scope, attribution, and recovery plans did not report any route, service, infrastructure, or target entities."
          />
        ) : (
          <div className="f4-topology-nodes">
            {graph.nodes.map((node) => {
              const isObserved = node.provenance === "observed";
              return (
                <article
                  key={node.id}
                  className={[
                    "f4-node-card",
                    isObserved ? "f4-node-card--observed" : "f4-node-card--inferred",
                    node.degraded ? "f4-node-card--degraded" : "",
                  ]
                    .filter(Boolean)
                    .join(" ")}
                >
                  <div className="f4-node-card-head">
                    <span className="f4-node-kind">{KIND_LABELS[node.kind]}</span>
                    <div className="f4-badge-row">
                      <StatusBadge
                        label={isObserved ? "Observed" : "Inferred"}
                        tone={isObserved ? "success" : "warning"}
                      />
                      {node.degraded ? (
                        <StatusBadge label="Degraded" tone="warning" />
                      ) : null}
                    </div>
                  </div>
                  <div className="f4-node-label mono">{node.label}</div>
                  <div className="f4-node-source">
                    Source: <span className="mono">{node.sourceLabel}</span>
                  </div>
                </article>
              );
            })}
          </div>
        )}
      </section>

      <section className="f4-subcard" aria-labelledby="f4-edges-heading">
        <div className="f4-subcard-header">
          <h4 id="f4-edges-heading" className="f4-subcard-title">
            Dependency Edges
          </h4>
          <span className="f4-count-label tabular-nums">
            {graph.edges.length} edge{graph.edges.length === 1 ? "" : "s"}
          </span>
        </div>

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
                      <td className="mono f4-cell-nowrap">{edge.relation}</td>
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
      </section>
    </section>
  );
}
