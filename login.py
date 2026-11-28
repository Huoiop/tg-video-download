import argparse
import asyncio
import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path

try:
  from python_socks import ProxyType  # pip install python-socks
except ImportError:
  raise SystemExit("缺少依赖 python-socks，请先执行: pip install python-socks")

import qrcode
from telethon import TelegramClient
from telethon.errors import SessionPasswordNeededError
from telethon.sessions import StringSession

BASE_DIR = Path(__file__).resolve().parent
ENV_FILE = BASE_DIR / ".env"
SESSION_FILE = str(BASE_DIR / "tv_downloader")
STRING_SESSION_PATH = BASE_DIR / "session_string.txt"

MIHOMO_START_CMD = "nohup mihomo -d /Huoiop/mihomo > /var/log/mihomo.log 2>&1 &"
MIHOMO_STOP_CMD = "pkill -x mihomo"
PROXY_TYPE_NAMES = {"socks5": ProxyType.SOCKS5, "http": ProxyType.HTTP}
PORT_WAIT_TIMEOUT = 20.0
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


def get_login_config() -> dict:
  load_env_file()
  raw_api_id = os.environ.get("API_ID", "").strip()
  raw_api_hash = os.environ.get("API_HASH", "").strip()
  proxy_type = (
      os.environ.get("PROXY_TYPE", "socks5").strip().lower() or "socks5"
  )
  proxy_host = os.environ.get("PROXY_HOST", "127.0.0.1").strip()
  raw_proxy_port = os.environ.get("PROXY_PORT", "7890").strip()

  while not (raw_api_id.isdigit() and int(raw_api_id) > 0):
    raw_api_id = input("请输入你的 API_ID（纯数字）: ").strip()

  while not re.fullmatch(r"[0-9a-fA-F]{32}", raw_api_hash):
    raw_api_hash = input("请输入你的 API_HASH（32位十六进制字符）: ").strip()

  proxy_port = (
      int(raw_proxy_port)
      if raw_proxy_port.isdigit() and int(raw_proxy_port) > 0
      else 7890
  )
  if proxy_type not in PROXY_TYPE_NAMES:
    raise ValueError("PROXY_TYPE 仅支持 socks5 或 http")

  return {
      "api_id": int(raw_api_id),
      "api_hash": raw_api_hash,
      "proxy_type": proxy_type,
      "proxy_host": proxy_host,
      "proxy_port": proxy_port,
  }


def get_session_paths(index: int) -> tuple[Path, str]:
  """1=主会话；2、3...=多进程下载使用的额外会话。"""
  if index <= 1:
    return STRING_SESSION_PATH, SESSION_FILE
  return (
      BASE_DIR / f"session_string_{index}.txt",
      str(BASE_DIR / f"tv_downloader_{index}"),
  )


def build_login_client(
    cfg: dict, string_session_path: Path, session_file: str
) -> TelegramClient:
  proxy = (
      PROXY_TYPE_NAMES[cfg["proxy_type"]],
      cfg["proxy_host"],
      cfg["proxy_port"],
  )
  if string_session_path.exists():
    s = string_session_path.read_text(encoding="utf-8").strip()
    if s:
      return TelegramClient(
          StringSession(s),
          cfg["api_id"],
          cfg["api_hash"],
          proxy=proxy,
          timeout=TELEGRAM_CONNECT_TIMEOUT,
      )
  return TelegramClient(
      session_file,
      cfg["api_id"],
      cfg["api_hash"],
      proxy=proxy,
      timeout=TELEGRAM_CONNECT_TIMEOUT,
  )


def wait_for_port(host: str, port: int, timeout: float = PORT_WAIT_TIMEOUT) -> bool:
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


def print_ascii_qr(url: str) -> None:
  qr = qrcode.QRCode(border=1)
  qr.add_data(url)
  qr.make(fit=True)
  print(
      "\n请使用已登录的 Telegram 客户端扫描下方二维码（设置 -> 设备 -> 关联设备）：\n"
  )
  qr.print_ascii(invert=True)
  print(f"\n若终端显示变形，可复制链接生成二维码:\n{url}\n")


def parse_session_index() -> int:
  parser = argparse.ArgumentParser(description="Telegram 扫码登录")
  parser.add_argument(
      "--session",
      type=int,
      default=1,
      help="会话编号：1=主会话；2、3...=多进程下载使用的额外会话",
  )
  args = parser.parse_args()
  if args.session < 1:
    parser.error("--session 必须 >= 1")
  return args.session


async def main(session_index: int = 1) -> None:
  configure_console_encoding()
  warn_if_no_cryptg()
  try:
    from fast_crypto import install_fast_ige
  except ImportError:
    print("[加密] fast_crypto.py 未找到，跳过 OpenSSL 加速")
  else:
    install_fast_ige()

  cfg = get_login_config()
  string_session_path, session_file = get_session_paths(session_index)
  if session_index > 1:
    print(f"[会话] 正在创建/更新第 {session_index} 个会话")
  try:
    ensure_proxy(cfg["proxy_type"], cfg["proxy_host"], cfg["proxy_port"])
    client = build_login_client(cfg, string_session_path, session_file)
    await client.connect()

    try:
      if not await client.is_user_authorized():
        qr_login = await client.qr_login()
        while True:
          print_ascii_qr(qr_login.url)
          try:
            await qr_login.wait(timeout=30)
            break
          except asyncio.TimeoutError:
            print("二维码已超时，正在重新生成...")
            await qr_login.recreate()
          except SessionPasswordNeededError:
            pwd = input("检测到两步验证，请输入两步验证密码: ").strip()
            await client.sign_in(password=pwd)
            break

      me = await client.get_me()
      print("\n登录成功！")
      print(
          f"账号: {me.first_name or ''} (@{me.username or '无用户名'}) | ID:"
          f" {me.id}"
      )

      string_session = StringSession.save(client.session)
      string_session_path.write_text(string_session, encoding="utf-8")
      print(f"已保存会话文件: {Path(session_file + '.session').resolve()}")
      print(f"已保存字符串会话: {string_session_path.resolve()}")
      if session_index > 1:
        print(
            f"第 {session_index} 个会话已就绪，"
            "可用于 DOWNLOAD_WORKERS 多进程下载"
        )
    finally:
      await client.disconnect()
  finally:
    stop_mihomo()


if __name__ == "__main__":
  asyncio.run(main(parse_session_index()))