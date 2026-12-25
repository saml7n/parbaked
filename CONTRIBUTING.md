# Contributing to parbaked

parbaked is currently developed by **Sam Leighton** and a fleet of AI-agent
collaborators (see [AGENTS.md](AGENTS.md) for the multi-agent topology).
External PRs are reviewed but **not solicited** — please open an issue first
to discuss any non-trivial change.

This page exists so external contributors (and the GitHub community-health
bots that scan for it) have a documented contribution stance.

## Filing an issue

- **Bug reports / feature requests:** open a [GitHub Issue](https://github.com/saml7n/parbaked/issues/new/choose).
  Use the issue templates where available — they prompt for the
  reproduction details we need.
- **Security vulnerabilities:** do NOT open a public issue. Follow the
  private reporting flow in [SECURITY.md](SECURITY.md) (and the mirror
  at [`/.well-known/security.txt`](src/parbaked/_static/.well-known/security.txt)).

## Pull request policy

parbaked applies a strict drive-by-PR policy. The precedent here is
[#786 (SafeSkill)](https://github.com/saml7n/parbaked/pull/786) — an
unsolicited "marketing" PR opened by an external contributor with no
prior tracking issue. We closed it politely; this stance now applies
to all unsolicited PRs:

- **Non-trivial PRs require a tracking issue first.** Open the issue,
  let a maintainer triage it, and only start coding once the change is
  agreed. PRs without a referenced issue will be closed with a pointer
  back to this page.
- **Drive-by PRs (cosmetic edits, dependency bumps, "added X")** without a
  tracking issue will be closed politely. This isn't a judgment on the
  contributor — it's a queue-management policy. parbaked is intentionally
  small-surface and the maintainer's review budget is the bottleneck.
- **Bot PRs from trusted sources** (Dependabot, CodeQL) are exempt — those
  aren't drive-by marketing.

## Dev setup

```bash
git clone https://github.com/saml7n/parbaked.git
cd parbaked
uv sync
uv run pytest tests/ -q
```

## Test + lint requirements

Before opening a PR, the following must pass locally:

```bash
uv run pytest tests/ -q   # zero regressions
uv run ruff check .       # lint must be clean
uv run ruff format --check .  # format must be clean
```

Type hints are required on every new public function. The codebase uses
modern Python 3.11+ syntax (`X | None`, not `Optional[X]`).

## Commit conventions

- Conventional-commit-style subjects (`feat:`, `fix:`, `chore:`, `docs:`,
  `refactor:`, `test:`) are preferred but not enforced.
- Reference the issue number in either the subject or the body.

### No `Co-Authored-By:` trailer on agent commits

parbaked-specific: **automated agent commits must not include a
`Co-Authored-By:` trailer.** The project's release classifier rejects
commits that carry the agent-authored marker, and the multi-agent
topology (see [AGENTS.md](AGENTS.md)) means most commits are agent-
authored anyway — annotating each one adds noise without signal.

Human contributors using `git commit --signoff` is fine.

### Cutting a release tag

After explicit maintainer approval for a version, use the **cut-release** GitHub
Actions workflow (`.github/workflows/cut-release.yml`) via
**Actions -> cut-release -> Run workflow** with the unprefixed `X.Y.Z` version
string (for example `1.5.0`). It checks out `main` with full history, validates the
four-file and `server.json` lockstep, runs the full test suite, and creates and pushes
the annotated `vX.Y.Z` Git tag (tag-only; it does not trigger package publication).
Local annotated tag pushes (`git tag -a vX.Y.Z -m ... && git push origin vX.Y.Z`)
remain supported.

## Further reading

- **[README.md](README.md)** — what parbaked is and how to use it.
- **[AGENTS.md](AGENTS.md)** — the multi-agent dev topology
  (DEV / TESTER / PM Claude alongside Devin).
- **[docs/data-format-guarantees.md](docs/data-format-guarantees.md)** —
  the public API + data-format stability contract. PRs that touch these
  surfaces need a CHANGELOG migration recipe.
- **Pre-stable regression process** — every `X.Y.0` stable cut runs an
  exhaustive 6-phase / 10-task regression suite before tagging. See
  the project memory for the framework details; PR reviewers will
  reference it when the change touches kernel surfaces.
- **[CHANGELOG.d/](CHANGELOG.d/README.md)** — add a per-PR fragment instead of
  editing `CHANGELOG.md`. The fragments are assembled into the changelog at
  release time.

## Code of Conduct

This project follows the [Contributor Covenant 2.1](CODE_OF_CONDUCT.md).
Reports to `sam.leighton1@gmail.com`.
