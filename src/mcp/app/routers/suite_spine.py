# Copyright (c) 2026 Justin Michaels. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""``GET /sdk/v1/suite/stream`` and ``GET /sdk/v1/suite/recent``.

Anneal's conductor is the only client. The Deck reaches the stream through
``GET /api/hub/suite/stream`` and the day file through
``GET /api/hub/suite/recent``. It never calls this process itself.
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from utils.suite_spine import retained, stream_events

router = APIRouter(prefix="/sdk/v1/suite", tags=["SDK"])


class _Closed(BaseModel):
    model_config = ConfigDict(extra="ignore")


class SuiteCall(_Closed):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)
    from_: str = Field(alias="from")
    to: str
    kind: str
    outcome: str
    latencyMs: int
    at: int
    runId: str | None = None


class SuiteChunk(_Closed):
    domain: str
    score: float
    rank: int
    call: int
    at: int
    runId: str | None = None


class SuiteOmit(_Closed):
    kept: int
    omitted: int
    at: int


class SuiteRecent(BaseModel):
    events: list[SuiteCall | SuiteChunk | SuiteOmit]


@router.get("/recent", response_model=SuiteRecent, response_model_exclude_none=True)
async def suite_recent(since: int | None = Query(default=None)):
    if since is not None and since < 0:
        raise HTTPException(status_code=400, detail="since must be an epoch millisecond")
    return {"events": retained(0 if since is None else since)}


@router.get("/stream")
async def suite_stream():
    return StreamingResponse(
        stream_events(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
