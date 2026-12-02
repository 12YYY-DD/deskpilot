"""Lightweight DesktopSeatLock & Background Slot Scheduler (100% compatible with LocalIpcServer)."""

from __future__ import annotations

import asyncio
import logging
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, AsyncIterator

from deskpilot.core_bridge import DeskCore, UIASnapshot

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class SeatLease:
    task_id: str
    hwnd: int
    acquired_at: float
    snapshot: UIASnapshot | None = None


class DesktopSeatScheduler:
    """Short-slice foreground seat mutex + bounded background concurrency semaphore."""

    def __init__(
        self,
        core: DeskCore,
        *,
        gateway: Any | None = None,
        max_bg_concurrency: int = 4,
    ) -> None:
        self.core = core
        self.gateway = gateway
        self.max_bg_concurrency = max(1, int(max_bg_concurrency))
        self._seat_lock = asyncio.Lock()
        self._bg_sem = asyncio.Semaphore(self.max_bg_concurrency)
        self._bg_active = 0
        self._seat_holder: str | None = None
        self.active_tasks: set[str] = set()

    @property
    def is_seat_locked(self) -> bool:
        return self._seat_lock.locked()

    @property
    def bg_active_count(self) -> int:
        return self._bg_active

    @asynccontextmanager
    async def acquire_bg_slot(self, task_id: str) -> AsyncIterator[None]:
        await self._bg_sem.acquire()
        self._bg_active += 1
        self.active_tasks.add(task_id)
        try:
            yield
        finally:
            self._bg_active = max(0, self._bg_active - 1)
            self.active_tasks.discard(task_id)
            self._bg_sem.release()

    @asynccontextmanager
    async def acquire_desktop_seat(
        self,
        task_id: str,
        *,
        expected_hwnd: int = 0,
        wait_settled_ms: int = 0,
        take_snapshot: bool = False,
        uia_max_elements: int = 120,
    ) -> AsyncIterator[SeatLease]:
        await self._seat_lock.acquire()
        self._seat_holder = task_id
        self.active_tasks.add(task_id)
        acquired_at = time.monotonic()
        try:
            if expected_hwnd != 0:
                await asyncio.to_thread(self.core.focus_window, expected_hwnd, int(wait_settled_ms))
            snap: UIASnapshot | None = None
            if take_snapshot:
                snap = await asyncio.to_thread(self.core.uia_snapshot, expected_hwnd, int(uia_max_elements))
            yield SeatLease(task_id=task_id, hwnd=expected_hwnd, acquired_at=acquired_at, snapshot=snap)
        finally:
            self._seat_holder = None
            self.active_tasks.discard(task_id)
            self._seat_lock.release()

    def status_summary(self) -> str:
        seat_desc = f"占用中({self._seat_holder})" if self._seat_holder else "空闲"
        return (
            f"DeskPilot v2 调度状态：\n"
            f"- 前台坐席锁 (DesktopSeatLock)：{seat_desc}\n"
            f"- 后台并发槽位 (CAP_BG)：{self._bg_active}/{self.max_bg_concurrency}\n"
            f"- 活跃任务数：{len(self.active_tasks)}"
        )
