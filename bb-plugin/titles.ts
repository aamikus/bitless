import { execFile } from "node:child_process";
import type { BbPluginApi } from "@get-bb/plugin-sdk";

type Agent = { id: string; command: string; args: string[]; env: Record<string, string> };

const LATE_MS = 60_000;

// Asked for another title, bb still tells the model to keep one that fits, and then nothing changes on the screen.
const another = (prompt: string) => prompt.replace(/(The thread is currently titled "[^\n]*"\.)[^\n]*/,
  "$1 The user wants another one: write a meaningfully better title, not that one again and not a paraphrase of it.");

// bb takes the commands and skills a message calls out of the task it shows, but not out of the thread's first words.
const words = (text: string) => text.split(/\s+/).filter((word) => word && !/^[/$@]/.test(word)).join(" ");

/** The thread whose title a prompt asks for: bb gives a service the prompt alone, and that has the thread's first message. */
function titled<T extends { title: string | null; titleFallback: string | null; createdAt: number }>(threads: T[], prompt: string) {
  const task = prompt.split("\nTask:\n")[1]?.trim();
  if (!task) return undefined;
  const found = threads.flatMap((thread) => {
    const start = (thread.titleFallback ?? "").replace(/\.\.\.$/, "");
    const first = words(start);
    if (!start || !(first ? words(task).startsWith(first) : task.startsWith(start))) return [];
    return { thread, named: Number(!!thread.title && prompt.includes(`currently titled "${thread.title}"`)), length: start.length };
  });
  found.sort((a, b) => b.named - a.named || b.length - a.length || b.thread.createdAt - a.thread.createdAt);
  return found[0]?.thread;
}

function ask({ command, args, env }: Agent, model: string | undefined, prompt: string, signal: AbortSignal) {
  const vendor = args.slice(args.indexOf("--vendor"), args.indexOf("--vendor") + 2);
  return new Promise<string>((resolve, reject) => {
    const child = execFile(command, ["ask", ...vendor, ...(model ? ["--model", model] : [])], { env: { ...process.env, ...env }, signal }, (error, stdout, stderr) => {
      // Claude Code says on stdout why it failed, the others on stderr's last line.
      if (error) reject(new Error(stdout.trim() || stderr.trim().split("\n").at(-1) || error.message));
      else resolve(stdout);
    });
    // A command that is missing or ends early closes the pipe; the callback above has the reason.
    child.stdin?.on("error", () => {});
    child.stdin?.end(prompt);
  });
}

/** bb's AI service for thread titles and commit messages: the agent of the thread itself answers, under its login. */
export function registerTitles(bb: BbPluginApi, agents: () => Agent[]) {
  bb.experimental_aiServices.register({
    id: "thread-agent",
    displayName: "The thread's own agent",
    async complete(prompt, { signal }) {
      const threads = await bb.sdk.threads.list({ includeHidden: true, limit: 1000 });
      const own = titled(threads, prompt);
      // A commit's prompt names no thread: most likely it is the one the person opened last.
      const thread = own ?? threads.reduce((a, b) => ((b.lastReadAt ?? 0) > (a.lastReadAt ?? 0) ? b : a));
      const agent = agents().find(({ id }) => thread.providerId === `acp-${id}`);
      if (!agent) throw new Error("no bitless agent runs this thread");
      const options = await bb.sdk.threads.defaultExecutionOptions({ threadId: thread.id });
      const reply = ask(agent, options?.model, another(prompt), own ? AbortSignal.timeout(LATE_MS) : signal);
      // bb waits 8 seconds, and on a busy machine a CLI needs longer: a title that comes later is set here.
      if (own) signal.addEventListener("abort", () => void reply.then(async (text) => {
        const title = text.trim().split("\n")[0]?.replace(/^["'`]+|["'`]+$/g, "");
        if (title && (await bb.sdk.threads.get({ threadId: own.id })).title === own.title) await bb.sdk.threads.update({ threadId: own.id, title });
      }).catch((e) => bb.log.warn(`title of ${own.id}: ${e}`)), { once: true });
      return reply;
    },
  });
}
