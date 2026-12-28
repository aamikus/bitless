# Setting up bitless

These steps are for the coding agent that a person asked to set up bitless. They also work by hand.

You are done when `bitless` runs from a new terminal and has answered once through a CLI the person is signed in to.

## Rules

- Leave signing in to the person. Never ask for a password, token or API key, and do not read the CLIs' credential files.
- Do not use `sudo`, replace an existing file or change a shell profile without asking first.
- Do not work around a failed test. Show its report and stop.
- bitless needs the network, the CLI's sign-in and write access to `~/.local`. If your own shell is sandboxed, ask to run
  these commands outside the sandbox.

## 1. Look at what is there

```sh
uname -s; git --version
/usr/bin/python3 --version || python3 --version
command -v claude codex agy bitless
```

bitless needs macOS or Linux, bash, git, Python 3.9 or newer and at least one of the CLIs below. On macOS it uses
`/usr/bin/python3`, which comes with Apple's command line tools: if it is missing, the person runs `xcode-select --install`.


| `--vendor` | Subscription | CLI | Signed in? | The person signs in with |
|---|---|---|---|---|
| `claude` | Claude | [Claude Code](https://code.claude.com/docs/en/setup) | `claude auth status` | `claude auth login` |
| `codex` | ChatGPT | [Codex](https://github.com/openai/codex) | `codex login status` | `codex login` |
| `agy` | Google | [Antigravity](https://antigravity.google/docs/cli) | `agy models` | `agy login` |

- **None is installed:** ask which subscription the person has and install that CLI as its page says.
- **None is signed in** (`agy models` lists models only when it is)**:** give the person the command from the last column to run in their own terminal, and wait.
- **`bitless` is already there:** update it and go to step 3:
  `git -C "$(dirname "$(realpath "$(command -v bitless)")")" pull --ff-only`

## 2. Install

```sh
git clone https://github.com/aamikus/bitless ~/.local/share/bitless
mkdir -p ~/.local/bin
ln -s ~/.local/share/bitless/bitless ~/.local/bin/bitless
mkdir -p ~/.agents/skills
ln -s ~/.local/share/bitless/skills/bitless ~/.agents/skills/bitless
```

There is nothing to build and no package to install. The folder has to stay where it is, as the command and
the skill are links into it. The skill tells the model in every bitless session, and Codex on its own, how to start more sessions.

If `command -v bitless` finds nothing, `~/.local/bin` is not on the `PATH`. Offer to add it to the person's shell profile.

On Linux, bitless scales pictures with ImageMagick, vips or ffmpeg. If none is there, tell the person that
`apt install imagemagick`, or their system's equivalent, adds it. In a Docker container, start the container with `--init`.

## 3. Test

Run this for each CLI that is signed in and that the person wants to use, here for Claude:

```sh
dir=$(mktemp -d) && echo "bitless works" > "$dir/test.txt"
bitless run --vendor claude --session setup-claude --dir "$dir" "Reply with the contents of test.txt, nothing else."
```

It should print `bitless works`. The first run on a CLI also tests bitless with that CLI's version, so give the command five
minutes. It uses a little of the person's plan.

| Exit code | What to do |
|---|---|
| 1 with "not signed in" | give the person the command it names, then run the test again |
| 2 | bitless does not work with this version of the CLI: show the report and stop |
| 3 | the plan's usage limit is reached: say when it resets |

## 4. Ask where they want to use it

- **From an agent like you:** "have Codex review this with bitless" already works in Codex. For Claude Code, link
  `~/.local/share/bitless/skills/bitless` into `~/.claude/skills`; other agents have a folder of their own for skills.
- **In an editor or another app that speaks ACP:** its agent command is `bitless acp --vendor claude`, with the full path of
  `bitless`. [Examples](reference.md#bb-zed-and-other-clients).
- **In bb:** [install the plugin](reference.md#bb-zed-and-other-clients).
- **In the terminal:** nothing more to do.

## 5. Tell the person

- which CLIs passed the test, and anything that is still open;
- how to start a session, with a CLI that passed, and write to it from a second terminal or after it has replied:

  ```sh
  bitless run --vendor claude --session fix-tests --dir ~/code/app "Make the failing tests pass."
  bitless send --session fix-tests "Leave the snapshots alone."
  ```

- that the model runs commands with their permissions and never asks first, and that Ctrl+C stops it;
- how to update: `git -C ~/.local/share/bitless pull`;
- how to remove it: delete `~/.local/bin/bitless`, `~/.local/share/bitless`, the links to its skill in
  `~/.agents/skills` and `~/.claude/skills`, and `~/.local/state/bitless`, which holds the sessions' logs.

Everything else is in the [reference](reference.md).
