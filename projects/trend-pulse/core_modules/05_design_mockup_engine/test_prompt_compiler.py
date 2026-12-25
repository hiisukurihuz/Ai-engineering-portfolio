"""Step 7 核心手敲模块 TDD 验收测试：`prompt_compiler.py`。

完成 `backend/app/design/prompt_compiler.py` 中的 3 个核心函数后，
运行 `pytest tests/test_prompt_compiler.py` 应全部绿灯通过。
"""

import pytest

from app.config.constants import CategoryRoot, MockupGenerationMode, MockupRenderStyle
from app.design.prompt_compiler import (
    compile_industrial_prompt,
    decide_generation_mode,
    translate_tags_to_en,
)
from app.schemas.analysis_schema import DesignBriefTags


@pytest.fixture()
def shoes_prompt_mapping() -> dict[tuple[str, str], str]:
    """模拟 `design_tag_taxonomy.prompt_en_mapping` 女鞋映射子集。"""
    return {
        ("sub_style", "玛丽珍"): "Mary Jane shoe with front strap",
        ("sub_style", "芭蕾平底"): "ballet flat",
        ("shape_feature", "方头"): "square-toe profile",
        ("shape_feature", "圆头"): "round-toe profile",
        ("structure_feature", "粗中跟"): "mid block heel",
        ("structure_feature", "平底"): "flat sole under 2cm",
        ("color_primary", "安可拉红"): "encarnado deep red",
        ("color_primary", "黑色"): "black",
        ("material_primary", "漆皮"): "patent leather high gloss",
        ("material_primary", "翻毛皮"): "suede leather texture",
        ("detail_tag", "金属扣"): "metal buckle",
        ("detail_tag", "一字带"): "single ankle strap",
    }


@pytest.fixture()
def clothing_prompt_mapping() -> dict[tuple[str, str], str]:
    """模拟 `design_tag_taxonomy.prompt_en_mapping` 女装映射子集。"""
    return {
        ("sub_style", "西装"): "tailored blazer",
        ("shape_feature", "修身X型"): "fitted X-silhouette with defined waist",
        ("structure_feature", "V领"): "V-neckline",
        ("color_primary", "米白奶油白"): "cream off-white",
        ("material_primary", "粗花呢"): "tweed fabric",
        ("detail_tag", "撞色包边"): "contrast piping",
    }


def test_decide_mode_text2img_without_reference() -> None:
    """无参考图时固定路由为纯文生图 TEXT2IMG。"""
    tags = DesignBriefTags(sub_style="玛丽珍", shape_feature="方头")
    mode, changed, reason = decide_generation_mode(
        tags,
        tags,
        has_reference_image=False,
    )
    assert mode == MockupGenerationMode.TEXT2IMG
    assert changed == []
    assert reason


def test_decide_mode_edit_when_only_appearance_changed() -> None:
    """有参考图且仅改动颜色/材质/细节时，路由为 IMG2IMG_EDIT（锁住轮廓）。"""
    orig = DesignBriefTags(
        sub_style="玛丽珍",
        shape_feature="方头",
        structure_feature="粗中跟",
        color_primary="黑色",
        material_primary="平滑牛皮",
        detail_tags=["金属扣"],
    )
    curr = DesignBriefTags(
        sub_style="玛丽珍",
        shape_feature="方头",
        structure_feature="粗中跟",
        color_primary="安可拉红",
        material_primary="漆皮",
        detail_tags=["金属扣", "一字带"],
    )
    mode, changed, _ = decide_generation_mode(orig, curr, has_reference_image=True)
    assert mode == MockupGenerationMode.IMG2IMG_EDIT
    assert set(changed) == {"color_primary", "material_primary", "detail_tags"}


@pytest.mark.parametrize("changed_field,new_val", [
    ("sub_style", "玛丽珍"),
    ("shape_feature", "方头"),
    ("structure_feature", "粗中跟"),
])
def test_decide_mode_redesign_when_structural_dim_changed(
    changed_field: str,
    new_val: str,
) -> None:
    """有参考图且任意硬结构维度变更时，路由为 IMG2IMG_REDESIGN（防轮廓锁死）。"""
    orig = DesignBriefTags(
        sub_style="芭蕾平底",
        shape_feature="圆头",
        structure_feature="平底",
        color_primary="黑色",
    )
    curr = orig.model_copy(update={changed_field: new_val})
    mode, changed, _ = decide_generation_mode(orig, curr, has_reference_image=True)
    assert mode == MockupGenerationMode.IMG2IMG_REDESIGN
    assert changed_field in changed


def test_decide_mode_none_original_and_force_override() -> None:
    """无原始标签对比但有参考图时默认 EDIT；传入 force_mode 时强制覆盖。"""
    curr = DesignBriefTags(sub_style="玛丽珍", color_primary="安可拉红")
    mode_default, _, _ = decide_generation_mode(None, curr, has_reference_image=True)
    assert mode_default == MockupGenerationMode.IMG2IMG_EDIT

    mode_forced, _, _ = decide_generation_mode(
        None,
        curr,
        has_reference_image=True,
        force_mode=MockupGenerationMode.TEXT2IMG,
    )
    assert mode_forced == MockupGenerationMode.TEXT2IMG


def test_translate_tags_to_en_full_hit_and_fallback(
    shoes_prompt_mapping: dict[tuple[str, str], str],
) -> None:
    """校验 6 维映射命中、detail_tag 单数键读取、去重保序与未命中标签记录。"""
    tags = DesignBriefTags(
        sub_style="玛丽珍",
        shape_feature="方头",
        structure_feature="粗中跟",
        color_primary="安可拉红",
        material_primary="漆皮",
        detail_tags=["金属扣", "一字带", "金属扣", "未知手工编织边"],
    )
    mapped, unmapped = translate_tags_to_en(tags, shoes_prompt_mapping)
    assert mapped["sub_style"] == "Mary Jane shoe with front strap"
    assert mapped["shape_feature"] == "square-toe profile"
    assert mapped["structure_feature"] == "mid block heel"
    assert mapped["color_primary"] == "encarnado deep red"
    assert mapped["material_primary"] == "patent leather high gloss"
    assert mapped["detail_tags"] == ["metal buckle", "single ankle strap"] or (
        "metal buckle" in mapped["detail_tags"] and "single ankle strap" in mapped["detail_tags"]
    )
    assert len([x for x in mapped["detail_tags"] if x == "metal buckle"]) == 1
    assert any("未知手工编织边" in item for item in unmapped)


def test_translate_tags_to_en_handles_empty_fields(
    shoes_prompt_mapping: dict[tuple[str, str], str],
) -> None:
    """空值字段不会报错，也不会误记入 unmapped_tags。"""
    tags = DesignBriefTags(sub_style="玛丽珍", shape_feature=None, detail_tags=[])
    mapped, unmapped = translate_tags_to_en(tags, shoes_prompt_mapping)
    assert mapped["sub_style"] == "Mary Jane shoe with front strap"
    assert unmapped == []


def test_compile_industrial_prompt_shoes_studio_and_craft_fixes(
    shoes_prompt_mapping: dict[tuple[str, str], str],
) -> None:
    """女鞋 + 白底棚拍应输出三视图排版、纯白去模特指令、英文制版词与差评工艺提示。"""
    orig = DesignBriefTags(
        sub_style="玛丽珍",
        shape_feature="方头",
        structure_feature="粗中跟",
        color_primary="黑色",
        material_primary="漆皮",
        detail_tags=["金属扣"],
    )
    curr = orig.model_copy(update={"color_primary": "安可拉红", "detail_tags": ["金属扣", "一字带"]})

    res = compile_industrial_prompt(
        category_root=CategoryRoot.WOMEN_SHOES,
        selected_tags=curr,
        original_tags=orig,
        prompt_mapping=shoes_prompt_mapping,
        render_style=MockupRenderStyle.STUDIO,
        selected_fixes=["后跟加软垫包边防磨脚", "搭扣下预留松紧带适配高脚背"],
        has_reference_image=True,
    )
    prompt_lower = res.compiled_prompt.lower()
    assert res.generation_mode == MockupGenerationMode.IMG2IMG_EDIT
    assert "45-degree" in prompt_lower and "top-down" in prompt_lower
    assert "#ffffff" in prompt_lower or "white background" in prompt_lower
    assert "no human model" in prompt_lower
    assert "mary jane shoe with front strap" in prompt_lower
    assert "square-toe profile" in prompt_lower
    assert "encarnado deep red" in prompt_lower
    assert "padded heel collar" in prompt_lower
    assert "elastic gusset" in prompt_lower
    assert "human model" in res.negative_prompt.lower()


def test_compile_industrial_prompt_clothing_sketch_and_redesign_diff(
    clothing_prompt_mapping: dict[tuple[str, str], str],
    shoes_prompt_mapping: dict[tuple[str, str], str],
) -> None:
    """女装 + 黑白线稿应包含平涂 CAD 指令，且 EDIT 与 REDESIGN 的参考图约束文案有明确区分。"""
    clothing_tags = DesignBriefTags(
        sub_style="西装",
        shape_feature="修身X型",
        structure_feature="V领",
        color_primary="米白奶油白",
        material_primary="粗花呢",
        detail_tags=["撞色包边"],
    )
    sketch_res = compile_industrial_prompt(
        category_root=CategoryRoot.WOMEN_CLOTHING,
        selected_tags=clothing_tags,
        prompt_mapping=clothing_prompt_mapping,
        render_style=MockupRenderStyle.SKETCH,
        has_reference_image=False,
    )
    sketch_lower = sketch_res.compiled_prompt.lower()
    assert sketch_res.generation_mode == MockupGenerationMode.TEXT2IMG
    assert "flat sketch" in sketch_lower or "cad" in sketch_lower
    assert "ghost-mannequin" in sketch_lower or "back construction" in sketch_lower
    assert "tailored blazer" in sketch_lower
    assert "photorealistic" in sketch_res.negative_prompt.lower()

    # 对比 EDIT vs REDESIGN 提示词差异
    orig_shoe = DesignBriefTags(sub_style="芭蕾平底", shape_feature="圆头", structure_feature="平底")
    edit_shoe = orig_shoe.model_copy(update={"color_primary": "安可拉红"})
    redesign_shoe = orig_shoe.model_copy(update={"shape_feature": "方头", "structure_feature": "粗中跟"})

    edit_res = compile_industrial_prompt(
        category_root=CategoryRoot.WOMEN_SHOES,
        selected_tags=edit_shoe,
        original_tags=orig_shoe,
        prompt_mapping=shoes_prompt_mapping,
        has_reference_image=True,
    )
    redesign_res = compile_industrial_prompt(
        category_root=CategoryRoot.WOMEN_SHOES,
        selected_tags=redesign_shoe,
        original_tags=orig_shoe,
        prompt_mapping=shoes_prompt_mapping,
        has_reference_image=True,
    )
    assert edit_res.generation_mode == MockupGenerationMode.IMG2IMG_EDIT
    assert redesign_res.generation_mode == MockupGenerationMode.IMG2IMG_REDESIGN
    assert edit_res.compiled_prompt != redesign_res.compiled_prompt
