---
name: parbaked
description: Scaffold, extend, and verify invite-only Python hobby apps and small private tools with Parbaked, FastAPI, and SQLite. Use when a project needs admin-approved signup, SQLite models, API routes, durable jobs, or Parbaked's CLI and MCP tools.
---

# Build a Parbaked app

Use Parbaked v1.5.0 for a small, known audience when one app instance and SQLite are enough. Choose another stack for open self-service signup, multiple app instances, or a required PostgreSQL backend. If a project already has `parbaked.toml`, extend it rather than scaffolding over it.

## Scaffold and run

Install [uv](https://docs.astral.sh/uv/getting-started/installation/) and use Python 3.11 or later. From the parent directory:

```sh
uvx parbaked==1.5.0 new myapp
cd myapp
uv add 'parbaked[mcp]==1.5.0'
uv run parbaked dev
```

The v1.5.0 scaffolder still pins an older runtime. Update the project pin with `uv add` as shown before using v1.5.0 features.

Open `http://localhost:8000/` for the starter and `http://localhost:8000/auth/admin` for admin. With the default local password flow, use the admin password shown in the terminal. Ordinary signups cannot sign in until approved; for a pre-approved signup link, use `uv run parbaked users invite` and share the link privately.

## Extend the scaffold

1. Keep settings in `parbaked.toml` and declare dependencies in `pyproject.toml`. The kernel builds the FastAPI app; do not add a separate `main.py` to wire up the scaffold.
2. Define SQLModel tables in `models.py`, not in route files. For per-user data, link to `users.id` rather than modifying the kernel's users table, and scope queries to the signed-in user.
3. Put a module-level `router = APIRouter()` in a file under `routes/`. For example, `routes/notes.py` with `@router.get("/")` handles `GET /notes/`. Use Python identifiers for route filenames, import models with `from models import Note`, and use `Depends(current_user)` and `Depends(get_session)` from the public Parbaked API for authenticated database routes.
4. For durable background work, register a job function with `parbaked.queue.register` and submit it with `parbaked.queue.enqueue`. Make side effects safe to retry. Inspect the queue with `uv run parbaked jobs list`.

## Use MCP when available

Use this skill with Claude Code, Cursor, Codex, Devin, or any coding agent. In any MCP-compatible client, configure a stdio server with command `uvx` and arguments `["parbaked==1.5.0", "mcp"]`, or use the repository's `.mcp.json` if your client supports that format. Keep `uvx` on PATH. If you use the bundled plugin format, Claude Code v2.1.337+ can install both components with `/plugin install saml7n/parbaked`.

The `scaffold` tool creates a project under the server's working directory. For project tools such as `add_route`, `add_model`, and `doctor`, start the MCP session from the project root; changing directories in a separate shell does not change the server's working directory. Use the CLI from the project root if MCP is unavailable.

## Verify and hand off

- From the project root, run `uv run parbaked doctor` (add `--json` for structured output) and inspect any reported failures or warnings.
- Check local boot and `GET /health`. Verify that a normal test signup is blocked before approval and can sign in afterward. Test that private routes require auth and that two users cannot access each other's data.
- Use `uv run parbaked eject --standalone` when the app needs to run without Parbaked. Read the generated `parbaked-export/MANIFEST.md` and verify the exported FastAPI entrypoint and data before switching over.

For detailed contracts, see the [v1.5.0 agent guide](https://github.com/saml7n/parbaked/blob/v1.5.0/AGENTS.md) and [data format guarantees](https://github.com/saml7n/parbaked/blob/v1.5.0/docs/data-format-guarantees.md).
