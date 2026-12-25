"""TrendPulse 自研标准 MCP Server（FastMCP + streamable-http，默认端口 8005）。

独立启动方式：
    python mcp_servers/trend_mcp_server/server.py
"""

from pathlib import Path
import sys
from typing import Any

from mcp.server.fastmcp import FastMCP

_CURRENT_DIR = str(Path(__file__).resolve().parent)
if _CURRENT_DIR not in sys.path:
    sys.path.insert(0, _CURRENT_DIR)

from tools_design_mockup import generate_design_mockup as _generate_mockup_impl
from tools_instant_vision import analyze_competitor_image as _analyze_image_impl
from tools_web_trend import search_public_fashion_trends as _search_trends_impl

mcp = FastMCP("trend-pulse-mcp", host="127.0.0.1", port=8005)


@mcp.tool()
async def search_public_fashion_trends(
    query: str,
    category: str = "all",
    days: int = 30,
) -> list[dict[str, Any]]:
    """联网检索公开时尚趋势资讯与时装周报道，返回带来源链接的结构化摘要列表。"""
    return await _search_trends_impl(query=query, category=category, days=days)


@mcp.tool()
async def analyze_competitor_image(
    image_url: str,
    category_root: str = "women_shoes",
) -> dict[str, Any]:
    """实时拆解单张竞品鞋服图片的设计特征，返回对齐系统标准词典的结构化标签。"""
    return await _analyze_image_impl(image_url=image_url, category_root=category_root)


@mcp.tool()
async def generate_design_mockup(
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
) -> dict[str, Any]:
    """生成单张 2K 白底棚拍三视图打样板或黑白结构线稿，并附带结构化打样工艺备注卡。"""
    return await _generate_mockup_impl(
        category_root=category_root,
        sub_style=sub_style,
        shape_feature=shape_feature,
        structure_feature=structure_feature,
        color_primary=color_primary,
        material_primary=material_primary,
        detail_tags=detail_tags,
        render_style=render_style,
        price_band_target=price_band_target,
        painpoint_fixes=painpoint_fixes,
        reference_image_url=reference_image_url,
        brief_id=brief_id,
    )


if __name__ == "__main__":
    mcp.run(transport="streamable-http")
