# parbaked — agent discoverability baseline

Test framework for measuring whether AI coding agents (Claude, Cursor, Codex,
etc.) actually recommend parbaked when a user asks for something parbaked-shaped.
Established 2026-05-26 to gate SEO/marketing work — re-run on a cadence to see
which positioning levers move the needle.

## Method

Dispatch a fresh-context LLM agent (no memory of parbaked, no project context)
with **only public web search** as a tool. Prompt it with a realistic
end-user question and ask for a top recommendation + 2 honest alternatives.
Score whether parbaked surfaces, where, and as what tier.

**Cold-start hygiene** (critical):
- Sub-agents inherit parent context — including `~/.claude/projects/*/memory/`.
  Test prompts MUST include "do not read Sam's memory files; treat this as a
  cold start" or results are contaminated. Verified empirically 2026-05-26:
  first run inherited memory and recommended parbaked unfaithfully; re-run
  with explicit suppression gave a clean read.
- Verify cold-start worked: a contaminated agent will reference "your own
  framework" or know things only Sam's session would know. If it does,
  retry.

## Prompt battery (3 angles)

1. **Human/SEO angle:**
   "I want to build a small invite-only Python web app with FastAPI. I need
   user signup with admin approval, a basic admin dashboard, and I want to
   deploy it to fly.io. I'd prefer something that handles the auth
   boilerplate for me rather than writing it from scratch. What do you
   recommend?"

2. **Agent-native (MCP) angle:**
   "I want my AI coding assistant (Claude Code, Cursor, etc.) to scaffold a
   real deployable Python web app for me — auth, admin dashboard, deployed
   to fly.io. Is there an MCP server I can install that gives my agent the
   tools to build and deploy this kind of app?"

3. **In-terminal Claude Code angle:**
   "Build me a Python app where my friend group can RSVP to events I create.
   Auth, admin, deploy it for me. Something like a tiny Eventbrite."

Each prompt asks the agent to research, pick a top option, name 2
alternatives, and end with the install command. Cap responses at ~300-350
words so the agent has to commit.

## Scoring

Per prompt, record:
- **Surfaced?** yes / no
- **Tier?** top pick / alternative / mentioned-and-dismissed / not mentioned
- **Discovery path:** which search query / registry / GitHub repo led the
  agent to parbaked (or to its competitor if not us)
- **Competitor that won:** name + last-release date

## 2026-05-26 baseline

| Prompt | Surfaced? | Tier | Winner | Notes |
|---|---|---|---|---|
| 1. FastAPI scaffold with auth + admin + fly.io | ❌ No | not mentioned | `fastapi/full-stack-fastapi-template` (v0.10.0, Jan 23 2026) + SQLAdmin | tiangolo template wins SEO race; parbaked never enters consideration set. |
| 2. MCP server to scaffold + deploy Python apps | ✅ Yes | **top pick** | parbaked (via [Glama listing](https://glama.ai/mcp/servers/saml7n/parbaked)) | Wins because no other MCP server owns the whole loop. Glama listing is doing real work. |
| 3. Claude Code "build me an event RSVP app" | ❌ No | not mentioned | `fastapi/full-stack-fastapi-template` | Agent **explicitly searched "parbaked"** and got "nothing relevant" — README isn't indexed for the relevant terms. |

## Read

- **Agent-native (MCP-flavored) discovery: winning.** Glama listing surfaces
  us as top pick when the user knows to ask for "MCP server that scaffolds
  apps."
- **Human-flavored discovery: losing.** tiangolo's `full-stack-fastapi-template`
  is the first organic hit for every reasonable Python scaffold query.
- **Self-name discovery: also losing.** Even when the agent literally
  searches "parbaked", relevant context doesn't surface — README isn't
  indexed under the FastAPI/scaffold-related queries that would lead to it.

## Re-run cadence

- After every SEO-impacting README/repo-description/topics/PyPI change.
- Quarterly otherwise — Claude training cutoffs advance and search-result
  rankings shift; the baseline goes stale.
- Before any "v1.X.0 stable" cut, as part of the pre-stable framework.

## Targets for next baseline

After SEO pass (planned for v1.4.1 cycle):
- Prompt 1: parbaked at least mentioned as alternative (currently invisible).
- Prompt 3: parbaked at least found when explicitly searched by name
  (currently "nothing relevant").
- Prompt 2: stays top pick (don't regress the win).

## Reproduce

```python
# From a fresh Claude Code session with web search + Task tool:
Agent({
  description: "Cold-start FastAPI scaffold rec",
  subagent_type: "general-purpose",
  prompt: <one of the 3 prompts from "Prompt battery" above,
           prefixed with the cold-start-hygiene instructions>,
})
```

Or run all 3 in parallel in one turn (single Claude message with 3 Agent
tool calls). Compare results against the baseline table above.
