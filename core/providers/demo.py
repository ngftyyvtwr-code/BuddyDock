"""演示模式后端：只在内存与演示状态文件里推进状态，不创建用户、不克隆虚拟机。"""

from __future__ import annotations

import time


class DemoBackend:
    def __init__(self, delay: float = 0.6):
        self.delay = max(0.0, float(delay))

    def _sleep(self, factor: float = 1.0) -> None:
        if self.delay:
            time.sleep(self.delay * factor)

    def prepare(self, slot: dict) -> dict:
        self._sleep(1.0)
        return {"ok": True, "pid": None}

    def launch(self, slot: dict) -> dict:
        self._sleep(0.45)
        base = int(slot["id"][:4], 16)
        saved = bool((slot.get("login") or {}).get("saved_at"))
        return {"ok": True, "pid": 12000 + base % 5000, "loginRestored": saved}

    def stop(self, slot: dict) -> dict:
        self._sleep(0.25)
        return {"ok": True, "loginSaved": 1}

    def remove(self, slot: dict) -> dict:
        self._sleep(0.35)
        return {"ok": True}
