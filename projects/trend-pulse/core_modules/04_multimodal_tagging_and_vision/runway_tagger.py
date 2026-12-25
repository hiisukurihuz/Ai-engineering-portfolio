"""国际大牌秀场图多模态打标器（Details 特写分类 + Collection 全身图鞋履遮挡门控）。

核心防污染规则（对应架构铁律三）：
1. Details 特写图：先判主体，包袋/墨镜/首饰一律标 `accessory_ignored` 并清空鞋服标签；
   鞋履特写强制 `footwear_visible = True` 并用女鞋词典高精度收敛；
2. Collection 全身图：强制校验 `footwear_visible` 布尔门控——若模特脚部被长裙/阔腿裤遮挡，
   即便 VLM 误标 `both` 或 `women_shoes`，代码层也会强制纠正为 `women_clothing` 且
   `footwear_visible = False`，彻底杜绝盲猜污染女鞋趋势统计。
"""

import json
from typing import Literal

from app.config.constants import TagStatus
from app.infrastructure.llm.prompt_loader import load_prompt
from app.infrastructure.logging.logger import logger
from app.schemas.tagging_schema import RunwayVisionTagOutput
from app.tagging.vision_client import (
    VisionClient,
    VisionClientError,
    converge_detail_tags,
    converge_tag_value,
)

_VALID_FOCUS_CATEGORIES = {"women_clothing", "women_shoes", "both", "accessory_ignored"}

class RunwayTagger:
    """国际大牌秀场图多模态打标器（可见性门控 + 配饰噪音隔离）"""
    def __init__(self, vision_client: VisionClient | None = None) -> None:
        self._vision = vision_client or VisionClient()

    async def tag_look(
        self,
        *,
        image_url: str,
        section_type: Literal["collection", "details"],
        clothing_taxonomy: dict[str, list[str]],  #标准服装词典
        shoes_taxonomy: dict[str, list[str]],    #标准鞋类词典
    ) -> RunwayVisionTagOutput:
        """分析单张秀场图,输出 经门控校验与词典收敛 的标准标签。"""
        system_prompt = load_prompt(
            "tagging_runway_v1",
            section_type=section_type,
            clothing_taxonomy_json=json.dumps(clothing_taxonomy, ensure_ascii=False, indent=2),
            shoes_taxonomy_json=json.dumps(shoes_taxonomy, ensure_ascii=False, indent=2),
        )
        user_prompt = f"这是一张大牌秀场 {section_type} 分区图片，请严格按门控规则输出 JSON。"

        try:
            raw = await self._vision.analyze_image(
                image_source=image_url,
                system_prompt=system_prompt,
                user_prompt=user_prompt,
            )  #多模态分析并返回字典结果
        except VisionClientError as exc:
            logger.error(f"[RunwayTagger] 秀场图打标失败 image={image_url}: {exc}")
            return RunwayVisionTagOutput(
                vision_desc="",
                focus_category="women_clothing",
                footwear_visible=False,
                tag_status=TagStatus.FAILED,
            )
        #视觉返回结果
        vision_desc = str(raw.get("vision_desc") or "").strip()[:300]  # 视觉描述
        avant_garde_notes = str(raw.get("avant_garde_notes") or "").strip()[:300] or None  #先锋搭配或特殊结构亮点

        raw_focus = str(raw.get("focus_category") or "women_clothing").strip().lower()  #画面主体归属
        focus_category = raw_focus if raw_focus in _VALID_FOCUS_CATEGORIES else "women_clothing"
        footwear_visible = bool(raw.get("footwear_visible", False))  # 鞋履可见性

        # 门控规则1：纯配饰/包袋特写直接隔离，清空所有鞋服统计标签
        if focus_category == "accessory_ignored":
            return RunwayVisionTagOutput(
                vision_desc=vision_desc,
                focus_category="accessory_ignored",
                footwear_visible=False,
                avant_garde_notes=avant_garde_notes,
                tag_status=TagStatus.SUCCESS,
            )

        # 门控规则 2：Details 分区按主体明确 footwear_visible
        if section_type == "details":
            if focus_category == "women_shoes":
                footwear_visible = True
            else:
                focus_category = "women_clothing"
                footwear_visible = False

        # 门控规则 3：Collection 全身图若脚部遮挡，严禁标为 women_shoes 或 both
        elif not footwear_visible and focus_category in {"women_shoes", "both"}:
            logger.info(
                f"[RunwayTagger] 触发遮挡门控修正: section=collection footwear_visible=False "
                f"focus {focus_category} -> women_clothing"
            )
            focus_category = "women_clothing"

        #全部处理完后，收敛至受控词表
        #等模型判完 focus_category，active_taxonomy做强收敛——保证鞋履特写只用女鞋词典校验，服装造型只用女装词典校验
        active_taxonomy = shoes_taxonomy if focus_category == "women_shoes" else clothing_taxonomy

        #active_taxonomy.get("sub_style", [])为合法性检查白名单，不符合名单时返回None  防污染：筛掉脏词、统一同义词
        sub_style = converge_tag_value(raw.get("sub_style"), active_taxonomy.get("sub_style", []))
        shape_feature = converge_tag_value(raw.get("shape_feature"), active_taxonomy.get("shape_feature", []))
        structure_feature = converge_tag_value(
            raw.get("structure_feature"), active_taxonomy.get("structure_feature", [])
        )
        color_primary = converge_tag_value(raw.get("color_primary"), active_taxonomy.get("color_primary", []))
        material_primary = converge_tag_value(
            raw.get("material_primary"), active_taxonomy.get("material_primary", [])
        )
        detail_tags = converge_detail_tags(raw.get("detail_tags"), active_taxonomy.get("detail_tag", []))

        confidence = str(raw.get("confidence") or "high").strip().lower()
        core_filled = sum(1 for x in (sub_style, shape_feature, color_primary, material_primary) if x)
        tag_status = (
            TagStatus.LOW_CONFIDENCE
            if confidence == "low" or core_filled < 2
            else TagStatus.SUCCESS
        )

        return RunwayVisionTagOutput(
            vision_desc=vision_desc,
            focus_category=focus_category,  # type: ignore[arg-type]
            footwear_visible=footwear_visible,
            sub_style=sub_style,
            shape_feature=shape_feature,
            structure_feature=structure_feature,
            color_primary=color_primary,
            material_primary=material_primary,
            detail_tags=detail_tags,
            avant_garde_notes=avant_garde_notes,
            tag_status=tag_status,
        )














