"""Shared ACM protocol and TLS helpers from aisf_ws_trace_probe.py."""
import base64
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import ssl
import tempfile
from urllib.parse import urlsplit
import uuid


CATEGORIES = {
    "1": "CLOUD_PHONE", "2": "PHY_PHONE", "3": "COMPUTING_HOST",
    "4": "CLOUD_PAD", "5": "DX_PHY_PHONE",
}


def read_object(path):
    value = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(value, dict):
        raise ValueError(f"{path.name} 须为 JSON 对象")
    return value


def json_text(data, *, pretty=False):
    return json.dumps(data, ensure_ascii=False, allow_nan=False,
                      indent=2 if pretty else None,
                      separators=None if pretty else (",", ":"))


def header_value(value, name, limit=256):
    if not isinstance(value, str) or not re.fullmatch(rf"[!-~]{{1,{limit}}}", value):
        raise ValueError(f"{name} 须为非空 ASCII 可见字符，最多 {limit} 字符")
    return value


def endpoint(value, schemes, label):
    if not value:
        raise ValueError(f"请提供 {label}")
    parsed = urlsplit(value)
    if (parsed.scheme not in schemes or not parsed.hostname or parsed.username
            or parsed.password or parsed.fragment or any(c.isspace() for c in value)):
        raise ValueError(f"{label} 须为有效的 {' / '.join(schemes)} URL")
    return parsed


def new_protocol_id():
    return secrets.token_hex(24) + uuid.uuid4().hex


def envelope_header(identity, device_uuid, message_type, receiver, session_id=""):
    return {
        **identity, "UUID": device_uuid, "DeviceUUID": device_uuid,
        "EventTimeStamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "ClientExField": "", "ClientSessionId": session_id, "TaskID": "",
        "TeamEnvironmentID": "", "SeqNum": new_protocol_id(),
        "MessageType": message_type, "Receiver": receiver,
    }


def read_pin(pin):
    if not pin:
        return None
    pin = pin.replace(":", "").strip()
    try:
        digest = bytes.fromhex(pin) if re.fullmatch(r"[0-9a-fA-F]{64}", pin) else base64.b64decode(pin, validate=True)
    except ValueError:
        raise ValueError("证书 SHA-256 须为十六进制或 Base64") from None
    if len(digest) != 32:
        raise ValueError("证书 SHA-256 须解码为 32 字节")
    return digest


class TLSConfigError(ValueError):
    """A TLS configuration error safe to display to the operator."""


def uses_pem(directory: Path) -> bool:
    """A partially installed PEM bundle must never fall back to an older P12 identity."""
    names = ("ca.pem", "tls.pem", "tls.key")
    missing = [name for name in names if not (directory / name).is_file()]
    if len(missing) == len(names):
        return False
    if missing:
        raise TLSConfigError("PEM 证书配置不完整，缺少 " + "、".join(missing))
    return True


def _pem_password(directory):
    password = os.environ.get("AISF_TLS_KEY_PASSWORD")
    if not password:
        try:
            password = (directory / "tls-key.pwd").read_text(encoding="utf-8-sig").strip()
        except FileNotFoundError:
            password = None
        except (OSError, UnicodeError):
            raise TLSConfigError("无法读取 PEM 私钥口令文件 tls-key.pwd") from None
    if not password:
        raise TLSConfigError("tls.key 已加密，请配置 AISF_TLS_KEY_PASSWORD 或 tls-key.pwd")
    return password


def load_p12(context, directory):
    try:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.serialization import pkcs12
    except ImportError:
        raise ValueError("读取 tls.p12 需要安装 cryptography") from None
    p12_password = os.environ.get("AISF_P12_PASSWORD")
    if p12_password is None:
        password_file = directory / "tls-key.pwd"
        p12_password = password_file.read_text(encoding="utf-8-sig").strip()
    key, cert, chain = pkcs12.load_key_and_certificates(
        (directory / "tls.p12").read_bytes(), p12_password.encode("utf-8"))
    if key is None or cert is None:
        raise ValueError("tls.p12 缺少客户端证书或私钥")
    password = secrets.token_urlsafe(24).encode("ascii")
    with tempfile.TemporaryDirectory(prefix="aisf-tls-") as folder:
        cert_file, key_file = Path(folder) / "cert.pem", Path(folder) / "key.pem"
        cert_file.write_bytes(b"".join(item.public_bytes(serialization.Encoding.PEM)
                                       for item in (cert, *(chain or []))))
        key_file.write_bytes(key.private_bytes(serialization.Encoding.PEM,
                                                serialization.PrivateFormat.PKCS8,
                                                serialization.BestAvailableEncryption(password)))
        context.load_cert_chain(cert_file, key_file, password=password)


def tls_context(directory, pin):
    pem = uses_pem(directory)
    ca = "ca.pem" if pem else "ca.crt"
    try:
        context = ssl.create_default_context(cafile=str(directory / ca))
    except (OSError, ValueError):
        raise TLSConfigError(f"无法加载 {ca}，请检查网关 CA 证书") from None
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    if pin:
        # CA verification plus a mandatory certificate digest check before application traffic.
        context.check_hostname = False
    if pem:
        try:
            # Supplying a callback prevents an interactive OpenSSL password prompt.
            context.load_cert_chain(directory / "tls.pem", directory / "tls.key",
                                    password=lambda: _pem_password(directory))
        except TLSConfigError:
            raise
        except (OSError, ValueError):
            raise TLSConfigError("无法加载 tls.pem 和 tls.key，请检查证书、私钥是否匹配及口令是否正确") from None
    else:
        load_p12(context, directory)
    return context


def verify_pin(stream, pin):
    if pin and not hmac.compare_digest(hashlib.sha256(stream.getpeercert(binary_form=True)).digest(), pin):
        raise RuntimeError("TLS 服务器叶证书 SHA-256 不匹配")
