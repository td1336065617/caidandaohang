"""菜单导航插件：按需聚合各插件的菜单指令并渲染为图片。"""
from __future__ import annotations

import asyncio
import hashlib
import html
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import unicodedata
from pathlib import Path
from typing import Dict, List, Optional, Tuple

_PLUGIN_ROOT = str(Path(__file__).resolve().parent)
if _PLUGIN_ROOT not in sys.path:
    sys.path.insert(0, _PLUGIN_ROOT)

import yaml

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.message_components import Image
from astrbot.api.star import Context, Star
from astrbot.api.web import error_response, json_response, request
from astrbot.core.utils.astrbot_path import get_astrbot_plugin_path
try:                      # AstrBot 以包方式加载（data.plugins.<目录>.main）
    from . import ai_common, ai_digest
except ImportError:       # 测试里以顶层模块导入（python -m pytest，CWD=仓库根）
    import ai_common
    import ai_digest

PLUGIN_NAME = "menu_navigation"

#: 本插件**真实所在目录名**。生产上插件目录可能不叫 menu_navigation（例如叫 caidandaohang），
#: 凡是要跟 plugin_store 下的目录名比对的判断都必须用它，不能用 PLUGIN_NAME（那是路由/数据目录名）。
SELF_DIR_NAME = Path(__file__).resolve().parent.name
#: 自身目录的 realpath：插件目录可能是软链（data/plugins/x -> 别处），此时
#: Path(__file__).resolve() 解析出的名字会与 plugin_store 下的目录名不同，
#: 所以判断是不是自己，要同时看 名字 与 realpath。
_SELF_DIR = Path(__file__).resolve().parent


def _is_self_dir(child: Path) -> bool:
    # 判断 plugin_store 下的某个目录是不是本插件自己（兼容软链安装）
    if child.name == SELF_DIR_NAME:
        return True
    try:
        return child.resolve() == _SELF_DIR
    except OSError:
        return False

#: 插件版本：与 metadata.yaml / CHANGELOG 顶部保持一致（tests/test_ai_compliance.py 会校验）
VERSION = "1.5.2"
# 触发指令（全匹配，避免误伤聊天内容）
MENU_COMMANDS = ("菜单", "菜单导航")
# 插件介绍：介绍各插件的具体功能（含菜单无法表达的"主动触发"功能）。
# 支持 `插件介绍`、`插件介绍 <插件名关键字>`。
INTRO_COMMANDS = ("插件介绍", "功能介绍", "插件说明", "插件详情")
# 插件介绍的内容格式变化时，强制重新生成（与菜单缓存互不影响）
INTRO_FORMAT_VERSION = 1
# 单个插件的介绍最多渲染多少行（防止某个插件把卡片撑爆）
INTRO_MAX_LINES = 60
# 纯文本兜底时的单条消息最大长度（默认值，实际按平台通道取值）
MAX_CHUNK = 1500
# 支持的 QQ 通道：官方族（WebSocket / Webhook）与非官方 OneBot（aiocqhttp）
OFFICIAL_NAMES = {"qq_official", "qq_official_webhook"}
ONEBOT_NAMES = {"aiocqhttp"}
# 各通道纯文本分片上限
TEXT_LIMITS = {"official": MAX_CHUNK, "onebot": 3000, "default": MAX_CHUNK}


def resolve_channel(event: AstrMessageEvent) -> str:
    """按平台适配器名解析通道：official / onebot / 其他空串。"""
    try:
        name = event.get_platform_name()
    except Exception:
        return ""
    if name in OFFICIAL_NAMES:
        return "official"
    if name in ONEBOT_NAMES:
        return "onebot"
    return ""
# 渲染失败后的冷却窗口：坏渲染环境下不要每次触发都重试几十秒。
RENDER_FAILURE_COOLDOWN = 300
# PNG 魔数，用于识别损坏/截断图片。
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
# 缓存格式变化时，强制重新生成 HTML 和图片
CACHE_FORMAT_VERSION = 9
# 图片尺寸：使用固定宽度，按内容估算高度，避免 QQ 文本长度限制
RENDER_WIDTH = 1200
MIN_RENDER_HEIGHT = 760
MAX_RENDER_HEIGHT = 12000
SETTINGS_KEY = "settings"
#: AI 能力用独立 KV，避免与菜单勾选互相覆盖（设计 §4.4）
AI_SETTINGS_KEY = "menu_ai_settings"
AI_DEFAULTS: dict = {
    "menu_ai_digest_enabled": True,
    "menu_ai_digest_max_chars": 600,
    "menu_ai_digest_scope": "group",          # group / all / off
    "menu_ai_tools_enabled": True,
    "menu_ai_tools_max_items": 40,
    "menu_ai_tools_max_chars": 1200,
}
EMOJI_FONT_SIZE = 109
BUNDLED_EMOJI_FONT = (
    Path(__file__).resolve().parent
    / "assets"
    / "fonts"
    / "NotoColorEmoji.ttf"
)

# Windows 常见浏览器/字体路径。非 Windows 平台上这些路径不存在，
# shutil.which / Path.is_file 会直接跳过，因此不影响原有行为。
_WINDOWS_BROWSER_CANDIDATES: Tuple[str, ...] = (
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Mozilla Firefox\firefox.exe",
    r"C:\Program Files (x86)\Mozilla Firefox\firefox.exe",
)


def _windows_extra_browsers() -> List[str]:
    """Windows 下额外尝试的浏览器绝对路径（含用户级 Chrome 安装）。"""
    items: List[str] = list(_WINDOWS_BROWSER_CANDIDATES)
    local_appdata = os.environ.get("LOCALAPPDATA")
    if local_appdata:
        items.insert(
            0,
            str(
                Path(local_appdata)
                / "Google"
                / "Chrome"
                / "Application"
                / "chrome.exe"
            ),
        )
    return items


def _windows_fonts_dir() -> Path:
    return Path(os.environ.get("WINDIR") or r"C:\Windows") / "Fonts"


def _windows_cjk_fonts(bold: bool) -> List[Tuple[str, int]]:
    """Windows 常见中文字体（路径, TTC face index）。"""
    fonts = _windows_fonts_dir()
    names = (
        ("msyhbd.ttc", "msyh.ttc", "simhei.ttf")
        if bold
        else ("msyh.ttc", "simhei.ttf", "simsun.ttc", "Deng.ttf")
    )
    return [(str(fonts / name), 0) for name in names]


def _windows_emoji_fonts() -> List[str]:
    """Windows 自带彩色 Emoji 字体。"""
    return [str(_windows_fonts_dir() / "seguiemj.ttf")]


_BULLET_RE = re.compile(r"^\s*(?:[-*+•●▪◦]\s+)")
_SEPARATOR_RE = re.compile(r"\s+(?:[─—–-]{1,3})\s+|\s*[：:]\s*")
_DIVIDER_RE = re.compile(r"^[\s\-_=─—–━]{3,}$")


def _is_valid_png(path: Path) -> bool:
    """基础 PNG 校验：文件存在且以 PNG 魔数开头，排除损坏/空白图。"""
    try:
        if not path.is_file() or path.stat().st_size <= 8:
            return False
        with path.open("rb") as handle:
            return handle.read(8) == PNG_MAGIC
    except OSError:
        return False

# HTML 渲染器和 Pillow 回退统一使用简体中文字体。Pillow 读取 TTC
# 时必须显式指定 SC face（NotoSansCJK 的 index=2），否则默认会加载
# 日文字库面，菜单中文会出现方框或字形错乱。
MENU_FONT_FAMILY = (
    '"Noto Sans CJK SC", "Noto Sans SC", "Source Han Sans SC", '
    '"WenQuanYi Zen Hei", "Microsoft YaHei", sans-serif'
)
EMOJI_FONT_FAMILY = (
    '"Menu Bundled Emoji", "Noto Color Emoji", '
    "sans-serif"
)

EMOJI_FALLBACKS = {
    "👥": "◆",
    "🔑": "◆",
    "🌙": "◆",
    "⚙️": "⚙",
    "🌸": "✦",
    "🎴": "▣",
    "📢": "◆",
    "🔗": "↗",
}

EMOJI_RANGES = (
    (0x1F000, 0x1FAFF),
    (0x2300, 0x23FF),
    (0x2600, 0x27BF),
    (0x2B00, 0x2BFF),
)


def _text_units(value: str) -> List[str]:
    """按近似字素切分，避免把 emoji 的变体选择符拆开。"""
    units: List[str] = []
    for char in str(value):
        if units and (
            unicodedata.combining(char)
            or "\ufe00" <= char <= "\ufe0f"
            or char == "\u20e3"
            or char == "\u200d"
            or units[-1].endswith("\u200d")
        ):
            units[-1] += char
        else:
            units.append(char)
    return units


def _is_emoji_unit(value: str) -> bool:
    """判断一个 grapheme 单元是否需要交给 Emoji 字体渲染。"""
    text = str(value or "")
    if not text:
        return False
    if "\ufe0f" in text or "\u20e3" in text or "\u200d" in text:
        return True
    return any(
        start <= ord(char) <= end
        for char in text
        for start, end in EMOJI_RANGES
    )


def _html_text(value: object) -> str:
    """转义菜单文字，并把 Emoji 单独交给 Emoji 字体。"""
    pieces = []
    for unit in _text_units(str(value or "")):
        escaped = html.escape(unit, quote=True)
        if _is_emoji_unit(unit):
            pieces.append(f'<span class="emoji">{escaped}</span>')
        else:
            pieces.append(escaped)
    return "".join(pieces)


def _draw_tracked(draw, xy, value: str, font, fill, tracking: float) -> None:
    cursor = float(xy[0])
    y = xy[1]
    for unit in _text_units(value):
        draw.text((round(cursor), y), unit, font=font, fill=fill)
        box = draw.textbbox((0, 0), unit, font=font)
        cursor += box[2] - box[0] + tracking


class MenuNavPlugin(Star):
    """菜单导航：扫描插件菜单摘要，按需生成并发送菜单图片。"""

    def __init__(self, context: Context, config: Optional[dict] = None) -> None:
        super().__init__(context, config)
        self._cache_lock = threading.Lock()
        self._cache_signature: Optional[str] = None
        self._cache_text: Optional[str] = None
        self._cache_image: Optional[Path] = None
        # 上次渲染失败的签名与时间：冷却窗口内直接回文本，避免反复重试。
        self._cache_failed_signature: Optional[str] = None
        self._cache_failed_at: Optional[float] = None
        # 插件介绍的独立缓存（与菜单互不影响）
        self._intro_signature: Optional[str] = None
        self._intro_text: Optional[str] = None
        self._intro_image: Optional[Path] = None
        self._intro_failed_signature: Optional[str] = None
        self._intro_failed_at: Optional[float] = None
        # None 表示整合全部插件；集合表示仅整合指定目录。
        self._enabled_plugins: Optional[set[str]] = None
        # AI 能力：配置缓存 + 摘要缓存锁 + 只读工具节流器
        self._ai_cache: Optional[dict] = None
        self._ai_digest_lock = threading.Lock()
        self._ai_throttle = ai_common.ToolThrottle(limit=5, window=60)
        try:
            self.context.register_web_api(
                f"/{PLUGIN_NAME}/config",
                self._web_config_get,
                ["GET"],
                "获取菜单导航配置",
            )
            self.context.register_web_api(
                f"/{PLUGIN_NAME}/config",
                self._web_config_set,
                ["POST"],
                "保存菜单导航配置",
            )
        except Exception as exc:
            logger.error("菜单导航注册 Web API 失败：%s", exc)

    async def initialize(self) -> None:
        await self._load_settings()
        # 不在启动阶段扫描插件或渲染图片，避免启动变慢；首次触发菜单时再按需处理。
        logger.info("菜单导航插件 已启动（菜单图片按需生成）")

    async def terminate(self) -> None:
        pass

    # ------------------------------------------------------------------
    def _plugin_store_path(self) -> Path:
        return Path(get_astrbot_plugin_path())

    def _cache_dir(self) -> Path:
        # 不额外依赖特定版本的路径 API；插件目录的上级就是 AstrBot/data。
        return self._plugin_store_path().parent / "plugin_data" / PLUGIN_NAME

    def _intro_cache_state_path(self) -> Path:
        """插件介绍的缓存状态（与菜单分开，避免互相顶掉签名）。"""
        return self._cache_dir() / "intro_cache.json"

    def _cache_state_path(self) -> Path:
        return self._cache_dir() / "cache.json"

    def _set_enabled_plugins(self, enabled: Optional[set[str]]) -> None:
        """更新内存筛选条件；只有筛选条件变化时才使图片缓存失效。"""
        normalized = None if enabled is None else set(enabled)
        with self._cache_lock:
            if self._enabled_plugins == normalized:
                return
            self._enabled_plugins = normalized
            self._cache_signature = None
            self._cache_text = None
            self._cache_image = None
            self._intro_signature = None
            self._intro_text = None
            self._intro_image = None

    async def _load_settings(self) -> None:
        """从 AstrBot KV 加载筛选设置；没有配置时默认整合全部插件。"""
        try:
            raw = await self.get_kv_data(SETTINGS_KEY, {}) or {}
        except Exception as exc:
            logger.warning("读取菜单导航配置失败，暂时整合全部插件：%s", exc)
            self._set_enabled_plugins(None)
            return
        if not isinstance(raw, dict):
            self._set_enabled_plugins(None)
            return
        include_all = raw.get("include_all", True)
        if not isinstance(include_all, bool):
            include_all = True
        selected = raw.get("enabled_plugins", [])
        if not isinstance(selected, list):
            selected = []
        normalized = {
            str(item).strip()
            for item in selected
            if str(item).strip()
        }
        self._set_enabled_plugins(None if include_all else normalized)

    def _plugin_catalog(self) -> List[Dict[str, object]]:
        """扫描可配置的插件目录，返回后台页面所需的简要信息。"""
        root = self._plugin_store_path()
        if not root.is_dir():
            return []
        catalog: List[Dict[str, object]] = []
        for child in sorted(root.iterdir(), key=lambda path: path.name.casefold()):
            if not child.is_dir() or child.name.startswith("."):
                continue
            if _is_self_dir(child):
                continue
            metadata, _ = self._read_metadata(child)
            menu_text, _ = self._read_menu(child, metadata)
            items = self._extract_menu_items(menu_text) if menu_text else []
            catalog.append(
                {
                    "directory": child.name,
                    "display_name": self._display_name(child, metadata),
                    "has_menu": bool(items),
                    "description": self._short_description(metadata),
                }
            )
        return catalog

    async def _web_config_get(self):
        await self._load_settings()
        catalog = self._plugin_catalog()
        with self._cache_lock:
            enabled = None if self._enabled_plugins is None else set(self._enabled_plugins)
        selected = [
            item["directory"]
            for item in catalog
            if enabled is None or item["directory"] in enabled
        ]
        return json_response(
            {
                "status": "success",
                "data": {
                    "settings": {
                        "include_all": enabled is None,
                        "enabled_plugins": selected,
                    },
                    "ai": await self._load_ai_settings(),
                    "plugins": catalog,
                },
            }
        )

    async def _web_config_set(self):
        payload = await request.json(default=None)
        if not isinstance(payload, dict):
            return error_response("请求体格式不正确")
        settings = payload.get("settings", payload)
        if not isinstance(settings, dict):
            return error_response("settings 必须是对象")

        try:
            current = await self.get_kv_data(SETTINGS_KEY, {}) or {}
        except Exception:
            current = {}
        if not isinstance(current, dict):
            current = {}
        include_all = settings.get("include_all", current.get("include_all", True))
        if not isinstance(include_all, bool):
            return error_response("include_all 必须是布尔值")
        selected = settings.get("enabled_plugins", current.get("enabled_plugins", []))
        if not isinstance(selected, list):
            return error_response("enabled_plugins 必须是列表")

        known = {
            str(item["directory"])
            for item in self._plugin_catalog()
            if item.get("directory")
        }
        normalized: List[str] = []
        for item in selected:
            directory = str(item).strip()
            if directory in known and directory not in normalized:
                normalized.append(directory)
        # 前端既可能发 {settings:{...}, ai:{...}}（平级），也可能把 ai 嵌进 settings：两种都要认
        ai_patch = payload.get("ai")
        if not isinstance(ai_patch, dict):
            ai_patch = settings.get("ai")
        if isinstance(ai_patch, dict):
            await self._save_ai_settings(ai_patch)
        try:
            await self.put_kv_data(
                SETTINGS_KEY,
                {
                    "include_all": include_all,
                    "enabled_plugins": normalized,
                },
            )
        except Exception as exc:
            logger.error("保存菜单导航配置失败：%s", exc, exc_info=True)
            return error_response(f"保存失败：{exc}")

        self._set_enabled_plugins(None if include_all else set(normalized))
        return json_response(
            {
                "status": "success",
                "data": {
                    "message": "菜单导航配置已保存并生效",
                    "settings": {
                        "include_all": include_all,
                        "enabled_plugins": normalized,
                    },
                },
            }
        )

    def _read_metadata(self, plugin_dir: Path) -> Tuple[dict, str]:
        """读取 metadata，并返回原始内容用于菜单版本指纹。"""
        for filename in ("metadata.yaml", "metadata.yml"):
            path = plugin_dir / filename
            if not path.is_file():
                continue
            try:
                raw = path.read_text(encoding="utf-8")
                data = yaml.safe_load(raw)
                return (data if isinstance(data, dict) else {}), raw
            except (OSError, UnicodeError, yaml.YAMLError):
                return {}, ""
        return {}, ""

    def _read_menu(self, plugin_dir: Path, metadata: dict) -> Tuple[Optional[str], str]:
        """读取插件菜单：优先 menu.md，其次 metadata 的 menu 字段。"""
        menu_file = plugin_dir / "menu.md"
        if menu_file.is_file():
            try:
                raw = menu_file.read_text(encoding="utf-8")
                text = raw.strip()
                if text:
                    return text, raw
            except (OSError, UnicodeError):
                pass

        menu = metadata.get("menu")
        if isinstance(menu, str) and menu.strip():
            return menu.strip(), json.dumps(menu, ensure_ascii=False)
        if isinstance(menu, list):
            lines = []
            for item in menu:
                if isinstance(item, dict):
                    command = str(
                        item.get("command") or item.get("name") or ""
                    ).strip()
                    description = str(
                        item.get("description") or item.get("desc") or ""
                    ).strip()
                    if command:
                        lines.append(
                            f"{command} ─ {description}" if description else command
                        )
                elif str(item).strip():
                    lines.append(str(item).strip())
            text = "\n".join(lines).strip()
            if text:
                return text, json.dumps(menu, ensure_ascii=False, sort_keys=True)
        return None, ""

    def _read_intro(self, plugin_dir: Path, metadata: dict) -> Tuple[Optional[str], str]:
        """读取插件介绍：优先 `intro.md`，其次 metadata 的 `intro` 字段。

        与菜单不同，这里**保留完整富文本**（分组标题 + 条目），因为插件介绍要
        表达"菜单表达不了的东西"（例如定时推送、后台巡检这类主动触发的功能）。
        """
        intro_file = plugin_dir / "intro.md"
        if intro_file.is_file():
            try:
                raw = intro_file.read_text(encoding="utf-8")
                text = raw.strip()
                if text:
                    return text, raw
            except (OSError, UnicodeError):
                pass

        intro = metadata.get("intro")
        if isinstance(intro, str) and intro.strip():
            return intro.strip(), json.dumps(intro, ensure_ascii=False)
        if isinstance(intro, list):
            lines: List[str] = []
            for item in intro:
                if isinstance(item, dict):
                    title = str(item.get("title") or item.get("section") or "").strip()
                    if title:
                        lines.append(f"## {title}")
                    entries = item.get("items") or item.get("features") or []
                    for entry in entries if isinstance(entries, list) else []:
                        text = str(entry).strip()
                        if text:
                            lines.append(f"- {text}")
                elif str(item).strip():
                    lines.append(str(item).strip())
            payload = "\n".join(lines).strip()
            if payload:
                return payload, json.dumps(intro, ensure_ascii=False, sort_keys=True)
        return None, ""

    @classmethod
    def _extract_intro_items(cls, text: str) -> List[Dict[str, str]]:
        """把介绍文本解析成渲染条目：分组标题单独成行，条目按"指令 ─ 说明"切分。"""
        items: List[Dict[str, str]] = []
        for raw_line in str(text or "").splitlines():
            line = " ".join(raw_line.split()).strip()
            if not line or _DIVIDER_RE.match(line):
                continue
            heading = re.match(r"^#{1,6}\s*(.+)$", line)
            if heading:
                items.append({"command": f"◆ {heading.group(1).strip()}", "description": ""})
                continue
            is_bullet = bool(_BULLET_RE.match(line))
            body = _BULLET_RE.sub("", line, count=1).strip() if is_bullet else line
            if not body:
                continue
            # 只有项目符号行才按"指令 ─ 说明"切分；普通段落整行保留，
            # 避免把说明性文字里的冒号当成分隔符切碎。
            if is_bullet:
                parts = _SEPARATOR_RE.split(body, maxsplit=1)
                command = parts[0].strip().strip("`")
                description = parts[1].strip() if len(parts) > 1 else ""
            else:
                command, description = body.strip().strip("`"), ""
            if not command or len(command) > 120:
                continue
            if len(description) > 180:
                description = description[:180] + "…"
            items.append({"command": command, "description": description})
            if len(items) >= INTRO_MAX_LINES:
                break
        return items

    def _collect_intro_snapshot(
        self, filter_text: str = ""
    ) -> Tuple[str, str, List[Dict[str, object]]]:
        """扫描各插件介绍，返回（指纹, 纯文本, 渲染结构）。"""
        root = self._plugin_store_path()
        keyword = " ".join(str(filter_text or "").split()).casefold()
        if not root.is_dir():
            return (
                self._signature([], getattr(self, "_enabled_plugins", None)),
                "🌸 ELYSIAN PINK PEARL · 插件介绍\n╭──────────────╮\n（未找到插件目录）\n╰──────────────╯",
                [],
            )

        source: List[Dict[str, str]] = []
        plugins: List[Dict[str, object]] = []
        enabled = getattr(self, "_enabled_plugins", None)
        for child in sorted(root.iterdir(), key=lambda path: path.name.casefold()):
            if not child.is_dir() or child.name.startswith("."):
                continue
            # 与菜单不同：插件介绍把本插件自己也算进去（用户同样需要知道菜单怎么用）
            if enabled is not None and child.name not in enabled:
                continue
            metadata, metadata_raw = self._read_metadata(child)
            intro_text, intro_raw = self._read_intro(child, metadata)
            display_name = self._display_name(child, metadata)
            if keyword and keyword not in child.name.casefold() and keyword not in display_name.casefold():
                continue
            items = self._extract_intro_items(intro_text) if intro_text else []
            fallback = " ".join(str(metadata.get("desc") or metadata.get("short_desc") or "").split())
            repo = " ".join(str(metadata.get("repo") or "").split())
            source.append(
                {
                    "directory": child.name,
                    "metadata": metadata_raw,
                    "intro": intro_raw,
                }
            )
            if not items and not fallback:
                continue
            plugins.append(
                {
                    "display_name": display_name,
                    "items": items,
                    "fallback": fallback,
                    "repo": repo,
                }
            )

        signature = hashlib.sha256(
            json.dumps(
                {
                    "format": INTRO_FORMAT_VERSION,
                    "menu_format": CACHE_FORMAT_VERSION,
                    "keyword": keyword,
                    "enabled_plugins": (None if enabled is None else sorted(enabled)),
                    "plugins": source,
                },
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()

        if not plugins:
            empty = (
                f"（没有匹配「{filter_text}」的插件）"
                if keyword
                else "（暂未发现可介绍的插件）"
            )
            return (
                signature,
                "🌸 ELYSIAN PINK PEARL · 插件介绍\n╭──────────────╮\n"
                f"{empty}\n╰──────────────╯",
                [],
            )
        return signature, self._summary_intro_text(plugins), plugins

    @staticmethod
    def _summary_intro_text(plugins: List[Dict[str, object]]) -> str:
        parts = [
            "🌸 ELYSIAN PINK PEARL · 插件介绍",
            "╭──────────────╮",
        ]
        for plugin in plugins:
            parts.append(f"【{plugin['display_name']}】")
            items = plugin["items"]
            if items:
                for item in items:
                    command = str(item.get("command") or "")
                    description = str(item.get("description") or "")
                    if command.startswith("◆ "):
                        parts.append(command)
                        continue
                    parts.append(f"• {command}" + (f" ─ {description}" if description else ""))
            elif plugin.get("fallback"):
                parts.append(f"• {plugin['fallback']}")
            if plugin.get("repo"):
                parts.append(f"🔗 开源：{plugin['repo']}")
            parts.append("")
        parts.append("╰──────────────╯")
        return "\n".join(parts).rstrip()

    def _ensure_intro_image(
        self, filter_text: str = ""
    ) -> Tuple[Optional[Path], str]:
        """与 `_ensure_menu_image` 同构：命中缓存复用图片，失败给纯文本兜底。"""
        with self._cache_lock:
            try:
                signature, text, plugins = self._collect_intro_snapshot(filter_text)
            except Exception as exc:  # noqa: BLE001
                logger.warning("插件介绍扫描失败，改用纯文本：%s", exc, exc_info=True)
                return None, "（插件介绍生成失败，请稍后重试）"

            if (
                signature == self._intro_signature
                and self._intro_image is not None
                and self._intro_image.is_file()
            ):
                return self._intro_image, self._intro_text or text

            cached_image = self._load_cached_image(
                signature,
                image_name="intro.png",
                state_path=self._intro_cache_state_path(),
                format_version=INTRO_FORMAT_VERSION,
            )
            if cached_image is not None:
                self._intro_signature = signature
                self._intro_text = text
                self._intro_image = cached_image
                return cached_image, text

            if not plugins:
                self._intro_signature = signature
                self._intro_text = text
                self._intro_image = None
                return None, text

            if (
                signature == self._intro_failed_signature
                and self._intro_failed_at is not None
                and time.monotonic() - self._intro_failed_at < RENDER_FAILURE_COOLDOWN
            ):
                return None, text

            try:
                image_path = self._render_image(plugins, stem="intro")
            except Exception as exc:  # noqa: BLE001
                logger.warning("插件介绍渲染异常，改用纯文本：%s", exc, exc_info=True)
                image_path = None
            self._intro_signature = signature
            self._intro_text = text
            self._intro_image = image_path
            if image_path is not None:
                self._intro_failed_at = None
                self._intro_failed_signature = None
                try:
                    self._save_cache_state(
                        signature,
                        image_name="intro.png",
                        state_path=self._intro_cache_state_path(),
                        format_version=INTRO_FORMAT_VERSION,
                    )
                except OSError as exc:
                    logger.warning("插件介绍缓存状态保存失败：%s", exc)
            else:
                self._intro_failed_at = time.monotonic()
                self._intro_failed_signature = signature
            return image_path, text

    @staticmethod
    def _display_name(plugin_dir: Path, metadata: dict) -> str:
        value = str(
            metadata.get("display_name")
            or metadata.get("name")
            or plugin_dir.name
        )
        return " ".join(value.split())

    @staticmethod
    def _short_description(metadata: dict) -> str:
        value = metadata.get("short_desc") or metadata.get("desc") or ""
        text = " ".join(str(value).split())
        return text[:120] + ("…" if len(text) > 120 else "")

    @staticmethod
    def _is_scope(line: str) -> bool:
        """判断是否为分组标题（如「👥 所有人可用」「🌙 仅管理员」）。

        注意：**指令行**本身也可能带「管理员 / 所有人」等词
        （例如 `• @某人 绑定cf ─ 管理员代绑定（仅后台管理员）`）。
        带项目符号或分隔符的行一定是指令行，不能当标题，否则整条指令会在
        解析时被 `continue` 吞掉，新功能就进不了菜单。
        """
        text = line.strip()
        if not text:
            return False
        if _BULLET_RE.match(text) or _SEPARATOR_RE.search(text):
            return False
        if "管理员" in text:
            return True
        return "所有人" in text and ("用" in text or "可" in text)

    @staticmethod
    def _scope_label(line: str) -> str:
        if "管理员" in line:
            return "🌙 仅管理员"
        return "👥 所有人可用"

    @classmethod
    def _extract_menu_items(cls, text: str) -> List[Dict[str, str]]:
        """从 menu.md 中提取指令行，丢弃标题、提示、分隔线等长篇说明。"""
        items: List[Dict[str, str]] = []
        scope = ""
        for raw_line in text.splitlines():
            line = " ".join(raw_line.split()).strip()
            if not line:
                continue
            # Markdown 表格行：| 指令 | 权限 | 说明 |（BUG-030：守卫插件就是这种写法）
            if line.startswith("|") and line.count("|") >= 2:
                cells = [cell.strip() for cell in line.strip("|").split("|")]
                if cells and all(set(cell) <= set("-: ") for cell in cells):
                    continue                                  # |---|---| 分隔行
                if not cells or not cells[0]:
                    continue
                if cells[0].strip('` ').lower() in {'指令', '命令', '功能', 'command'}:
                    continue                                  # 表头行
                command = cells[0].strip('` ')
                rest = [cell for cell in cells[1:] if cell]
                permission = ''
                if rest and any(key in rest[0] for key in ('管理员', '所有人')):
                    permission = rest.pop(0)
                description = ' / '.join(rest)
                if not command or len(command) > 120:
                    continue
                if '管理员' in permission:
                    item_scope = '🌙 仅管理员'
                elif permission:
                    item_scope = '👥 所有人可用'
                else:
                    item_scope = scope or '👥 所有人可用'
                items.append(
                    {
                        'scope': item_scope,
                        'command': command,
                        'description': description[:180]
                        + ('…' if len(description) > 180 else ''),
                    }
                )
                continue
            if cls._is_scope(line):
                scope = cls._scope_label(line)
                continue
            if _DIVIDER_RE.fullmatch(line):
                continue
            if line.startswith(("#", "提示", "说明", "⚙️", "🔗")):
                continue

            has_bullet = bool(_BULLET_RE.match(line))
            if has_bullet:
                line = _BULLET_RE.sub("", line, count=1).strip()
            separator = _SEPARATOR_RE.search(line)
            # README 中允许不写项目符号，但没有分隔符的普通标题不应被当成指令。
            if not has_bullet and separator is None:
                continue
            if not line:
                continue

            command = line
            description = ""
            if separator is not None:
                command = line[: separator.start()].strip()
                description = line[separator.end() :].strip()
            command = command.strip("` ")
            if not command or len(command) > 120:
                continue
            items.append(
                {
                    "scope": scope,
                    "command": command,
                    "description": description[:180]
                    + ("…" if len(description) > 180 else ""),
                }
            )
        return items

    @staticmethod
    def _signature(
        source: List[Dict[str, str]], enabled: Optional[set[str]] = None
    ) -> str:
        payload = json.dumps(
            {
                "format": CACHE_FORMAT_VERSION,
                "enabled_plugins": (
                    None if enabled is None else sorted(enabled)
                ),
                "plugins": source,
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(payload).hexdigest()

    def _collect_snapshot(self) -> Tuple[str, str, List[Dict[str, object]]]:
        """扫描当前插件菜单，返回指纹、纯文本摘要和 HTML 所需结构。"""
        root = self._plugin_store_path()
        if not root.is_dir():
            text = (
                "🌸 ELYSIAN PINK PEARL · 菜单导航\n"
                "╭──────────────╮\n"
                "（未找到插件目录）\n"
                "╰──────────────╯"
            )
            return self._signature([]), text, []

        source: List[Dict[str, str]] = []
        plugins: List[Dict[str, object]] = []
        enabled = getattr(self, "_enabled_plugins", None)
        for child in sorted(root.iterdir(), key=lambda path: path.name.casefold()):
            if not child.is_dir() or child.name.startswith("."):
                continue
            # 这里**不再跳过自己**，且自己不受 WebUI 勾选影响：菜单导航自己的
            # 「菜单 / 插件介绍」必须始终出现在聚合菜单里，否则「插件介绍」入口
            # 会在用户只勾选部分插件时消失（WebUI 插件列表仍跳过自己）。
            if (
                enabled is not None
                and child.name not in enabled
                and not _is_self_dir(child)
            ):
                continue

            metadata, metadata_raw = self._read_metadata(child)
            menu_text, menu_raw = self._read_menu(child, metadata)
            display_name = self._display_name(child, metadata)
            repo = " ".join(str(metadata.get("repo") or "").split())
            items = self._extract_menu_items(menu_text) if menu_text else []
            fallback = self._short_description(metadata)

            # 即使插件暂时没有 menu.md，也把它纳入指纹；以后补充菜单时下一次触发即可更新。
            # intro.md 原文也要进指纹：否则改了插件介绍，注入摘要还是旧的（子代理审计 P2-3）
            _intro_text, intro_raw = self._read_intro(child, metadata)
            source.append(
                {
                    "directory": child.name,
                    "metadata": metadata_raw,
                    "menu": menu_raw,
                    "intro": intro_raw,
                }
            )
            if not items and not fallback and not repo:
                continue
            # 每个插件的分区里都补一条"本插件介绍"指令：菜单里出现的指令必须
            # 都是"用户发送后会触发功能"的，插件介绍正好属于这一类。
            if not any("插件介绍" in str(item.get("command") or "") for item in items):
                items = self._with_intro_item(items, display_name)
            plugins.append(
                {
                    "display_name": display_name,
                    "items": items,
                    "fallback": fallback,
                    "repo": repo,
                }
            )

        signature = self._signature(source, enabled)
        if not plugins:
            empty_text = (
                "（暂未发现提供菜单的插件）"
                if not source
                else "（已启用插件均未提供可识别菜单）"
            )
            return (
                signature,
                "🌸 ELYSIAN PINK PEARL · 菜单导航\n"
                "╭──────────────╮\n"
                f"{empty_text}\n"
                "╰──────────────╯",
                [],
            )
        text = self._summary_text(plugins)
        return signature, text, plugins

    @staticmethod
    def _with_intro_item(
        items: List[Dict[str, str]], display_name: str
    ) -> List[Dict[str, str]]:
        """把"本插件介绍"条目插到该插件**第一个分组**的末尾。

        注意不能简单追加到分区末尾：像 acmer 这类菜单最后一个分组是「仅管理员」，
        追加到末尾会让一条人人可用的指令显示在管理员分组里。
        """
        entry = {
            "command": f"插件介绍 {display_name}",
            "description": "查看本插件的完整功能介绍",
            "scope": "",
        }
        if not items:
            entry["scope"] = "👥 所有人可用"
            return [entry]
        first_scope = str(items[0].get("scope") or "")
        entry["scope"] = first_scope or "👥 所有人可用"
        # 第一个分组的范围（后面全是其它分组，不能越界插进去）
        group_end = len(items)
        for index, item in enumerate(items):
            if str(item.get("scope") or "") != first_scope:
                group_end = index
                break
        # 优先紧跟该插件自己的「XX菜单」条目：菜单入口和"本插件介绍"放一起最好找；
        # 没有菜单条目时，退到第一个分组的末尾（绝不落到管理员等其它分组里）。
        insert_at = group_end
        for index in range(group_end):
            if "菜单" in str(items[index].get("command") or ""):
                insert_at = index + 1
        return list(items[:insert_at]) + [entry] + list(items[insert_at:])

    @staticmethod
    def _summary_text(plugins: List[Dict[str, object]]) -> str:
        parts = [
            "🌸 ELYSIAN PINK PEARL · 菜单导航",
            "╭──────────────╮",
        ]
        for plugin in plugins:
            parts.append(f"【{plugin['display_name']}】")
            items = plugin["items"]
            if items:
                last_scope = None
                for item in items:
                    scope = item.get("scope") or ""
                    if scope and scope != last_scope:
                        parts.append(scope)
                        last_scope = scope
                    line = f"• {item['command']}"
                    if item.get("description"):
                        line += f" ─ {item['description']}"
                    parts.append(line)
            elif plugin.get("fallback"):
                parts.append(f"• {plugin['fallback']}")
            else:
                parts.append("• （未提供可识别的菜单指令）")
            if plugin.get("repo"):
                parts.append(f"🔗 开源：{plugin['repo']}")
            parts.append("")
        parts.append("╰──────────────╯")
        return "\n".join(parts).rstrip()

    # ------------------------------------------------------------------
    @staticmethod
    def _estimate_render_height(plugins: List[Dict[str, object]]) -> int:
        lines = 5
        for plugin in plugins:
            lines += 3
            items = plugin["items"]
            if items:
                for item in items:
                    content_length = len(item["command"]) + len(item.get("description") or "")
                    lines += max(1, (content_length + 38) // 39)
            else:
                lines += 2
            if plugin.get("repo"):
                lines += 2
        return max(MIN_RENDER_HEIGHT, min(MAX_RENDER_HEIGHT, 120 + lines * 46))

    @staticmethod
    def _html_for_snapshot(plugins: List[Dict[str, object]]) -> str:
        cards: List[str] = []
        bundled_emoji_face = ""
        if BUNDLED_EMOJI_FONT.is_file():
            try:
                font_url = BUNDLED_EMOJI_FONT.as_uri()
            except ValueError:
                font_url = ""
            if font_url:
                bundled_emoji_face = f"""
    @font-face {{
      font-family: "Menu Bundled Emoji";
      src: url("{font_url}") format("truetype");
      font-weight: normal;
      font-style: normal;
      font-display: block;
    }}
"""
        for plugin in plugins:
            rows: List[str] = []
            items = plugin["items"]
            if items:
                last_scope = None
                for item in items:
                    scope = item.get("scope") or ""
                    if scope and scope != last_scope:
                        rows.append(f'<div class="scope">{_html_text(scope)}</div>')
                        last_scope = scope
                    description = item.get("description") or ""
                    rows.append(
                        '<div class="item">'
                        f'<span class="command">{_html_text(item["command"])}</span>'
                        + (
                            f'<span class="description">{_html_text(description)}</span>'
                            if description
                            else ""
                        )
                        + "</div>"
                    )
            elif plugin.get("fallback"):
                rows.append(
                    f'<div class="empty">{_html_text(plugin["fallback"])}</div>'
                )
            else:
                rows.append('<div class="empty">未提供可识别的菜单指令</div>')
            if plugin.get("repo"):
                repo = html.escape(str(plugin["repo"]), quote=True)
                rows.append(
                    f'<div class="repo">{_html_text("🔗 开源：")}<span>{repo}</span></div>'
                )
            cards.append(
                '<section class="plugin">'
                f'<h2>{_html_text(plugin["display_name"])}</h2>'
                f'{"".join(rows)}'
                "</section>"
            )

        body = "".join(cards) or '<div class="empty global">暂未发现提供菜单的插件</div>'
        return f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <title>菜单导航</title>
  <style>
    * {{ box-sizing: border-box; }}
    html, body {{ margin: 0; padding: 0; background: #21162d; }}
    {bundled_emoji_face}
    body {{ color: #4c315b; font-family: {MENU_FONT_FAMILY}; font-variant-east-asian: simplified; text-rendering: optimizeLegibility; -webkit-font-smoothing: antialiased; }}
    .emoji {{ font-family: {EMOJI_FONT_FAMILY}; font-variant-emoji: emoji; font-weight: normal; letter-spacing: 0; }}
    .page {{ width: {RENDER_WIDTH}px; margin: 0 auto; padding: 46px 56px 56px; position: relative; overflow: hidden;
      background:
        radial-gradient(circle at 94% 8%, rgba(255,177,218,.28), transparent 24%),
        radial-gradient(circle at 6% 88%, rgba(145,223,247,.22), transparent 26%),
        linear-gradient(135deg,#24142f 0%,#382044 52%,#213847 100%); }}
    .page:before {{ content:""; position:absolute; inset:0; opacity:.2; pointer-events:none;
      background-image:linear-gradient(120deg,transparent 0 46%,rgba(255,255,255,.18) 47%,transparent 48%),
        linear-gradient(60deg,transparent 0 72%,rgba(255,192,226,.12) 73%,transparent 74%);
      background-size:180px 180px,220px 220px; mask-image:linear-gradient(to bottom,black,transparent 90%); }}
    .page:after {{ content:"✿"; position:absolute; right:78px; top:84px; color:rgba(255,225,241,.62);
      font-size:54px; transform:rotate(14deg); pointer-events:none; }}
    .header {{ position:relative; z-index:1; margin-bottom: 34px; }}
    .eyebrow {{ color:#ffd2e9; font-size:14px; font-weight:800; line-height:1.5; letter-spacing:3.6px; text-shadow:0 0 16px rgba(255,170,216,.45); }}
    .title {{ color: #fff7fb; font-size: 38px; font-weight: 900; line-height:1.4; letter-spacing: 1.6px; margin-top:8px;
      text-shadow:0 3px 20px rgba(255,137,195,.45); }}
    .subtitle {{ color: #f2d8e8; font-size: 17px; line-height:1.65; letter-spacing:.3px; margin-top: 10px; }}
    .plugin {{ position:relative; overflow:hidden; margin: 0 0 25px; padding: 27px 32px 30px;
      background:linear-gradient(145deg,rgba(255,252,255,.98),rgba(255,230,244,.93));
      border: 1px solid rgba(255,211,235,.92); border-radius: 18px;
      box-shadow: 0 16px 34px rgba(20,8,35,.28), inset 0 0 26px rgba(255,255,255,.65); }}
    .plugin:before {{ content:""; position:absolute; left:0; top:0; bottom:0; width:5px;
      background:linear-gradient(#df6c9e,#b4eaf1); box-shadow:0 0 18px rgba(223,108,158,.7); }}
    h2 {{ margin: 0 0 20px; color: #51315d; font-size: 25px; line-height:1.4; font-weight:900; letter-spacing:.5px; }}
    .scope {{ margin: 16px 0 10px; color: #8d5f82; font-size: 16px; line-height:1.5; font-weight: 800; letter-spacing:.45px; }}
    .item {{ display: flex; gap: 18px; align-items: baseline; padding: 8px 0; font-size: 19px; line-height: 1.72; letter-spacing:.3px; }}
    .command {{ color: #c44786; font-weight: 800; letter-spacing:.45px; white-space: pre-wrap; overflow-wrap: anywhere; }}
    .description {{ color: #705276; letter-spacing:.3px; overflow-wrap: anywhere; }}
    .repo {{ margin-top: 18px; color: #7a6a86; font-size: 14px; line-height:1.6; letter-spacing:.25px; overflow-wrap: anywhere; }}
    .repo span {{ color: #6c93a8; }}
    .empty {{ color: #a17a95; font-size: 17px; }}
    .global {{ padding: 30px; background:rgba(255,252,255,.96); border-radius: 16px; }}
  </style>
</head>
<body>
  <main class="page">
    <header class="header">
      <div class="eyebrow">ELYSIAN // PINK PEARL MENU</div>
      <div class="title">{_html_text("🌸 菜单导航")}</div>
      <div class="subtitle">已收录各插件可用指令 · 发送“菜单”查看</div>
    </header>
    {body}
  </main>
</body>
</html>
"""

    @staticmethod
    def _find_renderers() -> List[Tuple[str, str]]:
        """按优先级返回可用的 HTML 渲染器。"""
        configured = (
            os.environ.get("MENU_NAVIGATION_RENDERER")
            or os.environ.get("MENU_NAVIGATION_BROWSER")
            or os.environ.get("MENU_NAVIGATION_CHROME")
        )
        candidates = [configured] if configured else []
        candidates.extend(
            [
                "chromium",
                "chromium-browser",
                "google-chrome",
                "google-chrome-stable",
                "firefox",
                "wkhtmltoimage",
            ]
        )
        candidates.extend(_windows_extra_browsers())
        renderers: List[Tuple[str, str]] = []
        seen = set()
        for candidate in candidates:
            if not candidate:
                continue
            if candidate.lower() in {"pillow", "pil"}:
                renderers.append(("pillow", "pillow"))
                continue
            path = shutil.which(candidate)
            if not path or path in seen:
                continue
            seen.add(path)
            name = Path(path).name.lower()
            if "firefox" in name:
                kind = "firefox"
            elif "wkhtmltoimage" in name:
                kind = "wkhtmltoimage"
            else:
                # Chromium、Chrome、Edge、Brave 等均支持这组 headless 参数。
                kind = "chromium"
            renderers.append((kind, path))
        return renderers

    @staticmethod
    def _font_index_from_env(default: int = 0) -> int:
        try:
            return max(
                0,
                int(os.environ.get("MENU_NAVIGATION_FONT_INDEX", default)),
            )
        except (TypeError, ValueError):
            return max(0, default)

    @staticmethod
    def _find_cjk_font_spec(*, bold: bool = False) -> Tuple[Optional[str], int]:
        """返回真正的简体中文字体路径及 TTC face index。"""
        configured = os.environ.get("MENU_NAVIGATION_FONT")
        if configured and Path(configured).is_file():
            default_index = (
                2
                if Path(configured).suffix.casefold() == ".ttc"
                and "NotoSansCJK" in Path(configured).name
                else 0
            )
            return configured, MenuNavPlugin._font_index_from_env(default_index)

        fc_match = shutil.which("fc-match")
        if fc_match:
            style = "Bold" if bold else "Regular"
            queries = (
                f"Noto Sans CJK SC:style={style}",
                "Noto Sans CJK SC",
                ":lang=zh-cn",
            )
            for query in queries:
                try:
                    result = subprocess.run(
                        [
                            fc_match,
                            "-f",
                            "%{file}|%{index}",
                            query,
                        ],
                        capture_output=True,
                        text=True,
                        timeout=5,
                        check=False,
                    )
                    path_text, _, index_text = (
                        result.stdout.strip().partition("|")
                    )
                    if result.returncode != 0 or not Path(path_text).is_file():
                        continue
                    try:
                        index = int(index_text or "0")
                    except ValueError:
                        index = 0
                    return path_text, max(0, index)
                except (OSError, subprocess.SubprocessError):
                    break

        if bold:
            candidates = [
                ("/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc", 2),
                ("/usr/share/fonts/opentype/noto/NotoSansCJK-Medium.ttc", 2),
                ("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc", 2),
                ("/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc", 0),
            ]
        else:
            candidates = [
                ("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc", 2),
                ("/usr/share/fonts/opentype/noto/NotoSansCJK-Medium.ttc", 2),
                ("/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc", 0),
                ("/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf", 0),
            ]
        candidates.extend(_windows_cjk_fonts(bold))
        for path, index in candidates:
            if Path(path).is_file():
                return path, index
        return None, 0

    @staticmethod
    def _find_cjk_font() -> Optional[str]:
        """兼容旧调用方，只返回字体路径。"""
        path, _ = MenuNavPlugin._find_cjk_font_spec()
        return path

    @staticmethod
    def _emoji_font_index_from_env(default: int = 0) -> int:
        try:
            return max(
                0,
                int(
                    os.environ.get(
                        "MENU_NAVIGATION_EMOJI_FONT_INDEX", default
                    )
                ),
            )
        except (TypeError, ValueError):
            return max(0, default)

    @staticmethod
    def _find_emoji_font_spec() -> Tuple[Optional[str], int]:
        """优先使用插件内置 Emoji 字体，再尝试系统字体。"""
        configured = os.environ.get("MENU_NAVIGATION_EMOJI_FONT")
        if configured:
            configured_path = Path(configured).expanduser()
            if configured_path.is_file():
                return (
                    str(configured_path),
                    MenuNavPlugin._emoji_font_index_from_env(),
                )

        if BUNDLED_EMOJI_FONT.is_file():
            return str(BUNDLED_EMOJI_FONT), 0

        fc_match = shutil.which("fc-match")
        if fc_match:
            try:
                result = subprocess.run(
                    [
                        fc_match,
                        "-f",
                        "%{file}|%{index}",
                        "Noto Color Emoji",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
                path_text, _, index_text = (
                    result.stdout.strip().partition("|")
                )
                if result.returncode == 0 and Path(path_text).is_file():
                    try:
                        index = int(index_text or "0")
                    except ValueError:
                        index = 0
                    return path_text, max(0, index)
            except (OSError, subprocess.SubprocessError):
                pass

        for path in (
            "/usr/share/fonts/truetype/noto/NotoColorEmoji.ttf",
            "/usr/share/fonts/opentype/noto/NotoColorEmoji.ttf",
            "/usr/share/fonts/noto/NotoColorEmoji.ttf",
            *_windows_emoji_fonts(),
        ):
            if Path(path).is_file():
                return path, 0
        return None, 0

    @staticmethod
    def _find_emoji_font_path() -> Optional[str]:
        """返回可用于 Pillow 的 Emoji 字体路径。"""
        path, _ = MenuNavPlugin._find_emoji_font_spec()
        return path

    @staticmethod
    def _load_emoji_font(image_font_module):
        """加载固定像素面的彩色 Emoji 字体。"""
        path, index = MenuNavPlugin._find_emoji_font_spec()
        if not path:
            return None
        # Noto Color Emoji 在不同 Pillow 版本中通常只能加载固定的
        # CBDT/CBLC 像素面；从首选尺寸开始逐个尝试，兼容其他字体。
        for size in (
            EMOJI_FONT_SIZE,
            128,
            96,
            72,
            64,
            48,
            32,
        ):
            try:
                return image_font_module.truetype(path, size, index=index)
            except (OSError, ValueError):
                continue
        return None

    @staticmethod
    def _run_external_renderer(
        kind: str,
        executable: str,
        html_path: Path,
        image_path: Path,
        height: int,
    ) -> bool:
        if kind == "firefox":
            command = [
                executable,
                "--headless",
                "--no-remote",
                "--screenshot",
                str(image_path),
                "--window-size",
                f"{RENDER_WIDTH},{height}",
                html_path.as_uri(),
            ]
        elif kind == "wkhtmltoimage":
            command = [
                executable,
                "--quiet",
                "--enable-local-file-access",
                "--width",
                str(RENDER_WIDTH),
                "--height",
                str(height),
                html_path.as_uri(),
                str(image_path),
            ]
        else:
            command = [
                executable,
                "--headless",
                "--disable-gpu",
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--hide-scrollbars",
                "--no-first-run",
                "--no-default-browser-check",
                "--force-device-scale-factor=1",
                "--allow-file-access-from-files",
                f"--window-size={RENDER_WIDTH},{height}",
                f"--screenshot={image_path}",
                html_path.as_uri(),
            ]
        try:
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        return (
            result.returncode == 0
            and image_path.is_file()
            and image_path.stat().st_size > 0
        )

    @classmethod
    def _render_with_pillow(
        cls,
        plugins: List[Dict[str, object]],
        image_path: Path,
    ) -> bool:
        """没有浏览器时，用 Pillow 将同一份摘要绘制为 PNG。"""
        try:
            from PIL import Image as PILImage
            from PIL import ImageDraw, ImageFont
        except ImportError:
            return False

        regular_spec = cls._find_cjk_font_spec()
        bold_spec = cls._find_cjk_font_spec(bold=True)
        if not regular_spec[0] or not bold_spec[0]:
            return False
        try:
            title_font = ImageFont.truetype(
                bold_spec[0], 36, index=bold_spec[1]
            )
            subtitle_font = ImageFont.truetype(
                regular_spec[0], 17, index=regular_spec[1]
            )
            plugin_font = ImageFont.truetype(
                bold_spec[0], 25, index=bold_spec[1]
            )
            scope_font = ImageFont.truetype(
                bold_spec[0], 16, index=bold_spec[1]
            )
            item_font = ImageFont.truetype(
                regular_spec[0], 19, index=regular_spec[1]
            )
            repo_font = ImageFont.truetype(
                regular_spec[0], 14, index=regular_spec[1]
            )
        except (OSError, ValueError):
            return False

        emoji_font = cls._load_emoji_font(ImageFont)
        measure_image = PILImage.new("RGB", (1, 1), "white")
        measure_draw = ImageDraw.Draw(measure_image)
        emoji_cache = {}

        def line_height(font) -> int:
            box = measure_draw.textbbox((0, 0), "菜单导航Ag", font=font)
            return max(22, box[3] - box[1] + 8)

        def emoji_target_height(font) -> int:
            font_size = getattr(font, "size", 0)
            if isinstance(font_size, int) and font_size > 0:
                return font_size
            box = measure_draw.textbbox((0, 0), "Ag", font=font)
            return max(1, box[3] - box[1])

        def render_emoji(unit: str, target_height: int):
            """在高分辨率透明画布绘制 Emoji，再缩放到目标字号。"""
            cache_key = (unit, target_height)
            if cache_key in emoji_cache:
                return emoji_cache[cache_key]
            if emoji_font is None:
                emoji_cache[cache_key] = None
                return None
            try:
                bbox = emoji_font.getbbox(unit)
                advance = max(1, int(round(emoji_font.getlength(unit))))
                bbox_width = max(1, bbox[2] - bbox[0], advance)
                bbox_height = max(1, bbox[3] - bbox[1])
                padding = 12
                tile = PILImage.new(
                    "RGBA",
                    (bbox_width + padding * 2, bbox_height + padding * 2),
                    (0, 0, 0, 0),
                )
                tile_draw = ImageDraw.Draw(tile)
                draw_position = (
                    padding - bbox[0],
                    padding - bbox[1],
                )
                try:
                    tile_draw.text(
                        draw_position,
                        unit,
                        font=emoji_font,
                        embedded_color=True,
                    )
                except TypeError:
                    # 兼容旧 Pillow：至少保留字形，不因参数不识别而退回方框。
                    tile_draw.text(
                        draw_position,
                        unit,
                        font=emoji_font,
                    )
                alpha_box = tile.getchannel("A").getbbox()
                if not alpha_box:
                    emoji_cache[cache_key] = None
                    return None
                cropped = tile.crop(alpha_box)
                target_height = max(1, int(target_height))
                target_width = max(
                    1,
                    int(round(cropped.width * target_height / cropped.height)),
                )
                resampling = getattr(PILImage, "Resampling", PILImage)
                resized = cropped.resize(
                    (target_width, target_height),
                    resampling.LANCZOS,
                )
                # 保留 Emoji 的字符进位，窄字形（如 🎴）在进位盒中居中，
                # 避免后面的中文贴得过近。
                scaled_advance = max(
                    target_width,
                    int(
                        round(
                            advance
                            * target_height
                            / max(1, bbox_height)
                        )
                    ),
                )
                result = (resized, scaled_advance)
            except (OSError, ValueError, TypeError):
                result = None
            emoji_cache[cache_key] = result
            return result

        def fallback_unit(unit: str) -> str:
            return EMOJI_FALLBACKS.get(unit, "◆") if _is_emoji_unit(unit) else unit

        def mixed_width(
            value: str,
            font,
            tracking: float,
        ) -> float:
            """按实际中文/Emoji 绘制方式测量一行文字。"""
            widths = []
            target_height = emoji_target_height(font)
            for unit in _text_units(value):
                if _is_emoji_unit(unit):
                    rendered = render_emoji(unit, target_height)
                    if rendered is not None:
                        widths.append(rendered[1])
                        continue
                    unit = fallback_unit(unit)
                box = measure_draw.textbbox((0, 0), unit, font=font)
                widths.append(max(0, box[2] - box[0]))
            return sum(widths) + max(0, len(widths) - 1) * tracking

        def draw_mixed(
            canvas,
            canvas_draw,
            xy,
            value: str,
            font,
            fill,
            tracking: float,
        ) -> None:
            """在同一行中混合绘制普通文字和彩色 Emoji。"""
            cursor = float(xy[0])
            y = xy[1]
            target_height = emoji_target_height(font)
            regular_box = measure_draw.textbbox((0, 0), "Ag", font=font)
            emoji_y = y + regular_box[1]
            for unit in _text_units(value):
                if _is_emoji_unit(unit):
                    rendered = render_emoji(unit, target_height)
                    if rendered is not None:
                        emoji_image, advance = rendered
                        paste_x = round(
                            cursor + max(0, (advance - emoji_image.width) / 2)
                        )
                        canvas.paste(
                            emoji_image,
                            (paste_x, round(emoji_y)),
                            emoji_image,
                        )
                        cursor += advance + tracking
                        continue
                    unit = fallback_unit(unit)
                canvas_draw.text(
                    (round(cursor), y),
                    unit,
                    font=font,
                    fill=fill,
                )
                box = measure_draw.textbbox((0, 0), unit, font=font)
                cursor += box[2] - box[0] + tracking

        def wrap(
            value: str,
            font,
            max_width: int,
            tracking: float,
        ) -> List[str]:
            result: List[str] = []
            for paragraph in (value.splitlines() or [""]):
                current = ""
                for unit in _text_units(paragraph):
                    candidate = current + unit
                    if current and mixed_width(candidate, font, tracking) > max_width:
                        result.append(current)
                        current = unit
                    else:
                        current = candidate
                result.append(current or " ")
            return result

        inner_width = RENDER_WIDTH - 56 * 2 - 28 * 2
        cards = []
        y = (
            42
            + line_height(repo_font)
            + 9
            + line_height(title_font)
            + 8
            + line_height(subtitle_font)
            + 40
        )
        for plugin in plugins:
            rows = [("title", str(plugin["display_name"]), plugin_font, "#51315d")]
            items = plugin["items"]
            if items:
                last_scope = None
                for item in items:
                    scope = item.get("scope") or ""
                    if scope and scope != last_scope:
                        rows.append(("scope", scope, scope_font, "#8d5f82"))
                        last_scope = scope
                    item_text = f"• {item['command']}"
                    if item.get("description"):
                        item_text += f"  ─  {item['description']}"
                    rows.append(("item", item_text, item_font, "#705276"))
            elif plugin.get("fallback"):
                rows.append(("empty", str(plugin["fallback"]), item_font, "#a17a95"))
            else:
                rows.append(("empty", "未提供可识别的菜单指令", item_font, "#a17a95"))
            if plugin.get("repo"):
                rows.append(("repo", f"开源：{plugin['repo']}", repo_font, "#6c93a8"))

            card_top = y
            row_y = card_top + 23
            rendered_rows = []
            for row_kind, value, font, color in rows:
                if row_kind == "title":
                    row_y += 2
                elif row_kind == "scope":
                    row_y += 7
                elif row_kind == "repo":
                    row_y += 9
                tracking = (
                    0.5
                    if row_kind in {"title", "scope"}
                    else 0.25
                    if row_kind == "repo"
                    else 0.35
                )
                lines = wrap(value, font, inner_width, tracking)
                row_height = line_height(font)
                for line in lines:
                    rendered_rows.append(
                        (56 + 32, row_y, line, font, color, tracking)
                    )
                    row_y += row_height
                row_y += 7
            card_bottom = row_y + 25
            cards.append((card_top, card_bottom, rendered_rows))
            y = card_bottom + 20

        image_height = max(MIN_RENDER_HEIGHT, min(MAX_RENDER_HEIGHT, y + 32))
        image = PILImage.new("RGB", (RENDER_WIDTH, image_height), "#2a193b")
        draw = ImageDraw.Draw(image)
        draw.ellipse(
            (RENDER_WIDTH - 250, -76, RENDER_WIDTH + 24, 180),
            outline="#f3a9cb",
            width=2,
        )
        draw.ellipse(
            (RENDER_WIDTH - 226, -52, RENDER_WIDTH - 8, 158),
            outline="#b6e7f0",
            width=2,
        )
        _draw_tracked(
            draw,
            (56, 42),
            "ELYSIAN // PINK PEARL MENU",
            repo_font,
            "#ffd5e8",
            0.65,
        )
        title_y = 42 + line_height(repo_font) + 9
        draw_mixed(
            image,
            draw,
            (56, title_y),
            "🌸 菜单导航",
            title_font,
            "#fff7fb",
            1.0,
        )
        _draw_tracked(
            draw,
            (56, title_y + line_height(title_font) + 8),
            "已收录各插件可用指令 · 发送“菜单”查看",
            subtitle_font,
            "#f1d7e7",
            0.35,
        )
        for card_top, card_bottom, rendered_rows in cards:
            draw.rounded_rectangle(
                (56, card_top, RENDER_WIDTH - 56, card_bottom),
                radius=18,
                fill="#fff5fb",
                outline="#efc5dc",
                width=1,
            )
            for x, row_y, value, font, color, tracking in rendered_rows:
                draw_mixed(
                    image,
                    draw,
                    (x, row_y),
                    value,
                    font,
                    color,
                    tracking,
                )
        try:
            image.save(image_path, format="PNG")
        except OSError:
            return False
        return image_path.is_file() and image_path.stat().st_size > 0

    def _render_image(
        self, plugins: List[Dict[str, object]], stem: str = "menu"
    ) -> Optional[Path]:
        """写入 HTML，并尝试系统可用的 HTML 渲染器转成图片。

        `stem` 区分产物：菜单用 `menu.*`，插件介绍用 `intro.*`，
        两者互不覆盖（否则会互相顶掉对方的缓存图片）。
        """
        cache_dir = self._cache_dir()
        html_path = cache_dir / f"{stem}.html"
        image_path = cache_dir / f"{stem}.png"
        html_tmp = cache_dir / f"{stem}.html.tmp"
        image_tmp = cache_dir / f"{stem}.render.png"
        try:
            cache_dir.mkdir(parents=True, exist_ok=True)
            html_tmp.write_text(self._html_for_snapshot(plugins), encoding="utf-8")
            os.replace(html_tmp, html_path)
        except OSError as exc:
            logger.warning("菜单导航写入 HTML 失败，改用纯文本：%s", exc)
            return None

        image_tmp.unlink(missing_ok=True)
        height = self._estimate_render_height(plugins)
        renderers = self._find_renderers()
        for kind, executable in renderers:
            image_tmp.unlink(missing_ok=True)
            if kind == "pillow":
                success = self._render_with_pillow(plugins, image_tmp)
            else:
                success = self._run_external_renderer(
                    kind, executable, html_path, image_tmp, height
                )
            if success and _is_valid_png(image_tmp):
                os.replace(image_tmp, image_path)
                logger.info("菜单导航已使用 %s 将 HTML 转为图片", kind)
                return image_path
            image_tmp.unlink(missing_ok=True)

        # Pillow 不是外部渲染器候选项，确保没有任何浏览器时也会尝试一次。
        image_tmp.unlink(missing_ok=True)
        if self._render_with_pillow(plugins, image_tmp) and _is_valid_png(
            image_tmp
        ):
            os.replace(image_tmp, image_path)
            logger.info("菜单导航已使用 Pillow 兜底生成图片")
            return image_path

        logger.warning("菜单导航没有可用的 HTML/图片渲染器，改用纯文本发送")
        return None

    def _load_cached_image(
        self,
        signature: str,
        *,
        image_name: str = "menu.png",
        state_path: Optional[Path] = None,
        format_version: int = CACHE_FORMAT_VERSION,
    ) -> Optional[Path]:
        """读取磁盘缓存，允许重启后复用未过期的图片（菜单 / 插件介绍各一份）。"""
        state_path = state_path or self._cache_state_path()
        image_path = self._cache_dir() / image_name
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, TypeError):
            return None
        if not isinstance(state, dict):
            return None
        if (
            state.get("format") != format_version
            or state.get("signature") != signature
            or state.get("image") != image_path.name
        ):
            return None
        try:
            if not _is_valid_png(image_path):
                return None
        except OSError:
            return None
        return image_path

    def _save_cache_state(
        self,
        signature: str,
        *,
        image_name: str = "menu.png",
        state_path: Optional[Path] = None,
        format_version: int = CACHE_FORMAT_VERSION,
    ) -> None:
        state_path = state_path or self._cache_state_path()
        state_tmp = state_path.with_suffix(".json.tmp")
        state_tmp.write_text(
            json.dumps(
                {
                    "format": format_version,
                    "signature": signature,
                    "image": image_name,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        os.replace(state_tmp, state_path)

    def _ensure_menu_image(self) -> Tuple[Optional[Path], str]:
        """触发时检查菜单版本；无变化复用图片，有变化才重新渲染。

        渲染/IO 失败都返回 (None, text)，保证必有纯文本兜底；失败后在
        RENDER_FAILURE_COOLDOWN 窗口内不再重复尝试同一签名。
        """
        with self._cache_lock:
            try:
                signature, text, plugins = self._collect_snapshot()
            except Exception as exc:  # noqa: BLE001
                logger.warning("菜单扫描失败，改用纯文本：%s", exc, exc_info=True)
                return None, "（菜单生成失败，请稍后重试）"

            if (
                signature == self._cache_signature
                and self._cache_image is not None
                and self._cache_image.is_file()
            ):
                return self._cache_image, self._cache_text or text

            cached_image = self._load_cached_image(signature)
            if cached_image is not None:
                self._cache_signature = signature
                self._cache_text = text
                self._cache_image = cached_image
                return cached_image, text

            # 空态/无可用插件时不需要渲染图片，直接纯文本。
            if not plugins:
                self._cache_signature = signature
                self._cache_text = text
                self._cache_image = None
                return None, text

            # 同一签名刚失败过且仍在冷却期：不再完整重试（可能各 30s 超时）。
            if (
                signature == self._cache_failed_signature
                and self._cache_failed_at is not None
                and time.monotonic() - self._cache_failed_at
                < RENDER_FAILURE_COOLDOWN
            ):
                return None, text

            try:
                image_path = self._render_image(plugins)
            except Exception as exc:  # noqa: BLE001 - 渲染异常不能吞掉文字回复
                logger.warning("菜单渲染异常，改用纯文本：%s", exc, exc_info=True)
                image_path = None
            self._cache_signature = signature
            self._cache_text = text
            self._cache_image = image_path
            if image_path is not None:
                self._cache_failed_at = None
                self._cache_failed_signature = None
                try:
                    self._save_cache_state(signature)
                except OSError as exc:
                    logger.warning("菜单导航缓存状态保存失败：%s", exc)
            else:
                self._cache_failed_at = time.monotonic()
                self._cache_failed_signature = signature
            return image_path, text

    @staticmethod
    def _match_intro_command(message_str: str) -> Optional[str]:
        """识别插件介绍指令，返回关键字（无关键字时返回空串）；不是该指令返回 None。"""
        text = str(message_str or "").strip()
        if not text:
            return None
        for command in INTRO_COMMANDS:
            if text == command:
                return ""
            if text.startswith(command):
                rest = text[len(command):].strip(" ：:，,-")
                if rest:
                    return rest
        # 也支持"插件名 + 插件介绍"的写法（如 `acmer插件介绍`、`群管理插件介绍`），
        # 这样每个插件的菜单里都能直接列出一条属于自己的介绍指令。
        if text.endswith("插件介绍") and len(text) > len("插件介绍"):
            prefix = text[: -len("插件介绍")].strip(" 　:：，,-")
            if prefix:
                return prefix
        return None

    @staticmethod
    def _text_chunks(text: str, max_chunk: int = MAX_CHUNK):
        """纯文本兜底分片：尽量保持行/空格边界与首行缩进。

        后续分片带“接上条”标记；单条总长不超过 max_chunk（按平台通道取值）。
        """
        value = str(text or "")
        marker = "……（接上条）\n"
        limit = max(len(marker) + 1, int(max_chunk or MAX_CHUNK))
        hard_limit = max(1, limit - len(marker))
        start = 0
        total = len(value)
        first = True
        while start < total:
            end = min(start + hard_limit, total)
            if end < total:
                newline = value.rfind("\n", start, end)
                space = value.rfind(" ", start, end)
                best = -1
                if newline > start:
                    best = newline + 1
                elif space > start:
                    best = space + 1
                if best > start:
                    end = min(best, start + hard_limit)
            piece = value[start:end].lstrip("\r\n").rstrip("\r\n")
            if piece:
                if first:
                    yield piece
                else:
                    yield marker + piece
                first = False
            start = end

    # ------------------------------------------------------------------
    # ------------------------------------------------------------------
    # AI 能力（注入 + 只读工具 + 独立配置）
    #   · 位置约束：工具与钩子必须在入口模块的插件类里（框架按入口模块绑定）；
    #   · 独立可用：只读本机插件目录与 metadata，不依赖其它插件。
    # ------------------------------------------------------------------
    def _normalize_ai_settings(self, raw) -> dict:
        """默认值 + 类型/边界归一（读写共用，任何来源都合法）。"""
        merged = dict(AI_DEFAULTS)
        if isinstance(raw, dict):
            merged.update({key: value for key, value in raw.items() if key in AI_DEFAULTS})
        merged["menu_ai_digest_enabled"] = ai_common.to_bool(merged["menu_ai_digest_enabled"])
        merged["menu_ai_tools_enabled"] = ai_common.to_bool(merged["menu_ai_tools_enabled"])
        merged["menu_ai_digest_max_chars"] = ai_common.clamp_int(
            merged["menu_ai_digest_max_chars"], 30, 2000, default=AI_DEFAULTS["menu_ai_digest_max_chars"]
        )
        merged["menu_ai_tools_max_items"] = ai_common.clamp_int(
            merged["menu_ai_tools_max_items"], 5, 200, default=AI_DEFAULTS["menu_ai_tools_max_items"]
        )
        merged["menu_ai_tools_max_chars"] = ai_common.clamp_int(
            merged["menu_ai_tools_max_chars"], 200, 4000, default=AI_DEFAULTS["menu_ai_tools_max_chars"]
        )
        merged["menu_ai_digest_scope"] = ai_common.pick_enum(
            merged["menu_ai_digest_scope"], ("group", "all", "off"), "group"
        )
        return merged

    async def _load_ai_settings(self) -> dict:
        try:
            raw = await self.get_kv_data(AI_SETTINGS_KEY, {}) or {}
        except Exception as exc:
            logger.warning("读取 AI 配置失败，使用默认值：%s", exc)
            raw = {}
        self._ai_cache = self._normalize_ai_settings(raw)
        return self._ai_cache

    async def _save_ai_settings(self, patch) -> dict:
        try:
            raw = await self.get_kv_data(AI_SETTINGS_KEY, {}) or {}
        except Exception:
            raw = {}
        current = dict(raw) if isinstance(raw, dict) else {}
        current.update({key: value for key, value in (patch or {}).items() if key in AI_DEFAULTS})
        merged = self._normalize_ai_settings(current)
        await self.put_kv_data(AI_SETTINGS_KEY, merged)
        self._ai_cache = merged
        return merged

    async def _disabled_plugins(self) -> set:
        """框架侧已停用插件的目录名集合（元素形如 data.plugins.<目录>.<入口模块>）。"""
        try:
            from astrbot.api import sp
            raw = await sp.global_get("inactivated_plugins", [])
        except Exception as exc:
            logger.warning("读取停用插件列表失败，按未停用处理：%s", exc)
            return set()
        names: set = set()
        for item in raw if isinstance(raw, list) else []:
            parts = str(item).strip().split(".")
            if len(parts) >= 3 and parts[0] == "data" and parts[1] == "plugins":
                names.add(parts[2])
        return names

    def _menu_signature(self) -> str:
        """复用仓库既有的菜单快照签名（main.py 的 _collect_snapshot）。"""
        try:
            return str(self._collect_snapshot()[0])
        except Exception as exc:
            logger.warning("计算菜单签名失败：%s", exc)
            return ""

    async def _collect_ai_rows(self) -> list:
        """扫描插件目录 → 只取静态文件解析结果（禁止拼接运行时成员数据）。"""
        root = self._plugin_store_path()
        if not root.is_dir():
            return []
        disabled = await self._disabled_plugins()
        enabled = getattr(self, "_enabled_plugins", None)
        rows: list = []
        for child in sorted(root.iterdir(), key=lambda path: path.name.casefold()):
            if not child.is_dir() or child.name.startswith("."):
                continue
            if child.name in disabled:
                continue
            if enabled is not None and child.name not in enabled and not _is_self_dir(child):
                continue                      # 自己始终参与（与菜单快照一致）
            metadata, _raw = self._read_metadata(child)
            menu_text, _menu_raw = self._read_menu(child, metadata)
            items = self._extract_menu_items(menu_text) if menu_text else []
            intro_text, _intro_raw = self._read_intro(child, metadata)
            rows.append({
                "directory": child.name,
                "display": self._display_name(child, metadata),
                "summary": self._short_description(metadata),
                "items": items,
                "intro": intro_text or "",
            })
        return rows

    async def _build_ai_digest(self) -> str:
        """组装并缓存能力速览（签名含菜单快照 + 停用集合 + 全部 AI 配置）。"""
        cfg = await self._load_ai_settings()
        rows = await self._collect_ai_rows()
        signature = ai_digest.digest_signature(
            self._menu_signature(), await self._disabled_plugins(), cfg
        )
        cached = ai_digest.cache_read(self._cache_dir(), signature)
        if cached is not None:
            return cached
        text = ai_digest.build_digest(
            rows,
            limit=int(cfg.get("menu_ai_digest_max_chars") or 600),
        )
        if text:
            ai_digest.cache_write(self._cache_dir(), signature, text)
        return text

    @staticmethod
    def _is_group_event(event: AstrMessageEvent) -> bool:
        """群会话判断：优先用框架 MessageType，兜底看统一消息来源。"""
        try:
            from astrbot.core.platform.message_type import MessageType
            return event.get_message_type() == MessageType.GROUP_MESSAGE
        except Exception:
            return "GroupMessage" in str(getattr(event, "unified_msg_origin", "") or "")

    @staticmethod
    def _throttle_key(event: AstrMessageEvent) -> str:
        # 设计 §3.4：节流维度是每个调用者（会话 + 成员），不是整群
        session = str(getattr(event, "unified_msg_origin", "") or "")
        sender = str(getattr(event, "get_sender_id", lambda: "")() or "")
        return "%s:%s" % (session or "unknown", sender or "-")

    @filter.on_llm_request(priority=5000)
    async def on_llm_request(self, event: AstrMessageEvent, req) -> None:
        """把能力速览注入 system_prompt（仅群聊 + 开关打开 + 同一请求只注入一次）。"""
        try:
            if getattr(req, "_menu_ai_digest_injected", False):
                return
            cfg = await self._load_ai_settings()
            if not cfg.get("menu_ai_digest_enabled"):
                return
            scope = str(cfg.get("menu_ai_digest_scope") or "group")
            if scope == "off":
                return
            if scope == "group" and not self._is_group_event(event):
                return
            digest = await self._build_ai_digest()
            if not digest:
                return
            req.system_prompt = (getattr(req, "system_prompt", "") or "") + chr(10) + chr(10) + digest
            req._menu_ai_digest_injected = True
            logger.info("已注入能力速览（%d 字，scope=%s）", len(digest), scope)
        except Exception as exc:
            logger.warning("注入能力速览失败（不影响正常对话）：%s", exc)

    @filter.llm_tool(name="plugins_menu")
    async def plugins_menu(self, event: AstrMessageEvent, **kwargs) -> str:
        """查看本群机器人当前可用的菜单（已启用插件的指令汇总）。

        何时使用：用户问这机器人能干啥 / 有什么功能 / 怎么用 / 菜单。
        何时别用：用户问具体数据（比赛成绩、群人数）时不要调用，直接照常回答。

        Args:
            detail(string): 可选，summary（默认，只列指令名）或 full（含每条指令说明）。
        """
        return await self._ai_tool_menu(event, kwargs)

    @filter.llm_tool(name="plugins_intro")
    async def plugins_intro(self, event: AstrMessageEvent, **kwargs) -> str:
        """查看插件功能介绍（用户问某个插件是干什么的时用）。

        何时使用：用户想了解某个插件能提供什么，或直接问插件介绍。
        何时别用：只是要指令列表时用 plugins_menu。

        Args:
            plugin(string): 可选，插件显示名或目录名（如 acmer、菜单导航）；留空返回全部简介。
        """
        return await self._ai_tool_intro(event, kwargs)

    async def _ai_tool_menu(self, event: AstrMessageEvent, kwargs: dict) -> str:
        cfg = await self._load_ai_settings()
        if not cfg.get("menu_ai_tools_enabled"):
            return ai_common.fail("disabled", "菜单导航的 AI 工具已在配置里关闭", hint="管理员可在插件页打开")
        wait = self._ai_throttle.check("plugins_menu", self._throttle_key(event))
        if wait:
            return ai_common.fail("throttled", "调用太频繁，请 %d 秒后再试" % wait, retry_after=wait)
        raw_detail = (kwargs or {}).get("detail")
        detail = ai_common.pick_enum(raw_detail, ("summary", "full"), None)
        if detail is None:
            if str(raw_detail or "").strip():
                return ai_common.fail(
                    "invalid_argument", "detail 只能是 summary 或 full", field="detail"
                )
            detail = "summary"                     # 未提供 → 用默认值
        rows = await self._collect_ai_rows()
        if not rows:
            return ai_common.ok({"count": 0, "text": "（当前没有可用的插件菜单）"})
        limit_items = int(cfg.get("menu_ai_tools_max_items") or 40) if detail == "summary" else 200
        blocks: list = []
        for row in rows:
            display = str(row.get("display") or "未命名插件")
            if detail == "summary":
                commands = ai_digest.pick_commands(row.get("items") or [], limit_items)
                if commands:
                    blocks.append("【%s】%s" % (display, " / ".join(commands)))
                else:
                    blocks.append("【%s】%s" % (display, ai_digest.neutralize(row.get("summary"))))
            else:
                body = ai_digest.render_menu_text(row.get("items") or [], prefix="· ", suffix=" — ")
                intro = ai_digest.drop_noise(ai_digest.neutralize(row.get("intro")))
                content = body or intro or ai_digest.neutralize(row.get("summary")) or "（未提供）"
                blocks.append("【%s】%s%s" % (display, chr(10), content))
        text = ai_common.sanitize(
            ai_digest.hide_member_data(chr(10).join(blocks)),
            int(cfg.get("menu_ai_tools_max_chars") or 1200),
        )
        logger.info("AI 工具 plugins_menu 命中（detail=%s，插件数=%d，%d 字）", detail, len(rows), len(text))
        return ai_common.ok({"count": len(rows), "detail": detail, "text": text})

    async def _ai_tool_intro(self, event: AstrMessageEvent, kwargs: dict) -> str:
        cfg = await self._load_ai_settings()
        if not cfg.get("menu_ai_tools_enabled"):
            return ai_common.fail("disabled", "菜单导航的 AI 工具已在配置里关闭")
        wait = self._ai_throttle.check("plugins_intro", self._throttle_key(event))
        if wait:
            return ai_common.fail("throttled", "调用太频繁，请 %d 秒后再试" % wait, retry_after=wait)
        want = ai_common.sanitize((kwargs or {}).get("plugin"), 60)
        rows = await self._collect_ai_rows()
        if not rows:
            return ai_common.ok({"count": 0, "text": "（当前没有可用的插件介绍）"})
        matched = rows
        if want:
            key = want.casefold()
            matched = [
                row for row in rows
                if key in str(row.get("display") or "").casefold()
                or key in str(row.get("directory") or "").casefold()
            ]
            if not matched:
                return ai_common.fail(
                    "not_found",
                    "没有找到叫「%s」的插件" % want,
                    candidates=[row.get("display") for row in rows][:10],
                )
        blocks: list = []
        for row in matched:
            display = str(row.get("display") or "未命名插件")
            body = ai_digest.drop_noise(ai_digest.neutralize(row.get("intro")))
            if not body:
                commands = ai_digest.pick_commands(row.get("items") or [], 12)
                body = " / ".join(commands) or ai_digest.neutralize(row.get("summary")) or "（该插件未提供介绍）"
            blocks.append("【%s】%s%s" % (display, chr(10), body))
        text = ai_common.sanitize(
            ai_digest.hide_member_data(chr(10).join(blocks)),
            int(cfg.get("menu_ai_tools_max_chars") or 1200),
        )
        logger.info("AI 工具 plugins_intro 命中（匹配 %d 个插件）", len(matched))
        return ai_common.ok({"count": len(matched), "text": text})
    @filter.platform_adapter_type(
        filter.PlatformAdapterType.QQOFFICIAL
        | filter.PlatformAdapterType.QQOFFICIAL_WEBHOOK
        | filter.PlatformAdapterType.AIOCQHTTP
    )
    @filter.event_message_type(
        filter.EventMessageType.GROUP_MESSAGE
        | filter.EventMessageType.PRIVATE_MESSAGE
    )
    async def on_message(self, event: AstrMessageEvent):
        message_str = (event.message_str or "").strip()
        # QQ 官方指令面板可能自动补上“/”；统一去掉一个前缀后再匹配。
        if message_str.startswith("/"):
            message_str = message_str[1:].lstrip()
        intro_arg = self._match_intro_command(message_str)
        if message_str not in MENU_COMMANDS and intro_arg is None:
            return

        # 后台配置保存后会立即更新内存；这里再读一次可兼容插件重载后的配置。
        await self._load_settings()
        # 图片渲染是阻塞操作，放到线程中，不阻塞 AstrBot 的事件循环。
        if intro_arg is not None:
            image_path, text = await asyncio.to_thread(
                self._ensure_intro_image, intro_arg
            )
        else:
            image_path, text = await asyncio.to_thread(self._ensure_menu_image)
        if image_path is not None and image_path.is_file():
            # QQ 官方通道把 @ 表达成文本协议（<qqbot-at-user id=… />），而宿主的
            # result_decorate 会给"纯图片结果"前面插 Reply + At；图片消息里那段
            # 文本协议不会被解析，于是图片下方多出一行字面量。
            # 这里对官方通道直接发送，跳过宿主装饰；OneBot 保持原样（真 @ 组件）。
            if resolve_channel(event) == "official":
                await event.send(
                    MessageChain([Image.fromFileSystem(str(image_path))])
                )
                return
            yield event.image_result(str(image_path))
            return
        channel = resolve_channel(event)
        for piece in self._text_chunks(
            text, TEXT_LIMITS.get(channel, TEXT_LIMITS["default"])
        ):
            yield event.plain_result(piece)
