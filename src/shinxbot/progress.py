"""Thread/task-safe progress bars exposed through the ``bot.progress`` command."""

from __future__ import annotations

from collections import OrderedDict


class BarInfo:
    def __init__(self, progress: float = 0.0, desc: str = "") -> None:
        self.progress = float(progress)
        self.desc = desc

    def set_progress(self, progress: float) -> None:
        self.progress = float(progress)

    def set_desc(self, desc: str) -> None:
        self.desc = desc

    def set_bar(self, progress: float, desc: str) -> None:
        self.progress = float(progress)
        self.desc = desc

    def setProgress(self, progress: float) -> None:  # noqa: N802 - C++ API name
        self.set_progress(progress)

    def setDesc(self, desc: str) -> None:  # noqa: N802
        self.set_desc(desc)

    def setBar(self, progress: float, desc: str) -> None:  # noqa: N802
        self.set_bar(progress, desc)


class ProgressRegistry:
    width = 20

    def __init__(self) -> None:
        self._bars: OrderedDict[int, tuple[BarInfo, str]] = OrderedDict()

    def register(self, owner: str, bar: BarInfo) -> BarInfo:
        if any(existing is bar for existing, _ in self._bars.values()):
            return bar
        self._bars[id(bar)] = (bar, owner)
        return bar

    def unregister(self, bar: BarInfo) -> None:
        self._bars.pop(id(bar), None)

    def clear_owner(self, owner: str) -> None:
        for key in [key for key, (_, name) in self._bars.items() if name == owner]:
            self._bars.pop(key, None)

    def clear(self) -> None:
        self._bars.clear()

    def describe(self) -> str:
        lines = []
        for bar, _ in self._bars.values():
            progress = min(1.0, max(0.0, bar.progress))
            position = int(self.width * progress)
            rendered = "█" * position + "░" * (self.width - position)
            lines.append(f"{bar.desc} [{rendered}] {progress * 100:.0f}%")
        return f"Total {len(lines)} Tasks running.\n" + "".join(line + "\n" for line in lines)


__all__ = ["BarInfo", "ProgressRegistry"]
