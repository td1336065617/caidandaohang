"""图片发送路径：两个通道都交回宿主（1.5.3 回滚 1.5.2 的绕过）。"""

from __future__ import annotations

import asyncio
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import main as menu_main


class _Event:
    def __init__(self, platform="qq_official", text="菜单"):
        self.message_str = text
        self._platform = platform
        self.unified_msg_origin = "%s:GroupMessage:1000" % platform
        self.message_obj = types.SimpleNamespace(message=[])
        self.sent = []

    def get_platform_name(self):
        return self._platform

    def get_platform_id(self):
        return self._platform

    def get_sender_id(self):
        return "user-1"

    def get_sender_name(self):
        return "tester"

    def get_message_type(self):
        return "GROUP_MESSAGE"

    def get_group_id(self):
        return "g1"

    def get_self_id(self):
        return "bot-1"

    def plain_result(self, text):
        return ("plain", str(text))

    def image_result(self, path):
        return ("image", str(path))

    async def send(self, chain):
        self.sent.append(chain)


def _plugin(tmp_path):
    plugin = menu_main.MenuNavPlugin.__new__(menu_main.MenuNavPlugin)
    plugin.config = {}
    image = tmp_path / "menu.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\n")

    async def fake_load():
        return None

    plugin._load_settings = fake_load
    plugin._ensure_menu_image = lambda: (image, "文本兜底")
    return plugin, image


def _collect(gen):
    async def run():
        return [item async for item in gen]

    return asyncio.run(run())


def test_both_channels_hand_image_to_host(tmp_path):
    """1.5.3 回滚：官方通道也交回宿主，插件不自己发送（保 @ 与引用语义）。"""
    for platform in ("qq_official", "qq_official_webhook", "aiocqhttp"):
        plugin, _ = _plugin(tmp_path)
        event = _Event(platform=platform)

        out = _collect(plugin.on_message(event))

        assert out and out[0][0] == "image", (platform, out)
        assert event.sent == [], (platform, "插件不应自己发送")