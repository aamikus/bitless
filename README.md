<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/banner-dark.webp">
    <img src="docs/assets/banner-light.webp" alt="bitless" width="830">
  </picture>
</p>

<p align="center">
  <b>Claude Code, Codex and Antigravity with fewer tokens, at a lower cost.</b><br>
  bitless takes out their built-in prompts, tools and rules, and lets the model decide how to work.<br>
  In my tests: 47% fewer tokens, 27% lower cost, and just as many issues solved with three of four models.
</p>

<p align="center">
  <a href="#set-it-up">Set it up</a> · <a href="docs/how-it-works.md">How it works</a> · <a href="docs/benchmark.md">Benchmark</a> · <a href="docs/reference.md">Reference</a>
</p>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/first-dark.webp">
    <img src="docs/assets/first-light.webp" alt="Tokens sent before you ask for anything. Claude Code: 94% less, 1.6K with bitless vs 27.9K without. Codex: 89% less, 1.4K vs 12.6K. Antigravity: 90% less, 1.2K vs 12.3K." width="720">
  </picture>
</p>

## Why

Coding CLIs come with a lot of pre-built context: long instructions, dozens of tools and fixed rules for what the model remembers.

Microsoft's [FreeHand](https://github.com/microsoft/FreeHand) applies Rich Sutton's
[Bitter Lesson](http://www.incompleteideas.net/IncIdeas/BitterLesson.html) to coding agents: don't build in how to work, let the
model find out. It gives the model a short prompt, a shell and control over its own context. That way today's best models did
*better* than in Claude Code, Codex and Gemini CLI, at 45% lower cost. NVIDIA's
[You don't need long context](https://arxiv.org/abs/2611.05306) found that models also lose little or no accuracy when their
context is kept short.

bitless takes this idea from FreeHand and brings it to the coding CLIs you already pay for. It starts the official CLI with your own
sign-in.

## Results on 15 real issues

I gave four models the same 15 open-source issues, with bitless and without, twice each: 240 runs in all.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/results-dark.webp">
    <img src="docs/assets/results-light.webp" alt="bitless against the stock CLIs on the same 15 issues, per issue. Claude Code with Opus 5.6: $2.29 vs $3.10, 26 vs 25 minutes, 19 vs 19 of 30 solved. Claude Code with Fable 5.2: $7.97 vs $10.56, 29 vs 37 minutes, 14 vs 20 of 30. Codex: $2.85 vs $4.87, 12 vs 13 minutes, 20 vs 20 of 30. Antigravity: $3.47 vs $4.13, 25 vs 21 minutes, 20 vs 20 of 30." width="720">
  </picture>
</p>

- **Cost:** 27% less at API prices, and cheaper in 114 of 120 pairs. I haven't measured how much further a
  subscription goes with it.
- **Tokens:** 47% fewer in total: 60% with GPT, 59% with Fable, 56% with Opus and 23% with Gemini. The cost falls less, as most of
  the tokens saved are cached ones, which are cheap.
- **Quality:** Opus, GPT and Gemini solved as many issues either way, 59 of 90. Fable solved fewer with bitless,
  14 of 30 against 20 ([more on that](docs/benchmark.md#fable-reruns)).
- **Time:** about the same in total. Fable was faster, GPT a little faster and Gemini slower.

[All issues and results](docs/benchmark.md)

## What you get

- One `AGENTS.md`, one set of skills and one set of MCP servers for all three CLIs.
- You can steer the model while it works: send a message, and it usually picks it up within seconds.
- A session can start more sessions, on any of the three CLIs. You can say how to split the work, such as Claude writing the code
  and Codex reviewing it, or let the model decide.
- Build any workflow you like on top of it: `bitless` is a normal command, so your scripts and other agents can start it too.
- Bring your own editor. bitless has no desktop app and never will: use it in the terminal, in [bb](https://getbb.app) with the
  plugin I wrote for it, or in any app that speaks ACP ([Agent Client Protocol](https://agentclientprotocol.com)).

## Limitations

- **The model can cut too much.** When it shortens its context, it can drop something it still needs. `--no-ctx`
  [turns this off](docs/how-it-works.md#what-can-go-wrong).
- **Models don't always know when to start other sessions.** The first message tells them that they can, but often you still have to
  ask. It also isn't always the fastest or cheapest way to do a task.
- **Bash is all you get.** The CLIs' own tools are gone, web search too. I mostly see that as an advantage: you add what you need, and
  nothing else is loaded. Some tools take extra work, though. Figma only lets certain apps connect to its MCP server, so I had to write
  my own, which isn't part of bitless.
- **Only Claude Code checks commands.** Its auto mode still works and can refuse one. The safety checks of Codex and Antigravity don't
  cover bitless's shell, so [isolate them properly](docs/reference.md#sandboxing-the-shell).
- **It depends on the model.** Fable solved fewer issues, and in FreeHand's tests weaker models did better in their makers' own CLIs.
- **A CLI update can break bitless.** That's why bitless tests each new version with a short session before using it.

## Set it up

bitless has no sign-in, so first sign in with your favourite provider(s): [Claude Code](https://code.claude.com/docs/en/setup),
[Codex](https://github.com/openai/codex) or [Antigravity](https://antigravity.google/docs/cli). Then paste this into your agent:

```text
Set up bitless for me: https://raw.githubusercontent.com/aamikus/bitless/main/docs/setup.md
```

It downloads bitless, adds the `bitless` command and runs a short test on your plan. This works on macOS and Linux.

> [!WARNING]
> The model runs commands with your permissions, never asks first and can reach files outside your project. To limit
> it, use the [sandbox](docs/reference.md#sandboxing-the-shell) on macOS or a container on Linux. Commands and their output are
> kept on your machine and deleted about 30 days after you last use the session. Check that your provider's terms allow running its CLI from
> another program.

## Credits

The design and much of the prompt come from [FreeHand](https://github.com/microsoft/FreeHand)
([paper](https://arxiv.org/abs/2612.02442)).
Not affiliated with Anthropic, OpenAI, Google, Microsoft or NVIDIA. [MIT](LICENSE), with [FreeHand's notice](LICENSE-FreeHand).
