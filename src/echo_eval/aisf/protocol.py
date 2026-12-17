"""Protocol and image preparation adapted from the supplied AISF gateway tool."""
import http.client
import io
import json
import os
import re
import secrets
import uuid

from . import transport as probe

MAX_JPEG = 1_000_000
MAX_RESPONSE = 1024 * 1024
IMAGE_TYPES = {".jpg", ".jpeg", ".png", ".webp"}


def credential(profile, name):
    key = profile.get(name + "_env") or ""
    if not re.fullmatch(r"AISF_TASK_" + name.upper() + r"_[0-9]{2}", key):
        return None
    return os.getenv(key)


class GatewayHttpError(RuntimeError):
    def __init__(self, status):
        self.status_code = status
        super().__init__(f"HTTP {status}")


def _test_profile(profile, run_key, slot):
    # The cloud run key includes a random job id and attempt number. A restarted
    # worker must use the same identity on resume, even after an auth failure.
    device = uuid.uuid5(uuid.NAMESPACE_URL, f"echo-eval/aisf/{run_key}/{slot}").hex
    return {
        **profile,
        "account": f"test{device[:16]}{slot:02d}",
        "device_uuid": device,
        "token_env": None,
        "password_env": None,
    }


def read_plan(directory, slots, *, random_accounts=False, run_key=None):
    config = probe.read_object(directory / "profiles.json")
    gateway = dict(config["gateway"])
    if gateway.get("auth_mode", "APIGW") != "APIGW":
        raise ValueError("当前任务报文使用 APIGW")
    auth = probe.endpoint(gateway["acm_https"], ("https",), "ACM")
    ws = probe.endpoint(gateway["gateway_wss"], ("wss",), "WSS")
    upload = probe.endpoint(gateway["upload_url"], ("https",), "图片上传地址")
    if len({(u.hostname, u.port or 443) for u in (auth, ws, upload)}) != 1:
        raise ValueError("ACM、WSS 和上传地址须指向同一网关")
    defaults = config["defaults"]
    directory = (directory / "photo").resolve()
    photos = sorted((p for p in directory.iterdir() if p.is_file() and
                     p.suffix.lower() in IMAGE_TYPES), key=lambda p: p.name.casefold())
    if not photos:
        raise ValueError(f"图片目录为空：{directory}")
    requested = {item["slot"]: item["text"] for item in slots}
    templates = config.get("profiles", [])
    if not isinstance(templates, list):
        raise ValueError("Invalid AISF profiles")
    if random_accounts:
        # No fixed account inventory is needed for the certificate-authenticated
        # test gateway. Reuse only the original business templates in slot order.
        run_key = run_key or uuid.uuid4().hex
        templates = templates or [{}]
        templates = [templates[i % len(templates)] for i in range(20)]
    names, device_ids, jobs = set(), set(), []
    for slot, item in enumerate(templates[:20], 1):
        if slot not in requested:
            continue
        profile = {**defaults, **item}
        if random_accounts:
            profile = _test_profile(profile, run_key, slot)
        profile["test_account"] = random_accounts
        name = probe.header_value(profile["account"], "account")
        if name in names:
            raise ValueError(f"重复账号：{name}")
        names.add(name)
        device = probe.header_value(profile["device_uuid"], "device_uuid", 128)
        if device in device_ids:
            raise ValueError(f"{name} 的 device_uuid 与另一账号重复")
        device_ids.add(device)
        category = str(profile["device_category"])
        if category not in probe.CATEGORIES:
            raise ValueError(f"{name} 的 device_category 无效")
        app = probe.header_value(profile["app_name"], "app_name")
        sender = probe.header_value(profile["sender"], "sender")
        business_id = probe.header_value(f"1.{category}.{name}_{device}@AISF.cu.gd.com.cn", "业务身份")
        login_id = probe.header_value(f"1.{category}.{name}@AISF.cu.gd.com.cn", "登录身份")
        identity = {"Sender": sender, "UserName": name, "DeviceId": business_id,
                    "IdentifyId": business_id, "DeviceCategory": category,
                    "DeviceCategoryStr": probe.CATEGORIES[category]}
        text = requested[slot] or profile["text"]
        if not isinstance(text, str) or not text.strip():
            raise ValueError(f"{name} 的任务文本不能为空")
        photo = directory / profile["photo"] if profile.get("photo") else photos[(slot - 1) % len(photos)]
        if photo.resolve().parent != directory or not photo.is_file() or photo.suffix.lower() not in IMAGE_TYPES:
            raise ValueError(f"{name} 的图片无效：{photo}")
        package = probe.header_value(profile["app_package"], "app_package")
        jobs.append((profile, identity, app, login_id, device, text, photo, package))
    if len(jobs) != len(slots) or not 1 <= len(jobs) <= 20:
        raise ValueError("Invalid AISF account selection")
    return gateway, auth, ws, upload, jobs


def read_jpeg(photo):
    from PIL import Image, ImageOps
    with Image.open(photo) as image:
        image = ImageOps.exif_transpose(image).convert("RGB")
        if photo.suffix.lower() in {".jpg", ".jpeg"} and photo.stat().st_size <= MAX_JPEG:
            data = photo.read_bytes()
            if len(data) <= MAX_JPEG and data.startswith(b"\xff\xd8\xff"):
                return data
        image.thumbnail((1920, 1200))
        for quality in (88, 76, 64, 50, 35):
            with io.BytesIO() as stream:
                image.save(stream, "JPEG", quality=quality, optimize=True)
                data = stream.getvalue()
            if len(data) <= MAX_JPEG:
                return data
    raise ValueError("图片压缩后仍超过 1,000,000 字节")


def screenshot_content(photo, file_id):
    content = [{"type": "image", "data": file_id}]
    sidecar = photo.with_suffix(".uitree.json")
    if not sidecar.is_file():
        return content
    nodes = json.loads(sidecar.read_text(encoding="utf-8-sig"))
    if not isinstance(nodes, list):
        raise ValueError(f"{sidecar.name} 应为 type/text 节点数组")
    labels = []
    for node in nodes[:200]:
        if not isinstance(node, dict) or not all(isinstance(node.get(k), str) for k in ("type", "text")):
            raise ValueError(f"{sidecar.name} 含无效的 type/text 节点")
        if node["text"].strip():
            labels.append({"type": node["type"].strip() or "Unknown", "text": node["text"].strip()[:160]})
    if labels:
        content.append({"type": "uitree", "data": labels})
    return content


def make_frame(identity, device, session_id, trace_id, text, package, content, token):
    header = probe.envelope_header(identity, device, "UserTaskManagement", "SystemAgent", session_id)
    header["traceparent"] = f"00-{trace_id}-{secrets.token_hex(8)}-01"
    if token:
        header["token"] = token
    attachment = {"code": 200101, "data": {"voicePrintId": "", "appName": package, "content": content}}
    return {"Header": header, "Data": {
        "MessageType": "TaskAssignment", "UserInputText": text, "UserSpecifiedAgent": "",
        "UserIntent": "33", "UserInputObject": probe.json_text(attachment) if content else "",
    }}


def post_json(url, context, pin, headers, body, timeout, operation):
    path = url.path or "/"
    if url.query:
        path += "?" + url.query
    conn = http.client.HTTPSConnection(url.hostname, url.port or 443, timeout=timeout, context=context)
    try:
        conn.connect()
        probe.verify_pin(conn.sock, pin)
        conn.request("POST", path, headers=headers, body=body)
        response = conn.getresponse()
        if not 200 <= response.status < 300:
            raise GatewayHttpError(response.status)
        data = response.read(MAX_RESPONSE + 1)
    finally:
        conn.close()
    if len(data) > MAX_RESPONSE:
        raise RuntimeError(f"{operation}响应超长")
    packet = json.loads(data)
    if not isinstance(packet, dict) or str(packet.get("RetCode")) != "200" or not isinstance(packet.get("Data"), dict):
        raise RuntimeError(f"{operation}响应缺少成功状态或 Data")
    return packet["Data"]


def get_token(profile, identity, app, login_id, auth, context, pin, timeout):
    data = {"Account": identity["UserName"]}
    headers = {"Content-Type": "application/json; charset=utf-8", "Accept": "application/json",
               "DeviceCategory": identity["DeviceCategory"], "AuthVersion": "1"}
    if not profile.get("test_account"):
        token = credential(profile, "token")
        if token:
            return probe.header_value(token, "Token", 16_384)
        password = credential(profile, "password")
        if not password:
            raise ValueError("Missing AISF account credential")
        data["Passwd"] = password
        headers.update(AppName=app, DeviceId=login_id, UUID=login_id)
    if auth.path in ("", "/"):
        auth = auth._replace(path="/acm/v1/auth")
    reply = post_json(auth, context, pin, headers, probe.json_text(data).encode("utf-8"), timeout, "取票")
    return probe.header_value(reply.get("Token"), "ACM Token", 16_384)


def upload_image(url, context, pin, timeout, token, app, login_id, identity, jpeg):
    boundary = "aisf-" + str(uuid.uuid4())
    body = (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; '
            f'filename="screenshot_{uuid.uuid4()}.jpg"\r\nContent-Type: application/octet-stream\r\n'
            f'Content-Length: {len(jpeg)}\r\n\r\n').encode("ascii")
    body += jpeg + f"\r\n--{boundary}--\r\n".encode("ascii")
    headers = {"Content-Type": f"multipart/form-data; boundary={boundary}", "Token": token,
               "AuthVersion": "1", "AppName": app, "UserName": identity["UserName"],
               "DeviceId": login_id, "UUID": login_id, "DeviceCategory": identity["DeviceCategory"]}
    data = post_json(url, context, pin, headers, body, timeout, "上传")
    ref = data.get("fileUUID")
    if not isinstance(ref, str) or not ref.strip():
        raise RuntimeError("上传响应没有 fileUUID")
    return ref
