"""自訂 FastAPI JSONResponse：自動將 NaN/Infinity/numpy 型別轉為 JSON-safe"""
from __future__ import annotations

import json as _json
import math
from typing import Any

import numpy as np
from fastapi.responses import JSONResponse


def _np_float(obj: Any) -> Any:
    """numpy 浮點 → Python float；float32/16 以其最短十進位字串轉換。

    float(np.float32(23.45)) 會得到 23.450000762939453；str() 走 numpy 的最短 repr
    （'23.45'），再轉 float 才能讓 DATA_FLOAT32 開啟時 API 輸出維持原本樣貌。
    """
    v = float(obj)
    if math.isnan(v) or math.isinf(v):
        return None
    if isinstance(obj, (np.float32, np.float16)):
        return float(str(obj))
    return v


def _sanitize(obj: Any) -> Any:
    """遞迴將 NaN / Infinity / numpy 型別轉為 JSON-safe 原生型別。

    必須在 json.dumps 之前執行：Python 的 JSON encoder 對原生 float 直接處理，
    ``allow_nan=False`` 時會對原生 ``float('nan')``/``float('inf')`` 直接拋
    ``ValueError``，**根本不會呼叫 default hook**（default 只在遇到未知型別時才
    觸發）。因此原生 NaN/Inf 只能靠此遞迴清洗攔下，不能依賴 default。
    """
    # 先處理 numpy（在原生 float 檢查之前，因為 np.floating 也會通過 float() 檢查）
    if isinstance(obj, np.floating):
        return _np_float(obj)
    if isinstance(obj, np.integer):
        return int(obj)
    if isinstance(obj, np.bool_):
        return bool(obj)
    if isinstance(obj, np.ndarray):
        if obj.dtype in (np.float32, np.float16):
            # 逐元素保留 numpy scalar，讓 _np_float 以最短十進位表示轉換（避免 float32 雜訊）
            return [_sanitize(x) for x in obj]
        return [_sanitize(x) for x in obj.tolist()]
    if isinstance(obj, float):
        return None if (math.isnan(obj) or math.isinf(obj)) else obj
    if isinstance(obj, dict):
        return {
            (k.item() if isinstance(k, np.generic) else k): _sanitize(v)
            for k, v in obj.items()
        }
    if isinstance(obj, (list, tuple)):
        return [_sanitize(v) for v in obj]
    return obj


def sanitize_for_json(obj: Any) -> Any:
    """公開版 ``_sanitize``：端點回傳前先轉成 JSON-safe 原生型別。

    FastAPI 在端點回傳「非 Response 物件」時，會先呼叫 ``jsonable_encoder``
    才交給 ``SafeJSONResponse.render``。``jsonable_encoder`` 不認得
    ``np.float32``/``np.int64``/``np.bool_``（它們不是 float/int 子類別），會依序
    嘗試 ``dict(obj)``、``vars(obj)`` 後拋 ValueError → 500。因此可能含這類
    numpy scalar 的端點（例如 DATA_FLOAT32=1 下的 /scanner/hidden-gems）必須在
    回傳前先呼叫此函式；render 階段的清洗來不及攔截。
    """
    return _sanitize(obj)


class SafeJSONResponse(JSONResponse):
    """自動將 NaN/Infinity 替換為 null 的 JSON Response"""

    def render(self, content: Any) -> bytes:
        # 先遞迴 sanitize 再 dumps；allow_nan=False 作為兜底（清洗漏網之魚寧可拋錯
        # 也不要產生無效 JSON），default 兜住 sanitize 未覆蓋的未知型別。
        return _json.dumps(
            _sanitize(content),
            ensure_ascii=False,
            allow_nan=False,
            default=self._default,
        ).encode("utf-8")

    @staticmethod
    def _default(obj: Any) -> Any:
        if isinstance(obj, (np.floating,)):
            return _np_float(obj)
        if isinstance(obj, (np.integer,)):
            return int(obj)
        if isinstance(obj, np.ndarray):
            return obj.tolist()
        raise TypeError(f"Object of type {type(obj)} is not JSON serializable")
