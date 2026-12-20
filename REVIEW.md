# Review instructions

This is a single-user app on the owner's Windows PC. It downloads films into the owner's Plex library and
recommends what to watch. The repository is public.

Failure in this repo means one of these. Each is always Important:

1. A secret or personal detail becomes public: an API key, token, passkey, tracker URL with a key in it,
   the owner's name, handle, email, hostname or tailnet address in code, tests, docs or a commit.
2. A film on the Plex drive is deleted, overwritten or truncated by mistake, or a copy fills the drive past
   the free-space floor. Only a finished, verified upgrade may replace an existing copy.
3. The release picker breaks one of the owner's rules: a non-HDR/DV copy chosen over an HDR/DV one,
   WEB-DL over Blu-ray when a Blu-ray exists, a size cap ignored without asking the owner, or the file renamed
   away from its real release name.
4. Recommendations break a hard exclusion: a film the owner has already seen (outside Rewatch), animation or
   kids' films, Indian films (one named exception), or modern Marvel/DC superhero films.
5. An API endpoint that changes state stops checking same-origin or the optional token. The app is reached
   from the owner's phone over Tailscale.

- A claim about behavior needs a file and a line as evidence.
- If a bug is part of a pattern, say so, so every case gets fixed.
- When `cinema/acquire/jobs.py`, `http.py` or `selfheal.py` changes, check resume after a restart, the
  disk-space claim, and what happens to the old copy when an upgrade fails half way.
- When `release.py` or `config/release_prefs.json` changes, check the owner's reference releases still rank
  on top (the tests in `tests/test_acquire.py` hold them).
- Skip `catalog/*.json.gz`, generated files, and anything `scripts/preflight.py` already checks (tests,
  syntax, the secret scan).
- Style and naming are a Nit. Report five of those at most.
