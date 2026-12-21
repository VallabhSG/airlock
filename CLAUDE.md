# Airlock

A safety layer between AI agents and a CRM. Personal portfolio project. Start with `docs/DESIGN.md` and `docs/adr/`.

## Rules for every session in this repo

- **Every subagent runs on Opus.** Pass `model: "opus"` on each Agent call, including research, review and one-off helpers. The persona briefs in `.claude/agents/` (builder, adversary, coach) already set it.
- The orchestrator session owns git. Agents do not commit or push. No `Co-Authored-By: Claude` or "Generated with Claude Code" lines.
- **This repo goes to Vallabh's personal GitHub only: `github.com/VallabhSG`.** The VallabhSG name, email and credential helper are set in this repo's local config. The machine's active `gh` login is a different account, so never run `gh auth switch` and never change global git or gh settings. Any `gh` command for this repo runs with `GH_TOKEN=$(gh auth token --user VallabhSG)` in front of it; check `git remote -v` shows `github.com/VallabhSG/` before every push. Nothing from other work goes into this repo.
- `HANDOFF.md` and `private/` are gitignored and stay that way. Builder and Adversary do not read them.
- Ask Vallabh before any push, deploy, account creation or call to a real CRM. Local runs are fine.
- Vallabh must be able to explain every line, so build one slice at a time and end each slice with the three files to read first.
- **Review (Vallabh's choice, 2026-12-20): an independent local review replaces the hosted automated reviewer used on the first pull requests.** Its hosted credits ran out and a fallback route failed, so each pull request gets a review by a fresh agent on Opus that is given the code and the diff, not the orchestrator's conclusions, and changes nothing. The orchestrator weighs every finding (fix, adjust or decline with a reason), records the review and its outcome on the pull request, and asks Vallabh before merging.
- **Migrations are append-only.** Never edit a file in `airlock/migrations/` once it is on `main`; put each schema change in a new numbered file. `migrate` refuses to run if an applied file has changed.
