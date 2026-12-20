# Claude Code setup for this repo

How Claude Code is fenced in and checked here, and the few things that live outside the repo.
Based on Anthropic's "Rethinking Claude Code best practices" (Dec 2026): steering moved to the model,
approving to auto mode, saying no to deny rules, checking to hooks, CI and a fresh reviewer.

## What is in the repo

| File | Job | Applies to |
|---|---|---|
| `CLAUDE.md` | Only what Claude can't see from the code, plus the test command | Every session, every thread |
| `.claude/settings.json` `permissions.deny` | Hard "no": reading `.env`/`data/raw`, editing the catalog, the gates (settings, preflight, hook guard, `.github/`), throwing away uncommitted work, force pushes, merges | Local sessions and `claude --cloud` (not Project threads) |
| `.claude/settings.json` hooks | Pre-edit block list, post-edit syntax check, Stop hook = `scripts/preflight.py --stop-hook` | Same as above |
| `scripts/preflight.py` | Tests + secret/catalog scan. Stop-hook mode skips the tests when nothing changed since the last pass, and gives up after 3 failed tries with a visible warning | Hook, CI, by hand |
| `.claude/skills/verify/SKILL.md` | How to really run the app to check a change, in a fresh clone and on the PC | Every session (`/verify`) |
| `.github/workflows/check.yml` | Runs preflight on every PR, with the secret scan over everything the branch adds | Every PR, whoever wrote it |
| `.github/CODEOWNERS` | The gate files and the risky acquisition paths | Needs branch protection to bite |
| `REVIEW.md` | What a serious bug means here, for Claude's reviewer | `/code-review`, Code Review |

Project threads in the cloud don't load `.claude/settings.json`, so for them CI and the review are the
real gate, and the project instructions carry the plain-sentence version of the rules.

## On the PC (outside the repo)

Native Windows has no Claude Code sandbox, so deny rules and auto mode are the guard there.

1. Run `/permissions` in the repo folder and remove old "don't ask again" allow rules, especially anything
   like `Bash(git push *)` or `Bash(rm *)`: a specific allow rule skips the auto mode classifier.
2. Add to your own `~/.claude/settings.json` (replace the placeholder paths with your library folders):

```json
{
  "permissions": {
    "deny": [
      "Read(~/.ssh/**)",
      "Read(~/.claude.json)",
      "Bash(rm *<LIBRARY_FOLDER>*)",
      "Bash(rmdir *<LIBRARY_FOLDER>*)",
      "Bash(del *<LIBRARY_FOLDER>*)"
    ]
  },
  "autoMode": {
    "environment": [
      "$defaults",
      "Source control: the filmandmm account on GitHub.",
      "Local services on this PC are trusted: the film app on 127.0.0.1:8765, Plex on 127.0.0.1:32400, Prowlarr on 127.0.0.1:9696."
    ],
    "allow": [
      "$defaults",
      "Read-only calls to the local film app, Plex and Prowlarr are fine, and so are the app's dry-run and audit commands (plex-add --dry-run, plex-check, plex-audit, doctor)."
    ],
    "soft_deny": [
      "$defaults",
      "Deleting, moving or renaming anything in the Plex library folders needs my explicit ask.",
      "Stopping or restarting the film app server, its scheduled tasks or the watchdog needs my explicit ask.",
      "Starting a second copy of the film app server in the repo folder needs my explicit ask."
    ],
    "hard_deny": [
      "$defaults",
      "Never print or send the contents of .env, Plex tokens, tracker passkeys or TorBox keys anywhere.",
      "Never sign up for, or send a request to, a paid API or service."
    ]
  }
}
```

3. Start Claude Code from the repo root (deny rules and hooks are only read from the folder you start in),
   then check `/permissions` and `/hooks` show them.
4. Run `/doctor prompt-audit` after each model upgrade to find instructions the model no longer needs.

## On GitHub

The repo is public, so branch rules are free. On `main`: require a pull request, require the `preflight`
status check (pinned to GitHub Actions), require resolved conversations and an up-to-date branch, include
administrators. You work alone, so skip the required approval; CODEOWNERS still shows you which PRs touch
the gates.

For a Claude reviewer on every PR, run `/install-github-app` locally and pick the review workflow, or run
`/code-review` on a branch before merging.
