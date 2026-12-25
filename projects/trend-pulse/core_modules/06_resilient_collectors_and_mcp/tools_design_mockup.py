"""自研 Trend MCP 工具 3：AI 工业制版白底打样图与结构线稿生成。

薄封装复用后端 `DesignMockupService`，对外以标准 MCP Tool 暴露多视角打样图生成能力。
"""

from pathlib import Path
import sys
from typing import Any

# 确保独立启动 MCP Server 时可导入 backend/app 模块
_BACKEND_DIR = str(Path(__file__).resolve().parents[2] / "backend")
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

from app.config.constants import CategoryRoot, MockupRenderStyle
from app.infrastructure.database.session import RwSessionLocal
from app.schemas.analysis_schema import DesignBriefTags
from app.schemas.design_schema import GenerateMockupRequest
from app.services.design_mockup_service import DesignMockupService


async def generate_design_mockup(
    *,
    category_root: str = "women_shoes",
    sub_style: str | None = None,
    shape_feature: str | None = None,
    structure_feature: str | None = None,
    color_primary: str | None = None,
    material_primary: str | None = None,
    detail_tags: list[str] | None = None,
    render_style: str = "studio",
    price_band_target: str = "",
    painpoint_fixes: list[str] | None = None,
    reference_image_url: str | None = None,
    brief_id: str | None = None,
    service: DesignMockupService | None = None,
    db_session: Any | None = None,
) -> dict[str, Any]:
    """根据受控设计标签与可选参考图，生成单张 2K 白底三视图打样板或黑白结构线稿。"""
    cat = CategoryRoot(category_root)
    style = MockupRenderStyle(render_style)
    req = GenerateMockupRequest(
        brief_id=brief_id,
        category_root=cat,
        selected_tags=DesignBriefTags(
            sub_style=sub_style,
            shape_feature=shape_feature,
            structure_feature=structure_feature,
            color_primary=color_primary,
            material_primary=material_primary,
            detail_tags=list(detail_tags or []),
        ),
        render_style=style,
        price_band_target=price_band_target,
        selected_fixes=list(painpoint_fixes or []),
        reference_image_url=reference_image_url,
        use_reference_image=bool(reference_image_url),
    )

    svc = service or DesignMockupService()
    if db_session is not None:
        result = await svc.generate_mockup(db_session, req)
        return result.model_dump(mode="json")

    db = RwSessionLocal()
    try:
        result = await svc.generate_mockup(db, req)
        return result.model_dump(mode="json")
    finally:
        db.close()
