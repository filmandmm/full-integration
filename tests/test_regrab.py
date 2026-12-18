from cinema.acquire import jobs


def _go(monkeypatch, always):
    j = {"id": "x", "title": "1900", "status": "torbox", "torbox_id": 7, "chosen": {"hash": "a"}}
    calls = []

    def pipe(job):
        calls.append(job.get("torbox_id"))
        if always:
            job["torbox_id"] = 7
        if always or len(calls) == 1:
            raise RuntimeError('HTTP 404: {"error":"ITEM_NOT_FOUND"}')
        job["status"] = "done"
    monkeypatch.setattr(jobs, "get", lambda i: j)
    monkeypatch.setattr(jobs, "_pipeline", pipe)
    monkeypatch.setattr(jobs, "_upd", lambda job, **k: job.update(k))
    monkeypatch.setattr(jobs, "_end_turn", lambda job: None)
    jobs._run("x")
    return j, calls


def test_film_torbox_dropped_is_fetched_again(monkeypatch):
    j, calls = _go(monkeypatch, False)
    assert j["status"] == "done" and calls == [7, None]


def test_gives_up_after_two_tries(monkeypatch):
    j, calls = _go(monkeypatch, True)
    assert j["status"] == "failed" and len(calls) == 3
