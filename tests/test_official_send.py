"""官方通道图片发送：不能带宿主装饰的 At（issue #1）。

官方通道用文本协议表达 @（<qqbot-at-user id=… />）；带文本的消息 QQ 会解析，
纯图片消息则不解析、直接把那段协议当正文显示。宿主 result_decorate 会给
“纯 Plain/Image 结果”自动插 Reply+At，所以本插件在官方通道对图片改为自己发。
"""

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


def test_official_image_is_sent_without_decoration(tmp_path):
    plugin, image = _plugin(tmp_path)
    event = _Event(platform="qq_official")

    out = _collect(plugin.on_message(event))

    assert out == [], "官方通道不应把结果交回宿主（否则会被插 Reply+At）"
    assert len(event.sent) == 1, "官方通道应自己把图片发出去"
    chain = event.sent[0].chain
    types_ = [type(c).__name__ for c in chain]
    assert types_ == ["Image"], types_


def test_onebot_still_returns_image_result(tmp_path):
    plugin, image = _plugin(tmp_path)
    event = _Event(platform="aiocqhttp")

    out = _collect(plugin.on_message(event))

    assert out and out[0][0] == "image", out
    assert event.sent == [], "OneBot 保持真 @ 组件，仍交给宿主发送"