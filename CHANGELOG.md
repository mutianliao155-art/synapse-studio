# Changelog

## v0.1.1 (2026-12-22)

### Fixed
- **Read-only CLI concurrency while Studio is open (P1)**: `Station(..., inspect_only=True)` no longer acquires the exclusive `lock.sqlite` write lock, allowing `cli.py list`, `status`, and `resume` to run concurrently while Studio holds the station open.
- **Non-blocking UI & async CLI dispatch (P1)**: Switched `studio.py` server from single-threaded `HTTPServer` to `ThreadingHTTPServer` with an internal `RLock`, and moved configured `SubprocessRunner` CLI dispatches to a background daemon thread so slow CLIs never freeze the UI API.
- **`cli.py status` prefix matching (P3)**: Added unique ID prefix resolution consistent with `resume`.
- **Version bump on error (P3)**: `Studio.run` now increments `version` only after a mutation succeeds (or when a failed dispatch actually transitions task state to `paused`).
- **Minimal CLI environment & quote blocking (P3)**: `SubprocessRunner` now passes only a minimal safe environment allowlist (with optional `env_passthrough`) instead of inheriting all of `os.environ`, and rejects double quotes (`"`) in `.cmd`/`.bat` allowlist arguments.

### Changed
- Clarified product positioning in `README.md` / `README.en.md` as a local-first multi-Agent task ledger and controlled dispatch workbench, and documented write-lock rules for `handoff`/`recover`.

## v0.1.0 (2026-12-22)
- Initial standalone open-source release under the MIT license.
- Isolated multi-station storage, demo mode, backup/restore, and config import/export.
- Read-only Windows environment & Agent discovery (supporting verified local symlinks/junctions while blocking UNC and mapped drives).
- Standard `dispatch_id` adapter envelopes, verified result collection (`file` & JSON), UI modal, and Chrome E2E acceptance.
- Opt-in controlled external CLI runner (`config/cli_allowlist.private.json`) and cross-entry relay CLI (`cli.py`).
- Bilingual README and GitHub Actions CI (`windows-latest` & `ubuntu-latest`).
