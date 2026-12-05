/**
 * Frontend API client entrypoint.
 * Mode selection is strictly explicit ("mock" | "live") — live mode NEVER falls back to mock.
 */

export * from "./types.ts";
export * from "./validators.ts";
export * from "./client.ts";
export * from "./mocks.ts";

import { HttpDeskApiClient, type DeskApiClient, type HttpClientOptions } from "./client.ts";
import { MockDeskApiClient } from "./mocks.ts";
import type { DataSourceMode } from "./types.ts";

export function resolveDefaultApiMode(envValue?: string): DataSourceMode {
  const raw = (envValue ?? "").trim().toLowerCase();
  if (raw === "live") {
    return "live";
  }
  return "mock";
}

export function createDeskApiClient(
  mode: DataSourceMode,
  httpOptions: HttpClientOptions = {},
  mockOptions: { includeGenerated?: boolean } = {},
): DeskApiClient {
  if (mode === "live") {
    return new HttpDeskApiClient(httpOptions);
  }
  return new MockDeskApiClient(mockOptions);
}
