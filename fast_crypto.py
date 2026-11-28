"""为 Telethon 选择更快的 AES-IGE 实现。

Telethon 优先使用 cryptg，但在没有 AES-NI 的 CPU 上 cryptg 可能只有
个位数 MB/s（实测 8.9 MB/s），下载会被 CPU 卡死。这里直接调用 OpenSSL
的 AES_ige_encrypt，并在启动时与 cryptg 做基准对比：只有 OpenSSL
确实更快、且加解密结果校验一致时，才替换 Telethon 的 AES 实现。

Telethon 的所有加解密入口都是 AES.decrypt_ige / AES.encrypt_ige，
替换类方法即可覆盖文件下载和 MTProto 消息处理。
"""
import ctypes
import ctypes.util
import os
import time

_AES_MAXNR = 14


class _AES_KEY(ctypes.Structure):
  """与 OpenSSL 的 AES_KEY 结构体对齐。"""

  _fields_ = [
      ("rd_key", ctypes.c_uint32 * (4 * (_AES_MAXNR + 1))),
      ("rounds", ctypes.c_uint),
  ]


def _load_libcrypto():
  """加载 libcrypto，并确认 IGE 相关符号存在。"""
  candidates = []
  for name in ("crypto", "ssl"):
    path = ctypes.util.find_library(name)
    if path:
      candidates.append(path)
  # find_library 偶尔返回 None，补充常见 soname
  candidates.extend(["libcrypto.so.3", "libcrypto.so.1.1", "libcrypto.so"])

  for path in candidates:
    try:
      lib = ctypes.CDLL(path)
      lib.AES_set_encrypt_key
      lib.AES_set_decrypt_key
      lib.AES_ige_encrypt
    except (OSError, AttributeError):
      continue
    return lib
  return None


_LIBCRYPTO = _load_libcrypto()
_warned_non_aligned = False


def _warn_non_aligned(size: int) -> None:
  global _warned_non_aligned
  if not _warned_non_aligned:
    _warned_non_aligned = True
    print(
        f"[加密] 警告: 收到非 16 字节对齐的 AES-IGE 密文（{size} 字节），"
        "按完整块处理，末尾不足一块的数据将被丢弃"
    )


def _openssl_ige(data: bytes, key: bytes, iv: bytes, encrypt: bool) -> bytes:
  if _LIBCRYPTO is None:
    raise RuntimeError("libcrypto 不可用")
  if not data:
    return b""

  if len(data) % 16:
    if encrypt:
      # 与 Telethon 原生 AES.encrypt_ige 一致：不足一块用随机字节补齐
      data = data + os.urandom(16 - len(data) % 16)
    else:
      # 非对齐密文无法解出末尾不足一块的内容；按 Telethon 纯 Python
      # 回退的行为只处理完整块
      _warn_non_aligned(len(data))
      data = data[: len(data) - len(data) % 16]
      if not data:
        return b""

  aes_key = _AES_KEY()
  # 用 from_buffer_copy 一次性复制，不要用 (*data) 逐字节展开
  key_buf = (ctypes.c_ubyte * len(key)).from_buffer_copy(key)
  iv_buf = (ctypes.c_ubyte * len(iv)).from_buffer_copy(iv)
  in_buf = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
  out_buf = (ctypes.c_ubyte * len(data))()

  if encrypt:
    _LIBCRYPTO.AES_set_encrypt_key(
        key_buf, ctypes.c_int(8 * len(key)), ctypes.byref(aes_key)
    )
    enc = ctypes.c_int(1)
  else:
    _LIBCRYPTO.AES_set_decrypt_key(
        key_buf, ctypes.c_int(8 * len(key)), ctypes.byref(aes_key)
    )
    enc = ctypes.c_int(0)

  _LIBCRYPTO.AES_ige_encrypt(
      ctypes.byref(in_buf),
      ctypes.byref(out_buf),
      ctypes.c_size_t(len(data)),
      ctypes.byref(aes_key),
      ctypes.byref(iv_buf),
      enc,
  )
  return bytes(out_buf)


def openssl_decrypt_ige(cipher_text: bytes, key: bytes, iv: bytes) -> bytes:
  return _openssl_ige(cipher_text, key, iv, False)


def openssl_encrypt_ige(plain_text: bytes, key: bytes, iv: bytes) -> bytes:
  return _openssl_ige(plain_text, key, iv, True)


def _rate(fn, data: bytes, key: bytes, iv: bytes, rounds: int = 2) -> float:
  start = time.perf_counter()
  for _ in range(rounds):
    fn(data, key, iv)
  elapsed = time.perf_counter() - start
  return (len(data) * rounds) / elapsed / (1024 * 1024)


def install_fast_ige(verbose: bool = True) -> str:
  """在 OpenSSL 更快时替换 Telethon 的 AES-IGE 实现。

  返回实际使用的实现："openssl" / "cryptg" / "default" / "unavailable"。
  """
  try:
    from telethon.crypto import aes as telethon_aes
  except Exception:
    return "unavailable"

  cryptg = getattr(telethon_aes, "cryptg", None)
  if _LIBCRYPTO is None:
    if verbose and not cryptg:
      print("[加密] libcrypto 不可用，保持 Telethon 默认实现")
    return "default"

  key = os.urandom(32)
  iv = os.urandom(32)
  sample = os.urandom(4096)

  # 先用 cryptg（或当前实现）的结果做正确性校验
  try:
    if cryptg:
      expected_dec = cryptg.decrypt_ige(sample, key, iv)
      expected_enc = cryptg.encrypt_ige(sample, key, iv)
    else:
      expected_dec = telethon_aes.AES.decrypt_ige(sample, key, iv)
      expected_enc = telethon_aes.AES.encrypt_ige(sample, key, iv)

    if (
        openssl_decrypt_ige(sample, key, iv) != expected_dec
        or openssl_encrypt_ige(sample, key, iv) != expected_enc
    ):
      if verbose:
        print("[加密] OpenSSL AES-IGE 校验不一致，保持当前实现")
      return "default"
  except Exception as exc:
    if verbose:
      print(f"[加密] OpenSSL AES-IGE 校验失败: {exc}")
    return "default"

  data = os.urandom(512 * 1024)
  try:
    openssl_rate = _rate(openssl_decrypt_ige, data, key, iv)
    cryptg_rate = _rate(cryptg.decrypt_ige, data, key, iv) if cryptg else 0.0
  except Exception as exc:
    if verbose:
      print(f"[加密] AES-IGE 基准测试失败: {exc}")
    return "default"

  if openssl_rate > cryptg_rate * 1.05:
    telethon_aes.AES.decrypt_ige = staticmethod(openssl_decrypt_ige)
    telethon_aes.AES.encrypt_ige = staticmethod(openssl_encrypt_ige)
    if verbose:
      print(
          f"[加密] 使用 OpenSSL AES-IGE（{openssl_rate:.1f} MB/s，"
          f"cryptg {cryptg_rate:.1f} MB/s）"
      )
    return "openssl"

  if verbose:
    if cryptg:
      print(f"[加密] 使用 cryptg AES-IGE（{cryptg_rate:.1f} MB/s）")
    else:
      print("[加密] 保持 Telethon 默认 AES-IGE 实现")
  return "cryptg" if cryptg else "default"
