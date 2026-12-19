"""掃描器端點：/scanner/hidden-gems"""
from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, Depends

from api.deps import verify_api_key
from api.helpers import cached_response
from api.response import sanitize_for_json
from api.state import loader

logger = logging.getLogger(__name__)

router = APIRouter(tags=["策略"], dependencies=[Depends(verify_api_key)])


@router.get("/scanner/hidden-gems")
@cached_response(ttl_seconds=14400, singleflight=True)  # 4 小時快取（盤後資料每日更新一次）
async def scanner_hidden_gems():
    """遺珠掃描器 — 全盤掃描台股市場，找出被忽略但潛力巨大的股票。

    掃描 6 大面向：低估價值、營收爆發、法人布局、技術反轉、小型成長、籌碼集中。
    計算量大，結果快取 4 小時。
    """
    from core.hidden_gems import HiddenGemsScanner

    loop = asyncio.get_event_loop()

    def _scan():
        scanner = HiddenGemsScanner()
        # DATA_FLOAT32=1 時結果含 np.float32；FastAPI 的 jsonable_encoder 會在
        # SafeJSONResponse.render 之前就對它拋錯，故於此先轉成原生型別（也讓快取存純 Python 物件）。
        return sanitize_for_json(scanner.scan(loader))

    return await loop.run_in_executor(None, _scan)


def warm_hidden_gems() -> None:
    """同步預熱 /scanner/hidden-gems 的端點回應快取。

    透過 decorated endpoint 本身（``_refresh_cache=True``）計算並寫入 cached_response，
    cache key 與 HTTP 請求相同，預熱後第一次 GET 直接命中、不再重掃。
    singleflight 讓預熱期間進來的請求等待同一次計算，而非各掃一次。
    """
    result = asyncio.run(scanner_hidden_gems(_refresh_cache=True))
    if isinstance(result, dict) and result.get("error"):
        # cached_response 不快取錯誤回應；首次請求會重掃
        raise RuntimeError(f"遺珠掃描回傳錯誤，未寫入端點快取: {result.get('error')}")
