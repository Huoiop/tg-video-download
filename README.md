# tg-video-download（Telegram 频道视频自动下载）

按频道 + 标签自动发现并下载 Telegram 频道里的视频，按集数命名（如 `18.mp4`），支持断点续传式去重、多进程并发下载和运行结果通知。

## 功能

- **服务端标签检索**：使用 Telegram 的 `messages.Search`（等价于在客户端点击 `#标签`）检索**整个频道历史**，不受“最近 N 条消息”限制
- **集数识别**：支持 `第5集`、`EP5`、`5.mp4`、`【05】`，以及中文数字 `第十六集`、`第二十一集`、`第一百零一集`（含 `第十六集16` 这类标题）
- **去重与断点续传**：已下载消息、已存在且大小达标的文件都会跳过；未完成的文件会重下
- **多进程并发**：可按进程拆分任务，每个进程使用独立会话（需额外登录会话）
- **可选最大集数**：`MAX_EPISODE` 填了之后只下载不高于该集数的视频
- **代理支持**：SOCKS5 / HTTP；Linux 下可自动启停 mihomo，Windows 下检测现有代理
- **通知**：运行结束后通过 AstrBot OpenAPI 推送结果（可选）

## 环境要求

- Python 3.10+
- 可用的 SOCKS5 / HTTP 代理（默认 `127.0.0.1:7890`）
- [可选但强烈建议] `cryptg`：缺少时下载速度会被 CPU 限制在 1~2 MB/s

```bash
pip install -r requirements.txt
```

`python-socks` 是代理功能的必需依赖；`cryptg` 是 Telethon 的 C 加速加密实现。

## 快速开始

1. 复制配置模板并填写：

   ```bash
   cp .env.example .env
   ```

2. 首次登录（扫码，支持两步验证）：

   ```bash
   python login.py
   ```

   多进程下载需要额外会话：

   ```bash
   python login.py --session 2
   ```

3. 运行：

   ```bash
   python app.py
   ```

4. 只测试通知配置（不下载）：

   ```bash
   python app.py --notify-test
   ```

## 配置（`.env`）

| 键 | 说明 | 默认值 |
| --- | --- | --- |
| `API_ID` | Telegram API ID（必填） | 无 |
| `API_HASH` | Telegram API Hash（必填） | 无 |
| `CHANNEL_URL` | 频道链接 / `@username` / `-100...` | `https://t.me/tengxun4k` |
| `REQUIRED_TAGS` | 必须同时包含的标签，逗号/空格分隔；第一个标签用于服务端检索 | `#两京十五日,#4k` |
| `SCAN_LIMIT` | 按第一个标签服务端检索时最多取多少条消息 | `100` |
| `MAX_EPISODE` | 可选最大集数；只下载 `<=` 该值的集数，留空不限制 | 空 |
| `DOWNLOAD_WORKERS` | 下载进程数（1=单进程，上限 8） | `1` |
| `SAVE_DIR` | 视频保存目录 | `./downloads`（示例） |
| `PROXY_TYPE` | 代理类型：`socks5` 或 `http` | `socks5` |
| `PROXY_HOST` | 代理地址 | `127.0.0.1` |
| `PROXY_PORT` | 代理端口 | `7890` |
| `NOTIFY_URL` | AstrBot 地址（OpenAPI） | 空（跳过通知） |
| `NOTIFY_TOKEN` | AstrBot OpenAPI Key | 空（跳过通知） |
| `NOTIFY_UMO` | 推送目标会话 UMO | 空（跳过通知） |

> 建议把最具区分度的标签（剧名）放在 `REQUIRED_TAGS` 第一位；宽泛标签（如 `#4k`）会产生大量无关检索结果并占满 `SCAN_LIMIT`。

## 多进程下载

`DOWNLOAD_WORKERS > 1` 时，每个子进程必须使用**不同的会话**：

```bash
python login.py --session 2   # 生成 session_string_2.txt
python login.py --session 3   # 如需更多进程
```

> **绝对不要**让多个进程共用同一个 session 文件。Telegram 会拒绝 CDN 授权导入，甚至触发 `AUTH_KEY_DUPLICATED` 使会话失效。可用会话不足时脚本会自动回退单进程。

## 代理

- **Windows**：请自行启动代理，脚本只检测 `PROXY_HOST:PROXY_PORT` 是否连通
- **Linux**：脚本可自动启动 mihomo（`/Huoiop/mihomo`、`/var/log/mihomo.log` 为硬编码路径，部署时需修改），并在结束时执行 `pkill -x mihomo` 关闭所有 mihomo 进程
- 代理是否可用会通过真实连接 Telegram DC 来探测，而不只是检查端口

## 项目结构

| 文件 | 说明 |
| --- | --- |
| `app.py` | 主程序：检索、匹配、并发下载、去重、通知 |
| `login.py` | 扫码登录，生成 `session_string.txt` / `tv_downloader.session` |
| `fast_crypto.py` | 启动时对比 cryptg 与 OpenSSL 的 AES-IGE 吞吐，自动选择更快的实现 |
| `bench_aes.py` | 独立的 AES-IGE 基准测试，用于排查下载速度瓶颈 |
| `AGENTS.md` | 面向自动化编码代理的项目说明（运行方式、约定、修改入口） |

运行时会生成 `matched_videos.json`、`downloaded_ids.json` 等状态文件（已在 `.gitignore` 中排除）。

## 注意事项

- `.env`、`session_string*.txt`、`*.session` 等同于账号凭证，**不要提交或外传**
- 同一时间只运行一个 `app.py` 实例，避免重复下载和状态文件竞争
- 请仅下载你有权访问和保存的内容，并遵守 Telegram 服务条款与当地法律；本项目不存储、不分发任何视频内容

## 开发

```bash
python -m py_compile app.py login.py   # 提交前语法自检
python bench_aes.py                    # 测试加密吞吐
```

更多实现细节和约定见 [AGENTS.md](AGENTS.md)。

## License

[MIT](LICENSE)
