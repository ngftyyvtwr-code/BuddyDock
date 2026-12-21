"""入口脚本：供 PyInstaller 打包 BuddyDockHiddenAgent.exe 使用。"""

from __future__ import annotations

import sys

from core.hidden_agent import main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))