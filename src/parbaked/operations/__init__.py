"""Cross-surface operations (#228).

The three entry surfaces parbaked exposes — HTTP routes, the typer CLI,
and the MCP server — all share certain operations: scaffolding a
project, deploying to fly, listing users, and so on. Pre-#228 each
surface either re-implemented the operation, or one surface shelled out
to another (the canonical case being ``mcp.tool_deploy`` invoking
``subprocess.run(["parbaked", "deploy"])``).

Functions in this package are the single Python-API home for those
cross-surface operations. Conventions:

- Inputs are passed explicitly as kwargs (config, session, etc.); the
  functions never read module-level state.
- Outputs are structured (a dataclass, ``TypedDict``, ``Path``, or
  primitive) — never printed, logged, or returned via exit codes.
- Failures raise plain exceptions; the calling surface translates them
  to ``typer.Exit`` / FastAPI ``HTTPException`` / MCP ``{"ok": False}``
  dicts as appropriate.
- No imports of typer / FastAPI / mcp inside ``operations/`` — the
  package must remain framework-agnostic so any surface can call it.

Auth-domain orchestration is split (#427):

- **Cross-surface** flows (``approve_user``, ``reject_user``,
  ``request_password_reset``, ``admin_signin_request``) live HERE in
  ``operations/`` so the layer is applied consistently with the
  read-side (``list_users``, ``email_status``, …).
- **HTTP-only** flows (``signup_user``, ``authenticate_user``,
  ``delete_user``, ``request_email_change``, ``complete_email_change``)
  stay in :mod:`parbaked.auth.service` — only the route layer consumes
  them and they carry HTTP-specific signal shapes
  (BackgroundTasks-friendly callable returns, etc.).

:mod:`parbaked.auth.service` keeps a re-export shim
(``from parbaked.operations.users import approve_user, ...``) for
backwards source-compat — code written against the pre-#427 service
API still resolves.
"""
