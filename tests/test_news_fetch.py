"""新聞抓取的失敗退避、日誌節流與記憶體穩定性。"""
from __future__ import annotations

import gc
from unittest.mock import patch

import psutil
import pytest
import requests

from core import news_scanner
from core.news_scanner import NewsScanner, RSS_FEEDS, news_fetch_status, reset_news_fetch_state


@pytest.fixture(autouse=True)
def _clean_news_state(tmp_path, monkeypatch):
    reset_news_fetch_state()
    monkeypatch.setattr(NewsScanner, "cache_file", tmp_path / "news_cache.json", raising=False)
    # cache_file 是 instance attribute，改用建構後覆寫。
    yield
    reset_news_fetch_state()


def _scanner(tmp_path) -> NewsScanner:
    scanner = NewsScanner()
    scanner.cache_file = tmp_path / "news_cache.json"
    return scanner


def test_failed_feed_backs_off_and_does_not_retry_immediately(tmp_path):
    calls = {"n": 0}

    def fail_get(*_args, **_kwargs):
        calls["n"] += 1
        response = requests.Response()
        response.status_code = 403
        response.url = "https://example.invalid/rss"
        raise requests.HTTPError("403 Client Error: Forbidden", response=response)

    scanner = _scanner(tmp_path)
    with patch.object(news_scanner._http_session(), "get", side_effect=fail_get):
        scanner.fetch_feed("fsc_news")
        first_calls = calls["n"]
        scanner.fetch_feed("fsc_news")
        scanner.fetch_feed("fsc_news")

    assert first_calls == 1
    assert calls["n"] == 1
    status = news_fetch_status()
    assert status["failing_count"] == 1
    assert status["failing_feeds"][0]["feed"] == "fsc_news"
    assert "403" in str(status["failing_feeds"][0]["last_error"])
    assert status["failing_feeds"][0]["retry_in_sec"] > 0


def test_repeated_failed_scans_keep_memory_bounded(tmp_path):
    def fail_get(*_args, **_kwargs):
        raise requests.exceptions.ConnectionError("simulated news fetch failure")

    scanner = _scanner(tmp_path)
    proc = psutil.Process()
    gc.collect()
    rss0 = proc.memory_info().rss

    with patch.object(news_scanner._http_session(), "get", side_effect=fail_get):
        for _ in range(12):
            scanner.fetch_all_feeds()

    gc.collect()
    rss1 = proc.memory_info().rss
    # 失敗路徑不可隨掃描次數線性累積。12 輪允許數 MB 波動，但不可無界成長。
    assert (rss1 - rss0) < 25 * 1024 * 1024
    # 第一輪每個來源失敗一次後進入退避，後續輪次不應再對每個來源重打。
    assert news_fetch_status()["failing_count"] == len(RSS_FEEDS)


def test_success_clears_backoff(tmp_path):
    class FakeResp:
        status_code = 200
        text = (
            "<?xml version='1.0'?><rss><channel>"
            "<item><title>台積電</title><link>http://x</link><summary>2330</summary></item>"
            "</channel></rss>"
        )

        def raise_for_status(self):
            return None

        def close(self):
            return None

        def json(self):
            return {"items": {"data": []}}

    scanner = _scanner(tmp_path)
    reset_news_fetch_state()
    news_scanner._record_feed_failure("yahoo_news", "Yahoo 最新新聞", "boom", False)
    assert news_scanner._feed_blocked("yahoo_news")

    # 退避中不應發請求；把 next_retry_at 撥回過去以模擬退避結束。
    with news_scanner._FEED_STATE_LOCK:
        news_scanner._FEED_STATE["yahoo_news"]["next_retry_at"] = 0

    with patch.object(news_scanner._http_session(), "get", return_value=FakeResp()):
        items = scanner.fetch_feed("yahoo_news")

    assert items
    assert not news_scanner._feed_blocked("yahoo_news")
