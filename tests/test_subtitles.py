import struct

from cinema.acquire import subtitles


def test_movie_hash_matches_reference(tmp_path):
    # size + sum of the 64-bit little-endian words of the first and last 64 KiB
    data = bytes(range(256)) * 1024          # 256 KiB
    f = tmp_path / "v.mkv"
    f.write_bytes(data)
    words = struct.unpack("<8192Q", data[:65536]) + struct.unpack("<8192Q", data[-65536:])
    want = (len(data) + sum(words)) & 0xFFFFFFFFFFFFFFFF
    assert subtitles.movie_hash(f) == f"{want:016x}"


def test_best_prefers_hash_match_then_non_hi():
    r = lambda rel, hm=False, hi=False, dl=0: {"attributes": {"release": rel, "moviehash_match": hm,
                                                              "hearing_impaired": hi, "download_count": dl,
                                                              "files": [{"file_id": 1}]}}
    pool = [r("Un.Lac.2008.DVDRip", dl=900), r("other", hm=True, dl=1), r("Un.Lac.2008.DVDRip.XviD", hi=True, dl=5000)]
    assert subtitles.best(pool, "Un.Lac.2008.PROPER.DVDRip.XviD")["attributes"]["moviehash_match"]
    pool = pool[::2]
    assert subtitles.best(pool, "Un.Lac.2008.PROPER.DVDRip.XviD")["attributes"]["download_count"] == 900


def test_english_sidecar_detected(tmp_path):
    v = tmp_path / "A Lake (2008).avi"
    v.write_bytes(b"x")
    assert not subtitles.has_english_file(v)
    (tmp_path / "A Lake (2008).en.srt").write_text("1")
    assert subtitles.has_english_file(v)
