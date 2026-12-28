import assert from "node:assert/strict";
import test from "node:test";
import { computeRetrySendAt, parseLimitResetMs, parseMaxWait, registerLimitRetry, type MaxWaitSetting } from "./retry.ts";

test("parseLimitResetMs parses deterministic bitless errors and rejects unknown prose", () => {
  assert.equal(
    parseLimitResetMs("Claude usage limit reached (resets 2026-12-26 17:00+01:00): You've hit your weekly limit"),
    Date.parse("2026-12-26T17:00+01:00"),
  );
  assert.equal(
    parseLimitResetMs("Codex usage limit reached (resets 2026-12-26 17:00:30+01:00): hit"),
    Date.parse("2026-12-26T17:00:30+01:00"),
  );
  assert.equal(parseLimitResetMs("Antigravity usage limit reached (resets 2026-12-26 17:00+00:00)"), Date.parse("2026-12-26T17:00+00:00"));
  assert.equal(parseLimitResetMs("Claude usage limit reached: credits ran out"), null);
  assert.equal(parseLimitResetMs("bitless ended: resets Dec 26 at 5pm"), null);
});

test("computeRetrySendAt compares raw reset before adding jitter and respects caps", () => {
  const now = Date.parse("2026-12-24T20:00:00+01:00");
  const fiveH = parseMaxWait("5 hours");
  assert.equal(computeRetrySendAt(now + 5 * 3_600_000, fiveH, now, 0), now + 5 * 3_600_000 + 15_000);
  assert.equal(computeRetrySendAt(now + 5 * 3_600_000 + 1, fiveH, now, 0), null);
  assert.equal(computeRetrySendAt(now + 48 * 3_600_000, parseMaxWait("No limit"), now, 0.5), now + 48 * 3_600_000 + 30_000);
  assert.equal(computeRetrySendAt(now + 60_000, parseMaxWait("Off"), now, 0), null);
});

function makeHost(overrides: {
  thread?: Record<string, unknown>;
  events?: Record<string, unknown>[];
  maxWait?: MaxWaitSetting;
  retryImpl?: (args: Record<string, unknown>) => Promise<unknown>;
}) {
  const retries: Record<string, unknown>[] = [];
  const warnings: string[] = [];
  let handler: ((event: Record<string, unknown>) => Promise<void>) | undefined;
  const bb = {
    events: {
      on(name: string, fn: (event: Record<string, unknown>) => Promise<void>) {
        if (name === "turn.failed") handler = fn;
      },
    },
    sdk: {
      threads: {
        async get() {
          return {
            id: "thr_1",
            providerId: "acp-claude-acp",
            archivedAt: null,
            deletedAt: null,
            originPluginId: null,
            failedTurn: { turnRequestId: "creq_1", inputAccepted: true, retryQueued: false },
            ...overrides.thread,
          };
        },
        events: {
          async list() {
            return overrides.events ?? [
              {
                seq: 12,
                type: "provider/error",
                scope: { kind: "turn", turnId: "t1" },
                data: {
                  message: "Provider error",
                  detail: "Claude usage limit reached (resets 2026-12-26 17:00+01:00): weekly limit",
                },
              },
              {
                seq: 11,
                type: "client/turn/requested",
                scope: { kind: "thread" },
                data: { requestId: "creq_steer", target: { kind: "steer" } },
              },
              {
                seq: 10,
                type: "client/turn/requested",
                scope: { kind: "thread" },
                data: { requestId: "creq_1", target: { kind: "new-turn" } },
              },
            ];
          },
        },
        async retry(args: Record<string, unknown>) {
          if (overrides.retryImpl) return overrides.retryImpl(args);
          retries.push(args);
          return {};
        },
      },
    },
    log: {
      warn(msg: string) {
        warnings.push(msg);
      },
    },
  };
  registerLimitRetry(bb as never, () => [{ id: "claude-acp" }], () => overrides.maxWait ?? null);
  return {
    retries,
    warnings,
    fire(event: Record<string, unknown> = {}) {
      return handler!({
        threadId: "thr_1",
        requestId: "creq_1",
        turnId: "t1",
        errorInfo: null,
        inputAccepted: true,
        rateLimits: null,
        attemptNumber: 1,
        originPluginId: null,
        ...event,
      });
    },
  };
}

test("registerLimitRetry schedules correlated bitless limit failures even with an in-turn steer", async (t) => {
  t.mock.timers.enable({ apis: ["Date"], now: Date.parse("2026-12-26T12:00+01:00") });
  const h = makeHost({});
  await h.fire();
  assert.equal(h.retries.length, 1);
  assert.equal(h.retries[0].threadId, "thr_1");
  assert.equal(h.retries[0].turnRequestId, "creq_1");
  assert.equal(h.retries[0].reason, "Rate limited");
  const expectedBase = Date.parse("2026-12-26T17:00+01:00");
  assert.ok((h.retries[0].sendAt as number) >= expectedBase + 15_000);
  assert.ok((h.retries[0].sendAt as number) < expectedBase + 45_000);
});

test("registerLimitRetry skips non-bitless, plugin-owned, structured errorInfo, maxed attempts, queued, and superseded", async () => {
  // Structured errorInfo defers to builtin provider-retry.
  const structured = makeHost({});
  await structured.fire({ errorInfo: { category: "rate-limit", providerCode: null, httpStatusCode: 429 } });
  assert.equal(structured.retries.length, 0);

  // Automations / Workflows turns are skipped (both attempt 1 originPluginId and thread.originPluginId).
  const autoTurn = makeHost({});
  await autoTurn.fire({ originPluginId: "automations" });
  assert.equal(autoTurn.retries.length, 0);

  const wfThread = makeHost({ thread: { originPluginId: "workflows" } });
  await wfThread.fire({ attemptNumber: 2 });
  assert.equal(wfThread.retries.length, 0);

  // Max attempts (5) declined.
  const maxed = makeHost({});
  await maxed.fire({ attemptNumber: 5 });
  assert.equal(maxed.retries.length, 0);

  // Already queued retry skipped.
  const queued = makeHost({ thread: { failedTurn: { turnRequestId: "creq_1", inputAccepted: true, retryQueued: true } } });
  await queued.fire();
  assert.equal(queued.retries.length, 0);

  // Non-bitless ACP provider skipped.
  const otherAcp = makeHost({ thread: { providerId: "acp-opencode" } });
  await otherAcp.fire();
  assert.equal(otherAcp.retries.length, 0);

  // Superseded by a newer non-steer turn request skipped.
  const superseded = makeHost({
    events: [
      { seq: 12, type: "provider/error", scope: { kind: "turn", turnId: "t2" }, data: { message: "Provider error", detail: "Claude usage limit reached (resets 2026-12-26 17:00+01:00): hit" } },
      { seq: 11, type: "client/turn/requested", scope: { kind: "thread" }, data: { requestId: "creq_2", target: { kind: "new-turn" } } },
      { seq: 10, type: "client/turn/requested", scope: { kind: "thread" }, data: { requestId: "creq_1", target: { kind: "new-turn" } } },
    ],
  });
  await superseded.fire({ turnId: null });
  assert.equal(superseded.retries.length, 0);

  // Expected 409 race produces no warning.
  const race = makeHost({
    retryImpl: async () => { throw Object.assign(new Error("409 retry_already_queued"), { code: "retry_already_queued" }); },
  });
  await race.fire();
  assert.equal(race.warnings.length, 0);

  // Any other refusal is told.
  const broken = makeHost({ retryImpl: async () => { throw new Error("bb is down"); } });
  await broken.fire();
  assert.deepEqual(broken.warnings, ["limit retry for thr_1: bb is down"]);
});

test("registerLimitRetry skips a wait that is off or too long, a thread that is gone, and an error of another turn", async (t) => {
  t.mock.timers.enable({ apis: ["Date"], now: Date.parse("2026-12-26T12:00+01:00") });
  const request = { seq: 10, type: "client/turn/requested", scope: { kind: "thread" }, data: { requestId: "creq_1", target: { kind: "new-turn" } } };
  const error = { seq: 12, type: "provider/error", scope: { kind: "turn", turnId: "t1" }, data: { message: "Claude usage limit reached (resets 2026-12-26 17:00+01:00)" } };
  const cases: [string, Parameters<typeof makeHost>[0], number][] = [
    ["the limit in the message, without a detail", { events: [error, request] }, 1],
    ["off", { maxWait: "off" }, 0],
    ["a longer wait than allowed", { maxWait: 3_600_000 }, 0],
    ["archived", { thread: { archivedAt: 1 } }, 0],
    ["deleted", { thread: { deletedAt: 1 } }, 0],
    ["no failed turn", { thread: { failedTurn: null } }, 0],
    ["another request failed", { thread: { failedTurn: { turnRequestId: "creq_2", retryQueued: false } } }, 0],
    ["the request is not listed", { events: [error] }, 0],
    ["no error", { events: [request] }, 0],
    ["an error before the request", { events: [request, { ...error, seq: 9 }] }, 0],
    ["an error of another turn", { events: [{ ...error, scope: { kind: "turn", turnId: "t0" } }, request] }, 0],
    ["an error that is no limit", { events: [{ ...error, data: { message: "overloaded" } }, request] }, 0],
  ];
  for (const [what, overrides, retries] of cases) {
    const h = makeHost(overrides);
    await h.fire();
    assert.equal(h.retries.length, retries, what);
  }
});
