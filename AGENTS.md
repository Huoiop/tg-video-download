# AGENTS.md

本文件面向自动化编码代理（Claude Code / Copilot / Cursor 等），说明本项目如何运行、如何修改、有哪些约定。

## 项目概览

Telegram 频道视频自动下载脚本：扫码登录 Telegram 后，按频道 + 标签筛选最近的视频消息，提取集数并以 `{集数}.mp4` 命名下载到本地目录，最多 8 个并发下载。支持断点续传式的去重（已下载消息与已存在文件都会跳过），运行结束后可通过 AstrBot OpenAPI 向指定会话推送运行报告。

两个脚本：

| 文件 | 职责 |
| --- | --- |
| `login.py` | 一次性扫码登录，把会话写入 `session_string.txt`（StringSession）和 `tv_downloader.session`；`--session N` 可创建多进程下载用的额外会话 `session_string_N.txt`；代理策略与 `app.py` 一致 |
| `fast_crypto.py` | 启动时对比 cryptg 与 OpenSSL 的 AES-IGE 吞吐，自动选择更快的实现；没有 AES-NI 的 CPU 上 cryptg 可能只有个位数 MB/s |
| `bench_aes.py` | 独立的 AES-IGE 基准测试；打印 CPU/指令集/OpenSSL 版本，并对比 cryptg、OpenSSL、libssl ctypes、pure Python 的吞吐与校验结果 |
| `app.py` | 主程序：读取配置 → 检查/启动代理 → 检索频道 → 匹配视频 → 并发下载 |

## 环境与依赖

- Python 3.10+（当前开发环境为 Windows 11 + Python 3.14.2）
- 依赖见 `requirements.txt`：`Telethon`、`python-socks`、`qrcode`、`cryptg`
- `python-socks` 是**必需**的：Telethon 1.46 通过它实现代理；未安装时代理参数会被静默忽略
- `cryptg` 强烈建议安装：它是 Telethon 的 C 加速 AES 实现。缺失时 Telethon 会退化到纯 Python/libssl ctypes 路径，下载速度会被单核 CPU 卡在 1~2 MB/s（表现为 python 进程 CPU 接近 100%，mihomo 很低）
- `fast_crypto.py` 在启动时用 512KB 数据分别跑 cryptg 与 OpenSSL `AES_ige_encrypt`，校验结果一致且 OpenSSL 快 5% 以上时替换 `AES.decrypt_ige/encrypt_ige`。没有 AES-NI 的 CPU 上 cryptg 可能只有 ~9 MB/s，而 OpenSSL 通常更快；有 AES-NI 的 CPU 上会保留 cryptg
- 需要可用的 SOCKS5 代理（默认 `127.0.0.1:7890`，如 FlClash / Clash / mihomo）

```powershell
pip install -r requirements.txt
```

## 常用命令

```powershell
python login.py                 # 首次登录 / 更换账号（扫码，支持两步验证）
python login.py --session 2     # 创建多进程下载用的第 2 个独立会话
python app.py                   # 日常抓取并下载
python app.py --notify-test     # 只发一条 AstrBot 测试通知，不下载
python -m py_compile app.py login.py   # 提交前的语法自检
```

注意：`app.py` 会真实下载大文件，**自动化检查时不要直接运行**，除非明确需要。可用下面的假客户端方式验证下载调度逻辑。

## 配置：`.env`

所有配置从项目根目录 `.env` 读取（`get_config()` / `get_login_config()`）。

| 键 | 说明 | 默认值 |
| --- | --- | --- |
| `API_ID` | Telegram API ID（正整数，必填） | 无 |
| `API_HASH` | Telegram API Hash（32 位 hex，必填） | 无 |
| `CHANNEL_URL` | 频道链接 / `@username` / `-100...` | `https://t.me/tengxun4k` |
| `REQUIRED_TAGS` | 必须**同时包含**的标签，逗号/空格分隔；通知中的剧名取其第一个标签去掉 `#` | `#两京十五日,#4k` |
| `SCAN_LIMIT` | 按第一个标签做服务端检索时最多取多少条消息（不再限制“最近多少条”） | `100` |
| `MAX_EPISODE` | 可选的最大集数（正整数）；填了则只下载集数 `<=` 该值的视频，超出部分跳过，留空不限制。未识别到集数的记录不受影响 | 空（不限制） |
| `SAVE_DIR` | 视频保存目录 | `/Huoiop/downloads/两京十五日` |
| `PROXY_TYPE` | 代理类型：`socks5` 或 `http` | `socks5` |
| `PROXY_HOST` | 代理地址 | `127.0.0.1` |
| `PROXY_PORT` | 代理端口（注意 mihomo 的 7890 常为 HTTP、7891 为 SOCKS、7893 为 mixed） | `7890` |
| `DOWNLOAD_WORKERS` | 下载子进程数（1=单进程）；>1 时每个进程必须使用独立会话，先运行 `login.py --session 2` 生成 `session_string_2.txt`，否则自动回退单进程 | `1` |
| `NOTIFY_URL` | AstrBot 地址（OpenAPI） | 空（跳过通知） |
| `NOTIFY_TOKEN` | AstrBot OpenAPI Key（`abk_...`） | 空（跳过通知） |
| `NOTIFY_UMO` | 推送目标会话 UMO，如 `aiocqhttp:FriendMessage:123456789` | 空（跳过通知） |

## 运行流程（`app.py`）

1. `main()` 调用 `configure_console_encoding()`，把 Windows 控制台与标准流切换为 UTF-8（避免中文乱码）。
2. `ensure_proxy()`：
   - **Linux**：先探测 `PROXY_HOST:PROXY_PORT`。已有代理在监听则直接复用，不重复启动；没有才执行 `MIHOMO_START_CMD` 启动。无论是否复用了已有代理，脚本结束时都会执行 `pkill -x mihomo` 关闭**所有** mihomo 进程（按需求刻意为之，注意与 systemd 等托管方式可能冲突）。
   - **非 Linux**：不执行任何启停命令，只检测 `PROXY_HOST:PROXY_PORT` 是否可用，不可用则报错要求手动启动代理。
   - 探测会按 `PROXY_TYPE` 走 SOCKS5 握手或 HTTP CONNECT，真实连通 Telegram DC `149.154.167.51:443`，最多等待 `PROXY_READY_TIMEOUT`（60s）；只有探测成功才算代理就绪。失败时会输出具体阶段/原因（TCP 连接、握手、CONNECT 返回码/HTTP 状态），Linux 下还会附带 `/var/log/mihomo.log` 末尾 40 行。
   - Telethon 的连接超时使用 `TELEGRAM_CONNECT_TIMEOUT`（30s），覆盖“连代理 + 握手 + 代理连目标”的全过程。
3. `collect_matches()` 通过配置的代理（`PROXY_TYPE` 决定 SOCKS5/HTTP）建立 Telethon 客户端，调用 `iter_messages(entity, search=REQUIRED_TAGS[0])` 用 Telegram 服务端标签搜索（等价于客户端点击 `#标签`）在**整个频道历史**中检索含第一个标签的消息，最多取 `SCAN_LIMIT` 条（`messages.Search`，不是只扫最近消息）；检索完成后该客户端即关闭。
4. 过滤条件：消息文本同时包含所有 `REQUIRED_TAGS`，且消息带视频（`msg.video` 或视频类文档）。
5. `extract_episode()` 从正文/文件名提取集数，支持阿拉伯数字（`第5集`、`EP5`、`5.mp4`、`【05】`）和中文数字（`第十六集`、`第二十一集`、`第一百零一集`，含「第十六集16」这类带阿拉伯数字回显的标题）；中文数字由 `chinese_to_int()` 转换。按消息时间从旧到新排序，写入 `matched_videos.json`。
6. 下载阶段：
   - `prepare_pending_records()` 先过滤超过 `MAX_EPISODE` 的记录（仅对有集数且集数大于上限的记录生效；未识别集数的不受影响），再过滤已下载消息、已存在且完整的文件、重复目标，剩余记录按轮转分给 N 个下载进程。上限只在下载阶段生效，`matched_videos.json` 仍记录全部匹配结果。
   - `DOWNLOAD_WORKERS > 1` 时，`select_worker_sessions()` 用 `available_sessions()` 收集 `session_string.txt`、`session_string_2.txt`…，**每个子进程必须使用不同的会话文件**（同一 auth key 并发会被 Telegram 拒绝 CDN 授权导入，甚至触发 `AUTH_KEY_DUPLICATED` 使会话失效）。可用独立会话不足 2 个时自动回退单进程。相同内容的会话文件会被去重并忽略。
   - 满足条件时 `run_worker_pool()` 用 `multiprocessing` 的 **spawn** 启动 N 个子进程；每个子进程用自己的 StringSession 建立 TelegramClient/TCP 连接，按消息 ID 重新拉取自己负责的消息，再调用 `download_matched_records(..., persist=False)`。worker 按 `WORKER_START_STAGGER`（8s）错峰启动，降低并发 `ImportAuthorization` 冲突概率。
   - 每个文件失败后重试 `DOWNLOAD_ATTEMPTS`（2）次，间隔 `DOWNLOAD_RETRY_DELAY`（10s）；最终失败会删除未完成文件。
   - 单进程（默认）由 `download_in_process()` 新建客户端下载。
   - 每个进程内 `asyncio.Semaphore(MAX_CONCURRENT_DOWNLOADS)` 限制并发数（当前 8）；同一目标文件名共用一把 `asyncio.Lock`。
   - 跳过条件：目标文件（或同集数的其他扩展名）已存在且大小不小于 Telegram 报告的文件大小，或消息 ID 已在 `downloaded_ids.json`。小于预期大小的文件视为未完成，会重新下载；下载失败会删除未完成文件，避免下次被误判为已完成。
   - 子进程不写 `downloaded_ids.json`，由父进程在所有进程结束后统一落盘；单条失败只记录日志，不中断其他任务。
7. 目标文件名：能提取到集数时为 `{集数}.mp4`，否则沿用原始文件名。
8. 运行结束（成功或失败）后，`main()` 调用 `send_notification()` 向 AstrBot 的 `POST /api/v1/im/messages` 推送通知；旧版本兼容回退到 `/api/v1/im/message`。通知失败只打印日志，不影响主流程，也不会改变退出码。局域网请求强制不走系统代理。
   - 成功模板：标题有新增时为 `【电视剧已更新】`，无新增时为 `【电视剧暂无更新】`；正文为 时间 / 剧名 / 新增（剧名取 `REQUIRED_TAGS` 第一个标签去掉 `#`；集数从本次实际下载的文件名提取，如 `18、19、20集`；无新增时为 `无`），有失败时追加 `下载失败：...`
   - 无论是否有新集数，每次运行结束都会发送通知
   - 失败模板：`【电视剧更新失败】` + 时间 / 剧名 / 错误

## 修改入口

| 需求 | 位置 |
| --- | --- |
| 调整并发数 | `app.py` 的 `MAX_CONCURRENT_DOWNLOADS`（当前 8；触发 FloodWait 时建议调小） |
| 调整下载进程数 | `.env` 的 `DOWNLOAD_WORKERS`（上限 8；多进程必须使用 `session_string.txt`） |
| 调整代理行为 | `app.py` 与 `login.py` 的 `ensure_proxy` / `start_mihomo` / `stop_mihomo`（两处实现保持一致） |
| 调整代理就绪判定 | `PROXY_READY_TIMEOUT` / `PROXY_PROBE_TIMEOUT` / `PROXY_PROBE_TARGET` / `TELEGRAM_CONNECT_TIMEOUT`（两个脚本各一份） |
| 调整标签/频道/目录 | 修改 `.env`，不要硬编码进代码 |
| 调整集数识别规则 | `app.py` 的 `extract_episode()` 正则；中文数字转换见 `chinese_to_int()` |
| 调整视频识别 | `app.py` 的 `extract_video_info()` |
| 调整跳过/去重规则 | `app.py` 的 `episode_exists_in_dir()` 与 `download_matched_records()` |
| 调整通知内容 | `app.py` 的 `build_report_message()` |
| 调整通知请求 | `app.py` 的 `send_notification()`（路径常量 `NOTIFY_PATHS`、超时 `NOTIFY_TIMEOUT`） |
| 控制台编码 | `app.py` / `login.py` 的 `configure_console_encoding()` |

## 约定

- 代码风格：2 空格缩进；注释与用户可见输出保留中文。
- `REQUIRED_TAGS` 的第一个标签用于服务端检索（整个频道历史）；建议把最具区分度的标签（如剧名）放在第一位，避免宽泛标签（如 `#4k`）占满 `SCAN_LIMIT`。
- 不要提交或外传敏感文件：`.env`、`session_string.txt`、`*.session`（等同于账号凭证）。
- `NOTIFY_TOKEN` 是 AstrBot OpenAPI Key，同样属于敏感信息；只从 `.env` 读取，不要硬编码或打印完整值。
- `downloaded_ids.json`、`matched_videos.json` 是运行状态文件，删除 `downloaded_ids.json` 会导致已下载内容被重新检查/下载。
- 不要同时运行多个 `app.py` 实例，避免重复下载与记录文件竞争。
- Linux 下 mihomo 的相关路径（`/Huoiop/mihomo`、`/var/log/mihomo.log`）是硬编码的，换机器部署时需同步修改。
- Windows 下必须先自行启动代理，脚本不会调用 `bash`/`pkill`，只检测并使用 `PROXY_HOST:PROXY_PORT`。
- Linux 下脚本结束时会执行 `pkill -x mihomo`，关闭所有 mihomo 进程（包括非本脚本启动的）；若 mihomo 由 systemd 托管需自行评估影响。
- `login.py` 与 `app.py` 各有一套相同的代理辅助函数（`ensure_proxy` 等），修改其中一处时需同步另一处。
- 部署时 `fast_crypto.py` 必须与两个脚本放在同一目录；缺失时脚本会打印提示并跳过 OpenSSL 加速。
- **绝对不要**让多个客户端/进程并发使用同一个 session（同一个 `session_string*.txt` 或 `.session`）。Telegram 会拒绝 CDN 授权导入（`ImportAuthorizationRequest` → `AuthBytesInvalidError`），并可能触发 `AUTH_KEY_DUPLICATED` 导致会话失效。多进程下载必须为每个进程准备独立会话。
- 主会话为 `session_string.txt`，额外会话为 `session_string_2.txt`、`session_string_3.txt`…，通过 `login.py --session N` 创建。
- 修改代理实现时通过 `PROXY_TYPE_NAMES` 映射到 `python-socks` 的 `ProxyType`（`socks5`/`http`），不要回退到 PySocks。

## 代理排障（Linux）

若启动后提示 `代理无法连通 Telegram` 或 `Proxy connection timed out`，在服务器上依次排查：

```bash
tail -n 50 /var/log/mihomo.log
ss -ltnp | grep 7890
ps aux | grep -i mihomo
curl -v --socks5-hostname 127.0.0.1:7890 -m 15 https://api.telegram.org
```

重点检查：mihomo 订阅/节点是否可用、配置中的 `mixed-port` 是否为 7890、规则是否把 Telegram 流量指向了不可用节点。代码只能保证“等代理真正可用再连接”，无法修复节点本身不通的问题。

## 验证方式

项目暂无自动化测试。改动后至少执行：

```powershell
python -m py_compile app.py login.py
```

排查下载速度瓶颈（不联网、不需要登录）：

```powershell
python bench_aes.py
# 自动找不到 libcrypto 时可手动指定
python bench_aes.py --libcrypto /usr/lib/x86_64-linux-gnu/libcrypto.so.3
```

验证通知配置（需先填好 `NOTIFY_TOKEN` 与 `NOTIFY_UMO`）：

```powershell
python app.py --notify-test
```

验证会话与代理可用（不下载文件）：

```powershell
python -c "import asyncio, app; from python_socks import ProxyType; cfg=app.get_config(); app.ensure_proxy(cfg['proxy_host'], cfg['proxy_port']); print('proxy ok')"
```

验证并发/去重调度逻辑时，使用假客户端替换 `client.download_media`，把 `app.DOWNLOADED_FILE` 指向临时目录，调用 `app.download_matched_records(...)`，断言最大并发不超过 `MAX_CONCURRENT_DOWNLOADS`、重复目标只下载一次。
