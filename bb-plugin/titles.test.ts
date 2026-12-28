import assert from "node:assert/strict";
import { chmodSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test, { type TestContext } from "node:test";
import { registerTitles } from "./titles.ts";

type Thread = { id: string; title: string | null; titleFallback: string | null; createdAt: number; lastReadAt?: number; providerId: string };

const thread = (id: string, titleFallback: string | null, more: Partial<Thread> = {}): Thread =>
  ({ id, title: null, titleFallback, createdAt: 0, providerId: "acp-claude", ...more });

/** The service on these threads, with a shell script in the agent's place that has its prompt in $prompt. */
function service(t: TestContext, threads: Thread[], script = 'echo "$*|$WHO|$prompt"', model?: string) {
  const dir = mkdtempSync(join(tmpdir(), "titles-"));
  t.after(() => rmSync(dir, { recursive: true }));
  writeFileSync(join(dir, "agent"), `#!/bin/sh\nprompt=$(cat)\n${script}\n`);
  chmodSync(join(dir, "agent"), 0o755);
  const updates: unknown[] = [], warnings: string[] = [], asked: string[] = [];
  let complete!: (prompt: string, options: { signal: AbortSignal }) => Promise<string>;
  registerTitles({
    experimental_aiServices: { register: (s: { complete: typeof complete }) => { complete = s.complete; } },
    sdk: { threads: {
      list: async () => threads.map((each) => ({ ...each })),
      get: async ({ threadId }: { threadId: string }) => threads.find(({ id }) => id === threadId),
      update: async (change: unknown) => { updates.push(change); },
      defaultExecutionOptions: async ({ threadId }: { threadId: string }) => { asked.push(threadId); return model ? { model } : null; },
    } },
    log: { warn: (text: string) => { warnings.push(text); } },
  } as never, () => [{ id: "claude", command: join(dir, "agent"), args: ["acp", "--vendor", "claude", "--no-context"], env: { WHO: "me" } }]);
  return { updates, warnings, asked, complete: (prompt: string, signal = new AbortController().signal) => complete(prompt, { signal }) };
}

const settled = async (done: () => boolean) => {
  for (let i = 0; i < 100 && !done(); i++) await new Promise((resolve) => setTimeout(resolve, 20));
};

test("the thread's own agent and model answer, with the prompt on stdin", async (t) => {
  const s = service(t, [thread("a", "Fix the tests")], undefined, "opus");
  assert.equal(await s.complete("Name it.\nTask:\nFix the tests now"), "ask --vendor claude --model opus|me|Name it.\nTask:\nFix the tests now\n");
  assert.deepEqual(s.asked, ["a"]);
});

test("the thread is found by its first words, its title, their length and its age", async (t) => {
  const cases: [string, Thread[], string][] = [
    ["cut short by bb", [thread("other", "Fix"), thread("own", "Fix the te...")], "Fix the tests"],
    ["a skill bb left out of the task", [thread("other", "Fix it"), thread("own", "/review Fix the tests")], "Fix the tests"],
    ["only a command", [thread("other", "/plan"), thread("own", "/review")], "/review"],
    ["its title is named", [thread("other", "Fix the tests"), thread("own", "Fix", { title: "Tests" })],
      "Fix the tests"],
    ["the newest of equals", [thread("other", "Fix"), thread("own", "Fix", { createdAt: 2 }), thread("old", "Fix", { createdAt: 1 })], "Fix the tests"],
    ["no match: the one read last", [thread("other", "Ship"), thread("own", null, { lastReadAt: 5 }), thread("old", "", { lastReadAt: 1 })], "Fix the tests"],
  ];
  for (const [what, threads, task] of cases) {
    const s = service(t, threads);
    await s.complete(`The thread is currently titled "Tests". Keep it if it fits.\nTask:\n${task}`);
    assert.deepEqual(s.asked, ["own"], what);
  }
});

test("a prompt that names the current title asks for another one", async (t) => {
  const said = await service(t, [thread("a", "Fix")]).complete('The thread is currently titled "Old". Keep it if it fits.\nTask:\nFix');
  assert.match(said, /titled "Old"\. The user wants another one/);
  assert.doesNotMatch(said, /Keep it/);
});

test("a thread of another plugin, and an agent that fails, are told", async (t) => {
  await assert.rejects(service(t, [thread("a", "Fix", { providerId: "acp-other" })]).complete("\nTask:\nFix"), /no bitless agent/);
  await assert.rejects(service(t, [thread("a", "Fix")], "echo Not logged in; exit 1").complete("\nTask:\nFix"), /^Error: Not logged in$/);
  await assert.rejects(service(t, [thread("a", "Fix")], "echo one >&2; echo last >&2; exit 1").complete("\nTask:\nFix"), /^Error: last$/);
});

test("a title that comes after bb stopped waiting is set, unless the thread has another by then", async (t) => {
  for (const renamed of [false, true]) {
    const threads = [thread("a", "Fix")], late = new AbortController();
    const s = service(t, threads, "sleep 0.3; echo '\"Late title\"'; echo more");
    const reply = s.complete("\nTask:\nFix", late.signal);
    setTimeout(() => { late.abort(); if (renamed) threads[0]!.title = "By hand"; }, 100);
    await reply;
    await settled(() => s.updates.length > 0 || renamed);
    assert.deepEqual(s.updates, renamed ? [] : [{ threadId: "a", title: "Late title" }]);
  }
  const late = new AbortController(), s = service(t, [thread("a", "Fix")], "sleep 0.2; echo broken; exit 1");
  setTimeout(() => late.abort(), 100);
  await assert.rejects(s.complete("\nTask:\nFix", late.signal), /broken/);
  await settled(() => s.warnings.length > 0);
  assert.deepEqual(s.warnings, ["title of a: Error: broken"]);
});

test("without a thread of its own, the prompt ends when bb stops waiting", async (t) => {
  const late = new AbortController(), s = service(t, [thread("a", null, { lastReadAt: 1 })], "sleep 5");
  setTimeout(() => late.abort(), 100);
  await assert.rejects(s.complete("Write a commit message.", late.signal), /abort/i);
});
