from cinema import plexhealth


def _snap(**sess):
    x = {"title": "Interstellar", "user": "c", "player": "iPhone", "platform": "iOS", "state": "playing", "local": False,
         "relayed": False, "decision": "transcode", "video_decision": "transcode", "audio_decision": "copy",
         "subtitle_decision": None, "subtitle": None, "hw": False, "speed": 0.7, "bandwidth_kbps": 8000,
         "source": {"res": "4k", "vcodec": "hevc", "bitrate_kbps": 60000, "hdr": True},
         "target": {"vcodec": "h264", "height": 1080}}
    x.update(sess)
    return {"t": 0, "plex_up": True, "sessions": [x], "server": {"plex_pass": False, "gpus": ["NVIDIA GeForce RTX 2070 SUPER"],
            "remote_access": "mapped"}, "pc": {"cpu_pct": 97, "drives": []}, "tailscale": [], "downloads": []}


def test_slow_cpu_transcode_of_hdr_is_explained():
    f = plexhealth.diagnose(_snap())
    titles = [x["title"] for x in f]
    assert f[0]["level"] == "bad"
    assert any(t.startswith("Transcoder too slow") for t in titles)
    slow = next(x for x in f if x["title"].startswith("Transcoder too slow"))
    assert "HDR" in slow["why"] and "0.7x" in slow["why"]
    assert any("GPU" in x["title"] for x in f)           # no Plex Pass, but a GPU that could do it


def test_buffering_names_relay_and_burned_subs():
    f = plexhealth.diagnose(_snap(state="buffering", relayed=True, subtitle_decision="burn", subtitle="pgs", speed=None))
    buf = next(x for x in f if x["title"].startswith("Buffering now"))
    assert "Relay" in buf["why"]
    assert "SRT" in buf["fix"]


def test_all_clear():
    s = _snap()
    s["sessions"], s["pc"], s["server"]["gpus"] = [], {"cpu_pct": 10, "drives": []}, []
    f = plexhealth.diagnose(s)
    assert [x["level"] for x in f] == ["ok"]
