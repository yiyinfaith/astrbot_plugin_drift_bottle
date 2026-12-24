"""用真实的 AstrBot 消息组件和指令过滤器测试插件，只替换平台事件和数据目录。"""

import importlib
import sys
import types
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "drift_bottle_under_test"

if PACKAGE not in sys.modules:
    package = types.ModuleType(PACKAGE)
    package.__path__ = [str(ROOT)]
    sys.modules[PACKAGE] = package

main = importlib.import_module(f"{PACKAGE}.main")

import astrbot.api.message_components as Comp
from astrbot.api.star import StarTools
from astrbot.core.message.message_event_result import MessageEventResult

PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4890000000d49444154789c63f8cfc0f01f0005000"
    "1ff89993d1d0000000049454e44ae426082"
)


class Event:
    """够用的假事件：记录发出去的消息，可以指定第几次发送失败。"""

    def __init__(self, text="", *, user="1", name="小明", group="100", platform="aiocqhttp", chain=None, bot=None):
        self.message = chain if chain is not None else [Comp.Plain(text)]
        self.message_str = text.removeprefix("/").strip()
        self.user, self.name, self.group, self.platform = user, name, group, platform
        group_info = types.SimpleNamespace(group_name=f"群{group}") if group else None
        self.message_obj = types.SimpleNamespace(group=group_info)
        self.unified_msg_origin = f"{platform}:GroupMessage:{group}" if group else f"{platform}:FriendMessage:{user}"
        self.is_at_or_wake_command = True
        self.bot = bot
        self.sent = []
        self.fail = lambda chain: False
        self.temporary = []

    def get_messages(self):
        return self.message

    def get_platform_name(self):
        return self.platform

    def get_group_id(self):
        return self.group

    def get_sender_id(self):
        return self.user

    def get_sender_name(self):
        return self.name

    def get_self_id(self):
        return "999"

    def is_private_chat(self):
        return not self.group

    def track_temporary_local_file(self, path):
        self.temporary.append(path)

    def plain_result(self, text):
        return MessageEventResult().message(text)

    def chain_result(self, chain):
        return MessageEventResult(chain=chain)

    async def send(self, chain):
        if self.fail(chain.chain):
            raise RuntimeError("发送失败")
        for component in chain.chain:
            if isinstance(component, Comp.Plain):
                assert_no_full_stop(component.text)
        self.sent.append(chain.chain)


class Bot:
    def __init__(self, **answers):
        self.answers = answers
        self.calls = []

    async def call_action(self, action, **params):
        self.calls.append((action, params))
        answer = self.answers.get(action, {})
        if isinstance(answer, Exception):
            raise answer
        return answer


class Config(dict):
    saved = 0

    def save_config(self):
        self.saved += 1


def notices(plugin):
    """插件主动发出去的消息：[(会话, @ 了谁, 文字)]"""
    result = []
    for call in plugin.context.send_message.await_args_list:
        origin, chain = call.args
        text = "".join(c.text for c in chain.chain if isinstance(c, Comp.Plain)).strip()
        assert_no_full_stop(text)
        result.append((origin, next((str(c.qq) for c in chain.chain if isinstance(c, Comp.At)), None), text))
    return result


def assert_no_full_stop(text):
    """所有文字提示的末尾都不加句号"""
    assert not any(line.endswith(("。", ".")) for line in text.splitlines()), text


async def run(handler, *args):
    """执行一条指令，返回它回复的文字。"""
    text = "\n".join([result.get_plain_text() async for result in handler(*args)])
    assert_no_full_stop(text)
    return text


@pytest.fixture
async def make(tmp_path, monkeypatch):
    monkeypatch.setattr(StarTools, "get_data_dir", classmethod(lambda cls, name=None: tmp_path))
    made = []

    def build(**config):
        context = MagicMock()
        context.get_config.return_value = {"wake_prefix": ["/"], "timezone": "Asia/Shanghai"}
        context.send_message = AsyncMock(return_value=True)
        unlimited = {"daily_throws": 0, "daily_picks": 0, "cooldown_seconds": 0, "junk_probability": 0}
        plugin = main.DriftBottlePlugin(context, Config({**unlimited, **config}))
        made.append(plugin)
        return plugin

    yield build
    for plugin in made:
        await plugin.vault.close()
        plugin.store.close()


@pytest.fixture
def plugin(make):
    return make()


@pytest.fixture
def picture(tmp_path):
    path = tmp_path / "source.png"
    path.write_bytes(PNG)
    return path
