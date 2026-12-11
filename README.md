# Cobalt · `cobalt`

```
 ██████╗ ██████╗ ██████╗  █████╗ ██╗     ████████╗
██╔════╝██╔═══██╗██╔══██╗██╔══██╗██║     ╚══██╔══╝
██║     ██║   ██║██████╔╝███████║██║        ██║
██║     ██║   ██║██╔══██╗██╔══██║██║        ██║
╚██████╗╚██████╔╝██████╔╝██║  ██║███████╗   ██║
 ╚═════╝ ╚═════╝ ╚═════╝ ╚═╝  ╚═╝╚══════╝   ╚═╝
```

An autonomous coding agent for the terminal, in the style of Claude Code, written in Python.
It reads your project, edits files while showing a colored diff, runs commands and checks its own work,
always with your confirmation `[y/n/auto]`.

It works with **Ollama** (local models, native API at `http://localhost:11434`) and with any
**OpenAI-compatible** API: OpenAI, Groq, Google Gemini, OpenRouter, DeepSeek or your own endpoint.
It can be extended with **MCP servers** (stdio, Streamable HTTP and SSE) and **skills** (`SKILL.md`), and it has
**memory**: it remembers facts between sessions and you can resume conversations.

## Install with a single link

The same link works on every system. It needs Python 3.9 or newer; on Windows, if Python is missing, the installer offers to install it with winget.

```powershell
# Windows (PowerShell)
irm https://raw.githubusercontent.com/juanipro1979/cobalt-code/main/install | iex
```

```sh
# macOS / Linux / WSL
curl -fsSL https://raw.githubusercontent.com/juanipro1979/cobalt-code/main/install | sh
```

Open a new terminal and type `cobalt` in any folder. Run the same command again to update.

With Node you can also use `npx cobalt-code`, or `npm i -g cobalt-code` to get the `cobalt` command.
Note: `npx cobalt` runs a different npm package, not this one.

The installer:

- creates an isolated virtual environment in `~/.cobalt/venv`;
- puts the `cobalt` command on your PATH;
- creates the global configuration: `~/.cobalt/.env`, `~/.cobalt/mcp.json` and `~/.cobalt/skills/` with two example skills.

### Install from source

```bash
git clone https://github.com/juanipro1979/cobalt-code
cd cobalt-code
```

| | Windows (PowerShell) | Linux / macOS / WSL |
| --- | --- | --- |
| Install | `powershell -ExecutionPolicy Bypass -File .\install.ps1` (or double-click `install.bat`) | `sh install.sh` |
| Editable install (to hack on Cobalt) | `.\install.ps1 -Dev` | `sh install.sh --dev` |
| Uninstall | `.\install.ps1 -Uninstall` | `sh install.sh --uninstall` |

Manual alternative: `pipx install .` or `pip install .`

## Configuration

Edit `~/.cobalt/.env` (global) or a `.env` in the project folder, which takes priority.
Every option is explained in [`env.example`](cobalt_code/resources/env.example), which is copied to `~/.cobalt/.env` the first time.

```ini
COBALT_PROVIDER=                  # empty = auto · ollama | openai | groq | gemini | openrouter | deepseek | custom
COBALT_MODEL=                     # empty = the one you picked with /model, or the recommended one
COBALT_EFFORT=                    # empty = the one you picked with /effort · auto | none | low | medium | high | xhigh
OLLAMA_HOST=http://localhost:11434
GROQ_API_KEY=gsk_...
GEMINI_API_KEY=...
```

You do not have to write model names by hand: type `/model` inside Cobalt and pick one from the list.
Your choice is saved and used the next time you start Cobalt.

If `COBALT_PROVIDER` is empty, Cobalt uses the provider you picked last; otherwise Ollama if it is running,
otherwise the first provider that has an API key.
The quickest free keys to get are from [Google AI Studio](https://aistudio.google.com/apikey) and [Groq](https://console.groq.com/keys).

### Recommended Ollama models

The agent needs models with **tool calling**:

```bash
ollama pull qwen2.5-coder:7b     # good balance (8 GB of RAM/VRAM)
ollama pull qwen2.5-coder:14b    # more accurate
ollama pull qwen3:8b             # alternative
ollama pull llama3.1:8b
```

If you do not set a model, Cobalt picks an installed one automatically (it prefers `qwen2.5-coder`).

## Usage

```bash
cobalt                                   # interactive mode in the current folder
cobalt "add tests to utils.py"           # start with a message
cobalt -p "explain this project"         # answer and exit (non-interactive)
cobalt -c                                # resume the latest conversation in this folder
cobalt --resume                          # pick a saved conversation
cobalt --provider groq -m llama-3.3-70b-versatile
cobalt --effort high                     # think harder (auto, none, low, medium, high, xhigh)
cobalt -y                                # approve everything automatically (careful)
cobalt -C path/to/project
```

### Picking a model

Type `/model` (or `/models`) and a list of every model your provider offers opens:

```
 Select a model · Google Gemini  41
 ❯ flash
 ❯ ● gemini-2.5-flash                current
     gemini-2.5-flash-lite
     gemini-3-flash-preview
 ↑↓ move   type filter   Enter select   Esc cancel
```

- `↑` / `↓` move, `PgUp` / `PgDn` jump, and typing filters the list.
- `Enter` selects; `Esc` cancels. If nothing matches, `Enter` uses what you typed as the model name.
- Models that cannot chat (embeddings, audio, images…) are hidden; `/models all` shows them too.
- `/provider` opens the same kind of list for providers, then the model list of the provider you chose.
- `/model <name>` and `/provider <name> [model]` still work if you prefer typing.

### Picking the effort

Type `/effort` to choose how hard the model thinks before it answers:

| Level | What it does |
| --- | --- |
| `auto` | Sends nothing: the model uses its own default (the default) |
| `none` | No extra thinking: fastest and cheapest |
| `low` / `medium` / `high` | More thinking: better on hard tasks, but slower and more tokens |
| `xhigh` | Maximum thinking, only on some models (others get `high`) |

- `/effort high` sets it directly, and `cobalt --effort high` sets it for one run.
- The level you pick is saved for your next sessions, and the bottom bar shows the current one.
- Cobalt sends it the way each provider expects: `reasoning_effort` for OpenAI, Gemini, Groq and DeepSeek,
  `reasoning` for OpenRouter, and `think` for Ollama.
- If a model does not support the level you chose, Cobalt tries the closest one (or the model's default)
  and tells you once. Models that cannot think at all simply ignore it.

### Commands inside a session

| Command | What it does |
| --- | --- |
| `/help` | Help |
| `/model [name]` | Pick a model from the list, or set one by name |
| `/models [filter \| all]` | Same picker, pre-filtered; `all` also shows non-chat models |
| `/provider [name] [model]` | Pick a provider (then a model) without losing the conversation |
| `/effort [level]` | Pick how hard the model thinks: `auto`, `none`, `low`, `medium`, `high`, `xhigh` |
| `/memory` | Show the memory; `/memory add <text>`, `/memory global <text>`, `/memory forget P1` |
| `/resume [n\|id]` | Pick a saved conversation from a list, or resume one by number or id |
| `/skills [reload]` | List (or reload) the installed skills |
| `/<skill> [arguments]` | Run a skill, for example `/commit` or `/review src/api.py` |
| `/mcp [tools \| reload]` | Status of the MCP servers, their tools, or reconnect |
| `/auto` | Turn automatic approval on or off |
| `/undo` | Undo the last file change Cobalt made |
| `/clear` | Start a new conversation |
| `/config` | Show configuration, endpoint and loaded files |
| `/exit` | Quit |
| `#text` | Save `text` to this project's memory |
| `!command` | Run a command in your shell; its output is passed to the model |

Keys: `Alt+Enter` new line · `↑/↓` history · `Tab` complete · `Ctrl+C` cancel · `Ctrl+D` quit.

### Confirmations

Before editing or creating a file or running a command, Cobalt shows the diff (or the command) and asks:

```
Apply this change? [y/n/auto] ›
```

- `y`: apply this action.
- `n`: reject it; you can tell it what to do instead.
- `auto`: approve this one and every following one in the session (`/auto` turns it off).

Actions on paths outside the project folder always ask for confirmation, even in auto mode.

## Memory

- **Memories**: the model saves durable facts with `remember` (it asks you first) and deletes them with
  `forget`. You can type `#text` to save something about the project, or use `/memory`,
  `/memory global <text>` and `/memory forget P1`.
- They are stored in `~/.cobalt/memory/` as Markdown you can edit by hand: `global.md` for all your
  projects and one file per project in `projects/`. They are added to the model's context at the start.
- **Conversations**: every conversation is saved automatically in `~/.cobalt/sessions/`. `cobalt -c` resumes
  the latest one in the folder; `cobalt --resume` or `/resume` lets you pick one. `COBALT_SESSIONS=0` turns saving off.

## Agent tools

| Tool | Description |
| --- | --- |
| `list_dir` | Folder tree, skipping `.git`, `node_modules`, `__pycache__` and virtual environments |
| `read_file` | Reads files by line range, with line numbers |
| `edit_file` | Finds and replaces an exact block, shows a colored diff and asks for confirmation |
| `write_file` | Creates new files (or replaces a whole one with `overwrite`) |
| `run_command` | Runs commands in PowerShell (Windows) or bash (Linux/macOS), with live output and a timeout |
| `grep_search` | Searches text or a regex in the whole project, with a glob filter |
| `use_skill` | Loads a skill's full instructions when the task matches |
| `remember` / `forget` | Saves or deletes a memory (asks for confirmation) |
| `mcp__<server>__<tool>` | Every tool of your connected MCP servers |

## MCP servers

Cobalt is an [MCP](https://modelcontextprotocol.io) client: it connects external servers and gives their
tools to the model. It uses the same `mcpServers` format as Claude Desktop and Claude Code, so you can
copy configurations as they are.

| File | Scope |
| --- | --- |
| `~/.cobalt/mcp.json` | Global (all your projects) |
| `.mcp.json` or `.cobalt/mcp.json` in the project | That project only (Cobalt asks you to trust it the first time and whenever the file changes) |

```json
{
  "mcpServers": {
    "filesystem": { "command": "npx", "args": ["-y", "@modelcontextprotocol/server-filesystem", "."] },
    "fetch":      { "command": "uvx", "args": ["mcp-server-fetch"], "autoApprove": ["fetch"] },
    "github": {
      "type": "http",
      "url": "https://api.githubcopilot.com/mcp/",
      "headers": { "Authorization": "Bearer ${GITHUB_TOKEN}" }
    }
  }
}
```

| Field | Purpose |
| --- | --- |
| `command`, `args`, `env`, `cwd` | Local stdio server (Cobalt starts and stops it) |
| `type: "http"` + `url` + `headers` | Remote Streamable HTTP server |
| `type: "sse"` + `url` + `headers` | Remote server with the classic SSE transport |
| `autoApprove` | `true`, or a list of tools that never ask for confirmation |
| `timeout` / `startupTimeout` | Maximum seconds per call / to connect (120 / 60) |
| `disabled: true` | Keeps it configured but turned off |

`${VARIABLE}` is replaced with environment variables (including the ones in your `.env`). Servers connect
in the background on startup; local server logs go to `~/.cobalt/logs/`.
Every MCP tool call shows its arguments and asks `[y/n/auto]`, unless the tool is in `autoApprove`.
`cobalt --no-mcp` starts without servers. OAuth authentication is not supported: use headers with tokens.

## Skills

A skill is a folder with a `SKILL.md`: instructions for one kind of task, plus optional supporting files
(scripts, templates, references). Same format as Claude skills.

```markdown
---
name: commit
description: Write a good commit message and commit. Use it when the user asks to commit.
---

# Commit with a good message
1. Check `git diff --staged` ...
User instructions: $ARGUMENTS
```

- **Automatic**: the model only sees each skill's name and description; when the task matches,
  it calls `use_skill` and only then loads the full instructions (no wasted context).
- **Manual**: type `/<name> [arguments]`, for example `/review src/api.py`. `$ARGUMENTS` is
  replaced with what you type.
- **Where they are found**: `~/.cobalt/skills/` (global), the folders in `COBALT_SKILLS_PATH` and the
  project's `.cobalt/skills/` (the project's wins on a name clash). A single `.md` file also works.
- To reuse your Claude Code skills: `COBALT_SKILLS_PATH=~/.claude/skills` in your `.env`.

Two examples ship with Cobalt: `commit` and `review` (in [`cobalt_code/resources/skills/`](cobalt_code/resources/skills/)).

## Per-project instructions

If the folder has a `COBALT.md` (or `AGENTS.md` / `CLAUDE.md`), Cobalt reads it at the start and follows
those instructions (conventions, how to run the tests, etc.).

## Layout

```
install            # single-link installer (sh and PowerShell at the same time)
install.sh         # installer for Linux / macOS / WSL
install.ps1        # installer for Windows (install.bat opens it with a double-click)
package.json       # npm package (npx cobalt-code)
bin/cobalt.js      # npm launcher: prepares a Python environment and runs Cobalt
cobalt_code/
├── cli.py         # cobalt command: arguments, interactive prompt, /commands
├── agent.py       # model ↔ tools loop and system prompt
├── llm.py         # native Ollama + OpenAI-compatible clients (streaming and tool calls)
├── picker.py      # interactive list picker for /model, /provider, /effort and /resume
├── tools.py       # list_dir, read_file, edit_file, write_file, run_command, grep_search
├── mcp.py         # MCP client: stdio, Streamable HTTP and SSE
├── skills.py      # skill loading (SKILL.md) and use_skill
├── memory.py      # memory and saved conversations
├── firstrun.py    # creates ~/.cobalt the first time
├── ui.py          # blue theme, banner, markdown, diffs, spinner and confirmations
├── config.py      # .env, providers, settings, effort levels and the saved /model and /effort choices
└── resources/     # env.example, mcp.example.json and example skills (copied to ~/.cobalt)
```
