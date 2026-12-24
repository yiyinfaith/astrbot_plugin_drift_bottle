import asyncio
import base64
import json
import zipfile
from pathlib import Path

import astrbot.api.message_components as Comp
import pytest
from aiohttp import web
from conftest import PNG, ROOT, Bot, Event, assert_no_full_stop, main, run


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
        return await run(plugin.throw_with_auto_mention, event)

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
    assert plugin.store.remaining(main.User("aiocqhttp", "1", ""), None) == (0, 0)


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
    assert names == {"漂流瓶帮助", "扔漂流瓶", "捡漂流瓶", "我的漂流瓶", "剩余漂流瓶"}
    assert all(f"/{name}" in text for name in names - {"漂流瓶帮助"})


async def test_help_is_editable(make):
    text = await run(make().bottle_help, Event())
    assert text.startswith("🍾 漂流瓶帮助菜单\n/扔漂流瓶") and "最多 9 张" in text and "最大 100 MB" in text
    assert text.endswith("漂流瓶在所有群之间漂，捡到的可能来自别的群") and "{" not in text
    custom = make(help_text="{prefix}捡漂流瓶 {未知} {0} {sea}", group_isolation=True)
    assert await run(custom.bottle_help, Event()) == "/捡漂流瓶 {未知} {0} 漂流瓶只在本群里漂"
    assert await run(make(help_text=" \n").bottle_help, Event()) == text


def test_config_hints_have_no_full_stop():
    schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
    for item in schema.values():
        assert_no_full_stop(item["description"])
        assert_no_full_stop(item["hint"])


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
    web._staged = {token: (item, at - 4000) for token, (item, at) in web._staged.items()}
    await web.upload(Upload("c.bin", b"x"))
    assert len(files(plugin)) == 1
    # 上限调小以前的瓶子，内容没动时照样能改别的
    old = plugin.store.add(
        main.User("aiocqhttp", "1", "小明"), main.Place("aiocqhttp:1", "1"), "一二三四五六", False, []
    )
    await web.save({"id": old, "content": "一二三四五六", "sender_name": "新名字"}, "root")
    await refused(web.save({"id": old, "content": "一二三四五六七"}, "root"), "最多 5 字")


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


async def test_data_survives_reload(make):
    first = make()
    await throw(first, "你好")
    (first.folder.root / "leftover.part").write_bytes(b"x")
    await first.terminate()
    second = make()
    assert second.store.get(1).content == "你好"
    assert files(second) == []
