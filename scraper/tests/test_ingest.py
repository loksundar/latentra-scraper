"""Tests for the ingest pipeline's gzip, retry, and WAF-split behavior."""

import gzip
import json
import logging
from types import SimpleNamespace

import latentra_scraper.pipelines.ingest as ingest_mod
from latentra_scraper.pipelines.ingest import IngestPipeline


class FakeResp:
    def __init__(self, status_code, body=None):
        self.status_code = status_code
        self.text = "Forbidden" if status_code != 200 else "ok"
        self._body = body if body is not None else {"inserted": 0, "updated": 0, "deleted": 0}

    def json(self):
        return self._body


def make_pipeline():
    p = IngestPipeline()
    p.ingest_url = "https://example.com/ingest"
    p.ingest_token = "tok"
    return p


def make_spider():
    return SimpleNamespace(logger=logging.getLogger("test-spider"))


def make_payload(n_jobs):
    return {
        "source": "ashby", "company_slug": "acme",
        "jobs": [{"source_job_id": str(i)} for i in range(n_jobs)],
        "dead_source_job_ids": ["d1"], "validation_failures": 1,
        "validation_warnings": 2, "runtime_seconds": 1,
    }


def patch_post(monkeypatch, responses):
    """req.post returns the given responses in order; records each call."""
    seq = list(responses)
    calls = []

    def fake_post(url, **kwargs):
        calls.append(kwargs)
        return seq.pop(0)

    monkeypatch.setattr(ingest_mod.req, "post", fake_post)
    monkeypatch.setattr(ingest_mod.time, "sleep", lambda s: None)
    return calls


def sent_payload(call):
    """Decode the JSON payload a recorded call sent (gzip or plain)."""
    data = call["data"]
    if call["headers"].get("Content-Encoding") == "gzip":
        data = gzip.decompress(data)
    return json.loads(data)


def test_post_batch_sends_gzip(monkeypatch):
    calls = patch_post(monkeypatch, [FakeResp(200, {"inserted": 5})])
    data, status = make_pipeline()._post_batch(make_spider(), "acme", make_payload(2))
    assert status == 200 and data == {"inserted": 5}
    assert calls[0]["headers"]["Content-Encoding"] == "gzip"
    assert sent_payload(calls[0])["source"] == "ashby"


def test_post_batch_falls_back_to_plain_on_gzip_400(monkeypatch):
    calls = patch_post(monkeypatch, [FakeResp(400), FakeResp(200)])
    p = make_pipeline()
    data, status = p._post_batch(make_spider(), "acme", make_payload(2))
    assert status == 200 and data is not None
    assert calls[0]["headers"].get("Content-Encoding") == "gzip"
    assert "Content-Encoding" not in calls[1]["headers"]
    assert p.gzip_enabled is False  # stays plain for the rest of the run


def test_post_batch_retries_transient_403_then_succeeds(monkeypatch):
    calls = patch_post(monkeypatch, [FakeResp(403), FakeResp(200)])
    data, status = make_pipeline()._post_batch(make_spider(), "acme", make_payload(2))
    assert status == 200 and data is not None
    assert len(calls) == 2


def test_post_batch_exits_after_two_consecutive_403s(monkeypatch):
    calls = patch_post(monkeypatch, [FakeResp(403), FakeResp(403)])
    data, status = make_pipeline()._post_batch(make_spider(), "acme", make_payload(2))
    assert data is None and status == 403
    assert len(calls) == 2  # hands off to the splitter instead of burning retries


def test_send_batch_splits_on_persistent_403(monkeypatch):
    # Full batch 403s twice, then each half succeeds.
    calls = patch_post(monkeypatch, [
        FakeResp(403), FakeResp(403),                     # full batch (4 jobs)
        FakeResp(200, {"inserted": 2, "updated": 0, "deleted": 0}),  # first half
        FakeResp(200, {"inserted": 2, "updated": 0, "deleted": 1}),  # second half
    ])
    ok, ins, upd, deleted = make_pipeline()._send_batch(
        make_spider(), "acme", make_payload(4)
    )
    assert ok is True and ins == 4 and deleted == 1
    # Halves carry 2 jobs each; dead ids / validation counts only on the first
    first, second = sent_payload(calls[2]), sent_payload(calls[3])
    assert len(first["jobs"]) == 2 and len(second["jobs"]) == 2
    assert first["dead_source_job_ids"] == ["d1"]
    assert second["dead_source_job_ids"] == []
    assert second["validation_failures"] == 0
    # Sub-batches must be flagged partial so the server skips its stale
    # sweep (otherwise each sub-batch deletes the previous one's rows)
    assert first["partial"] == 1 and second["partial"] == 1
    assert "partial" not in sent_payload(calls[0])  # full batch is not partial


def test_send_batch_single_job_403_is_lost_not_split(monkeypatch):
    calls = patch_post(monkeypatch, [FakeResp(403), FakeResp(403)])
    ok, ins, upd, deleted = make_pipeline()._send_batch(
        make_spider(), "acme", make_payload(1)
    )
    assert ok is False and (ins, upd, deleted) == (0, 0, 0)
    assert len(calls) == 2  # no infinite recursion on a 1-job batch


def test_circuit_breaker_stops_split_storm(monkeypatch):
    """When the runner IP is wholesale-blocked (every request 403s), the
    breaker must open after WAF_BLOCK_THRESHOLD lost batches: later batches
    get a single attempt and are never split — no exponential retry storm."""
    p = make_pipeline()
    spider = make_spider()

    # Batch 1: 403s at full depth — full grind is allowed (2 tries, split
    # once and twice, each leaf 2 tries... bounded by MAX_SPLIT_DEPTH).
    calls = patch_post(monkeypatch, [FakeResp(403)] * 100)
    ok, *_ = p._send_batch(spider, "c1", make_payload(4))
    assert ok is False
    first_batch_calls = len(calls)

    # Batch 2: same — after this, threshold (2) is reached.
    del calls[:]
    ok, *_ = p._send_batch(spider, "c2", make_payload(4))
    assert ok is False
    assert p._waf_blocked()

    # Batch 3: breaker open — exactly ONE attempt, no splitting.
    del calls[:]
    ok, *_ = p._send_batch(spider, "c3", make_payload(50))
    assert ok is False
    assert len(calls) == 1

    # A success closes the breaker again.
    patch_post(monkeypatch, [FakeResp(200)])
    ok, *_ = p._send_batch(spider, "c4", make_payload(2))
    assert ok is True
    assert not p._waf_blocked()
    assert first_batch_calls <= 14  # depth-capped: no exponential growth


def test_lost_batch_token_matches_ci_grep():
    """The CI workflow greps for the exact INGEST_BATCH_LOST token; make sure
    the pipeline emits it and the workflow still looks for it."""
    import inspect
    import os
    src = inspect.getsource(ingest_mod)
    assert 'INGEST_BATCH_LOST' in src

    wf = os.path.join(os.path.dirname(__file__), "..", "..",
                      ".github", "workflows", "crawl.yml")
    with open(wf, encoding="utf-8") as f:
        assert 'INGEST_BATCH_LOST' in f.read()


def test_post_batch_does_not_retry_contract_errors(monkeypatch):
    # Plain-mode 400 (gzip already off) = our bug; retrying won't help.
    calls = patch_post(monkeypatch, [FakeResp(400)])
    p = make_pipeline()
    p.gzip_enabled = False
    data, status = p._post_batch(make_spider(), "acme", make_payload(2))
    assert data is None and status == 400
    assert len(calls) == 1


def test_watchdog_detection():
    settings = SimpleNamespace(getint=lambda k, d=0: 2700 if k == "CLOSESPIDER_TIMEOUT" else d)
    spider = SimpleNamespace(crawler=SimpleNamespace(settings=settings))
    assert IngestPipeline._hit_watchdog(spider, 2699)
    assert not IngestPipeline._hit_watchdog(spider, 1200)
    assert not IngestPipeline._hit_watchdog(SimpleNamespace(), 9999)  # no crawler (tests)
    off = SimpleNamespace(crawler=SimpleNamespace(settings=SimpleNamespace(getint=lambda k, d=0: 0)))
    assert not IngestPipeline._hit_watchdog(off, 9999)


def _unreachable_post(monkeypatch):
    """Every POST fails like 2026-12-17: no route to the site."""
    calls = []

    def fake_post(url, **kwargs):
        calls.append(kwargs)
        raise ingest_mod.req.exceptions.ConnectionError("[Errno 101] Network is unreachable")

    monkeypatch.setattr(ingest_mod.req, "post", fake_post)
    monkeypatch.setattr(ingest_mod.time, "sleep", lambda s: None)
    return calls


def test_post_batch_uses_bounded_connect_timeout(monkeypatch):
    calls = patch_post(monkeypatch, [FakeResp(200)])
    make_pipeline()._post_batch(make_spider(), "acme", make_payload(1))
    assert calls[0]["timeout"] == (ingest_mod.INGEST_CONNECT_TIMEOUT, ingest_mod.INGEST_READ_TIMEOUT)


def test_connection_failure_gives_up_after_two_attempts(monkeypatch):
    calls = _unreachable_post(monkeypatch)
    p = make_pipeline()
    data, status = p._post_batch(make_spider(), "acme", make_payload(1))
    assert data is None and status is None
    assert len(calls) == 2                      # not 4 long attempts
    assert p.consecutive_conn_failures == 1


def test_unreachable_breaker_defers_remaining_batches_without_posting(monkeypatch):
    calls = _unreachable_post(monkeypatch)
    p = make_pipeline()
    spider = make_spider()
    results = [p._send_batch(spider, f"c{i}", make_payload(3)) for i in range(10)]
    assert all(not ok for ok, *_ in results)
    # Only the first UNREACHABLE_THRESHOLD batches touch the network (2 tries each).
    assert len(calls) == ingest_mod.UNREACHABLE_THRESHOLD * 2
    assert p._unreachable()


def test_success_resets_unreachable_breaker(monkeypatch):
    p = make_pipeline()
    p.consecutive_conn_failures = 2
    patch_post(monkeypatch, [FakeResp(200)])
    ok, *_ = p._send_batch(make_spider(), "acme", make_payload(1))
    assert ok and p.consecutive_conn_failures == 0


def test_unreachable_run_fails_fast_and_marks_batches_lost(monkeypatch, caplog):
    calls = _unreachable_post(monkeypatch)
    p = make_pipeline()
    p.enabled = True
    p.start_time = ingest_mod.time.time()
    p.batches = {("ashby", f"c{i}"): [{"source_job_id": "1"}] for i in range(8)}
    monkeypatch.setattr(p, "_validate_batch", lambda jobs, spider, slug: (jobs, []))
    spider = make_spider()
    with caplog.at_level(logging.ERROR):
        p.close_spider(spider)
    # First pass: 3 batches x 2 tries; second pass after cooldown: 3 x 2 again.
    assert len(calls) == ingest_mod.UNREACHABLE_THRESHOLD * 2 * 2
    lost = [r for r in caplog.records if "INGEST_BATCH_LOST" in r.getMessage()]
    assert len(lost) == 8                       # CI marks the job red -> auto-rerun


def _read_spool(dirpath):
    import os
    docs = []
    for name in sorted(os.listdir(dirpath)):
        with open(os.path.join(dirpath, name), "rb") as f:
            docs.append((name, json.loads(gzip.decompress(f.read()))))
    return docs


def test_unreachable_run_spools_batches_instead_of_losing_them(monkeypatch, caplog, tmp_path):
    _unreachable_post(monkeypatch)
    monkeypatch.setenv("INGEST_SPOOL_DIR", str(tmp_path / "spool"))
    p = make_pipeline()
    p.enabled = True
    p.start_time = ingest_mod.time.time()
    p.batches = {("workday", f"c{i}"): [{"source_job_id": str(i)}] for i in range(5)}
    monkeypatch.setattr(p, "_validate_batch", lambda jobs, spider, slug: (jobs, ["dead1"]))
    spider = make_spider()
    spider.companies_reached = {("workday", "c0"), ("workday", "zero1"), ("workday", "zero2")}
    spider.companies_failed = set()
    with caplog.at_level(logging.INFO):
        p.close_spider(spider)
    msgs = [r.getMessage() for r in caplog.records]
    assert not any("INGEST_BATCH_LOST" in m for m in msgs)       # CI stays green
    assert any(m.startswith("INGEST_SPOOLED 7 payload") for m in msgs)
    docs = _read_spool(tmp_path / "spool")
    assert len(docs) == 7                                        # 5 batches + 2 heartbeats
    names = [n for n, _ in docs]
    assert names[0].startswith("00001-workday-c0") and names[0].endswith(".json.gz")
    first = docs[0][1]
    assert first["v"] == 1 and first["spooled_at"].endswith("Z")
    assert first["payload"]["company_slug"] == "c0"
    assert first["payload"]["dead_source_job_ids"] == ["dead1"]
    hbs = [d["payload"] for _, d in docs if d["payload"].get("heartbeat")]
    assert sorted(h["company_slug"] for h in hbs) == ["zero1", "zero2"]


def test_spool_disabled_keeps_lost_behaviour(monkeypatch, caplog):
    monkeypatch.delenv("INGEST_SPOOL_DIR", raising=False)
    p = make_pipeline()
    assert p._spool(make_spider(), "acme", make_payload(1)) is None


def test_spool_write_failure_falls_back_to_lost(monkeypatch, caplog, tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    monkeypatch.setenv("INGEST_SPOOL_DIR", str(blocker / "spool"))   # parent is a file
    p = make_pipeline()
    assert p._spool(make_spider(), "acme", make_payload(1)) is None
    assert p.spooled == 0


def test_spool_filename_is_safe(monkeypatch, tmp_path):
    monkeypatch.setenv("INGEST_SPOOL_DIR", str(tmp_path))
    p = make_pipeline()
    payload = dict(make_payload(1), source="lever", company_slug="../evil slug")
    assert p._spool(make_spider(), "../evil slug", payload)
    import os
    (name,) = os.listdir(tmp_path)
    assert name == "00001-lever-_evil_slug.json.gz"


def test_contract_error_is_lost_not_spooled(monkeypatch, caplog, tmp_path):
    """A 400 would fail the replay too: keep the run red, write no spool file."""
    patch_post(monkeypatch, [FakeResp(400)] * 10)
    monkeypatch.setenv("INGEST_SPOOL_DIR", str(tmp_path / "spool"))
    p = make_pipeline(); p.gzip_enabled = False
    p.enabled = True; p.start_time = ingest_mod.time.time()
    p.batches = {("ashby", "acme"): [{"source_job_id": "1"}]}
    monkeypatch.setattr(p, "_validate_batch", lambda jobs, spider, slug: (jobs, []))
    with caplog.at_level(logging.INFO):
        p.close_spider(make_spider())
    msgs = [r.getMessage() for r in caplog.records]
    assert any("INGEST_BATCH_LOST [acme]" in m and "HTTP 400" in m for m in msgs)
    assert not (tmp_path / "spool").exists() or not list((tmp_path / "spool").iterdir())


def test_batch_delivered_on_second_pass_is_unspooled(monkeypatch, caplog, tmp_path):
    """Spooled before the cooldown; delivered after it -> file removed, no double ingest."""
    seq = [ingest_mod.req.exceptions.ConnectionError("down")] * 2 + [FakeResp(200)]
    def fake_post(url, **kw):
        r = seq.pop(0)
        if isinstance(r, Exception):
            raise r
        return r
    monkeypatch.setattr(ingest_mod.req, "post", fake_post)
    monkeypatch.setattr(ingest_mod.time, "sleep", lambda s: None)
    monkeypatch.setenv("INGEST_SPOOL_DIR", str(tmp_path / "spool"))
    p = make_pipeline(); p.enabled = True; p.start_time = ingest_mod.time.time()
    p.batches = {("ashby", "acme"): [{"source_job_id": "1"}]}
    monkeypatch.setattr(p, "_validate_batch", lambda jobs, spider, slug: (jobs, []))
    with caplog.at_level(logging.INFO):
        p.close_spider(make_spider())
    assert list((tmp_path / "spool").iterdir()) == []
    assert not any("INGEST_SPOOLED" in r.getMessage() or "INGEST_BATCH_LOST" in r.getMessage()
                   for r in caplog.records)


def test_spool_written_before_cooldown(monkeypatch, tmp_path):
    """A kill during the cooldown must not lose the batch: file exists when sleep starts."""
    _unreachable_post(monkeypatch)
    spool = tmp_path / "spool"
    monkeypatch.setenv("INGEST_SPOOL_DIR", str(spool))
    seen = []
    monkeypatch.setattr(ingest_mod.time, "sleep",
                        lambda s: seen.append(sorted(x.name for x in spool.iterdir())) if s == ingest_mod.INGEST_COOLDOWN_SECONDS else None)
    p = make_pipeline(); p.enabled = True; p.start_time = ingest_mod.time.time()
    p.batches = {("ashby", "acme"): [{"source_job_id": "1"}]}
    monkeypatch.setattr(p, "_validate_batch", lambda jobs, spider, slug: (jobs, []))
    p.close_spider(make_spider())
    assert seen and seen[0] == ["00001-ashby-acme.json.gz"]
    assert sorted(x.name for x in spool.iterdir()) == ["00001-ashby-acme.json.gz"]   # no dup, no .tmp
