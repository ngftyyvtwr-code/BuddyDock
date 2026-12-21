"""模型常量、状态文案与隔离矩阵（纯数据，便于单测）。"""

APP_NAME = "BuddyDock"
APP_VERSION = "1.7.0"
APP_TAGLINE = "双引擎隔离工作台"
DEFAULT_BRIDGE_PORT = 8765

# 隐藏桌面模式：
#   off    = 不自动隐藏（画布照常可用，窗口留在普通桌面）
#   canvas = 只隐藏画布内应用（默认；未加入画布的隔离槽位正常显示）
#   all    = 全部隐藏（所有 L2 槽位，含未加入画布，都运行在隐藏桌面）
HIDDEN_MODE_OFF = "off"
HIDDEN_MODE_CANVAS = "canvas"
HIDDEN_MODE_ALL = "all"
VALID_HIDDEN_MODES = (HIDDEN_MODE_OFF, HIDDEN_MODE_CANVAS, HIDDEN_MODE_ALL)
DEFAULT_HIDDEN_MODE = HIDDEN_MODE_CANVAS
HIDDEN_MODES = {
    HIDDEN_MODE_OFF: {
        "label": "关闭",
        "desc": "不自动隐藏：所有软件都在普通桌面显示，加入画布也不迁入隐藏桌面",
    },
    HIDDEN_MODE_CANVAS: {
        "label": "只隐藏画布内应用",
        "desc": "仅加入画布的应用/直连窗口自动迁入隐藏桌面，未加入画布的隔离槽位正常显示",
    },
    HIDDEN_MODE_ALL: {
        "label": "全部隐藏（含未加入画布）",
        "desc": "所有 L2 隔离槽位（含未加入画布）都运行在隐藏桌面",
    },
}


def hidden_mode_meta(mode: str) -> dict:
    key = str(mode or "").strip().lower()
    if key not in HIDDEN_MODES:
        key = DEFAULT_HIDDEN_MODE
    return {"id": key, **HIDDEN_MODES[key]}

TIER_L2 = "L2"
TIER_L3 = "L3"
VALID_TIERS = (TIER_L2, TIER_L3)

TIER_META = {
    TIER_L2: {
        "short": "L2 应用级",
        "badge": "L2 · 应用级隔离",
        "name": "应用级完全隔离",
        "tech": "独立 Windows 用户 + 独立安装副本",
        "engine": "Windows 本地用户与进程令牌",
        "color": "#2F5BEA",
        "soft": "#EBF1FF",
        "text": "#1E43B8",
        "desc": "每个客户端运行在独立 Windows 用户下，并使用各自独立的程序副本与数据目录。",
    },
    TIER_L3: {
        "short": "L3 系统级",
        "badge": "L3 · 系统级隔离",
        "name": "系统级完全隔离",
        "tech": "独立虚拟机 · 完整系统边界",
        "engine": "VirtualBox 虚拟机模板克隆",
        "color": "#6B4EE6",
        "soft": "#F0ECFF",
        "text": "#5336C7",
        "desc": "每个客户端运行在独立虚拟机中，拥有独立内核、磁盘、注册表与虚拟网络。",
    },
}

# 槽位字母 -> 配色
SLOT_COLORS = {
    "A": {"key": "blue", "main": "#2F5BEA", "soft": "#EAF0FF", "text": "#1E43B8"},
    "B": {"key": "violet", "main": "#6B4EE6", "soft": "#F0ECFF", "text": "#5336C7"},
    "C": {"key": "teal", "main": "#0E9F9A", "soft": "#E3F7F5", "text": "#0A7B77"},
    "D": {"key": "amber", "main": "#D97706", "soft": "#FFF3DE", "text": "#A85B05"},
    "E": {"key": "pink", "main": "#C2417A", "soft": "#FDEBF3", "text": "#9C2B5E"},
    "F": {"key": "green", "main": "#15803D", "soft": "#E8F7EE", "text": "#0F6630"},
}

STATUS_META = {
    "provisioning": {"label": "准备中", "dot": "#2F5BEA", "fg": "#1E43B8", "bg": "#EAF0FF"},
    "starting": {"label": "启动中", "dot": "#2F5BEA", "fg": "#1E43B8", "bg": "#EAF0FF"},
    "stopping": {"label": "停止中", "dot": "#64748B", "fg": "#475569", "bg": "#EEF2F7"},
    "ready": {"label": "已停止", "dot": "#94A3B8", "fg": "#475569", "bg": "#EEF2F7"},
    "running": {"label": "运行中", "dot": "#12A150", "fg": "#0B7A3B", "bg": "#E4F6EB"},
    "needs_setup": {"label": "待配置", "dot": "#D97706", "fg": "#A85B05", "bg": "#FFF3DE"},
    "error": {"label": "异常", "dot": "#DC2626", "fg": "#B91C1C", "bg": "#FDECEC"},
}

LOG_LEVEL_META = {
    "info": {"label": "信息", "fg": "#475569", "bg": "#EEF2F7"},
    "success": {"label": "完成", "fg": "#0B7A3B", "bg": "#E4F6EB"},
    "warn": {"label": "注意", "fg": "#A85B05", "bg": "#FFF3DE"},
    "error": {"label": "错误", "fg": "#B91C1C", "bg": "#FDECEC"},
}

# 隔离矩阵：isolated = 独立，shared = 共享
ISOLATION_ROWS = [
    {
        "name": "账号登录态与会话",
        "l2": "isolated",
        "l3": "isolated",
        "note": "登录令牌、会话与账号历史分别存放",
    },
    {
        "name": "配置、缓存与个人数据",
        "l2": "isolated",
        "l3": "isolated",
        "note": "每槽独立的用户配置目录与虚拟机磁盘",
    },
    {
        "name": "安装目录与程序文件",
        "l2": "isolated",
        "l3": "isolated",
        "note": "L2 每槽独立副本；L3 位于各自虚拟磁盘",
    },
    {
        "name": "日志、插件与扩展",
        "l2": "isolated",
        "l3": "isolated",
        "note": "互不读取，升级互不影响",
    },
    {
        "name": "进程与通信管道",
        "l2": "isolated",
        "l3": "isolated",
        "note": "独立进程树、激活记录与命名管道",
    },
    {
        "name": "系统注册表与后台服务",
        "l2": "shared",
        "l3": "isolated",
        "note": "L2 共享宿主系统级注册表；L3 完全独立",
    },
    {
        "name": "网络栈与外设访问",
        "l2": "shared",
        "l3": "isolated",
        "note": "L2 共享宿主网络；L3 使用独立虚拟网卡",
    },
    {
        "name": "操作系统内核与硬件指纹",
        "l2": "shared",
        "l3": "isolated",
        "note": "L2 由同一内核承载；L3 由虚拟机隔离",
    },
]

ISO_LABEL = {"isolated": "独立", "shared": "共享"}


def slot_color(letter: str) -> dict:
    return SLOT_COLORS.get(letter, SLOT_COLORS["A"])


def default_slot_label(app_name: str, letter: str) -> str:
    return f"{app_name} · 账号 {letter}"


def matrix_stats() -> dict:
    total = len(ISOLATION_ROWS)
    l2 = sum(1 for r in ISOLATION_ROWS if r["l2"] == "isolated")
    l3 = sum(1 for r in ISOLATION_ROWS if r["l3"] == "isolated")
    return {"total": total, "l2": l2, "l3": l3}
