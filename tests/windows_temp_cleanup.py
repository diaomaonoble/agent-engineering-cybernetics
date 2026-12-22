"""Bounded Windows cleanup retries for test-owned temporary SQLite trees."""
from __future__ import annotations

import gc
import os
import time
from typing import Any


_RETRYABLE_WINERRORS = {32, 145}
_RETRY_DELAYS = (0.05, 0.15, 0.4)


def cleanup_temporary_directory(temp_directory: Any) -> None:
    """Clean a temp tree, retrying only transient Windows sharing/rmdir races.

    sqlite3 connections are explicitly closed by the fixtures. Windows scanners or
    delayed handle release can still briefly keep a file/directory busy; bounded
    retries let that handle drain, while persistent leaks/errors still fail teardown.
    """
    for attempt in range(len(_RETRY_DELAYS) + 1):
        try:
            temp_directory.cleanup()
            return
        except OSError as exc:
            if (os.name != "nt" or getattr(exc, "winerror", None) not in _RETRYABLE_WINERRORS
                    or attempt == len(_RETRY_DELAYS)):
                raise
            gc.collect()
            time.sleep(_RETRY_DELAYS[attempt])
