"""Cedric's release types (2026-12-24): 1-7 first, 8-10 only for brand-new films or as the very last resort, never
anything AI-enhanced."""
import time

import pytest

from cinema.acquire import release


def c(title, gb, **k):
    return {"title": title, "size": gb * 1e9, "seeders": 10, "hash": title, **k}


def ranked(*cands):
    return release.rank(list(cands), max_res=2160, max_gb=500)


@pytest.mark.parametrize("title,gb,main", [
    ("Film.1990.2160p.UHD.BluRay.REMUX.DV.HDR.HEVC-GRP", 70, True),        # 1
    ("Film.1990.2160p.UHD.BluRay.REMUX.HDR.HEVC-GRP", 60, True),           # 2
    ("Film.1990.2160p.UHD.BluRay.DV.HDR.x265-GRP", 25, True),              # 3
    ("Film.1990.1080p.BluRay.REMUX.AVC-GRP", 30, True),                    # 5
    ("Film.1990.1080p.BluRay.x265-GRP", 12, True),                         # 6
    ("Film.1990.2160p.WEB-DL.DV.HDR.H265-GRP", 18, True),                  # 7
    ("Film.1990.1080p.WEB-DL.H264-GRP", 8, False),                         # 8
    ("Film.1990.1080p.WEBRip.x264-GRP", 5, False),                         # 9
    ("Film.1990.1080p.BluRay.x264-YIFY", 2, False),                        # 10
    ("Film.1990.1080p.BluRay.x264-GRP", 2.5, False),                       # 10: squeezed, whatever the label
    ("Film.1990.720p.BluRay.x264-GRP", 6, False),
])
def test_which_copies_are_types_1_to_7(title, gb, main):
    assert release.main_type(ranked(c(title, gb))[0]) is main


@pytest.mark.parametrize("title", ["Film.1990.2160p.AI.Enhanced.HEVC-GRP", "Film.1990.2160p.AI-Upscaled.x265-GRP",
                                   "Film.1990.2160p.Upscale.HDR.x265-GRP", "Film.1990.4K.Topaz.HEVC-GRP",
                                   "Film.1990.2160p.Enhanced.by.AI.x265-GRP"])
def test_nothing_ai_enhanced_is_ever_fetched(title):
    assert release.main_first(ranked(c(title, 20), c("Film.1990.1080p.WEBRip.x264-GRP", 4)), 1990)[0]["hash"] != title
    assert release.main_first(ranked(c(title, 20)), 1990) == []


def test_a_human_film_called_ai_isnt_thrown_out():
    assert not release.never({"title": "A.I.Artificial.Intelligence.2001.1080p.BluRay.REMUX-GRP"})


def test_an_older_film_takes_any_type_1_to_7_before_a_web_copy():
    got = ranked(c("Film.1990.1080p.WEB-DL.H264-GRP", 8, cached=True), c("Film.1990.1080p.BluRay.REMUX.AVC-GRP", 30))
    web, remux = (next(x for x in got if k in x["title"]) for k in ("WEB-DL", "REMUX"))
    out = release.main_first([web, remux], 1990)
    assert [x["hash"] for x in out] == [remux["hash"], web["hash"]]        # the web copy stays, as the last resort
    assert release.main_first([web], 1990) == [web]


def test_a_brand_new_film_keeps_its_web_copy_where_it_was():
    yr = time.localtime().tm_year
    web, remux = c(f"Film.{yr}.1080p.WEB-DL.H264-GRP", 8), c(f"Film.{yr}.1080p.BluRay.REMUX.AVC-GRP", 30)
    assert release.main_first([web, remux], yr) == [web, remux]
    assert release.brand_new(yr) and not release.brand_new(yr - 3) and not release.brand_new(None)


def test_find_candidates_ends_with_the_release_types(monkeypatch):
    from cinema.acquire import jobs, sources
    web, remux = c("Film.1990.1080p.WEB-DL.H264-GRP", 8), c("Film.1990.1080p.BluRay.REMUX.AVC-GRP", 30)
    monkeypatch.setattr(sources, "search_all", lambda s, film, log=None: ([web, remux], {}))
    s = type("S", (), {"torbox_key": "", "min_seeders": 0, "max_resolution": 2160, "max_size_gb": 500})()
    for compact, cap in ((False, None), (True, None), (True, 8.0)):        # even a light copy (cap 8 GB) takes the disc
        out, _ = jobs.find_candidates(s, {"title": "Film", "year": 1990, "alt": []}, log=lambda m: None, compact=compact, cap_gb=cap)
        assert out[0]["hash"] == remux["hash"]
