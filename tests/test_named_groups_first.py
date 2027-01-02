"""The groups the owner named (CiNEPHiLES, then FraMeSToR and EPSiLON) go first whatever the size. Sizes and seeders are
the ones Hardware (1990) had on 2027-01-01, when a 22 GB re-encode went ahead of a 63 GB CiNEPHiLES remux."""
import pytest

from cinema.acquire import jobs, release, sources
from cinema.acquire.settings import AcquireSettings

FILM = {"title": "Hardware", "year": 1990, "alt": [], "lang": "en"}
CINE = "Hardware 1990 2160p UHD BluRay REMUX HDR HEVC FLAC 2 0-CiNEPHiLES"
ENCODE = "Hardware 1990 UHD BluRay 2160p HDR10 HEVC DTS-HD MA 5.1 x265-E"
OTHER_4K = "Hardware 1990 2160p AUS UHD Blu-ray Remux HDR HEVC DTS-HD MA 5 1-g0bbles"
FRA_HD = "Hardware 1990 Remastered BluRay 1080p DTS-HD MA 5 1 AVC REMUX-FraMeSToR"
FRA_DV = "Hardware 1990 UHD BluRay 2160p DTS-HD MA 5 1 DV HEVC REMUX-FraMeSToR"


def c(title, gb, seeders=10, **k):
    return {"title": title, "size": int(gb * 1e9), "seeders": seeders, "magnet": "m:" + title, "hash": None, **k}


def order(monkeypatch, cands, **kw):
    monkeypatch.setattr(sources, "search_all", lambda *a, **k: ([dict(x) for x in cands], {}))
    out, _ = jobs.find_candidates(AcquireSettings(torbox_key="", min_seeders=0), FILM, log=lambda m: None, **kw)
    assert len(out) == len(cands)                       # nothing is dropped, only reordered
    return [x["title"] for x in out]


ALL = [c(ENCODE, 22.6, 9, cached=True), c(CINE, 63.2, 16), c(OTHER_4K, 63.5, 17, cached=True), c(FRA_HD, 27.2, 16)]


@pytest.mark.parametrize("compact", [True, False])
def test_cinephiles_comes_first_for_a_film_you_add(monkeypatch, compact):
    assert order(monkeypatch, ALL, compact=compact, by_hand=True)[0] == CINE


def test_cinephiles_goes_ahead_of_framestor_even_with_dolby_vision(monkeypatch):
    assert order(monkeypatch, [c(FRA_DV, 62, 90), c(CINE, 63.2, 5)], by_hand=True) == [CINE, FRA_DV]


def test_autopilot_keeps_to_sensible_sizes_but_still_takes_a_named_group_first(monkeypatch):
    other = "Hardware 1990 1080p BluRay REMUX AVC DTS-HD MA 5 1-TRiToN"
    got = order(monkeypatch, [*ALL, c(other, 25.8, 900, cached=True)], compact=True)
    assert got[0] == FRA_HD and got.index(CINE) > 0


def test_a_named_groups_1080p_disc_beats_encodes_but_not_a_4k_disc():
    score = lambda *x: release.rank(list(x))
    dv_encode = c("Hardware 1990 UHD BluRay 2160p DTS-HD MA 5 1 DV HDR x265-DON", 30)
    assert release.hdr_first(score(dv_encode, c(FRA_HD, 27.2)))[0]["title"] == FRA_HD
    small_4k = c(OTHER_4K, 40)
    assert [x["title"] for x in release.hdr_first(score(c(FRA_HD, 27.2), small_4k))] == [OTHER_4K, FRA_HD]


@pytest.mark.parametrize("bad", [
    c(CINE, 63.2, 0),                                                               # nobody shares it
    c(CINE.replace("REMUX ", "") + " x265", 20),                                    # not a disc copy
    c(CINE.replace("2160p", "Upscaled 2160p"), 63.2),                               # an upscale
])
def test_a_copy_that_wont_do_gets_no_free_pass(bad):
    assert not release.named_remux(release.rank([bad])[0])


def test_no_question_about_its_size():
    """Over 50 GB the app stops and asks; not for these."""
    j = {"id": "x", "tmdb": 1, "title": "Hardware", "status": "looking", "log": []}
    assert jobs._ask_first(j, release.rank([c(CINE, 63.2)])) is False
    assert j["status"] == "looking"


def test_a_directors_cut_still_goes_first(monkeypatch):
    cut = "Hardware 1990 Directors Cut 1080p BluRay REMUX AVC DTS-HD MA 5.1-KRaLiMaRKo"
    assert order(monkeypatch, [c(CINE, 63.2), c(cut, 30)], by_hand=True)[0] == cut


def test_asking_for_a_light_copy_still_gets_one(monkeypatch):
    light = "Hardware 1990 1080p BluRay x264-DON"
    assert order(monkeypatch, [c(CINE, 63.2), c(light, 12)], compact=True, cap_gb=20.0, by_hand=True)[0] == light
