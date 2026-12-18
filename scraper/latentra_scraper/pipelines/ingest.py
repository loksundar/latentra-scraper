"""
Ingest pipeline — validates apply_url health, then batches jobs per company
and POSTs them to the Hostinger PHP endpoint.

URL validation happens inline (replaces the separate healthcheck.py run):
  - HEAD request with browser UA
  - 404 / 410 → dead (definitive: the posting page is gone)
  - 403 / connection refused / too-many-redirects / timeouts → unknown.
    These are usually WAF/bot-blocking or transient network issues, not a
    removed posting — treating them as dead once mass-deleted live jobs.
  - 405 → fall back to GET

Dead rows are sent to the PHP endpoint as `dead_source_job_ids`. The server
deletes them only after two consecutive runs flag them (dead_count >= 2),
and they are not included in the upsert batch.
"""

import concurrent.futures
import datetime
import gzip
import json
import os
import re
import time

import requests as req
from dotenv import load_dotenv


VALIDATION_WORKERS = 50
VALIDATION_TIMEOUT = 12
BROWSER_UA = "Mozilla/5.0 (compatible; LatentraHealthCheck/2.0; +https://latentra-technologies.com)"
DEAD_CODES = (404, 410)

# Ingest POST retries — Hostinger's WAF intermittently 403s datacenter IPs
# (GitHub Actions runners); losing a whole company batch to a transient
# block is not acceptable. Batches that exhaust their retries get one more
# full pass after a cooldown (observed WAF blocks last minutes).
INGEST_RETRIES = 4
INGEST_BACKOFF_SECONDS = 45          # 45, 90, 135s between attempts
INGEST_COOLDOWN_SECONDS = 180        # pause before the second-chance pass
# 405/408 included: Hostinger's edge intermittently answers POSTs with an
# HTML 405 page (seen 2026-07-13) — transient, not a real method error.
INGEST_RETRY_CODES = (403, 405, 408, 429, 500, 502, 503, 504)

# Hard deadline for a batch's URL validation. Per-request timeouts don't
# bound "tarpit" servers that drip bytes slowly; one such URL held a
# non-daemon thread open and hung the whole process for 2.5h (job killed
# by the workflow timeout). Stragglers are marked unknown (kept alive).
VALIDATION_DEADLINE_SECONDS = 300

# WAF-storm bounds (see _send_batch): cap recursive splitting and open a
# circuit breaker when the runner IP looks wholesale-blocked.
MAX_SPLIT_DEPTH = 2
WAF_BLOCK_THRESHOLD = 2

# Heartbeats are best-effort. Each failed one costs ~45s of backoff, and a run
# can have hundreds of zero-job companies, so when the endpoint is clearly
# down stop after this many consecutive failures instead of running into the
# workflow's OS kill.
HEARTBEAT_ABORT_AFTER = 3
HEARTBEAT_RETRIES = 2

# Unreachable-site breaker. On 2026-12-17 several runners lost their route to
# the site mid-run (every POST: "[Errno 101] Network is unreachable" after a
# long connect hang). Each batch then burned 4 attempts x ~5 min and the jobs
# sat until the 60-min OS kill, delaying the auto-rerun by an hour. Now the
# connect phase is bounded, and after UNREACHABLE_THRESHOLD consecutive
# batches fail at the connection level the rest are deferred without trying;
# the post-cooldown pass gets one fresh chance, then fails fast so CI marks
# the job red and rerun-failed.yml retries it on a new runner (new IP).
INGEST_CONNECT_TIMEOUT = 15
INGEST_READ_TIMEOUT = 180
UNREACHABLE_THRESHOLD = 3

# Spool: a batch the runner could not deliver is written to INGEST_SPOOL_DIR
# instead of being lost. CI uploads that directory as a `spool-*` artifact and
# the site pulls it (api/cron-ingest-spool.php on Hostinger) and ingests it
# itself, so a runner IP blocked by Hostinger's firewall no longer loses data
# or fails the job. Unset (local runs, tests) = old behaviour: lost + error.
SPOOL_FORMAT_VERSION = 1
# Only failures a later replay can fix are spooled. A 400 (malformed batch) or
# 401 (token) would fail the replay the same way, so those stay
# INGEST_BATCH_LOST and turn CI red. 500 is spooled: on 2026-12-18 it was
# Hostinger's DB connection limit ("[2002] Operation not permitted"), which is
# transient; a persistent server bug still shows (jobs-ingest logs it in
# scrape_runs and the replay gives up after 40 h; cron-monitor reports both).
# None = no TCP connection / timeout.
SPOOLABLE_STATUSES = {None, 403, 405, 408, 429, 500, 502, 503, 504}


def _check_url(url: str):
    """Return 'alive', 'dead', or 'unknown' for a single URL."""
    if not url:
        return "dead"
    try:
        resp = req.head(
            url,
            headers={"User-Agent": BROWSER_UA},
            timeout=VALIDATION_TIMEOUT,
            allow_redirects=True,
        )
        if resp.status_code in DEAD_CODES:
            return "dead"
        if resp.status_code == 405:
            # HEAD not allowed — fall back to GET
            get_resp = req.get(
                url,
                headers={"User-Agent": BROWSER_UA},
                timeout=VALIDATION_TIMEOUT,
                allow_redirects=True,
                stream=True,
            )
            get_resp.close()
            return "dead" if get_resp.status_code in DEAD_CODES else "alive"
        return "alive"
    except Exception:
        # Connection refused, redirect loops, timeouts — could be WAF or a
        # transient outage; keep the job and let the listing API decide.
        return "unknown"


class IngestPipeline:
    """Validate URLs, batch jobs per company, and POST to the PHP ingest endpoint."""

    def __init__(self):
        self.batches = {}  # (source, company_slug) -> list of job dicts
        self.gzip_enabled = True  # flips off for the run if server can't decode
        self.consecutive_403_losses = 0  # WAF circuit breaker state
        self.consecutive_conn_failures = 0  # unreachable-site breaker state
        self.spool_dir = os.environ.get("INGEST_SPOOL_DIR", "").strip()
        self.spooled = 0              # files ever written (filename sequence)
        self.spool_files = set()      # files still pending (not delivered after all)
        self.last_fail_status = None  # HTTP status of the last failed _send_batch
        # Set by the spider_idle signal, which Scrapy fires only when the
        # scheduler is empty and nothing is in flight — i.e. right before a
        # natural "finished" close. Any other close (CLOSESPIDER_TIMEOUT,
        # SIGTERM from `timeout`, Ctrl-C, a cancelled CI job) drops every
        # request still queued, so the batches only hold what was crawled so
        # far and must never drive a stale sweep. None = not wired to a crawler
        # (unit tests), so the runtime watchdog check is the only signal.
        self.saw_idle = None

    @classmethod
    def from_crawler(cls, crawler):
        from scrapy import signals
        pipeline = cls()
        pipeline.saw_idle = False
        crawler.signals.connect(pipeline._on_spider_idle, signal=signals.spider_idle)
        return pipeline

    def _on_spider_idle(self, spider):
        self.saw_idle = True

    def open_spider(self, spider):
        load_dotenv()
        self.ingest_url = os.environ.get("INGEST_URL", "")
        self.ingest_token = os.environ.get("INGEST_TOKEN", "")
        self.start_time = time.time()

        if not self.ingest_url or not self.ingest_token:
            spider.logger.warning("INGEST_URL or INGEST_TOKEN not set — skipping ingest")
            self.enabled = False
        else:
            self.enabled = True
            spider.logger.info(f"Ingest endpoint: {self.ingest_url}")

    def process_item(self, item, spider):
        if not self.enabled:
            return item
        key = (item["source"], item["company_slug"])
        if key not in self.batches:
            self.batches[key] = []
        self.batches[key].append(dict(item))
        return item

    def _validate_batch(self, jobs, spider, company_slug):
        """Validate every job's apply_url in parallel. Returns (alive, dead_ids)."""
        urls = [(j.get("source_job_id"), j.get("apply_url", "")) for j in jobs]
        statuses = {}
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=VALIDATION_WORKERS)
        future_map = {pool.submit(_check_url, url): sjid for sjid, url in urls}
        try:
            for fut in concurrent.futures.as_completed(
                future_map, timeout=VALIDATION_DEADLINE_SECONDS
            ):
                sjid = future_map[fut]
                try:
                    statuses[sjid] = fut.result()
                except Exception:
                    statuses[sjid] = "unknown"
        except concurrent.futures.TimeoutError:
            unresolved = sum(1 for f in future_map if not f.done())
            spider.logger.warning(
                f"[{company_slug}] URL validation deadline hit — "
                f"{unresolved} URL(s) unresolved, keeping them alive"
            )
        finally:
            # Don't join threads: a tarpit URL can hold one open for hours.
            pool.shutdown(wait=False, cancel_futures=True)

        alive, dead_ids = [], []
        for j in jobs:
            status = statuses.get(j.get("source_job_id"), "unknown")
            if status == "dead":
                dead_ids.append(str(j.get("source_job_id")))
            else:
                alive.append(j)

        if dead_ids:
            spider.logger.info(
                f"[{company_slug}] URL validation: {len(alive)} alive, "
                f"{len(dead_ids)} dead (will be deleted)"
            )
        return alive, dead_ids

    def close_spider(self, spider):
        if not self.enabled:
            return

        total_inserted = 0
        total_updated = 0
        total_deleted = 0

        runtime = round(time.time() - self.start_time, 2)
        validation_failures = getattr(spider, "validation_failures", 0)
        validation_warnings = getattr(spider, "validation_warnings", 0)

        # A crawl cut short by the CLOSESPIDER_TIMEOUT watchdog only saw part
        # of each company's postings. Sending it as a full run would make the
        # server's stale sweep DELETE every job the crawl didn't reach (big
        # single-company sources like Apple/Amazon lose hundreds, then
        # re-add them next run with fresh first_seen dates). Mark it partial:
        # upsert only, no sweep.
        timed_out = self._hit_watchdog(spider, runtime)
        if timed_out:
            spider.logger.warning(
                f"Crawl hit the {runtime:.0f}s watchdog — ingesting as partial "
                f"(stale-job sweep skipped this run)"
            )
        elif self.saw_idle is False:
            # Closed without ever going idle: SIGTERM/SIGINT (the workflow's
            # `timeout`, a cancelled job, Ctrl-C) or a CloseSpider before the
            # watchdog. Scrapy's graceful close drops every queued request, so
            # pages/details never fetched are missing from every batch.
            timed_out = True
            spider.logger.warning(
                f"Spider closed after {runtime:.0f}s before the crawl finished "
                f"(shutdown/cancel) — ingesting as partial (stale-job sweep skipped this run)"
            )

        # Same rule per company: if any request for it failed this run (page 2
        # errback, callback exception, WAF page, error JSON, a detail fetch) or
        # the spider stopped at its paging cap, the batch only holds the rows
        # we did see. Upsert them, but never let the server sweep the rest as
        # stale on the strength of an incomplete crawl.
        listing_failed = set(getattr(spider, "companies_listing_failed", set()) or set())

        deferred = []  # (company_slug, payload) — batches to re-send after cooldown
        for (source, company_slug), jobs in self.batches.items():
            alive_jobs, dead_ids = self._validate_batch(jobs, spider, company_slug)

            payload = {
                "source": source,
                "company_slug": company_slug,
                "jobs": alive_jobs,
                "dead_source_job_ids": dead_ids,
                "validation_failures": validation_failures,
                "validation_warnings": validation_warnings,
                "runtime_seconds": runtime,
            }
            if timed_out:
                payload["partial"] = 1
            elif (source, company_slug) in listing_failed:
                payload["partial"] = 1
                spider.logger.warning(
                    f"[{company_slug}] crawl incomplete this run (failed request or paging cap) — "
                    f"ingesting {len(alive_jobs)} jobs as partial (no stale sweep)"
                )

            ok, ins, upd, deleted = self._send_batch(spider, company_slug, payload)
            if not ok:
                # Spool now, not after the cooldown: if the job is killed
                # during the wait the batch is still in the artifact.
                path = (self._spool(spider, company_slug, payload, quiet=True)
                        if self.last_fail_status in SPOOLABLE_STATUSES else None)
                deferred.append((company_slug, payload, path))
            total_inserted += ins
            total_updated += upd
            total_deleted += deleted

        # Second-chance pass: a WAF block usually clears within minutes, so
        # cool down once and re-send everything that exhausted its retries.
        if deferred:
            spider.logger.warning(
                f"{len(deferred)} batch(es) deferred — cooling down "
                f"{INGEST_COOLDOWN_SECONDS}s before the final retry pass"
            )
            time.sleep(INGEST_COOLDOWN_SECONDS)
            # One fresh chance after the cooldown; trips again after
            # UNREACHABLE_THRESHOLD connection failures in a row.
            self.consecutive_conn_failures = 0
            for company_slug, payload, path in deferred:
                ok, ins, upd, deleted = self._send_batch(spider, company_slug, payload)
                if ok:
                    self._unspool(path)          # delivered after all
                elif self.last_fail_status in SPOOLABLE_STATUSES and (
                        path or self._spool(spider, company_slug, payload, quiet=True)):
                    spider.logger.warning(
                        f"[{company_slug}] batch of {len(payload['jobs'])} jobs spooled "
                        f"for server-side ingest (HTTP {self.last_fail_status})"
                    )
                else:
                    self._unspool(path)          # a replay would fail the same way
                    # INGEST_BATCH_LOST is the exact token CI greps to mark the
                    # run red. It must appear here and ONLY here — fuzzy phrases
                    # once false-alarmed when a server error message containing
                    # "Ingest failed" was echoed in a retry warning.
                    spider.logger.error(
                        f"INGEST_BATCH_LOST [{company_slug}] "
                        f"batch of {len(payload['jobs'])} jobs lost this run "
                        f"(HTTP {self.last_fail_status})"
                    )
                total_inserted += ins
                total_updated += upd
                total_deleted += deleted

        # Heartbeats: companies whose ATS answered cleanly but had 0 US tech
        # jobs this run. An empty batch tells the server the source is healthy
        # (sets last_success_at) and lets its normal anomaly + sweep rules
        # handle jobs that disappeared. Never sent for a company with any
        # failure this run, nor once the WAF breaker is open.
        reached = set(getattr(spider, "companies_reached", set()) or set())
        failed = set(getattr(spider, "companies_failed", set()) or set())
        heartbeat = sorted(reached - failed - set(self.batches.keys()))
        sent_hb = 0
        hb_failures = 0
        hb_aborted = False
        for source, company_slug in heartbeat:
            payload = {
                "source": source, "company_slug": company_slug, "jobs": [],
                "dead_source_job_ids": [], "heartbeat": 1,
                "validation_failures": validation_failures,
                "validation_warnings": validation_warnings,
                "runtime_seconds": runtime,
            }
            if timed_out:
                payload["partial"] = 1
            blocked = self._waf_blocked() or self._unreachable() or hb_failures >= HEARTBEAT_ABORT_AFTER
            if blocked:
                if not hb_aborted:
                    hb_aborted = True
                    spider.logger.warning(
                        f"Ingest endpoint unreachable/blocked — not posting the remaining "
                        f"{len(heartbeat) - sent_hb - hb_failures} heartbeat(s)"
                        + (" (spooling them)" if self.spool_dir else "")
                    )
                self._spool(spider, company_slug, payload, quiet=True)
                continue
            data, status = self._post_batch(spider, company_slug, payload, HEARTBEAT_RETRIES)
            if status == 200:
                sent_hb += 1
                hb_failures = 0
            else:
                hb_failures += 1
                spider.logger.warning(f"[{company_slug}] heartbeat not recorded (HTTP {status})")
                if status in SPOOLABLE_STATUSES:
                    self._spool(spider, company_slug, payload, quiet=True)
        if heartbeat:
            spider.logger.info(f"Heartbeats: {sent_hb}/{len(heartbeat)} zero-job companies marked healthy")
        if self.spool_files:
            spider.logger.warning(
                f"INGEST_SPOOLED {len(self.spool_files)} payload(s) written to {self.spool_dir} — "
                f"the site ingests them from the run's spool artifact"
            )

        spider.logger.info(
            f"Ingest totals: {total_inserted} inserted, {total_updated} updated, "
            f"{total_deleted} deleted"
        )

    @staticmethod
    def _hit_watchdog(spider, runtime: float) -> bool:
        crawler = getattr(spider, "crawler", None)
        if crawler is None:
            return False
        limit = crawler.settings.getint("CLOSESPIDER_TIMEOUT", 0)
        return bool(limit) and runtime >= limit - 5

    def _send_batch(self, spider, company_slug, payload, depth=0):
        """Send one company batch, splitting in half on a persistent 403.

        Splitting exists for ModSecurity's content anomaly scoring (enough
        HTML-rich descriptions in one body cross the block threshold even
        though each half passes). But when the WAF blocks the runner's IP
        WHOLESALE, every request 403s and recursive splitting becomes an
        exponential retry storm (seen 2026-07-15: one company burned an
        hour). Two bounds prevent that:
          - depth cap: split at most twice (batch → halves → quarters)
          - circuit breaker: after WAF_BLOCK_THRESHOLD consecutive
            403-exhausted batches, the run is treated as IP-blocked —
            single attempt per batch, no splitting, no long backoffs.

        Returns (ok, inserted, updated, deleted). ok=False means the batch
        wasn't ingested (caller may defer/retry the payload).
        """
        if self._unreachable():
            self.last_fail_status = None
            return False, 0, 0, 0  # site unreachable from this runner: defer, don't wait
        retries = 1 if self._waf_blocked() else INGEST_RETRIES
        data, status = self._post_batch(spider, company_slug, payload, retries)
        if data is not None:
            self.consecutive_403_losses = 0
            self.consecutive_conn_failures = 0
            ins, upd, deleted = self._tally(spider, company_slug, payload, data)
            return True, ins, upd, deleted

        jobs = payload["jobs"]
        if status == 403 and len(jobs) > 1 and depth < MAX_SPLIT_DEPTH and not self._waf_blocked():
            mid = len(jobs) // 2
            spider.logger.warning(
                f"[{company_slug}] WAF rejected batch of {len(jobs)} jobs — "
                f"splitting into {mid} + {len(jobs) - mid}"
            )
            # partial=1 tells the server to skip its per-company stale sweep —
            # each sub-batch only carries a slice of the run, and sweeping
            # would delete the other sub-batches' rows.
            first = dict(payload, jobs=jobs[:mid], partial=1)
            # Only the first sub-batch carries dead ids / validation counts,
            # so they aren't double-processed server-side.
            second = dict(payload, jobs=jobs[mid:], partial=1, dead_source_job_ids=[],
                          validation_failures=0, validation_warnings=0)
            ok1, i1, u1, d1 = self._send_batch(spider, company_slug, first, depth + 1)
            ok2, i2, u2, d2 = self._send_batch(spider, company_slug, second, depth + 1)
            ok = ok1 and ok2
            if depth == 0 and not ok:
                self._note_403_loss(spider)
                self.last_fail_status = 403
            return ok, i1 + i2, u1 + u2, d1 + d2

        if status == 403 and depth == 0:
            self._note_403_loss(spider)
        self.last_fail_status = status
        return False, 0, 0, 0

    def _note_conn_failure(self, spider, company_slug, err):
        self.consecutive_conn_failures += 1
        if self.consecutive_conn_failures == UNREACHABLE_THRESHOLD:
            spider.logger.warning(
                f"Unreachable breaker OPEN after {self.consecutive_conn_failures} "
                f"consecutive connection failures (last: [{company_slug}] {err}) — "
                f"deferring the remaining batches without waiting"
            )

    def _unreachable(self):
        return self.consecutive_conn_failures >= UNREACHABLE_THRESHOLD

    def _unspool(self, path):
        if path and path in self.spool_files:
            self.spool_files.discard(path)
            try:
                os.remove(path)
            except OSError:
                pass

    def _spool(self, spider, company_slug, payload, quiet=False):
        """Write an undeliverable payload to the spool dir. Returns its path, or None."""
        if not self.spool_dir:
            return None
        seq = self.spooled + 1
        try:
            os.makedirs(self.spool_dir, exist_ok=True)
            safe = re.sub(r"[^A-Za-z0-9_-]+", "_", f"{payload.get('source', '')}-{company_slug}")[:120]
            path = os.path.join(self.spool_dir, f"{seq:05d}-{safe}.json.gz")
            doc = {
                "v": SPOOL_FORMAT_VERSION,
                "spooled_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "payload": payload,
            }
            tmp = path + ".tmp"           # atomic: a kill mid-write leaves no half file
            with open(tmp, "wb") as f:
                f.write(gzip.compress(json.dumps(doc).encode("utf-8")))
            os.replace(tmp, path)
        except (OSError, TypeError, ValueError) as e:
            spider.logger.error(f"[{company_slug}] could not spool payload: {e}")
            return None
        self.spooled = seq
        self.spool_files.add(path)
        if not quiet:
            spider.logger.warning(
                f"[{company_slug}] batch of {len(payload.get('jobs', []))} jobs spooled "
                f"for server-side ingest"
            )
        return path

    def _note_403_loss(self, spider):
        """Count a top-level batch lost to 403s; open the breaker at threshold."""
        self.consecutive_403_losses += 1
        if self.consecutive_403_losses == WAF_BLOCK_THRESHOLD:
            spider.logger.warning(
                f"WAF circuit breaker OPEN after {self.consecutive_403_losses} "
                f"consecutive 403 batches — IP looks blocked; remaining batches "
                f"get a single attempt each"
            )

    def _waf_blocked(self):
        return self.consecutive_403_losses >= WAF_BLOCK_THRESHOLD

    def _post_batch(self, spider, company_slug, payload, retries=INGEST_RETRIES):
        """POST one company batch with retries, gzip-compressed.

        Falls back to an uncompressed body if the server doesn't decode gzip
        yet (400 on the gzip attempt). Returns (response_json | None,
        last_http_status | None).
        """
        body = json.dumps(payload).encode("utf-8")
        last_status = None
        for attempt in range(1, retries + 1):
            headers = {
                "Authorization": f"Bearer {self.ingest_token}",
                "Content-Type": "application/json",
                "User-Agent": BROWSER_UA,
            }
            data = body
            if self.gzip_enabled:
                headers["Content-Encoding"] = "gzip"
                data = gzip.compress(body)
            try:
                resp = req.post(self.ingest_url, data=data, headers=headers,
                                timeout=(INGEST_CONNECT_TIMEOUT, INGEST_READ_TIMEOUT))
                last_status = resp.status_code
                if resp.status_code == 200:
                    return resp.json(), 200
                if resp.status_code == 400 and self.gzip_enabled:
                    # Server not decoding gzip (older jobs-ingest.php) —
                    # switch the whole run to plain bodies and retry now.
                    spider.logger.warning(
                        f"[{company_slug}] Server rejected gzip body — "
                        f"falling back to uncompressed for this run"
                    )
                    self.gzip_enabled = False
                    continue
                spider.logger.warning(
                    f"[{company_slug}] Ingest attempt {attempt}/{retries} "
                    f"got HTTP {resp.status_code}: {resp.text[:200]}"
                )
                if resp.status_code not in INGEST_RETRY_CODES:
                    return None, resp.status_code  # contract errors won't fix themselves
                if resp.status_code == 403 and attempt >= 2:
                    # Two 403s in a row is a content-triggered WAF block, not
                    # a transient one — hand back to _send_batch to split.
                    return None, 403
            except (req.exceptions.ConnectionError, req.exceptions.ConnectTimeout) as e:
                # No TCP connection at all (route lost, IP dropped). Retrying
                # with backoff on the same runner rarely helps; count it and
                # stop early once the breaker opens.
                spider.logger.warning(
                    f"[{company_slug}] Ingest attempt {attempt}/{retries} could not connect: {e}"
                )
                if attempt == retries or attempt >= 2:
                    self._note_conn_failure(spider, company_slug, e)
                    return None, None
            except (req.exceptions.RequestException, ValueError) as e:
                spider.logger.warning(
                    f"[{company_slug}] Ingest attempt {attempt}/{retries} hit: {e}"
                )
            if attempt < retries:
                time.sleep(INGEST_BACKOFF_SECONDS * attempt)
        return None, last_status

    def _tally(self, spider, company_slug, payload, data):
        """Log one batch's result, return (inserted, updated, deleted)."""
        ins = data.get("inserted", 0)
        upd = data.get("updated", 0)
        deleted = data.get("deleted", 0)
        msg = (
            f"[{company_slug}] Ingested {len(payload['jobs'])} jobs → "
            f"{ins} inserted, {upd} updated, {deleted} deleted"
        )
        anomaly = data.get("anomaly_flag")
        if anomaly:
            spider.logger.warning(msg + f" ⚠ ANOMALY: {anomaly}")
        else:
            spider.logger.info(msg)
        return ins, upd, deleted
