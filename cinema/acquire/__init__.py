"""Add to Plex: find the best release of a film, send it to TorBox, download it into the Plex folder, rescan Plex.

Pipeline (one background job per film, see ``jobs.py``):

  TMDB id -> title/year/IMDb id -> already in Plex? -> search every configured source in parallel
  -> rank releases (remux, resolution, trusted groups, seeders, TorBox-cached) -> add best to TorBox
  -> wait until TorBox has it -> download the video (+ subtitles) to <PLEX_MOVIES_DIR>/<Title (Year) {tmdb-id}>/
  -> ask Plex to scan that folder.

Every key and token is read from ``.env`` (git-ignored). Nothing secret is ever written to the repository.
"""
