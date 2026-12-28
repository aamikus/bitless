import type { BbPluginApi } from "@get-bb/plugin-sdk";
import { z } from "zod";
import { LIMIT_RETRY_OPTIONS, parseMaxWait, registerLimitRetry, type MaxWaitSetting } from "./retry";
import { registerTitles } from "./titles";
import { registerUsage } from "./usage";

const agent = z.object({
  id: z.string().regex(/^[a-z0-9][a-z0-9-]*$/),
  displayName: z.string().min(1),
  icon: z.string().min(1).optional(),
  command: z.string().min(1),
  args: z.array(z.string()).default([]),
  env: z.record(z.string(), z.string()).default({}),
});
type Agent = z.infer<typeof agent>;

const list = z.string().transform((text, ctx): Agent[] => {
  try {
    return z.array(agent).parse(JSON.parse(text || "[]"));
  } catch (e) {
    ctx.addIssue({ code: "custom", message: `Agents must be a JSON array of {id, displayName, icon, command, args, env}: ${e instanceof Error ? e.message : e}` });
    return z.NEVER;
  }
});

const vendorOf = ({ args }: Agent) => args[args.indexOf("--vendor") + 1] ?? "";

export default async function plugin(bb: BbPluginApi) {
  registerUsage(bb);
  const settings = bb.settings.define({
    agents: {
      type: "string",
      label: "Agents",
      description: "A JSON array of bitless entries: id, displayName, command, args, env and an optional icon. docs/reference.md of bitless has one to copy. Sign in to each CLI on this machine first: claude auth login, codex login or agy login.",
      experimental_multiline: true,
      experimental_schema: z.string().superRefine((text, ctx) => {
        for (const issue of list.safeParse(text).error?.issues ?? []) ctx.addIssue({ code: "custom", message: issue.message });
      }),
      default: "[]",
    },
    limitRetryMaxWait: {
      type: "select",
      label: "Maximum limit-retry wait",
      description: "Queue an automatic retry when a usage-limit reset is within this window; longer waits stay on the Continue banner.",
      options: [...LIMIT_RETRY_OPTIONS],
      default: "No limit",
    },
  });

  function register(entry: Agent) {
    const { id, displayName, command, args, env } = entry;
    const vendor = vendorOf(entry);
    const signIn = { claude: "claude auth login", codex: "codex login" }[vendor] ?? `${vendor} login`;
    return bb.providers.register({
      // The id bb gives a custom agent of the same name, so that its threads go on here.
      id: `acp-${id}`,
      displayName,
      family: "acp",
      icon: entry.icon ?? (["claude", "codex", "agy"].includes(vendor) ? `./icons/${vendor}.svg` : "Toolbox"),
      strings: {
        signInHint: `Run "${signIn}" on the machine, then reload.`,
        expiredHint: `The sign-in expired. Run "${signIn}" on the machine, then reload.`,
        installUrl: "https://github.com/aamikus/bitless",
      },
      serviceTiers: [{ id: "default", label: "Default" }, { id: "fast", label: "Fast" }],
      experimental_visibility: "always",
      // host.ts has the dialect: what a command does, and plan usage from `<command> usage --json`.
      experimental_bridgeOptions: { acpDialect: "bitless", acpLaunchSpec: { displayName, command, args, env } },
      // While a turn runs, its steps since the last message are one closed row, as in a finished turn.
      experimental_activeTurnDisplay: "rollup",
      models: { scope: "host" },
      maintenance: { health: true, usage: true, installation: false },
      capabilities: {
        supportsServiceTier: true,
        supportsNativeUserQuestion: false,
        supportsManualCompaction: false,
        supportsThreadArchive: false,
        supportsThreadRename: false,
        fork: "tip",
        permissionModes: ["accept-edits", "full"],
        // bb refuses to send a standard level that is missing here, and only Codex has ultra.
        reasoningLevels: ["low", "medium", "high", "xhigh", "max", ...(vendor === "codex" ? ["ultra" as const] : [])],
      },
      composerActions: [],
    });
  }

  let agents: Agent[] = [];
  let registered: { dispose(): void }[] = [];
  function apply(text: string) {
    for (const r of registered.splice(0)) r.dispose();
    agents = list.parse(text);
    for (const entry of agents) {
      try {
        registered.push(register(entry));
      } catch (e) {
        bb.log.error(`acp-${entry.id}: ${e}`);
      }
    }
  }
  const initial = await settings.get();
  let lastAgents = initial.agents;
  let maxWait: MaxWaitSetting = parseMaxWait(initial.limitRetryMaxWait);
  apply(lastAgents);
  settings.onChange(({ agents: nextAgents, limitRetryMaxWait }) => {
    maxWait = parseMaxWait(limitRetryMaxWait);
    if (nextAgents !== lastAgents) {
      lastAgents = nextAgents;
      apply(nextAgents);
    }
  });
  registerTitles(bb, () => agents);
  registerLimitRetry(bb, () => agents, () => maxWait);
}
