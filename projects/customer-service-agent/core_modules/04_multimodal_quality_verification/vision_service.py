"""多模态视觉一致性核验服务（外置 Prompt + 反幻觉两步判定 + Token 用量观测）。"""

import base64
import json
import re
import time
from typing import Any

from app.config.settings import settings
from app.infrastructure.llm.prompt_loader import load_prompt
from app.infrastructure.llm.usage_tracker import UsageTracker
from app.infrastructure.logging.logger import logger

CONSISTENCY_YES = "一致"
CONSISTENCY_NO = "不一致"
CONSISTENCY_UNKNOWN = "无法判断"


def extract_json_object(text: str) -> dict[str, Any]:
    """从视觉模型响应中稳健提取 JSON 字典（容错 markdown 代码块与冗余解释）。"""
    if not text:
        return {}
    cleaned = text.strip()
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.I | re.S).strip()
    try:
        obj = json.loads(cleaned)
        return obj if isinstance(obj, dict) else {}
    except (json.JSONDecodeError, ValueError):
        pass

    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start != -1 and end > start:
        try:
            obj = json.loads(cleaned[start : end + 1])
            return obj if isinstance(obj, dict) else {}
        except (json.JSONDecodeError, ValueError):
            return {}
    return {}


def normalize_consistency(value: Any) -> str:
    """将模型返回值收敛到三个合法枚举，防止脏值写库。"""
    text = str(value or "").strip()
    if text in (CONSISTENCY_YES, "true", "True", "yes"):
        return CONSISTENCY_YES
    if text in (CONSISTENCY_NO, "false", "False", "no"):
        return CONSISTENCY_NO
    return CONSISTENCY_UNKNOWN


def _degraded_result(
    reason: str,
    *,
    vision_model: str = "",
    raw: str = "",
    usage: dict[str, int] | None = None,
    latency_ms: int = 0,
) -> dict[str, Any]:
    return {
        "vision_desc": "",
        "consistency": CONSISTENCY_UNKNOWN,
        "reason": reason,
        "vision_model": vision_model,
        "vision_ok": False,
        "raw": raw,
        "usage": usage or UsageTracker().to_dict(),
        "latency_ms": latency_ms,
    }


def verify_quality_image(
    image_bytes: bytes,
    image_mime: str,
    user_description: str,
) -> dict[str, Any]:
    """调用多模态视觉模型核验「图片内容」与「用户质量描述」是否一致。

    始终通过降级字典返回而不向外抛出网络或解析异常，保证人工审核兜底链路畅通。
    """
    if not settings.is_vision_configured:
        return _degraded_result("多模态模型未配置或已关闭（ARK_VISION_ENABLED=0），需人工判断")

    if not image_bytes:
        return _degraded_result("图片内容为空，需人工判断")

    started = time.perf_counter()
    tracker = UsageTracker()
    system_prompt = load_prompt("vision_verify_v1").replace(
        "{complaint_content}", user_description
    )
    http_client = None

    try:
        import httpx
        from openai import OpenAI

        http_client = httpx.Client(trust_env=False, timeout=settings.ARK_VISION_TIMEOUT)
        client = OpenAI(
            base_url=settings.ARK_BASE_URL,
            api_key=settings.ARK_API_KEY,
            http_client=http_client,
        )
        b64 = base64.b64encode(image_bytes).decode("ascii")
        data_url = f"data:{image_mime};base64,{b64}"

        resp = client.chat.completions.create(
            model=settings.ARK_VISION_MODEL,
            messages=[
                {"role": "system", "content": system_prompt},
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": data_url}},
                        {
                            "type": "text",
                            "text": (
                                f"用户描述的质量问题：{user_description}\n"
                                "请严格按两步完成图片描述与一致性判定，只输出 JSON。"
                            ),
                        },
                    ],
                },
            ],
            temperature=0,
        )
        tracker.record_message(resp)
        latency_ms = int((time.perf_counter() - started) * 1000)

        raw = (resp.choices[0].message.content or "").strip()
        parsed = extract_json_object(raw)
        if not parsed:
            logger.warning(
                "VLM 输出非合法 JSON，已降级 | model=%s | latency_ms=%s | tokens=%s",
                settings.ARK_VISION_MODEL,
                latency_ms,
                tracker.total_tokens,
            )
            return _degraded_result(
                "模型输出不是合法 JSON，需人工判断",
                vision_model=settings.ARK_VISION_MODEL,
                raw=raw[:2000],
                usage=tracker.to_dict(),
                latency_ms=latency_ms,
            )

        consistency = normalize_consistency(parsed.get("consistency"))
        logger.info(
            "VLM 质量核验完成 | model=%s | consistency=%s | tokens=%s (in=%s,out=%s) | latency_ms=%s",
            settings.ARK_VISION_MODEL,
            consistency,
            tracker.total_tokens,
            tracker.input_tokens,
            tracker.output_tokens,
            latency_ms,
        )
        return {
            "vision_desc": str(parsed.get("vision_desc") or "").strip()[:2000],
            "consistency": consistency,
            "reason": str(parsed.get("reason") or "").strip()[:2000],
            "vision_model": settings.ARK_VISION_MODEL,
            "vision_ok": True,
            "raw": raw[:2000],
            "usage": tracker.to_dict(),
            "latency_ms": latency_ms,
        }
    except Exception as exc:  # noqa: BLE001 - 外部视觉依赖异常统一降级，确保业务链路不断
        latency_ms = int((time.perf_counter() - started) * 1000)
        logger.warning(
            "VLM 调用失败，降级为人工判断 | model=%s | err=%s | latency_ms=%s",
            settings.ARK_VISION_MODEL,
            type(exc).__name__,
            latency_ms,
        )
        return _degraded_result(
            f"多模态调用失败（{type(exc).__name__}），需人工判断",
            usage=tracker.to_dict(),
            latency_ms=latency_ms,
        )
    finally:
        if http_client is not None:
            http_client.close()
