import assert from "node:assert/strict";
import { chmodSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { registerHooks } from "node:module";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test, { type TestContext } from "node:test";
import { fileURLToPath } from "node:url";

type Dialect = {
  classifyToolCall(call: { rawInput: unknown }): unknown;
  maintenance: { readUsage(entry: { command: string; env: NodeJS.ProcessEnv }): Promise<{ usage: Record<string, any> }> };
};
const taken = globalThis as { dialect?: Dialect };
// In place of bb's bridge: it keeps what the plugin registers.
const bridge = "data:text/javascript,export const experimental_registerAcpDialect = (d) => { globalThis.dialect = d; };"
  + "export const experimental_acpProviderBridge = 0;";
registerHooks({
  resolve: (name, context, next) =>
    name === "@get-bb/plugin-sdk/provider-bridge/acp" ? { url: bridge, shortCircuit: true } : next(name, context),
});
await import("./host.ts");
const dialect = taken.dialect!;

/** What the plugin reads from `command`, by default bitless itself, with a shell script in the place of Antigravity's CLI. */
async function usage(t: TestContext, script: string, command = fileURLToPath(new URL("../bitless", import.meta.url))) {
  const dir = mkdtempSync(join(tmpdir(), "usage-"));
  t.after(() => rmSync(dir, { recursive: true }));
  writeFileSync(join(dir, "agy"), `#!/bin/sh\n${script}\n`);
  chmodSync(join(dir, "agy"), 0o755);
  return (await dialect.maintenance.readUsage({
    command: command || join(dir, "agy"), env: { HOME: dir, PATH: `${dir}:/usr/bin:/bin`, FH_STATE: join(dir, "state"), FH_VENDOR: "agy" },
  })).usage;
}

const report = (data: unknown) => `echo '${JSON.stringify({ status: "SUCCESS", command: { name: "usage", data } })}'`;
const buckets = [
  { name: "Weekly Limit Remaining", window: "weekly", remaining_fraction: 0.875, reset_time: "2027-01-01T00:00:00Z" },
  { name: "5h", window: "5h", remaining_fraction: 1 },
  { name: "3d", window: "3d", remaining_fraction: 0, reset_time: null },
];

test("the plan usage that bitless prints reaches bb's card", async (t) => {
  assert.deepEqual(await usage(t, report({ groups: [{ name: "Gemini Models", buckets }] })), {
    status: "ok", accountKey: null, accountEmail: null, planLabel: null, windows: [
      { label: "Gemini Models: Weekly Limit", model: "Gemini", kind: "weekly", usedPercent: 12.5, resetsAt: "2027-01-01T00:00:00Z" },
      { label: "Gemini Models: 5h", model: "Gemini", kind: "five-hour", usedPercent: 0, resetsAt: null },
      { label: "Gemini Models: 3d", model: "Gemini", kind: "custom", usedPercent: 100, resetsAt: null },
    ],
  });
});

test("only unused limit resets are shown", async (t) => {
  const resets = [{ left: 0 }, { left: 1, expires_at: "2027-01-02T00:00:00Z" }, { left: 2, expires_at: null }];
  assert.deepEqual((await usage(t, report({ groups: [], resets }), "")).resets, [
    { left: 1, expiresAt: "2027-01-02T00:00:00Z" }, { left: 2, expiresAt: null },
  ]);
  assert.equal("resets" in await usage(t, report({ groups: [], resets: [{ left: 0 }] }), ""), false);
});

test("nobody signed in is told from a failure", async (t) => {
  assert.deepEqual(await usage(t, "echo 'Please sign in'; exit 1"), { status: "unauthenticated" });
  for (const script of ["exit 1", report({ groups: [{ name: "G", buckets: [{ name: "week" }] }] })]) {
    const { status, message } = await usage(t, script);
    assert.equal(status, "error");
    assert.match(message, /Run `bitless usage`/);
  }
});

test("a command is shown with what the model says it does", () => {
  const command = { command: "ls", description: "d".repeat(200), cwd: "/w" };
  assert.deepEqual(dialect.classifyToolCall({ rawInput: { ...command, timeout: 3 } }), {
    item: { type: "command", ...command },
    presentation: { label: { pending: "Running command", completed: "Ran command" }, icon: { glyph: "Terminal" }, title: "d".repeat(120) },
  });
  assert.equal(dialect.classifyToolCall({ rawInput: { command: "ls" } }), undefined);
});
