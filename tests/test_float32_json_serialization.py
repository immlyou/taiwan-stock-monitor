"""DATA_FLOAT32=1 回歸測試：np.float32 等 numpy scalar 必須能安全 JSON 輸出。

背景（2026-11-26）：開啟 DATA_FLOAT32=1 後 GET /scanner/hidden-gems 回 500：
``ValueError: [TypeError("'numpy.float32' object is not iterable"),
TypeError('vars() argument must have __dict__ attribute')]``。

原因：端點回傳 dict 時，FastAPI 會在 ``SafeJSONResponse.render`` 之前先跑
``jsonable_encoder``；``np.float64`` 是 float 子類別所以沒事，``np.float32`` 不是，
encoder 退回 ``dict(obj)``/``vars(obj)`` 後拋錯。render 內的清洗來不及攔截，
因此端點需在回傳前呼叫 ``sanitize_for_json``。
"""
from __future__ import annotations

import math

import numpy as np
import pytest
from fastapi import FastAPI
from fastapi.encoders import jsonable_encoder
from fastapi.testclient import TestClient

from api.response import SafeJSONResponse, sanitize_for_json


def _float32_payload() -> dict:
    """模擬 hidden-gems 在 DATA_FLOAT32=1 下的結果形狀（含各種 numpy scalar）。"""
    return {
        "scan_date": "2026-11-26",
        "total_scanned": np.int64(1800),
        "gems": [
            {
                "stock_id": "2330",
                "score": np.float32(23.45),
                "pe": np.float32("nan"),
                "growth": np.float32("inf"),
                "is_small_cap": np.bool_(True),
                "history": np.array([1.1, 2.2], dtype=np.float32),
            }
        ],
        "by_category": {np.int64(1): [np.float16(0.5)]},
    }


def _app(sanitize: bool) -> FastAPI:
    app = FastAPI(default_response_class=SafeJSONResponse)

    @app.get("/gems")
    def gems():
        payload = _float32_payload()
        return sanitize_for_json(payload) if sanitize else payload

    return app


class TestFastAPIPipeline:
    def test_unsanitized_float32_reproduces_original_500(self):
        """鎖住失敗模式：證明本測試套件確實能抓到這類錯誤。"""
        client = TestClient(_app(sanitize=False), raise_server_exceptions=True)
        # payload 中 np.int64 排在 np.float32 前，先炸到哪個都算；兩者皆非 float/int 子類別
        with pytest.raises(ValueError, match=r"numpy\.(float32|int64)"):
            client.get("/gems")

    def test_sanitized_float32_returns_200_with_clean_values(self):
        client = TestClient(_app(sanitize=True))
        resp = client.get("/gems")
        assert resp.status_code == 200
        body = resp.json()
        gem = body["gems"][0]
        assert body["total_scanned"] == 1800
        assert gem["score"] == 23.45  # 最短十進位，非 23.450000762939453
        assert gem["pe"] is None
        assert gem["growth"] is None
        assert gem["is_small_cap"] is True
        assert gem["history"] == [1.1, 2.2]
        assert body["by_category"] == {"1": [0.5]}


class TestSanitizeForJson:
    def test_output_passes_jsonable_encoder(self):
        # jsonable_encoder 是實際炸掉的那一層；清洗後不得再拋錯
        jsonable_encoder(sanitize_for_json(_float32_payload()))

    def test_native_types_only(self):
        out = sanitize_for_json(_float32_payload())
        gem = out["gems"][0]
        assert type(gem["score"]) is float
        assert type(gem["is_small_cap"]) is bool
        assert type(out["total_scanned"]) is int
        assert all(type(x) is float for x in gem["history"])
        assert list(out["by_category"]) == [1] and type(next(iter(out["by_category"]))) is int

    def test_empty_and_passthrough(self):
        assert sanitize_for_json({}) == {}
        assert sanitize_for_json([]) == []
        assert sanitize_for_json(None) is None
        assert sanitize_for_json({"s": "x", "n": 1, "f": 1.5}) == {"s": "x", "n": 1, "f": 1.5}

    def test_float32_nan_in_array_becomes_none(self):
        arr = np.array([np.nan, 1.25], dtype=np.float32)
        assert sanitize_for_json(arr) == [None, 1.25]
        assert not any(isinstance(x, float) and math.isnan(x) for x in sanitize_for_json(arr))


class TestHiddenGemsEndpoint:
    def test_endpoint_returns_native_types_under_float32(self, monkeypatch):
        """真實端點：scanner 回 float32 結果時，端點輸出必須能過 jsonable_encoder。"""
        import asyncio

        import core.hidden_gems as hg
        from api.routers import scanner as scanner_router

        monkeypatch.setattr(hg.HiddenGemsScanner, "scan", lambda self, loader: _float32_payload())
        result = asyncio.run(scanner_router.scanner_hidden_gems(_refresh_cache=True))
        try:
            encoded = jsonable_encoder(result)
            assert encoded["gems"][0]["score"] == 23.45
            assert encoded["gems"][0]["pe"] is None
            assert encoded["total_scanned"] == 1800
        finally:
            # 避免把假資料留在端點快取影響其他測試（CacheBackend 無單鍵刪除）
            from core.cache import get_cache

            get_cache().clear()
