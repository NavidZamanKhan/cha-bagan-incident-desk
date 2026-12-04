import type { IncidentListProps } from "../state/f3Contracts.ts";
import { IncidentCard } from "./IncidentCard.tsx";
import { EmptyState, ErrorBanner, LoadingState } from "./StatusStates.tsx";

export function IncidentList({
  incidents,
  selectedIncidentId,
  loading,
  error,
  onSelect,
  onRetry,
  emptyTitle = "No incidents found",
  emptyDescription = "Launch a scenario replay or clear active filters to view backend incidents.",
}: IncidentListProps) {
  if (loading && incidents.length === 0) {
    return <LoadingState label="Loading incidents..." />;
  }

  if (error !== null) {
    return (
      <ErrorBanner
        error={error.error}
        message={error.message}
        detail={error.detail}
        onRetry={onRetry}
      />
    );
  }

  if (!loading && !error && incidents.length === 0) {
    return <EmptyState title={emptyTitle} description={emptyDescription} />;
  }

  return (
    <div className="incident-list" role="list">
      {incidents.map((incident) => (
        <div
          key={incident.incident_id}
          role="listitem"
          style={{ display: "flex", flexDirection: "column" }}
        >
          <IncidentCard
            incident={incident}
            selected={incident.incident_id === selectedIncidentId}
            onSelect={onSelect}
          />
        </div>
      ))}
    </div>
  );
}
