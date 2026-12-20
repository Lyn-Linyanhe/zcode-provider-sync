#!/usr/bin/env python3
"""用最小真实请求探测模型的图片、音频、视频输入能力。

只使用标准库。图片和音频在内存中生成；视频优先使用本地测试片段的 data URI，
遇到只接受远程 URL 的网关（如 LongCat）时改用公开测试视频 URL。
探测结果是三态的：True=模型正确识别了样本，False=接口明确拒绝该模态，
None=无法确认（网络、鉴权、限流、回答未通过校验等），不会把“不知道”当成“不支持”。
"""

from __future__ import annotations

import base64
import http.client
import io
import json
import math
import re
import struct
import time
import urllib.error
import urllib.parse
import wave
import zlib
from pathlib import Path
from typing import Any

import sync

PROBE_REQUEST_TIMEOUT_SEC = 60

# 公开、稳定、带内容校验的 320x240 / 2s 测试视频（画面是深色背景上的彩色圆点）。
PROBE_VIDEO_URL = "https://assets.testfiles.dev/video/tiny-320p.mp4"
_VIDEO_PATH = Path(__file__).with_name("assets") / "probe_sample.mp4"

_IMAGE_URI: str | None = None
_AUDIO_URI: str | None = None
_VIDEO_URI: str | None = None

_IMAGE_PROMPT = (
    "This is a test image. What is the background color? "
    "Reply with exactly one word."
)
_IMAGE_RE = re.compile(r"\bred\b|红", re.I)
_AUDIO_PROMPT = (
    "Listen to this audio. It is a continuous pure tone, not speech and not silence. "
    "Reply with exactly TONE or SILENCE."
)
_AUDIO_RE = re.compile(r"\btone\b|\bbeep\b|音调|蜂鸣|嗡", re.I)
_VIDEO_PROMPT = (
    "This is a test video. Does it show colored circles on a dark background? "
    "Reply with exactly YES or NO."
)
_VIDEO_RE = re.compile(r"\byes\b|(?:^|\s)是", re.I)


def _png_chunk(tag: bytes, payload: bytes) -> bytes:
    body = tag + payload
    return struct.pack(">I", len(payload)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)


def make_test_image() -> bytes:
    """128x128 红底 + 正中蓝色方块；压缩后只有几百字节。"""
    width = height = 128
    rows = []
    for y in range(height):
        row = bytearray([0])
        for x in range(width):
            row.extend((0, 0, 255) if 40 <= x < 88 and 40 <= y < 88 else (255, 0, 0))
        rows.append(bytes(row))
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + _png_chunk(b"IDAT", zlib.compress(b"".join(rows), 9))
        + _png_chunk(b"IEND", b"")
    )


def make_test_audio() -> bytes:
    """0.75 秒 660Hz 纯音，16kHz 单声道 16-bit WAV。"""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as stream:
        stream.setnchannels(1)
        stream.setsampwidth(2)
        stream.setframerate(16000)
        samples = [
            int(12000 * math.sin(2 * math.pi * 660 * index / 16000))
            for index in range(12000)
        ]
        stream.writeframes(b"".join(struct.pack("<h", sample) for sample in samples))
    return buffer.getvalue()


def _image_data_uri() -> str:
    global _IMAGE_URI
    if _IMAGE_URI is None:
        _IMAGE_URI = "data:image/png;base64," + base64.b64encode(make_test_image()).decode("ascii")
    return _IMAGE_URI


def _audio_b64_and_uri() -> tuple[str, str]:
    global _AUDIO_URI
    if _AUDIO_URI is None:
        _AUDIO_URI = "data:audio/wav;base64," + base64.b64encode(make_test_audio()).decode("ascii")
    encoded = _AUDIO_URI.split(",", 1)[1]
    return encoded, _AUDIO_URI


def _video_data_uri() -> str | None:
    global _VIDEO_URI
    if _VIDEO_URI is not None:
        return _VIDEO_URI
    try:
        raw = _VIDEO_PATH.read_bytes()
    except OSError:
        return None
    _VIDEO_URI = "data:video/mp4;base64," + base64.b64encode(raw).decode("ascii")
    return _VIDEO_URI


def _unknown(supported: bool | None, reason: str, started: float, endpoint: str = "") -> dict[str, Any]:
    return {
        "supported": supported,
        "reason": reason,
        "elapsed": round(time.monotonic() - started, 2),
        "endpoint": sync.safe_url(endpoint) if endpoint else "",
    }


def _response_text(payload: Any) -> str:
    if not isinstance(payload, dict) or not isinstance(payload.get("choices"), list):
        return ""
    choices = payload["choices"]
    if not choices or not isinstance(choices[0], dict):
        return ""
    choice = choices[0]
    message = choice.get("message")
    if isinstance(message, dict):
        content = message.get("content")
        if isinstance(content, str):
            return content.strip()
        if isinstance(content, list):
            parts = []
            for part in content:
                if isinstance(part, str):
                    parts.append(part)
                elif isinstance(part, dict):
                    text = part.get("text") or part.get("content")
                    if isinstance(text, str):
                        parts.append(text)
            return " ".join(parts).strip()
    if isinstance(choice.get("text"), str):
        return choice["text"].strip()
    return ""


def _error_message(body: str) -> str:
    text = body or ""
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError):
        return text[:300]
    if isinstance(parsed, dict):
        error = parsed.get("error")
        if isinstance(error, dict):
            parts = [error.get(key) for key in ("message", "code", "type")]
            message = " ".join(str(part) for part in parts if isinstance(part, str) and part)
            if message:
                return message[:300]
        for key in ("message", "detail"):
            value = parsed.get(key)
            if isinstance(value, str) and value:
                return value[:300]
        if isinstance(error, str) and error:
            return error[:300]
    return text[:300]


def _explicitly_unsupported(message: str, modality: str) -> bool:
    text = (message or "").lower()
    name = {"image": "image", "audio": "audio", "video": "video"}[modality]
    for phrase in (
        f"{name} is not supported",
        f"{name} not supported",
        f"unsupported {name}",
        f"does not support {name}",
        f"doesn't support {name}",
        f"not support {name}",
        f"{name} input is not supported",
        f"{name} input not supported",
    ):
        if phrase in text:
            return True
    for phrase in (f"不支持{name}", f"不支持{'图片' if name == 'image' else '音频' if name == 'audio' else '视频'}"):
        if phrase in text:
            return True
    content_words = (
        "unknown variant", "unknown content type", "unsupported content type",
        "invalid content type", "unsupported type", "invalid type",
    )
    if any(phrase in text for phrase in content_words) and (
        name in text or f"{name}_url" in text or f"input_{name}" in text
    ):
        return True
    return False


def _http_unknown_reason(status: int) -> str:
    if status in (401, 403):
        return f"HTTP {status}：API Key 无效或没有权限，无法判断输入能力"
    if status == 429:
        return "HTTP 429：请求频率受限，无法判断输入能力"
    if 500 <= status <= 599:
        return f"HTTP {status}：服务端错误，无法判断输入能力"
    if status == 404:
        return "HTTP 404：没有找到可用的对话端点，无法判断输入能力"
    return f"HTTP {status}：请求未成功，无法判断输入能力"


def _redact_key(text: str, api_key: str) -> str:
    return str(text).replace(api_key, "[REDACTED]") if api_key else str(text)


def _chat_urls(base_url: str) -> list[str]:
    base = base_url.rstrip("/")
    path = urllib.parse.urlsplit(base).path.lower()
    suffixes = ["chat/completions"] if path.endswith("/v1") else ["chat/completions", "v1/chat/completions"]
    return [sync.join_url(base, suffix) for suffix in suffixes]


def _attempt_specs(modality: str) -> list[dict[str, Any]]:
    if modality == "image":
        return [{
            "name": "image_url",
            "part": {"type": "image_url", "image_url": {"url": _image_data_uri()}},
            "prompt": _IMAGE_PROMPT,
            "answer_re": _IMAGE_RE,
            "max_tokens": 192,
        }]
    if modality == "audio":
        b64, uri = _audio_b64_and_uri()
        return [
            {
                "name": "input_audio",
                "part": {"type": "input_audio", "input_audio": {"data": b64, "format": "wav"}},
                "prompt": _AUDIO_PROMPT, "answer_re": _AUDIO_RE, "max_tokens": 256,
            },
            {
                "name": "audio_url",
                "part": {"type": "audio_url", "audio_url": {"url": uri}},
                "prompt": _AUDIO_PROMPT, "answer_re": _AUDIO_RE, "max_tokens": 256,
            },
        ]
    specs = []
    video_uri = _video_data_uri()
    if video_uri:
        specs.append({
            "name": "video_url_data",
            "part": {"type": "video_url", "video_url": {"url": video_uri}},
            "prompt": _VIDEO_PROMPT, "answer_re": _VIDEO_RE, "max_tokens": 768,
        })
    specs.append({
        "name": "video_url_remote",
        "part": {"type": "video_url", "video_url": {"url": PROBE_VIDEO_URL}},
        "prompt": _VIDEO_PROMPT, "answer_re": _VIDEO_RE, "max_tokens": 768,
    })
    return specs


def _probe_modality(
    modality: str, model_id: str, api_key: str, urls: list[str], state: dict[str, Any]
) -> dict[str, Any]:
    started = time.monotonic()
    attempts = _attempt_specs(modality)
    explicit_reason = ""
    accepted_unclear = ""
    ambiguous_reason = ""
    endpoint = ""

    for spec in attempts:
        payload = {
            "model": model_id,
            "messages": [{
                "role": "user",
                "content": [{"type": "text", "text": spec["prompt"]}, spec["part"]],
            }],
            "max_tokens": spec["max_tokens"],
        }
        candidates = [state["url"]] if state.get("url") else urls
        if not candidates:
            return _unknown(None, "没有可用的对话端点", started)

        for index, url in enumerate(candidates):
            endpoint = url
            try:
                status, body = sync._post_json(
                    url, sync.build_headers("openai-chat-completions", api_key),
                    payload, timeout=PROBE_REQUEST_TIMEOUT_SEC,
                )
            except (
                sync.SyncError, urllib.error.URLError, TimeoutError, OSError,
                http.client.HTTPException,
            ) as exc:
                return _unknown(
                    None, _redact_key(f"探测请求失败：{exc}", api_key), started, endpoint
                )
            if status == 404 and index + 1 < len(candidates):
                continue
            if status != 404:
                state["url"] = url
            break
        else:
            return _unknown(None, _http_unknown_reason(404), started, endpoint)

        if 200 <= status < 300:
            try:
                parsed = json.loads(body)
            except (TypeError, ValueError):
                parsed = None
            answer = _response_text(parsed)
            if answer and spec["answer_re"].search(answer):
                return _unknown(True, f"模型正确识别了测试样本：{answer[:80]}", started, endpoint)
            accepted_unclear = (
                "请求成功但未返回可校验的答案（可能是推理 token 耗尽）"
                if not answer else "模型未正确识别测试样本，无法确认该输入能力"
            )
            continue

        message = _error_message(body)
        if modality == "video" and "base64" in message.lower() and "video" in message.lower():
            ambiguous_reason = "接口不接受 base64 视频数据，已尝试远程 URL"
            continue
        if _explicitly_unsupported(message, modality):
            explicit_reason = explicit_reason or message
            continue
        if status in (400, 415, 422):
            ambiguous_reason = f"HTTP {status}：{message or '请求格式未被接受'}"
            continue
        return _unknown(None, _http_unknown_reason(status), started, endpoint)

    if accepted_unclear:
        return _unknown(None, accepted_unclear, started, endpoint)
    if explicit_reason:
        return _unknown(False, f"接口明确拒绝该输入类型：{explicit_reason[:160]}", started, endpoint)
    return _unknown(None, ambiguous_reason or "没有可确认该输入能力的结果", started, endpoint)


def unknown_probe_result(model_id: str, reason: str) -> dict[str, Any]:
    return {
        "ok": True,
        "model": model_id,
        "apiType": "openai-chat-completions",
        "results": {
            modality: {"supported": None, "reason": reason, "elapsed": 0.0, "endpoint": ""}
            for modality in ("image", "audio", "video")
        },
    }


def probe_model_capabilities(
    base_url: str,
    api_key: str,
    api_type: str,
    model_id: str,
) -> dict[str, Any]:
    """真实探测单个模型的图片/音频/视频输入能力。"""
    base_url = sync.validate_base_url(base_url)
    api_key = sync.validate_api_key(api_key)
    model_id = sync.validate_model_id(model_id)
    if not model_id:
        raise sync.SyncError("请先添加模型")
    resolved = sync.API_TYPES.get(api_type, api_type)
    if resolved != "openai-chat-completions":
        return unknown_probe_result(
            model_id, "当前仅支持 Chat Completions 的自动输入能力探测，请手动勾选"
        )
    urls = _chat_urls(base_url)
    state: dict[str, Any] = {}
    results = {
        modality: _probe_modality(modality, model_id, api_key, urls, state)
        for modality in ("image", "audio", "video")
    }
    return {"ok": True, "model": model_id, "apiType": resolved, "results": results}


def summarize_probe(result: dict[str, Any]) -> str:
    """把探测结果压成一行中文状态，用于界面提示。"""
    labels = {"image": "图片", "audio": "音频", "video": "视频"}
    supported = []
    rejected = []
    unknown = []
    for modality in ("image", "audio", "video"):
        outcome = (result.get("results") or {}).get(modality) or {}
        value = outcome.get("supported")
        if value is True:
            supported.append(labels[modality])
        elif value is False:
            rejected.append(labels[modality])
        else:
            unknown.append(labels[modality])
    parts = []
    if supported:
        parts.append("实测支持 " + "、".join(supported))
    if rejected:
        parts.append("接口拒绝 " + "、".join(rejected))
    if unknown:
        parts.append("未能确认 " + "、".join(unknown))
    return "；".join(parts) or "没有得到探测结果"

