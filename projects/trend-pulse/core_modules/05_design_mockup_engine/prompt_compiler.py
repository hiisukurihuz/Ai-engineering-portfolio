"""二期工业制版 Prompt 编译器与改款模式路由器

核心职责：
1. `decide_generation_mode`：对比修改前后 6 维标签，自动区分
   - 纯文生（text2img）
   - 参考图保结构换色/换料/改细节（img2img_edit）
   - 硬廓形/鞋头/跟型跨结构改款重绘（img2img_redesign）
2. `translate_tags_to_en`：查询 `design_tag_taxonomy.prompt_en_mapping` 确定性翻译中文受控标签，
   同时兜底未命中词条与细节标签去重；
3. `compile_industrial_prompt`：组装单张 2K 三视图白底棚拍 / 黑白结构线稿工业制版 Prompt、
   负向约束与差评工艺改良视觉提示。
"""

from typing import Any

from app.config.constants import CategoryRoot, MockupGenerationMode, MockupRenderStyle
from app.schemas.analysis_schema import DesignBriefTags
from app.schemas.design_schema import CompiledPromptResult

# 决定“硬结构/版型轮廓”的维度：改动其中任意一项时，图生图必须切到 redesign 避免轮廓锁死
STRUCTURAL_DIMENSIONS: tuple[str, ...] = ("sub_style", "shape_feature", "structure_feature")

# 仅影响“色系/材质/装饰细节”的外观维度：改动时可保持参考图版型做 edit
APPEARANCE_DIMENSIONS: tuple[str, ...] = ("color_primary", "material_primary", "detail_tags")

# 单值标签维度（字段名与 design_tag_taxonomy.dimension_key 一致）
SINGLE_VALUE_DIMENSIONS: tuple[str, ...] = (
    "sub_style",
    "shape_feature",
    "structure_feature",
    "color_primary",
    "material_primary",
)

# 女鞋单张 2K 三视图打样板排版约束
SHOES_MULTIVIEW_LAYOUT_EN = (
    "single 2K technical product sample sheet showing 3 views of the exact same shoe side by side: "
    "45-degree outer three-quarter hero view, flat lateral side profile showing heel height and last curvature, "
    "and top-down view showing toe box shape and strap placement"
)

# 女装单张 2K 三视图打样板排版约束
CLOTHING_MULTIVIEW_LAYOUT_EN = (
    "single 2K technical garment sample sheet showing 3 panels of the exact same garment: "
    "front ghost-mannequin full view, back construction view showing seams and closure, "
    "and close-up fabric texture inset"
)

# 纯白无影棚拍实物打样风格约束
STUDIO_STYLE_EN = (
    "commercial studio product photography on pure seamless #FFFFFF white background, "
    "even diffused studio lighting with accurate color and realistic material texture, "
    "no human model, no feet or skin visible, clean crisp edges, industrial pattern-making reference"
)

# 黑白工业打版平涂结构线稿风格约束
SKETCH_STYLE_EN = (
    "black-and-white technical fashion flat sketch CAD line drawing on pure white #FFFFFF background, "
    "clean monochrome ink linework, clear construction seams, topstitching and hardware outlines, "
    "flat 2D orthographic CAD style, no color fill, no heavy shading, no photorealistic rendering"
)

# 负向提示词约束（按渲染风格区分）    约束作图模型产生不必要的元素
STUDIO_NEGATIVE_EN = (
    "human model, legs, feet, face, mannequin head, street background, cluttered props, "
    "heavy colored shadows, watermark, blurry details, inconsistent views"
)
SKETCH_NEGATIVE_EN = (
    "photorealistic, color gradient, 3D shading, human body, background scenery, "
    "blurry lines, watermark, decorative text"
)

# 常见竞品差评工艺改良词 -> 英文视觉制版提示映射（供 compile_industrial_prompt 注入）
PAINPOINT_CRAFT_EN_RULES: list[tuple[tuple[str, ...], str]] = [
    (("磨脚", "后跟", "软垫", "包边"), "padded heel collar lining with smooth rolled edge"),
    (("松紧", "高脚背", "卡脚", "紧"), "hidden elastic gusset under strap for instep comfort"),
    (("偏窄", "挤脚", "加宽", "宽楦"), "comfort-fit slightly widened forefoot last"),
    (("防滑", "鞋底", "滑"), "textured anti-slip rubber outsole tread"),
    (("透肉", "透", "内衬", "里布"), "opaque double-layer inner lining construction"),
    (("掉跟", "不跟脚"), "contoured heel cup with secure ankle strap geometry"),
]


def _normalize_str(val: str | None) -> str:
    """统一清理单值标签首尾空白，None 归一为空串便于对比。"""
    return (val or "").strip()

def _normalize_detail_set(tags: list[str] | None) -> set[str]:
    """将细节标签列表规整为去空集合，避免仅因勾选顺序不同误判为变更。"""
    return {t.strip() for t in (tags or []) if t and t.strip()}

def _extract_craft_cues(selected_fixes: list[str] | None) -> list[str]:
    """按 常见竞品差评工艺改良词 从中文差评改良项提取去重后的英文工艺短语。"""
    if not selected_fixes:
        return []
    cues: list[str] = []
    seen: set[str] = set()
    for fix_text in selected_fixes:
        cleaned = _normalize_str(fix_text)
        if not cleaned:
            continue
        for keywords, en_cue in PAINPOINT_CRAFT_EN_RULES:
            if any(kw in cleaned for kw in keywords) and en_cue not in seen:
                seen.add(en_cue)
                cues.append(en_cue)
    return cues


def decide_generation_mode(
    original_tags: DesignBriefTags | None,  # 修改前的 6 维标签
    selected_tags: DesignBriefTags,  # 修改后的 6 维标签
    *,
    has_reference_image: bool,  # 是否启用参考原图
    force_mode: MockupGenerationMode | None = None,  # 强制生图模式
) -> tuple[MockupGenerationMode, list[str], str]:
    """根据参考图存在性及前后 6 维标签差异，决定生图路由模式。
    """
    changed_dimensions: list[str] = []  # 改动的维度列表
    if original_tags is not None:
        for dim in SINGLE_VALUE_DIMENSIONS:
            if _normalize_str(getattr(original_tags, dim)) != _normalize_str(getattr(selected_tags, dim)):
                changed_dimensions.append(dim)  # 添加改动的维度
        if _normalize_detail_set(original_tags.detail_tags) != _normalize_detail_set(selected_tags.detail_tags):
            changed_dimensions.append("detail_tags")  # 添加细节标签改动

    if force_mode is not None:
        return force_mode, changed_dimensions, f"已显式指定生图模式：{force_mode.value}"

    if not has_reference_image:
        return (
            MockupGenerationMode.TEXT2IMG,  # 纯结构化词条文生图
            changed_dimensions,
            "未启用参考原图，采用受控词条纯文生图模式",
        )

    if original_tags is None:
        return (
            MockupGenerationMode.IMG2IMG_EDIT,
            [],
            "基于参考原图直接出图，默认保版型换色换料并去除背景模特",
        )

    structural_hits = [dim for dim in changed_dimensions if dim in STRUCTURAL_DIMENSIONS]  # 硬结构维度变更
    if structural_hits:
        return (
            MockupGenerationMode.IMG2IMG_REDESIGN,  #硬廓形/鞋头/跟型跨结构改款重绘
            changed_dimensions,
            f"检测到硬结构维度变更（{', '.join(structural_hits)}），切换跨结构重绘模式防止原图轮廓锁死",
        )

    if changed_dimensions:
        reason = f"仅变更外观维度（{', '.join(changed_dimensions)}），启用保结构换色换料模式"
    else:
        reason = "特征标签相对参考图无变更，提取原图主体转为标准纯白三视图"
    return MockupGenerationMode.IMG2IMG_EDIT, changed_dimensions, reason


def translate_tags_to_en(
    selected_tags: DesignBriefTags,  #用户选拉的标签
    prompt_mapping: dict[tuple[str, str], str],
) -> tuple[dict[str, Any], list[str]]:
    """将 6 维中文受控标签查词典翻译为英文工业制版短语。
    """
    mapped: dict[str, Any] = {}  # 已映射的标签
    unmapped: list[str] = []  # 未映射的标签,词典缺口审计与兜底追踪：前端传参或llm识别出词典外新词时做记录的同时，优雅降级不报错

    # 1. 映射 5 个单值维度
    for dim in SINGLE_VALUE_DIMENSIONS:
        raw_val = _normalize_str(getattr(selected_tags, dim))
        if not raw_val:
            continue
        phrase = (prompt_mapping.get((dim, raw_val)) or "").strip()
        if phrase:
            mapped[dim] = phrase
        else:
            unmapped.append(f"{dim}:{raw_val}")
            mapped[dim] = raw_val  # 兜底保留原词，避免静默丢弃用户选择

    # 2. 映射多选细节维度（注意数据库词典中的 dimension_key 为单数 "detail_tag"）
    detail_phrases: list[str] = []
    seen_raw: set[str] = set()
    seen_phrases: set[str] = set()
    for item in selected_tags.detail_tags or []:
        cleaned = _normalize_str(item)
        if not cleaned or cleaned in seen_raw:
            continue
        seen_raw.add(cleaned)
        phrase = (prompt_mapping.get(("detail_tag", cleaned)) or "").strip()
        if phrase:
            if phrase not in seen_phrases:
                seen_phrases.add(phrase)
                detail_phrases.append(phrase)
        else:
            unmapped.append(f"detail_tag:{cleaned}")

    mapped["detail_tags"] = detail_phrases
    return mapped, unmapped


def compile_industrial_prompt(
    *,
    category_root: CategoryRoot,
    selected_tags: DesignBriefTags,  # 用户选拉的标签
    prompt_mapping: dict[tuple[str, str], str],
    render_style: MockupRenderStyle = MockupRenderStyle.STUDIO,
    original_tags: DesignBriefTags | None = None,
    selected_fixes: list[str] | None = None,
    has_reference_image: bool = False,
    force_mode: MockupGenerationMode | None = None,
) -> CompiledPromptResult:
    """编译工业打样生图 Prompt、负向提示词与模式路由结果。
    """
    mode, changed_dims, mode_reason = decide_generation_mode(  # 决定生图模式
        original_tags,
        selected_tags,
        has_reference_image=has_reference_image,  # 是否启用参考原图
        force_mode=force_mode,  # 强制生图模式
    )
    mapped_phrases, unmapped_tags = translate_tags_to_en(selected_tags, prompt_mapping)

    # 1. 按一级品类选择单张 2K 三视图排版约束
    layout_en = (
        SHOES_MULTIVIEW_LAYOUT_EN
        if category_root == CategoryRoot.WOMEN_SHOES   # 女鞋
        else CLOTHING_MULTIVIEW_LAYOUT_EN  # 女装
    )

    # 2. 按渲染风格选择正文风格指令与负向约束
    if render_style == MockupRenderStyle.SKETCH:
        style_en, negative_en = SKETCH_STYLE_EN, SKETCH_NEGATIVE_EN
    else:
        style_en, negative_en = STUDIO_STYLE_EN, STUDIO_NEGATIVE_EN

    # 3. 按固定顺序拼接 6 维英文制版特征（保证确定性，便于评测与复现）
    spec_parts: list[str] = []
    for dim in SINGLE_VALUE_DIMENSIONS:  # 遍历单值维度
        val = mapped_phrases.get(dim)  # 获取维度值
        if val:
            spec_parts.append(str(val))
    detail_list = mapped_phrases.get("detail_tags") or []
    if detail_list:
        spec_parts.extend(str(d) for d in detail_list)

    # 4. 提取竞品差评工艺改良视觉提示
    craft_cues = _extract_craft_cues(selected_fixes)

    # 5. 根据图生图路由模式注入差异化参考图控制指令
    mode_directive = ""
    if mode == MockupGenerationMode.IMG2IMG_EDIT:
        mode_directive = (
            "Reference edit rule: strictly preserve the silhouette, proportions, and structural geometry "
            "from the reference image, completely remove any human model and original background, "
            "and apply only the target color, material texture, and detail updates"
        )
    elif mode == MockupGenerationMode.IMG2IMG_REDESIGN:
        mode_directive = (
            "Reference redesign rule: override the reference silhouette with the new target style, "
            "shape, and structural specifications above; keep only subtle aesthetic mood from the "
            "reference image and render a completely new model-free multi-view structure"
        )

    # 6. 分段拼装最终 Prompt
    sections: list[str] = [layout_en]
    if spec_parts:  #
        sections.append(f"Product specifications: {', '.join(spec_parts)}")
    if craft_cues:  #差评提示
        sections.append(f"Craft and ergonomic refinements: {', '.join(craft_cues)}")
    if mode_directive:  # 模式指令
        sections.append(mode_directive)
    sections.append(style_en)

    return CompiledPromptResult(
        compiled_prompt=". ".join(sections) + ".",
        negative_prompt=negative_en,     # 负向提示词单独返回一个字段，不同生图引擎协议不同，先结构化分离实现解耦，再按引擎适配
        generation_mode=mode,
        mode_reason=mode_reason,
        changed_dimensions=changed_dims,
        mapped_phrases=mapped_phrases,
        unmapped_tags=unmapped_tags,
    )

