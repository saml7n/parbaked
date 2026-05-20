# parbaked — guide for AI agents

You're an agent (Claude Code, Cursor, Codex, Aider, …) opening this repository. This file orients you to the parbaked source code.

If you're an end-user building an app *with* parbaked, the guide you want is [AGENTS.md](./AGENTS.md). The 30-second pitch is in [README.md](./README.md).

## What this repo is

parbaked is an opinionated, kernel-style FastAPI scaffold for invite-only Python apps. It ships a CLI (`parbaked …`) and an MCP server (`parbaked mcp`) so AI agents can scaffold, dev, and deploy projects without learning the framework first.

## If you're contributing

- **Tests:** `uv run pytest`. Full suite is ~30s.
- **Lint:** `uv run ruff check`.
- **Commits:** do NOT add `Co-Authored-By` trailers. The repo's classifier rejects them.
- **Branch protection:** PRs to `main` need passing tests; merging strictly requires the branch to be up to date with main.
- **Releases:** alphas only in autonomous loops. Stable releases need explicit owner approval.
- **Post-releases (`.postN`):** branch off the parent stable tag, NEVER off main. Main has moved past the tag.
- **Backlog:** GitHub issues, milestones `v1.4.0` and `v1.5.0`.

## Load-bearing opinions (don't relax without explicit owner sign-off)

- Single-instance, SQLite, signup-with-admin-approval — permanent design opinions, not v1 limitations.
- No OAuth login providers, no plugin/extension architecture, no multi-instance support. `parbaked eject` is the upgrade path when apps outgrow parbaked.
- The `EmailTransport` protocol is the documented escape hatch for non-default email. There is no plugin registry by design.

## When in doubt

Read [AGENTS.md](./AGENTS.md) for the framework's full mental model and the "what parbaked isn't" section.
