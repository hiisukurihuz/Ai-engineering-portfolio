"""二期工业打样生图客户端

核心职责：
1. 适配火山方舟 `/api/v3/images/generations` 单 Prompt 协议（合并 `Avoid:` 负向约束、关闭水印 `watermark=False`、显式 `trust_env=False` 直连）；
2. `fetch_reference_as_data_uri`：本地代理拉取淘宝/Vogue 外链参考图并转为 Base64 Data URI（防盗链 403/超时）；
3. `save_image_locally`：将 24h 过期的临时 URL 或 `b64_json` 落盘到 `backend/data/generated_mockups/{YYYYMMDD}/{mockup_id}.png`；
4. `estimate_image_cost_cny`：按输出分辨率像素阶梯 + 参考图输入估算单次人民币成本。
"""

import base64
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
import time
from typing import Any

import httpx

from app.config.settings import settings
from app.infrastructure.logging.logger import logger
from app.infrastructure.media_storage import resolve_local_static_image

STATIC_MOCKUPS_PREFIX = "/static/mockups"
MAX_REF_IMAGE_BYTES = 10 * 1024 * 1024
_DEFAULT_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)  # 模拟浏览器 User-Agent

class ImageGenError(Exception):
    """生图服务调用或结果解析异常基类。"""


class ReferenceImageFetchError(ImageGenError):
    """参考原图拉取、解码或体积校验失败异常（可触发降级纯文生图）。"""


@dataclass
class ImageGenResult:
    """生图客户端单次生成结果与可观测指标。"""

    image_local_path: str
    image_url: str
    provider: str
    model_name: str
    image_size: str
    estimated_cost_cny: float
    latency_ms: int
    used_reference_image: bool
    fallback_reason: str | None = None


def estimate_image_cost_cny(image_size: str, *, has_reference_image: bool) -> float:
    """按像素阶梯与参考图输入估算单次生图费用（人民币元）"""
    width, height = 2048, 2048
    parts = (image_size or "").lower().split("x")
    if len(parts)==2:
        try:
            width, height = int(parts[0].strip()), int(parts[1].strip())
        except ValueError:
            width, height = 2048, 2048

    pixels = width * height
    if pixels <= 2_610_000:
        base_cost = 0.13
    elif pixels <= 4_630_000:
        base_cost = 0.23
    else:
        base_cost = 0.52

    total = base_cost + (0.05 if has_reference_image else 0.0)  # 总费用 = 基础费用 + 参考图处理费
    return round(total, 4)


def _infer_mime_from_header(content_type: str, fallback_url: str = "") -> str:
    """从 HTTP Content-Type 或后缀推断图片 MIME 子类型。"""
    ct = (content_type or "").split(";")[0].strip().lower()
    if ct.startswith("image/"):
        sub = ct.split("/", 1)[1]
        return "jpeg" if sub == "jpg" else sub
    lower_url = fallback_url.lower()
    if ".png" in lower_url:
        return "png"
    if ".webp" in lower_url:
        return "webp"
    return "jpeg"


class ImageGenClient:
    """火山方舟 Seedream 异步生图客户端（支持 requester / binary_fetcher 离线 Mock 注入）。"""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        model: str | None = None,
        provider: str | None = None,
        default_size: str | None = None,
        watermark: bool | None = None,
        storage_dir: Path | None = None,
        timeout_secs: float = 90.0,
        requester: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]] | None = None,
        binary_fetcher: Callable[[str], Awaitable[tuple[bytes, str]]] | None = None,
    ) -> None:
        self._api_key = api_key if api_key is not None else settings.effective_image_gen_api_key
        self._base_url = (base_url or settings.effective_image_gen_base_url).rstrip("/")
        self._model = model or settings.IMAGE_GEN_MODEL
        self._provider = provider or settings.IMAGE_GEN_PROVIDER
        self._default_size = default_size or settings.IMAGE_GEN_DEFAULT_SIZE
        self._watermark = settings.IMAGE_GEN_WATERMARK if watermark is None else watermark
        self._storage_dir = storage_dir or settings.mockup_storage_abs_path
        self._timeout_secs = timeout_secs
        self._requester = requester
        self._binary_fetcher = binary_fetcher  # 离线 Mock 注入

    @property
    def is_configured(self) -> bool:
        """判断是否已配置生图 API Key 或注入了离线 Mock requester。"""
        return bool(self._api_key or self._requester)


    async def _download_bytes(self, url: str, *, timeout: float) -> tuple[bytes, str]:
        """统一下载远端图片字节流（显式 trust_env=False 直连防代理中断）。"""
        if self._binary_fetcher is not None:
            return await self._binary_fetcher(url)
        headers = {"User-Agent": _DEFAULT_BROWSER_UA}  # 离线模拟测试
        async with httpx.AsyncClient(timeout=timeout, trust_env=False, follow_redirects=True) as client:
            resp = await client.get(url, headers=headers)
            resp.raise_for_status()
            return resp.content, resp.headers.get("content-type", "")


    async def fetch_reference_as_data_uri(self, image_source: str) -> str:
        """将参考原图（Data URI / 本地文件 / 公网 HTTP URL）统一转为 Base64 Data URI。"""
        src = (image_source or "").strip()
        if not src:
            raise ReferenceImageFetchError("参考图地址为空")
        if src.startswith("data:image/"):  #本地文件
            return src

        local_static = resolve_local_static_image(src)
        if local_static is not None:
            raw_bytes = local_static.read_bytes()
            if not raw_bytes or len(raw_bytes) > MAX_REF_IMAGE_BYTES:
                raise ReferenceImageFetchError("本地参考图为空或超过 10MB 限制")
            suffix = local_static.suffix.lower().lstrip(".")
            mime = "jpeg" if suffix in {"jpg", "jpeg"} else (suffix or "png")
            b64 = base64.b64encode(raw_bytes).decode("ascii")
            return f"data:image/{mime};base64,{b64}"

        if src.startswith(("http://", "https://")):  #公网图片地址
            try:
                raw_bytes, content_type = await self._download_bytes(src, timeout=30.0)
            except ReferenceImageFetchError:
                raise
            except Exception as exc:
                raise ReferenceImageFetchError(f"参考图外链拉取失败: {exc}") from exc

            if not raw_bytes:
                raise ReferenceImageFetchError("参考图返回空内容")
            if len(raw_bytes) > MAX_REF_IMAGE_BYTES:
                raise ReferenceImageFetchError("参考图体积超过 10MB 限制")
            if content_type and "text/html" in content_type.lower():
                raise ReferenceImageFetchError(f"参考图外链疑似被防盗链拦截: {content_type}")

            mime = _infer_mime_from_header(content_type, src)  #判断类型
            b64 = base64.b64encode(raw_bytes).decode("ascii")
            return f"data:image/{mime};base64,{b64}"

        path = Path(src)
        if not path.is_file():
            raise ReferenceImageFetchError(f"本地参考图不存在: {src!r}")
        raw_bytes = path.read_bytes()
        if not raw_bytes or len(raw_bytes) > MAX_REF_IMAGE_BYTES:
            raise ReferenceImageFetchError("本地参考图为空或超过 10MB 限制")
        suffix = path.suffix.lower().lstrip(".")
        mime = "jpeg" if suffix in {"jpg", "jpeg"} else (suffix or "png")
        b64 = base64.b64encode(raw_bytes).decode("ascii")
        return f"data:image/{mime};base64,{b64}"


    async def save_image_locally(
        self,
        *,
        mockup_id: str,
        b64_json: str | None = None,
        remote_url: str | None = None,
    ) -> tuple[str, str]:
        """将生成图字节流落盘到本地持久化目录，防止外链 24 小时后过期失效。
        """
        img_bytes: bytes = b""
        if b64_json:
            cleaned_b64 = b64_json.split(",", 1)[1] if b64_json.startswith("data:") and "," in b64_json else b64_json
            try:
                img_bytes = base64.b64decode(cleaned_b64)  # 解码图片字节
            except Exception as exc:
                raise ImageGenError(f"生成图 Base64 解码失败: {exc}") from exc
        elif remote_url:
            try:
                img_bytes, _ = await self._download_bytes(remote_url, timeout=60.0)
            except Exception as exc:
                raise ImageGenError(f"下载生成结果图失败: {exc}") from exc

        if not img_bytes:
            raise ImageGenError("生图接口未返回有效图片字节流")

        date_folder = datetime.now().strftime("%Y%m%d")
        target_dir = self._storage_dir / date_folder
        target_dir.mkdir(parents=True, exist_ok=True)
        file_name = f"{mockup_id}.png"
        (target_dir / file_name).write_bytes(img_bytes)

        rel_posix_path = f"{date_folder}/{file_name}"
        return rel_posix_path, f"{STATIC_MOCKUPS_PREFIX}/{rel_posix_path}"


    async def generate(
        self,
        *,
        mockup_id: str,
        prompt: str,
        negative_prompt: str | None = None,
        reference_image_url: str | None = None,
        image_size: str | None = None,
    ) -> ImageGenResult:
        """调用火山方舟 `/images/generations` 生成打样图并本地落盘。
        """
        t0 = time.perf_counter()
        size = image_size or self._default_size

        # 1. 适配方舟单 Prompt 协议：将结构化负向约束拼装为 Avoid 子句
        final_prompt = prompt.strip()
        if negative_prompt and negative_prompt.strip():
            final_prompt = f"{final_prompt} Avoid: {negative_prompt.strip()}."  #拼接最终提示词

        # 2. 参考图代理转 Data URI（防盗链失败时自动降级纯文生图）
        ref_data_uri: str | None = None
        fallback_reason: str | None = None
        if reference_image_url:
            try:
                ref_data_uri = await self.fetch_reference_as_data_uri(reference_image_url)
            except ReferenceImageFetchError as exc:
                logger.warning(f"[ImageGen] 参考图拉取失败，自动降级纯文生图: {exc}")
                fallback_reason = str(exc)

        payload: dict[str, Any] = {   #数据载荷
            "model": self._model,
            "prompt": final_prompt,
            "size": size,
            "watermark": self._watermark,
            "response_format": "url",
        }
        if ref_data_uri:
            payload["image"] = ref_data_uri

        # 3. 发起推理请求（支持离线 requester 注入）
        if self._requester is not None:
            body = await self._requester(payload)  #离线测试
        else:
            if not self._api_key:
                raise ImageGenError("IMAGE_GEN_API_KEY / VISION_LLM_API_KEY 未配置，无法调用生图模型")
            endpoint = f"{self._base_url}/images/generations"  # 生图接口
            headers = {
                "Authorization": f"Bearer {self._api_key}",
                "Content-Type": "application/json",
            }
            try:
                async with httpx.AsyncClient(timeout=self._timeout_secs, trust_env=False) as client:
                    resp = await client.post(endpoint, json=payload, headers=headers)
                    resp.raise_for_status()
                    body = resp.json()
            except httpx.TimeoutException as exc:
                raise ImageGenError(f"生图请求超时: {exc}") from exc
            except httpx.HTTPError as exc:
                raise ImageGenError(f"生图 HTTP 请求失败: {exc}") from exc

        # 4. 提取结果并持久化落盘
        data_items = body.get("data") if isinstance(body, dict) else None
        if not isinstance(data_items, list) or not data_items:
            raise ImageGenError(f"生图响应缺少 data 列表: {body}")
        first = data_items[0] or {}
        rel_path, static_url = await self.save_image_locally(
            mockup_id=mockup_id,
            b64_json=first.get("b64_json"),
            remote_url=first.get("url"),
        )

        latency_ms = int((time.perf_counter() - t0) * 1000)  #统计耗时
        used_ref = bool(ref_data_uri)
        cost_cny = estimate_image_cost_cny(size, has_reference_image=used_ref)
        logger.info(
            f"[ImageGen] 打样图生成完成 | id={mockup_id} model={self._model} "
            f"used_ref={used_ref} latency={latency_ms}ms cost=¥{cost_cny}"
        )
        return ImageGenResult(
            image_local_path=rel_path,
            image_url=static_url,
            provider=self._provider,
            model_name=self._model,
            image_size=size,
            estimated_cost_cny=cost_cny,
            latency_ms=latency_ms,
            used_reference_image=used_ref,
            fallback_reason=fallback_reason,
        )

