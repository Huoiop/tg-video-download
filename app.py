import asyncio
import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

try:
  from python_socks import ProxyType  # pip install python-socks
except ImportError:
  raise SystemExit("缺少依赖 python-socks，请先执行: pip install python-socks")

from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.tl.types import MessageMediaDocument

BASE_DIR = Path(__file__).resolve().parent
ENV_FILE = BASE_DIR / ".env"
SESSION_FILE = str(BASE_DIR / "tv_downloader")
STRING_SESSION_PATH = BASE_DIR / "session_string.txt"
DOWNLOADED_FILE = BASE_DIR / "downloaded_ids.json"
MATCHED_JSON_PATH = BASE_DIR / "matched_videos.json"

MIHOMO_START_CMD = "nohup mihomo -d /Huoiop/mihomo > /var/log/mihomo.log 2>&1 &"
MIHOMO_STOP_CMD = "pkill -x mihomo"
PROXY_TYPE_NAMES = {"socks5": ProxyType.SOCKS5, "http": ProxyType.HTTP}
PORT_WAIT_TIMEOUT = 20.0
MAX_CONCURRENT_DOWNLOADS = 8
DOWNLOAD_ATTEMPTS = 2
DOWNLOAD_RETRY_DELAY = 10.0
WORKER_START_STAGGER = 8.0
# 代理就绪：不仅端口监听，还要能真正 CONNECT 到 Telegram
PROXY_READY_TIMEOUT = 60.0
PROXY_PROBE_TIMEOUT = 10.0
PROXY_PROBE_TARGET = ("149.154.167.51", 443)
# Telethon 连接（含 SOCKS5 握手）超时，默认 10 秒对刚启动的 mihomo 偏短
TELEGRAM_CONNECT_TIMEOUT = 30


def configure_console_encoding() -> None:
  """Windows 控制台切换到 UTF-8，避免中文输出乱码"""
  if sys.platform == "win32":
    try:
      import ctypes

      ctypes.windll.kernel32.SetConsoleOutputCP(65001)
      ctypes.windll.kernel32.SetConsoleCP(65001)
    except Exception:
      pass
  for stream_name in ("stdout", "stderr", "stdin"):
    stream = getattr(sys, stream_name, None)
    try:
      stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
      pass


def warn_if_no_cryptg() -> None:
  """缺少 cryptg 时提醒：Telethon 会退化到很慢的加密实现。"""
  try:
    from telethon.crypto import aes
  except Exception:
    return
  if not aes.cryptg:
    print(
        "[提示] 未安装 cryptg，Telethon 将使用较慢的加密实现，"
        "下载速度可能被 CPU 限制。安装: python -m pip install cryptg"
    )


def load_env_file(env_path: Path = ENV_FILE) -> dict[str, str]:
  """读取 .env 文件中的 KEY=VALUE 配置并注入 os.environ"""
  values: dict[str, str] = {}
  if env_path.exists():
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
      line = raw_line.strip()
      if not line or line.startswith("#") or "=" not in line:
        continue
      key, val = line.split("=", 1)
      key = key.strip()
      val = val.strip()
      if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
        val = val[1:-1]
      values[key] = val
      os.environ.setdefault(key, val)
  return values


def parse_channel_target(channel_url: str):
  """支持 https://t.me/xxx、t.me/xxx、@xxx 或 -100... 频道 ID"""
  s = channel_url.strip()
  if s.startswith("https://") or s.startswith("http://"):
    s = re.sub(
        r"^https?://(www\.)?(t\.me|telegram\.me|telegram\.dog)/", "", s
    )
    s = s.lstrip("/").split("?")[0].split("/")[0]
  elif s.startswith("t.me/"):
    s = s[len("t.me/") :].lstrip("/").split("?")[0].split("/")[0]

  if re.fullmatch(r"-?\d+", s):
    return int(s)
  if s and not s.startswith("@"):
    return f"@{s}"
  return s


def get_config() -> dict:
  load_env_file()

  raw_api_id = os.environ.get("API_ID", "").strip()
  raw_api_hash = os.environ.get("API_HASH", "").strip()
  channel_url = os.environ.get("CHANNEL_URL", "https://t.me/tengxun4k").strip()
  raw_tags = os.environ.get("REQUIRED_TAGS", "#两京十五日,#4k").strip()
  save_dir = Path(
      os.environ.get("SAVE_DIR", "/Huoiop/downloads/两京十五日").strip()
  )
  raw_limit = os.environ.get("SCAN_LIMIT", "100").strip()
  raw_max_episode = os.environ.get("MAX_EPISODE", "").strip()
  proxy_type = (
      os.environ.get("PROXY_TYPE", "socks5").strip().lower() or "socks5"
  )
  proxy_host = os.environ.get("PROXY_HOST", "127.0.0.1").strip()
  raw_proxy_port = os.environ.get("PROXY_PORT", "7890").strip()
  raw_workers = os.environ.get("DOWNLOAD_WORKERS", "1").strip()
  notify_url = os.environ.get("NOTIFY_URL", "").strip()
  notify_token = os.environ.get("NOTIFY_TOKEN", "").strip()
  notify_umo = os.environ.get("NOTIFY_UMO", "").strip()

  if not raw_api_id.isdigit() or int(raw_api_id) <= 0:
    raise ValueError("请在 .env 中配置有效的正整数 API_ID")
  if not re.fullmatch(r"[0-9a-fA-F]{32}", raw_api_hash):
    raise ValueError("请在 .env 中配置有效的 32 位十六进制 API_HASH")
  if not channel_url:
    raise ValueError("请在 .env 中配置 CHANNEL_URL")

  tags = [t.strip() for t in re.split(r"[,，;\s]+", raw_tags) if t.strip()]
  if not tags:
    raise ValueError("请在 .env 中配置 REQUIRED_TAGS")

  # 通知中显示的剧名：取第一个标签去掉 # 前缀
  drama_name = tags[0].lstrip("#＃").strip()

  scan_limit = (
      int(raw_limit) if raw_limit.isdigit() and int(raw_limit) > 0 else 100
  )
  max_episode = None
  if raw_max_episode:
    if not raw_max_episode.isdigit() or int(raw_max_episode) <= 0:
      raise ValueError("MAX_EPISODE 必须是正整数（留空表示不限制）")
    max_episode = int(raw_max_episode)
  proxy_port = (
      int(raw_proxy_port)
      if raw_proxy_port.isdigit() and int(raw_proxy_port) > 0
      else 7890
  )
  if proxy_type not in PROXY_TYPE_NAMES:
    raise ValueError("PROXY_TYPE 仅支持 socks5 或 http")
  download_workers = (
      int(raw_workers)
      if raw_workers.isdigit() and int(raw_workers) > 0
      else 1
  )
  download_workers = min(download_workers, 8)

  return {
      "api_id": int(raw_api_id),
      "api_hash": raw_api_hash,
      "channel_url": channel_url,
      "channel_target": parse_channel_target(channel_url),
      "required_tags": tags,
      "drama_name": drama_name,
      "save_dir": save_dir,
      "scan_limit": scan_limit,
      "max_episode": max_episode,
      "proxy_type": proxy_type,
      "proxy_host": proxy_host,
      "proxy_port": proxy_port,
      "download_workers": download_workers,
      "notify_url": notify_url,
      "notify_token": notify_token,
      "notify_umo": notify_umo,
  }


CN_DIGITS = {
    "零": 0,
    "〇": 0,
    "一": 1,
    "二": 2,
    "两": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
}
CN_UNITS = {"十": 10, "百": 100, "千": 1000}


def chinese_to_int(text: str) -> int | None:
  """把中文数字转成整数，支持「十六」「二十一」「一百零一」「一〇六」。"""
  if not text:
    return None
  if all(ch in CN_DIGITS for ch in text):
    # 没有单位时按逐位拼接：一〇六 → 106
    return int("".join(str(CN_DIGITS[ch]) for ch in text))
  total = 0
  current = 0
  for ch in text:
    if ch in CN_DIGITS:
      current = CN_DIGITS[ch]
    elif ch in CN_UNITS:
      unit = CN_UNITS[ch]
      # 「十二」「十六」省略了开头的「一」
      if current == 0:
        current = 1
      total += current * unit
      current = 0
    else:
      return None
  return total + current


def extract_episode(text: str | None, file_name: str | None = None) -> int | None:
  """从消息正文或文件名中提取集数（整数），支持阿拉伯数字与中文数字。"""
  candidates = [text or "", file_name or ""]
  patterns = [
      r"第\s*(?:0*([1-9]\d*)|([零〇一二两三四五六七八九十百千]+))\s*[集话期話]",
      r"\b[eE][pP]?\s*0*([1-9]\d*)\b",
      r"(?:^|[\s_\-【\[])0*([1-9]\d*)(?:[\s_\-\]】]|\.mp4|\.mkv|\.avi|\.mov|\.ts)",
  ]
  for src in candidates:
    for pat in patterns:
      m = re.search(pat, src, flags=re.IGNORECASE)
      if not m:
        continue
      raw = next((g for g in m.groups() if g is not None), None)
      if raw is None:
        continue
      if raw.isdigit():
        return int(raw)
      value = chinese_to_int(raw)
      if value is not None and value > 0:
        return value
  return None


def extract_video_info(msg) -> dict | None:
  if msg.video:
    size = getattr(msg.video, "size", 0) or 0
    orig_name = None
    for attr in getattr(msg.video, "attributes", []) or []:
      if getattr(attr, "file_name", None):
        orig_name = attr.file_name
        break
    return {
        "orig_file_name": orig_name or f"video_{msg.id}.mp4",
        "size_bytes": size,
    }

  if isinstance(msg.media, MessageMediaDocument) and msg.document:
    doc = msg.document
    mime = (doc.mime_type or "").lower()
    orig_name = None
    for attr in doc.attributes or []:
      if getattr(attr, "file_name", None):
        orig_name = attr.file_name
        break
    ext_ok = bool(
        orig_name
        and orig_name.lower().endswith(
            (".mp4", ".mkv", ".avi", ".mov", ".ts", ".m4v", ".webm")
        )
    )
    if mime.startswith("video/") or ext_ok:
      return {
          "orig_file_name": orig_name or f"doc_{msg.id}.mkv",
          "size_bytes": getattr(doc, "size", 0) or 0,
      }
  return None


def format_size(num_bytes: int) -> str:
  if not num_bytes:
    return "未知大小"
  if num_bytes < 1024:
    return f"{num_bytes} B"
  kb = num_bytes / 1024
  if kb < 1024:
    return f"{kb:.1f} KB"
  mb = kb / 1024
  if mb < 1024:
    return f"{mb:.1f} MB"
  return f"{mb / 1024:.2f} GB"


def build_client(
    cfg: dict, proxy=None, session_string_path: Path | None = None
) -> TelegramClient:
  path = Path(session_string_path) if session_string_path else STRING_SESSION_PATH
  if path.exists():
    s = path.read_text(encoding="utf-8").strip()
    if s:
      return TelegramClient(
          StringSession(s),
          cfg["api_id"],
          cfg["api_hash"],
          proxy=proxy,
          timeout=TELEGRAM_CONNECT_TIMEOUT,
      )
  if session_string_path is not None:
    raise FileNotFoundError(f"会话文件不存在或为空: {path}")
  return TelegramClient(
      SESSION_FILE,
      cfg["api_id"],
      cfg["api_hash"],
      proxy=proxy,
      timeout=TELEGRAM_CONNECT_TIMEOUT,
  )


def available_sessions() -> list[Path]:
  """返回可用的 StringSession 文件：主会话 + session_string_2.txt、3...

  相同内容的会话会被去重，避免误把同一个 auth key 并行使用。
  """
  candidates = [STRING_SESSION_PATH]
  index = 2
  while True:
    path = BASE_DIR / f"session_string_{index}.txt"
    if not path.exists():
      break
    candidates.append(path)
    index += 1

  paths: list[Path] = []
  seen: set[str] = set()
  for path in candidates:
    try:
      content = path.read_text(encoding="utf-8").strip()
    except OSError:
      continue
    if not content:
      continue
    if content in seen:
      print(f"[下载] 忽略重复的会话文件: {path.name}（与已有会话相同）")
      continue
    seen.add(content)
    paths.append(path)
  return paths


def load_downloaded_ids() -> set[int]:
  if DOWNLOADED_FILE.exists():
    return set(json.loads(DOWNLOADED_FILE.read_text(encoding="utf-8")))
  return set()


def save_downloaded_ids(ids: set[int]) -> None:
  DOWNLOADED_FILE.write_text(
      json.dumps(sorted(ids), ensure_ascii=False, indent=2), encoding="utf-8"
  )


def wait_for_port(host: str, port: int, timeout: float = 20.0) -> bool:
  deadline = time.monotonic() + timeout
  while time.monotonic() < deadline:
    try:
      with socket.create_connection((host, port), timeout=1.0):
        return True
    except OSError:
      time.sleep(0.3)
  return False


def _recv_exact(sock: socket.socket, size: int) -> bytes | None:
  chunks = bytearray()
  while len(chunks) < size:
    chunk = sock.recv(size - len(chunks))
    if not chunk:
      return None
    chunks.extend(chunk)
  return bytes(chunks)


SOCKS5_REPLY_ERRORS = {
    1: "general SOCKS server failure",
    2: "connection not allowed by ruleset",
    3: "network unreachable",
    4: "host unreachable",
    5: "connection refused",
    6: "TTL expired",
    7: "command not supported",
    8: "address type not supported",
}


def socks5_probe(
    host: str,
    port: int,
    target_host: str = PROXY_PROBE_TARGET[0],
    target_port: int = PROXY_PROBE_TARGET[1],
    timeout: float = PROXY_PROBE_TIMEOUT,
) -> tuple[bool, str]:
  """通过 SOCKS5 实际 CONNECT 一次目标地址，返回 (是否成功, 失败原因)。"""
  try:
    with socket.create_connection((host, port), timeout=timeout) as sock:
      sock.settimeout(timeout)
      sock.sendall(b"\x05\x01\x00")
      greeting = _recv_exact(sock, 2)
      if greeting is None:
        return False, "SOCKS5 握手无响应"
      if greeting != b"\x05\x00":
        return (
            False,
            f"SOCKS5 握手响应异常 {greeting!r}"
            "（可能不是 SOCKS5 端口，或代理要求用户名/密码认证）",
        )

      req = (
          b"\x05\x01\x00\x01"
          + socket.inet_aton(target_host)
          + target_port.to_bytes(2, "big")
      )
      sock.sendall(req)
      head = _recv_exact(sock, 4)
      if head is None:
        return False, "SOCKS5 CONNECT 无响应"
      if head[0] != 5:
        return False, f"SOCKS5 响应版本异常 {head!r}"
      if head[1] != 0:
        reason = SOCKS5_REPLY_ERRORS.get(head[1], "未知错误")
        return False, f"SOCKS5 CONNECT 被拒绝（REP=0x{head[1]:02x} {reason}）"

      atyp = head[3]
      if atyp == 1:
        rest = _recv_exact(sock, 4 + 2)
      elif atyp == 4:
        rest = _recv_exact(sock, 16 + 2)
      elif atyp == 3:
        length = _recv_exact(sock, 1)
        rest = _recv_exact(sock, length[0] + 2) if length else None
      else:
        rest = None
      if rest is None:
        return False, "SOCKS5 响应地址不完整"
      return True, "OK"
  except socket.timeout:
    return False, f"SOCKS5 探测超时（{timeout:.0f}s）"
  except OSError as exc:
    return False, f"连接代理 {host}:{port} 失败: {exc}"
  except ValueError as exc:
    return False, f"探测参数错误: {exc}"


def http_probe(
    host: str,
    port: int,
    target_host: str = PROXY_PROBE_TARGET[0],
    target_port: int = PROXY_PROBE_TARGET[1],
    timeout: float = PROXY_PROBE_TIMEOUT,
) -> tuple[bool, str]:
  """通过 HTTP CONNECT 实际连接目标地址，返回 (是否成功, 失败原因)。"""
  try:
    with socket.create_connection((host, port), timeout=timeout) as sock:
      sock.settimeout(timeout)
      target = f"{target_host}:{target_port}"
      request = (
          f"CONNECT {target} HTTP/1.1\r\n"
          f"Host: {target}\r\n"
          "Proxy-Connection: keep-alive\r\n\r\n"
      ).encode("ascii")
      sock.sendall(request)
      data = b""
      while b"\r\n" not in data and len(data) < 4096:
        chunk = sock.recv(1024)
        if not chunk:
          break
        data += chunk
      if not data:
        return False, "HTTP 代理无响应"
      status = data.split(b"\r\n", 1)[0].decode("latin-1", "replace")
      parts = status.split()
      if len(parts) >= 2 and parts[1] == "200":
        return True, "OK"
      if len(parts) >= 2 and parts[1] == "407":
        return False, "HTTP 代理要求认证（407），暂不支持用户名/密码"
      return False, f"HTTP CONNECT 被拒绝: {status}"
  except socket.timeout:
    return False, f"HTTP 代理探测超时（{timeout:.0f}s）"
  except OSError as exc:
    return False, f"连接代理 {host}:{port} 失败: {exc}"


def proxy_probe(
    proxy_type: str,
    host: str,
    port: int,
    target_host: str = PROXY_PROBE_TARGET[0],
    target_port: int = PROXY_PROBE_TARGET[1],
    timeout: float = PROXY_PROBE_TIMEOUT,
) -> tuple[bool, str]:
  if proxy_type == "http":
    return http_probe(host, port, target_host, target_port, timeout)
  return socks5_probe(host, port, target_host, target_port, timeout)


def wait_for_proxy_ready(
    proxy_type: str,
    host: str,
    port: int,
    timeout: float = PROXY_READY_TIMEOUT,
) -> tuple[bool, str]:
  """等待代理真正可用（能连通 Telegram），返回 (是否成功, 最后一次失败原因)。"""
  deadline = time.monotonic() + timeout
  notice_printed = False
  last_detail = "未完成探测"
  while time.monotonic() < deadline:
    ok, detail = proxy_probe(proxy_type, host, port)
    if ok:
      return True, "OK"
    last_detail = detail
    if not notice_printed:
      print("[代理] 端口已监听，正在等待代理连通 Telegram ...")
      notice_printed = True
    time.sleep(1.5)
  return False, last_detail


def mihomo_log_tail(lines: int = 40) -> str:
  try:
    text = Path("/var/log/mihomo.log").read_text(
        encoding="utf-8", errors="replace"
    )
    return "\n".join(text.splitlines()[-lines:])
  except Exception:
    return ""


def start_mihomo(proxy_type: str, host: str, port: int) -> None:
  print(f"[代理] 启动 mihomo: {MIHOMO_START_CMD}")
  subprocess.run(["bash", "-lc", MIHOMO_START_CMD], check=True)
  if not wait_for_port(host, port, timeout=PORT_WAIT_TIMEOUT):
    tail = mihomo_log_tail()
    log_detail = f"\n--- /var/log/mihomo.log 末尾 ---\n{tail}" if tail else ""
    raise RuntimeError(
        f"mihomo 启动后 {host}:{port} 未就绪，请检查端口是否被占用。{log_detail}"
    )
  print(f"[代理] mihomo 端口已就绪 ({host}:{port})")
  ready, detail = wait_for_proxy_ready(proxy_type, host, port)
  if not ready:
    tail = mihomo_log_tail()
    log_detail = f"\n--- /var/log/mihomo.log 末尾 ---\n{tail}" if tail else ""
    raise RuntimeError(
        f"mihomo 已监听 {host}:{port}，但代理无法连通 Telegram：{detail}。"
        f"请检查节点/订阅/规则是否正常。{log_detail}"
    )
  print(f"[代理] mihomo 可用 ({host}:{port})")


def stop_mihomo() -> None:
  """关闭所有 mihomo 进程（Linux），无论是否由本脚本启动。"""
  if not sys.platform.startswith("linux"):
    return
  print(f"[代理] 关闭所有 mihomo 进程: {MIHOMO_STOP_CMD}")
  subprocess.run(["bash", "-lc", MIHOMO_STOP_CMD], check=False)


def ensure_proxy(proxy_type: str, host: str, port: int) -> None:
  """确保代理可用。

  Linux 上优先复用已在监听的代理；没有时才启动 mihomo。
  """
  if sys.platform.startswith("linux"):
    if wait_for_port(host, port, timeout=1.0):
      print(
          f"[代理] 检测到 {host}:{port} 已有代理在监听，复用现有代理"
          "（结束时将统一关闭 mihomo）"
      )
      ready, detail = wait_for_proxy_ready(proxy_type, host, port)
      if not ready:
        raise RuntimeError(
            f"已有代理 {host}:{port} 无法连通 Telegram：{detail}。"
            "请检查该代理的节点/规则，或调整 .env 的 PROXY_TYPE/PROXY_PORT"
        )
      print(f"[代理] 已就绪，使用现有代理 ({host}:{port})")
      return
    start_mihomo(proxy_type, host, port)
    return

  print(f"[代理] 非 Linux 环境，跳过 mihomo 启停，直接检查 {host}:{port} ...")
  if not wait_for_port(host, port, timeout=PORT_WAIT_TIMEOUT):
    raise RuntimeError(
        f"代理 {host}:{port} 不可用，请先手动启动代理（如 Clash/FlClash）后重试"
    )
  ready, detail = wait_for_proxy_ready(proxy_type, host, port)
  if not ready:
    raise RuntimeError(
        f"代理 {host}:{port} 无法连通 Telegram：{detail}。"
        "请检查代理节点/规则后重试"
    )
  print(f"[代理] 已就绪，使用现有代理 ({host}:{port})")


def make_progress_callback(file_label: str):
  last_pct = [-1]

  def callback(current: int, total: int):
    if total and total > 0:
      pct = int(current * 100 / total)
      if pct >= last_pct[0] + 10 or current == total:
        last_pct[0] = pct
        print(f"    [{file_label}] 进度: {pct}%")

  return callback


def episode_exists_in_dir(
    save_dir: Path,
    episode: int | None,
    target_path: Path,
    expected_size: int | None = None,
) -> bool:
  """检查目录中是否已有完整文件；小于预期大小的视为未完成，需要重下。"""
  candidates = [target_path]
  if episode is not None:
    # 兼容可能存在的同集数其他常见视频扩展名
    for ext in (".mp4", ".mkv", ".avi", ".mov", ".ts", ".m4v", ".webm"):
      candidate = save_dir / f"{episode}{ext}"
      if candidate != target_path:
        candidates.append(candidate)

  for path in candidates:
    if not path.exists():
      continue
    if expected_size and path.stat().st_size < expected_size:
      print(
          f"[提示] {path.name} 大小 {format_size(path.stat().st_size)}"
          f" 小于预期 {format_size(expected_size)}，视为未完成，将重新下载。"
      )
      continue
    return True
  return False


def remove_partial_file(path: Path) -> None:
  """下载失败后清理未完成的文件，避免下次被误判为已完成。"""
  try:
    if path.exists():
      path.unlink()
      print(f"[清理] 已删除未完成的文件: {path.name}")
  except OSError as exc:
    print(f"[清理] 删除未完成文件失败 {path.name}: {exc}")


async def collect_matches(cfg: dict) -> list[dict]:
  """检索频道并生成匹配记录。"""
  save_dir: Path = cfg["save_dir"]
  save_dir.mkdir(parents=True, exist_ok=True)
  tags_lower = [t.lower() for t in cfg["required_tags"]]
  proxy = (
      PROXY_TYPE_NAMES[cfg["proxy_type"]],
      cfg["proxy_host"],
      cfg["proxy_port"],
  )
  matched_records: list[dict] = []

  # 用 Telegram 服务端标签搜索（等价于客户端点击 #标签），检索整个频道历史。
  # 目标消息必须同时包含所有标签，因此按第一个标签搜索不会漏；其余标签仍本地过滤。
  search_tag = cfg["required_tags"][0]

  async with build_client(cfg, proxy=proxy) as client:
    entity = await client.get_entity(cfg["channel_target"])
    print(
        f"[检索] 频道: {cfg['channel_url']} | 标签:"
        f" {' & '.join(cfg['required_tags'])}"
        f" | 按 {search_tag} 服务端检索最多 {cfg['scan_limit']} 条"
    )

    raw_matches = []
    async for msg in client.iter_messages(
        entity, limit=cfg["scan_limit"], search=search_tag
    ):
      text = msg.message or ""
      text_lower = text.lower()
      if not all(tag in text_lower for tag in tags_lower):
        continue
      info = extract_video_info(msg)
      if not info:
        continue
      episode = extract_episode(text, info["orig_file_name"])
      raw_matches.append((msg, info, episode))

    raw_matches.reverse()

    for idx, (msg, info, episode) in enumerate(raw_matches, start=1):
      caption_one_line = " ".join((msg.message or "").split())
      target_name = (
          f"{episode}.mp4" if episode is not None else info["orig_file_name"]
      )
      matched_records.append(
          {
              "index": idx,
              "message_id": msg.id,
              "date": (
                  msg.date.astimezone().strftime("%Y-%m-%d %H:%M:%S")
                  if msg.date
                  else ""
              ),
              "episode": episode,
              "file_name": target_name,
              "orig_file_name": info["orig_file_name"],
              "size_bytes": info["size_bytes"],
              "size_human": format_size(info["size_bytes"]),
              "caption": caption_one_line,
          }
      )

  MATCHED_JSON_PATH.write_text(
      json.dumps(matched_records, ensure_ascii=False, indent=2),
      encoding="utf-8",
  )
  print(f"[检索] 共匹配 {len(matched_records)} 条，已写入 {MATCHED_JSON_PATH}")
  return matched_records


def prepare_pending_records(
    matched_records: list[dict],
    save_dir: Path,
    downloaded_ids: set[int],
    max_episode: int | None = None,
) -> tuple[list[dict], int]:
  """过滤已下载/已存在/重复目标/超过集数上限，返回待下载记录和跳过数量。"""
  pending: list[dict] = []
  skipped = 0
  capped_episodes: list[int] = []
  seen_targets: set[str] = set()

  for rec in matched_records:
    msg_id = rec["message_id"]
    episode = rec["episode"]
    target_name = rec["file_name"]
    target_path = save_dir / target_name

    if (
        max_episode is not None
        and episode is not None
        and episode > max_episode
    ):
      # 超过上限的集数不下载；未识别到集数的记录不受上限影响
      capped_episodes.append(episode)
      skipped += 1
      continue

    if msg_id in downloaded_ids:
      print(f"[跳过] 消息 ID {msg_id} ({target_name}) 已在下载记录中，跳过。")
      skipped += 1
      continue

    if episode_exists_in_dir(
        save_dir, episode, target_path, rec.get("size_bytes")
    ):
      ep_label = f"第 {episode} 集" if episode is not None else target_name
      print(
          f"[跳过] 目录 {save_dir} 已包含 {ep_label} ({target_name})，跳过下载。"
      )
      downloaded_ids.add(msg_id)
      skipped += 1
      continue

    if target_name in seen_targets:
      print(f"[跳过] 目标文件重复 ({target_name})，本轮只下载一次。")
      skipped += 1
      continue

    seen_targets.add(target_name)
    pending.append(rec)

  if capped_episodes:
    episodes_text = "、".join(str(ep) for ep in sorted(set(capped_episodes)))
    print(
        f"[跳过] 集数超过上限 MAX_EPISODE={max_episode}，不下载：{episodes_text}"
    )

  return pending, skipped


def worker_config(cfg: dict, session_path: Path, index: int = 0) -> dict:
  """提取子进程需要的最小配置（可被 multiprocessing 序列化）。"""
  return {
      "api_id": cfg["api_id"],
      "api_hash": cfg["api_hash"],
      "channel_target": cfg["channel_target"],
      "save_dir": str(cfg["save_dir"]),
      "proxy_type": cfg["proxy_type"],
      "proxy_host": cfg["proxy_host"],
      "proxy_port": cfg["proxy_port"],
      "session_path": str(session_path),
      "start_delay": index * WORKER_START_STAGGER,
  }


async def download_in_process(
    cfg: dict, records: list[dict], downloaded_ids: set[int]
) -> dict:
  proxy = (
      PROXY_TYPE_NAMES[cfg["proxy_type"]],
      cfg["proxy_host"],
      cfg["proxy_port"],
  )
  async with build_client(cfg, proxy=proxy) as client:
    entity = await client.get_entity(cfg["channel_target"])
    messages = await client.get_messages(
        entity, ids=[rec["message_id"] for rec in records]
    )
    msg_map = {msg.id: msg for msg in messages if msg}
    return await download_matched_records(
        client,
        records,
        msg_map,
        Path(cfg["save_dir"]),
        downloaded_ids,
    )


async def _worker_download(worker_cfg: dict, records: list[dict]) -> dict:
  proxy = (
      PROXY_TYPE_NAMES[worker_cfg["proxy_type"]],
      worker_cfg["proxy_host"],
      worker_cfg["proxy_port"],
  )
  async with build_client(
      worker_cfg,
      proxy=proxy,
      session_string_path=Path(worker_cfg["session_path"]),
  ) as client:
    entity = await client.get_entity(worker_cfg["channel_target"])
    messages = await client.get_messages(
        entity, ids=[rec["message_id"] for rec in records]
    )
    msg_map = {msg.id: msg for msg in messages if msg}
    return await download_matched_records(
        client,
        records,
        msg_map,
        Path(worker_cfg["save_dir"]),
        set(),
        persist=False,
    )


def worker_entry(worker_cfg: dict, records: list[dict]) -> dict:
  """下载子进程入口：独立连接 Telegram，只下载分配到的记录。"""
  configure_console_encoding()
  try:
    from fast_crypto import install_fast_ige
  except ImportError:
    pass
  else:
    install_fast_ige(verbose=False)

  delay = float(worker_cfg.get("start_delay", 0))
  if delay > 0:
    print(f"[工作进程] 等待 {delay:.0f} 秒后开始，避免并发授权导入冲突")
    time.sleep(delay)

  try:
    return asyncio.run(_worker_download(worker_cfg, records))
  except Exception as exc:
    pid = os.getpid()
    print(f"[工作进程 {pid}] 失败: {exc}")
    return {
        "downloaded": [],
        "skipped": 0,
        "failed": [{"file": f"worker-{pid}", "error": str(exc)}],
    }


def partition_records(records: list[dict], count: int) -> list[list[dict]]:
  chunks: list[list[dict]] = [[] for _ in range(count)]
  for index, rec in enumerate(records):
    chunks[index % count].append(rec)
  return [chunk for chunk in chunks if chunk]


def run_worker_pool(
    cfg: dict, records: list[dict], sessions: list[Path]
) -> list[dict]:
  import multiprocessing

  chunks = partition_records(records, len(sessions))
  print(
      f"[下载] 启动 {len(chunks)} 个下载进程（各自使用独立会话），"
      f"每进程最多 {MAX_CONCURRENT_DOWNLOADS} 个并发任务"
  )
  jobs = [
      (worker_config(cfg, session, index), chunk)
      for index, (session, chunk) in enumerate(zip(sessions, chunks))
  ]
  ctx = multiprocessing.get_context("spawn")
  with ctx.Pool(processes=len(jobs)) as pool:
    return pool.starmap(worker_entry, jobs)


def select_worker_sessions(cfg: dict, pending_count: int) -> list[Path]:
  """多进程下载需要多个独立会话，否则回退单进程。"""
  configured = max(1, int(cfg.get("download_workers", 1)))
  if configured <= 1:
    return []

  sessions = available_sessions()
  if len(sessions) < 2:
    print(
        "[下载] DOWNLOAD_WORKERS > 1 需要至少两个独立会话。"
        "请先运行 `python login.py --session 2` 生成 session_string_2.txt；"
        "本次回退为单进程下载。"
    )
    return []

  count = min(configured, len(sessions), pending_count)
  if count < 2:
    return []
  return sessions[:count]


async def run_daily_task(cfg: dict) -> dict:
  save_dir: Path = cfg["save_dir"]
  save_dir.mkdir(parents=True, exist_ok=True)
  downloaded_ids = load_downloaded_ids()

  matched_records = await collect_matches(cfg)
  report = {
      "matched": len(matched_records),
      "skipped": 0,
      "downloaded": [],
      "failed": [],
  }
  if not matched_records:
    print("[下载] 无符合条件的视频。")
    return report

  pending, skipped = prepare_pending_records(
      matched_records, save_dir, downloaded_ids, cfg.get("max_episode")
  )
  report["skipped"] = skipped
  save_downloaded_ids(downloaded_ids)

  if not pending:
    print("[下载] 没有需要下载的新文件。")
    return report

  sessions = select_worker_sessions(cfg, len(pending))

  if sessions:
    results = run_worker_pool(cfg, pending, sessions)
    downloaded_names: set[str] = set()
    for result in results:
      if not isinstance(result, dict):
        report["failed"].append({"file": "worker", "error": str(result)})
        continue
      report["skipped"] += result.get("skipped", 0)
      report["failed"].extend(result.get("failed", []))
      for name in result.get("downloaded", []):
        downloaded_names.add(name)
        report["downloaded"].append(name)

    # 子进程不写 downloaded_ids.json，由父进程统一落盘
    for rec in pending:
      if rec["file_name"] in downloaded_names:
        downloaded_ids.add(rec["message_id"])
    save_downloaded_ids(downloaded_ids)
  else:
    stats = await download_in_process(cfg, pending, downloaded_ids)
    report.update(stats)

  order = {rec["file_name"]: rec.get("index", 0) for rec in matched_records}
  report["downloaded"].sort(key=lambda name: order.get(name, 0))
  report["failed"].sort(key=lambda item: order.get(item.get("file"), 0))
  return report


async def download_matched_records(
    client,
    matched_records: list[dict],
    msg_map: dict[int, object],
    save_dir: Path,
    downloaded_ids: set[int],
    persist: bool = True,
) -> dict:
  """并发下载匹配记录，最多 MAX_CONCURRENT_DOWNLOADS 个同时进行。

  persist=False 时只更新传入的内存集合，不写 downloaded_ids.json（供子进程使用）。
  返回本次下载统计：downloaded（文件名列表）、skipped（数量）、failed（明细）。
  """
  semaphore = asyncio.Semaphore(MAX_CONCURRENT_DOWNLOADS)
  path_locks: dict[str, asyncio.Lock] = {}
  state_lock = asyncio.Lock()
  stats = {"downloaded": [], "skipped": 0, "failed": []}
  order = {rec["file_name"]: rec.get("index", 0) for rec in matched_records}

  async def mark_downloaded(msg_id: int) -> None:
    # 下载记录落盘串行化，避免并发写坏 JSON
    async with state_lock:
      downloaded_ids.add(msg_id)
      if persist:
        save_downloaded_ids(downloaded_ids)

  async def download_one(rec: dict) -> None:
    msg_id = rec["message_id"]
    episode = rec["episode"]
    target_name = rec["file_name"]
    target_path = save_dir / target_name

    if msg_id in downloaded_ids:
      print(
          f"[跳过] 消息 ID {msg_id} ({target_name}) 已在下载记录中，跳过。"
      )
      stats["skipped"] += 1
      return

    # 同一目标文件共用一把锁，避免重复消息并发写同一个文件
    path_lock = path_locks.setdefault(str(target_path), asyncio.Lock())
    async with path_lock:
      # 每次运行先检查存放目录中是否已有完整文件（大小不足视为未完成）
      if episode_exists_in_dir(
          save_dir, episode, target_path, rec.get("size_bytes")
      ):
        ep_label = f"第 {episode} 集" if episode is not None else target_name
        print(
            f"[跳过] 目录 {save_dir} 已包含 {ep_label} ({target_name})，跳过下载。"
        )
        stats["skipped"] += 1
        await mark_downloaded(msg_id)
        return

      if msg_id in downloaded_ids:
        stats["skipped"] += 1
        return

      msg = msg_map.get(msg_id)
      if not msg:
        stats["skipped"] += 1
        return

      async with semaphore:
        print(
            f"[下载] 第 {episode if episode is not None else '?'} 集 ->"
            f" {target_path} ({rec['size_human']})..."
        )
        saved = None
        last_error: Exception | None = None
        for attempt in range(1, DOWNLOAD_ATTEMPTS + 1):
          try:
            saved = await client.download_media(
                msg,
                file=str(target_path),
                progress_callback=make_progress_callback(target_name),
            )
            last_error = None
            break
          except Exception as exc:
            # 单个任务失败/触发限制时不影响其他任务
            last_error = exc
            remove_partial_file(target_path)
            if attempt < DOWNLOAD_ATTEMPTS:
              print(
                  f"[重试] {target_name} 第 {attempt} 次失败: {exc}，"
                  f"{DOWNLOAD_RETRY_DELAY:.0f} 秒后重试..."
              )
              await asyncio.sleep(DOWNLOAD_RETRY_DELAY)

        if last_error is not None:
          print(f"[失败] 下载出错 {target_name}: {last_error}")
          stats["failed"].append(
              {"file": target_name, "error": str(last_error)}
          )
          return

      if saved:
        saved_path = Path(saved)
        if episode is not None and saved_path != target_path and saved_path.exists():
          saved_path.rename(target_path)
          saved = str(target_path)
        print(f"[完成] 已保存 -> {saved}")
        stats["downloaded"].append(target_name)
        await mark_downloaded(msg_id)
      else:
        print(f"[失败] 下载未成功: {target_name}")
        remove_partial_file(target_path)
        stats["failed"].append({"file": target_name, "error": "下载未成功"})

  print(
      f"[下载] 共 {len(matched_records)} 条待处理，最多"
      f" {MAX_CONCURRENT_DOWNLOADS} 个并发下载"
  )
  await asyncio.gather(*(download_one(rec) for rec in matched_records))

  # 并发完成的顺序不固定，按消息顺序整理回报
  stats["downloaded"].sort(key=lambda name: order.get(name, 0))
  stats["failed"].sort(key=lambda item: order.get(item["file"], 0))
  return stats


NOTIFY_TIMEOUT = 10.0
# 新版 AstrBot 为复数路径，单数路径用于兼容旧版本
NOTIFY_PATHS = ("/api/v1/im/messages", "/api/v1/im/message")


def send_notification(cfg: dict, text: str) -> bool:
  """通过 AstrBot OpenAPI 主动推送消息，失败只记录日志、不影响主流程。"""
  base = (cfg.get("notify_url") or "").rstrip("/")
  token = cfg.get("notify_token") or ""
  umo = cfg.get("notify_umo") or ""
  if not (base and token and umo):
    print("[通知] 未配置 NOTIFY_URL / NOTIFY_TOKEN / NOTIFY_UMO，跳过通知。")
    return False

  payload = json.dumps(
      {"umo": umo, "message": text}, ensure_ascii=False
  ).encode("utf-8")
  headers = {
      "Content-Type": "application/json; charset=utf-8",
      "Authorization": f"Bearer {token}",
  }
  # 局域网请求不应走系统代理
  opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

  for path in NOTIFY_PATHS:
    req = urllib.request.Request(
        base + path, data=payload, headers=headers, method="POST"
    )
    try:
      with opener.open(req, timeout=NOTIFY_TIMEOUT) as resp:
        body = resp.read().decode("utf-8", "replace")
      print(f"[通知] 已发送 ({path}) {body[:200]}")
      return True
    except urllib.error.HTTPError as exc:
      detail = exc.read().decode("utf-8", "replace")
      if exc.code == 404:
        continue  # 尝试旧版单数路径
      print(f"[通知] 发送失败 HTTP {exc.code}: {detail[:300]}")
      return False
    except Exception as exc:
      print(f"[通知] 发送失败: {exc}")
      return False

  print("[通知] 发送失败: AstrBot 接口路径均不可用")
  return False


def format_new_episodes(file_names: list[str]) -> str:
  """从本次下载的文件名中提取集数，生成“18、19、20集”这样的文本。"""
  episodes: list[int] = []
  others: list[str] = []
  for name in file_names:
    episode = extract_episode(None, name)
    if episode is None:
      others.append(name)
    elif episode not in episodes:
      episodes.append(episode)

  episodes.sort()
  if episodes:
    result = "、".join(str(ep) for ep in episodes) + "集"
  else:
    result = "无"
  if others:
    result += "；其他：" + "、".join(others[:10])
  return result


def build_report_message(
    cfg: dict, report: dict | None, error: str | None = None
) -> str:
  now = time.strftime("%Y-%m-%d %H:%M:%S")
  drama_name = cfg.get("drama_name") or ""

  if error:
    return "\n".join(
        [
            "【电视剧更新失败】",
            f"时间：{now}",
            f"剧名：{drama_name}",
            f"错误：{error[:300]}",
        ]
    )

  report = report or {"matched": 0, "skipped": 0, "downloaded": [], "failed": []}
  title = "【电视剧已更新】" if report["downloaded"] else "【电视剧暂无更新】"
  lines = [
      title,
      f"时间：{now}",
      f"剧名：{drama_name}",
      f"新增：{format_new_episodes(report['downloaded'])}",
  ]
  if report["failed"]:
    failed = "、".join(item["file"] for item in report["failed"][:10])
    lines.append(f"下载失败：{failed}")
  return "\n".join(lines)


def main() -> None:
  configure_console_encoding()
  warn_if_no_cryptg()
  try:
    from fast_crypto import install_fast_ige
  except ImportError:
    print("[加密] fast_crypto.py 未找到，跳过 OpenSSL 加速")
  else:
    install_fast_ige()
  cfg = get_config()

  if "--notify-test" in sys.argv[1:]:
    sample = {
        "matched": 3,
        "skipped": 0,
        "downloaded": ["18.mp4", "19.mp4", "20.mp4"],
        "failed": [],
    }
    ok = send_notification(cfg, build_report_message(cfg, sample))
    print("[通知] 测试消息发送成功" if ok else "[通知] 测试消息发送失败")
    return

  report = None
  error = None
  try:
    ensure_proxy(cfg["proxy_type"], cfg["proxy_host"], cfg["proxy_port"])
    report = asyncio.run(run_daily_task(cfg))
  except (Exception, KeyboardInterrupt) as exc:
    error = f"{type(exc).__name__}: {exc}"
    raise
  finally:
    send_notification(cfg, build_report_message(cfg, report, error))
    stop_mihomo()


if __name__ == "__main__":
  main()