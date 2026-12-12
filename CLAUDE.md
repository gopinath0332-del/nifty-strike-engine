# CLAUDE.md

All project guidance for AI agents lives in AGENTS.md (shared with other agent tools). Keep it there, not here.

@AGENTS.md

## Claude Code specifics
- Project permissions and guardrails are in `.claude/settings.json` (secrets and `deploy/` are denied, and so are git commit and push). Put personal overrides in `.claude/settings.local.json`, which is git-ignored.
- Use `venv/bin/python` for every Python command so the project's dependencies are used.
