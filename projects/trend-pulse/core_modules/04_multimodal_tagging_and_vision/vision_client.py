"""多模态视觉大模型（VLM）统一客户端与受控词表收敛器。

核心工程：
1. 强制 `httpx.AsyncClient(trust_env=False)` 直连豆包 Vision / Qwen-VL 接口，
   彻底避免本机残留失效代理环境变量导致 ConnectError；
2. 兼容公网图片 URL 与本地图片自动转 Base64 Data URI；
3. 鲁棒 JSON 提取（剥离 Markdown 代码块与前后多余解释文本）；
4. 统一标签词典强收敛（精确命中 -> 同义词/包含归一 -> 未知置 None），
   确保 SQL `GROUP BY sub_style` 绝不出现碎片化脏标签。
"""

import base64
from collections.abc import Awaitable, Callable  # 异步可等待对象、可调用对象
import io
import json
from pathlib import Path
import re
from typing import Any

import httpx
from PIL import Image

from app.config.settings import settings
from app.infrastructure.logging.logger import logger
from app.infrastructure.media_storage import resolve_local_static_image

_CODE_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL | re.IGNORECASE)
_NULL_LIKE_VALUES = {"", "none", "null", "unknown", "未知", "无", "不明确", "看不清", "n/a"}

# 常见时尚同义词到标准词典标签的确定性映射
_DEFAULT_SYNONYMS: dict[str, str] = {
    "麂皮": "翻毛皮麂皮",
    "反绒皮": "翻毛皮麂皮",
    "磨砂皮": "翻毛皮麂皮",
    "牛皮": "平滑牛皮",
    "头层牛皮": "平滑牛皮",
    "酒红": "安可拉红",
    "酒红色": "安可拉红",
    "勃艮第红": "安可拉红",
    "金属方扣": "金属扣",
    "搭扣": "金属扣",
    "蝴蝶结装饰": "蝴蝶结",
}

class VisionClientError(Exception):
    """视觉模型调用异常基类。"""

class VisionParseError(VisionClientError):
    """视觉模型输出无法解析为合法 JSON 对象。"""

def extract_json_dict(raw_text:str)->dict[str,Any]:
    """从模型原始回复中鲁棒提取单个JSON字典"""
    if not raw_text or not raw_text.strip():
        raise VisionClientError("模型返回空文本")

    text=raw_text.strip()
    candidates:list[str] = [text]  #候选结果列表

    if fence_match:=_CODE_FENCE_RE.search(text):  #赋值表达式，可以在if,while等语句中使用，获取表达式返回的值
        candidates.insert(0, fence_match.group(1).strip())

    start,end=text.find("{"),text.rfind("}")  #元组解包，获取"{""}"的起始和结束位置，找不到时返回-1
    if start !=-1 and end>start:
        candidates.append(text[start:end+1])  #列表索引+1，鲁棒性提取json字符串

    for candidate in candidates:
        try:
            obj=json.loads(candidate)
            if isinstance(obj,dict):
                return obj
        except json.JSONDecodeError:
            continue

    raise VisionParseError(f"无法从模型输出提取 JSON 对象: {text[:120]!r}")

def converge_tag_value(
    raw_value: str | None,
    allowed_values: list[str],
    synonyms: dict[str, str] | None = None,
) -> str | None:
    """将输出的单值标签强收敛至受控字典，无法归一时返回None"""
    if raw_value is None:
        return None
    cleaned=str(raw_value).strip()
    if cleaned.lower() in _NULL_LIKE_VALUES:  #视角模型返回提取信息模糊时
        return None

    allowed_set=set(allowed_values)
    #1.精确命中标准字典
    if cleaned in allowed_set:
        return cleaned

    #2.同义词匹配
    syn_map={**_DEFAULT_SYNONYMS, **(synonyms or {})}  #字典解包合并，空值做兜底：**解包字典，键值对从左到右展开，后面的键覆盖之前的键，生成新字典
    mapped=syn_map.get(cleaned)  #获取同义词映射，不存在时返回None
    if mapped and mapped in allowed_set:
        return mapped

    #3.包含匹配（如"玛丽珍单鞋"->"玛丽珍"，按标准词长度倒序防误匹配短词）
    for std_tag in sorted(allowed_values,key=len,reverse=True):
        if std_tag and (std_tag in cleaned or cleaned in std_tag):
            return std_tag

    return None


def converge_detail_tags(
    raw_tags: list[str] | Any,   #传入的tag
    allowed_values: list[str],   #允许的tag
    synonyms: dict[str, str] | None = None,
) -> list[str]:
    """批量收敛设计细节标签数组并保持顺序去重"""
    if not isinstance(raw_tags, list):
        return []
    seen : set[str]=set() # 已见标签集合,初始化为空集合
    result: list[str]=[]

    for tag in raw_tags:
        std=converge_tag_value(str(tag) if tag is not None else None, allowed_values, synonyms) #归一化
        if std and std not in seen:
            seen.add(std)   #添加到已见标签集合,自动去重
            result.append(std)
    return result


def _compress_image_bytes_for_vlm(
    raw_bytes: bytes,
    fallback_mime: str,
    *,
    max_side: int = 1024,
    quality: int = 82,
) -> tuple[bytes, str]:
    """发给 VLM 前在内存中将大图等比压缩至 <=1024px JPEG，降低网络与推理耗时（不改写原文件）。"""
    if not raw_bytes:
        return raw_bytes, fallback_mime
    try:
        with Image.open(io.BytesIO(raw_bytes)) as img:
            w, h = img.size
            if max(w, h) <= max_side and len(raw_bytes) <= 300 * 1024:
                return raw_bytes, fallback_mime
            if max(w, h) > max_side:
                scale = max_side / float(max(w, h))
                img = img.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.Resampling.LANCZOS)
            if img.mode != "RGB":
                img = img.convert("RGB")
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=quality, optimize=True)
            return buf.getvalue(), "jpeg"
    except Exception:
        return raw_bytes, fallback_mime


def _encode_local_bytes_to_data_uri(raw_bytes: bytes, suffix: str) -> str:
    """将本地图片字节流按需压缩后编码为 Base64 Data URI。"""
    cleaned = suffix.lower().lstrip(".")
    fallback_mime = "jpeg" if cleaned in {"jpg", "jpeg"} else (cleaned or "png")
    compressed, mime = _compress_image_bytes_for_vlm(raw_bytes, fallback_mime)
    b64 = base64.b64encode(compressed).decode("ascii")
    return f"data:image/{mime};base64,{b64}"


def _prepare_image_url(image_source: str) -> str:
    """兼容公网 HTTP(S) URL、Data URI、本机静态上传路径与本地文件路径（自动转 Base64 Data URI）"""
    src = image_source.strip()
    local_static = resolve_local_static_image(src)
    if local_static is not None:
        return _encode_local_bytes_to_data_uri(local_static.read_bytes(), local_static.suffix)

    if src.startswith(("http://", "https://", "data:image/")):  #公网链接
        return src

    path=Path(src)   #本地图片路径
    if not path.is_file():
        raise VisionClientError(f"无效的图片地址或本地文件不存在: {image_source!r}")

    return _encode_local_bytes_to_data_uri(path.read_bytes(), path.suffix)


class VisionClient:
    """OpenAI 兼容多模态视觉大模型异步客户端（支持依赖注入 requester 离线单测）。"""

    def __init__(
        self,
        api_key: str | None = None,
        base_url: str | None = None,
        model: str | None = None,
        timeout_secs: float = 90.0,
        disable_thinking: bool = True,
        requester: Callable[[dict[str, Any]], Awaitable[str]] | None = None,  #requester是一个异步请求函数 一个可调用对象或可等待对象   await requester(payload) 才能拿到字符串结果
    ) -> None:
        self._api_key = api_key if api_key is not None else settings.VISION_LLM_API_KEY
        self._base_url = (base_url or settings.VISION_LLM_BASE_URL).rstrip("/")
        self._model = model or settings.VISION_LLM_MODEL
        self._timeout_secs = timeout_secs
        self._disable_thinking = disable_thinking
        self._requester = requester

    async def _post_chat_completions(self, payload: dict[str, Any]) -> str:
        """发送多模态请求（显式关闭环境代理 trust_env=False 防本地代理中断）
        开发机用过代理软件时，系统内会留下环境变量，因此需显示关闭环境代理 trust_env=False ，直连国内大模型接口
        """
        if self._requester is not None:    #非空测试：测试时插假函数，上线时生产环境不传参
            return await self._requester(payload)

        if not self._api_key:
            raise VisionClientError("VISION_LLM_API_KEY 未配置，无法调用视觉模型")

        endpoint = f"{self._base_url}/chat/completions"
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }
        try:
            async with httpx.AsyncClient(timeout=self._timeout_secs, trust_env=False) as client:  #httpx.AsyncClient:异步 HTTP 客户端,with用法：创建客户端实例，请求完成后自动关闭
                resp = await client.post(endpoint, json=payload, headers=headers)
                resp.raise_for_status()  #HTTP 响应非成功状态时抛出异常
                body = resp.json()
        except httpx.TimeoutException as exc:
            raise VisionClientError(f"视觉模型请求超时: {exc}") from exc
        except httpx.HTTPError as exc:
            raise VisionClientError(f"视觉模型 HTTP 请求失败: {exc}") from exc

        try:
            return str(body["choices"][0]["message"]["content"])
        except (KeyError, IndexError, TypeError) as exc:
            raise VisionParseError(f"视觉模型响应缺少 choices.message.content: {body}") from exc

    async def analyze_image(
            self,
            *,
            image_source: str,
            system_prompt: str,
            user_prompt: str,
            temperature: float = 0.1,
    ) -> dict[str, Any]:
        """调用 VLM 分析单张图片并返回解析后的 JSON 字典。"""
        image_url = _prepare_image_url(image_source)
        payload: dict[str, Any] = {
            "model": self._model,
            "temperature": temperature,
            "messages": [
                {"role": "system", "content": system_prompt},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": user_prompt},
                        {"type": "image_url", "image_url": {"url": image_url}},
                    ],
                },
            ],
        }
        # 6 维词表打标属于客观分类任务，对豆包 Seed 系列关闭长链深度思考可将耗时从 45s+ 压至 5s 内
        if self._disable_thinking and "doubao-seed" in self._model.lower():
            payload["thinking"] = {"type": "disabled"}
        raw_content = await self._post_chat_completions(payload)
        parsed = extract_json_dict(raw_content)
        logger.info(f"[VisionClient] 图片特征提取成功 | model={self._model} keys={list(parsed.keys())}")
        return parsed























































