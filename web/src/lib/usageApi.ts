import { authenticatedFetch } from "./identity";

// ── Wire types (snake_case from server) ─────────────────────────

interface DailyCostWire {
  day: string;
  cost_usd: number;
}

interface SessionUsageWire {
  id: string;
  created_at: number;
  updated_at: number;
  title: string | null;
  cost_usd: number;
  api_equivalent_usd?: number;
  billing_mode?: string | null;
  models: Record<string, number>;
  api_equivalent_models?: Record<string, number>;
  harness: string | null;
  other_harnesses: string[] | null;
  llm_model: string | null;
  agent_name: string | null;
}

interface UsageReportWire {
  cost_today: number;
  cost_last_7d: number;
  cost_last_30d: number;
  total_cost_usd: number;
  api_equivalent_today?: number;
  api_equivalent_last_7d?: number;
  api_equivalent_last_30d?: number;
  total_api_equivalent_usd?: number;
  daily_costs: DailyCostWire[];
  sessions: SessionUsageWire[];
}

// ── App types (camelCase) ───────────────────────────────────────

export interface DailyCost {
  day: string;
  costUsd: number;
}

export interface SessionUsage {
  id: string;
  createdAt: number;
  updatedAt: number;
  title: string | null;
  costUsd: number;
  apiEquivalentUsd: number;
  billingMode: string | null;
  models: Record<string, number>;
  apiEquivalentModels: Record<string, number>;
  harness: string | null;
  otherHarnesses: string[] | null;
  llmModel: string | null;
  agentName: string | null;
}

export interface UsageReport {
  costToday: number;
  costLast7d: number;
  costLast30d: number;
  totalCostUsd: number;
  apiEquivalentToday: number;
  apiEquivalentLast7d: number;
  apiEquivalentLast30d: number;
  totalApiEquivalentUsd: number;
  dailyCosts: DailyCost[];
  sessions: SessionUsage[];
}

// ── Fetch ───────────────────────────────────────────────────────

export async function fetchUsageReport(): Promise<UsageReport> {
  const res = await authenticatedFetch("/v1/usage");
  if (!res.ok) throw new Error(`Usage fetch failed: ${res.status}`);
  const wire: UsageReportWire = await res.json();
  return {
    costToday: wire.cost_today,
    costLast7d: wire.cost_last_7d,
    costLast30d: wire.cost_last_30d,
    totalCostUsd: wire.total_cost_usd,
    apiEquivalentToday: wire.api_equivalent_today ?? 0,
    apiEquivalentLast7d: wire.api_equivalent_last_7d ?? 0,
    apiEquivalentLast30d: wire.api_equivalent_last_30d ?? 0,
    totalApiEquivalentUsd: wire.total_api_equivalent_usd ?? 0,
    dailyCosts: (wire.daily_costs ?? []).map((d) => ({ day: d.day, costUsd: d.cost_usd })),
    sessions: (wire.sessions ?? []).map((s) => ({
      id: s.id,
      createdAt: s.created_at,
      updatedAt: s.updated_at,
      title: s.title,
      costUsd: s.cost_usd,
      apiEquivalentUsd: s.api_equivalent_usd ?? 0,
      billingMode: s.billing_mode ?? null,
      models: s.models ?? {},
      apiEquivalentModels: s.api_equivalent_models ?? {},
      harness: s.harness ?? null,
      otherHarnesses: s.other_harnesses ?? null,
      llmModel: s.llm_model ?? null,
      agentName: s.agent_name ?? null,
    })),
  };
}
