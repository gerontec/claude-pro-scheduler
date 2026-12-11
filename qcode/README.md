# qcode – terminal coding agent for the local Qwen4

A small Rust CLI (one file, `src/main.rs`) that talks to the llama.cpp server on the dell
(`http://192.168.5.23:8082/v1`, OpenAI-compatible, streaming, tool calling). `QCODE_URL` or `-u` override it.

- Tools: `read_file`, `write_file`, `edit_file`, `list_dir`, `run_shell` (120 s timeout).
  Auto mode is the default; `--ask` or `/yes` asks y/N before every change.
- Esc while a turn runs cancels it: the answer being streamed (the connection is closed, so the server stops),
  a running shell command, the remaining tool calls. The conversation stays, including what was already
  written, and qcode waits for the next command. Arrow keys are not mistaken for Esc.
- MCP client (Streamable HTTP and stdio) from `~/.config/qcode/mcp.json` (same format as Claude Code's `mcpServers`).
  Per server: `exclude_tools` hides tools, `"instructions": false` keeps the server's own instructions out of the
  system prompt (e.g. a knowledge base that says "ask me first"), so the model answers from its own knowledge first.
- Auto-compaction of the conversation at 75 % of the server's context (`--compact-at`, `--no-compact`, `/compact`).
- Read-only web access through `webread.py` (allow-list, logged in `wagodb.llm_web_access`).
- The prompt shows the English topic under which the last turn is indexed in the request log
  `wagodb.llm_openhandlog` (see `../llm-openhandlog`), e.g. `[Weather] ❯`; `/topic NAME` corrects it.

REPL commands: `/help /clear /compact /yes /think /mcp /topic [new topic] /exit`. With a prompt as argument,
qcode runs that one task and exits.

## Build

Build on the dell, then copy the binary to the notebook (it needs at most GLIBC 2.39):

```bash
cargo build --release
scp target/release/qcode notebook:~/.local/bin/qcode.new && ssh notebook 'mv ~/.local/bin/qcode.new ~/.local/bin/qcode'
```

Copy to `qcode.new` and rename: copying onto a running binary fails with "Text file busy".
