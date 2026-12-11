# CC Desk

**A local web cockpit for [Claude Code](https://docs.anthropic.com/en/docs/claude-code)**: browse and resume sessions, approve tool permissions from your phone, run multi-step agent pipelines, and measure agents with evals. Built with the Python standard library only. Nothing to install, nothing to build.

> 🇻🇳 Vietnamese version: [README.vi.md](README.vi.md)

## Why

Claude Code is a terminal tool. I wanted to keep agents working while I was away from the laptop. That meant approving permissions from a phone, getting notified when a long build or a sub-agent finishes, and seeing where tokens actually go. CC Desk wraps the official `claude` CLI and adds the missing pieces. It doesn't replace the CLI.

## Features

**Session UI**
- Lists every Claude Code session from `~/.claude/projects`, with full-text search. Click one to resume it (`--resume`).
- Streams tokens, tool calls (✓/✗) and thinking blocks live. Includes `/` command and `@` file autocomplete.
- File viewer for Markdown with Mermaid, HTML/SVG (sandboxed), spreadsheets, PDFs, images and code. It reloads automatically when Claude edits the file.
- Shows the remaining 5-hour and weekly plan quota, read from `rate_limit_event`.

**Permissions, from anywhere**
- Uses `--permission-prompt-tool stdio`. Each `can_use_tool` request appears as a card showing the exact command or diff, with Allow, Always allow and Deny buttons.
- An installable PWA with Web Push (VAPID and RFC 8291 encryption, implemented in stdlib plus `cryptography`). You can approve from your phone.
- Remote access is PIN-protected. The server binds to `127.0.0.1` and should be exposed only behind an auth proxy such as Cloudflare Access.

**Agent orchestration (MCP server)**
CC Desk is itself an MCP server (`ccdesk`), so a Claude session can drive other agents:
- `worker_start / worker_wait / worker_reply / worker_finish`: a lead Claude session delegates coding to a cheaper worker agent (Kiro CLI). It reviews the diff, sends fixes back, and can isolate parallel workers in git worktrees.
- `watch_start / watch_list / watch_stop`: background watchers for CI builds, deploys or long agent runs. On completion they push a notification and wake the waiting session, so the agent stops polling and burning tokens.
- `pipeline_start / pipeline_decide`: declarative multi-step pipelines in JSON, for example plan → human gate → code → independent review → human gate → commit/MR. They support retry loops, conditional steps and approval gates.
- `trace / usage_report`: per-step token and latency breakdown of a session, plus tips on where context is being wasted.

**Guardrails**
- A policy layer (`sandbox.py`) checks worker commands before approval. It blocks network calls to non-allowlisted hosts and shell writes outside the assigned directory. The file viewer refuses to serve secrets (`.env`, `*.pem`, keys, `~/.ssh`).
- Pipelines draft MR descriptions and review requests, but never send them. A human always does that.

**Evals**
- `evals.py` runs the worker agent on 10 fixed coding cases, such as an off-by-one bug, money rounding, timezone handling, a thread-safe counter and scope discipline. It grades each case automatically, then compares runs on pass rate, tokens and turns. Use it to check whether a prompt, model or skill change actually helped.

**Extras**
- Text-to-speech, speech-to-text and AI-generated slide videos through pluggable providers: Gemini, any OpenAI-compatible endpoint, or ElevenLabs.
- Optional local meeting recorder and transcriber built on whisper.cpp.

## Quick start

```bash
git clone https://github.com/devnpdat/cc-desk && cd cc-desk
python3 app.py   # opens http://myclaudecode.localhost:8765
```

Run it from a terminal where `claude` already works. CC Desk calls the same CLI, so it uses your existing login. Change the port with `CCDESK_PORT=9000`. Optional AI providers are configured with the ⚙ button. See [docs/CONFIG.md](docs/CONFIG.md).

## Architecture

```
app.py        HTTP server, session history, claude subprocess (stream-json), MCP server
pipeline.py   pipeline engine (steps, gates, retries, run state on disk)
extras.py     today view, background watchers, quick tasks, weekly self-review
evals.py      eval runner + grader          tracing.py   token/latency tracing
sandbox.py    worker command policy         webpush.py   Web Push (VAPID)
providers.py  TTS/STT/LLM providers         index.html   the whole UI (no framework)
```

More detail: [ARCHITECTURE](docs/ARCHITECTURE.md) · [PIPELINES](docs/PIPELINES.md) · [CONFIG](docs/CONFIG.md). These docs are in Vietnamese.

## Tests

```bash
python3 -m unittest discover -s tests
```

Integration tests use stdlib `unittest` only, covering the app, pipelines, evals, sandbox, push, tracing and UI checks.

## Contributing

Contributions are welcome. Open an issue to discuss an idea or report a bug, or send a pull request. Please keep the "stdlib only" rule and run the tests before submitting.

## Status

This is a personal tool I use every day on macOS. Expect rough edges.

## License

[MIT](LICENSE) © Nguyen Phu Dat
