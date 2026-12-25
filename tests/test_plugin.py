import asyncio
import dataclasses
import base64
import contextlib
import hashlib
import io
import json
import os
import sqlite3
import sys
import time
import zipfile
from datetime import UTC, datetime
from pathlib import Path

import astrbot.api.message_components as Comp
import pytest
import aiohttp
from aiohttp import web
from PIL import Image as PILImage
from conftest import PNG, ROOT, Bot, Config, Event, assert_no_full_stop, main, notices, run


def files(plugin):
    return sorted(p.name for p in plugin.folder.root.iterdir())


async def throw(plugin, text, **kwargs):
    return await run(plugin.throw_bottle, Event(f"/扔漂流瓶 {text}", **kwargs))


async def pick(plugin, **kwargs):
    event = Event("/捡漂流瓶", **{"user": "2", "name": "小红", **kwargs})
    return event, await run(plugin.pick_bottle, event)


@pytest.fixture
async def server():
    """提供下载的本地文件服务。"""

    async def ok(request):
        return web.Response(body=b"x" * int(request.query.get("n", 10)))

    async def chunked(request):
        response = web.StreamResponse()
        await response.prepare(request)
        for _ in range(3):
            await response.write(b"x" * 1024 * 1024)
        return response

    async def image(_):
        return web.Response(body=PNG)

    app = web.Application()
    app.add_routes([web.get("/ok", ok), web.get("/chunked", chunked), web.get("/image", image)])
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    yield f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"
    await runner.cleanup()


@pytest.fixture(autouse=True)
def no_pauses(monkeypatch):
    monkeypatch.setattr(sys.modules[main.Vault.__module__], "FIRST_PAUSES", ())
    monkeypatch.setattr(sys.modules[main.Vault.__module__], "DEAD_SECONDS", 0)


# ---------- 扔 ----------


async def test_throw_keeps_line_breaks(plugin):
    assert "编号是 1" in await throw(plugin, "第一行\n第二行  空格")
    assert plugin.store.get(1).content == "第一行\n第二行  空格"


async def test_throw_empty_and_too_long(make):
    plugin = make(max_text_length=5)
    assert "不能是空的" in await throw(plugin, "")
    assert "最多 5 字" in await throw(plugin, "一二三四五六")
    assert plugin.store.summary()["total"] == 0


async def test_poke_flag_only_as_word(plugin):
    await throw(plugin, "x-pro -p")
    await throw(plugin, "a -port b-p")
    assert (plugin.store.get(1).content, plugin.store.get(1).poke) == ("x-pro", True)
    assert (plugin.store.get(2).content, plugin.store.get(2).poke) == ("a -port b-p", False)


async def test_mention_in_content_hides_number(plugin):
    chain = [
        Comp.At(qq="999", name="机器人"),
        Comp.Plain("扔漂流瓶 你好"),
        Comp.At(qq="555", name="张三"),
        Comp.Plain("再见"),
    ]
    await run(plugin.throw_bottle, Event(chain=chain))
    assert plugin.store.get(1).content == "你好 @张三 再见"


async def test_throw_with_image_and_quoted_image(plugin, picture):
    image = Comp.Image.fromFileSystem(str(picture))
    quoted = Comp.Reply(id=1, chain=[Comp.Image.fromBase64(base64.b64encode(PNG).decode())])
    reply = await run(plugin.throw_bottle, Event(chain=[quoted, Comp.Plain("/扔漂流瓶 看图"), image]))
    assert "编号是 1，里面装了 2 张图片" in reply
    bottle = plugin.store.get(1)
    assert bottle.content == "看图"
    assert [a.kind for a in bottle.attachments] == ["image", "image"]
    assert all(plugin.folder.path(a).read_bytes() == PNG for a in bottle.attachments)
    assert picture.exists()


async def test_too_many_images(make, picture):
    plugin = make(max_images=1)
    images = [Comp.Image.fromFileSystem(str(picture))] * 2
    assert "最多 1 张" in await run(plugin.throw_bottle, Event(chain=[Comp.Plain("/扔漂流瓶"), *images]))
    assert files(plugin) == []


async def test_quoted_file_and_text(plugin, tmp_path):
    archive = tmp_path / "资料.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("a.txt", "hi")
    reply = Comp.Reply(id=1, chain=[Comp.Plain("给你们的"), Comp.File(name="../资料.zip", file=str(archive))])
    await run(plugin.throw_bottle, Event(chain=[reply, Comp.Plain("/扔漂流瓶")]))
    bottle = plugin.store.get(1)
    assert bottle.content == "给你们的"
    assert (bottle.attachments[0].kind, bottle.attachments[0].name) == ("file", "资料.zip")
    assert plugin.folder.path(bottle.attachments[0]).read_bytes() == archive.read_bytes()


async def test_download_limits(make, server):
    plugin = make(max_file_size_mb=1)

    async def attempt(path):
        reply = Comp.Reply(id=1, chain=[Comp.File(name="a.bin", url=server + path)])
        return await run(plugin.throw_bottle, Event(chain=[reply, Comp.Plain("/扔漂流瓶 x")]))

    assert "编号是 1" in await attempt("/ok")
    assert "最大 1 MB" in await attempt("/ok?n=1048577")
    assert "最大 1 MB" in await attempt("/chunked")
    assert "可能已过期" in await attempt("/missing")
    assert "空的" in await attempt("/ok?n=0")
    assert plugin.store.summary()["total"] == 1
    assert len(files(plugin)) == 1


async def test_expired_image_rejected(plugin, server):
    good = Comp.Image(file="A.jpg", url=f"{server}/image")
    bad = Comp.Image(file="B.jpg", url=f"{server}/ok")
    assert "图片打不开" in await run(plugin.throw_bottle, Event(chain=[Comp.Plain("/扔漂流瓶"), good, bad]))
    assert files(plugin) == []  # 已经下载好的第一张也清掉
    await run(plugin.throw_bottle, Event(chain=[Comp.Plain("/扔漂流瓶"), good]))
    assert plugin.store.get(1).attachments[0].name == "A.png"


async def test_storage_limit(make, server):
    plugin = make(max_storage_mb=1)
    reply = Comp.Reply(id=1, chain=[Comp.File(name="a.bin", url=f"{server}/ok?n=700000")])
    chain = [reply, Comp.Plain("/扔漂流瓶")]
    assert "编号是 1" in await run(plugin.throw_bottle, Event(chain=chain))
    assert "存储空间满了" in await run(plugin.throw_bottle, Event(chain=chain))
    assert "编号是 2" in await throw(plugin, "文字还能扔")
    assert len(files(plugin)) == 1


async def test_storage_limit_with_simultaneous_throws(make, server):
    plugin = make(max_storage_mb=1)
    chain = [Comp.Reply(id=1, chain=[Comp.File(name="a.zip", url=f"{server}/ok?n=700000")]), Comp.Plain("/扔漂流瓶")]
    results = await asyncio.gather(*(run(plugin.throw_bottle, Event(chain=chain, user=str(i))) for i in range(5)))
    assert sum("编号是" in text for text in results) == 1 and sum("空间满了" in text for text in results) == 4
    assert len(files(plugin)) == 1


async def test_sender_cannot_name_a_server_file(plugin, server, tmp_path, monkeypatch):
    """QQ 的视频和语音可以起任意文件名，写成服务器上的路径时不能把那个文件装进瓶子。"""
    secret = tmp_path / "cmd_config.json"
    secret.write_text("secret")
    video = Comp.Video(file=str(secret), url=f"{server}/ok")
    assert "编号是 1" in await run(plugin.throw_bottle, Event(chain=[Comp.Plain("/扔漂流瓶"), video]))
    [item] = plugin.store.get(1).attachments
    assert plugin.folder.path(item).read_bytes() == b"x" * 10
    monkeypatch.chdir(tmp_path)
    for name in (str(secret), secret.as_uri(), "cmd_config.json"):
        for component in (Comp.Video(file=name), Comp.Record(file=name), Comp.Image(file=name)):
            assert "没扔出去" in await run(plugin.throw_bottle, Event(chain=[Comp.Plain("/扔漂流瓶"), component]))
    assert len(files(plugin)) == 1


async def test_onebot_fallback_when_adapter_drops_file(plugin, server):
    segment = {"type": "file", "data": {"file": "影片.mp4", "file_id": "/abc"}}
    bot = Bot(get_msg={"message": [segment]}, get_group_file_url={"url": f"{server}/ok"})
    chain = [Comp.Reply(id="77", chain=[]), Comp.Plain("/扔漂流瓶")]
    assert "编号是 1" in await run(plugin.throw_bottle, Event(chain=chain, bot=bot))
    assert plugin.store.get(1).attachments[0].name == "影片.mp4"
    assert bot.calls[1][1] == {"group_id": 100, "file_id": "/abc", "self_id": 999}
    bot = Bot(get_msg={"message": [segment]}, get_group_file_url=RuntimeError("过期"))
    assert "文件可能已过期" in await run(plugin.throw_bottle, Event(chain=chain, bot=bot))


async def test_quote_with_auto_mention(plugin):
    """QQ 引用时自动加的 @ 会让 AstrBot 不唤醒，监听器要补上，并且只补这一种。"""
    reply = Comp.Reply(id=1, chain=[Comp.Plain("被引用的话")])
    at = Comp.At(qq="555", name="张三")

    async def listen(*chain, woken=False):
        event = Event(chain=list(chain))
        event.is_at_or_wake_command = woken
        event.message_str = "扔漂流瓶" if woken else ""
        return await run(plugin.missed_command, event)

    assert "编号是 1" in await listen(reply, at, Comp.Plain("/扔漂流瓶"))
    assert plugin.store.get(1).content == "被引用的话"
    assert await listen(reply, at, Comp.Plain("扔漂流瓶 没有前缀")) == ""
    assert await listen(reply, at, Comp.Plain("/扔漂流瓶子")) == ""
    assert await listen(at, Comp.Plain("/扔漂流瓶 没有引用")) == ""
    assert await listen(reply, at, Comp.Plain("/扔漂流瓶"), woken=True) == ""
    assert plugin.store.summary()["total"] == 1


# ---------- 捡 ----------


async def test_pick_sends_everything_and_pokes(plugin, picture, server):
    chain = [
        Comp.Reply(id=1, chain=[Comp.File(name="a.zip", url=f"{server}/ok"), Comp.Video(file=f"{server}/ok?n=20")]),
        Comp.Plain("/扔漂流瓶 你好 -p"),
        Comp.Image.fromFileSystem(str(picture)),
    ]
    await run(plugin.throw_bottle, Event(chain=chain))
    bot = Bot()
    event, reply = await pick(plugin, bot=bot, group="200")
    assert reply == ""
    head, archive, video = event.sent
    assert "你捡到了一个漂流瓶" in head[0].text and "内容：你好" in head[0].text and "来自：小明" in head[0].text
    assert isinstance(head[1], Comp.Image)
    assert isinstance(archive[0], Comp.File) and archive[0].name == "a.zip"
    assert isinstance(video[0], Comp.Video)
    assert bot.calls == [("group_poke", {"group_id": 200, "user_id": 2, "self_id": 999})]
    bottle = plugin.store.get(1)
    assert (bottle.picker.name, bottle.picked_place.name) == ("小红", "群200（200）")
    assert "没有别人的漂流瓶" in (await pick(plugin, user="3"))[1]


async def test_cannot_pick_own(plugin):
    await throw(plugin, "自己的")
    assert "没有别人的漂流瓶" in (await pick(plugin, user="1"))[1]
    # 不同平台上相同的号码不是同一个人
    event, _ = await pick(plugin, user="1", platform="telegram")
    assert event.sent


async def test_failed_send_puts_bottle_back(plugin):
    await throw(plugin, "你好")
    event = Event(user="2")
    event.fail = lambda chain: True
    assert "放回海里" in await run(plugin.pick_bottle, event)
    assert plugin.store.get(1).picker is None
    assert (await pick(plugin))[0].sent


async def test_failed_attachments_can_be_fetched_again(plugin, picture, server):
    reply = Comp.Reply(id=1, chain=[Comp.File(name="a.zip", url=f"{server}/ok")])
    image = Comp.Image.fromFileSystem(str(picture))
    await run(plugin.throw_bottle, Event(chain=[reply, Comp.Plain("/扔漂流瓶 你好"), image]))
    event = Event(user="2")
    event.fail = lambda chain: any(not isinstance(c, Comp.Plain) for c in chain)
    assert await run(plugin.pick_bottle, event) == ""
    assert [len(chain) for chain in event.sent] == [1, 1]
    assert "图片、a.zip 没发出来" in event.sent[1][0].text and "我的漂流瓶 1" in event.sent[1][0].text
    again = Event(user="2")
    await run(plugin.my_bottles, again, "1")
    assert len(again.sent) == 2


async def test_missing_attachment_is_reported(plugin, picture):
    image = Comp.Image.fromFileSystem(str(picture))
    await run(plugin.throw_bottle, Event(chain=[Comp.Plain("/扔漂流瓶 你好"), image]))
    for path in plugin.folder.root.iterdir():
        path.unlink()
    event, _ = await pick(plugin)
    assert len(event.sent[0]) == 1 and "1 个附件已经丢失" in event.sent[0][0].text


async def test_qq_official_one_image_per_message(plugin, picture):
    images = [Comp.Image.fromFileSystem(str(picture))] * 3
    await run(plugin.throw_bottle, Event(chain=[Comp.Plain("/扔漂流瓶"), *images]))
    event, _ = await pick(plugin, platform="qq_official")
    assert [len(chain) for chain in event.sent] == [2, 1, 1]


async def test_concurrent_picks_never_share(plugin):
    for i in range(20):
        await throw(plugin, str(i))
    results = await asyncio.gather(*(pick(plugin, user=str(100 + i)) for i in range(30)))
    assert sum(bool(event.sent) for event, _ in results) == 20
    assert plugin.store.remaining(main.User("aiocqhttp", "1", ""), None) == (0, 0, 0)


# ---------- 内容太长 ----------


async def test_long_bottle_is_forwarded_in_group(plugin, picture, server):
    reply = Comp.Reply(id=1, chain=[Comp.File(name="a.zip", url=f"{server}/ok")])
    chain = [reply, Comp.Plain("/扔漂流瓶 " + "长" * 4500), Comp.Image.fromFileSystem(str(picture))]
    await run(plugin.throw_bottle, Event(chain=chain))
    event, _ = await pick(plugin)
    forward, archive = event.sent
    contents = [node.content[0] for node in forward[0].nodes]
    assert {node.uin for node in forward[0].nodes} == {"999"}
    assert "".join(c.text for c in contents[:-1]).count("长") == 4500
    assert all(len(c.text) <= 2000 for c in contents[:-1]) and isinstance(contents[-1], Comp.Image)
    assert isinstance(archive[0], Comp.File)


async def test_when_to_forward(make):
    async def forwarded(plugin, text, **kwargs):
        await throw(plugin, text)
        event, _ = await pick(plugin, **kwargs)
        return isinstance(event.sent[0][0], Comp.Nodes)

    plugin = make()
    assert not await forwarded(plugin, "短")
    assert await forwarded(plugin, "长" * 600)
    assert await forwarded(plugin, "行\n" * 40 + "行")
    assert not await forwarded(plugin, "长" * 600, group="")
    assert not await forwarded(plugin, "长" * 600, platform="telegram")
    assert not await forwarded(make(forward_length=0), "长" * 600)


async def test_forward_failure_falls_back(plugin, picture):
    chain = [Comp.Plain("/扔漂流瓶 " + "长" * 600), Comp.Image.fromFileSystem(str(picture))]
    await run(plugin.throw_bottle, Event(chain=chain))
    event = Event(user="2")
    event.fail = lambda chain: isinstance(chain[0], Comp.Nodes)
    assert await run(plugin.pick_bottle, event) == ""
    assert [[type(c) for c in chain] for chain in event.sent] == [[Comp.Plain, Comp.Image]]


async def test_discord_splits_long_text(plugin):
    await throw(plugin, "长" * 4500)
    event, _ = await pick(plugin, platform="discord")
    texts = [chain[0].text for chain in event.sent]
    assert len(texts) == 3 and all(len(t) <= 1900 for t in texts) and "".join(texts).count("长") == 4500


async def test_discord_sends_text_first_and_reports_oversized(plugin, picture, monkeypatch):
    chain = [
        Comp.Plain("/扔漂流瓶 你好"),
        Comp.Image.fromFileSystem(str(picture)),
        Comp.Image.fromFileSystem(str(picture)),
    ]
    await run(plugin.throw_bottle, Event(chain=chain))
    plugin.store._db.execute("UPDATE attachments SET size = 11 * 1048576, name = '大图.png' WHERE id = 1")
    event, _ = await pick(plugin, platform="discord")
    assert [[type(c) for c in chain] for chain in event.sent] == [[Comp.Plain], [Comp.Image], [Comp.Plain]]
    assert "大图.png 超过了 Discord 的 10 MB 上限" in event.sent[2][0].text


async def test_long_replies_are_forwarded(make):
    plugin = make(help_text="帮助" * 300)
    results = [r async for r in plugin.bottle_help(Event())]
    assert isinstance(results[0].chain[0], Comp.Nodes)
    assert await run(plugin.bottle_help, Event(group="")) == "帮助" * 300


# ---------- 群隔离 ----------


async def test_shared_by_default(plugin):
    await throw(plugin, "你好", group="100")
    assert "漂着 1 个" in await run(plugin.remaining_bottles, Event(user="2", group="200"))
    assert (await pick(plugin, group="200"))[0].sent


async def test_isolation(make):
    plugin = make(group_isolation=True)
    await throw(plugin, "一群", group="100")
    await throw(plugin, "私聊", group="")
    assert "没有别人的" in (await pick(plugin, group="200"))[1]
    assert "漂着 0 个" in await run(plugin.remaining_bottles, Event(user="2", group="200"))
    assert "内容：私聊" in (await pick(plugin, group=""))[0].sent[0][0].text
    assert "内容：一群" in (await pick(plugin, group="100"))[0].sent[0][0].text
    # 群里不显示其他群的瓶子，私聊里显示全部
    assert "扔出的漂流瓶：1 个" in await run(plugin.my_bottles, Event(group="100"), "")
    assert "扔出的漂流瓶：2 个" in await run(plugin.my_bottles, Event(group=""), "")
    assert "没有扔过或捡到过" in await run(plugin.my_bottles, Event(group="200"), "1")


# ---------- 查看 ----------


async def test_remaining_shows_only_counts(plugin):
    await throw(plugin, "秘密内容")
    text = await run(plugin.remaining_bottles, Event())
    assert "漂着 1 个" in text and "1 个是你自己扔的" in text and "秘密" not in text


async def test_my_bottles(plugin):
    assert "还没有扔过" in await run(plugin.my_bottles, Event(), "")
    for i in range(7):
        await throw(plugin, f"内容{i}")
    await pick(plugin)
    first = await run(plugin.my_bottles, Event(), "")
    assert "扔出的漂流瓶：7 个" in first and "第 1/2 页" in first and "/我的漂流瓶 第2页" in first
    assert "内容0" in await run(plugin.my_bottles, Event(), "第2页")
    assert "内容0" in await run(plugin.my_bottles, Event(), "第 2 页")
    assert "一共只有 2 页" in await run(plugin.my_bottles, Event(), "第9页")
    assert "请填" in await run(plugin.my_bottles, Event(), "abc")
    assert "捡到的漂流瓶：1 个" in await run(plugin.my_bottles, Event(user="2"), "")
    picked = next(i for i in range(1, 8) if plugin.store.get(i).picker)
    for user in ("1", "2"):
        event = Event(user=user)
        await run(plugin.my_bottles, event, f"#{picked}")
        assert event.sent
    assert "没有扔过或捡到过" in await run(plugin.my_bottles, Event(user="3"), str(picked))
    assert "没有扔过或捡到过" in await run(plugin.my_bottles, Event(), "9" * 18)


async def test_help_matches_commands(plugin):
    text = await run(plugin.bottle_help, Event())
    names = {
        f.command_name
        for h in main.star_handlers_registry.get_handlers_by_module_name(main.__name__)
        for f in h.event_filters
        if isinstance(f, main.CommandFilter)
    }
    assert names == {
        "漂流瓶帮助",
        "扔漂流瓶",
        "捡漂流瓶",
        "我的漂流瓶",
        "剩余漂流瓶",
        "回漂流瓶",
        "举报漂流瓶",
        "漂流瓶排行榜",
    }
    assert all(f"/{name}" in text for name in names - {"漂流瓶帮助"})


async def test_example_dates_are_in_the_future(plugin):
    year = datetime.now().year + 1
    assert f"-t {year}-01-01" in await run(plugin.bottle_help, Event())
    assert f"-t {year}-01-01" in await throw(plugin, "你好 -t 3个")
    assert f"{year}-01-01" in await throw(plugin, f"你好 -t {year}-01-01")


async def test_help_is_editable(make):
    text = await run(make().bottle_help, Event())
    assert text.startswith("🍾 漂流瓶帮助菜单\n/扔漂流瓶") and "最多 9 张" in text and "最大 100 MB" in text
    assert text.endswith("漂流瓶在所有群之间漂，捡到的可能来自别的群") and "{" not in text
    custom = make(help_text="{prefix}捡漂流瓶 {未知} {0} {sea}", group_isolation=True)
    assert await run(custom.bottle_help, Event()) == "/捡漂流瓶 {未知} {0} 漂流瓶只在本群里漂"
    assert await run(make(help_text=" \n").bottle_help, Event()) == text


def test_config_hints_have_no_full_stop():
    schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
    group = schema.pop("bucket")
    assert_no_full_stop(group["hint"])
    for item in [*schema.values(), *group["items"].values()]:
        assert_no_full_stop(item["description"])
        assert_no_full_stop(item["hint"])
        assert_no_full_stop(str(item["default"]) if item["type"] != "list" else "\n".join(item["default"]))


async def test_old_default_help_is_upgraded(make, monkeypatch):
    old = "以前的默认内容"
    monkeypatch.setattr(main, "OLD_HELP", {main.hashlib.sha256(old.encode()).hexdigest()})
    config = Config(help_text=old)
    assert "{prefix}回漂流瓶" in main._help_text(config) == config["help_text"] and config.saved == 1
    config = Config(help_text="自己写的")
    assert main._help_text(config) == "自己写的" and config.saved == 0


# ---------- 次数和冷却 ----------


async def test_daily_limits(make, monkeypatch):
    plugin = make(daily_throws=2, daily_picks=1)
    assert "不能是空的" in await throw(plugin, "")  # 没扔成不算次数
    await throw(plugin, "a")
    broken = Comp.Reply(id=1, chain=[Comp.File(name="a.zip", file="/没有这个文件")])
    assert "没扔出去" in await run(plugin.throw_bottle, Event(chain=[broken, Comp.Plain("/扔漂流瓶 b")]))
    await throw(plugin, "b")
    assert "今天已经扔了 2 个" in await throw(plugin, "c")
    assert "编号是" in await throw(plugin, "别人不受影响", user="9")
    assert (await pick(plugin))[0].sent
    assert "今天已经捡了 1 个" in (await pick(plugin))[1]
    plugin.store._db.execute("UPDATE usage SET day = '2000-01-01'")
    assert "编号是" in await throw(plugin, "第二天")
    assert (await pick(plugin))[0].sent


async def test_empty_sea_and_failure_do_not_count(make):
    plugin = make(daily_picks=1, cooldown_seconds=60)
    assert "没有别人的" in (await pick(plugin))[1]
    await throw(plugin, "a")
    event = Event(user="2")
    event.fail = lambda chain: True
    assert "放回海里" in await run(plugin.pick_bottle, event)
    assert (await pick(plugin))[0].sent


async def test_cooldown(make):
    plugin = make(cooldown_seconds=60)
    await throw(plugin, "a")
    assert "秒再来吧" in await throw(plugin, "b")
    assert (await pick(plugin, user="1", platform="telegram"))[0].sent
    plugin.store._db.execute("UPDATE usage SET last_at = last_at - 61")
    assert "编号是 2" in await throw(plugin, "b")


async def test_junk(make):
    plugin = make(junk_probability=1, junk_messages=["一只靴子", " "], daily_picks=1)
    await throw(plugin, "a")
    assert (await pick(plugin))[1] == "一只靴子"
    assert "今天已经捡了 1 个" in (await pick(plugin))[1]
    assert plugin.store.summary()["floating"] == 1


# ---------- 定时 ----------


async def test_timed_bottle(plugin):
    assert "以后才能被捡到" in await throw(plugin, "新年快乐 -t 3天 -p")
    bottle = plugin.store.get(1)
    assert (bottle.content, bottle.poke, bottle.sealed) == ("新年快乐", True, True)
    assert abs(bottle.open_at - time.time() - 3 * 86400) < 5
    assert "没有别人的" in (await pick(plugin))[1]
    remaining = await run(plugin.remaining_bottles, Event(user="2"))
    assert "漂着 0 个" in remaining and "1 个定时漂流瓶还没到时间" in remaining
    assert "以后才能被捡到" in await run(plugin.my_bottles, Event(), "")
    event = Event()
    await run(plugin.my_bottles, event, "1")
    assert "以后才能被捡到" in event.sent[0][0].text
    now = int(time.time())
    plugin.store._db.execute("UPDATE bottles SET thrown_at = ?, open_at = ?", (now - 9 * 86400, now - 86400))
    event, _ = await pick(plugin)
    assert "（漂了 1 天）" in event.sent[0][0].text  # 从开放时开始算


@pytest.mark.parametrize(
    ("text", "content", "seconds"),
    [("a -t 90分钟", "a", 5400), ("a b -t2小时", "a b", 7200), ("-t 1 周", "", 604800), ("a -t 1h", "a", 3600)],
)
def test_timer_units(text, content, seconds):
    rest, _, open_at = main.options(text, None)
    assert rest == content and abs(open_at - time.time() - seconds) < 5


async def test_timer_dates_and_mistakes(plugin):
    zone = main.ZoneInfo("Asia/Shanghai")
    assert main.options("a -t 2033-01-02 08:30 -p", zone) == ("a", True, 1988238600)
    assert main.options("a -p -t 2033-01-02 08:30", zone) == ("a", True, 1988238600)
    # 只认末尾的选项，正文里的原样保留
    for text in ("x-t 3天 ls -t foo bar", "先 mkdir -p /data 再启动", "docker run -t 3d ubuntu bash", "ls -t foo"):
        assert main.options(text, None) == (text, False, 0)
    for text, reason in (
        ("a -t 明天", "没看懂"),
        ("a -t", "没看懂"),
        ("a -t 明天 8点", "没看懂"),
        ("a -t 2027/1/1 08:00", "没看懂"),
        ("a -t 2033-01-01 8点", "没看懂"),
        ("a -t 1 小时 30 分钟", "没看懂"),
        ("a -t 1 个 月", "没看懂"),
        ("-t 3天\n生日快乐", "没看懂"),
        ("-t 3d 生日快乐 小明 加油", "没看懂"),
        ("生日快乐 -t 3天 小明 加油 呀", "没看懂"),
        ("生日快乐 -t 2033-01-01 08:00\n小明", "没看懂"),
        ("a -t 2030-02-31", "没有 2030-02-31"),
        ("a -t 2001-01-01", "已经过了"),
        ("a -t 99年", "最多 10 年"),
    ):
        assert reason in await throw(plugin, text)
    assert plugin.store.summary()["total"] == 0


# ---------- 通知和回应 ----------


async def test_pick_notice(make):
    plugin = make()
    await throw(plugin, "群里", group="100")
    await pick(plugin, group="200")
    [(origin, mentioned, text)] = notices(plugin)
    assert (origin, mentioned) == ("aiocqhttp:GroupMessage:100", "1")
    assert text.startswith("🍾 你的 1 号漂流瓶漂了") and "小红" not in text
    await throw(plugin, "私聊", group="")
    await pick(plugin)
    assert len(notices(plugin)) == 1

    everywhere = make(pick_notice="群里和私聊")
    await throw(everywhere, "私聊", group="")
    await pick(everywhere)
    assert notices(everywhere)[0][:2] == ("aiocqhttp:FriendMessage:1", None)
    silent = make(pick_notice="关闭")
    await throw(silent, "群里")
    await pick(silent)
    assert notices(silent) == []


async def test_reply_back_and_forth(make):
    plugin = make(pick_notice="关闭")
    await throw(plugin, "一号", group="100")
    first, _ = await pick(plugin, group="200")
    await throw(plugin, "二号", group="100")
    await pick(plugin, group="200")
    card = first.sent[0][0].text
    assert "/回漂流瓶 内容" in card

    async def reply(text, quote=None, **kwargs):
        chain = [Comp.Reply(id=1, chain=[Comp.Plain(quote)])] if quote else []
        event = Event(chain=[*chain, Comp.Plain(f"/回漂流瓶 {text}")], **kwargs)
        return await run(plugin.reply_bottle, event)

    red = {"user": "2", "name": "小红", "group": "200"}
    # 引用优先，引用时开头的数字是内容
    assert "送给扔 1 号" in await reply("3 个愿望", card, **red)
    origin, mentioned, text = notices(plugin)[-1]
    assert (origin, mentioned) == ("aiocqhttp:GroupMessage:100", "1")
    assert "1 号漂流瓶有新的回应\n来自：小红\n内容：3 个愿望" in text
    # 扔的人引用通知接着回，送到捡瓶子的群
    assert "送给捡到 1 号" in await reply("祝你实现", text)
    assert notices(plugin)[-1][:2] == ("aiocqhttp:GroupMessage:200", "2")
    # 引用了看不出编号的消息，或别人的瓶子，不能悄悄换成最近的那个
    chain = [Comp.Reply(id=1, chain=[]), Comp.Plain("/回漂流瓶 你好")]
    assert "请写上编号" in await run(plugin.reply_bottle, Event(chain=chain, **red))
    assert "没有扔过或捡到过 1 号" in await reply("你好", card, user="7")
    refusal = await reply("520 爱你", **red)
    assert "没有扔过或捡到过 520 号" in refusal and "/回漂流瓶 1 520 爱你" in refusal
    assert "1 号" in await reply("第三句", "编号：1", **red)
    # 不引用：写编号，或默认最近的一个
    assert "2 号" in await reply("#2 你好", **red)
    assert "2 号" in await reply("谢谢")
    assert [note.content for note in plugin.store.get(1).replies] == ["3 个愿望", "祝你实现", "第三句"]
    # 不相干的人、没捡到的、空的、太长的
    assert "没有扔过或捡到过 1 号" in await reply("1 你好", user="7")
    assert "还没有捡到过" in await reply("你好", user="7")
    assert "不能是空的" in await reply("1", **red)
    assert "最多 500 字" in await reply("1 " + "长" * 501, **red)
    await throw(plugin, "三号")
    assert "还没有人捡到" in await reply("3 在吗")
    listing = await run(plugin.my_bottles, Event(), "")
    assert "2 条回应" in listing
    event = Event(user="2")
    await run(plugin.my_bottles, event, "1")
    assert "💌 回应（3 条）" in event.sent[0][0].text and "祝你实现" in event.sent[0][0].text


async def test_reply_limits_and_failures(plugin):
    await throw(plugin, "你好")
    await pick(plugin)
    plugin.context.send_message.side_effect = RuntimeError("平台不支持")

    async def reply(**kwargs):
        return await run(plugin.reply_bottle, Event("/回漂流瓶 在吗", **kwargs))

    assert "不一定会收到提醒" in await reply(user="2")
    plugin.context.send_message.side_effect = None
    plugin.context.send_message.return_value = False
    assert "不一定会收到提醒" in await reply(user="2")
    for _ in range(3):
        await reply(user="2")
    assert "已经连续回应 5 条" in await reply(user="2")
    await reply(user="1")
    assert "装进 1 号" in await reply(user="2")
    # 放回海里后，下一个人看不到以前的回应
    await plugin.web.release({"ids": [1]})
    event, _ = await pick(plugin, user="3")
    assert "回应（" not in event.sent[0][0].text and plugin.store.get(1).replies == []


async def test_quoted_number_ignores_the_content(plugin):
    """长瓶子在 Discord 上拆成几条，正文里提到的编号不能当成这个瓶子的编号。"""
    for _ in range(2):
        await throw(plugin, "短的", platform="discord")
    await throw(plugin, "长" * 2500 + "\n编号 1，上次的 1 号漂流瓶真有意思", platform="discord")
    red = {"user": "2", "platform": "discord"}
    pieces = {}
    for _ in range(3):
        event, _ = await pick(plugin, **red)
        pieces[plugin.store.latest(main.User("discord", "2", ""))] = [chain[0].text for chain in event.sent]
    number = main.texts.bottle_number
    assert [number(piece) for piece in (pieces[3][0], pieces[3][-1], pieces[2][0])] == [3, 3, 2]
    assert number("长长\n上次的 1 号漂流瓶真有意思\n长长") is None
    await run(plugin.reply_bottle, Event("/回漂流瓶 1 编号 9", **red))
    notice = notices(plugin)[-1][2]
    assert number(notice) == number(f"小明：\n{notice}") == 1
    assert number("🍾 你的 7 号漂流瓶漂了 3 天，被人捡到了") == 7
    assert number(await throw(plugin, "再来")) == 4
    assert number(await run(plugin.report_bottle, Event("/举报漂流瓶 2 8 号漂流瓶", **red))) == 2
    assert number(await run(plugin.reply_bottle, Event("/回漂流瓶 2 你好", **red))) == 2


async def test_reply_after_release(plugin):
    """回应的同时瓶子被放回海里，回应不能留给下一个人看到。"""
    await throw(plugin, "你好")
    await pick(plugin)
    stale = plugin.store.get(1)
    await plugin.web.release({"ids": [1]})
    red = main.User("aiocqhttp", "2", "小红")
    with pytest.raises(main.CourierError, match="放回海里"):
        await plugin.courier.reply(stale, red, "悄悄话")
    assert plugin.store.get(1).replies == []
    await plugin.web.delete({"ids": [1]})
    assert plugin.store.report(1, red, "") is False


async def test_old_notice_after_repick(plugin):
    """瓶子放回海里又被别人捡到后，引用以前的通知不能把话发给新的人。"""
    await throw(plugin, "你好")
    await pick(plugin)
    await run(plugin.reply_bottle, Event("/回漂流瓶 我是小红", user="2", name="小 *红* @all💌 7"))
    old = notices(plugin)[-1][2]

    async def answer(quote):
        # 适配器给的引用时间其实是收到消息的时间，不能用来判断
        chain = [Comp.Reply(id=1, chain=[Comp.Plain(quote)], time=int(time.time())), Comp.Plain("/回漂流瓶 你好呀")]
        return await run(plugin.reply_bottle, Event(chain=chain))

    assert "送给捡到 1 号" in await answer(old.replace("*", ""))  # Telegram 去掉了 Markdown 记号
    assert "送给捡到 1 号" in await answer(old) and "送给捡到 1 号" in await answer(f"小明：\n{old}")
    event = Event()
    await run(plugin.my_bottles, event, "1")
    card, sent = event.sent[0][0].text, "💌 回应已经送给捡到 1 号漂流瓶的人"
    assert "送给捡到 1 号" in await answer(card) and "送给捡到 1 号" in await answer(sent)
    await plugin.web.release({"ids": [1]})
    assert "以前的通知" in await answer(old)
    await pick(plugin, user="3", name="小刚", group="300")
    plugin.store._db.execute("UPDATE bottles SET picked_at = picked_at + 60")
    assert "以前的通知" in await answer(card) and "以前的通知" in await answer(sent)
    plugin.store._db.execute("UPDATE bottles SET picked_at = picked_at - 60")
    assert "以前的通知" in await answer(old)
    assert "以前的通知" in await answer("🍾 你的 1 号漂流瓶漂了 3 天，被人捡到了")
    assert "送给捡到" in await answer(notices(plugin)[-1][2])  # 最新的捡到通知
    plugin.store._db.execute("DELETE FROM replies")
    await run(plugin.reply_bottle, Event("/回漂流瓶 我是小刚", user="3", name="小刚"))
    assert "以前的通知" in await answer(old)
    assert [note.content for note in plugin.store.get(1).replies] == ["我是小刚"]
    assert "送给捡到" in await answer(notices(plugin)[-1][2])
    assert "送给捡到" in await answer("🌊 漂流瓶已经扔进大海，编号是 1")


async def test_picture_or_face_between_command_and_text(plugin, picture):
    """QQ 的适配器去掉空格后，指令名和文字连在一起，AstrBot 认不出来。"""
    image = Comp.Image.fromFileSystem(str(picture))
    for i, (middle, group) in enumerate(((image, "100"), (Comp.Face(id=14), "100"), (image, "")), 1):
        event = Event(chain=[Comp.Plain("/扔漂流瓶"), middle, Comp.Plain("你好呀")], group=group)
        event.message_str = "扔漂流瓶你好呀"
        assert f"编号是 {i}" in await run(plugin.missed_command, event)
        assert "你好呀" in plugin.store.get(i).content
    # AstrBot 自己认得出来的不能重复执行；飞书的富文本消息前面有空格
    for text in ("扔漂流瓶 你好", " 扔漂流瓶 你好"):
        event = Event("/扔漂流瓶 你好")
        event.message_str = text
        assert await run(plugin.missed_command, event) == ""


async def test_cancelled_while_picking(make, picture, monkeypatch):
    """AstrBot 重启时会取消正在处理的消息：还没看到内容的放回海里，看到了的算捡走。"""
    plugin = make(daily_picks=1)
    await run(plugin.throw_bottle, Event(chain=[Comp.Plain("/扔漂流瓶 你好"), Comp.Image.fromFileSystem(str(picture))]))

    async def cancelled_when(blocked):
        event, reached = Event("/捡漂流瓶", user="2", platform="telegram"), asyncio.Event()
        send = event.send

        async def slow_send(chain):
            if isinstance(chain.chain[0], blocked):
                reached.set()
                await asyncio.sleep(60)
            await send(chain)

        event.send = slow_send
        task = asyncio.create_task(run(plugin.pick_bottle, event))
        await reached.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return plugin.store.get(1).picker

    assert await cancelled_when(Comp.Plain) is None
    assert (await cancelled_when(Comp.Image)).id == "2"  # 次数已经退回，才能再捡一次


async def test_fetch_error_after_text_is_out(plugin, picture, monkeypatch):
    """文字发出后取附件出什么错都只算附件没发出来，不能说瓶子放回海里了。"""
    await run(plugin.throw_bottle, Event(chain=[Comp.Plain("/扔漂流瓶 你好"), Comp.Image.fromFileSystem(str(picture))]))

    async def closed(item):
        raise sqlite3.ProgrammingError("Cannot operate on a closed database.")

    monkeypatch.setattr(plugin.vault, "fetch", closed)
    event, reply = await pick(plugin, platform="telegram")
    assert reply == "" and "图片 没发出来" in event.sent[-1][0].text
    assert plugin.store.get(1).picker.id == "2" and "被人捡到了" in notices(plugin)[-1][2]


async def test_cancelled_while_saving(plugin, picture, monkeypatch):
    """写数据库时被取消，瓶子已经入海的，附件要留着。"""
    add, started = plugin.store.add, asyncio.Event()
    loop = asyncio.get_running_loop()

    def slow_add(*args, **kwargs):
        loop.call_soon_threadsafe(started.set)
        time.sleep(0.2)
        return add(*args, **kwargs)

    monkeypatch.setattr(plugin.store, "add", slow_add)
    chain = [Comp.Plain("/扔漂流瓶 你好"), Comp.Image.fromFileSystem(str(picture))]

    async def throwing():
        await run(plugin.throw_bottle, Event(chain=chain))
        await asyncio.sleep(0)

    task = asyncio.create_task(throwing())
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    [item] = plugin.store.get(1).attachments
    assert plugin.folder.path(item).is_file()


async def test_slack_files_need_token(plugin, monkeypatch):
    """Slack 不带令牌时会跳到登录网页，不能把网页当成文件存下来。"""

    async def file(request):
        if request.headers.get("Authorization") != "Bearer good":
            raise web.HTTPFound("/login")
        return web.Response(body=b"video")

    async def login(_):
        return web.Response(text="<html>login</html>", content_type="text/html")

    app = web.Application()
    app.add_routes([web.get("/v.mp4", file), web.get("/login", login)])
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    address = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}/v.mp4"
    media = sys.modules[main.MediaFolder.__module__]

    async def throw_with(token):
        event = Event(chain=[Comp.Plain("/扔漂流瓶 hi"), Comp.File(name="v.mp4", url=address)], platform="slack")
        event.web_client = type("Client", (), {"token": token})()
        assert media._slack_token(event, "https://files.slack.com/a") == token
        assert media._slack_token(event, "https://evil.com/files.slack.com") == ""
        monkeypatch.setattr(media, "_slack_token", lambda event, url: token)
        text = await run(plugin.throw_bottle, event)
        monkeypatch.undo()
        return text

    assert "files:read" in await throw_with("bad")
    assert "编号是 1" in await throw_with("good")
    [item] = plugin.store.get(1).attachments
    assert plugin.folder.path(item).read_bytes() == b"video"
    await runner.cleanup()


async def test_quote_and_mention_bot_without_prefix(plugin):
    """QQ 引用别人时自动 @ 了对方，再 @ 机器人，不写前缀也要能用。"""
    chain = [
        Comp.Reply(id=1, chain=[Comp.Plain("话")]),
        Comp.At(qq="5", name="张三"),
        Comp.At(qq="999", name="机器人"),
        Comp.Plain("扔漂流瓶 你好"),
    ]
    event = Event(chain=chain)
    event.message_str = "@张三(5) 扔漂流瓶 你好"
    assert "编号是 1" in await run(plugin.missed_command, event)
    assert plugin.store.get(1).content == "你好"


async def test_platform_without_quotes_needs_number(plugin):
    """KOOK 等平台看不到引用，没写编号时不能猜，提示里直接带上编号。"""
    for text in ("a", "b"):
        await throw(plugin, text, platform="kook")
        event, _ = await pick(plugin, platform="kook")
    number = plugin.store.latest(main.User("kook", "2", ""))
    assert event.sent[0][0].text.endswith(f"发送 /回漂流瓶 {number} 内容，可以回应扔瓶子的人")
    red = {"user": "2", "platform": "kook"}
    assert "请写上漂流瓶的编号" in await run(plugin.reply_bottle, Event("/回漂流瓶 谢谢你", **red))
    assert "请写上漂流瓶的编号" in await run(plugin.report_bottle, Event("/举报漂流瓶 广告", **red))
    await run(plugin.reply_bottle, Event("/回漂流瓶 1 谢谢你", **red))
    assert notices(plugin)[-1][2].endswith("发送 /回漂流瓶 1 内容，可以接着回")


async def test_failed_pick_does_not_undo_what_happened_since(plugin):
    """平台报了错但消息其实发出去了：已经回应的不能抹掉，换人捡到的不能抢回来。"""
    await throw(plugin, "你好")
    event = Event("/捡漂流瓶", user="2")

    async def reply_then_fail(chain):
        if not plugin.store.get(1).replies:
            await run(plugin.reply_bottle, Event("/回漂流瓶 1 收到啦", user="2"))
        raise TimeoutError

    event.send = reply_then_fail
    assert await run(plugin.pick_bottle, event) == ""
    assert [note.content for note in plugin.store.get(1).replies] == ["收到啦"]

    await plugin.web.release({"ids": [1]})

    async def repicked_then_fail(chain):
        if plugin.store.get(1).picker.id == "2":
            await plugin.web.release({"ids": [1]})
            await pick(plugin, user="3")
        raise TimeoutError

    event.send = repicked_then_fail
    assert await run(plugin.pick_bottle, event) == ""
    assert plugin.store.get(1).picker.id == "3"


async def test_stop_waits_for_commands(make, monkeypatch):
    """停用插件时，正在捡的先做完或还回去，再关数据库。"""
    plugin = make(daily_picks=1)
    await throw(plugin, "你好")
    monkeypatch.setattr(main, "STOP_TIMEOUT", 0.2)
    event, reached = Event("/捡漂流瓶", user="2"), asyncio.Event()

    async def stuck(chain):
        reached.set()
        await asyncio.sleep(60)

    event.send = stuck
    task = asyncio.create_task(run(plugin.pick_bottle, event))
    await reached.wait()
    await asyncio.wait_for(plugin.terminate(), 5)
    assert task.cancelled()
    plugin = make(daily_picks=1)
    assert plugin.store.get(1).picker is None
    assert (await pick(plugin))[0].sent


async def test_timer_edit_while_picked(plugin, monkeypatch):
    """管理员改定时的瞬间瓶子被捡走，不能变成已经捡走却还没开放。"""
    await throw(plugin, "你好")
    update = plugin.store.update

    def picked_first(*args, **kwargs):
        plugin.store.pick(main.User("aiocqhttp", "2", "小红"), main.Place("a", "a"), None)
        return update(*args, **kwargs)

    monkeypatch.setattr(plugin.store, "update", picked_first)
    await plugin.web.save({"id": 1, "content": "你好", "open_at": int(time.time()) + 86400}, "admin")
    assert plugin.store.get(1).open_at == 0 and plugin.store.get(1).picker


async def test_stop_while_uploading(make, s3, monkeypatch):
    """停用时正在把数据写成文件，临时文件不能留下，改动要传完。"""
    plugin, started, loop = make(bucket=s3.config), asyncio.Event(), asyncio.get_running_loop()
    await plugin.vault.sync()
    snapshot = plugin.store.snapshot

    def slow(*args):
        loop.call_soon_threadsafe(started.set)
        time.sleep(0.3)
        return snapshot(*args)

    await throw(plugin, "你好")
    monkeypatch.setattr(plugin.store, "snapshot", slow)
    await plugin.initialize()
    await started.wait()
    await asyncio.wait_for(plugin.terminate(), 5)
    assert files(plugin) == [] and s3.contents() == ["你好"] and not unsaved(plugin)


async def test_chatter_is_not_woken(plugin):
    """普通聊天不能激活插件，否则会占用 AstrBot 的限流名额；漏掉的指令要能激活。"""
    [handler] = [
        h
        for h in main.star_handlers_registry.get_handlers_by_module_name(main.__name__)
        if h.handler_name == "missed_command"
    ]
    [item] = handler.event_filters
    reply = Comp.Reply(id=1, chain=[Comp.Plain("话")])

    def active(*chain, woken=False, text=""):
        event = Event(chain=list(chain))
        event.is_at_or_wake_command, event.message_str = woken, text
        return item.filter(event, None)

    assert not active(Comp.Plain("今天天气不错"))
    assert not active(reply, Comp.Plain("说得对"))
    assert not active(Comp.Plain("/帮助"), woken=True, text="帮助")
    assert not active(Comp.Plain("/扔漂流瓶 你好"), woken=True, text="扔漂流瓶 你好")
    assert active(reply, Comp.At(qq="5", name="张三"), Comp.Plain("/扔漂流瓶"))


async def test_quoted_voice_with_transcription(plugin, server):
    """打开语音转文字后，引用里的语音已经被换成文字，要取回原来的语音。"""
    plugin.context.get_config.return_value["provider_stt_settings"] = {"enable": True}
    voice = {"message": [{"type": "record", "data": {"file": "a.amr", "url": f"{server}/ok"}}]}
    chain = [Comp.Reply(id=1, chain=[Comp.Plain("啦啦啦")]), Comp.Plain("/扔漂流瓶 听我唱歌")]
    assert "1 条语音" in await run(plugin.throw_bottle, Event(chain=chain, bot=Bot(get_msg=voice)))
    chain = [Comp.Reply(id=1, chain=[Comp.Plain("只是文字")]), Comp.Plain("/扔漂流瓶")]
    for answer in ({"message": [{"type": "text", "data": {"text": "只是文字"}}]}, RuntimeError("读不到")):
        assert "编号是" in await run(plugin.throw_bottle, Event(chain=chain, bot=Bot(get_msg=answer)))
    assert plugin.store.get(3).content == "只是文字"


async def test_settle_survives_repeated_cancel():
    settle = sys.modules[main.BottleStore.__module__].settle
    results = []

    def slow():
        time.sleep(0.2)
        return "写好了"

    async def work():
        results.append(await settle(slow))
        await asyncio.sleep(0)
        results.append("不该到这里")

    task = asyncio.create_task(work())
    for _ in range(3):
        await asyncio.sleep(0.03)
        task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert results == ["写好了"]


async def test_renamed_command_with_space(plugin, monkeypatch):
    names = plugin._names
    monkeypatch.setattr(plugin, "_names", lambda name: ["瓶子 扔"] if name == "throw_bottle" else names(name))
    assert await run(plugin.missed_command, Event("/瓶子  扔 你好")) == ""  # AstrBot 自己会执行


async def test_prepared_file_is_used_before_the_link(plugin, tmp_path):
    """AstrBot 已经把语音转好放在 path 里时，链接过期也能装进瓶子。"""
    (tmp_path / "voice.wav").write_bytes(b"wav")
    record = Comp.Record(file="a.amr", url="http://127.0.0.1:9/a.amr")
    record.path = str(tmp_path / "voice.wav")
    assert "编号是 1" in await run(plugin.throw_bottle, Event(chain=[Comp.Plain("/扔漂流瓶"), record]))


async def test_undeleted_files_are_swept(plugin, picture, monkeypatch):
    """删除时文件正被占用，过后要清掉；数据库是空的时一个都不能动。"""
    await run(plugin.throw_bottle, Event(chain=[Comp.Plain("/扔漂流瓶"), Comp.Image.fromFileSystem(str(picture))]))
    [used] = files(plugin)
    other = plugin.folder.root / "用户自己放的.txt"
    for path in (plugin.folder.root / f"{'a' * 32}.png", plugin.folder.root / ("b" * 32), other):
        path.write_bytes(b"x")
        os.utime(path, (1, 1))
    os.utime(plugin.folder.root / used, (1, 1))
    recent = plugin.folder.root / f"{'c' * 32}.png"
    recent.write_bytes(b"x")
    monkeypatch.setattr(plugin.store, "has_bottles", lambda: False)
    await plugin.clean()
    assert len(files(plugin)) == 5
    monkeypatch.undo()
    await plugin.clean()
    assert files(plugin) == sorted([used, other.name, recent.name])


async def test_pick_refunds_when_database_fails(make, monkeypatch):
    plugin = make(daily_picks=1)
    await throw(plugin, "你好")
    pick_bottle = plugin.store.pick

    def broken(*args):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(plugin.store, "pick", broken)
    assert "没能捞上来" in (await pick(plugin))[1]
    monkeypatch.setattr(plugin.store, "pick", pick_bottle)
    assert (await pick(plugin))[0].sent


async def test_face_text_right_after_command(plugin):
    """QQ 官方和 Satori 把表情写成文字，紧跟在指令后面时 AstrBot 认不出来。"""
    for i, face in enumerate(("[表情]", "[表情:[满头问号]]"), 1):
        assert f"编号是 {i}" in await run(plugin.missed_command, Event(f"/扔漂流瓶{face}你好"))
        assert plugin.store.get(i).content == f"{face}你好"


async def test_stop_while_database_fails(make, monkeypatch):
    """重载插件时数据库刚好写不进去，也要能停下来。"""
    plugin, started, loop = make(), asyncio.Event(), asyncio.get_running_loop()

    def full(before):
        loop.call_soon_threadsafe(started.set)
        time.sleep(0.2)
        raise sqlite3.OperationalError("disk is full")

    monkeypatch.setattr(plugin.store, "expire", full)
    await plugin.initialize()
    await started.wait()
    await asyncio.wait_for(plugin.terminate(), 5)


async def test_cancelled_while_cleaning(plugin, picture, monkeypatch):
    """清理到期附件时重载插件，文件不能留在磁盘上没人管。"""
    await run(plugin.throw_bottle, Event(chain=[Comp.Plain("/扔漂流瓶 你好"), Comp.Image.fromFileSystem(str(picture))]))
    await pick(plugin)
    plugin.store._db.execute("UPDATE bottles SET picked_at = 1")
    plugin.store._db.execute("UPDATE attachments SET added_at = 1")
    expire, started, loop = plugin.store.expire, asyncio.Event(), asyncio.get_running_loop()

    def slow_expire(before):
        paths = expire(before)
        loop.call_soon_threadsafe(started.set)
        time.sleep(0.2)
        return paths

    monkeypatch.setattr(plugin.store, "expire", slow_expire)
    task = asyncio.create_task(plugin.clean())
    await started.wait()
    task.cancel()
    await asyncio.wait([task])
    assert plugin.store.get(1).attachments == [] and files(plugin) == []


async def test_latest_within_one_second(plugin):
    red = main.User("aiocqhttp", "2", "小红")
    for i in range(12):
        await throw(plugin, str(i))
    for _ in range(12):
        event, _ = await pick(plugin)
        assert f"编号：{plugin.store.latest(red)}\n" in event.sent[0][0].text
    await run(plugin.reply_bottle, Event("/回漂流瓶 5 你好", user="2"))
    await run(plugin.reply_bottle, Event("/回漂流瓶 5 你也好", user="1"))
    assert plugin.store.latest(red) == 5


async def test_options_after_faces_and_pictures(plugin, picture):
    """QQ 的适配器会去掉每段文字两头的空格。"""
    middle = [Comp.Face(id=14), Comp.Image.fromFileSystem(str(picture)), Comp.At(qq="5", name="张三")]
    for i, component in enumerate(middle, 1):
        chain = [Comp.Plain("/扔漂流瓶 生日快乐"), component, Comp.Plain("-t 3天 -p")]
        assert "以后才能被捡到" in await run(plugin.throw_bottle, Event(chain=chain))
        assert plugin.store.get(i).poke
    assert [plugin.store.get(i).content for i in (1, 2, 3)] == ["生日快乐[表情]", "生日快乐", "生日快乐 @张三"]


async def test_faces_are_kept_as_text(plugin):
    face = Comp.Face(id=14)
    assert "编号是 1" in await run(plugin.throw_bottle, Event(chain=[Comp.Plain("/扔漂流瓶 你好"), face]))
    assert "编号是 2" in await run(plugin.throw_bottle, Event(chain=[Comp.Plain("/扔漂流瓶"), face]))
    assert [plugin.store.get(i).content for i in (1, 2)] == ["你好[表情]", "[表情]"]


async def test_video_as_file_where_unsupported(plugin, server):
    reply = Comp.Reply(id=1, chain=[Comp.Video(file=f"{server}/ok")])
    for platform, kind in (("webchat", Comp.File), ("slack", Comp.File), ("telegram", Comp.Video)):
        await run(plugin.throw_bottle, Event(chain=[reply, Comp.Plain("/扔漂流瓶")]))
        event, _ = await pick(plugin, platform=platform)
        assert isinstance(event.sent[1][0], kind)


async def test_telegram_large_files(plugin, picture, server):
    """照片发不出去时改成文件；超过上限的说清楚，不让人反复去取。"""
    chain = [Comp.Reply(id=1, chain=[Comp.File(name="a.zip", url=f"{server}/ok")]), Comp.Plain("/扔漂流瓶")]
    await run(plugin.throw_bottle, Event(chain=[*chain, Comp.Image.fromFileSystem(str(picture))]))
    plugin.store._db.execute("UPDATE attachments SET size = 60 * 1048576 WHERE kind = 'file'")
    event = Event(user="2", platform="telegram")
    event.fail = lambda chain: isinstance(chain[0], Comp.Image) or getattr(chain[0], "name", "") == "a.zip"
    await run(plugin.pick_bottle, event)
    [_, image, note] = event.sent
    assert isinstance(image[0], Comp.File) and image[0].name.endswith(".png")
    assert note[0].text == "a.zip 超过了 Telegram 的 50 MB 上限，发不出来"


async def test_reply_with_auto_mention(plugin):
    await throw(plugin, "你好")
    await pick(plugin)
    quote = Comp.Reply(id=1, chain=[Comp.Plain("编号：1")])
    event = Event(chain=[quote, Comp.At(qq="555", name="张三"), Comp.Plain("/回漂流瓶 收到")], user="2")
    event.is_at_or_wake_command = False
    assert "送给扔 1 号" in await run(plugin.missed_command, event)
    assert plugin.store.get(1).replies[0].content == "收到"


async def test_telegram_reply_to_bot(plugin):
    """引用机器人的消息时，适配器会在最前面加「/ 」，去掉唤醒前缀后仍然不是指令。"""
    await throw(plugin, "你好")
    await pick(plugin, platform="telegram")
    quote = Comp.Reply(id=1, chain=[Comp.Plain("编号：1")], sender_id="999")

    async def send(text, message_str):
        event = Event(chain=[quote, Comp.Plain(text)], user="2", platform="telegram")
        event.message_str = message_str
        return event, await run(plugin.missed_command, event)

    assert "回应已经送给扔 1 号" in (await send("/ /回漂流瓶 收到", "/回漂流瓶 收到"))[1]
    # 没写前缀时 AstrBot 自己能认出来，不能重复执行
    event, text = await send("/ 回漂流瓶 再来", "回漂流瓶 再来")
    assert text == ""
    await run(plugin.reply_bottle, event)
    assert [note.content for note in plugin.store.get(1).replies] == ["收到", "再来"]


async def test_reply_with_picture_is_refused(plugin, picture):
    await throw(plugin, "你好")
    await pick(plugin)
    image = Comp.Image.fromFileSystem(str(picture))
    event = Event(chain=[Comp.Plain("/回漂流瓶 看图"), image], user="2")
    assert "只能是文字" in await run(plugin.reply_bottle, event)
    # 被引用的消息里有图片不受影响
    quote = Comp.Reply(id=1, chain=[Comp.Plain("编号：1"), image])
    assert "送给扔 1 号" in await run(plugin.reply_bottle, Event(chain=[quote, Comp.Plain("/回漂流瓶 好看")], user="2"))


async def test_text_cannot_mention_everyone(plugin):
    """群友写的文字不能借机器人 @ 所有人，QQ 上原样显示。"""
    nasty = '@everyone大家好 <@&12> <!channel> (met)all(met) <at user_id="all"></at> a@b.com'
    await throw(plugin, nasty, platform="discord")
    event, _ = await pick(plugin, platform="discord", user="2")
    shown = event.sent[0][0].text
    for part in ("@everyone", "<@&12>", "<!channel>", "(met)", "<at"):
        assert part not in shown
    assert "a@b.com" in shown and shown.replace("\u200b", "").count(nasty) == 1
    assert "@here" not in await run(plugin.my_bottles, Event(user="2", platform="discord"), "")
    await run(plugin.reply_bottle, Event("/回漂流瓶 @here 你好", user="2", platform="discord"))
    assert "@here" not in notices(plugin)[-1][2] and "你好" in notices(plugin)[-1][2]
    await throw(plugin, nasty)
    assert nasty in (await pick(plugin))[0].sent[0][0].text


async def test_telegram_text_and_pictures_are_separate(plugin, picture):
    images = [Comp.Image.fromFileSystem(str(picture))] * 2
    await run(plugin.throw_bottle, Event(chain=[Comp.Plain("/扔漂流瓶 你好"), *images]))
    event = Event(user="2", platform="telegram")
    event.fail = lambda chain: not isinstance(chain[0], Comp.Plain)
    assert await run(plugin.pick_bottle, event) == ""
    assert len(event.sent) == 2 and "你好" in event.sent[0][0].text and "图片 没发出来" in event.sent[1][0].text


async def test_hints_follow_renamed_and_disabled_commands(plugin, picture, monkeypatch):
    names = plugin._names
    renamed = {"reply_bottle": ["回信"], "my_bottles": ["瓶子"], "throw_bottle": ["扔瓶"]}
    monkeypatch.setattr(plugin, "_names", lambda name: [*renamed.get(name, []), *names(name)])
    assert "/扔瓶 内容" in await run(plugin.my_bottles, Event(), "")
    assert "发送 /扔瓶" in await run(plugin.throw_bottle, Event("/扔漂流瓶"))
    image = Comp.Image.fromFileSystem(str(picture))
    await run(plugin.throw_bottle, Event(chain=[Comp.Plain("/扔漂流瓶 你好"), image]))
    event = Event(user="2")
    event.fail = lambda chain: any(isinstance(c, Comp.Image) for c in chain)
    await run(plugin.pick_bottle, event)
    assert "/回信 内容" in event.sent[0][0].text and "/瓶子 1 可以再取" in event.sent[1][0].text
    assert "/瓶子 编号" in await run(plugin.my_bottles, Event(), "")
    await run(plugin.reply_bottle, Event("/回漂流瓶 收到", user="2"))
    assert "/回信 内容" in notices(plugin)[-1][2]
    # 停用的指令不再提示
    monkeypatch.setattr(plugin, "_names", lambda name: [] if name == "reply_bottle" else names(name))
    await throw(plugin, "第二个")
    assert "引用这条消息" not in (await pick(plugin))[0].sent[0][0].text


async def test_auto_mention_respects_permission(plugin):
    """面板里把指令设成仅管理员可用后，引用的方式也不能绕过。"""
    handler = next(
        h
        for h in main.star_handlers_registry.get_handlers_by_module_name(main.__name__)
        if h.handler_name == "throw_bottle"
    )
    handler.event_filters.insert(0, main.PermissionTypeFilter(main.filter.PermissionType.ADMIN))
    chain = [Comp.Reply(id=1, chain=[Comp.Plain("话")]), Comp.At(qq="5", name="张三"), Comp.Plain("/扔漂流瓶 你好")]
    try:
        for admin, expected in ((False, 0), (True, 1)):
            event = Event(chain=chain)
            event.is_at_or_wake_command = False
            event.is_admin = lambda admin=admin: admin
            await run(plugin.missed_command, event)
            assert plugin.store.summary()["total"] == expected
    finally:
        handler.event_filters.pop(0)


async def test_failure_after_delivery_keeps_bottle_picked(plugin, server):
    reply = Comp.Reply(id=1, chain=[Comp.File(name="a.zip", url=f"{server}/ok")])
    await run(plugin.throw_bottle, Event(chain=[reply, Comp.Plain("/扔漂流瓶 你好")]))
    event = Event(user="2")
    event.fail = lambda chain: bool(event.sent)  # 只有第一条发得出去
    assert await run(plugin.pick_bottle, event) == ""
    assert plugin.store.get(1).picker is not None


# ---------- 举报、黑名单和清理 ----------


async def test_report_and_ban(plugin):
    await throw(plugin, "广告")
    await throw(plugin, "正常", user="5")
    while plugin.store.get(1).picker is None:
        await pick(plugin)
    assert "已经举报 1 号" in await run(plugin.report_bottle, Event("/举报漂流瓶 1 是广告", user="2"))
    await run(plugin.report_bottle, Event("/举报漂流瓶 1 还是广告", user="2"))  # 同一个人只算一次
    assert "没有扔过或捡到过" in await run(plugin.report_bottle, Event("/举报漂流瓶 1", user="7"))
    data = await plugin.web.bottles({"status": "reported"})
    assert [item["id"] for item in data["items"]] == [1] and data["summary"]["reported"] == 1
    detail = await plugin.web.bottle({"id": 1})
    assert [note["content"] for note in detail["reports"]] == ["还是广告"]

    person = {key: detail["thrown"][key] for key in ("platform", "user_id", "name")}
    await plugin.web.ban({**person, "banned": True})
    assert "已经禁止你扔" in await throw(plugin, "再来")
    assert "已经禁止你回应" in await run(plugin.reply_bottle, Event("/回漂流瓶 1 哼"))
    assert (await plugin.web.bottle({"id": 1}))["banned"] == {"thrown": True, "picked": False}
    assert [x["user_id"] for x in (await plugin.web.bans({}))["items"]] == ["1"]
    await plugin.web.ban({**person, "banned": False})
    assert "编号是" in await throw(plugin, "再来")
    await plugin.web.dismiss({"id": 1})
    assert (await plugin.web.bottles({}))["summary"]["reported"] == 0
    with pytest.raises(main.WebError):
        await plugin.web.ban({"platform": "webui", "user_id": "root", "banned": True})


async def test_expired_attachments(plugin, picture):
    chain = [Comp.Plain("/扔漂流瓶"), Comp.Image.fromFileSystem(str(picture))]
    for _ in range(4):
        await run(plugin.throw_bottle, Event(chain=chain))
    for _ in range(3):
        await pick(plugin)
    picked = [i for i in range(1, 5) if plugin.store.get(i).picker]
    old, reported, recent = picked
    plugin.store._db.execute(f"UPDATE bottles SET picked_at = picked_at - 31 * 86400 WHERE id IN ({old}, {reported})")
    plugin.store._db.execute("UPDATE attachments SET added_at = added_at - 32 * 86400")
    await run(plugin.report_bottle, Event(f"/举报漂流瓶 {reported}", user="2"))
    await plugin.clean()
    assert [len(plugin.store.get(i).attachments) for i in (old, reported, recent)] == [0, 1, 1]
    assert len(files(plugin)) == 3 and plugin.store.get(old).cleaned == 1
    event = Event(user="2")
    await run(plugin.my_bottles, event, str(old))
    assert "1 个附件已经清理" in event.sent[0][0].text
    await plugin.web.save({"id": old, "content": "", "sender_name": "改名"}, "root")


async def test_attachment_added_after_pick_is_kept(plugin, picture):
    """给早就捡走的瓶子补附件，从补上时算起，不会马上被清理。"""
    await throw(plugin, "你好")
    await pick(plugin)
    plugin.store._db.execute("UPDATE bottles SET picked_at = 1")
    token = (await plugin.web.upload(Upload("a.txt", b"abc")))["token"]
    await plugin.web.save({"id": 1, "content": "你好", "uploads": [token]}, "admin")
    await plugin.clean()
    assert len(plugin.store.get(1).attachments) == 1
    plugin.store._db.execute("UPDATE attachments SET added_at = 1")
    await plugin.clean()
    assert plugin.store.get(1).attachments == [] and files(plugin) == []


async def test_background_cleaning_stops(make):
    plugin = make()
    await plugin.initialize()
    await asyncio.sleep(0.05)
    assert not plugin._maintainer.done()
    await plugin.terminate()
    assert plugin._maintainer.cancelled()


# ---------- 存储桶 ----------

bucket_module = sys.modules[main.BucketSettings.__module__]
vault_module = sys.modules[main.Vault.__module__]


class FakeS3:
    """记录收到的文件，每个桶单独放；down 里的桶所有请求都返回没有权限。"""

    def __init__(self):
        self.files, self.down, self.requests, self.etag = {}, set(), [], True
        self.gone, self.sized = False, True  # gone：反向代理对什么都回 404；sized：HEAD 带不带文件大小
        self.plain, self.odd = False, ""  # 404 不带错误代码，或带一个少见的
        self.parked = False  # 域名停用了，对什么都返回一个网页
        self.frozen = False  # 文件都在，但归档了读不了
        self.vague = False  # 密钥没有列出文件的权限，没有的文件也回 403

    async def handle(self, request):
        name = request.path.removeprefix("/")
        self.requests.append((request.method, name))
        body = await request.read()
        assert request.headers["x-amz-content-sha256"] == hashlib.sha256(body).hexdigest()
        # 按实际收到的地址和请求头重算签名
        signed = bucket_module.sign(
            request.method,
            f"http://{request.headers['Host']}{request.raw_path}",
            {},
            request.headers["x-amz-content-sha256"],
            region="us-east-1",
            access_key="id",
            secret_key="key",
            now=datetime.strptime(request.headers["x-amz-date"], "%Y%m%dT%H%M%SZ"),
        )
        assert request.headers["Authorization"] == signed["Authorization"]
        assert request.headers["Accept-Encoding"] == "identity"
        if name.partition("/")[0] in self.down:
            return web.Response(status=403, text="<Error><Code>AccessDenied</Code></Error>")
        if self.parked:
            return web.Response(text="<html>此域名出售</html>")
        if self.gone:
            return web.Response(status=404, text="404 page not found")
        if request.method == "PUT":
            self.files[name] = body
            return web.Response(status=204 if self.plain else 200)
        if request.method == "DELETE":
            self.files.pop(name, None)
            return web.Response(status=204)
        if name not in self.files and self.vague:
            return web.Response(status=403, text="<Error><Code>AccessDenied</Code></Error>")
        if name not in self.files and self.plain:
            return web.Response(status=404, text=self.odd)
        if name not in self.files:
            return web.Response(status=404, text="<Error><Code>NoSuchKey</Code></Error>")
        if self.frozen and request.method == "GET" and "probe-" not in name:
            return web.Response(status=403, text="<Error><Code>InvalidObjectState</Code></Error>")
        content = self.files[name]
        headers = {"ETag": f'"{hashlib.md5(content).hexdigest()}"'} if self.etag else {}
        if request.method == "HEAD" and not self.sized:
            return web.StreamResponse(headers=headers)
        return web.Response(body=content, headers=headers)

    def names(self, box="box"):
        return sorted(name for name in self.files if name.startswith(f"{box}/"))

    def attachments(self, box="box"):
        return [name for name in self.names(box) if not name.endswith(".db")]

    def contents(self, box="box"):
        """桶里的数据库有哪些瓶子。"""
        db = sqlite3.connect(":memory:")
        db.deserialize(self.files[f"{box}/目录/bottles.db"])
        rows = db.execute("SELECT content FROM bottles ORDER BY id").fetchall()
        db.close()
        return [row[0] for row in rows]


@pytest.fixture
async def s3():
    fake = FakeS3()
    app = web.Application(client_max_size=10**8)
    app.router.add_route("*", "/{name:.*}", fake.handle)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    fake.config = {
        "enabled": True,
        "endpoint": f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}",
        "bucket": "box",
        "access_key": "id",
        "secret_key": "key",
        "prefix": "/目录/",
    }
    yield fake
    await runner.cleanup()


def data_files(plugin):
    """插件数据目录里的数据库文件。"""
    return sorted(p.name for p in plugin.folder.root.parent.iterdir() if ".db" in p.name)


def unsaved(plugin):
    return "unsaved.db" in data_files(plugin)


async def retry(plugin):
    """不等重试时间，马上再同步。"""
    plugin.vault._hurry()
    await plugin.vault.sync()


async def throw_picture(plugin, picture, text="看图"):
    return await run(
        plugin.throw_bottle, Event(chain=[Comp.Plain(f"/扔漂流瓶 {text}"), Comp.Image.fromFileSystem(str(picture))])
    )


async def storage(plugin):
    status = (await plugin.web.bottles({}))["storage"]
    assert_no_full_stop(status["error"])
    return status


async def test_bucket_holds_everything(make, picture, s3):
    plugin = make(bucket=s3.config)
    await plugin.vault.sync()
    await throw_picture(plugin, picture)
    assert unsaved(plugin)  # 还没上传的改动先落盘
    await plugin.vault.sync()
    [name] = s3.attachments()
    assert name.startswith("box/目录/") and s3.files[name] == PNG and s3.contents() == ["看图"]
    assert files(plugin) == [] and data_files(plugin) == []  # 核对完本地的马上删掉
    status = await storage(plugin)
    assert (
        status["home"] == "box（127.0.0.1）" and not status["error"] and not status["switching"] and not status["old"]
    )
    requests = len(s3.requests)
    await plugin.vault.sync()
    assert len(s3.requests) == requests  # 没有改动就不上传
    [item] = (await plugin.web.bottle({"id": 1}))["attachments"]
    assert not item["missing"] and (await plugin.web.preview({"id": item["id"]}))["url"].startswith("data:image/png")
    plugin.folder.remove(files(plugin))
    event, _ = await pick(plugin)
    # 要从桶里下载的，先发文字再发附件
    assert [type(chain[0]) for chain in event.sent] == [Comp.Plain, Comp.Image]
    [local] = files(plugin)
    await plugin.vault.sync()
    assert files(plugin) == [local]  # 刚发出去的，协议端可能还要来取
    plugin.vault._used[local] -= vault_module.KEEP_SECONDS
    await plugin.vault.sync()
    assert files(plugin) == []
    await plugin.web.delete({"ids": [1]})
    await plugin.vault.sync()
    assert s3.names() == ["box/目录/bottles.db"] and s3.contents() == []


async def test_bucket_data_survives_restart_and_reinstall(make, picture, s3, tmp_path):
    plugin = make(bucket=s3.config)
    await plugin.initialize()
    await throw_picture(plugin, picture)
    await plugin.terminate()  # 停用时把改动传完
    assert s3.contents() == ["看图"] and data_files(plugin) == []
    plugin = make(bucket=s3.config)
    assert "还在准备" in await wait_less(plugin, plugin.remaining_bottles, Event(user="2"))
    await plugin.vault.sync()
    assert "还漂着 1 个" in await run(plugin.remaining_bottles, Event(user="2"))
    await plugin.vault.sync()
    await plugin.terminate()
    (tmp_path / "buckets.json").unlink()  # 换了服务器或重装，只剩配置
    plugin = make(bucket=s3.config)
    await plugin.vault.sync()
    event, _ = await pick(plugin)
    assert "看图" in event.sent[0][0].text and isinstance(event.sent[1][0], Comp.Image)


async def wait_less(plugin, handler, *args):
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(vault_module, "WAIT_SECONDS", 0.01)
        return await run(handler, *args)


async def test_bucket_crash_keeps_unsent_changes(make, s3):
    """改动还没上传就断电了，下次启动接着传。"""
    plugin = make(bucket=s3.config)
    await plugin.vault.sync()
    await throw(plugin, "断电前")
    assert s3.contents() == []
    plugin.store.close()
    plugin = make(bucket=s3.config)
    await plugin.vault.sync()
    assert plugin.store.get(1).content == "断电前" and s3.contents() == ["断电前"] and not unsaved(plugin)


async def test_bucket_outage(make, picture, s3):
    plugin = make(bucket=s3.config)
    await plugin.vault.sync()
    s3.down = {"box"}
    assert "编号是 1" in await throw_picture(plugin, picture)  # 桶坏了照样能扔
    await plugin.vault.sync()
    assert "没有权限" in (await storage(plugin))["error"] and len(files(plugin)) == 1 and unsaved(plugin)
    s3.down = set()
    requests = len(s3.requests)
    await plugin.vault.sync()  # 还没到重试时间，原因继续显示
    assert len(s3.requests) == requests and "没有权限" in plugin.vault.error
    await retry(plugin)
    assert plugin.vault.error == "" and len(s3.attachments()) == 1 and files(plugin) == [] and not unsaved(plugin)
    # 桶里取不出来时文字照发，提示可以重新取；真的丢了才说丢失
    s3.down = {"box"}
    event, _ = await pick(plugin)
    assert "丢失" not in event.sent[0][0].text and "图片 没发出来" in event.sent[1][0].text
    await refused(plugin.web.preview({"id": 1}), "存储桶出错")
    s3.down = set()
    for name in s3.attachments():
        del s3.files[name]
    event = Event(user="2")
    await run(plugin.my_bottles, event, "1")
    assert "图片 已经丢失" in event.sent[1][0].text and files(plugin) == []


async def test_bucket_unreachable_at_start(make, s3):
    plugin = make(bucket=s3.config)
    await plugin.vault.sync()
    await throw(plugin, "你好")
    await plugin.vault.sync()
    await plugin.terminate()
    s3.down = {"box"}
    plugin = make(bucket=s3.config)
    await plugin.vault.sync()
    assert "读不出存在 box（127.0.0.1） 里的漂流瓶数据：没有权限" in plugin.vault.error
    for handler in (plugin.throw_bottle, plugin.pick_bottle, plugin.bottle_ranking):
        assert "请联系管理员" in await run(handler, Event("/扔漂流瓶 你好"))
    assert "请联系管理员" in await run(plugin.my_bottles, Event(), "")
    await plugin.terminate()  # 没读出来过，停用时不能用空的盖掉
    s3.down = set()
    assert s3.contents() == ["你好"]
    plugin = make(bucket=s3.config)
    await plugin.vault.sync()
    assert plugin.store.get(1).content == "你好" and plugin.vault.error == ""


async def test_bucket_switched_on_later_and_off(make, picture, s3):
    plugin = make()
    await throw_picture(plugin, picture)
    await plugin.vault.sync()
    assert s3.requests == [] and data_files(plugin)[0] == "bottles.db" and len(files(plugin)) == 1
    await plugin.terminate()
    plugin = make(bucket=s3.config)
    await throw(plugin, "移动之前")  # 本地有数据时不用等
    await plugin.vault.sync()
    assert len(s3.attachments()) == 1 and s3.contents() == ["看图", "移动之前"]
    assert files(plugin) == [] and data_files(plugin) == []
    await plugin.terminate()
    plugin = make(bucket={**s3.config, "enabled": False})  # 关掉开关，全部移回本地
    await plugin.vault.sync()
    assert len(files(plugin)) == 1 and "bottles.db" in data_files(plugin) and plugin.store.local
    status = await storage(plugin)
    assert status["home"] == "" and [(old["name"], old["left"]) for old in status["old"]] == [("box（127.0.0.1）", 0)]
    s3.down = {"box"}
    event, _ = await pick(plugin)
    assert "看图" in event.sent[0][0].text or "移动之前" in event.sent[0][0].text
    s3.down = set()
    assert len(s3.attachments()) == 1  # 桶里的由管理员决定删不删
    await plugin.web.leave({"key": status["old"][0]["key"], "delete": True})
    await plugin.vault.sync()
    assert s3.files == {} and (await storage(plugin))["old"] == [] and len(files(plugin)) == 1


async def test_change_bucket_directly(make, picture, s3):
    """直接改配置：旧桶里的自动移到新桶，移完由管理员删旧桶的文件。"""
    plugin = make(bucket=s3.config)
    await plugin.vault.sync()
    for text in ("一", "二", "三"):
        await throw_picture(plugin, picture, text)
    await plugin.vault.sync()
    s3.files["box/目录/别人的文件.txt"] = b"x"
    await plugin.terminate()
    other = {**s3.config, "bucket": "new"}
    plugin = make(bucket=other)
    old = plugin.vault.home
    await plugin.vault.sync()
    assert len(s3.attachments("new")) == 3 and s3.contents("new") == ["一", "二", "三"] and files(plugin) == []
    assert [(x["key"], x["left"]) for x in (await storage(plugin))["old"]] == [(old, 0)]
    await plugin.web.delete({"ids": [1]})
    await plugin.vault.sync()
    assert len(s3.attachments("new")) == 2 and len(s3.attachments("box")) == 4
    await refused(plugin.web.leave({"key": plugin.vault.home, "delete": True}), "找不到这个旧存储桶")
    await plugin.web.leave({"key": old, "delete": True})
    await plugin.vault.sync()
    assert s3.names("box") == ["box/目录/别人的文件.txt"] and len(s3.attachments("new")) == 2
    assert "key" not in str((await storage(plugin))["old"]) and old not in plugin.vault._places.buckets
    event, _ = await pick(plugin)
    assert isinstance(event.sent[1][0], Comp.Image)


async def test_change_bucket_is_resumable(make, picture, s3, monkeypatch):
    """移到一半旧桶断了：已经移动的能用，没移动的留着，旧桶不能删，重启后接着移。"""
    plugin = make(bucket=s3.config)
    await plugin.vault.sync()
    for text in ("一", "二", "三"):
        await throw_picture(plugin, picture, text)
    await plugin.vault.sync()
    await plugin.terminate()
    other = {**s3.config, "bucket": "new"}
    plugin = make(bucket=other)
    old, moved, download = plugin.vault.home, 0, plugin.vault._download

    async def breaking(item, home):
        nonlocal moved
        if moved:
            s3.down = {"box"}
        moved += 1
        return await download(item, home)

    monkeypatch.setattr(plugin.vault, "_download", breaking)
    await plugin.vault.sync()
    assert len(s3.attachments("new")) == 1 and "没有权限" in plugin.vault.error
    assert (await storage(plugin))["old"][0]["left"] == 2
    await refused(plugin.web.leave({"key": old, "delete": True}), "还没移完")
    await plugin.terminate()
    s3.down = set()
    plugin = make(bucket=other)
    await plugin.vault.sync()
    assert len(s3.attachments("new")) == 3 and (await storage(plugin))["old"][0]["left"] == 0


async def test_bring_home_then_change_bucket(make, picture, s3):
    plugin = make(bucket=dict(s3.config))
    await plugin.vault.sync()
    await throw_picture(plugin, picture)
    await plugin.vault.sync()
    assert plugin._relocate(remote=False) == {} and plugin.config["bucket"]["enabled"] is False and plugin.config.saved
    assert (await storage(plugin))["switching"]
    await plugin.vault.sync()
    [local] = files(plugin)
    assert "bottles.db" in data_files(plugin) and not unsaved(plugin)
    await plugin.terminate()
    s3.down = {"box"}  # 旧桶已经停用，本地有的就从本地移动
    plugin = make(bucket={**s3.config, "bucket": "new"})
    await plugin.vault.sync()
    assert s3.attachments("new") == [f"new/目录/{local}"] and files(plugin) == [] and plugin.vault.error == ""
    [old] = (await storage(plugin))["old"]
    await plugin.web.leave({"key": old["key"], "delete": False})  # 留着文件，只忘掉连接信息
    assert (await storage(plugin))["old"] == [] and len(s3.attachments("box")) == 1


async def test_local_copy_is_used_before_old_bucket(make, picture, s3):
    """本地和旧桶都有时用本地的，不从旧桶下载。"""
    plugin = make(bucket=s3.config)
    await plugin.vault.sync()
    await throw_picture(plugin, picture)
    await plugin.vault.sync()
    await plugin.vault.fetch(plugin.store.get(1).attachments[0])
    await plugin.terminate()
    plugin = make(bucket={**s3.config, "bucket": "new"})
    s3.requests.clear()
    await plugin.vault.sync()
    assert len(s3.attachments("new")) == 1
    read = [name for method, name in s3.requests if method == "GET" and name.startswith("box/")]
    assert [name for name in read if "probe-" not in name] == ["box/目录/bottles.db"]


async def test_same_bucket_written_differently(make, picture, s3):
    """同一个桶的地址换了写法，不能当成旧桶把正在用的文件删掉。"""
    plugin = make(bucket=s3.config)
    await plugin.vault.sync()
    await throw_picture(plugin, picture)
    await plugin.vault.sync()
    before = s3.names()
    await plugin.terminate()
    plugin = make(bucket={**s3.config, "endpoint": s3.config["endpoint"].replace("127.0.0.1", "localhost")})
    await plugin.vault.sync()
    status = await storage(plugin)
    assert status["home"] == "box（localhost）" and status["old"] == [] and not status["switching"]
    assert s3.names() == before and await plugin.vault.fetch(plugin.store.get(1).attachments[0])


async def test_bucket_in_use_again_is_not_purged(make, s3):
    """等着删的旧桶，和现在用的其实是同一个；配置改回它的写法后，不能再删。"""
    plugin = make(bucket=s3.config)
    await plugin.vault.sync()
    await throw(plugin, "文字")
    await plugin.vault.sync()
    [first] = plugin.vault._places.buckets
    await plugin.terminate()
    other = {**s3.config, "endpoint": s3.config["endpoint"].replace("127.0.0.1", "localhost")}
    plugin = make(bucket=other)
    unreachable(plugin.vault._bucket(first))
    await plugin.vault.sync()
    await plugin.web.leave({"key": first, "delete": True})
    await plugin.vault.sync()
    assert plugin.vault._places.purging == {first} and plugin.vault.home != first
    await plugin.terminate()
    plugin = make(bucket=s3.config)
    await plugin.vault.sync()
    assert plugin.vault.home == first and not plugin.vault._places.purging
    await plugin.terminate()
    s3.down.add("other")
    plugin = make(bucket={**s3.config, "bucket": "other"})
    await plugin.vault.sync()
    assert plugin.vault.error and s3.contents() == ["文字"]


async def test_leave_needs_a_bucket(make, picture, s3):
    """没说是哪个旧桶时不能动还没上传的附件。"""
    plugin = make(bucket=s3.config)
    await plugin.vault.sync()
    await throw_picture(plugin, picture)
    with pytest.raises(main.WebError, match="找不到"):
        await plugin.web.leave({"abandon": True})
    assert plugin.store.get(1).attachments


async def test_purge_never_touches_the_bucket_in_use(make, picture, s3):
    """换桶时旧地址刚好连不上，没认出是同一个桶；删旧桶之前要再认一次。"""
    plugin = make(bucket=s3.config)
    await plugin.vault.sync()
    await throw_picture(plugin, picture)
    await plugin.vault.sync()
    plugin.vault.bring_home()
    await plugin.vault.sync()
    await plugin.terminate()
    plugin = make(bucket={**s3.config, "endpoint": s3.config["endpoint"].replace("127.0.0.1", "localhost")})
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(plugin.vault, "_twin", lambda *args: asyncio.sleep(0, (None, set())))
        await plugin.vault.sync()
    before = s3.names()
    [old] = (await storage(plugin))["old"]
    await plugin.web.leave({"key": old["key"], "delete": True})

    async def broken(*args, **kwargs):
        raise sys.modules[main.Vault.__module__].BucketError("连接超时")

    with pytest.MonkeyPatch.context() as patch:  # 看不了现在用的桶，分不清是不是同一个，不能删
        patch.setattr(plugin.vault._bucket(plugin.vault.home), "get", broken)
        await plugin.vault.sync()
    assert s3.names() == before and "确认不了和旧桶是不是同一个" in plugin.vault.error
    await retry(plugin)
    assert s3.names() == before and (await storage(plugin))["old"] == [] and plugin.vault.error == ""


async def test_bucket_with_other_data_is_not_overwritten(make, s3):
    db = sqlite3.connect(":memory:")
    db.executescript("".join(sys.modules[main.BottleStore.__module__].MIGRATIONS))
    count = len(sys.modules[main.BottleStore.__module__].MIGRATIONS)
    db.executescript(
        "INSERT INTO bottles (content, sender_platform, sender_id, sender_name, scope, scope_name, thrown_at)"
        f" VALUES ('别人的', 'aiocqhttp', '1', '小明', 'aiocqhttp:100', '群', 1); PRAGMA user_version = {count};"
    )
    theirs = s3.files["box/目录/bottles.db"] = db.serialize()
    db.close()
    plugin = make()
    await throw(plugin, "我的")
    await plugin.terminate()
    plugin = make(bucket=s3.config)
    await plugin.vault.sync()
    status = await storage(plugin)
    assert "已经有另一份漂流瓶数据" in status["error"] and status["home"] == "" and status["switching"]
    assert s3.files["box/目录/bottles.db"] == theirs and plugin.store.get(1).content == "我的"
    assert "点「删除本地数据」" in status["error"]
    assert await plugin.web.clear_local({"everything": True}) == {"count": 1}
    await plugin.vault.sync()
    assert plugin.store.get(1).content == "别人的" and plugin.vault.error == "" and data_files(plugin) == []


async def test_send_out_from_the_page(make, picture, s3, monkeypatch):
    """页面上点「移到存储桶」：打开开关开始移动；已经在桶里时马上同步，不等重试时间。"""
    monkeypatch.setattr(main, "GATHER_SECONDS", 60)
    plugin = make(bucket={**s3.config, "enabled": False})
    await plugin.initialize()
    await throw_picture(plugin, picture)

    async def until(check):
        async with asyncio.timeout(5):
            while not check(await storage(plugin)):
                await asyncio.sleep(0.02)

    plugin._relocate(remote=True)
    assert plugin.config["bucket"]["enabled"] is True and plugin.config.saved == 1
    await until(lambda status: status["home"] and status["synced"] and not status["syncing"])
    assert s3.contents() == ["看图"] and files(plugin) == []
    await throw(plugin, "第二个")
    assert not (await storage(plugin))["synced"] and s3.contents() == ["看图"]
    s3.down = {"box"}
    plugin._relocate(remote=True)
    await until(lambda status: "没有权限" in status["error"] and not status["syncing"])
    s3.down = set()
    plugin._relocate(remote=True)
    await until(lambda status: status["synced"] and not status["syncing"])
    assert s3.contents() == ["看图", "第二个"] and plugin.vault.error == "" and plugin.config.saved == 1


async def test_clear_local_when_everything_is_local(plugin, picture):
    await throw_picture(plugin, picture)
    await pick(plugin)
    await run(plugin.reply_bottle, Event("/回漂流瓶 你好", user="2"))
    await plugin.web.ban({"platform": "aiocqhttp", "user_id": "9", "banned": True})
    await refused(plugin.web.clear_local({}), "位置刚刚变了")  # 页面以为数据在桶里，不能清空
    assert plugin.store.get(1) and len(files(plugin)) == 1
    assert await plugin.web.clear_local({"everything": True}) == {"count": 1}
    assert plugin.store.empty() and files(plugin) == [] and (await plugin.web.bans({}))["items"] == []
    assert "编号是" in await throw(plugin, "还能接着扔")


async def test_clear_local_when_in_bucket(make, picture, s3):
    plugin = make(bucket=dict(s3.config))
    await plugin.vault.sync()
    await throw_picture(plugin, picture)
    await refused(plugin.web.clear_local({"everything": False}), "没同步")
    await plugin.vault.sync()
    await pick(plugin)
    await plugin.vault.sync()
    assert len(files(plugin)) == 1  # 刚发出去的临时附件
    await refused(plugin.web.clear_local({"everything": True}), "位置刚刚变了")
    assert await plugin.web.clear_local({"everything": False}) == {"count": 0}
    assert files(plugin) == [] and s3.contents() == ["看图"] and len(s3.attachments()) == 1
    plugin.vault.bring_home()
    await refused(plugin.web.clear_local({"everything": False}), "正在移回本地")


async def test_wiped_data_does_not_come_back(make, picture, s3):
    """移回本地后清空，再打开存储桶时，桶里没删的旧数据不能又冒出来。"""
    plugin = make(bucket=dict(s3.config))
    await plugin.vault.sync()
    await throw_picture(plugin, picture)
    await plugin.vault.sync()
    plugin.vault.bring_home()
    await plugin.vault.sync()
    await plugin.web.clear_local({"everything": True})
    plugin.vault.send_out()
    await plugin.vault.sync()
    assert plugin.store.empty() and s3.contents() == [] and s3.attachments() == [] and plugin.vault.error == ""


async def test_proxy_404_does_not_lose_files(make, picture, s3):
    """桶前面的反向代理临时返回 404，不能当成附件已经没了。"""
    plugin = make(bucket=dict(s3.config))
    await plugin.vault.sync()
    await throw_picture(plugin, picture)
    await plugin.vault.sync()
    plugin.vault.bring_home()
    s3.gone = True
    await plugin.vault.sync()
    [old] = (await storage(plugin))["old"]
    assert old["left"] == 1 and "404" in plugin.vault.error
    s3.gone = False
    plugin._relocate(remote=False)  # 页面上再点一次「移回本地」就马上重试
    await plugin.vault.sync()
    assert len(files(plugin)) == 1 and (await storage(plugin))["old"][0]["left"] == 0 and plugin.vault.error == ""
    await plugin.web.leave({"key": old["key"], "delete": True})
    s3.gone = True
    await plugin.vault.sync()
    assert s3.names() and (await storage(plugin))["old"][0]["purging"]  # 没真的删掉，不能说删好了
    s3.gone = False
    await retry(plugin)
    assert s3.names() == [] and (await storage(plugin))["old"] == []


async def test_place_not_saved_is_retried(make, s3, monkeypatch):
    """记录存储位置的文件写不进去时，和没移动一样，下次重试。"""
    plugin = make(bucket={**s3.config, "enabled": False})
    await throw(plugin, "一")
    plugin.vault.send_out()
    places, write = plugin.vault._places, plugin.vault._places._write

    def full(new):
        if new.home:
            raise OSError("磁盘满了")
        write(new)

    monkeypatch.setattr(places, "_write", full)
    await plugin.vault.sync()
    assert places.home == "" and plugin.store.local and "磁盘满了" in plugin.vault.error
    await throw(plugin, "二")
    monkeypatch.setattr(places, "_write", write)
    await retry(plugin)
    assert places.home and s3.contents() == ["一", "二"] and data_files(plugin) == [] and plugin.vault.error == ""


async def test_keep_old_bucket_that_cannot_be_purged(make, picture, s3):
    """旧桶已经删不动了，可以改成保留。"""
    plugin = make(bucket=dict(s3.config))
    await plugin.vault.sync()
    plugin.vault.bring_home()
    await plugin.vault.sync()
    [old] = (await storage(plugin))["old"]
    await plugin.web.leave({"key": old["key"], "delete": True})
    s3.down = {"box"}
    await plugin.vault.sync()
    assert "没有权限" in plugin.vault.error
    await plugin.web.leave({"key": old["key"], "delete": False})
    await plugin.vault.sync()
    assert (await storage(plugin))["old"] == [] and plugin.vault.error == ""


async def test_adopting_does_not_forget_old_bucket_files(make, picture, s3, tmp_path):
    """改用另一个桶里已有的数据以后，更早的桶里的文件还能删干净。"""
    other = {**s3.config, "bucket": "new"}
    plugin = make(bucket=other)
    await plugin.vault.sync()
    await throw(plugin, "另一份")
    await plugin.terminate()
    (tmp_path / "buckets.json").unlink()
    plugin = make(bucket=s3.config)
    await plugin.vault.sync()
    await throw_picture(plugin, picture)
    await plugin.vault.sync()
    plugin.vault.bring_home()
    await plugin.vault.sync()
    await plugin.terminate()
    plugin = make(bucket=other)
    await plugin.vault.sync()
    await plugin.web.clear_local({"everything": True})
    await plugin.vault.sync()
    assert plugin.store.get(1).content == "另一份" and len(s3.attachments("box")) == 1
    [old] = (await storage(plugin))["old"]
    await plugin.web.leave({"key": old["key"], "delete": True})
    await plugin.vault.sync()
    assert s3.names("box") == [] and s3.contents("new") == ["另一份"]


async def test_change_of_mind_stops_uploading(make, picture, s3, monkeypatch):
    plugin = make(bucket={**s3.config, "enabled": False})
    for text in ("一", "二", "三", "四"):
        await throw_picture(plugin, picture, text)
    plugin.vault.send_out()
    put = plugin.vault._put

    async def first(bucket, name, *args):
        await put(bucket, name, *args)
        if name != "bottles.db":
            plugin.vault.bring_home()

    monkeypatch.setattr(plugin.vault, "_put", first)
    await plugin.vault.sync()
    assert len(s3.attachments()) == 1
    await plugin.vault.sync()
    assert plugin.vault.home == "" and len(files(plugin)) == 4 and plugin.vault.error == ""


async def test_moving_many_files_writes_little(make, picture, s3, monkeypatch):
    """移动大量附件时不能每移动一个就把整个数据库写一遍；断电时没暂存的进度可以重来。"""
    plugin = make(bucket={**s3.config, "enabled": False})
    for number in range(9):
        await throw_picture(plugin, picture, str(number))
    plugin.vault.send_out()
    count, keep = 0, plugin.store._keep

    def counted():
        nonlocal count
        count += 1
        keep()

    monkeypatch.setattr(plugin.store, "_keep", counted)
    await plugin.vault.sync()
    assert len(s3.attachments()) == 9 and files(plugin) == [] and count <= 4 and not unsaved(plugin)


async def test_bucket_without_sizes(make, picture, s3):
    """HEAD 不给文件大小的服务也能核对。"""
    s3.sized = s3.etag = False
    plugin = make(bucket=s3.config)
    await plugin.vault.sync()
    await throw_picture(plugin, picture)
    await plugin.vault.sync()
    assert plugin.vault.error == "" and len(s3.attachments()) == 1 and s3.contents() == ["看图"]


async def test_stop_gives_up_in_time(make, s3, monkeypatch):
    """停用时传不完就放弃，照样要关好数据库；从外面取消时不能当成超时。"""
    plugin = make(bucket=s3.config)
    await plugin.vault.sync()
    await throw(plugin, "一")
    monkeypatch.setattr(sys.modules[main.Vault.__module__], "CLOSE_SECONDS", 0.05)
    snapshot = plugin.store.snapshot
    monkeypatch.setattr(plugin.store, "snapshot", lambda *args: (time.sleep(0.3), snapshot(*args))[1])
    await plugin.terminate()
    with pytest.raises(sqlite3.ProgrammingError):
        plugin.store.get(1)
    assert unsaved(plugin)

    async def both():
        async with asyncio.timeout(0.05):
            await main.settle(time.sleep, 0.2)

    task = asyncio.create_task(both())
    await asyncio.sleep(0.1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


def unreachable(bucket):
    async def broken(*args, **kwargs):
        raise sys.modules[main.Vault.__module__].BucketError("连接超时")

    for name in ("get", "put", "matches", "has", "delete"):
        setattr(bucket, name, broken)


async def test_key_that_cannot_list(make, s3):
    """AWS 的密钥没有列出文件的权限时，分不清是没有这个文件还是读不了，不能猜，要说清楚缺什么权限。"""
    s3.vague = True
    plugin = make(bucket={**s3.config, "enabled": False})
    await throw(plugin, "一")
    plugin.vault.send_out()
    await plugin.vault.sync()
    assert "列出桶里的文件" in plugin.vault.error and s3.files == {} and plugin.store.get(1)


async def test_local_file_is_kept_until_it_is_really_in_the_bucket(make, picture, s3, monkeypatch):
    """记录说已经在桶里、其实没有时，用本地的补上，不能把唯一的一份删了。"""
    plugin = make(bucket=s3.config)
    await plugin.vault.sync()
    await throw_picture(plugin, picture)
    await plugin.vault.sync()
    [name] = s3.attachments()
    await plugin.vault.fetch(plugin.store.get(1).attachments[0])
    content = s3.files.pop(name)
    plugin.vault._used.clear()
    await plugin.vault.sync()
    assert s3.files[name] == content and files(plugin) == [] and plugin.vault.error == ""


async def test_short_outage_while_adopting(make, s3, tmp_path, monkeypatch):
    """重装后第一次连接失败，多试几次，不能让人在空的海里扔新瓶子。"""
    plugin = make(bucket=dict(s3.config))
    await plugin.vault.sync()
    await throw(plugin, "以前的")
    await plugin.terminate()
    (tmp_path / "buckets.json").unlink()
    monkeypatch.setattr(sys.modules[main.Vault.__module__], "FIRST_PAUSES", (0.01, 0.01))
    plugin = make(bucket=dict(s3.config))
    switch, tries = plugin.vault._switch, 0

    async def flaky(name):
        nonlocal tries
        tries += 1
        assert not plugin.vault._ready.is_set()
        if tries < 3:
            raise OSError("网络断了")
        await switch(name)

    monkeypatch.setattr(plugin.vault, "_switch", flaky)
    await plugin.vault.sync()
    assert plugin.store.get(1).content == "以前的" and plugin.vault.error == ""


async def test_usable_while_changing_bucket(make, s3, monkeypatch):
    """换桶时，新桶很慢也不影响扔和捡。"""
    plugin = make(bucket=s3.config)
    await plugin.vault.sync()
    await throw(plugin, "一")
    await plugin.terminate()
    plugin = make(bucket={**s3.config, "bucket": "new"})
    switch = plugin.vault._switch

    async def slow(name):
        assert "编号是" in await throw(plugin, "二")
        await switch(name)

    monkeypatch.setattr(plugin.vault, "_switch", slow)
    await plugin.vault.sync()
    assert plugin.vault.error == "" and s3.contents("new") == ["一", "二"]


@pytest.mark.parametrize("sent", [True, False], ids=["已上传", "没传完"])
async def test_new_address_after_old_one_died(make, picture, s3, sent):
    """同一个桶从内网地址改成外网地址，旧地址已经连不上，照样能接着用。"""
    plugin = make(bucket=s3.config)
    await plugin.vault.sync()
    await throw_picture(plugin, picture)
    await plugin.vault.sync()
    if not sent:
        plugin.store.ban(main.User("q", "1", "a"))
        plugin.vault._push = lambda *args: asyncio.sleep(0)
    await plugin.terminate()
    plugin = make(bucket={**s3.config, "endpoint": s3.config["endpoint"].replace("127.0.0.1", "localhost")})
    unreachable(plugin.vault._bucket(plugin.vault.home))
    await plugin.vault.sync()
    status = await storage(plugin)
    assert status["error"] == "" and status["home"] == "box（localhost）" and status["synced"]
    assert [item["left"] for item in status["old"]] == [0]  # 连不上旧地址，由管理员决定要不要忘掉
    assert len(plugin.store.bans()) == (0 if sent else 1)
    assert await plugin.vault.fetch(plugin.store.get(1).attachments[0]) and len(s3.attachments()) == 1


@pytest.mark.parametrize("forgotten", [False, True], ids=["连不上", "连接信息丢了"])
async def test_give_up_files_in_a_dead_bucket(make, picture, s3, forgotten, tmp_path):
    plugin = make(bucket=s3.config)
    await plugin.vault.sync()
    for text in ("一", "二", "三"):
        await throw_picture(plugin, picture, text)
    await plugin.vault.sync()
    await plugin.terminate()
    plugin = make(bucket={**s3.config, "bucket": "new"})
    unreachable_get = plugin.vault._bucket(plugin.vault.home)
    get = unreachable_get.get

    async def only_database(name, *args, **kwargs):
        if name.endswith(".png"):
            raise sys.modules[main.Vault.__module__].BucketError("连接超时")
        return await get(name, *args, **kwargs)

    unreachable_get.get = only_database
    await plugin.vault.sync()
    old = (await storage(plugin))["old"][0]
    unreachable(unreachable_get)
    await throw_picture(plugin, picture, "四")  # 旧桶坏了不耽误上传新的
    await plugin.vault.sync()
    assert len(s3.attachments("new")) == 1 and plugin.vault.error == "连接超时"
    if forgotten:
        plugin.vault._places.forget(old["key"])
        del plugin.vault._buckets[old["key"]]
    [old] = (await storage(plugin))["old"]
    assert old["left"] == 3 and ("已丢失" in old["name"]) == forgotten
    await refused(plugin.web.leave({"key": old["key"], "delete": False}), "还没移完")
    await refused(plugin.web.leave({"key": old["key"], "delete": True, "abandon": True}), "还没移完")
    s3.down = {"new"}
    await refused(plugin.web.leave({"key": old["key"], "delete": False, "abandon": True}), "确认不了")
    s3.down = set()
    await plugin.web.leave({"key": old["key"], "delete": False, "abandon": True})
    await plugin.vault.sync()
    status = await storage(plugin)
    assert status["old"] == [] and status["error"] == "" and status["synced"]
    assert [plugin.store.get(n).cleaned for n in (1, 2, 3, 4)] == [1, 1, 1, 0]


async def test_archived_data_is_not_overwritten(make, s3, tmp_path):
    """桶里的数据还在，只是归档了读不了，不能当成没有。"""
    plugin = make(bucket=dict(s3.config))
    await plugin.vault.sync()
    await throw(plugin, "以前的")
    await plugin.terminate()
    (tmp_path / "buckets.json").unlink()
    s3.frozen, before = True, dict(s3.files)
    plugin = make(bucket=dict(s3.config))
    await plugin.vault.sync()
    assert "InvalidObjectState" in plugin.vault.error and s3.files == before


@pytest.mark.parametrize("sent", [True, False], ids=["已上传", "没传完"])
async def test_stale_copy_is_not_mistaken_for_the_bucket(make, s3, sent):
    """先复制了一份桶再改配置，刚好连不上旧桶时，不能把复制的那份旧数据当成现在的。"""
    plugin = make(bucket=s3.config)
    await plugin.vault.sync()
    await throw(plugin, "一")
    await plugin.vault.sync()
    s3.files["copy/目录/bottles.db"] = s3.files["box/目录/bottles.db"]
    await throw(plugin, "二")
    await plugin.vault.sync()
    if not sent:
        await throw(plugin, "三")
        plugin.vault._push = lambda *args: asyncio.sleep(0)
    await plugin.terminate()
    plugin = make(bucket={**s3.config, "bucket": "copy"})
    old = plugin.vault.home
    bucket = plugin.vault._bucket(old)
    unreachable(bucket)
    await plugin.vault.sync()
    assert old in plugin.vault._places.buckets
    for name in ("get", "put", "matches", "has", "delete"):
        delattr(bucket, name)
    await retry(plugin)
    assert plugin.vault.error == "" and s3.contents("copy") == (["一", "二"] if sent else ["一", "二", "三"])


async def test_partial_copy_of_the_bucket(make, picture, s3):
    """用别的工具把桶复制了一半就换过去：复制过的不用再移动，没复制的等旧桶恢复后接着移，不会误删。"""
    plugin = make(bucket=s3.config)
    await plugin.vault.sync()
    for text in ("一", "二"):
        await throw_picture(plugin, picture, text)
    await plugin.vault.sync()
    await plugin.terminate()
    names = s3.attachments()
    s3.files["copy/目录/bottles.db"] = s3.files["box/目录/bottles.db"]
    copied = names[0].replace("box/", "copy/")
    s3.files[copied] = s3.files[names[0]]
    plugin = make(bucket={**s3.config, "bucket": "copy"})
    old = plugin.vault.home
    bucket = plugin.vault._bucket(old)
    unreachable(bucket)
    await refused(plugin.web.leave({"key": old, "delete": False}), "找不到这个旧存储桶")
    await plugin.vault.sync()
    [item] = (await storage(plugin))["old"]
    assert item["key"] == old and item["left"] == 1 and s3.attachments("copy") == [copied]
    for name in ("get", "put", "matches", "has", "delete"):
        delattr(bucket, name)
    await retry(plugin)
    assert plugin.vault.error == "" and len(s3.attachments("copy")) == 2
    assert (await storage(plugin))["old"][0]["left"] == 0


async def test_failed_uploads_do_not_hide_the_new_address(make, s3):
    """旧地址断线、改动传了几次都失败，之后改成新地址，仍然认得出是同一个桶。"""
    plugin = make(bucket=s3.config)
    await plugin.vault.sync()
    await throw(plugin, "一")
    await plugin.vault.sync()
    plugin.store.forget("没有这个桶")  # 只是清理记录，没有暂存
    s3.down = {"box"}
    for _ in range(3):
        await retry(plugin)
    assert plugin.vault.error and not unsaved(plugin)
    await plugin.terminate()
    s3.down = set()
    plugin = make(bucket={**s3.config, "endpoint": s3.config["endpoint"].replace("127.0.0.1", "localhost")})
    unreachable(plugin.vault._bucket(plugin.vault.home))
    await plugin.vault.sync()
    assert plugin.store.get(1).content == "一" and plugin.vault.error == ""


async def test_proxy_404_while_recognizing(make, picture, s3):
    """确认新地址里有没有附件时碰上反向代理的 404，不能当成没有，否则放弃旧桶时会误删。"""
    plugin = make(bucket=s3.config)
    await plugin.vault.sync()
    await throw_picture(plugin, picture)
    await plugin.vault.sync()
    bucket, [name] = plugin.vault._bucket(plugin.vault.home), s3.attachments()
    assert await bucket.has(name.rpartition("/")[2], len(s3.files[name])) is True
    assert await bucket.has("没有", 1) is False
    s3.gone = True
    with pytest.raises(sys.modules[main.Vault.__module__].BucketError):
        await bucket.has("没有", 1)
    s3.gone = s3.sized = False
    assert await bucket.has(name.rpartition("/")[2], len(s3.files[name])) is None


async def test_reinstalled_with_another_address(make, picture, s3, tmp_path):
    """重装后换了地址写法：以前没删完的文件接着删，附件照样能用。"""
    plugin = make(bucket=s3.config)
    await plugin.vault.sync()
    await throw_picture(plugin, picture, "一")
    await throw_picture(plugin, picture, "二")
    await plugin.vault.sync()
    await plugin.web.delete({"ids": [1]})
    plugin.vault._delete = lambda name: asyncio.sleep(0)
    await plugin.vault.sync()
    await plugin.terminate()
    assert len(s3.attachments()) == 2
    (tmp_path / "buckets.json").unlink()
    plugin = make(bucket={**s3.config, "endpoint": s3.config["endpoint"].replace("127.0.0.1", "localhost")})
    await plugin.vault.sync()
    assert plugin.vault.error == "" and len(s3.attachments()) == 1 and (await storage(plugin))["old"] == []
    assert await plugin.vault.fetch(plugin.store.get(2).attachments[0])
    assert plugin.store._all("SELECT * FROM trash") == []


async def test_unreadable_file_does_not_block_others(make, picture, s3, monkeypatch):
    plugin = make(bucket={**s3.config, "enabled": False})
    for text in ("一", "二"):
        await throw_picture(plugin, picture, text)
    bad, stat = plugin.folder.path(plugin.store.get(1).attachments[0]), Path.stat

    def denied(self, **kwargs):
        if self == bad:
            raise PermissionError("没有权限读取")
        return stat(self, **kwargs)

    monkeypatch.setattr(Path, "stat", denied)
    plugin.vault.send_out()
    await plugin.vault.sync()
    assert "没有权限读取" in plugin.vault.error and len(s3.attachments()) == 1


async def test_files_restored_before_giving_up(make, picture, s3):
    """放弃之前再找一遍：后来自己传进新桶的、移回本地后别的桶里还有的，都不能删。"""
    plugin = make(bucket=s3.config)
    await plugin.vault.sync()
    for text in ("一", "二"):
        await throw_picture(plugin, picture, text)
    await plugin.vault.sync()
    await plugin.terminate()
    plugin = make(bucket={**s3.config, "bucket": "new"})
    old, get = plugin.vault.home, plugin.vault._bucket(plugin.vault.home).get
    unreachable(plugin.vault._bucket(old))

    async def only_database(name, part):
        if name == "bottles.db":
            return await get(name, part)
        raise sys.modules[main.Vault.__module__].BucketError("连接超时")

    plugin.vault._bucket(old).get = only_database

    async def dead(item, home, download=plugin.vault._download):
        if home == old:
            raise sys.modules[main.Vault.__module__].BucketError("连接超时")
        return await download(item, home)

    plugin.vault._download = dead
    await plugin.vault.sync()
    assert (await storage(plugin))["old"][0]["left"] == 2
    names = s3.attachments("box")
    s3.files[names[0].replace("box/", "new/")] = s3.files[names[0]]
    s3.sized = False  # 光看 HEAD 看不出来的也要认得
    plugin.vault.bring_home()
    plugin.vault._move = lambda item: asyncio.sleep(0)
    await plugin.vault.sync()
    del plugin.vault._move
    await plugin.web.leave({"key": old, "delete": False, "abandon": True})
    await plugin.vault.sync()
    assert plugin.vault.error == "" and plugin.vault.home == "" and len(files(plugin)) == 1
    assert sorted(plugin.store.get(n).cleaned for n in (1, 2)) == [0, 1]


async def test_broken_copy_in_the_new_bucket_is_replaced(make, picture, s3):
    """新桶里有复制到一半的同名附件，HEAD 又不给大小：用旧桶里好的盖掉，不能一直卡着。"""
    s3.sized = False
    plugin = make(bucket=s3.config)
    await plugin.vault.sync()
    await throw_picture(plugin, picture)
    await plugin.vault.sync()
    s3.requests.clear()
    await plugin.vault.fetch(plugin.store.get(1).attachments[0])
    plugin.vault._used.clear()
    await plugin.vault.sync()
    assert files(plugin) == [] and not [name for method, name in s3.requests if method == "PUT"]  # 不用再传一遍
    await plugin.terminate()
    [name] = s3.attachments()
    s3.files[name.replace("box/", "new/")] = b"x"
    plugin = make(bucket={**s3.config, "bucket": "new"})
    await plugin.vault.sync()
    assert plugin.vault.error == "" and s3.files[name.replace("box/", "new/")] == s3.files[name]


async def test_giving_up_checks_other_buckets(make, s3):
    """放弃之前要确认别的桶里没有：不用的坏桶先处理掉；也有附件没移完的坏桶不互相等；查到一半出错就全部不动。"""
    plugin = make(bucket=s3.config)
    await plugin.vault.sync()
    item, places = main.Attachment("image", "a.png", "a.png", "image/png", 1), plugin.vault._places
    dead = [main.BucketSettings.read({**s3.config, "bucket": name}) for name in ("甲", "乙")]
    connect = sys.modules[main.Vault.__module__].connect
    for settings in dead:
        places.add(settings)
        plugin.vault._buckets[settings.key] = connect(settings)
        unreachable(plugin.vault._buckets[settings.key])
    for number in range(60):
        name = f"{number}.png"
        added = [dataclasses.replace(item, path=name)]
        plugin.store.add(main.User("q", "1", "a"), main.Place("s", "s"), "有字", False, added)
        plugin.store.arrive(name, dead[0].key)
    give_up = lambda: plugin.web.leave({"key": dead[0].key, "abandon": True})  # noqa: E731
    async with plugin.vault._syncing:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(sys.modules[main.Vault.__module__], "LOCK_SECONDS", 0.01)
            await refused(give_up(), "正在移动数据")
    await refused(give_up(), "先对它点「保留旧桶文件」")
    plugin.store.arrive("0.png", dead[1].key)
    with pytest.MonkeyPatch.context() as patch:  # 另一个旧桶只是刚断线，里面可能有
        patch.setattr(sys.modules[main.Vault.__module__], "DEAD_SECONDS", 600)
        plugin.vault._silent_since = {dead[0].key: time.monotonic() - 601}
        await refused(give_up(), "连不上 乙")
    assert len(plugin.store.stored(dead[0].key)) == 59
    locate, home = plugin.vault._locate, plugin.vault._bucket(plugin.vault.home)
    has, asked = home.has, 0

    async def changed(items):
        found = await locate(items)
        plugin.vault.target = dead[0].key
        return found

    async def shaky(*args):
        nonlocal asked
        asked += 1
        if asked == 30:
            raise sys.modules[main.Vault.__module__].BucketError("连接超时")
        return await has(*args)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(plugin.vault, "_locate", changed)
        await refused(give_up(), "位置刚刚变了")
    plugin.vault.target = plugin.vault.home
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(home, "has", shaky)
        await refused(give_up(), "确认不了别的存储桶里")
    s3.parked = True  # 现在的桶对什么都返回一个网页，不能当成里面没有
    await refused(give_up(), "确认不了")
    s3.parked = False
    assert plugin.store.get(60).cleaned == 0
    await give_up()
    assert not plugin.vault._syncing.locked() and plugin.store.get(60).cleaned == 1


@pytest.mark.parametrize("odd", ["", "<Error><Code>ObjectNotExist</Code></Error>"], ids=["没有代码", "少见的代码"])
async def test_plain_404(make, picture, s3, odd):
    """有的服务对没有的文件只回 404，不带错误代码，或代码很少见，照样能用。"""
    s3.plain, s3.odd = True, odd
    plugin = make(bucket={**s3.config, "enabled": False})
    await throw_picture(plugin, picture)
    plugin.vault.send_out()
    await plugin.vault.sync()
    assert plugin.vault.error == "" and len(s3.names()) == 2
    plugin.vault.bring_home()
    [name] = s3.attachments()
    del s3.files[name]
    await plugin.vault.sync()
    assert plugin.vault.error == "" and (await storage(plugin))["old"][0]["left"] == 0


async def test_probe_is_always_cleaned_up(make, s3, monkeypatch):
    """试探用的小文件，读回来时断线也要删掉。"""
    s3.plain = True
    vault = make(bucket=s3.config).vault
    bucket = vault._bucket(vault.target)
    request = bucket._request

    def broken(method, name, *args):
        if method == "GET" and name.startswith("probe-"):
            raise aiohttp.ClientConnectionError
        return request(method, name, *args)

    monkeypatch.setattr(bucket, "_request", broken)
    with pytest.raises(aiohttp.ClientError):
        await bucket.has("没有的文件", 1)
    assert s3.names() == [] and any(method == "DELETE" for method, _ in s3.requests)
    await bucket.close()


async def test_stopping_does_not_wait_for_a_stuck_probe(make, s3, monkeypatch):
    """试探到一半服务器没有反应时，停用不能一直等。"""
    monkeypatch.setattr(bucket_module, "TIDY_SECONDS", 0.05)
    vault = make(bucket=s3.config).vault
    bucket, stuck = vault._bucket(vault.target), asyncio.Event()

    @contextlib.asynccontextmanager
    async def hanging(*args):
        stuck.set()
        await asyncio.sleep(60)
        yield

    monkeypatch.setattr(bucket, "_request", hanging)
    task = asyncio.create_task(bucket._works())
    await stuck.wait()
    task.cancel()
    started = time.monotonic()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert time.monotonic() - started < 5


async def test_new_address_after_old_domain_was_parked(make, picture, s3):
    """旧地址的域名停用后返回网页，在配置里换成新地址，照样能接着用。"""
    plugin = make(bucket=s3.config)
    await plugin.vault.sync()
    await throw_picture(plugin, picture)
    await plugin.vault.sync()
    await plugin.terminate()
    plugin = make(bucket={**s3.config, "endpoint": s3.config["endpoint"].replace("127.0.0.1", "localhost")})

    async def page(name, target):
        target.write_text("<html>此域名出售</html>" * 100, encoding="utf-8")
        return True

    plugin.vault._bucket(plugin.vault.home).get = page
    await plugin.vault.sync()
    assert (await storage(plugin))["home"] == "box（localhost）" and plugin.store.get(1)
    assert await plugin.vault.fetch(plugin.store.get(1).attachments[0])


async def test_one_missing_file_does_not_mean_a_dead_bucket(make, picture, s3):
    """密钥不能列出文件、又丢了一个附件时，旧桶里其他的照样移动。"""
    plugin = make(bucket=s3.config)
    await plugin.vault.sync()
    for text in ("一", "二", "三"):
        await throw_picture(plugin, picture, text)
    await plugin.vault.sync()
    s3.vague = True
    del s3.files[f"box/目录/{plugin.store.get(1).attachments[0].path}"]
    plugin.vault.bring_home()
    await plugin.vault.sync()
    assert len(files(plugin)) == 2


async def test_only_long_dead_buckets_can_be_given_up(make, picture, s3, monkeypatch):
    """旧桶还能连上，或刚连不上不久时，不能放弃里面的附件。"""
    monkeypatch.setattr(sys.modules[main.Vault.__module__], "DEAD_SECONDS", 600)
    plugin = make(bucket=s3.config)
    await plugin.vault.sync()
    await throw_picture(plugin, picture)
    await plugin.vault.sync()
    bucket, [key] = plugin.vault._bucket(plugin.vault.home), plugin.vault._places.buckets
    get = bucket.get

    async def archived(name, part):
        if name != "bottles.db":
            raise sys.modules[main.Vault.__module__].BucketError("服务器返回 403 InvalidObjectState")
        return await get(name, part)

    bucket.get = archived
    plugin.vault.bring_home()
    await plugin.vault.sync()
    assert "InvalidObjectState" in plugin.vault.error
    await refused(plugin.web.leave({"key": key, "abandon": True}), "还能连上")
    unreachable(bucket)
    await refused(plugin.web.leave({"key": key, "abandon": True}), "过 10 分钟再试")
    await retry(plugin)
    plugin.vault._silent_since[key] -= 601
    await plugin.web.leave({"key": key, "abandon": True})
    assert (await storage(plugin))["old"] == []


async def test_parked_domain_counts_as_dead(make, picture, s3):
    """服务商关停后域名对什么都返回一个网页，也算连不上，可以放弃。"""
    plugin = make(bucket=s3.config)
    await plugin.vault.sync()
    await throw_picture(plugin, picture)
    await plugin.vault.sync()
    [key] = plugin.vault._places.buckets
    plugin.vault.bring_home()
    s3.parked = True
    await plugin.vault.sync()
    assert "不一样" in plugin.vault.error
    await plugin.web.leave({"key": key, "abandon": True})
    assert (await storage(plugin))["old"] == []


async def test_silent_bucket_is_tried_again_in_time(make, picture, s3):
    """旧桶恢复以后，不用等下一次同步就能看到附件；别处的坏桶只等一次。"""
    plugin = make(bucket=s3.config)
    await plugin.vault.sync()
    await throw_picture(plugin, picture)
    await plugin.vault.sync()
    vault, item = plugin.vault, plugin.store.get(1).attachments[0]
    vault._silent[vault.home] = time.monotonic() - 1
    assert await vault.fetch(item)
    plugin.folder.remove([item.path])
    other, asked = main.BucketSettings.read({**s3.config, "bucket": "坏了"}), 0

    class Dead:
        async def get(self, *args):
            nonlocal asked
            asked += 1
            raise sys.modules[main.Vault.__module__].BucketError("连接超时")

        async def close(self):
            pass

    vault._places.add(other)
    vault._buckets[other.key] = Dead()
    s3.down = {"box"}
    for _ in range(3):
        with pytest.raises(sys.modules[main.Vault.__module__].BucketError, match="没有权限"):
            await vault.fetch(item)
    assert asked == 1


async def test_failed_lookup_does_not_block_a_healthy_bucket(make, picture, s3):
    """到好的旧桶里找别的桶的附件时出错，不能连它自己的附件也不移动了。"""
    first = make(bucket=s3.config)
    await first.vault.sync()
    await throw_picture(first, picture, "一")
    await first.vault.sync()
    await first.terminate()
    plugin = make(bucket={**s3.config, "bucket": "new"})
    dead = plugin.vault.home
    unreachable_move, plugin.vault._move = plugin.vault._move, lambda item: asyncio.sleep(0)
    await plugin.vault.sync()
    plugin.vault._move = unreachable_move
    unreachable(plugin.vault._bucket(dead))
    await throw_picture(plugin, picture, "二")
    await retry(plugin)
    healthy = plugin.vault._bucket(plugin.vault.home)
    get, own = healthy.get, plugin.store.get(2).attachments[0].path

    async def vague(name, part):  # 没有列出文件的权限，别人的附件回 403
        if name not in (own, "bottles.db"):
            raise sys.modules[main.Vault.__module__].BucketError("没有权限")
        return await get(name, part)

    healthy.get = vague
    plugin.vault.bring_home()
    await plugin.vault.sync()
    assert plugin.vault.local(plugin.store.get(2).attachments[0]) and len(files(plugin)) == 1


async def test_dead_buckets_are_not_waited_for(make, picture, s3):
    """已经知道连不上的旧桶，看附件时不再等它超时。"""
    plugin = make(bucket=s3.config)
    await plugin.vault.sync()
    await throw_picture(plugin, picture)
    await plugin.vault.sync()
    plugin.vault.bring_home()
    s3.down = {"box"}
    await plugin.vault.sync()
    s3.requests.clear()
    with pytest.raises(sys.modules[main.Vault.__module__].BucketError, match="没有权限"):
        await plugin.vault.fetch(plugin.store.get(1).attachments[0])
    assert s3.requests == []


@pytest.mark.parametrize("sync", [True, False], ids=["同步时找到", "放弃时找到"])
async def test_files_in_the_configured_bucket(make, picture, s3, sync, monkeypatch):
    """移回本地到一半，旧地址坏了，又有别的旧桶也坏了：配置里填的新地址里还有，要找得到，不能放弃掉。"""
    plugin = make(bucket=s3.config)
    await plugin.vault.sync()
    await throw_picture(plugin, picture)
    await plugin.vault.sync()
    plugin.vault.bring_home()
    plugin.vault._move = lambda item: asyncio.sleep(0)
    await plugin.vault.sync()
    old = plugin.vault._places
    [key] = old.buckets
    old.add(main.BucketSettings.read({**s3.config, "bucket": "坏了"}))
    await plugin.terminate()
    address = s3.config["endpoint"].replace("127.0.0.1", "localhost")
    plugin = make(bucket={**s3.config, "endpoint": address, "enabled": False})
    for name in plugin.vault._places.buckets:
        unreachable(plugin.vault._bucket(name))
    if sync:
        await plugin.vault.sync()
    else:
        await refused(plugin.web.leave({"key": key, "abandon": True}), "先对它点「保留旧桶文件」")
        [other] = [name for name in plugin.vault._places.buckets if name != key]
        await plugin.web.leave({"key": other})
        await plugin.web.leave({"key": key, "abandon": True})
        await plugin.vault.sync()
    assert plugin.vault.error == "" and len(files(plugin)) == 1 and plugin.store.get(1).cleaned == 0


@pytest.mark.parametrize("name", ["../../plugins/a.py", "..", "a/b.png", r"..\a.py", "C:a.png", "", ".part"])
async def test_attachment_paths_from_the_bucket(make, s3, name):
    """能写存储桶的人不能让插件读写附件目录以外的文件。"""
    plugin = make(bucket=s3.config)
    await plugin.vault.sync()
    item = main.Attachment("image", "a.png", name, "image/png", 1)
    plugin.store.add(main.User("q", "1", "a"), main.Place("s", "s"), "", False, [item])
    plugin.store.arrive(name, plugin.vault.home)
    await plugin.vault._push()
    await plugin.terminate()
    plugin = make(bucket=s3.config)
    await plugin.vault.sync()
    assert "附件的文件名不对" in plugin.vault.error and not plugin.vault._ready.is_set()
    outside = plugin.folder.root.parent / "secret.txt"  # 读进来以后再改的也不行，例如数据库里藏了触发器
    outside.write_bytes(b"x")
    item.path = "../secret.txt"
    plugin.folder.remove([item.path])
    assert outside.is_file() and not plugin.vault.local(item)
    with pytest.raises(OSError, match="文件名不对"):
        plugin.folder.path(item)


async def test_damaged_copy_in_the_new_bucket(make, picture, s3):
    """用别的工具复制到新桶时坏了一个，大小没变：旧桶还好的时候要核对内容，用好的盖掉。"""
    plugin = make(bucket=s3.config)
    await plugin.vault.sync()
    await throw_picture(plugin, picture)
    await plugin.vault.sync()
    await plugin.terminate()
    [name] = s3.attachments()
    s3.files[name.replace("box/", "new/")] = b"x" * len(s3.files[name])
    plugin = make(bucket={**s3.config, "bucket": "new"})
    await plugin.vault.sync()
    assert plugin.vault.error == "" and s3.files[name.replace("box/", "new/")] == s3.files[name]


async def test_places_cannot_be_written(make, s3, monkeypatch):
    """存储位置的记录写不进去时，只要不搬家就照样能用。"""
    plugin = make(bucket=s3.config)
    await plugin.vault.sync()
    await throw(plugin, "一")
    await plugin.terminate()

    def denied(self, new):
        raise PermissionError("没有权限写入")

    monkeypatch.setattr(sys.modules[main.Places.__module__].Places, "_write", denied)
    plugin = make(bucket=s3.config)
    plugin.vault._places.digests = []
    await plugin.vault.sync()
    await throw(plugin, "二")
    await plugin.vault.sync()
    assert plugin.vault.error == "" and s3.contents() == ["一", "二"]


async def test_dead_bucket_does_not_slow_down_syncing(make, picture, s3):
    """旧桶坏了时，不能每次同步都等它超时；它恢复以后不让放弃，接着移。"""
    plugin = make(bucket=s3.config)
    await plugin.vault.sync()
    for text in ("一", "二", "三"):
        await throw_picture(plugin, picture, text)
    await plugin.vault.sync()
    plugin.vault.bring_home()
    s3.down = {"box"}
    plugin.vault._move = lambda item: asyncio.sleep(0)
    await plugin.vault.sync()
    del plugin.vault._move
    [old] = (await storage(plugin))["old"]
    assert old["left"] == 3 and "没有权限" in plugin.vault.error
    s3.requests.clear()
    for _ in range(3):
        await plugin.vault.sync()
    assert s3.requests == [] and "没有权限" in plugin.vault.error
    s3.down = set()
    await refused(plugin.web.leave({"key": old["key"], "abandon": True}), "还能连上")
    await plugin.vault.sync()
    assert plugin.vault.error == "" and len(files(plugin)) == 3


async def test_half_written_local_copy_is_never_used(make, picture, s3):
    """断电后本地只剩半个临时文件，不能发出去，也不能盖掉桶里好的。"""
    plugin = make(bucket=s3.config)
    await plugin.vault.sync()
    await throw_picture(plugin, picture)
    await plugin.vault.sync()
    item = plugin.store.get(1).attachments[0]
    path = plugin.folder.path(item)
    before = dict(s3.files)
    path.write_bytes(b"x")
    assert (await plugin.vault.fetch(item)).read_bytes() == picture.read_bytes()
    plugin.vault._used.clear()
    path.write_bytes(b"x")
    await plugin.vault.sync()
    assert files(plugin) == [] and s3.attachments() and all(s3.files[name] == before[name] for name in s3.attachments())
    path.write_bytes(b"x")
    await plugin.terminate()
    plugin = make(bucket={**s3.config, "bucket": "new"})
    await plugin.vault.sync()
    assert plugin.vault.error == "" and s3.files[s3.attachments("new")[0]] == picture.read_bytes()


async def test_giving_up_keeps_what_is_still_local(make, picture, s3):
    plugin = make(bucket=s3.config)
    await plugin.vault.sync()
    for text in ("一", "二"):
        await throw_picture(plugin, picture, text)
    await plugin.vault.sync()
    await plugin.terminate()
    plugin = make(bucket={**s3.config, "bucket": "new"})
    plugin.vault._move = lambda item: asyncio.sleep(0)
    await plugin.vault.sync()
    del plugin.vault._move
    [old] = (await storage(plugin))["old"]
    plugin.folder.path(plugin.store.get(1).attachments[0]).write_bytes(picture.read_bytes())
    unreachable(plugin.vault._bucket(old["key"]))
    await plugin.web.leave({"key": old["key"], "delete": False, "abandon": True})
    await plugin.vault.sync()
    assert plugin.vault.error == "" and len(s3.attachments("new")) == 1 and files(plugin) == []
    assert [plugin.store.get(n).cleaned for n in (1, 2)] == [0, 1]


async def test_giving_up_removes_empty_bottles(plugin):
    """只装了附件、还没人捡的瓶子，附件放弃后就空了，不能再给人捡。"""
    item = main.Attachment("image", "a.png", "a.png", "image/png", 1)
    user, place = main.User("q", "1", "a"), main.Place("s", "s")
    for content, path in (("", "a"), ("有字", "b"), ("", "c")):
        plugin.store.add(user, place, content, False, [dataclasses.replace(item, path=path)])
    plugin.store.arrive("a", "旧桶"), plugin.store.arrive("b", "旧桶"), plugin.store.arrive("c", "旧桶")
    plugin.store.abandon("旧桶", {"c": ""})
    assert plugin.store.get(1) is None and plugin.store.get(2).cleaned == 1 and plugin.store.get(3).cleaned == 0


async def test_send_out_needs_settings(plugin):
    with pytest.raises(main.WebError, match="还没有配置存储桶"):
        plugin._relocate(remote=True)
    assert plugin.config.saved == 0 and plugin.vault.target == ""


async def test_throw_while_adopting_bucket_data(make, s3, tmp_path, monkeypatch):
    """接着用桶里的数据之前刚好有人扔了瓶子，不能弄丢。"""
    plugin = make(bucket=dict(s3.config))
    await plugin.vault.sync()
    await throw(plugin, "桶里的")
    await plugin.terminate()
    (tmp_path / "buckets.json").unlink()
    plugin = make(bucket={**s3.config, "enabled": False})
    plugin.vault.send_out()
    adopt = plugin.store.adopt

    def late(*args):
        plugin.store.add(main.User("q", "1", "a"), main.Place("s", "s"), "刚扔的", False, [])
        return adopt(*args)

    monkeypatch.setattr(plugin.store, "adopt", late)
    await plugin.vault.sync()
    assert plugin.store.get(1).content == "刚扔的" and s3.contents() == ["桶里的"] and plugin.vault.error


async def test_restored_snapshot_does_not_replace_newer_bucket(make, s3, tmp_path):
    """服务器恢复了打开存储桶之前的快照，不能用旧数据盖掉桶里的；自己移回本地后再打开则没有问题。"""
    plugin = make()
    await throw(plugin, "旧的")
    await plugin.terminate()
    snapshot = (tmp_path / "bottles.db").read_bytes()
    plugin = make(bucket=dict(s3.config))
    await plugin.vault.sync()
    await throw(plugin, "新的")
    await plugin.vault.sync()
    await plugin.terminate()
    (tmp_path / "buckets.json").unlink()
    (tmp_path / "bottles.db").write_bytes(snapshot)
    plugin = make(bucket=dict(s3.config))
    await plugin.vault.sync()
    assert "比现在的新" in (await storage(plugin))["error"] and s3.contents() == ["旧的", "新的"]
    await plugin.web.clear_local({"everything": True})  # 按提示删掉本地的，就用桶里的
    await plugin.vault.sync()
    assert plugin.store.get(2).content == "新的" and plugin.vault.error == ""
    plugin.vault.bring_home()
    await plugin.vault.sync()
    await throw(plugin, "移回来以后")
    await plugin.terminate()
    plugin = make(bucket=dict(s3.config))
    await plugin.vault.sync()
    assert s3.contents() == ["旧的", "新的", "移回来以后"] and plugin.vault.error == ""


async def test_bucket_upload_while_bottle_is_deleted(make, picture, s3, monkeypatch):
    plugin = make(bucket=s3.config)
    await plugin.vault.sync()
    await throw_picture(plugin, picture)
    put = plugin.vault._put

    async def slow_put(bucket, name, *args):
        await put(bucket, name, *args)
        if name.endswith(".png"):
            await plugin.web.delete({"ids": [1]})

    monkeypatch.setattr(plugin.vault, "_put", slow_put)
    await plugin.vault.sync()
    assert s3.attachments() == [] and s3.contents() == [] and files(plugin) == []


async def test_bucket_address_is_a_web_page(make, picture):
    """地址填成对什么请求都返回网页的服务时，本地的数据不能删。"""
    app = web.Application()

    async def page(_):
        return web.Response(text="<html>console</html>")

    app.router.add_route("*", "/{path:.*}", page)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    address = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"
    settings = {"enabled": True, "endpoint": address, "bucket": "box", "access_key": "id", "secret_key": "key"}
    plugin = make(bucket=settings)
    await plugin.vault.sync()
    assert "请检查接口地址" in plugin.vault.error
    await throw_picture(plugin, picture)
    await retry(plugin)
    assert plugin.store.local and len(files(plugin)) == 1 and plugin.store.get(1).content == "看图"
    await runner.cleanup()


@pytest.mark.parametrize("etag", [True, False])
async def test_bucket_damaged_upload_keeps_local(make, picture, s3, monkeypatch, etag):
    """桶里收到的内容坏了但大小一样，本地的不能删；服务器不给校验值时读回来核对。"""
    s3.etag = etag
    plugin = make(bucket=s3.config)
    await plugin.vault.sync()
    await throw_picture(plugin, picture)
    put = bucket_module.Bucket.put

    async def damaging(self, name, path, mime="application/octet-stream"):
        await put(self, name, path, mime)
        for key in s3.attachments():
            s3.files[key] = bytes(len(s3.files[key]))

    monkeypatch.setattr(bucket_module.Bucket, "put", damaging)
    await plugin.vault.sync()
    assert len(files(plugin)) == 1 and "不一样" in plugin.vault.error
    monkeypatch.undo()
    await retry(plugin)
    assert files(plugin) == [] and s3.files[s3.attachments()[0]] == PNG and plugin.vault.error == ""


async def test_bucket_upload_with_lost_response(make, picture, s3, monkeypatch):
    """桶已经收到、应答却断了，这时删掉瓶子也要把桶里的清理掉；没删的不用再传一遍。"""
    plugin = make(bucket=s3.config)
    await plugin.vault.sync()
    await throw_picture(plugin, picture)
    await throw_picture(plugin, picture)
    put = bucket_module.Bucket.put

    async def lost(self, name, *args):
        await put(self, name, *args)
        if name.endswith(".png"):
            raise TimeoutError

    monkeypatch.setattr(bucket_module.Bucket, "put", lost)
    await plugin.vault.sync()
    assert len(s3.attachments()) == 2 and "连接超时" in plugin.vault.error
    await plugin.web.delete({"ids": [1]})
    monkeypatch.undo()
    s3.requests.clear()
    await retry(plugin)
    [item] = plugin.store.get(2).attachments
    assert item.home and s3.attachments() == [f"box/目录/{item.path}"]
    assert not [name for method, name in s3.requests if method == "PUT" and name.endswith(".png")]
    assert plugin.store._all("SELECT * FROM trash") == []


async def test_bucket_rejecting_some_files_does_not_block_others(make, picture, s3, monkeypatch):
    plugin = make(bucket=s3.config)
    await plugin.vault.sync()
    for i in range(4):
        await throw_picture(plugin, picture, str(i))
    put, bad = plugin.vault._put, [plugin.store.get(i).attachments[0].path for i in (1, 2)]

    async def picky_put(bucket, name, *args):
        if name in bad:
            raise bucket_module.BucketError("服务器返回 413")
        await put(bucket, name, *args)

    monkeypatch.setattr(plugin.vault, "_put", picky_put)
    await plugin.vault.sync()
    await plugin.vault.sync()
    assert len(s3.attachments()) == 2 and "413" in plugin.vault.error and s3.contents() == ["0", "1", "2", "3"]


async def test_bucket_file_in_use_is_kept(make, picture, s3, monkeypatch):
    """上传时刚好有人捡到，正在发送的本地文件不能删。"""
    plugin = make(bucket=s3.config)
    await plugin.vault.sync()
    await throw_picture(plugin, picture)
    [item] = plugin.store.get(1).attachments
    put = plugin.vault._put

    async def slow_put(*args):
        await plugin.vault.fetch(item)
        await put(*args)

    monkeypatch.setattr(plugin.vault, "_put", slow_put)
    await plugin.vault.sync()
    assert plugin.vault.local(item) and len(s3.attachments()) == 1


async def test_bucket_when_disk_is_full(make, s3, monkeypatch):
    """暂存失败不影响扔，原因要显示出来。"""
    plugin = make(bucket=s3.config)
    await plugin.vault.sync()

    def full(*args):
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(plugin.store, "_keep", full)
    monkeypatch.setattr(plugin.store, "snapshot", full)
    assert "编号是 1" in await throw(plugin, "你好")
    await plugin.vault.sync()
    assert "disk is full" in plugin.vault.error
    monkeypatch.undo()
    await retry(plugin)
    assert s3.contents() == ["你好"] and plugin.vault.error == ""


async def test_bucket_download_while_bottle_is_deleted(make, picture, s3, monkeypatch):
    plugin = make(bucket=s3.config)
    await plugin.vault.sync()
    await throw_picture(plugin, picture)
    await plugin.vault.sync()
    [item] = plugin.store.get(1).attachments
    download = plugin.vault._download

    async def slow_download(*args):
        result = await download(*args)
        await plugin.web.delete({"ids": [1]})
        return result

    monkeypatch.setattr(plugin.vault, "_download", slow_download)
    assert await plugin.vault.fetch(item) is None
    assert files(plugin) == []


async def test_changes_are_uploaded_in_the_background(make, picture, s3, monkeypatch):
    monkeypatch.setattr(main, "GATHER_SECONDS", 0.01)
    plugin = make(bucket=s3.config)
    await plugin.initialize()
    await throw_picture(plugin, picture)
    await pick(plugin)
    async with asyncio.timeout(5):
        while plugin.store.dirty or not s3.attachments():
            await asyncio.sleep(0.02)
    assert s3.contents() == ["看图"]


async def test_writes_during_the_move_are_kept(make, s3, monkeypatch):
    """移动数据的时候还在扔瓶子，一个都不能丢。"""
    plugin = make()
    await throw(plugin, "一")
    await plugin.terminate()
    plugin = make(bucket=s3.config)
    put = plugin.vault._put

    async def slow_put(*args):
        await put(*args)
        monkeypatch.setattr(plugin.vault, "_put", put)
        await throw(plugin, "二")

    monkeypatch.setattr(plugin.vault, "_put", slow_put)
    await plugin.vault.sync()
    assert s3.contents() == ["一", "二"] and data_files(plugin) == []


async def test_incomplete_bucket_settings(make, picture, s3):
    broken = {"enabled": True, "endpoint": "https://x.com", "bucket": "b"}
    plugin = make(bucket=broken)
    await throw_picture(plugin, picture)
    await plugin.vault.sync()
    assert len(files(plugin)) == 1 and "Access Key、Secret Key，数据仍然存在本地" in (await storage(plugin))["error"]
    await plugin.terminate()
    plugin = make(bucket=s3.config)
    await plugin.vault.sync()
    await plugin.terminate()
    plugin = make(bucket=broken)  # 换桶时只填了一半，继续用原来的桶
    await plugin.vault.sync()
    assert "仍然存在 box（127.0.0.1） 里" in plugin.vault.error and plugin.store.get(1) and plugin.store.dirty is False


async def test_changed_secret_is_remembered(make, s3):
    plugin = make(bucket=s3.config)
    await plugin.vault.sync()
    await plugin.terminate()
    plugin = make(bucket={**s3.config, "region": "us-east-1"})
    await plugin.vault.sync()
    assert plugin.vault._places.buckets[plugin.vault.home].region == "us-east-1"
    assert plugin.vault.error == "" and not (await storage(plugin))["old"]


@pytest.mark.parametrize("enabled", [True, False])
async def test_upgrade_from_attachments_in_bucket(make, picture, s3, tmp_path, enabled):
    """最初的版本只把附件存进桶里，升级后跟着开关移动。"""
    plugin = make(bucket=s3.config)
    await throw_picture_locally(plugin, picture)
    [local] = files(plugin)
    s3.files[f"box/目录/{local}"] = PNG
    plugin.folder.remove([local])
    plugin.store._db.executescript(
        "UPDATE attachments SET home = 'bucket'; INSERT INTO trash VALUES ('old.png', 'bucket');"
    )
    plugin.store.close()
    s3.files["box/目录/old.png"] = b"x"
    plugin = make(bucket={**s3.config, "enabled": enabled})
    await plugin.vault.sync()
    assert plugin.vault.error == "" and await plugin.vault.fetch(plugin.store.get(1).attachments[0])
    if enabled:
        assert s3.attachments() == [f"box/目录/{local}"] and s3.contents() == ["看图"]
    else:
        assert files(plugin) == [local] and (await storage(plugin))["old"][0]["left"] == 0


async def throw_picture_locally(plugin, picture):
    plugin.vault._ready.set()
    await throw_picture(plugin, picture)


def test_signature_matches_aws_example():
    """AWS 文档 Signature V4 里 PUT Object 的例子。"""
    signed = bucket_module.sign(
        "PUT",
        "https://examplebucket.s3.amazonaws.com/test%24file.text",
        {"Date": "Fri, 24 May 2013 00:00:00 GMT", "x-amz-storage-class": "REDUCED_REDUNDANCY"},
        "44ce7dd67c959e0d3524ffac1771dfbba87d2b6b4b4e99e42034a8b803f8b072",
        region="us-east-1",
        access_key="AKIAIOSFODNN7EXAMPLE",
        secret_key="wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
        now=datetime(2013, 5, 24, tzinfo=UTC),
    )
    assert signed["Authorization"].endswith("98ad721746da40c64f1a55b78f14c238d841ea1380cd77a1b5971af0ece108bd")


@pytest.mark.parametrize(
    ("endpoint", "region", "base"),
    [
        ("https://s3.us-west-2.amazonaws.com", "us-west-2", "https://box.s3.us-west-2.amazonaws.com"),
        ("https://s3.amazonaws.com", "us-east-1", "https://box.s3.amazonaws.com"),
        (
            "https://s3.dualstack.eu-west-1.amazonaws.com",
            "eu-west-1",
            "https://box.s3.dualstack.eu-west-1.amazonaws.com",
        ),
        ("abc.r2.cloudflarestorage.com", "auto", "https://box.abc.r2.cloudflarestorage.com"),
        ("https://abc.eu.r2.cloudflarestorage.com/", "auto", "https://box.abc.eu.r2.cloudflarestorage.com"),
        ("https://storage.googleapis.com", "auto", "https://box.storage.googleapis.com"),
        ("https://s3.us-west-004.backblazeb2.com", "us-west-004", "https://box.s3.us-west-004.backblazeb2.com"),
        ("https://s3.eu-central-1.wasabisys.com", "eu-central-1", "https://box.s3.eu-central-1.wasabisys.com"),
        ("https://nyc3.digitaloceanspaces.com", "us-east-1", "https://box.nyc3.digitaloceanspaces.com"),
        ("https://s3.fr-par.scw.cloud", "fr-par", "https://box.s3.fr-par.scw.cloud"),
        ("https://s3.gra.io.cloud.ovh.net", "gra", "https://box.s3.gra.io.cloud.ovh.net"),
        ("https://sos-ch-gva-2.exo.io", "ch-gva-2", "https://box.sos-ch-gva-2.exo.io"),
        (
            "https://s3.oss-ap-southeast-1.aliyuncs.com",
            "ap-southeast-1",
            "https://box.s3.oss-ap-southeast-1.aliyuncs.com",
        ),
        ("https://cos.ap-guangzhou.myqcloud.com", "ap-guangzhou", "https://box.cos.ap-guangzhou.myqcloud.com"),
        ("https://box.cos.ap-guangzhou.myqcloud.com", "ap-guangzhou", "https://box.cos.ap-guangzhou.myqcloud.com"),
        ("https://obs.cn-north-4.myhuaweicloud.com", "cn-north-4", "https://box.obs.cn-north-4.myhuaweicloud.com"),
        ("https://tos-s3-cn-beijing.volces.com", "cn-beijing", "https://box.tos-s3-cn-beijing.volces.com"),
        ("https://s3-cn-east-1.qiniucs.com", "cn-east-1", "https://box.s3-cn-east-1.qiniucs.com"),
        ("https://s3.bj.bcebos.com", "bj", "https://box.s3.bj.bcebos.com"),
        (
            "https://ns.compat.objectstorage.us-ashburn-1.oraclecloud.com",
            "us-ashburn-1",
            "https://ns.compat.objectstorage.us-ashburn-1.oraclecloud.com/box",
        ),
        ("https://ref.supabase.co/storage/v1/s3", "us-east-1", "https://ref.supabase.co/storage/v1/s3/box"),
        ("http://192.168.1.5:9000", "us-east-1", "http://192.168.1.5:9000/box"),
        ("http://minio:9000", "us-east-1", "http://minio:9000/box"),
        ("https://acc.blob.core.windows.net", "us-east-1", "https://acc.blob.core.windows.net/box"),
    ],
)
def test_bucket_addresses(endpoint, region, base):
    config = {"endpoint": endpoint, "bucket": "box", "access_key": "a", "secret_key": "b"}
    settings = main.BucketSettings.read(config)
    assert settings.problem() == ""
    client = bucket_module.connect(settings)
    assert (client._region, client._base + client._path) == (region, base)
    assert isinstance(client, bucket_module.AzureBucket) == ("windows.net" in endpoint)


# ---------- 排行 ----------


async def test_ranking(make):
    plugin = make()
    assert "还没有人扔过" in await run(plugin.bottle_ranking, Event())
    for i in range(3):
        await throw(plugin, "秘密", name=f"旧名{i}")
    await throw(plugin, "秘密", user="5", name="小刚")
    await throw(plugin, "秘密 -t 3天", user="6", name="定时")
    await plugin.web.save({"content": "页面", "sender_name": "管理"}, "root")
    plugin.store._db.execute("UPDATE bottles SET thrown_at = thrown_at - 86400 WHERE id = 4")
    await pick(plugin, group="200")
    text = await run(plugin.bottle_ranking, Event())
    assert "1. 旧名2：3 个" in text and "2. 小刚：1 个" in text and "管理：" not in text
    assert (
        "1. 小红：1 个" in text
        and "1. 4 号，小刚 扔的，漂了 1 天" in text
        and "秘密" not in text
        and "5 号" not in text
    )


async def test_ranking_with_isolation(make):
    plugin = make(group_isolation=True)
    await throw(plugin, "a", group="100")
    text = await run(plugin.bottle_ranking, Event(group="100"))
    assert "本群" in text and "小明：1 个" in text
    assert "还没有人扔过" in await run(plugin.bottle_ranking, Event(group="200"))


# ---------- 管理页面接口 ----------


async def test_web_api(plugin, picture, server):
    reply = Comp.Reply(id=1, chain=[Comp.File(name="100%_页面.html", url=f"{server}/ok")])
    image = Comp.Image.fromFileSystem(str(picture))
    await run(plugin.throw_bottle, Event(chain=[reply, Comp.Plain("/扔漂流瓶 早上好"), image]))
    await pick(plugin, group="200")
    await throw(plugin, "晚上好", group="200")

    async def ids(**query):
        return [item["id"] for item in (await plugin.web.bottles(query))["items"]]

    data = await plugin.web.bottles({})
    assert data["summary"]["floating"] == 1 and data["summary"]["picked"] == 1 and data["summary"]["files"] == 2
    assert {s["scope"]: s["count"] for s in data["summary"]["scopes"]} == {"aiocqhttp:100": 1, "aiocqhttp:200": 1}
    assert await ids(status="floating") == [2]
    assert await ids(status="picked") == [1]
    assert await ids(q="早上") == [1]
    assert await ids(q="小红") == [1]
    assert await ids(q="%_页") == [1]
    assert await ids(q="_") == [1]
    assert await ids(q="#2") == [2]
    assert await ids(scope="aiocqhttp:200") == [2]
    for sort in ("newest", "oldest", "picked", "longest"):
        assert sorted(await ids(sort=sort)) == [1, 2]
    assert (await plugin.web.bottles({"page": "99"}))["page"] == 1

    detail = await plugin.web.bottle({"id": "1"})
    assert detail["picked"]["name"] == "小红" and detail["picked"]["place"] == "群200（200）"
    by_kind = {a["kind"]: a for a in detail["attachments"]}
    assert (await plugin.web.preview({"id": by_kind["image"]["id"]}))["url"].startswith("data:image/png;base64,")
    with pytest.raises(main.WebError):
        await plugin.web.preview({"id": by_kind["file"]["id"]})
    assert Path((await plugin.web.file({"id": by_kind["file"]["id"]}))[1]).is_file()

    assert await plugin.web.delete({"ids": [1, 1, 99]}) == {"count": 1}
    assert files(plugin) == []
    for call in (
        plugin.web.delete({"ids": [1]}),
        plugin.web.delete({}),
        plugin.web.bottle({"id": 1}),
        plugin.web.file({"id": 1}),
    ):
        with pytest.raises(main.WebError):
            await call


class Upload:
    def __init__(self, filename, data):
        self.filename, self.data = filename, data

    async def read(self, size=-1):
        chunk, self.data = self.data[:size], self.data[size:]
        return chunk


async def refused(call, text):
    with pytest.raises(main.WebError, match=text) as caught:
        await call
    assert_no_full_stop(str(caught.value))


async def test_web_create_and_edit(plugin):
    web = plugin.web
    photo = await web.upload(Upload("照片.jpg", PNG))
    archive = await web.upload(Upload("../a.part", b"zip"))
    svg = await web.upload(Upload("a.svg", b"<svg/>"))
    assert [x["kind"] for x in (photo, archive, svg)] == ["image", "file", "file"]
    assert (photo["name"], archive["name"]) == ("照片.png", "a.part")
    tokens = [photo["token"], archive["token"]]
    await web.discard({"tokens": [svg["token"]]})
    created = await web.save({"content": " 来自页面 ", "sender_name": "", "poke": True, "uploads": tokens}, "root")
    bottle = plugin.store.get(created["id"])
    assert (bottle.content, bottle.sender, bottle.poke) == ("来自页面", main.User("webui", "root", "匿名"), True)
    assert len(files(plugin)) == 2 and all(plugin.folder.path(a).is_file() for a in bottle.attachments)
    await refused(web.save({"content": "x", "uploads": tokens}, "root"), "已经失效")

    keep = [a.id for a in bottle.attachments if a.kind == "file"]
    extra = await web.upload(Upload("片.mp4", b"video"))
    body = {"id": bottle.id, "content": "改过", "sender_name": "船长", "keep": keep, "uploads": [extra["token"]]}
    assert await web.save(body, "root") == {"id": bottle.id}
    changed = plugin.store.get(bottle.id)
    assert (changed.content, changed.sender.name, changed.poke) == ("改过", "船长", False)
    assert [a.kind for a in changed.attachments] == ["file", "video"]
    assert files(plugin) == sorted(a.path for a in changed.attachments)
    await refused(web.save({"id": bottle.id, "content": " "}, "root"), "不能是空的")
    await refused(web.save({"id": 99, "content": "x"}, "root"), "已经不在了")
    assert len(files(plugin)) == 2
    event, _ = await pick(plugin)
    assert "来自：船长" in event.sent[0][0].text


async def test_webp_is_an_image(plugin):
    """各系统自带的类型表不同，WebP 和 FLAC 不能靠它认。"""
    output = io.BytesIO()
    PILImage.new("RGB", (2, 2)).save(output, "WEBP")
    photo = await plugin.web.upload(Upload("a.webp", output.getvalue()))
    music = await plugin.web.upload(Upload("b.flac", b"x"))
    created = await plugin.web.save({"uploads": [photo["token"], music["token"]]}, "root")
    items = (await plugin.web.bottle({"id": created["id"]}))["attachments"]
    assert [(x["kind"], x["type"], x["previewable"]) for x in items] == [
        ("image", "image", True),
        ("file", "audio", True),
    ]


async def test_web_limits(make):
    plugin = make(max_text_length=5, max_images=1, max_file_size_mb=1, max_storage_mb=1)
    web = plugin.web
    await refused(web.save({"content": "一二三四五六"}, "root"), "最多 5 字")
    await refused(web.upload(Upload("a.bin", b"x" * 1048577)), "最大 1 MB")
    await refused(web.upload(Upload("a.bin", b"")), "空的")
    images = [(await web.upload(Upload("a.png", PNG)))["token"] for _ in range(2)]
    await refused(web.save({"uploads": images}, "root"), "最多 1 张")
    await web.upload(Upload("a.bin", b"x" * 700000))
    await refused(web.upload(Upload("b.bin", b"x" * 700000)), "满了")
    assert len(files(plugin)) == 3
    # 过期的暂存附件在下次上传时清掉
    web._staged = {token: (item, at - 90000) for token, (item, at) in web._staged.items()}
    await web.upload(Upload("c.bin", b"x"))
    assert len(files(plugin)) == 1
    # 上限调小以前的瓶子，内容没动时照样能改别的
    old = plugin.store.add(
        main.User("aiocqhttp", "1", "小明"), main.Place("aiocqhttp:1", "1"), "一二三四五六", False, []
    )
    await web.save({"id": old, "content": "一二三四五六", "sender_name": "新名字"}, "root")
    await refused(web.save({"id": old, "content": "一二三四五六七"}, "root"), "最多 5 字")


async def test_web_save_checks_storage_again(make):
    """上传之后空间被别的瓶子占满，保存时也要拦住。"""
    plugin = make(max_storage_mb=1)
    first, second = [(await plugin.web.upload(Upload("a.bin", b"x" * 500000)))["token"] for _ in range(2)]
    await plugin.web.save({"uploads": [first]}, "admin")
    plugin.store._db.execute("UPDATE attachments SET size = 900000")
    await refused(plugin.web.save({"uploads": [second]}, "admin"), "满了")
    plugin.store._db.execute("UPDATE attachments SET size = 1")
    await plugin.web.save({"uploads": [second]}, "admin")


async def test_web_repeated_save(make):
    """同一个新建请求同时到两次，只成功一个，附件不能被另一个删掉。"""
    plugin = make(group_isolation=True)
    await throw(plugin, "占个群")
    [scope] = plugin.store.summary()["scopes"]
    token = (await plugin.web.upload(Upload("a.txt", b"abc")))["token"]
    body = {"content": "你好", "uploads": [token], "scope": scope["scope"]}
    results = await asyncio.gather(*(plugin.web.save(body, "admin") for _ in range(2)), return_exceptions=True)
    assert sorted(type(r).__name__ for r in results) == ["WebError", "dict"]
    [item] = plugin.store.get(2).attachments
    assert plugin.folder.path(item).read_bytes() == b"abc"


async def test_web_release_and_delete_many(plugin):
    for i in range(4):
        await throw(plugin, str(i))
    await pick(plugin)
    assert await plugin.web.release({"ids": [1, 2, 3, 4]}) == {"count": 1}
    assert plugin.store.summary()["floating"] == 4
    await refused(plugin.web.release({"ids": [1]}), "还在海里")
    assert await plugin.web.delete({"ids": [1, 2, 3]}) == {"count": 3}
    assert plugin.store.summary()["total"] == 1


async def test_web_bottle_with_isolation(make):
    plugin = make(group_isolation=True)
    await throw(plugin, "占位", user="2", group="100")
    await plugin.web.save({"content": "都能捡"}, "root")
    await plugin.web.save({"content": "只给一群", "scope": "aiocqhttp:100"}, "root")
    await refused(plugin.web.save({"content": "x", "scope": "aiocqhttp:404"}, "root"), "找不到这个群")
    assert "漂着 1 个" in await run(plugin.remaining_bottles, Event(user="2", group="200"))
    assert "都能捡" in (await pick(plugin, group="200"))[0].sent[0][0].text
    # 在哪个群捡到的，就在哪个群里能查到
    assert "捡到的漂流瓶：1 个" in await run(plugin.my_bottles, Event(user="2", group="200"), "")
    event = Event(user="2", group="200")
    await run(plugin.my_bottles, event, "2")
    assert "都能捡" in event.sent[0][0].text
    assert "没有扔过或捡到过" in await run(plugin.my_bottles, Event(user="2", group="100"), "2")
    assert "只给一群" in (await pick(plugin, group="100"))[0].sent[0][0].text


async def test_web_reply_and_timer(plugin):
    web = plugin.web
    now = int(time.time())
    await refused(web.save({"content": "x", "open_at": now - 60}, "root"), "以后的时间")
    await web.save({"content": "页面", "sender_name": "船长", "open_at": now + 3600}, "root")
    row = (await web.bottles({}))["items"][0]
    assert row["sealed"] and (await web.bottles({}))["summary"]["sealed"] == 1
    await refused(web.reply({"id": 1, "content": "在吗"}), "还没有人捡到")
    await web.save({"id": 1, "content": "页面", "sender_name": "船长", "open_at": 0}, "root")
    await pick(plugin, group="200")
    assert notices(plugin) == []
    assert "送给扔 1 号" in await run(plugin.reply_bottle, Event("/回漂流瓶 你好", user="2", name="小红"))
    assert notices(plugin) == []
    assert await web.reply({"id": 1, "content": " 欢迎 "}) == {"sent": True}
    assert notices(plugin)[0][:2] == ("aiocqhttp:GroupMessage:200", "2") and "来自：船长" in notices(plugin)[0][2]
    assert [note["content"] for note in (await web.bottle({"id": 1}))["replies"]] == ["你好", "欢迎"]
    await refused(web.reply({"id": 1, "content": ""}), "不能是空的")
    await throw(plugin, "群友的")
    await refused(web.reply({"id": 2, "content": "x"}), "只能回应从管理页面扔的")


async def test_upgrade_from_first_version(make, tmp_path):
    """1.0.0 最初的数据库能直接升级，瓶子还在。"""
    migrations = sys.modules[main.BottleStore.__module__].MIGRATIONS
    db = sqlite3.connect(tmp_path / "bottles.db")
    db.executescript(f"{migrations[0]}PRAGMA user_version = 1;")
    db.execute(
        "INSERT INTO bottles (content, sender_platform, sender_id, sender_name, scope, scope_name, thrown_at)"
        " VALUES ('旧瓶子', 'aiocqhttp', '1', '小明', 'aiocqhttp:100', '群', 1)"
    )
    db.commit()
    db.close()
    plugin = make()
    event, _ = await pick(plugin)
    assert "旧瓶子" in event.sent[0][0].text
    assert notices(plugin) == []  # 旧瓶子没有记录会话，通知不了
    assert "不一定会收到提醒" in await run(plugin.reply_bottle, Event("/回漂流瓶 你好", user="2"))


async def test_data_survives_reload(make):
    first = make()
    await throw(first, "你好")
    (first.folder.root / "leftover.part").write_bytes(b"x")
    await first.terminate()
    second = make()
    assert second.store.get(1).content == "你好"
    assert files(second) == []
