#!/usr/bin/env python3
"""测量本机各种 AES-IGE 实现的吞吐，用于定位 Telethon 下载速度瓶颈。

用法：
  python3.13 bench_aes.py
  python3.13 bench_aes.py --libcrypto /usr/lib/x86_64-linux-gnu/libcrypto.so.3

只做 CPU 加解密基准，不联网、不下载、不需要 Telegram 登录。
"""
import argparse
import ctypes
import importlib.metadata
import os
import platform
import sys
import time


def collect_cpu_info():
  model = ""
  flags = set()
  try:
    with open("/proc/cpuinfo", "r", encoding="utf-8", errors="replace") as fh:
      for line in fh:
        if not model and line.startswith("model name"):
          model = line.split(":", 1)[1].strip()
        elif not flags and line.startswith("flags"):
          flags = set(line.split(":", 1)[1].split())
  except OSError:
    pass
  return model, flags


def package_version(name: str) -> str:
  try:
    return importlib.metadata.version(name)
  except Exception:
    return "未安装"


def load_fast_crypto(path: str | None):
  import fast_crypto

  if path:
    fast_crypto._LIBCRYPTO = ctypes.CDLL(path)
  return fast_crypto


def openssl_version(lib) -> str:
  if lib is None:
    return "不可用"
  try:
    lib.OpenSSL_version.argtypes = [ctypes.c_int]
    lib.OpenSSL_version.restype = ctypes.c_char_p
    raw = lib.OpenSSL_version(0)
    return raw.decode("utf-8", "replace") if raw else "未知"
  except Exception:
    return "未知"


def bench(fn, data: bytes, key: bytes, iv: bytes, rounds: int):
  # 预热，排除首次调用开销
  fn(data[:16], key, iv)
  start = time.perf_counter()
  result = None
  for _ in range(rounds):
    result = fn(data, key, iv)
  elapsed = time.perf_counter() - start
  rate = (len(data) * rounds) / elapsed / (1024 * 1024)
  return rate, elapsed, result


def make_pure_python(fast_crypto_module):
  from telethon.crypto import aes

  libssl = aes.libssl

  def pure_decrypt(data: bytes, key: bytes, iv: bytes) -> bytes:
    saved_cryptg = aes.cryptg
    saved_dec = libssl.decrypt_ige
    saved_enc = libssl.encrypt_ige
    aes.cryptg = None
    libssl.decrypt_ige = None
    libssl.encrypt_ige = None
    try:
      return aes.AES.decrypt_ige(data, key, iv)
    finally:
      aes.cryptg = saved_cryptg
      libssl.decrypt_ige = saved_dec
      libssl.encrypt_ige = saved_enc

  return pure_decrypt


def main() -> None:
  parser = argparse.ArgumentParser(description="AES-IGE 实现基准测试")
  parser.add_argument(
      "--libcrypto",
      help="手动指定 libcrypto 路径（默认自动查找）",
  )
  args = parser.parse_args()

  fc = load_fast_crypto(args.libcrypto)

  from telethon.crypto import aes

  try:
    import cryptg
  except ImportError:
    cryptg = None

  libssl = aes.libssl
  model, flags = collect_cpu_info()
  print("=" * 64)
  print(f"系统: {platform.platform()}")
  print(f"Python: {sys.version.split()[0]}")
  print(f"CPU: {model or '未知'} | 核心数: {os.cpu_count()}")
  aes_ni = "aes" in flags
  print(f"AES-NI: {'有' if aes_ni else '无'}")
  relevant = sorted(
      flags
      & {"aes", "avx", "avx2", "avx512f", "ssse3", "sse4_2", "pclmulqdq"}
  )
  print(f"相关指令集: {' '.join(relevant) if relevant else '未找到'}")
  print(f"cryptg: {package_version('cryptg')} (已加载: {cryptg is not None})")
  print(f"OpenSSL: {openssl_version(fc._LIBCRYPTO)}")
  print("=" * 64)

  if cryptg is None and fc._LIBCRYPTO is None and libssl.decrypt_ige is None:
    print("[错误] 没有任何可用的 AES 实现，无法测试。")
    return

  key = os.urandom(32)
  iv = os.urandom(32)
  ref_sample = os.urandom(4096)

  if cryptg is not None:
    reference = cryptg.decrypt_ige
  elif fc._LIBCRYPTO is not None:
    reference = fc.openssl_decrypt_ige
  else:
    reference = aes.AES.decrypt_ige

  expected_sample = reference(ref_sample, key, iv)

  impls = []
  if fc._LIBCRYPTO is not None:
    impls.append(
        ("OpenSSL AES_ige_encrypt (fast_crypto)", fc.openssl_decrypt_ige, 4 << 20, 3)
    )
  if cryptg is not None:
    impls.append(("cryptg (C 扩展)", cryptg.decrypt_ige, 4 << 20, 3))
  impls.append(("Telethon 当前 AES 路径", aes.AES.decrypt_ige, 1 << 20, 2))
  if libssl.decrypt_ige is not None:
    impls.append(
        (
            "Telethon libssl ctypes（旧回退）",
            libssl.decrypt_ige,
            256 << 10,
            1,
        )
    )
  impls.append(("pure Python pyaes", make_pure_python(fc), 128 << 10, 1))

  print(f"{'实现':<38} {'吞吐':>12} {'耗时':>10} {'校验':>6}")
  print("-" * 72)
  results = []
  for label, fn, size, rounds in impls:
    data = os.urandom(size)
    expected = reference(data, key, iv)
    try:
      rate, elapsed, result = bench(fn, data, key, iv, rounds)
      ok = "OK" if result == expected else "FAIL"
    except Exception as exc:
      print(f"{label:<38} {'ERROR':>12} {str(exc)[:20]:>10}")
      continue
    results.append((label, rate, ok))
    print(f"{label:<38} {rate:>9.1f} MB/s {elapsed:>9.3f}s {ok:>6}")

  print("-" * 72)
  valid = [(label, rate) for label, rate, ok in results if ok == "OK"]
  if valid:
    best_label, best_rate = max(valid, key=lambda item: item[1])
    print(f"最快可用实现: {best_label} @ {best_rate:.1f} MB/s")
    print(
        "app.py/login.py 启动时会在 cryptg 与 OpenSSL 之间自动选择更快的一个"
        "（需要 fast_crypto.py）。"
    )
  print("说明：")
  print("- 下载速度受 AES 吞吐、网络、磁盘共同限制，AES 吞吐应至少高于目标下载速度的 2 倍")
  print("- 没有 AES-NI 的 CPU 上 cryptg 可能很慢，OpenSSL 通常更快")
  print("- 若最快实现也只有 10~20 MB/s，单进程下载很难超过这个量级")
  print("- 想要进一步提速，可考虑换带 AES-NI 的机器或使用多进程下载")


if __name__ == "__main__":
  main()
