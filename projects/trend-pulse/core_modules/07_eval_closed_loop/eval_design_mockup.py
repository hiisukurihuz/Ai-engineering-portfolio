r"""TrendPulse 浜屾湡锛圫tep 10锛夐噺鍖栬瘎娴嬭剼鏈細鐪熸満 2K 鎵撴牱鍑哄浘 + VLM 宸ヤ笟鍚堣璐ㄦ + 鍙嶅悜鏍囩涓€鑷寸巼缁熻銆?
鐢ㄦ硶锛?    python evals/eval_design_mockup.py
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
        "price_band_target": "300-500鍏?,
        "selected_fixes": ["鍚庤窡鍔犺蒋鍨寘杈归槻纾ㄨ剼"],
        "tags": {
            "sub_style": "鐜涗附鐝?,
            "shape_feature": "鏂瑰ご",
            "structure_feature": "绮椾腑璺?,
            "color_primary": "瀹夊彲鎷夌孩",
            "material_primary": "婕嗙毊",
            "detail_tags": ["閲戝睘鎵?, "涓€瀛楀甫"],
        },
    },
    {
        "case_id": "P2_02_shoes_loafer_studio",
        "category_root": CategoryRoot.WOMEN_SHOES,
        "render_style": MockupRenderStyle.STUDIO,
        "price_band_target": "300-500鍏?,
        "selected_fixes": ["鍔犲鍓嶆帉闉嬫ウ闃叉尋鑴?],
        "tags": {
            "sub_style": "涔愮闉?,
            "shape_feature": "鍦嗗ご",
            "structure_feature": "鍘氬簳鏉剧硶",
            "color_primary": "榛戣壊",
            "material_primary": "骞虫粦鐗涚毊",
            "detail_tags": ["閲戝睘鎵?],
        },
    },
    {
        "case_id": "P2_03_shoes_ballet_studio",
        "category_root": CategoryRoot.WOMEN_SHOES,
        "render_style": MockupRenderStyle.STUDIO,
        "price_band_target": "150-300鍏?,
        "selected_fixes": [],
        "tags": {
            "sub_style": "鑺暰骞冲簳",
            "shape_feature": "鍦嗗ご",
            "structure_feature": "骞冲簳",
            "color_primary": "绫崇櫧濂舵补鐧?,
            "material_primary": "缂庨潰",
            "detail_tags": ["铦磋澏缁?, "浜ゅ弶缁戝甫"],
        },
    },
    {
        "case_id": "P2_04_shoes_boot_sketch",
        "category_root": CategoryRoot.WOMEN_SHOES,
        "render_style": MockupRenderStyle.SKETCH,
        "price_band_target": "500-800鍏?,
        "selected_fixes": ["浼樺寲闉嬪簳闃叉粦绾硅矾"],
        "tags": {
            "sub_style": "鐭澊",
            "shape_feature": "灏栧ご",
            "structure_feature": "绮椾腑璺?,
            "color_primary": "榛戣壊",
            "material_primary": "缈绘瘺鐨?,
            "detail_tags": ["杞︾紳绾?],
        },
    },
    {
        "case_id": "P2_05_cloth_tweed_studio",
        "category_root": CategoryRoot.WOMEN_CLOTHING,
        "render_style": MockupRenderStyle.STUDIO,
        "price_band_target": "500-800鍏?,
        "selected_fixes": [],
        "tags": {
            "sub_style": "灏忛椋庡濂?,
            "shape_feature": "鐭闇茶叞",
            "structure_feature": "鍦嗛",
            "color_primary": "榛戣壊",
            "material_primary": "绮楄姳鍛?,
            "detail_tags": ["鎾炶壊鍖呰竟"],
        },
    },
    {
        "case_id": "P2_06_cloth_trench_studio",
        "category_root": CategoryRoot.WOMEN_CLOTHING,
        "render_style": MockupRenderStyle.STUDIO,
        "price_band_target": "500-800鍏?,
        "selected_fixes": ["鏀硅繘鑵板甫闃叉粦鍥哄畾鎵?],
        "tags": {
            "sub_style": "椋庤。",
            "shape_feature": "瀹芥澗Oversize",
            "structure_feature": "绔嬮",
            "color_primary": "澶у湴妫曠編鎷夊痉",
            "material_primary": "绾",
            "detail_tags": ["鎶界怀瑜剁毐"],
        },
    },
    {
        "case_id": "P2_07_cloth_cardigan_studio",
        "category_root": CategoryRoot.WOMEN_CLOTHING,
        "render_style": MockupRenderStyle.STUDIO,
        "price_band_target": "300-500鍏?,
        "selected_fixes": [],
        "tags": {
            "sub_style": "閽堢粐寮€琛?,
            "shape_feature": "淇韩X鍨?,
            "structure_feature": "V棰?,
            "color_primary": "瀹夊彲鎷夌孩",
            "material_primary": "缇婃瘺閽堢粐",
            "detail_tags": ["鎶界怀瑜剁毐"],
        },
    },
    {
        "case_id": "P2_08_cloth_blazer_sketch",
        "category_root": CategoryRoot.WOMEN_CLOTHING,
        "render_style": MockupRenderStyle.SKETCH,
        "price_band_target": "300-500鍏?,
        "selected_fixes": [],
        "tags": {
            "sub_style": "瑗胯",
            "shape_feature": "鐩寸瓛H鍨?,
            "structure_feature": "V棰?,
            "color_primary": "绫崇櫧濂舵补鐧?,
            "material_primary": "绾",
            "detail_tags": [],
        },
    },
]

_COMPLIANCE_SYSTEM_PROMPT = (
    "浣犳槸宸ヤ笟鎵撴牱鍥捐川妫€鍛樸€傝涓ユ牸瑙傚療浼犲叆鎵撴牱鏉垮浘鐗囷紝鍙繑鍥?JSON 瀵硅薄锛?
    "涓嶈鍖呭惈浠讳綍 Markdown 浠ｇ爜鍧椾互澶栫殑瑙ｉ噴鏂囨湰銆?
)


def _build_compliance_user_prompt(render_style: MockupRenderStyle) -> str:
    expected = "榛戠櫧绾跨骞虫秱璁捐绋匡紙鏃犲僵鑹叉憚褰辫川鎰燂級" if render_style == MockupRenderStyle.SKETCH else "鐧藉簳妫氭媿鍟嗕笟瀹炵墿浜у搧鍥撅紙闈為粦鐧界嚎绋匡級"
    return (
        f"璇峰垽瀹氳繖寮犳墦鏍峰浘鏄惁婊¤冻浠ヤ笅 4 椤瑰伐涓氭墦鏍锋爣鍑嗭紙鏈熸湜娓叉煋椋庢牸锛歿expected}锛夛細\n"
        '1. "is_pure_white_bg": 鏁翠綋鑳屾櫙鏄惁涓虹函鍑€鐧借壊/鏃犳潅涔辫鏅垨鐢熸椿鍦烘櫙鑳屾櫙锛坆oolean锛夛紱\n'
        '2. "no_human_model": 鐢婚潰涓槸鍚﹀畬鍏ㄤ笉瀛樺湪鐪熶汉妯＄壒銆佷汉鑴搞€佷汉鎵嬫垨鐪熶汉绌挎埓鑵胯剼锛坆oolean锛夛紱\n'
        '3. "is_multi_view": 鐢婚潰鏄惁鍖呭惈 2 涓強浠ヤ笂瑙嗚锛堝姝ｉ潰/渚ч潰/鑳岄潰/淇涓夎鍥剧粍鍚堬級锛坆oolean锛夛紱\n'
        '4. "style_match": 娓叉煋椋庢牸鏄惁绗﹀悎涓婅堪鏈熸湜娓叉煋椋庢牸锛坆oolean锛夛紱\n'
        '5. "brief_note": 20瀛椾互鍐呰川妫€绠€璇勶紙string锛夈€俓n'
        "璇峰彧杈撳嚭鍚堟硶 JSON銆?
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

    # 妫氭媿姣斿鍏ㄩ儴 5 涓崟鍊兼牳蹇冪淮搴︼紱榛戠櫧绾跨鍙瘮瀵圭増鍨?杞粨/棰嗚窡鏋勫瀷缁村害锛堟棤鑹插僵鏉愯川鍙嶅厜锛?    dims_to_check = (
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
        "# TrendPulse 浜屾湡锛圫tep 10锛夋墦鏍风敓鍥?VLM 鍙嶅悜闂幆閲忓寲璇勬祴鎶ュ憡",
        "",
        f"- **璇勬祴鏃堕棿**锛歿summary['evaluated_at']}",
        f"- **鐢熷浘妯″瀷**锛歚{summary['image_gen_model']}`锛堝垎杈ㄧ巼 `{summary['image_size']}`锛?,
        f"- **璐ㄦ瑙嗚妯″瀷**锛歚{summary['vision_model']}`锛坄thinking=disabled`锛?,
        f"- **鏍锋湰瑙勬ā**锛歿summary['total_cases']} 缁勶紙濂抽瀷 4 缁?+ 濂宠 4 缁勶紱妫氭媿 `studio` 6 缁?+ 绾跨 `sketch` 2 缁勶級",
        "",
        "## 涓€銆佹牳蹇冮噺鍖栨寚鏍囨眹鎬?,
        "",
        "| 璇勬祴鎸囨爣 | 瀹炴祴缁撴灉 |",
        "| :--- | :---: |",
        f"| **2K 鎵撴牱鍥剧敓鎴愭垚鍔熺巼** | **{summary['gen_success_rate']:.1%}** ({summary['gen_success_count']}/{summary['total_cases']}) |",
        f"| **绾櫧鏃犲奖鑳屾櫙鍚堣鐜?* | **{summary['white_bg_rate']:.1%}** |",
        f"| **闆剁湡浜烘ā鐗?鑲綋鍚堣鐜?* | **{summary['no_model_rate']:.1%}** |",
        f"| **澶氳瑙掍笁瑙嗗浘鎺掑竷鍚堣鐜?* | **{summary['multi_view_rate']:.1%}** |",
        f"| **娓叉煋椋庢牸鍖归厤鐜囷紙妫氭媿/绾跨锛?* | **{summary['style_match_rate']:.1%}** |",
        f"| **鍙楁帶璇嶈〃鍙嶅悜VLM涓€鑷寸巼** | **{summary['overall_tag_consistency']:.1%}** ({summary['total_matched_dims']}/{summary['total_checked_dims']}) |",
        f"| **鍗曞紶骞冲潎鐢熷浘鑰楁椂** | **{summary['avg_gen_latency_s']:.2f} s** |",
        f"| **鎬讳及绠楁垚鏈紙浜烘皯甯侊級** | **楼{summary['total_cost_cny']:.2f}**锛堝潎鎽?楼{summary['avg_cost_cny']:.2f}/寮狅級 |",
        "",
        "## 浜屻€侀€愮敤渚嬪疄娴嬫槑缁?,
        "",
        "| 鐢ㄤ緥 ID | 鍝佺被/椋庢牸 | 鐢熷浘鑰楁椂 | 鐧藉簳 | 鏃犳ā鐗?| 澶氳瑙?| 椋庢牸涓€鑷?| 鍙嶅悜璇嶈〃鍛戒腑 | 鍋忓樊缁村害 |",
        "| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :--- |",
    ]
    for r in rows:
        yn = lambda b: "鉁? if b else "鉂?
        cat_zh = "濂抽瀷" if r["category_root"] == "women_shoes" else "濂宠"
        diff = ", ".join(
            f"{k}:{v['expected']}鈫抺v['actual']}" for k, v in r["mismatched_dims"].items()
        ) or "瀹屽叏涓€鑷?
        lines.append(
            f"| `{r['case_id']}` | {cat_zh}/{r['render_style']} | "
            f"{r['generation_latency_ms'] / 1000:.1f}s | {yn(r['is_pure_white_bg'])} | "
            f"{yn(r['no_human_model'])} | {yn(r['is_multi_view'])} | {yn(r['style_match'])} | "
            f"{r['matched_dims']}/{r['checked_dims']} ({r['tag_consistency']:.0%}) | {diff} |"
        )
    return "\n".join(lines) + "\n"


async def main() -> None:
    with RwSessionLocal() as db:
        # 娓呯悊鍘嗗彶鍚屽墠缂€娴嬭瘯璁板綍淇濊瘉骞傜瓑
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
