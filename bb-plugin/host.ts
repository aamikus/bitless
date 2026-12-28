import { execFile } from "node:child_process";
import { promisify } from "node:util";
import { experimental_registerAcpDialect as registerAcpDialect } from "@get-bb/plugin-sdk/provider-bridge/acp";
import { z } from "zod";

export { experimental_acpProviderBridge as experimental_providerBridge } from "@get-bb/plugin-sdk/provider-bridge/acp";

const described = z.object({ command: z.string(), description: z.string(), cwd: z.string() });
const plan = z.object({
  command: z.object({
    data: z.object({
      groups: z.array(z.object({
        name: z.string(),
        buckets: z.array(z.object({ name: z.string(), window: z.string(), remaining_fraction: z.number(), reset_time: z.string().nullish() })),
      })),
      resets: z.array(z.object({ left: z.number(), expires_at: z.string().nullish() })).optional(),
    }),
  }),
});
const KINDS: Record<string, "five-hour" | "weekly"> = { "5h": "five-hour", weekly: "weekly" };

registerAcpDialect({
  id: "bitless",
  /** bb's own reading of a command leaves out what the model says it does. */
  classifyToolCall({ rawInput }) {
    const { data } = described.safeParse(rawInput);
    if (!data) return undefined;
    return {
      item: { type: "command", ...data },
      presentation: { label: { pending: "Running command", completed: "Ran command" }, icon: { glyph: "Terminal" }, title: data.description.slice(0, 120) },
    };
  },
  deferBridgeTools: true,
  maintenance: {
    loginCommand: "",
    installer() {
      throw new Error("bitless is installed by hand.");
    },
    readAccount: async () => ({ email: null }),
    async readUsage({ command, env }) {
      try {
        const { stdout } = await promisify(execFile)(command, ["usage", "--json"], { env, timeout: 20_000 });
        const { groups, resets } = plan.parse(JSON.parse(stdout)).command.data;
        const windows = groups.flatMap((group) => group.buckets.map((bucket) => ({
          label: `${group.name}: ${bucket.name.replace(/\s+remaining$/i, "")}`,
          model: group.name.replace(/\s+models$/i, ""),
          kind: KINDS[bucket.window] ?? ("custom" as const),
          usedPercent: Math.round((1 - bucket.remaining_fraction) * 10_000) / 100,
          resetsAt: bucket.reset_time ?? null,
        })));
        const usage = { status: "ok" as const, accountKey: null, accountEmail: null, planLabel: null, windows };
        const items = resets?.filter((r) => r.left > 0).map((r) => ({ left: r.left, expiresAt: r.expires_at ?? null }));
        return { supported: true, usage: items?.length ? { ...usage, resets: items } : usage };
      } catch (e) {
        const signedOut = String((e as { stderr?: string }).stderr).includes("Please sign in");
        if (signedOut) return { supported: true, usage: { status: "unauthenticated" } };
        return { supported: true, usage: { status: "error", accountEmail: null, planLabel: null, message: "Could not read the plan usage. Run `bitless usage` for details." } };
      }
    },
  },
});
