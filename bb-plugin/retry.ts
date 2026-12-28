import type { BbPluginApi } from "@get-bb/plugin-sdk";

type Agent = { id: string };

export const LIMIT_RETRY_OPTIONS = ["5 hours", "24 hours", "No limit", "Off"] as const;
export type LimitRetryOption = (typeof LIMIT_RETRY_OPTIONS)[number];
export type MaxWaitSetting = number | null | "off";

// Matches the deterministic line emitted by src/limits.py describe().
const LIMIT_RESET = /^[^:\n]+? usage limit reached \(resets (\d{4}-\d{2}-\d{2} \d{2}:\d{2}(?::\d{2})?[+-]\d{2}:\d{2})\)(?::|$)/;
const MAX_ATTEMPTS = 5;
const MIN_SPREAD_MS = 15_000;
const JITTER_MS = 30_000;

export function parseMaxWait(value: string): MaxWaitSetting {
  switch (value) {
    case "5 hours": return 5 * 3_600_000;
    case "24 hours": return 24 * 3_600_000;
    case "No limit": return null;
    case "Off": return "off";
    default: return null;
  }
}

export function parseLimitResetMs(text: string): number | null {
  const match = LIMIT_RESET.exec(text.trim());
  if (!match) return null;
  const ms = Date.parse(match[1].replace(" ", "T"));
  return Number.isFinite(ms) ? ms : null;
}

export function computeRetrySendAt(resetsAtMs: number, maxWait: MaxWaitSetting, now = Date.now(), random = Math.random()): number | null {
  if (maxWait === "off") return null;
  if (maxWait !== null && resetsAtMs - now > maxWait) return null;
  return Math.max(resetsAtMs, now) + MIN_SPREAD_MS + Math.floor(random * JITTER_MS);
}

function isExpectedRetryRace(error: unknown): boolean {
  const text = error instanceof Error ? error.message : String(error);
  const code = typeof error === "object" && error !== null && "code" in error ? String((error as { code?: unknown }).code) : "";
  return code === "no_failed_turn" || code === "retry_already_queued"
    || text.includes("no_failed_turn") || text.includes("retry_already_queued");
}

async function findCorrelatedLimitResetMs(
  bb: BbPluginApi,
  threadId: string,
  requestId: string,
  turnId: string | null,
): Promise<number | null> {
  const rows = await bb.sdk.threads.events.list({
    threadId,
    order: "desc",
    limit: 100,
    types: ["provider/error", "client/turn/requested"],
  });
  const requestRow = rows.find((row) => row.type === "client/turn/requested" && row.data.requestId === requestId);
  if (!requestRow) return null;
  const errorRow = rows.find((row) => {
    if (row.type !== "provider/error" || row.seq <= requestRow.seq) return false;
    if (turnId !== null && row.scope.kind === "turn" && row.scope.turnId !== turnId) return false;
    return true;
  });
  if (!errorRow || errorRow.type !== "provider/error") return null;
  // Reject if a newer non-steer turn request superseded this request before the error.
  const superseded = rows.some(
    (row) => row.type === "client/turn/requested"
      && row.seq > requestRow.seq
      && row.seq < errorRow.seq
      && row.data.target.kind !== "steer",
  );
  if (superseded) return null;
  return parseLimitResetMs(errorRow.data.detail ?? errorRow.data.message);
}

/** Schedules durable bb retries when a bitless thread fails on a subscription usage limit. */
export function registerLimitRetry(bb: BbPluginApi, agents: () => Agent[], maxWait: () => MaxWaitSetting) {
  bb.events.on("turn.failed", async (event) => {
    const cap = maxWait();
    if (cap === "off" || event.attemptNumber >= MAX_ATTEMPTS) return;
    // Defer to bb's builtin provider-retry if the bridge ever emits structured errorInfo, and skip plugin-owned turns
    // so Automations/Workflows (which read provider-retry's decision.get) cannot double-run.
    if (event.errorInfo !== null || event.originPluginId !== null) return;
    const thread = await bb.sdk.threads.get({ threadId: event.threadId }).catch(() => null);
    if (!thread || thread.archivedAt !== null || thread.deletedAt !== null) return;
    if (!agents().some(({ id }) => thread.providerId === `acp-${id}`)) return;
    if (thread.originPluginId !== null) return;
    if (!thread.failedTurn || thread.failedTurn.turnRequestId !== event.requestId || thread.failedTurn.retryQueued) return;
    const resetsAtMs = await findCorrelatedLimitResetMs(bb, event.threadId, event.requestId, event.turnId);
    if (resetsAtMs === null) return;
    const sendAt = computeRetrySendAt(resetsAtMs, cap);
    if (sendAt === null) return;
    try {
      await bb.sdk.threads.retry({
        threadId: event.threadId,
        turnRequestId: event.requestId,
        sendAt,
        reason: "Rate limited",
      });
    } catch (error) {
      if (!isExpectedRetryRace(error)) {
        bb.log.warn(`limit retry for ${event.threadId}: ${error instanceof Error ? error.message : String(error)}`);
      }
    }
  });
}
