import assert from "node:assert/strict";
import { registerHooks } from "node:module";
import test from "node:test";

registerHooks({
  resolve: (name, context, next) => next(/^\.\/[a-z]+$/.test(name) ? `${name}.ts` : name, context),
});
const { default: plugin } = await import("./server.ts");

const entry = (id: string, vendor: string, more = {}) =>
  ({ id, displayName: id.toUpperCase(), command: "/b/bitless", args: ["acp", "--vendor", vendor], ...more });

/** The plugin in a bb that keeps what it registers; `limits` is what bb collects as plan usage. */
async function start(agents: string, limits: () => Promise<Record<string, unknown>> = async () => ({})) {
  const live = new Map<string, any>(), errors: string[] = [], refreshed: boolean[] = [];
  let changed = (_: object) => {}, handlers: Record<string, (input: any) => Promise<any>> = {}, schema: any;
  const nothing: any = new Proxy(() => nothing, { get: (_, key) => (key === "then" ? undefined : nothing) });
  const own = {
    pluginId: "bitless",
    log: { error: (text: string) => errors.push(text) },
    settings: {
      define: (fields: any) => {
        schema = fields.agents.experimental_schema;
        return { get: async () => ({ agents, limitRetryMaxWait: "No limit" }), onChange: (f: typeof changed) => { changed = f; } };
      },
    },
    providers: {
      register: (p: any) => {
        if (live.has(p.id)) throw new Error("taken");
        live.set(p.id, p);
        return { dispose: () => live.delete(p.id) };
      },
    },
    rpc: { register: (_: unknown, given: typeof handlers) => { handlers = given; } },
    sdk: {
      hosts: { list: async () => [{ id: "h1", name: "Mac" }, { id: "h2", name: "Server" }] },
      providers: {
        list: async ({ hostId }: { hostId: string }) => [
          { id: "codex", displayName: "bb's own", pluginId: "bb" },
          ...(hostId === "h1" ? [...live.values()].map((p) => ({ ...p, pluginId: "bitless" })) : []),
        ],
      },
      system: { usageLimits: ({ refresh }: { refresh: boolean }) => (refreshed.push(refresh), limits()) },
    },
  };
  await plugin(new Proxy(own, { get: (o: any, key) => o[key] ?? nothing }));
  return {
    live, errors, refreshed, schema, change: (settings: object) => changed(settings),
    list: async () => (await handlers["provider-usage.v1.listResources"]({})).resources,
    get: (resourceId: string, refresh = false) => handlers["provider-usage.v1.getResource"]({ resourceId, refresh }),
  };
}

test("each agent in the settings is a provider of its vendor", async () => {
  const { live, errors } = await start(JSON.stringify([
    entry("a", "claude"), entry("b", "codex", { env: { X: "1" } }), entry("c", "agy", { icon: "Star" }), entry("d", "other"), entry("a", "codex"),
  ]));
  assert.deepEqual([...live].map(([id, p]) => [id, p.displayName, p.icon, p.capabilities.reasoningLevels.includes("ultra")]), [
    ["acp-a", "A", "./icons/claude.svg", false], ["acp-b", "B", "./icons/codex.svg", true],
    ["acp-c", "C", "Star", false], ["acp-d", "D", "Toolbox", false],
  ]);
  assert.match(errors.join(), /^acp-a: Error: taken$/);
  assert.deepEqual(live.get("acp-b").experimental_bridgeOptions, {
    acpDialect: "bitless",
    acpLaunchSpec: { displayName: "B", command: "/b/bitless", args: ["acp", "--vendor", "codex"], env: { X: "1" } },
  });
  assert.deepEqual([...live.values()].map((p) => p.strings.signInHint.split('"')[1]),
    ["claude auth login", "codex login", "agy login", "other login"]);
});

test("a changed list replaces the providers, another setting leaves them", async () => {
  const { live, change } = await start(JSON.stringify([entry("a", "claude")]));
  const first = live.get("acp-a");
  change({ agents: JSON.stringify([entry("a", "claude")]), limitRetryMaxWait: "Off" });
  assert.equal(live.get("acp-a"), first);
  change({ agents: JSON.stringify([entry("b", "codex")]), limitRetryMaxWait: "Off" });
  assert.deepEqual([...live.keys()], ["acp-b"]);
  change({ agents: "", limitRetryMaxWait: "Off" });
  assert.equal(live.size, 0);
});

test("a list that bb cannot use is refused in the settings", async () => {
  const { schema } = await start("[]");
  assert.equal(schema.safeParse(JSON.stringify([entry("a", "claude")])).success, true);
  assert.equal(schema.safeParse("").success, true);
  for (const text of ["{", "{}", JSON.stringify([entry("A b", "claude")]), JSON.stringify([{ id: "a" }])]) {
    assert.match(schema.safeParse(text).error?.issues[0].message ?? "", /^Agents must be a JSON array/, text);
  }
});

test("bb's usage card gets the limits of the plugin's own providers", async () => {
  const week = { label: "week", kind: "weekly", usedPercent: 40, resetsAt: null, model: 5, more: 1 };
  let found: Record<string, unknown> | undefined = { status: "ok", planLabel: "Max", windows: [week, { ...week, kind: "monthly" }] };
  const { list, get, refreshed } = await start(JSON.stringify([entry("a", "claude")]),
    async () => { if (!found) throw new Error("offline"); return { "acp-a": found }; });
  const [resource, ...others] = await list();
  assert.deepEqual([resource, others], [{ accountKey: null, id: '["h1","acp-a"]', providerId: "acp-a", label: "A",
    scope: { kind: "host", hostId: "h1", hostName: "Mac" } }, []]);
  found.status = "unauthenticated";
  assert.deepEqual(await get(resource.id), { accountKey: null, observedAt: null,
    usage: { status: "unauthenticated", plan: null, accountEmail: null, planLabel: "Max" } });
  found.status = "ok";
  const before = Date.now(), { observedAt, usage } = await get(resource.id, true);
  const shown = { id: "0:week", label: "week", kind: "weekly", usedPercent: 40, resetsAt: null, model: null, cost: null };
  assert.deepEqual(usage, { status: "ok", plan: null, accountEmail: null, planLabel: "Max",
    windows: [shown, { ...shown, id: "1:week", kind: "custom" }] });
  assert.ok(observedAt >= before && observedAt <= Date.now());
  assert.deepEqual(refreshed, [false, true]);
  found = undefined;
  const failed = await get(resource.id);
  assert.deepEqual([failed.usage.status, failed.usage.message, failed.observedAt],
    ["error", "Usage could not be collected from this machine.", observedAt]);
  for (const gone of ['["h1","codex"]', '["h2","acp-a"]']) await assert.rejects(get(gone), /no longer exists/);
});
