# Copyright (c) 2026 Justin Michaels. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""Turn a retrying sync-directory write into HTTP 503.

``write_settings_with_retry`` and ``write_preferences_with_retry`` return
``False`` when an EDEADLK retry budget is spent, and re-raise every other
``OSError``. Both PATCH handlers used to notice only the ``False``. A
permission or disk error then left the request as an uncaught 500.
"""

from __future__ import annotations

import errno
import logging
from collections.abc import Awaitable

from fastapi import HTTPException

logger = logging.getLogger("ai-companion.sync.write_result")


async def await_sync_write_or_503(
    pending: Awaitable[bool],
    *,
    edeadlk_detail: str,
    os_error_detail: str,
) -> None:
    """Await *pending* and raise HTTP 503 when the sync write did not land.

    ``False`` means the EDEADLK retries are exhausted. A raised
    ``OSError`` whose errno is ``EDEADLK`` is the same outcome. In both
    cases *edeadlk_detail* is the caller's existing message and is
    returned unchanged.

    Any other ``OSError`` is logged with its errno and strerror, then
    raised as 503 with *os_error_detail*. The path and the errno text
    stay in the server log.
    """
    try:
        ok = await pending
    except OSError as exc:
        if exc.errno == errno.EDEADLK:
            raise HTTPException(status_code=503, detail=edeadlk_detail) from exc
        logger.error(
            "sync_folder_write_failed errno=%s strerror=%s error=%s",
            exc.errno,
            exc.strerror,
            exc,
        )
        raise HTTPException(status_code=503, detail=os_error_detail) from exc
    if not ok:
        raise HTTPException(status_code=503, detail=edeadlk_detail)
