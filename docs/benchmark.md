# Benchmark

I ran the same 15 open-source issues with bitless and with each CLI on its own ("stock"): twice per model, 240 runs in all, in
December 2026.

| | Cost, stock | Cost, bitless | | Hours, stock | Hours, bitless | Solved, stock | Solved, bitless |
|---|--:|--:|--:|--:|--:|--:|--:|
| Claude Code, Opus 5.6 | $93.12 | $68.74 | -26% | 12.7 | 12.9 | 19 of 30 | 19 of 30 |
| Claude Code, Fable 5.2 | $316.67 | $239.04 | -25% | 18.3 | 14.5 | 20 of 30 | 14 of 30 |
| Codex, GPT-6.3 Astra | $146.13 | $85.41 | -42% | 6.4 | 5.8 | 20 of 30 | 20 of 30 |
| Antigravity, Gemini 4 Neon | $123.90 | $104.08 | -16% | 10.6 | 12.3 | 20 of 30 | 20 of 30 |
| **Total** | **$679.82** | **$497.27** | **-27%** | **48.0** | **45.5** | **79 of 120** | **73 of 120** |

- **Cost:** bitless was cheaper in 114 of 120 pairs.
- **Tokens:** 532M with bitless and 997M without, 47% fewer: 60% with GPT, 59% with Fable, 56% with Opus and 23% with Gemini. The cost
  falls less, as most of the tokens saved are cached ones, which are cheap.
- **Quality:** three of the four models solved as many issues with bitless as without. Fable solved fewer, [also when I ran it again](#fable-reruns).

## Fable reruns

I ran Fable 60 more times, on the ten issues where it had edited its own context:

| Ten issues, two runs each | Solved |
|---|--:|
| Claude Code on its own | 14 of 20 |
| bitless | 10 of 20 |
| bitless without context editing (`--no-ctx`) | 12 of 20 |

The numbers are too small to rule out chance. In most lost runs the work was
nearly done and one or two details were wrong, and Fable often got the same ones wrong without bitless. On tuikit#53 the context
editing was to blame: Fable noticed a bug, left it out of its note when it cut its context, and never came back to it.

## How it was run

- **The issues** are real pull requests in less common languages. The model gets the description and has to write the change. They
  are the first 15 of the 30 [Longtail-SWE](https://github.com/SWE-rebench/Longtail-SWE) tasks in Randal Olson's [Superpowers
  benchmark](https://github.com/rhiever/superpowers-benchmark).
- **Solved** means that all tests of the original pull request pass. The grader lost test output on lua#285, so I judged five of
  its runs by hand from the log, and five more of the Fable reruns.
- **Cost** is each CLI's own token count at the vendor's API prices. On a subscription those tokens count against your limits
  instead.
- **Same conditions:** both setups had the same model at high effort, no personal instructions and 60 minutes per run. 23 runs
  reached that limit, 13 stock and 10 with bitless. All but one were Claude Code, mostly while six to ten runs shared one Mac.
- **Times** are only good for comparing the two setups. The tests ran in x86 containers on ARM Macs, which is slow.
- **Runs I repeated:** 24, because Docker stalled, the x86 emulation was much slower than usual or a sign-in setting was missing.
- **Cheating:** I checked the transcripts, and no run looked up the original change.

30 pairs per model show the cost difference clearly, but not small differences in solved issues. I also made bitless, picked the
test and paid for it, so here is every run for you to check.

## Every run

Cost, time, tokens and result:

- [Round 1](benchmark/15-issues.csv): Fable, Codex and Antigravity
- [Round 2](benchmark/15-issues-round-2.csv): Opus, Codex and Antigravity
- [Round 3](benchmark/15-issues-round-3.csv): Fable and Opus
- [The Fable reruns](benchmark/fable-reruns.csv): on its own, with bitless, and with bitless but no context editing
- [A small test before these](benchmark/5-issues.csv), on five of the issues with Opus 5.5, GPT-6.2 Sol and Gemini 4 Neon: bitless
  was cheaper in all 15 pairs and solved 10 issues, stock 11.

The issues: [jido#153](https://github.com/agentjido/jido/pull/153) (Elixir),
[IdealGasThermo.jl#11](https://github.com/MIT-LAE/IdealGasThermo.jl/pull/11) (Julia),
[masc#1250](https://github.com/jeong-sik/masc/pull/1250) (OCaml),
[njschooldata#278](https://github.com/almartin82/njschooldata/pull/278) (R), tuikit#53 (Swift),
[opencode.nvim#367](https://github.com/sudo-tee/opencode.nvim/pull/367) (Lua),
[masc#4997](https://github.com/jeong-sik/masc/pull/4997) (OCaml), [DanNet#199](https://github.com/kuhumcst/DanNet/pull/199)
(Clojure), [TulipaEnergyModel.jl#1653](https://github.com/TulipaEnergy/TulipaEnergyModel.jl/pull/1653) (Julia),
[claudecode.nvim#290](https://github.com/coder/claudecode.nvim/pull/290) (Lua), [lua#285](https://github.com/tv-labs/lua/pull/285)
(Elixir), [frank#179](https://github.com/frank-fs/frank/pull/179) (F#), [Grace#173](https://github.com/ScottArbeit/Grace/pull/173)
(F#), [kdl-hs#20](https://github.com/brandonchinn178/kdl-hs/pull/20) (Haskell),
[req_llm#887](https://github.com/agentjido/req_llm/pull/887) (Elixir). The repository of tuikit#53 is no longer public.
