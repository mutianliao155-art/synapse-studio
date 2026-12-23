# Synapse Studio (v1.3.0)

[中文说明](README.md) | **English** | [Public Contracts](CONTRACTS.md)

A lightweight, local-first, zero-dependency multi-Agent task ledger, built-in MCP server, and controlled dispatch workbench. Built purely on the Python 3.10+ standard library and SQLite, it provides a durable state machine, checkpoint handoffs, controlled dispatch, verified result collection, workflow templates, and audit evidence-chain exports (never calls LLMs directly or runs `git merge`).

## Quick Start

- **Requirements**: Python 3.10+ (with SQLite) and a modern browser. No admin rights, API keys, third-party packages, or background daemons required.
- **1-Minute Isolated Demo** (temporary directory, zero side effects):
  ```bash
  python -B -E -S -X utf8 demo.py
  ```
- **Launch directly**: Double-click `Start.cmd` on Windows, or run `python -B -E -S -X utf8 studio.py`. The server binds only to an ephemeral `127.0.0.1` port with a random session token. Do not expose or share the launch URL.
- **Standard Python package (`pyproject.toml`, zero runtime dependencies)**:
  ```bash
  pip install .
  synapse-studio        # Launch local cockpit
  synapse-cli --help    # CLI & MCP entry point
  synapse-demo          # Run 1-minute demo
  ```
- **Standalone install / Portable ZIP**: Double-click `Install.cmd` or run `python -B -E -S -X utf8 install.py "target-new-directory"`; or build a deterministic portable ZIP + SHA-256 checksum via `python -B -E -S -X utf8 build_release.py --out-dir dist`.

## Core Features

1. **Demo Mode & Isolated Multi-Station Storage**
   - Try the workbench immediately with **Demo Mode** (temporary directory with sample agents and tasks, cleaned up on exit), or create/open isolated local station directories.
   - Includes `minimal`, `personal`, and `office` member templates, config import/export, and consistent SQLite snapshot backup/restore to new directories.
2. **Read-Only Environment & Agent Discovery (`discovery.py`)**
   - Both the UI and `python -B -E -S -X utf8 discovery.py` share the same read-only metadata probe.
   - Scans only `SYNAPSE_AGENT_DIRS`, `PATH`, and common local installation paths (allowing verified local symlinks/junctions such as nvm, Scoop, and WinGet while blocking UNC shares and mapped network drives). Never executes candidate binaries, makes network requests, or reads credentials. Candidates are registered as `manual` members only after explicit user confirmation.
3. **Standard Adapters & Verified Result Collection (`adapters.py`)**
   - Supports `mock`, `manual`, `file`, and `cli` adapters with a unique `dispatch_id` envelope recorded on active runs.
   - The `file` adapter writes `<dispatch_id>.task.json` into `data/deliveries/`. Collecting results via the UI or `action="collect"` reads `<dispatch_id>.result.json` (or pasted JSON) and strictly validates `task_id`, `dispatch_id`, path boundaries, and state transitions—rejecting stale receipts and path traversal.
   - **Verifiable Artifacts & Merge Gate (`evidence.py`)**: Result payloads support structured `artifacts` (`{path, kind, sha256}`, backward-compatible with plain strings) and `test_receipt` (`command`, `exit_code`, `passed`, `failed`, `report_path`, `report_sha256`, `finished_at`). Collection hashes local in-workspace files and rejects failing or stale test receipts; `merge` re-verifies every registered artifact and test report on disk, blocking completion on missing or tampered files, and supports `require_evidence=True` with audited `override_reason`.
4. **Controlled External CLI Runner (Disabled by Default)**
   - `cli` stays disabled unless the host explicitly configures a runner or provides a local private `config/cli_allowlist.private.json`.
   - Enforces explicit per-agent allowlists with absolute local executable paths and `argv` arrays, runs with `shell=False`, passes task JSON via `stdin`, and supports timeout termination. Non-zero exits, invalid JSON, or mismatched `dispatch_id` receipts safely transition the task back to `paused` with no automatic retry or merge. `*.private.json` files are excluded from exports and Git.
   - Passes a minimal safe environment by default; for tools that need extra variables (e.g., Node-based CLIs on Windows), explicitly add `"env_passthrough": ["APPDATA", "LOCALAPPDATA", "PROGRAMDATA"]` to the allowlist entry. Pausing a task or quitting Studio actively terminates running background CLI subprocesses, and re-dispatching the same task is blocked until the previous process has exited.
   - **Ready-to-use CLI bridge templates**: See `examples/cli_bridge.py` and `examples/cli_allowlist.example.json` to wire **Codex**, **Claude Code**, **Gemini CLI**, or custom executables into `config/cli_allowlist.private.json` (with `--dry-run` smoke testing, automatic `--artifact` `sha256` hashing, and `--test-cmd` / `--report-path` verifiable `test_receipt` generation).
5. **Cross-Entry Relay CLI (`cli.py`)**
   - Lets any external Agent or script inspect, resume, hand off, and recover tasks cleanly (pass `--station <dir>` or set `SYNAPSE_STATION_DIR`, add `--brief` for a one-line summary):
     ```bash
     python -B -E -S -X utf8 cli.py --station "station-dir" list
     python -B -E -S -X utf8 cli.py --station "station-dir" --brief resume "keyword or task ID"
     python -B -E -S -X utf8 cli.py --station "station-dir" status <task_id>
     python -B -E -S -X utf8 cli.py --station "station-dir" discuss <task_id>
     python -B -E -S -X utf8 cli.py --station "station-dir" subtasks <parent_id>
     python -B -E -S -X utf8 cli.py --station "station-dir" handoff <task_id> --from A --to B --reason "handoff reason"
     python -B -E -S -X utf8 cli.py --station "station-dir" recover <task_id> --to B --reason "offline recovery" --confirm
     ```
   - `list`, `status` (supports unique ID prefix), `resume`, `discuss`, and `subtasks` open the ledger strictly read-only without acquiring `lock.sqlite` (backed by SQLite WAL and `busy_timeout=5000`), so they **work concurrently even while Studio or a subtask DAG is running**.
   - Mutating commands (`handoff`, `recover`) require the exclusive write lock; close Studio before running them.
6. **Multi-Agent Roundtable & Controlled DAG Auto-Dispatch (`roundtable.py`, `scheduler.py`)**
   - Supports structured multi-round discussions (`propose`, `critique`, `revise`, `approve`) with per-call random-nonce untrusted-data framing against prompt injection, unanimous convergence checks, round caps, and mid-run cancellation.
   - Validates subtask DAG plans (cycle/self-dependency detection, depth/subtask caps, active assignee checks) and enforces single-click human approval with `plan_sha256` TOCTOU protection; once approved, `DagDispatcher` dispatches ready subtasks with bounded concurrency (default `max_concurrent=2`), auto-verifies and merges completed subtasks, trips a circuit breaker (`paused`) on any failure, terminates running subprocesses on `abort_plan`, and advances the parent task to `awaiting_user` once all subtasks merge.
7. **Built-in Stdio MCP Server, Real-Time SSE Cockpit & Workflow Templates (`mcp_server.py`, `workflows.py`)**
   - Exposes a zero-dependency Stdio MCP server (`cli.py --station <dir> mcp-server`) with 7 read/draft tools, 5 resources, 2 resource templates, and 2 prompts while strictly prohibiting all 16 human-approval and maintenance actions in `FORBIDDEN_TOOLS`; includes safe dry-run/backup `cli.py mcp-install`.
   - Includes `/api/events` SSE live updates, pending-approval focus with tiered alerts, inline SVG DAG visualization, and 3 built-in workflow templates (`dev-review-signoff`, `parallel-audit`, `roundtable-plan`) that always produce a `draft` DAG behind human approval.
8. **Audit Timeline, Evidence-Chain Export, Health Self-Check & Confirmed Compaction (`audit.py`)**
   - Provides `audit-export` (Markdown/JSON with kernel-pinned `exports/` publish against TOCTOU), strictly read-only `health` (SQLite integrity, evidence re-verification, full sidecar-free backup audit), and human-confirmed `compact --confirm` (with WAL checkpoint busy gate).

## Public Contracts & Stability

- Starting with `v1.0.0`, the SQLite schema, CLI subcommands, MCP surface, and local HTTP/SSE contracts are frozen for the `1.x` series. See [CONTRACTS.md](CONTRACTS.md).

## Testing & Verification

- **Unit tests**:
  ```bash
  python -B -E -S -X utf8 -m unittest discover -v
  ```
- **Optional Chrome E2E acceptance** (requires Playwright for Python and Chrome/Chromium; optionally set `SYNAPSE_CHROME_EXE`):
  ```bash
  python -B -X utf8 ui_checks.py
  ```

## Security Notes

- Station data is stored as plaintext JSON/SQLite for trusted single-user local workflows; it does not provide multi-tenant isolation.
- Confirming completion (`merge`) updates only the local task ledger and never runs `git merge` or `git push`.

## License

[MIT](LICENSE)
