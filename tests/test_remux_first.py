"""No compressed copies while a disc copy can be had (jobs.remux_first). Made-up releases only."""
import pytest

from cinema.acquire import jobs, release, sources
from cinema.acquire.settings import AcquireSettings

FILM = {"title": "Film", "year": 1990, "alt": [], "lang": "en"}
ENCODE = "Film.1990.UHD.BluRay.2160p.DD.5.1.DV.HDR.x265-BHDStudio"
REMUX = "Film.1990.1080p.BluRay.REMUX.AVC.FLAC.2.0-NOBODY"


def c(title, gb, seeders=5, **k):
    return {"title": title, "size": int(gb * 1e9), "seeders": seeders, "magnet": "m:" + title, "hash": None, **k}


def best(monkeypatch, cands, compact=True, cap=None, film=FILM):
    monkeypatch.setattr(sources, "search_all", lambda *a, **k: ([dict(x) for x in cands], {}))
    s = AcquireSettings(torbox_key="", min_seeders=0)
    out, _ = jobs.find_candidates(s, film, log=lambda m: None, compact=compact, cap_gb=cap)
    assert len(out) == len(cands)                       # nothing is dropped, only reordered
    return out[0]["title"]


@pytest.mark.parametrize("compact", [True, False])
def test_a_disc_copy_beats_a_4k_encode_from_a_top_group(monkeypatch, compact):
    assert best(monkeypatch, [c(ENCODE, 14, 10), c(REMUX, 28, 2)], compact) == REMUX


def test_a_big_disc_copy_still_beats_an_encode(monkeypatch):
    big = "Film.1990.2160p.UHD.BluRay.REMUX.DV.HDR.HEVC.FLAC.2.0-ATELiER"
    assert best(monkeypatch, [c(ENCODE, 14, 10), c(big, 84, 16)]) == big


@pytest.mark.parametrize("bad", [
    c(REMUX, 28, 0),                                                            # nobody shares it
    c("Film.1990.1080p.BluRay.REMUX.AVC.Dub.MVO-NOBODY", 28, 9),                # a dub pack
    c("Another.Film.1990.1080p.BluRay.REMUX.AVC.FLAC.2.0-NOBODY", 28, 9),       # another film
])
def test_a_disc_copy_you_would_not_want_does_not_jump_the_line(bad):
    enc = c(ENCODE, 14, 10)
    got = jobs.remux_first([{**x, **release.parse(x["title"]), "title": x["title"], "format": f, "score": 1.0}
                            for x, f in ((enc, "bluray"), (bad, "remux"))], FILM)
    assert got[0]["title"] == ENCODE


def test_a_directors_cut_encode_still_beats_a_disc_copy_of_the_shorter_film(monkeypatch):
    cut = "Film.1990.Directors.Cut.1080p.BluRay.x264-GROUP"
    assert best(monkeypatch, [c(REMUX, 28, 5), c(cut, 12, 9)]) == cut


def test_only_an_encode_exists(monkeypatch):
    assert best(monkeypatch, [c(ENCODE, 14, 10)]) == ENCODE
