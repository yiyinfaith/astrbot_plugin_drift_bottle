# 拾海漂流瓶

<img src="https://raw.githubusercontent.com/yiyinfaith/astrbot_plugin_drift_bottle/main/logo.png" width="96" alt="拾海漂流瓶">

写点什么扔进海里，让别的群友随机捡到。瓶子里可以装文字、图片，也可以装视频、压缩包等任意文件。数据默认都存在本地，也可以存到自己的存储桶。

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
| `/我的漂流瓶 <编号>` | 查看其中一个的完整内容和回应，附件会重新发一遍 |
| `/回漂流瓶 <内容>` | 引用捡到的漂流瓶发送，把话带给扔它的人；对方引用收到的消息可以接着回 |
| `/剩余漂流瓶` | 查看还有多少漂流瓶没被捡走，只显示数量 |
| `/漂流瓶排行榜` | 查看谁扔得最多、谁捡得最多、哪个瓶子漂得最久（别名 `/漂流瓶排行`） |
| `/举报漂流瓶 <原因>` | 引用不合适的漂流瓶发送，交给管理员处理 |

### 装图片和文件

- **图片**：和 `/扔漂流瓶 内容` 放在同一条消息里发，或者引用一条带图片的消息发送 `/扔漂流瓶`。
- **视频、语音、压缩包等文件**：先把文件发出来，再引用那条消息发送 `/扔漂流瓶`，后面可以加文字。
- **Discord 和 WebChat** 引用消息时，AstrBot 只能拿到文字，图片和文件要和 `/扔漂流瓶` 放在同一条消息里发。
- **KOOK、Slack、钉钉、Mattermost 和企业微信** 上，AstrBot 看不到引用了哪条消息：图片和文件要和 `/扔漂流瓶` 一起发，回应和举报要写编号。
- 打开了 AstrBot 的语音转文字时，除了 QQ（OneBot），引用语音只能装进转写出来的文字。
- 自己没写文字时，会把被引用消息里的文字一起装进去。
- 内容末尾加上 ` -p`，捡到的人会被戳一戳（仅 QQ，需要协议端支持）。

### 定时漂流瓶

内容末尾加上 ` -t 3天`，瓶子 3 天后才能被捡到，适合写给未来的话和节日祝福。支持分钟、小时、天、周、个月、年，也可以写日期：` -t 2030-01-01` 或 ` -t 2030-01-01 08:00`，最多 10 年。

### 回应和通知

- 瓶子被捡走后，机器人会在扔瓶子的群里告诉扔的人（可在配置里调整）。
- `/回漂流瓶` 和 `/举报漂流瓶` 不方便引用时，可以在内容前写编号，例如 `/回漂流瓶 12 你好`；都不写就是最近捡到或收到回应的那个。
- 回应送到扔瓶子或捡瓶子的那个会话里，只能写文字，最多 500 字。对方没回时最多连发 5 条。
- 平台不支持主动发消息时（例如 QQ 官方机器人）可能送不到，对方用 `/我的漂流瓶 编号` 仍然能看到回应。

扔出后的回复会写明装了几张图片、几个文件。图片和文件在扔出时就保存到本地，不受 QQ 链接过期影响。

在 QQ 群里捡到的内容太长时，文字和图片会合成一条转发消息，其他文件照常逐个发送。

## 管理页面

在插件详情页打开「漂流瓶管理」：

- 按「全部 / 漂流中 / 已拾取 / 举报处理」查看，可以按扔出的群筛选、排序，也可以搜索内容、昵称、用户 ID、群、文件名或编号（`#12` 只找 12 号）。
- 每个瓶子显示完整内容、谁在哪个群什么时候扔的、被谁在哪里捡走、漂了多久。
- 图片直接显示，常见格式的视频和音频可以在线播放（20 MB 以内），所有附件都能下载。
- **新建**：直接在页面里扔漂流瓶，可以写内容、上传图片和任意文件、填写昵称。打开群隔离时可以选择哪个群能捡到，默认所有群都能捡到。
- **编辑**：修改内容、昵称、附件、定时和戳一戳。
- **放回海里**：把已经捡走的瓶子放回去，让它能再次被捡到。上一个人的回应和举报会清除。
- **回应**：查看双方的对话；从页面扔的瓶子，可以在页面里回应捡到的人。
- **举报**：在「举报处理」里集中处理，可以删除瓶子、忽略举报，或把人加入黑名单。
- **黑名单**：名单里的人不能扔漂流瓶，也不能回应，随时可以移出。
- **删除**：连同附件一起删掉，不能恢复。
- **批量管理**：选中多个瓶子，一起放回海里或删除。

## 插件配置

| 配置 | 默认值 | 说明 |
| --- | --- | --- |
| `group_isolation` | `false` | 群隔离。关闭时所有群和私聊共享漂流瓶；打开后只能捡到本群扔的，所有私聊算作同一片海。随时可以切换，已有的漂流瓶不受影响 |
| `daily_throws` | `10` | 每人每天最多扔几个，`0` 为不限制 |
| `daily_picks` | `10` | 每人每天最多捡几个，海里没有瓶子时不计次数，`0` 为不限制 |
| `cooldown_seconds` | `5` | 同一个人连续操作要隔多少秒，扔、捡、回应分开计算，`0` 为不限制 |
| `pick_notice` | `只在群里` | 瓶子被捡走时通知扔的人：`只在群里`、`群里和私聊`、`关闭` |
| `max_text_length` | `5000` | 每个漂流瓶最多多少字 |
| `forward_length` | `500` | 在 QQ 群里，内容超过这个字数或 30 行时改用转发消息发送，避免刷屏，`0` 为不使用转发消息 |
| `max_images` | `9` | 每个漂流瓶最多多少张图片，`0` 为不允许装图片 |
| `max_file_size_mb` | `100` | 单个图片或文件的大小上限（MB） |
| `max_storage_mb` | `2048` | 所有附件的总空间上限（MB），满了以后只能扔文字，`0` 为不限制。已捡走的瓶子也占空间，到期会自动清理 |
| `attachment_keep_days` | `30` | 漂流瓶被捡走超过这么多天后，自动删除附件，只保留文字。还在漂的和被举报的不清理，`0` 为不自动清理 |
| `junk_probability` | `0.1` | 捡漂流瓶时捞到杂物的概率，`0.1` 代表 10%，捞到也算捡了一次，`0` 为关闭 |
| `junk_messages` | 旧靴子、海草等 12 条 | 捞到杂物时随机显示的内容，可以自己增删 |
| `bucket` | 关闭 | 第三方存储桶，见下面的[说明](#第三方存储桶) |
| `help_text` | 默认帮助菜单 | `/漂流瓶帮助` 显示的内容，可以自己改写，清空后恢复默认 |

`help_text` 里可以用占位符，发送时换成实际的值：`{prefix}` 指令前缀，`{max_images}` 图片数量上限，`{max_file_size}` 单个文件大小上限（MB），`{limits}` 每天的次数限制，`{date}` 示例日期（明年元旦），`{sea}` 说明漂流瓶是所有群共享还是只在本群。

### 第三方存储桶

默认关闭，数据存在本地。在 `bucket` 里打开 `enabled` 并填好下面几项后，漂流瓶的文字、状态和附件会自动搬到存储桶，核对无误后马上删掉本地的，两边不会各留一份。插件配置始终在本地。

| 配置 | 说明 |
| --- | --- |
| `endpoint` | 接口地址，不带桶名 |
| `bucket` | 桶名，设为私有就可以 |
| `access_key` / `secret_key` | 访问密钥，建议单独创建一个只能读写这个桶的 |
| `region` | 地域，留空时从接口地址识别 |
| `prefix` | 存放目录，默认 `drift_bottle`。几个 AstrBot 共用一个桶时必须填不同的目录，否则数据会互相覆盖 |
| `addressing` | 桶名的位置，默认 `自动`。自建服务用域名访问失败时，选 `桶名在路径里` |

支持所有 S3 兼容的服务和 Azure Blob，接口地址以服务商控制台显示的为准：

| 服务 | `endpoint` | 备注 |
| --- | --- | --- |
| AWS S3 | `https://s3.us-west-2.amazonaws.com` | |
| Cloudflare R2 | `https://<账户 ID>.r2.cloudflarestorage.com` | |
| Google Cloud Storage | `https://storage.googleapis.com` | 密钥用「互操作性」里的 HMAC 密钥 |
| Azure Blob | `https://<账户名>.blob.core.windows.net` | `bucket` 填容器名，`access_key` 填存储账户名，`secret_key` 填账户密钥 |
| Backblaze B2 | `https://s3.us-west-004.backblazeb2.com` | |
| DigitalOcean Spaces | `https://nyc3.digitaloceanspaces.com` | |
| Wasabi | `https://s3.us-east-2.wasabisys.com` | |
| Oracle Cloud | `https://<命名空间>.compat.objectstorage.us-ashburn-1.oraclecloud.com` | 密钥用 Customer Secret Key |
| Supabase | `https://<项目>.supabase.co/storage/v1/s3` | 要填 `region` |
| 阿里云 OSS | `https://s3.oss-cn-hangzhou.aliyuncs.com` | |
| 腾讯云 COS | `https://cos.ap-guangzhou.myqcloud.com` | 桶名带上 APPID |
| 华为云 OBS | `https://obs.cn-north-4.myhuaweicloud.com` | |
| 火山引擎 TOS | `https://tos-s3-cn-beijing.volces.com` | |
| 七牛云 Kodo | `https://s3-cn-east-1.qiniucs.com` | |
| 百度云 BOS | `https://s3.bj.bcebos.com` | |
| MinIO 等自建服务 | `http://192.168.1.5:9000` | |

Scaleway、OVHcloud、Linode、Vultr、Hetzner、IBM Cloud、Storj、Tigris 等其他 S3 兼容服务也按同样的方式填写。

**更换存储桶**，两种方式都行，搬的时候照样能扔能捡，进度在管理页面查看：

- **直接换**：把配置改成新桶，旧桶里的数据会自动搬过去。搬完前旧桶和它的密钥要保持可用。
- **先搬回本地**：在管理页面点「搬回本地」（或关掉 `enabled`），搬完后再填新桶并打开开关。

附件如果本地和旧桶里都有，用本地的，本地没有才从旧桶下载。搬完后，在管理页面点「删除旧桶文件」，只删属于漂流瓶的；或点「保留旧桶文件」，让插件忘掉旧桶的密钥。

- 存储桶出错时照样能扔，没上传的改动和附件先留在本地，恢复后自动上传，原因显示在管理页面上。启动时连不上存储桶则暂时不能用，会自动重试。
- 从桶里取出来发送的附件会在本地停留约 10 分钟，之后自动删除。
- 换服务器或重装后，填上同一个桶和目录，就会接着用桶里的数据；本地已经有漂流瓶时不会覆盖桶里的，会提示换一个目录。
- 旧桶的连接信息记在数据目录的 `buckets.json`。旧桶彻底丢失、数据找不回来时，停用插件后删掉这个文件，可以重新开始。
- 存储桶里只有这一份数据，需要备份时请在服务商那里打开版本控制。

### 其他说明

- 协议端和 AstrBot 不在同一台机器或容器里时，要在 AstrBot 配置里填好「对外可达的回调接口地址」（`callback_api_base`），否则视频和文件发不出去。
- 漂流瓶没发出去时会自动放回海里；只是附件没发出去时，可以用 `/我的漂流瓶 编号` 再取一次。
- 数据保存在 `data/plugin_data/astrbot_plugin_drift_bottle/`：`bottles.db` 是数据库，`files/` 是附件，更新插件不会丢失。打开存储桶后，这些都在桶里。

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
