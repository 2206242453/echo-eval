"""VoxTest's DashScope native audio protocol, for explicitly selected MOS profiles."""
import base64
import json
import os
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from http.client import IncompleteRead

from echo_eval.judge.client import JudgeClientError


class AudioGatewayError(JudgeClientError):
    """Expose only the status, never the provider body or credentials."""
    def __init__(self, status):
        super().__init__(f"MOS HTTP {status}")
        self.status = status


def environment_profile():
    key = os.getenv("VOXTEST_MOS_API_KEY") or os.getenv("DASHSCOPE_API_KEY")
    if not key:
        return {"error": "缺少 VOXTEST_MOS_API_KEY 或 DASHSCOPE_API_KEY"}
    return {
        "api_format": "dashscope",
        "api_key": key,
        "base_url": os.getenv("VOXTEST_MOS_ENDPOINT") or
                    "https://dashscope.aliyuncs.com/api/v1/services/aigc/multimodal-generation/generation",
        "model_id": os.getenv("VOXTEST_MOS_MODEL") or "qwen3.5-omni-plus",
        "timeout": 90,
    }


def response_text(payload):
    if payload.get("code"):
        raise JudgeClientError("百炼模型返回评审错误")
    content = payload["output"]["choices"][0]["message"]["content"]
    if isinstance(content, str):
        return content
    if content is None:
        return ""
    return "".join(block["text"] for block in content
                   if isinstance(block, dict) and isinstance(block.get("text"), str))


def audio_item(wav):
    encoding = "flac" if wav.startswith(b"fLaC") else "wav"
    uri = "data:audio/" + encoding + ";base64," + base64.b64encode(wav).decode("ascii")
    if len(uri) >= 10_000_000:
        raise ValueError("音频超过网关内联上限")
    return {"audio": uri}


def submit_audio(model, prompt, wav):
    parts = wav if isinstance(wav, tuple) else (wav,)
    if not 1 <= len(parts) <= 16:
        raise ValueError("整场音频分段数量无效")
    payload = {"model": model["model_id"], "input": {"messages": [
        {"role": "user", "content": [audio_item(part) for part in parts] + [{"text": prompt}]}
    ]}, "parameters": {"incremental_output": True}}
    body = json.dumps(payload, ensure_ascii=False).encode()
    request = Request(model["base_url"], data=body, headers={
        "Authorization": "Bearer " + model["api_key"], "Content-Type": "application/json",
        "X-DashScope-SSE": "enable",
    })
    try:
        with urlopen(request, timeout=float(model.get("timeout") or 90)) as response:
            if "event-stream" not in response.headers.get("Content-Type", "").lower():
                return response_text(json.load(response))
            chunks = []
            for line in response:
                if not line.startswith(b"data:"):
                    continue
                data = line[5:].strip()
                if data == b"[DONE]":
                    break
                if data:
                    chunks.append(response_text(json.loads(data)))
            return "".join(chunks)
    except HTTPError as exc:
        if exc.fp is not None:
            exc.fp.close()
        raise AudioGatewayError(exc.code) from exc
    except (OSError, IncompleteRead) as exc:
        cause = exc.reason if isinstance(exc, URLError) else exc
        raise JudgeClientError("音频模型请求超时" if isinstance(cause, TimeoutError)
                               else "音频模型网络传输失败") from exc
