import json

from cinema import nextup, rss


def test_films_watched_since_the_export_count_as_seen(monkeypatch, tmp_path):
    monkeypatch.setattr(nextup, "LIVE", tmp_path / "live.json")
    monkeypatch.setattr(nextup, "TELL", tmp_path / "tell.json")
    monkeypatch.setattr(nextup, "STATE", tmp_path / "last.json")
    monkeypatch.setitem(nextup._C, "rss", None)
    monkeypatch.setitem(nextup._C, "rss_t", 0.0)       # never asked yet (as the app empties it: nextup.report)
    monkeypatch.setattr(rss, "RSS_FILE", tmp_path / "none.csv")
    from cinema.acquire import autopilot
    monkeypatch.setattr(autopilot, "library", lambda force=False: {"watched": {7}})
    feed = [{"tmdb_id": 466, "media_type": "movie", "name": "Klute", "published": "Tue, 15 Dec 2026 17:35:08 +1300"},
            {"tmdb_id": 900, "media_type": "tv", "name": "Show", "published": ""}]
    monkeypatch.setattr(rss, "fetch", lambda user=None: feed)
    (tmp_path / "tell.json").write_text(json.dumps({"33431": {"overall": 3.5}}))
    assert nextup.live_seen() == {466, 33431, 7}
    # the feed only keeps the latest entries: a film that drops off it still counts
    monkeypatch.setattr(rss, "fetch", lambda user=None: [{**feed[0], "tmdb_id": 1381273, "name": "Paper Tiger"}])
    monkeypatch.setitem(nextup._C, "rss_t", 0.0)
    assert {466, 1381273} <= nextup.live_seen()
