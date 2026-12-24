# 漂流瓶

<img src="https://raw.githubusercontent.com/yiyinfaith/astrbot_plugin_drift_bottle/main/logo.png" width="96" alt="漂流瓶">

写点什么扔进海里，让别的群友随机捡到。瓶子里可以装文字、图片，也可以装视频、压缩包等任意文件。数据和附件都存在本地，不连接任何云端服务。

![管理页面](https://raw.githubusercontent.com/yiyinfaith/astrbot_plugin_drift_bottle/main/assets/preview.jpg)

## 安装

在 AstrBot 插件市场安装，或把仓库放到 `data/plugins/astrbot_plugin_drift_bottle` 后重载插件。需要 AstrBot 4.30 或更高版本，没有额外依赖。

## 指令

| 指令 | 说明 |
| --- | --- |
| `/漂流瓶帮助` | 查看玩法和指令（别名 `/漂流瓶菜单`） |
| `/扔漂流瓶 <内容>` | 扔出一个漂流瓶，可以带图片，也可以引用图片或文件 |
| `/捡漂流瓶` | 随机捡一个别人扔的漂流瓶，每个瓶子只能被捡走一次 |
| `/我的漂流瓶` | 查看自己扔出和捡到的漂流瓶；瓶子多时用 `/我的漂流瓶 第2页` 翻页 |
| `/我的漂流瓶 <编号>` | 查看其中一个的完整内容，附件会重新发一遍 |
| `/剩余漂流瓶` | 查看还有多少漂流瓶没被捡走，只显示数量 |

### 装图片和文件

- **图片**：和 `/扔漂流瓶 内容` 放在同一条消息里发，或者引用一条带图片的消息发送 `/扔漂流瓶`。
- **视频、语音、压缩包等文件**：先把文件发出来，再引用那条消息发送 `/扔漂流瓶`，后面可以加文字。
- **Discord 和 WebChat** 引用消息时，AstrBot 只能拿到文字，图片和文件要和 `/扔漂流瓶` 放在同一条消息里发。
- 自己没写文字时，会把被引用消息里的文字一起装进去。
- 内容末尾加上 ` -p`，捡到的人会被戳一戳（仅 QQ，需要协议端支持）。

扔出后的回复会写明装了几张图片、几个文件。图片和文件在扔出时就保存到本地，不受 QQ 链接过期影响。

在 QQ 群里捡到的内容太长时，文字和图片会合成一条转发消息，其他文件照常逐个发送。

## 管理页面

在插件详情页打开「漂流瓶管理」：

- 按「全部 / 还在漂 / 已捡走」查看，可以按扔出的群筛选、排序，也可以搜索内容、昵称、用户 ID、群、文件名或编号（`#12` 只找 12 号）。
- 每个瓶子显示完整内容、谁在哪个群什么时候扔的、被谁在哪里捡走、漂了多久。
- 图片直接显示，常见格式的视频和音频可以在线播放（20 MB 以内），所有附件都能下载。
- **新建**：直接在页面里扔漂流瓶，可以写内容、上传图片和任意文件、填写昵称。打开群隔离时可以选择哪个群能捡到，默认所有群都能捡到。
- **编辑**：修改内容、昵称、附件和戳一戳。
- **放回海里**：把已经捡走的瓶子放回去，让它能再次被捡到。
- **删除**：连同附件一起删掉，不能恢复。
- **批量管理**：选中多个瓶子，一起放回海里或删除。

## 插件配置

| 配置 | 默认值 | 说明 |
| --- | --- | --- |
| `group_isolation` | `false` | 群隔离。关闭时所有群和私聊共享漂流瓶；打开后只能捡到本群扔的，所有私聊算作同一片海。随时可以切换，已有的漂流瓶不受影响 |
| `max_text_length` | `5000` | 每个漂流瓶最多多少字 |
| `forward_length` | `500` | 在 QQ 群里，内容超过这个字数或 30 行时改用转发消息发送，避免刷屏，`0` 为不使用转发消息 |
| `max_images` | `9` | 每个漂流瓶最多多少张图片，`0` 为不允许装图片 |
| `max_file_size_mb` | `100` | 单个图片或文件的大小上限（MB） |
| `max_storage_mb` | `2048` | 所有附件的总空间上限（MB），满了以后只能扔文字，`0` 为不限制。已捡走的瓶子也占空间，可以在管理页面删除 |
| `help_text` | 默认帮助菜单 | `/漂流瓶帮助` 显示的内容，可以自己改写，清空后恢复默认 |

`help_text` 里可以用占位符，发送时换成实际的值：`{prefix}` 指令前缀，`{max_images}` 图片数量上限，`{max_file_size}` 单个文件大小上限（MB），`{sea}` 说明漂流瓶是所有群共享还是只在本群。

- 协议端和 AstrBot 不在同一台机器或容器里时，要在 AstrBot 配置里填好「对外可达的回调接口地址」（`callback_api_base`），否则视频和文件发不出去。
- 漂流瓶没发出去时会自动放回海里；只是附件没发出去时，可以用 `/我的漂流瓶 编号` 再取一次。
- 数据保存在 `data/plugin_data/astrbot_plugin_drift_bottle/`：`bottles.db` 是数据库，`files/` 是附件，更新插件不会丢失。

## 交流与反馈

使用问题、Bug 反馈和功能建议欢迎加群交流：

<table>
  <thead>
    <tr><th>吟枢苑✨吟窝（插件反馈群）</th></tr>
  </thead>
  <tbody>
    <tr><td align="center">群号：1059351824</td></tr>
    <tr><td align="center"><img src="https://raw.githubusercontent.com/yiyinfaith/astrbot_plugin_drift_bottle/main/assets/qq-group-chat.jpg" width="320" alt="吟枢苑插件反馈群二维码"></td></tr>
  </tbody>
</table>

## 参考与许可

基于 [Flartiny/astrbot_plugin_message_bottle](https://github.com/Flartiny/astrbot_plugin_message_bottle) 二次开发，它来自 [wuyan1003/astrbot_plugin_drift_bottle](https://github.com/wuyan1003/astrbot_plugin_drift_bottle)，感谢两位原作者。以 [AGPL-3.0](LICENSE) 许可发布。
