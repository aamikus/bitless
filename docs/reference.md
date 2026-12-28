# Reference

How bitless behaves, in detail. The [README](../README.md) is the place to start. It is the same on macOS and Linux, but
for what is [below](#linux).

## Starting a run

    bitless run --vendor claude --session fix-tests --dir ~/code/app "Make the failing tests pass."

`--vendor` is `claude`, `codex` or `agy` (Antigravity), `--session` a name you choose, and `--dir` the folder it starts in, by
default the current one. The command prints the model's reply when the work is done; there is no interactive screen.
[`bitless send`](#talking-to-a-run) writes to the run, while it works or later, and Ctrl+C stops it. The other options are
[below](#options), and [setup.md](setup.md) has the installation.

## What a run has

- **One shell for the whole run.** `cd`, variables and background jobs carry over between calls. A command runs for
  120 seconds by default and for up to a day if the model asks (`timeout_s`), and is stopped once its output passes
  1 GB. Long output is cut to its head and tail, with the full text saved to a file the result names. A command that
  does not end within seconds of its stop is killed with its shell and the shell's background jobs, so that none of
  its later steps runs; the next one gets a new shell with the folder, variables and functions from before it. A shell
  that something else killed, or whose folder was removed, is started again within seconds, in the task folder and with
  variables reset, and the next result says so; a command that a killed shell was running is not run again.
- **A status line after every result**, such as `[bitless] r2 ~466 tok | context 2.4K | over 2K: none | $0.00 | 2.3 min`:
  the result's id and size, the context size, the results over 2K tokens, the cost so far at API prices, and the
  minutes since the start.
- **It watches the machine.** From a load of 1.5 per core, or when memory runs short, the status line adds the
  machine's state and the run's part in it: `load 22 on 10 cores, swap 19 GB, yours: 52 processes, 0.1 GB, 6.2 cores`.
  When the run's own processes overload the machine, the model is told at once, also in the middle of a command, with
  what they are: from a load of 2 per core if they keep a quarter of the cores busy, and on short memory if they hold a
  quarter of it, or an eighth once it is critical. Jobs that left their shell (`nohup … &`) count, and so do children
  that ended; memory includes what is compressed or swapped out. Nothing is stopped for the model.
- **The model manages its own context**, unless you pass `--no-ctx`. `ctx` writes the conversation to a file, one JSON line per message. The model
  changes, removes or adds lines with any tool, and `ctx restart` continues the task in a new session that starts from
  the edited file, with the shell as it was. The vendor's session files are only read, never written. Nothing else
  trims the context: the vendor's own compaction stays on near the model's window as a backstop.
- **Images on request.** `view <file>` attaches an image to that command's result. Antigravity shows its model none over
  10 KB, so there a larger one is compressed, and one with much detail arrives in up to eight parts.
- **Pictures made on your plan.** `image "<prompt>" --out <file>` makes one, and with `--ref <file>` edits or goes by
  those given. Codex runs use Codex's image tool and Antigravity runs Google's. Claude Code has none, so its runs use
  Google's, or Codex's where `agy` is not installed; `--vendor codex` or `agy` picks. The CLI makes each in a short
  session of its own, with no other tool. It counts against that vendor's plan and is not in the run's cost. Not
  available under `--sandbox`, which allows no network.
- **MCP servers from bash.** `mcp list`, `mcp tools <server>` and `mcp call <server> <tool> '<json>'` reach your MCP
  servers, so no tool schema sits in the context until the model asks for it. Where a server asks for
  a sign-in, `mcp login <server>...` opens it in your default browser; one sign-in serves every vendor and later run.
  bitless keeps these in the login keychain under `bitless-mcp` (on Linux [in files](#linux)), apart from Claude Code's
  own, and renews them.
- **Sub-runs.** Inside a run, `bitless run --session <name> "<task>"` starts another run, on the same vendor or
  another one (`--vendor`), in the same folder or one inside it (`--dir`), and prints its reply when it ends. Several can run at once.
- **Steering.** `bitless send --session <name> "<text>"` reaches the model within a few seconds, whatever
  it is doing; the section below says how.
- **A face of your choice.** `bitless acp` makes it an agent for bb, Zed and other clients of the Agent Client Protocol.
- **Your instructions come along.** As in FreeHand, the first message carries your own instructions, the project's
  `AGENTS.md` (or `CLAUDE.md`) files from the repository root down, your skills as one line each, and the names of the
  MCP servers it can reach. `--no-context` leaves all of it out. [Where they come from](#instructions-skills-and-mcp-servers)
  is below.
- **Usage limits.** When the plan's limit is hit, the run stops at once with exit code 3, reports the limit and reset
  time, and saves enough state for `bitless resume --session <name>` (or bb's scheduled retry) to pick up after reset.
  `--max-limit-wait` opts into waiting in-process for resets within that window.
- **A version check.** On each new version of a vendor's CLI, bitless first runs a short real task in which messages
  come in and the model edits its context and restarts. If that fails, the job stops with exit code 2 and a report,
  rather than run on a CLI that changed under it.

## What differs between vendors

| | Claude Code | Codex | Antigravity |
|---|---|---|---|
| Command | `claude` | `codex` | `agy` |
| Default model | Opus | the CLI's default | the CLI's default |
| Plan usage in the status line | no | yes, beside the cost | no |
| Left in, cannot be switched off | the environment details Claude Code adds | three MCP resource tools; a `Wall time` line on each result | `manage_task` and two MCP resource tools; a time block in the first message; timestamps on each result |
| Longest result the model sees | 40,000 characters | 40,000 characters | about 9,400 bytes: agy cuts results itself |

## Instructions, skills and MCP servers

Every vendor's model gets the same skills and MCP servers, from two places:

| | `~/.agents` | Claude Code's folder |
|---|---|---|
| Instructions | `AGENTS.md` | `CLAUDE.md` and `rules/`, for Claude Code runs only |
| Skills | `skills/` | `skills/` |
| MCP servers | `mcp.json`, with the servers under `mcpServers` | `~/.claude.json` |

What is in both counts once, and Claude Code's wins. Codex and Antigravity runs also get the instructions of their own
CLI: `~/.codex/AGENTS.md`, and `~/.gemini/AGENTS.md` or `GEMINI.md`. A project adds its `AGENTS.md` or `CLAUDE.md`, its
`.agents/skills` and `.claude/skills`, and its `.mcp.json`.

A folder of repositories that needs a set of its own, such as work projects, has it in `.agents/skills` (a link will do):
in the repositories below it, that set takes the place of your skills.

With `CLAUDE_CONFIG_DIR` set, Claude Code's own switch to the folder of another login, that folder takes the place of
`~/.claude`, also for the MCP servers of its `.claude.json`. A session goes on only where the variable names the same folder.

## Talking to a run

    bitless send --session <name> "Use the other config file."

The same command works whatever the run is doing, and returns once the model has read the message:

| The run is | What happens |
|---|---|
| running a command, or waiting for a sub-run | the command returns at once with its output so far and goes on in its own shell, up to the timeout it had; the model reads the message next to that result |
| thinking or writing | the unfinished step is dropped and the model reads the message |
| between two steps, starting a new session after `ctx restart`, or waiting for a usage limit to reset | the message waits in the run's `inbox/` until the model reads it |
| finished | the message continues the conversation, on the settings the run had, and the reply is printed |

On Claude Code and Codex this took about a second in our tests, 6 seconds at most. Antigravity has no input for
it: bitless lets the running command return, stops `agy` and resumes the conversation with the message, which took 2
to 4 seconds.

A run ends when the model has replied and nothing is left running. If it replies while a command it left running or a
sub-run still goes on, the run stays open, and the result comes to the model as its next message.

`kill "$(cat ~/.local/state/bitless/runs/<name>/lock)"` stops a run: the model, its commands, its sub-runs and its shell. Another message
continues the conversation. The model has what a stopped command had printed; a reply it was writing is kept on Claude
Code and dropped on Codex and Antigravity. A message that a stop or a failure left unread goes to the model with the
next one; the `bitless send` that sent it ends with an error.

## Options

| Option | |
|---|---|
| `--model`, `--effort` | passed to the CLI; on Claude the default model is Opus |
| `--limit N` | shows the model N tokens as its context limit; nothing enforces it |
| `--no-ctx` | the model does not manage its own context: no `ctx` command, and the prompt without its paragraph |
| `--no-context` | no instructions, skills or MCP server names in the first message |
| `--profile DIR` | your instructions and skills taken from DIR instead |
| `--sandbox FILE`, `--hide FILE` | macOS only: the shell under a [sandbox profile](#sandboxing-the-shell) |
| `--no-check-wait` | never wait for the check of a new CLI version: until it passes, run the last version that did (Claude Code, while it is installed) or the new one unchecked |
| `--max-limit-wait D` | wait out usage-limit resets up to `D` (e.g. `5h`, `24h`, `none`); default `0` (exit 3 at once) |
| `--vendor-session ID` | with `run`: go on with this conversation of the vendor's CLI instead of a new one |

Exit codes: 0 the task ended with a reply, or the message was read by a working run; 1 an error, a message
that a working run did not get to read, or `run` on a session that is already running; 2 the version check failed; 3 the plan's usage limit was reached (`bitless resume` goes on after the reset).

## Where it keeps its files

Everything is in `~/.local/state/bitless`; nothing is written to your project, except by the model itself.

| | |
|---|---|
| `runs/<name>/` | one run: its settings, log, messages and shell, and in `cmd/` each command (`N.sh`) with its full output (`N.out`) |
| `version-state-*.json`, `versioncheck/` | which CLI versions passed the version check, and what the checks did |
| `codex-models-*.json` | what Codex last said about its models |
| `agy/`, `mcp-*.lock` | two helper agents for Antigravity, locks for renewing MCP sign-ins |

A run that nothing has touched for 30 days is deleted and cannot be continued after that. The conversations themselves are
the vendors' own session files, under `~/.claude`, `~/.codex` and `~/.gemini`. The variable `FH_STATE` names another folder.

## bb, Zed and other clients

`bitless acp --vendor <claude|codex|agy> [options]` speaks the
[Agent Client Protocol](https://agentclientprotocol.com) on stdin and stdout. The run is the same as from a terminal, and
the client is only its face: live command output, thoughts, replies, context size (an estimate for the first moments
after `ctx restart`) and cost, a model and an effort picker, messages while the model works, stop, and the list of past
sessions with their history. A session's id is its name, so `bitless send` reaches a session opened in a client, and
runs started in a terminal are in the client's list. The models in the picker are the CLI's own list under the names it
gives them, so a new model shows up once the installed CLI knows it. The options are those below; they apply to every
session of that entry.

Sign in to each CLI on the machine first: `claude auth login`, `codex login` or `agy login`.

In [bb](https://getbb.app) bitless is a plugin:

    cd bb-plugin && npm install && bb plugin build . && bb plugin install "$PWD"

Then open Plugins → bitless, click the gear and put this in Agents, with the full path of `bitless`. Leave out the
vendors you do not use:

    [{"id": "claude-acp", "displayName": "bitless (Claude)", "command": "/path/to/bitless",
      "args": ["acp", "--vendor", "claude"], "env": {"FH_VENDOR": "claude"}},
     {"id": "codex-acp", "displayName": "bitless (Codex)", "command": "/path/to/bitless",
      "args": ["acp", "--vendor", "codex"], "env": {"FH_VENDOR": "codex"}},
     {"id": "antigravity-acp", "displayName": "bitless (Antigravity)", "command": "/path/to/bitless",
      "args": ["acp", "--vendor", "agy"], "env": {"FH_VENDOR": "agy"}}]

bb's own Custom agents take the same entries, but bb never forks a thread of theirs, and its side chat is a
fork. A provider's id is `acp-` and the entry's `id`, as with Custom agents, so threads of an entry that moves here go on. An id
can be in one of the two places only. For bb 0.52.0:

- **Forks and side chats:** also in the middle of a turn; Antigravity needs its CLI at 1.5.28 or later. The copy has the
  conversation up to its last finished step, after a `ctx restart` the edited one, and is told where the source's live
  output is; the source does not notice. It works in the same folder. Each vendor's CLI makes the copy. On Codex the first question to a copy reads
  nothing from the prompt cache, as Codex keeps a cache per thread; on the other two it does.
- **Plan usage:** bb's Provider usage card shows the plan's limits. bb runs `bitless usage --json` for it with the entry's
  `env`, which therefore names the vendor again. The limits are the vendor's own: Claude Code's `/usage`, Codex's `account/rateLimits/read` and `agy usage --json`, none of which calls a
  model. Codex also reports unused limit resets and their expiry. By bb's guide the plugin's dialect also lists bb's own tools behind `bb_search_tools` and `bb_call_tool`; a thread
  with a single bb tool showed no difference.
- **Thread titles and commit messages:** a thread's own agent writes its title, with the entry's login and, on Claude and
  Codex, the thread's model; Antigravity uses a fast Gemini, as its larger ones take about as long as bb waits, 8 seconds.
  bb names no thread to the plugin, which finds it by its first message. A commit message comes from the agent of the
  thread opened last. A title that comes after the 8 seconds is still set, though bb has then reported a failure.
  "Regenerate title" always gives another title; bb's own prompt has the model keep one that still fits. The
  answers come from `bitless ask`; Antigravity keeps a conversation of each.
- **Steps:** the commands between two messages are one closed row, also while they run. A client of `bitless acp` gets a
  short text with each command, which the model writes ("Checked which tests fail"): `bash` has one more argument there,
  `description`. In bb it is the step's name, and a click on it shows the command and its output. The plugin's own
  dialect in `host.ts` passes it on, as bb's ACP bridge drops it. For a command without one, bb goes by what it reads in
  it ("Explored 2 files"); `bb settings general summarizeShellCommands false` leaves "Ran 2 commands".
- **Second Claude login:** an entry like the first with another id and name, and `CLAUDE_CONFIG_DIR` set to the full
  path of that login's folder in its `env`. `"icon": "./icons/chevrons.svg"` tells it from the first in the model picker;
  an entry's `icon` is a file in `bb-plugin/icons` or the name of one of bb's icons.

In Zed, add this to `settings.json` (written from Zed's documentation, not tried yet):

    "agent_servers": {"bitless": {"type": "custom", "command": "/path/to/bitless", "args": ["acp", "--vendor", "claude"]}}

- The first prompt after a new version of a vendor's CLI waits for the version check, about a minute, unless
  `--no-check-wait` is given.
- bitless never asks before it runs a command, whatever permission mode the client shows. `--sandbox` and `--hide`
  are its limits; without them, Claude Code's auto mode can refuse a command, which the model is told.
- bb sends about 11 KB of its own instructions with the first prompt; they go into the system prompt. Its tools and the
  client's MCP servers are reached with `mcp`, like your own; under `--sandbox` only those that need no network.
  Clients that have the same session open share one list of them, that of the last prompt.
- bb's own Codex plugin reads the sign-in Codex stored and calls ChatGPT with it directly, for thread titles, commit
  messages, voice and plan usage (bb 0.52.0). To keep your sign-in to the vendors' CLIs, turn off the plugins
  `provider-codex` and `bb--provider-usage`; a bitless entry for Codex works without them.
- Stop, and closing the client, end the model's work, its commands and its sub-runs. A run started in a terminal goes on
  when the client closes, and the client's stop reaches it only while a prompt of the client's own is open.
- The shell stays, with its variables and the servers it started in the background: it ends when the session is closed or
  deleted, or an hour after the last prompt's work. A session opened again goes on from where it was.
- The prompt of a client with `--sandbox` or `--hide` waits while a run without the same rules works on the session.
- A session opened again in another folder, as bb does when a thread moves, goes on there from the next prompt: its
  conversation goes along, its shell starts anew and the servers it had in the background end. The new
  folder's instruction files are not sent. Under `--sandbox` or `--hide` a session keeps the folder it started in.
- Once a session is in another folder, by another client or a terminal, a client that still has it open in the
  old one gets its prompts refused until it opens the session again.
- Pictures are passed as file paths, which the model opens with `view`.

## Sandboxing the shell

On macOS the model's shell can run under `sandbox-exec`; Linux [has no such option](#linux). The vendor's CLI itself does
not, since it needs your sign-in and the network.

- `--sandbox rules.sb`: no network beyond this machine, a clean environment without your login profile, and your
  rules.
- `--hide rules.sb`: everything allowed, network included, except what your rules deny.

Both hide the other runs' folders. Neither hides anything else on disk unless your rules do. A session that ran under
rules takes nothing under other ones, also when you edit the rules file: start a new one then. To keep the
model out of a folder, deny reading and writing it, naming `file-read-data` as well as `file-read*`, since a rule that
names it outranks one that does not:

    (deny file-read* file-read-data file-write* (subpath "/Users/you/Documents"))

The tools each CLI keeps outside the shell, listed above, were tested against files the rules hide and could not read
them. What the first message takes from the folder (its instruction files and the files they name with `@`, its skills
and its MCP servers) is read under the profile too, so a hidden file is left out and a server is asked only with what
the shell could send it. Sub-runs keep their parent's profile, whichever vendor they run on, and start only in a folder
inside their parent's.

## Linux

Any distribution with bash, git and Python 3.9 or later will do. The offline checks pass on Ubuntu 26.04 and Debian 13, and all
three CLIs have done real tasks signed in, in an Ubuntu 26.04 container on arm64.
The vendors' own installers put the CLIs in `~/.local/bin`, which has to be on your `PATH`. Start a Docker container with
`--init`: without it, finished processes are never cleared away and bitless waits for them. What differs from macOS:

- **No `--sandbox` and `--hide`.** Both are refused at the start. To limit what the model can reach, run bitless in a
  container or as a user of its own.
- **Sign-ins to MCP servers** are files, `mcp-*.json` in `~/.local/state/bitless`, that only your user can read; they
  are not encrypted. On a machine without a desktop, `mcp login` prints the page's address and the `ssh -L` command
  that brings the answer back from the browser on your own machine.
- **Pictures** are scaled and converted with ImageMagick, vips or ffmpeg, the first that is there: `apt install
  imagemagick`. Without any, `view` still attaches a picture that is small enough (1568 px and 3.75 MB, on Antigravity
  10 KB) and names the package for one that is not; a picture that `image` made is kept in the format it came in.
  Antigravity's Gemini gets a large picture as HEIC only with `libheif-plugin-x265` installed too, else as a JPEG with
  less detail.
- **Short memory** is less than 10% of it available, or, by `/proc/pressure/memory`, some process waiting for memory
  in 10% of the last ten seconds; critical is less than 5%, or all of them waiting. It is the whole machine's, also in
  a container with a limit of its own.
- **Long texts.** One argument of a program holds at most 128 KB, so a longer task needs `--file`, a message to
  Antigravity or its edited context can have 128,000 bytes (190,000 on macOS), and `bitless ask` fails on a longer
  prompt.

## Checks

    /usr/bin/python3 check/checks.py                            # offline, no model calls
    /usr/bin/python3 check/versioncheck.py codex --check-only   # one real round trip, a few cents

On Linux the offline checks leave out what needs `sandbox-exec`. On macOS they fail in a checkout below a `.claude`
folder, which one of their sandbox profiles hides.
