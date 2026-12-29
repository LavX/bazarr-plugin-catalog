"""Is a subtitle in time with the sound? Decided from what the host's sync engines measure.

``ffsubsync`` is quick and right when it says "in time", but it always names a number, also for the wrong film.
``autosubsync`` declines when it cannot tell, and it notices a changed speed. So a subtitle is only called late or
early when both agree. ``alass`` moves parts of a file separately; it stands in when one of the others cannot run,
and only counts when it moved the whole file by about the same amount.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

IN_TIME = "in_time"
SHIFTED = "shifted"
SPEED = "speed"
UNSURE = "unsure"
UNAVAILABLE = "unavailable"

AGREE_SECONDS = 0.5
SPEED_CHANGE = 0.005
EVEN_SPREAD_SECONDS = 1.0

Measure = Callable[[str], Mapping[str, Any] | None]


@dataclass(frozen=True)
class Timing:
    verdict: str
    # How much later than the sound the text comes. Negative when it is early.
    late_by: float | None = None
    speed: float | None = None

    @property
    def message(self) -> str:
        if self.verdict == SHIFTED and self.late_by is not None:
            return f"{abs(self.late_by):.1f} s {'late' if self.late_by > 0 else 'early'}"
        if self.verdict == SPEED and self.speed is not None:
            return f"Drifts, runs {abs(self.speed - 1) * 100:.1f}% too {'fast' if self.speed > 1 else 'slow'}"
        return "Could not confirm the timing" if self.verdict == UNSURE else ""


@dataclass(frozen=True)
class _Answer:
    offset: float
    speed: float

    @property
    def same_speed(self) -> bool:
        return abs(self.speed - 1) <= SPEED_CHANGE


def _number(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _ask(engine: str, measure: Measure) -> tuple[bool, _Answer | None]:
    """Whether the engine ran at all, and what it found."""
    reply = measure(engine)
    if not isinstance(reply, Mapping) or reply.get("status") == "skipped":
        return False, None
    offset = _number(reply.get("offset_seconds"))
    if reply.get("status") != "success" or offset is None:
        return True, None
    if engine == "alass":
        spread = _number(reply.get("p90_offset_seconds"))
        if spread is None or abs(abs(spread) - abs(offset)) > EVEN_SPREAD_SECONDS:
            return True, None
    return True, _Answer(offset, _number(reply.get("framerate_scale_factor")) or 1.0)


def judge(measure: Measure, limit: float) -> Timing:
    """``measure`` asks one engine and returns its reply, or ``None`` when the host cannot measure."""
    ran = 0
    answers: list[_Answer] = []
    for engine in ("ffsubsync", "autosubsync", "alass"):
        if ran == 2:
            break
        able, answer = _ask(engine, measure)
        if not able:
            continue
        ran += 1
        if answer is None:
            continue
        if answer.same_speed and abs(answer.offset) <= limit:
            return Timing(IN_TIME)
        if engine == "autosubsync" and not answer.same_speed:
            return Timing(SPEED, speed=answer.speed)
        answers.append(answer)
    if not ran:
        return Timing(UNAVAILABLE)
    if len(answers) == 2 and all(answer.same_speed for answer in answers):
        first, second = answers
        if abs(first.offset - second.offset) <= AGREE_SECONDS:
            # An engine's offset is the correction, so a late subtitle has a negative one.
            return Timing(SHIFTED, late_by=-(first.offset + second.offset) / 2)
    return Timing(UNSURE)
