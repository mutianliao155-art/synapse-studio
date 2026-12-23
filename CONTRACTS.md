# Synapse Studio v1.x Public Contracts

This document freezes the public interfaces of **Synapse Studio `v1.x`** (current release: `v1.2.1`). Within the `1.x` release line, breaking changes to these contracts are prohibited; additive fields/endpoints remain backward-compatible.

## 1. Storage & Ledger Contract (`config/station.json` + SQLite)

- **Station root layout**:
  - `config/station.json` (`version: 1`, `id`, `agents`, `retired`; optional `fallback_pools` mapping agent names to ordered backup lists since `v1.1.0`)
  - `data/tasks.sqlite` (SQLite WAL mode, tables `relay_tasks` and `station`)
  - `data/lock.sqlite` (exclusive write-lock sentinel held by active mutating sessions)
  - `data/deliveries/` (in-station delivery envelopes & verified artifacts)
  - `backups/` (consistent SQLite snapshot directories containing `station.json` and `tasks.sqlite` with zero SQLite sidecars)
  - `exports/` (audit & evidence-chain export bundles written via kernel-pinned directory identity)
  - `config/cli_allowlist.private.json` (optional local-only CLI allowlist; excluded from exports and Git)
- **Read-only guarantee**: Read-only operations (`list`, `status`, `discuss`, `subtasks`, `resume`, `workflow-list`, `workflow-apply --dry-run`, `health`, MCP read tools/resources) must not acquire `lock.sqlite` and must not create or mutate SQLite WAL/SHM files on a closed station.

## 2. CLI Contract (`cli.py` / `synapse-cli`)

- **Global flags**: `--station <dir>` (or `SYNAPSE_STATION_DIR`), `--brief`.
- **Frozen subcommands (15)**:
  - Read-only: `list`, `status`, `discuss`, `subtasks`, `resume`, `workflow-list`, `health`
  - MCP: `mcp-server`, `mcp-config`, `mcp-install`
  - Workflows: `workflow-apply` (supports `--dry-run`; writes draft plan only, never auto-dispatches or resets running tasks)
  - Audit & maintenance: `audit-export` (`--format markdown|json`), `compact` (requires `--confirm`, blocks on running tasks or busy WAL checkpoint)
  - Relay writes: `handoff`, `recover` (requires `--confirm`)
  - Additive `v1.1.0` cross-entry commands (coexist with live Studio): `create` (`--spec`), `plan-set` (`--plan-file`, `--dry-run`), `roundtable` (`--participants`, `--script`), `brief` (read-only complete takeover brief), `takeover` (live hot-takeover emitting full takeover brief)
  - Additive `v1.2.0` opt-in Git Worktree isolation commands: `worktree-list`, `worktree-create`, `worktree-merge` (`--no-ff` with automatic `git merge --abort` on conflict), `worktree-remove`
- **Output & error contract**:
  - Default `stdout`: JSON (except `mcp-server` which serves Stdio JSON-RPC 2.0).
  - With `--brief`: commands that supply a human-readable `brief` (or `list` task rows) print compact text; commands without a text brief (`mcp-config`, `mcp-install`, or unmatched `resume`) fall back to JSON on `stdout`.
  - Errors: runtime/business errors print `{"error": "..."}` JSON to `stderr` with exit code `1`; CLI argument syntax errors print standard `argparse` diagnostics to `stderr` with exit code `2`.

## 3. MCP Server Contract (`mcp_server.py`)

- **Transport & Protocol**: Stdio JSON-RPC 2.0, `protocolVersion: "2024-11-05"`, `serverInfo: {"name": "synapse-studio", "version": "1.2.1"}`.
- **Exposed Tools (7)**:
  - Read: `list_tasks`, `get_task`, `get_discussion`, `get_subtasks`
  - Draft/Receipt writes (behind human gates): `append_discussion`, `submit_receipt`, `apply_workflow_template`
- **Resources & Templates**:
  - Static (5): `synapse://station/summary`, `synapse://tasks/pending_approval`, `synapse://tasks/active`, `synapse://workflows/catalog`, `synapse://station/health`
  - Templates (2): `synapse://task/{task_id}/brief`, `synapse://task/{task_id}/audit`
- **Prompts (2)**: `handoff_brief`, `readonly_review`
- **Human-Approval Boundary (`FORBIDDEN_TOOLS`, 16 frozen)**:
  - `approve_plan`, `authorize`, `merge`, `merge_strict`, `abort`, `abort_plan`, `pause_plan`, `recover`, `dispatch`, `set_plan`, `delete`, `exec`, `shell`, `compact_ledger`, `export_audit`, `switch_station`.
  - None of these tools may ever be exposed via `tools/list` or executed via `tools/call`.

## 4. Local HTTP / SSE Cockpit Contract (`studio.py` / `synapse-studio`)

- **Binding**: Loopback `127.0.0.1` ephemeral port only, protected by per-session random `X-Session` token, strict `Host` check, and `Origin` verification on `POST /api`.
- **Endpoints**:
  - `GET /`, `/studio.css`, `/studio.js`, `/discover.js`, `/logo.svg`
  - `POST /api` (JSON action dispatch with monotonic `version` conflict guard)
  - `GET /api/events` (Server-Sent Events real-time stream with `?session=<token>` query param or `X-Session` header auth and bounded subscriber slots)

## 5. Security & Human-in-the-Loop Invariants

- Zero external runtime dependencies (Python 3.10+ stdlib + SQLite + vanilla DOM/SVG).
- Human approval is mandatory before plan execution (`approve_plan` with `plan_sha256` TOCTOU check), final completion (`merge` with on-disk evidence re-verification), recovery (`recover --confirm`), and ledger compaction (`compact --confirm`).
- `merge` updates only the local SQLite ledger and never runs `git merge` or `git push`.
