"""电商“属性优先 + 主图视觉主导”融合打标器。

融合规则（对应架构铁律三）：
1. 材质维度：优先采信 Zen Studio `attributes` 中的明确材质字段（区分头层牛皮/超纤皮比看图更准）；
   若无 `attributes`（如 Monkey.d 经济源样本），自动降级为“主图视觉识别 -> 标题材质词兜底”；
2. 廓形、鞋头、领型/跟型、主色与细节：以多模态视觉模型输出为主导，并经统一词典强收敛；
3. 低置信度或核心字段大面积缺失时标记 `TagStatus.LOW_CONFIDENCE`，不瞎猜默认值。
"""

import json
from typing import Any

from app.config.constants import CategoryRoot, TagStatus
from app.infrastructure.llm.prompt_loader import load_prompt
from app.infrastructure.logging.logger import logger
from app.schemas.tagging_schema import EcomVisionTagOutput
from app.tagging.vision_client import (
    VisionClient,
    VisionClientError,
    converge_detail_tags,
    converge_tag_value,
)

_MATERIAL_ATTR_KEYS = ("帮面材质", "鞋面材质", "面料", "材质", "主面料成分", "面料材质", "里料材质")


def extract_material_from_attributes(
    attributes: dict[str, Any] | None,
    allowed_materials: list[str],
) -> str | None:
    """从 Zen Studio 商品 attributes 字典中优先提取并收敛标准材质标签。"""
    if not attributes or not allowed_materials:
        return None
    for key, val in attributes.items():
        if any(mk in str(key) for mk in _MATERIAL_ATTR_KEYS):  #材质位置分类
            matched = converge_tag_value(str(val), allowed_materials)  # 收敛标准材质标签
            if matched:
                return matched
    return None


def extract_material_from_title(title: str | None, allowed_materials: list[str]) -> str | None:
    """经济源兜底：从商品标题中扫描命中的标准材质词。"""
    if not title or not allowed_materials:
        return None
    return converge_tag_value(title, allowed_materials)


class EcomFusionTagger:
    """淘宝/天猫电商商品融合打标器
    材质特征特殊处理，其余特征交给视觉大模型处理
    """

    def __init__(self, vision_client: VisionClient | None = None) -> None:
        self._vision = vision_client or VisionClient()

    async def tag_product(
        self,
        *,
        image_url: str,
        category_root: CategoryRoot,
        taxonomy: dict[str, list[str]],
        title: str | None = None,
        attributes: dict[str, Any] | None = None,
    ) -> EcomVisionTagOutput:
        """执行单件电商商品的主图视觉识别 + 属性融合 + 词典收敛。"""
        system_prompt = load_prompt(
            "tagging_ecom_v1",
            category_root=category_root.value,
            taxonomy_json=json.dumps(taxonomy, ensure_ascii=False, indent=2),
        )
        user_prompt = f"商品标题参考：{title or '无'}\n请按两步法规则分析这张商品主图并输出 JSON。"

        try:
            raw = await self._vision.analyze_image(
                image_source=image_url,
                system_prompt=system_prompt,
                user_prompt=user_prompt,
            )
        except VisionClientError as exc:
            logger.error(f"[EcomTagger] 视觉打标失败 image={image_url}: {exc}")
            return EcomVisionTagOutput(vision_desc="", tag_status=TagStatus.FAILED)

        allowed_materials = taxonomy.get("material_primary", [])
        # 材质优先级：attributes 明确参数 > 视觉识别 > 标题材质词兜底
        attr_material = extract_material_from_attributes(attributes, allowed_materials)  #attributes 明确参数收敛
        vision_material = converge_tag_value(raw.get("material_primary"), allowed_materials) #视觉识别收敛
        title_material = extract_material_from_title(title, allowed_materials)  #标题中扫描命中的标准材质词收敛
        final_material = attr_material or vision_material or title_material #材质三选一

        sub_style = converge_tag_value(raw.get("sub_style"), taxonomy.get("sub_style", [])) #特征收敛
        shape_feature = converge_tag_value(raw.get("shape_feature"), taxonomy.get("shape_feature", []))  # 廓形特征收敛
        structure_feature = converge_tag_value(
            raw.get("structure_feature"), taxonomy.get("structure_feature", [])
        )  # 结构特征收敛
        color_primary = converge_tag_value(raw.get("color_primary"), taxonomy.get("color_primary", []))  # 主色收敛
        detail_tags = converge_detail_tags(raw.get("detail_tags"), taxonomy.get("detail_tag", [])) #细节标签收敛
        vision_desc = str(raw.get("vision_desc") or "").strip()[:300]   #画面描述

        confidence = str(raw.get("confidence") or "high").strip().lower()  # 置信度
        core_filled = sum(1 for x in (sub_style, shape_feature, color_primary, final_material) if x)
        tag_status = (
            TagStatus.LOW_CONFIDENCE  #打标结果状态
            if confidence == "low" or core_filled < 2  # 置信度低或核心字段填充少于2个
            else TagStatus.SUCCESS
        )

        return EcomVisionTagOutput(
            vision_desc=vision_desc,
            sub_style=sub_style,
            shape_feature=shape_feature,
            structure_feature=structure_feature,
            color_primary=color_primary,
            material_primary=final_material,
            detail_tags=detail_tags,
            tag_status=tag_status,
        )
