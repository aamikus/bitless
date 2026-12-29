# How bitless works

FreeHand calls the model's API directly and gives the model a shell, a short prompt and a context it can edit. bitless does the
same inside three vendor CLIs, so that it works with a subscription.

## One session, step by step

1. `bitless run` starts the vendor's own CLI with your login, its system prompt replaced and its built-in tools off.
2. bitless adds one tool, `bash`. It comes from a small local MCP server and leads to one shell that stays open for the
   whole session.
3. The first message carries your `CLAUDE.md` or `AGENTS.md` and one line for each skill and MCP server.
4. Everything else is a command in that shell: `ctx` edits the conversation, `view` attaches a picture for the model, `image`
   makes one, `mcp` calls your MCP servers, and `bitless` starts another session, on any of the three CLIs.
5. Every result ends with a status line: its size, how full the context is and the cost so far at API prices. The model uses it
   to decide when to clean up.

### What the first request holds

| | Stock CLI | bitless | |
|---|--:|--:|--:|
| Claude Code 2.1.358, Opus 5.6 | 27.9K tokens | 1.6K | -94% |
| Codex 0.177.3, GPT-6.3 Astra | 12.6K | 1.4K | -89% |
| Antigravity 1.6.2, Gemini 4 Neon | 12.3K | 1.2K | -90% |

I sent "Say hi." to each CLI in the terminal and through bitless, in December 2026. Neither side had personal instructions,
skills, plugins or MCP servers; the stock numbers include only what a new user gets by default. Your own `CLAUDE.md`,
`AGENTS.md` and list of skills come on top in both cases.

## A context the model edits

A CLI normally lets the conversation grow until it nearly fills the model's window, then replaces it with a summary. The model
has no say in when that happens. NVIDIA's [You don't need long context](https://arxiv.org/abs/2611.05306) shows that this wait is
not needed: with frequent compaction, models lost little or no accuracy on long tasks.

With bitless, the model runs `ctx` and gets its conversation as a file, one message per line. It deletes, shortens or
rewrites lines with ordinary shell tools and runs `ctx restart`. bitless then opens a new session that begins with the edited
file. The shell keeps its folder, variables and background jobs.

FreeHand edits the live conversation. The vendor CLIs keep theirs in their own session files, which bitless reads but never
changes, so it starts a new session instead.

### What can go wrong

The model can cut something it still needs, or note what it decided but not why. In my benchmark Fable [lost an issue that
way](benchmark.md#fable-reruns). Pictures don't come along either: the new session gets their file names, and the model has to
open them again. The full output of every command stays on disk, so it can look things up.

With `--no-ctx` the model can't edit its context. The CLI then shortens long conversations itself, as it does without bitless.

### Context use in my own sessions

When a conversation gets too long for the model, the CLI compacts it: it replaces the conversation with a short summary, and the
details are gone. I counted how often that happened in my own work in 2026, and how much the model had to read on a typical
request.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/context-dark.webp">
    <img src="assets/context-light.webp" alt="Tokens in context at a typical request. Claude Code: 41% less, 126K with bitless vs 212K without. Codex: 53% less, 64K vs 136K." width="720">
  </picture>
</p>

| | Sessions | Context at a typical request | Sessions compacted by the CLI |
|---|--:|--:|--:|
| Claude Code on its own | 490 | 212K tokens | 114 (23%) |
| Claude Code run by bitless | 532 | 126K tokens | 0 |
| Codex on its own | 188 | 136K tokens | 26 (14%) |
| Codex run by bitless | 196 | 64K tokens | 5 (3%) |

These are sessions of 20 requests or more, without benchmarks and experiments. They did different work, so read this as my
experience; the [benchmark](benchmark.md) compares the same work.

- Models rarely edit their context: 125 of all 2,070 runs used `ctx`, 820 times in total. For Claude the typical restart went from 124K tokens to
  17K, for Codex from 77K to 13K.
- At its fullest, a typical bitless session used 19% of the window on Claude Code and 34% on Codex. Without bitless it was 26%
  and 45%.
- The five Codex sessions that were still compacted had read more than 200K tokens in a few steps.
- The model decides. One Claude session of 137 steps grew to 844K tokens without using `ctx` once. I also tried forcing it at a
  limit, but Antigravity then spent the whole session trimming and changed no files, so I took that out.

## Sessions that start sessions

A model can start other bitless sessions from its shell, on any of the three CLIs. It rarely does so unless it knows that it can,
so the skill that setup installs puts one line about it into the first message.

I tested this with Opus on a task that splits well, documenting 25 commands. With that line, ten of ten sessions handed out parts of
the work. Without it, none of three did, although the command was there. Nothing told them to split the work: that stays the
model's choice.

## Workarounds for each CLI

### Claude Code

- It runs in print mode with JSON in and out, its own system prompt replaced and its built-in tools off.
- Its built-in Bash tool brings about 1,660 tokens of instructions. The one from bitless takes about 150.
- It no longer loads `CLAUDE.md`, memory and git instructions itself. bitless puts your `CLAUDE.md` in the first message instead.
- In auto mode a classifier judges each command. It doesn't know the bitless shell, so bitless describes it in the auto-mode
  settings.

### Codex

- bitless talks to `codex app-server`, the interface behind the editor extensions, because it accepts messages while the
  model works.
- About 16 features are switched off one by one. The prompt and some tools sit in Codex's model catalog, so bitless gives it
  a catalog of its own.
- Three small MCP tools and a line with the run time can't be removed.

### Antigravity

- Its plain command takes no input while it works, so bitless talks to `agy acp`, the interface it has for editors.
- It cuts tool results at about 10 KB, so bitless keeps each one below that and saves the full output to a file.
- It shows its model no picture above 10 KB from an added tool. bitless sends pictures as a message instead, which has no such limit.
- After its own summary only the system prompt is sure to survive, so the instructions live there.

## When a CLI changes

All of this can break with any update. bitless therefore tests each new CLI version with a short real session before it is used.
If the test fails, bitless prints a report and does not start your task. With `--no-check-wait` it does not wait for the test:
Claude Code runs on the last version that passed, if that is still installed, and the other two on the new one.
