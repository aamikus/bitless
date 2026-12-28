import { type BbPluginApi, defineRpcContract } from "@get-bb/plugin-sdk";
import { z } from "zod";

const LIST = "provider-usage.v1.listResources";
const GET = "provider-usage.v1.getResource";

const plan = z.object({ id: z.string(), multiplier: z.number().nullable() }).nullable().catch(null);
const account = { plan, accountEmail: z.string().nullable().catch(null), planLabel: z.string().nullable().catch(null) };
const limit = z.object({
  kind: z.enum(["five-hour", "daily", "weekly", "custom"]).catch("custom"),
  id: z.string(),
  label: z.string(),
  usedPercent: z.number(),
  resetsAt: z.string().nullable(),
  model: z.string().nullable().catch(null),
  cost: z.object({ usedUsdCents: z.number(), limitUsdCents: z.number() }).nullable().catch(null),
});
const usage = z.discriminatedUnion("status", [
  z.object({ status: z.literal("ok"), ...account, windows: z.array(limit) }),
  z.object({ status: z.literal("not_installed"), ...account }),
  z.object({ status: z.literal("unauthenticated"), ...account }),
  z.object({ status: z.literal("expired"), ...account }),
  z.object({ status: z.literal("error"), ...account, message: z.string() }),
]);
const accountKey = z.string().nullable();

const contract = defineRpcContract({
  [LIST]: {
    input: z.object({}),
    output: z.object({
      resources: z.array(z.object({
        accountKey,
        id: z.string(),
        providerId: z.string(),
        label: z.string(),
        scope: z.object({ kind: z.literal("host"), hostId: z.string(), hostName: z.string() }),
      })),
    }),
  },
  [GET]: {
    input: z.object({ resourceId: z.string(), refresh: z.boolean() }),
    output: z.object({ accountKey, observedAt: z.number().nullable(), usage }),
  },
});

const idOf = (hostId: string, providerId: string) => JSON.stringify([hostId, providerId]);

/** The plan limits for bb's Provider usage card, which asks each plugin for those of its own providers. */
export function registerUsage(bb: BbPluginApi) {
  const observed = new Map<string, number>();
  const own = async (hostId: string) =>
    (await bb.sdk.providers.list({ hostId, capability: "usage" })).filter((p) => p.pluginId === bb.pluginId);

  bb.rpc.register(contract, {
    async [LIST]() {
      const hosts = await bb.sdk.hosts.list();
      const resources = await Promise.all(hosts.map(async (host) =>
        (await own(host.id)).map((p) => ({
          accountKey: null,
          id: idOf(host.id, p.id),
          providerId: p.id,
          label: p.displayName,
          scope: { kind: "host" as const, hostId: host.id, hostName: host.name },
        }))));
      return { resources: resources.flat() };
    },
    async [GET]({ resourceId, refresh }) {
      const [hostId, providerId] = z.tuple([z.string(), z.string()]).parse(JSON.parse(resourceId));
      if (!(await own(hostId)).some((p) => p.id === providerId)) throw new Error("Usage resource no longer exists.");
      const found = (await bb.sdk.system.usageLimits({ hostId, providerId, refresh }).catch(() => ({} as Record<string, never>)))[providerId]
        ?? { status: "error" as const, message: "Usage could not be collected from this machine." };
      if (found.status === "ok") observed.set(resourceId, Date.now());
      return {
        accountKey: null,
        observedAt: observed.get(resourceId) ?? null,
        usage: usage.parse(found.status === "ok"
          ? { ...found, windows: found.windows.map((w, i) => ({ ...w, id: `${i}:${w.label}` })) }
          : found),
      };
    },
  }, {
    experimental_discoverable: true,
    experimental_description: "Plan limits of bitless's providers, read with `bitless usage --json`.",
  });
}
