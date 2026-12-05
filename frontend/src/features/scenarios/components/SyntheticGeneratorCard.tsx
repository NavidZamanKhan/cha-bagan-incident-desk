import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";
import { ArrowRight, RefreshCw } from "lucide-react";
import {
  ApiError,
  type DataSourceMode,
  type DeskApiClient,
  type SyntheticCatalog,
  type SyntheticIncidentResponse,
} from "@/api/index.ts";
import { Badge } from "@/components/shadcn/badge";
import { Button } from "@/components/shadcn/button";
import { SectionCard } from "@/features/command-desk/components/shared/SectionCard.tsx";
import { StateMessage } from "@/features/command-desk/components/shared/StateMessage.tsx";
import { humanize } from "@/features/command-desk/lib/format.ts";

interface SyntheticGeneratorCardProps {
  client: DeskApiClient;
  mode: DataSourceMode;
  onOpenIncident: (incidentId: string) => void;
}

function makeIdempotencyKey(): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return `syn-ui-${crypto.randomUUID()}`;
  }
  return `syn-ui-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;
}

function numericLimit(
  limits: Record<string, Record<string, unknown>> | undefined,
  key: string,
  field: "min" | "max" | "default",
  fallback: number,
): number {
  const entry = limits?.[key];
  const val = entry?.[field];
  return typeof val === "number" && Number.isFinite(val) ? val : fallback;
}

export function SyntheticGeneratorCard({ client, mode, onOpenIncident }: SyntheticGeneratorCardProps) {
  const [catalog, setCatalog] = useState<SyntheticCatalog | null>(null);
  const [loadingCatalog, setLoadingCatalog] = useState(true);
  const [catalogError, setCatalogError] = useState<string | null>(null);

  const [targetService, setTargetService] = useState("payments-api");
  const [mechanism, setMechanism] = useState("");
  const [requestVolume, setRequestVolume] = useState("1200");
  const [failureRate, setFailureRate] = useState("0.18");
  const [durationS, setDurationS] = useState("300");
  const [seed, setSeed] = useState("");

  const [submitting, setSubmitting] = useState(false);
  const [submitError, setSubmitError] = useState<{ message: string; isAuth: boolean } | null>(null);
  const [generated, setGenerated] = useState<SyntheticIncidentResponse | null>(null);
  const attempt = useRef<{ payload: string; key: string } | null>(null);

  const loadCatalog = useCallback(
    async (signal?: AbortSignal) => {
      setLoadingCatalog(true);
      setCatalogError(null);
      try {
        const cat = await client.getSyntheticCatalog({ signal });
        if (signal?.aborted) return;
        setCatalog(cat);
        const firstSvc = cat.supported_services[0];
        if (firstSvc) {
          setTargetService(firstSvc.id);
          setMechanism(firstSvc.mechanisms[0] ?? cat.mechanisms[0]?.id ?? "");
        }
        setRequestVolume(String(numericLimit(cat.limits, "request_volume", "default", 1200)));
        setFailureRate(String(numericLimit(cat.limits, "failure_rate", "default", 0.18)));
        setDurationS(String(numericLimit(cat.limits, "duration_s", "default", 300)));
      } catch (err: unknown) {
        if (signal?.aborted) return;
        setCatalogError(err instanceof Error ? err.message : "Could not load synthetic catalog.");
      } finally {
        if (!signal?.aborted) {
          setLoadingCatalog(false);
        }
      }
    },
    [client],
  );

  useEffect(() => {
    const ac = new AbortController();
    if (mode === "live") void loadCatalog(ac.signal);
    return () => ac.abort();
  }, [loadCatalog, mode]);

  const serviceEntry = catalog?.supported_services.find((s) => s.id === targetService) ?? catalog?.supported_services[0];
  const allowedMechanisms = serviceEntry?.mechanisms ?? [];

  const handleServiceChange = (nextService: string) => {
    setTargetService(nextService);
    const svc = catalog?.supported_services.find((s) => s.id === nextService);
    if (svc && svc.mechanisms.length > 0 && !svc.mechanisms.includes(mechanism)) {
      setMechanism(svc.mechanisms[0]);
    }
  };

  const handleGenerate = async (e: FormEvent) => {
    e.preventDefault();
    if (submitting || !targetService || !mechanism) return;

    const vol = Number(requestVolume);
    const rate = Number(failureRate);
    const dur = Number(durationS);
    const parsedSeed = seed.trim() === "" ? null : Number(seed);

    if (!Number.isInteger(vol) || !Number.isFinite(rate) || !Number.isInteger(dur)) {
      setSubmitError({ message: "Volume, failure rate, and duration must be valid numbers.", isAuth: false });
      return;
    }
    if (parsedSeed !== null && !Number.isInteger(parsedSeed)) {
      setSubmitError({ message: "Seed must be an integer or left blank.", isAuth: false });
      return;
    }

    setSubmitting(true);
    setSubmitError(null);
    const request = {
      target_service: targetService, mechanism, request_volume: vol,
      failure_rate: rate, duration_s: dur, seed: parsedSeed,
    };
    const payload = JSON.stringify(request);
    if (attempt.current?.payload !== payload) {
      attempt.current = { payload, key: makeIdempotencyKey() };
    }
    try {
      const res = await client.generateSyntheticIncident(request, attempt.current.key);
      attempt.current = null;
      setGenerated(res);
    } catch (err: unknown) {
      if (err instanceof ApiError) {
        const isAuth = err.status === 401 || err.status === 403;
        setSubmitError({
          isAuth,
          message: isAuth
            ? "Sign in as a trusted operator (top bar) to generate synthetic incidents."
            : err.detail || err.message,
        });
      } else {
        setSubmitError({
          isAuth: false,
          message: err instanceof Error ? err.message : "Failed to generate synthetic incident.",
        });
      }
    } finally {
      setSubmitting(false);
    }
  };

  if (mode === "mock") {
    return (
      <SectionCard title="Generate a synthetic incident">
        <p>Switch to Live API and sign in to generate a new run.</p>
      </SectionCard>
    );
  }

  const volMin = numericLimit(catalog?.limits, "request_volume", "min", 10);
  const volMax = numericLimit(catalog?.limits, "request_volume", "max", 50000);
  const rateMin = numericLimit(catalog?.limits, "failure_rate", "min", 0.01);
  const rateMax = numericLimit(catalog?.limits, "failure_rate", "max", 1);
  const durMin = numericLimit(catalog?.limits, "duration_s", "min", 30);
  const durMax = numericLimit(catalog?.limits, "duration_s", "max", 3600);

  return (
    <SectionCard
      title="Generate a synthetic incident"
      description="Create a fresh fault-injected telemetry run (labeled Synthetic Generated) and investigate it immediately."
    >
      {loadingCatalog ? <StateMessage kind="loading" title="Loading synthetic catalog…" /> : null}
      {catalogError ? (
        <StateMessage
          kind="error"
          title="Synthetic catalog unavailable"
          description={catalogError}
          onRetry={() => void loadCatalog()}
        />
      ) : null}

      {catalog ? (
        <form onSubmit={(e) => void handleGenerate(e)} className="flex flex-col gap-3">
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <label className="flex flex-col gap-1 text-[13px] font-medium">
              <span>Target service</span>
              <select
                value={targetService}
                onChange={(e) => handleServiceChange(e.target.value)}
                className="h-9 rounded-lg border border-input bg-background px-2.5 text-[14px]"
              >
                {catalog.supported_services.map((svc) => (
                  <option key={svc.id} value={svc.id}>
                    {svc.id} (via {svc.edge_service})
                  </option>
                ))}
              </select>
            </label>

            <label className="flex flex-col gap-1 text-[13px] font-medium">
              <span>Fault mechanism</span>
              <select
                value={mechanism}
                onChange={(e) => setMechanism(e.target.value)}
                className="h-9 rounded-lg border border-input bg-background px-2.5 text-[14px]"
              >
                {allowedMechanisms.map((mechId) => {
                  const meta = catalog.mechanisms.find((m) => m.id === mechId);
                  return (
                    <option key={mechId} value={mechId}>
                      {typeof meta?.label === "string" ? meta.label : humanize(mechId)}
                    </option>
                  );
                })}
              </select>
            </label>
          </div>

          <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
            <label className="flex flex-col gap-1 text-[13px] font-medium">
              <span>Volume</span>
              <input
                type="number"
                min={volMin}
                max={volMax}
                value={requestVolume}
                onChange={(e) => setRequestVolume(e.target.value)}
                className="h-9 rounded-lg border border-input bg-background px-2.5 text-[14px] tabular-nums"
              />
            </label>

            <label className="flex flex-col gap-1 text-[13px] font-medium">
              <span>Failure rate</span>
              <input
                type="number"
                step="0.01"
                min={rateMin}
                max={rateMax}
                value={failureRate}
                onChange={(e) => setFailureRate(e.target.value)}
                className="h-9 rounded-lg border border-input bg-background px-2.5 text-[14px] tabular-nums"
              />
            </label>

            <label className="flex flex-col gap-1 text-[13px] font-medium">
              <span>Duration (s)</span>
              <input
                type="number"
                min={durMin}
                max={durMax}
                value={durationS}
                onChange={(e) => setDurationS(e.target.value)}
                className="h-9 rounded-lg border border-input bg-background px-2.5 text-[14px] tabular-nums"
              />
            </label>

            <label className="flex flex-col gap-1 text-[13px] font-medium">
              <span>Seed (optional)</span>
              <input
                type="number"
                placeholder="Auto"
                value={seed}
                onChange={(e) => setSeed(e.target.value)}
                className="h-9 rounded-lg border border-input bg-background px-2.5 text-[14px] tabular-nums"
              />
            </label>
          </div>

          <div className="flex flex-wrap items-center gap-2 pt-1">
            <Button type="submit" disabled={submitting || !mechanism}>
              {submitting ? (
                <>
                  <RefreshCw className="mr-1.5 h-3.5 w-3.5 animate-spin" /> Generating…
                </>
              ) : (
                "Generate Incident"
              )}
            </Button>
            <span className="text-[12px] text-muted-foreground">
              Provisional synthetic telemetry; real remediation remains disabled.
            </span>
          </div>
        </form>
      ) : null}

      {submitError ? (
        <div className="mt-3">
          <StateMessage
            kind={submitError.isAuth ? "empty" : "error"}
            title={submitError.isAuth ? "Operator sign-in required" : "Could not generate incident"}
            description={submitError.message}
          />
        </div>
      ) : null}

      {generated ? (
        <div className="mt-4 rounded-xl bg-secondary p-4 ring-1 ring-border">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex flex-wrap items-center gap-2">
              <Badge className="h-6 rounded-md bg-primary px-2 text-[12px] font-semibold text-primary-foreground">
                Synthetic Generated
              </Badge>
              <code className="font-mono text-[13px] font-semibold">{generated.incident_id}</code>
              {generated.replayed ? (
                <Badge variant="outline" className="h-5 px-1.5 text-[11px]">
                  Idempotent Replay
                </Badge>
              ) : null}
            </div>
            <Button size="sm" onClick={() => onOpenIncident(generated.incident_id)}>
              Open Generated Incident <ArrowRight className="ml-1.5 h-3.5 w-3.5" />
            </Button>
          </div>
          <p className="mt-2 text-[13px] text-muted-foreground">
            Run <code className="font-mono">{generated.id}</code> · Provenance:{" "}
            <code className="font-mono">{generated.provenance}</code>
          </p>
        </div>
      ) : null}
    </SectionCard>
  );
}
