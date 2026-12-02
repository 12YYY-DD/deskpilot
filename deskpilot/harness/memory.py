"""Lightweight multi-turn ConversationMemory (100% compatible with LocalIpcServer & Phase 6 tests)."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Sequence


@dataclass(slots=True)
class ConversationTurn:
    user_text: str
    outcome: str
    timestamp: str = field(default_factory=lambda: datetime.now().strftime("%H:%M:%S"))
    files: list[Path] = field(default_factory=list)
    steerings: list[str] = field(default_factory=list)


class ConversationMemory:
    """Stores recent completed runs, mid-run owner steerings, and verified deliverable paths."""

    def __init__(self, max_turns: int = 8) -> None:
        self.max_turns = max(1, int(max_turns))
        self._turns: deque[ConversationTurn] = deque(maxlen=self.max_turns)

    @property
    def turns(self) -> list[ConversationTurn]:
        return list(self._turns)

    def clear(self) -> None:
        self._turns.clear()

    def add_turn(
        self,
        user_text: str,
        outcome: str,
        *,
        files: Sequence[str | Path] = (),
        steerings: Sequence[str] = (),
    ) -> ConversationTurn:
        norm_files = [Path(p) for p in files if str(p).strip()]
        turn = ConversationTurn(
            user_text=(user_text or "").strip(),
            outcome=(outcome or "").strip()[:320],
            files=norm_files,
            steerings=[s.strip() for s in steerings if s and s.strip()],
        )
        self._turns.append(turn)
        return turn

    def latest_files(self) -> list[Path]:
        for turn in reversed(self._turns):
            existing = [p for p in turn.files if p.is_file()]
            if existing:
                return existing
        return []

    def format_history(self) -> str:
        if not self._turns:
            return ""
        lines: list[str] = []
        for idx, t in enumerate(self._turns, start=1):
            row = f"{idx}. [{t.timestamp}] 指令：{t.user_text} -> 结果：{t.outcome}"
            if t.steerings:
                row += f" | 中途纠偏：{'；'.join(t.steerings)}"
            if t.files:
                row += f" | 产物：{', '.join(str(p) for p in t.files)}"
            lines.append(row)
        return "\n".join(lines)
