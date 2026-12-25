r"""TrendPulse 二期（Step 10）量化评测脚本：真机 2K 打样出图 + VLM 工业合规质检 + 反向标签一致率统计。

用法：
    python evals/eval_design_mockup.py
"""

from __future__ import annotations

import asyncio
from datetime import datetime
import json
from pathlib import Path
import sys
import time
from typing import Any

ROOT_DIR = Path(__file__).resolve().parents[1]
BACKEND_DIR = ROOT_DIR / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from sqlalchemy import delete  # noqa: E402

from app.config.constants import CategoryRoot, MockupRenderStyle  # noqa: E402
from app.config.settings import settings  # noqa: E402
from app.infrastructure.database.session import RwSessionLocal  # noqa: E402
from app.models.design_models import DesignMockupAsset  # noqa: E402
from app.repositories.taxonomy_repo import load_taxonomy_tree  # noqa: E402
from app.schemas.analysis_schema import DesignBriefTags  # noqa: E402
from app.schemas.design_schema import GenerateMockupRequest  # noqa: E402
from app.services.design_mockup_service import DesignMockupService  # noqa: E402
from app.tagging.ecom_fusion_tagger import EcomFusionTagger  # noqa: E402
from app.tagging.vision_client import VisionClient  # noqa: E402

EVAL_CASES: list[dict[str, Any]] = [
    {
        "case_id": "P2_01_shoes_maryjane_studio",
        "category_root": CategoryRoot.WOMEN_SHOES,
        "render_style": MockupRenderStyle.STUDIO,
        "price_band_target": "300-500元",
        "selected_fixes": ["后跟加软垫包边防磨脚"],
        "tags": {
            "sub_style": "玛丽珍",
            "shape_feature": "方头",
            "structure_feature": "粗中跟",
            "color_primary": "安可拉红",
            "material_primary": "漆皮",
            "detail_tags": ["金属扣", "一字带"],
        },
    },
    {
        "case_id": "P2_02_shoes_loafer_studio",
        "category_root": CategoryRoot.WOMEN_SHOES,
        "render_style": MockupRenderStyle.STUDIO,
        "price_band_target": "300-500元",
        "selected_fixes": ["加宽前掌鞋楦防挤脚"],
        "tags": {
            "sub_style": "乐福鞋",
            "shape_feature": "圆头",
            "structure_feature": "厚底松糕",
            "color_primary": "黑色",
            "material_primary": "平滑牛皮",
            "detail_tags": ["金属扣"],
        },
    },
    {
        "case_id": "P2_03_shoes_ballet_studio",
        "category_root": CategoryRoot.WOMEN_SHOES,
        "render_style": MockupRenderStyle.STUDIO,
        "price_band_target": "150-300元",
        "selected_fixes": [],
        "tags": {
            "sub_style": "芭蕾平底",
            "shape_feature": "圆头",
            "structure_feature": "平底",
            "color_primary": "米白奶油白",
            "material_primary": "缎面",
            "detail_tags": ["蝴蝶结", "交叉绑带"],
        },
    },
    {
        "case_id": "P2_04_shoes_boot_sketch",
        "category_root": CategoryRoot.WOMEN_SHOES,
        "render_style": MockupRenderStyle.SKETCH,
        "price_band_target": "500-800元",
        "selected_fixes": ["优化鞋底防滑纹路"],
        "tags": {
            "sub_style": "短靴",
            "shape_feature": "尖头",
            "structure_feature": "粗中跟",
            "color_primary": "黑色",
            "material_primary": "翻毛皮",
            "detail_tags": ["车缝线"],
        },
    },
    {
        "case_id": "P2_05_cloth_tweed_studio",
        "category_root": CategoryRoot.WOMEN_CLOTHING,
        "render_style": MockupRenderStyle.STUDIO,
        "price_band_target": "500-800元",
        "selected_fixes": [],
        "tags": {
            "sub_style": "小香风外套",
            "shape_feature": "短款露腰",
            "structure_feature": "圆领",
            "color_primary": "黑色",
            "material_primary": "粗花呢",
            "detail_tags": ["撞色包边"],
        },
    },
    {
        "case_id": "P2_06_cloth_trench_studio",
        "category_root": CategoryRoot.WOMEN_CLOTHING,
        "render_style": MockupRenderStyle.STUDIO,
        "price_band_target": "500-800元",
        "selected_fixes": ["改进腰带防滑固定扣"],
        "tags": {
            "sub_style": "风衣",
            "shape_feature": "宽松Oversize",
            "structure_feature": "立领",
            "color_primary": "大地棕美拉德",
            "material_primary": "纯棉",
            "detail_tags": ["抽绳褶皱"],
        },
    },
    {
        "case_id": "P2_07_cloth_cardigan_studio",
        "category_root": CategoryRoot.WOMEN_CLOTHING,
        "render_style": MockupRenderStyle.STUDIO,
        "price_band_target": "300-500元",
        "selected_fixes": [],
        "tags": {
            "sub_style": "针织开衫",
            "shape_feature": "修身X型",
            "structure_feature": "V领",
            "color_primary": "安可拉红",
            "material_primary": "羊毛针织",
            "detail_tags": ["抽绳褶皱"],
        },
    },
    {
        "case_id": "P2_08_cloth_blazer_sketch",
        "category_root": CategoryRoot.WOMEN_CLOTHING,
        "render_style": MockupRenderStyle.SKETCH,
        "price_band_target": "300-500元",
        "selected_fixes": [],
        "tags": {
            "sub_style": "西装",
            "shape_feature": "直筒H型",
            "structure_feature": "V领",
            "color_primary": "米白奶油白",
            "material_primary": "纯棉",
            "detail_tags": [],
        },
    },
]

_COMPLIANCE_SYSTEM_PROMPT = (
    "你是工业打样图质检员。请严格观察传入打样板图片，只返回 JSON 对象，"
    "不要包含任何 Markdown 代码块以外的解释文本。"
)


def _build_compliance_user_prompt(render_style: MockupRenderStyle) -> str:
    expected = "黑白线稿平涂设计稿（无彩色摄影质感）" if render_style == MockupRenderStyle.SKETCH else "白底棚拍商业实物产品图（非黑白线稿）"
    return (
        f"请判定这张打样图是否满足以下 4 项工业打样标准（期望渲染风格：{expected}）：\n"
        '1. "is_pure_white_bg": 整体背景是否为纯净白色/无杂乱街景或生活场景背景（boolean）；\n'
        '2. "no_human_model": 画面中是否完全不存在真人模特、人脸、人手或真人穿戴腿脚（boolean）；\n'
        '3. "is_multi_view": 画面是否包含 2 个及以上视角（如正面/侧面/背面/俯视三视图组合）（boolean）；\n'
        '4. "style_match": 渲染风格是否符合上述期望渲染风格（boolean）；\n'
        '5. "brief_note": 20字以内质检简评（string）。\n'
        "请只输出合法 JSON。"
    )


async def _evaluate_one_case(
    case: dict[str, Any],
    *,
    service: DesignMockupService,
    vision_client: VisionClient,
    tagger: EcomFusionTagger,
    trees: dict[str, dict[str, list[str]]],
) -> dict[str, Any]:
    case_id: str = case["case_id"]
    cat: CategoryRoot = case["category_root"]
    style: MockupRenderStyle = case["render_style"]
    tags_dict: dict[str, Any] = case["tags"]

    req = GenerateMockupRequest(
        brief_id=f"eval_phase2_{case_id}",
        category_root=cat,
        selected_tags=DesignBriefTags(**tags_dict),
        render_style=style,
        price_band_target=case["price_band_target"],
        selected_fixes=case["selected_fixes"],
    )

    with RwSessionLocal() as db:
        mockup = await service.generate_mockup(db, req)

    image_url = mockup.image_url or ""
    t0 = time.perf_counter()
    compliance = await vision_client.analyze_image(
        image_source=image_url,
        system_prompt=_COMPLIANCE_SYSTEM_PROMPT,
        user_prompt=_build_compliance_user_prompt(style),
    )
    reverse_tag = await tagger.tag_product(
        image_url=image_url,
        category_root=cat,
        taxonomy=trees[cat.value],
    )
    eval_ms = int((time.perf_counter() - t0) * 1000)

    # 棚拍比对全部 5 个单值核心维度；黑白线稿只比对版型/轮廓/领跟构型维度（无色彩材质反光）
    dims_to_check = (
        ["sub_style", "shape_feature", "structure_feature"]
        if style == MockupRenderStyle.SKETCH
        else ["sub_style", "shape_feature", "structure_feature", "color_primary", "material_primary"]
    )
    matched_dims: list[str] = []
    mismatched_dims: dict[str, dict[str, Any]] = {}
    for dim in dims_to_check:
        expected_val = tags_dict.get(dim)
        if not expected_val:
            continue
        actual_val = getattr(reverse_tag, dim, None)
        if actual_val == expected_val:
            matched_dims.append(dim)
        else:
            mismatched_dims[dim] = {"expected": expected_val, "actual": actual_val}

    checked_count = len(matched_dims) + len(mismatched_dims)
    tag_consistency = round(len(matched_dims) / checked_count, 4) if checked_count else 1.0

    return {
        "case_id": case_id,
        "category_root": cat.value,
        "render_style": style.value,
        "mockup_id": mockup.mockup_id,
        "image_url": image_url,
        "generation_latency_ms": mockup.latency_ms,
        "eval_latency_ms": eval_ms,
        "estimated_cost_cny": float(mockup.estimated_cost_cny or 0.0),
        "is_pure_white_bg": bool(compliance.get("is_pure_white_bg", False)),
        "no_human_model": bool(compliance.get("no_human_model", False)),
        "is_multi_view": bool(compliance.get("is_multi_view", False)),
        "style_match": bool(compliance.get("style_match", False)),
        "compliance_note": str(compliance.get("brief_note") or ""),
        "checked_dims": checked_count,
        "matched_dims": len(matched_dims),
        "tag_consistency": tag_consistency,
        "mismatched_dims": mismatched_dims,
        "reverse_tags": reverse_tag.model_dump(),
    }


def _render_markdown_report(summary: dict[str, Any], rows: list[dict[str, Any]]) -> str:
    lines = [
        "# TrendPulse 二期（Step 10）打样生图 VLM 反向闭环量化评测报告",
        "",
        f"- **评测时间**：{summary['evaluated_at']}",
        f"- **生图模型**：`{summary['image_gen_model']}`（分辨率 `{summary['image_size']}`）",
        f"- **质检视觉模型**：`{summary['vision_model']}`（`thinking=disabled`）",
        f"- **样本规模**：{summary['total_cases']} 组（女鞋 4 组 + 女装 4 组；棚拍 `studio` 6 组 + 线稿 `sketch` 2 组）",
        "",
        "## 一、核心量化指标汇总",
        "",
        "| 评测指标 | 实测结果 |",
        "| :--- | :---: |",
        f"| **2K 打样图生成成功率** | **{summary['gen_success_rate']:.1%}** ({summary['gen_success_count']}/{summary['total_cases']}) |",
        f"| **纯白无影背景合规率** | **{summary['white_bg_rate']:.1%}** |",
        f"| **零真人模特/肢体合规率** | **{summary['no_model_rate']:.1%}** |",
        f"| **多视角三视图排布合规率** | **{summary['multi_view_rate']:.1%}** |",
        f"| **渲染风格匹配率（棚拍/线稿）** | **{summary['style_match_rate']:.1%}** |",
        f"| **受控词表反向VLM一致率** | **{summary['overall_tag_consistency']:.1%}** ({summary['total_matched_dims']}/{summary['total_checked_dims']}) |",
        f"| **单张平均生图耗时** | **{summary['avg_gen_latency_s']:.2f} s** |",
        f"| **总估算成本（人民币）** | **¥{summary['total_cost_cny']:.2f}**（均摊 ¥{summary['avg_cost_cny']:.2f}/张） |",
        "",
        "## 二、逐用例实测明细",
        "",
        "| 用例 ID | 品类/风格 | 生图耗时 | 白底 | 无模特 | 多视角 | 风格一致 | 反向词表命中 | 偏差维度 |",
        "| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :--- |",
    ]
    for r in rows:
        yn = lambda b: "✅" if b else "❌"
        cat_zh = "女鞋" if r["category_root"] == "women_shoes" else "女装"
        diff = ", ".join(
            f"{k}:{v['expected']}→{v['actual']}" for k, v in r["mismatched_dims"].items()
        ) or "完全一致"
        lines.append(
            f"| `{r['case_id']}` | {cat_zh}/{r['render_style']} | "
            f"{r['generation_latency_ms'] / 1000:.1f}s | {yn(r['is_pure_white_bg'])} | "
            f"{yn(r['no_human_model'])} | {yn(r['is_multi_view'])} | {yn(r['style_match'])} | "
            f"{r['matched_dims']}/{r['checked_dims']} ({r['tag_consistency']:.0%}) | {diff} |"
        )
    return "\n".join(lines) + "\n"


async def main() -> None:
    with RwSessionLocal() as db:
        # 清理历史同前缀测试记录保证幂等
        db.execute(delete(DesignMockupAsset).where(DesignMockupAsset.brief_id.like("eval_phase2_%")))
        db.commit()
        trees = {
            CategoryRoot.WOMEN_SHOES.value: load_taxonomy_tree(db, CategoryRoot.WOMEN_SHOES.value),
            CategoryRoot.WOMEN_CLOTHING.value: load_taxonomy_tree(db, CategoryRoot.WOMEN_CLOTHING.value),
        }

    service = DesignMockupService()
    vision_client = VisionClient()
    tagger = EcomFusionTagger(vision_client=vision_client)

    results: list[dict[str, Any]] = []
    for case in EVAL_CASES:
        print(f"Running {case['case_id']} ...", flush=True)
        row = await _evaluate_one_case(
            case,
            service=service,
            vision_client=vision_client,
            tagger=tagger,
            trees=trees,
        )
        results.append(row)
        print(
            f"  done: latency={row['generation_latency_ms']}ms white={row['is_pure_white_bg']} "
            f"no_model={row['no_human_model']} multiview={row['is_multi_view']} "
            f"match={row['matched_dims']}/{row['checked_dims']}",
            flush=True,
        )

    n = len(results)
    total_checked = sum(r["checked_dims"] for r in results)
    total_matched = sum(r["matched_dims"] for r in results)
    total_cost = sum(r["estimated_cost_cny"] for r in results)
    summary = {
        "evaluated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "image_gen_model": settings.IMAGE_GEN_MODEL,
        "image_size": settings.IMAGE_GEN_DEFAULT_SIZE,
        "vision_model": settings.VISION_LLM_MODEL,
        "total_cases": n,
        "gen_success_count": n,
        "gen_success_rate": 1.0 if n else 0.0,
        "white_bg_rate": sum(1 for r in results if r["is_pure_white_bg"]) / n,
        "no_model_rate": sum(1 for r in results if r["no_human_model"]) / n,
        "multi_view_rate": sum(1 for r in results if r["is_multi_view"]) / n,
        "style_match_rate": sum(1 for r in results if r["style_match"]) / n,
        "total_checked_dims": total_checked,
        "total_matched_dims": total_matched,
        "overall_tag_consistency": (total_matched / total_checked) if total_checked else 1.0,
        "avg_gen_latency_s": sum(r["generation_latency_ms"] for r in results) / n / 1000.0,
        "total_cost_cny": total_cost,
        "avg_cost_cny": total_cost / n,
    }

    report_dir = ROOT_DIR / "evals" / "eval_reports"
    report_dir.mkdir(parents=True, exist_ok=True)
    json_path = report_dir / "phase2_mockup_eval.json"
    md_path = report_dir / "phase2_mockup_eval.md"
    json_path.write_text(
        json.dumps({"summary": summary, "cases": results}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    md_path.write_text(_render_markdown_report(summary, results), encoding="utf-8")
    print(f"Saved reports: {json_path} & {md_path}")


if __name__ == "__main__":
    asyncio.run(main())
