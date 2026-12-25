"""确定性 Python 统计计算与 ECharts 图表组装库（严禁大模型心算百分比）。

核心职责（对应架构铁律五 & 手册 4.5 节）：
1. 电商基础指标：5 档价格带分布、天猫 B 店 vs 淘宝 C 店渠道占比、CR5 头部集中度；
2. 秀场共识度统计：按品牌去重统计跨品牌共识度（>=4 个核心大牌判定为高共识趋势），
   并硬性过滤配饰噪音与女鞋遮挡样本（footwear_visible=1）；
3. 秀场×电商传导四象限对撞：由 Python 精确 Join 并归类为
   蓝海跟款区 / 红海内卷区 / 超前概念区 / 大众常青区；
4. ECharts 配置组装：直接生成前端开箱即用的柱状/折线图与四象限散点图 Option。
"""

from collections import defaultdict
from typing import Any
from app.config.constants import (
    DEFAULT_PRICE_BANDS,  #默认价格带
    RUNWAY_CONSENSUS_MIN_BRANDS, #秀场共识度
    CategoryRoot,  #品类
 )

def _to_float(val:Any,default:float=0.0) -> float:
    try:
        return float(val) if val is not None else default
    except (ValueError,TypeError):
        return default

def _to_int(val:Any,default:int=0) -> int:
    try:
        return int(val) if val is not None else default
    except (ValueError,TypeError):
        return default


def compute_price_band_distribution(
    rows: list[dict[str, Any]],
    bands: list[tuple[float, float, str]] = DEFAULT_PRICE_BANDS,
) -> list[dict[str, Any]]:
    """按默认五档价格带切分电商样本，计算各档商品数、保底销量、销量占比与均价。"""
    buckets:dict[str,dict[str,Any]]={
        label:{"band": label, "item_count": 0, "total_sales": 0, "_price_sum": 0.0}
        for _,_,label in bands
    }

    total_sales_all=0
    for row in rows:
        price = _to_float(row.get("effective_price"))
        sales = max(0, _to_int(row.get("sales_count")))
        for low, high, label in bands:
            if low <= price < high:   # 如果价格在当前价格带范围内
                buckets[label]["item_count"] += 1   # 增加商品数
                buckets[label]["total_sales"] += sales   # 增加销量
                buckets[label]["_price_sum"] += price   # 增加价格总和
                total_sales_all += sales  # 增加总销量
                break

    results:list[dict[str,Any]]=[]
    for _,_,label in bands:
        #buckets 数据分组或对象存储容器
        b=buckets[label]
        cnt=b["item_count"]
        sales=b["total_sales"]
        share=round(sales * 100.0 / total_sales_all, 2) if total_sales_all >0 else 0.0  # 计算销量占比
        avg_price=round(b["_price_sum"]/ cnt , 2) if cnt >0 else 0.0  # 均价
        results.append(
            {
                "band": label,
                "item_count": cnt,  # 商品数
                "total_sales": sales,  # 总销量
                "sales_share": share,  # 销量占比
                "avg_price": avg_price,
            }
        )
    return results


def compute_channel_share(rows:list[dict[str, Any]]) -> dict[str,Any]:
    """计算天猫品牌店（B店）与淘宝集市店（C店）的商品数与销量占比。"""
    tmall_items = 0
    c_shop_items = 0
    tmall_sales = 0
    c_shop_sales = 0

    for row in rows:
        sales=max(0, _to_int(row.get("sales_count")))
        if bool(row.get("is_tmall")):  #品牌店
            tmall_items += 1
            tmall_sales += sales
        else:
            c_shop_items += 1      #c店
            c_shop_sales += sales

    total_sales = tmall_sales + c_shop_sales  # 总销量
    return {
        "tmall_items": tmall_items,   # 品牌店商品数
        "c_shop_items": c_shop_items,  # c店商品数
        "tmall_sales": tmall_sales,    # 品牌店销量
        "c_shop_sales": c_shop_sales,  # c店销量
        "tmall_sales_share": round(tmall_sales * 100.0 / total_sales, 2) if total_sales > 0 else 0.0,  # 品牌店销量占比
        "c_shop_sales_share": round(c_shop_sales * 100.0 / total_sales, 2) if total_sales > 0 else 0.0,  # c店销量占比
    }

def compute_cr5(rows:list[dict[str, Any]])->float:
    """计算头部 5 款商品的销量集中度 CR5（百分比 0.0~100.0）。
    Concentration Ratio:行业集中度,表示行业内前五大企业的市场占有率之和
    """
    if not rows:
        return 0.0
    sales_list=sorted((max(0, _to_int(r.get("sales_count"))) for r in rows), reverse=True)
    total=sum(sales_list)
    if total<=0:
        return 0.0
    top5=sum(sales_list[:5])  #cr5
    return round(top5 * 100.0 / total, 2)


def _make_tag_key(row:dict[str,Any],group_fields: tuple[str, ...]) -> tuple[str, dict[str, str]]:
    """按指定标签维度拼装统一 Join Key（如 '玛丽珍|方头'）。"""
    parts: list[str] = []
    dims: dict[str, str] = {}
    for field in group_fields:
        val = str(row.get(field) or "").strip()
        if not val:
            return "", {}
        parts.append(val)
        dims[field] = val
    return "|".join(parts), dims


def compute_runway_consensus(
    looks: list[dict[str, Any]],
    *,
    category_root: CategoryRoot | str | None = None,
    group_fields: tuple[str, ...] = ("sub_style", "shape_feature"),
    min_brands: int = RUNWAY_CONSENSUS_MIN_BRANDS,
) -> list[dict[str, Any]]:
    """统计秀场设计组合的跨品牌共识度，严格过滤配饰噪音与遮挡鞋履。"""
    cat_val = category_root.value if isinstance(category_root, CategoryRoot) else category_root
    grouped_brands: dict[str, set[str]] = defaultdict(set)
    grouped_looks: dict[str, int] = defaultdict(int)
    grouped_dims: dict[str, dict[str, str]] = {}

    for look in looks:
        focus = str(look.get("focus_category") or "")
        if focus == "accessory_ignored":
            continue
        if cat_val == CategoryRoot.WOMEN_SHOES.value:
            if focus not in ("women_shoes", "both") or not bool(look.get("footwear_visible")):  # 过滤配饰噪音与遮挡鞋履
                continue
        elif cat_val == CategoryRoot.WOMEN_CLOTHING.value:
            if focus not in ("women_clothing", "both", ""):
                continue

        brand = str(look.get("brand_name") or "").strip() # 品牌名
        tag_key, dims = _make_tag_key(look, group_fields)
        if not brand or not tag_key:
            continue

        grouped_brands[tag_key].add(brand)
        grouped_looks[tag_key] += 1
        grouped_dims[tag_key] = dims  # 标签维度

    results = [
        {
            "tag_key": tag_key,
            **grouped_dims[tag_key],  #字典展开合并，后面的同名键会覆盖，必须是字典/映射，且 tag_key 不存在会报 KeyError。
            "brand_count": len(brands),
            "look_count": grouped_looks[tag_key],
            "brands": sorted(brands),
            "is_high_consensus": len(brands) >= min_brands,
        }
        for tag_key, brands in grouped_brands.items()
    ]
    return sorted(results, key=lambda x: (-x["brand_count"], -x["look_count"], x["tag_key"])) # 按品牌数、look数降序，tag_key 升序


def compute_transmission_quadrants(
    runway_consensus: list[dict[str, Any]],  #秀场标签：标签维度、品牌数量、特征出现次数、品牌排名、是否高置信
    ecom_tag_agg: list[dict[str, Any]],  #电商标签：子样式、形状特征、商品数、总销量、均价与 CR5
    *,
    group_fields: tuple[str, ...] = ("sub_style", "shape_feature"),
    min_consensus_brands: int = RUNWAY_CONSENSUS_MIN_BRANDS,
    blue_ocean_max_items: int = 15,
    red_ocean_cr5: float = 55.0,
) -> list[dict[str, Any]]:
    """Python 确定性对撞秀场共识度与电商聚合结果，输出四象限矩阵。"""
    ecom_map: dict[str, dict[str, Any]] = {}   #电商映射
    for row in ecom_tag_agg:
        tag_key, _ = _make_tag_key(row, group_fields)
        if tag_key:
            ecom_map[tag_key] = row  # 电商映射

    matrix: list[dict[str, Any]] = []
    for rw in runway_consensus:
        tag_key = rw.get("tag_key") or _make_tag_key(rw, group_fields)[0]
        if not tag_key:
            continue
        brand_count = _to_int(rw.get("brand_count"))  # 品牌数
        high_consensus = bool(rw.get("is_high_consensus", brand_count >= min_consensus_brands))  # 高共识度

        # 电商数据映射
        ec = ecom_map.get(tag_key, {})
        item_cnt = _to_int(ec.get("item_count"))
        total_sales = _to_int(ec.get("total_sales"))
        avg_price = round(_to_float(ec.get("avg_price")), 2)
        cr5 = round(_to_float(ec.get("cr5")), 2)

        # 四象限判断
        if high_consensus and item_cnt == 0:  # 高共识度但商品数为0
            quadrant = "超前概念区"
        elif high_consensus and item_cnt <= blue_ocean_max_items and total_sales > 0 and cr5 < red_ocean_cr5:
            quadrant = "蓝海跟款区"
        elif high_consensus:     # 高共识度
            quadrant = "红海内卷区"
        else:
            quadrant = "大众常青区"

        entry: dict[str, Any] = {
            "tag_key": tag_key,
            **{f: rw.get(f) for f in group_fields if rw.get(f) is not None},  # 标签维度
            "runway_brand_count": brand_count,  # 秀场品牌数
            "runway_look_count": _to_int(rw.get("look_count")),  # 秀场特征数
            "ecom_item_count": item_cnt,  # 电商商品数
            "ecom_total_sales": total_sales,  # 电商总销量
            "ecom_avg_price": avg_price,  # 电商均价
            "ecom_cr5": cr5,  # 电商 CR5
            "quadrant": quadrant,  # 所处象限判断
        }
        matrix.append(entry)

    return matrix


def build_price_band_echarts(
    band_stats: list[dict[str, Any]],
    *,
    title: str = "价格带销量与商品数分布",
) -> dict[str, Any]:
    """组装价格带销量柱状图与商品数折线图 ECharts Option。"""
    labels = [b["band"] for b in band_stats]
    sales = [b["total_sales"] for b in band_stats]
    counts = [b["item_count"] for b in band_stats]

    return {
        "chart_id": "ecom_price_band_dist",
        "title": title,
        "echarts_option": {
            "title": {"text": title, "left": "center"},
            "tooltip": {"trigger": "axis"},
            "legend": {"data": ["保底总销量", "在售商品数"], "bottom": 0},
            "xAxis": {"type": "category", "data": labels},
            "yAxis": [
                {"type": "value", "name": "保底总销量"},
                {"type": "value", "name": "在售商品数"},
            ],
            "series": [
                {"name": "保底总销量", "type": "bar", "data": sales},
                {"name": "在售商品数", "type": "line", "yAxisIndex": 1, "data": counts},
            ],
        },
    }


def build_quadrant_echarts(
    quadrant_rows: list[dict[str, Any]],
    *,
    title: str = "大牌秀场共识度 × 淘宝承接力传导四象限",
) -> dict[str, Any]:
    """组装秀场×电商传导四象限散点图 ECharts Option。"""
    points = [
        {
            "name": row["tag_key"],
            "value": [row["ecom_item_count"], row["runway_brand_count"], row["ecom_total_sales"]],
            "quadrant": row["quadrant"],
        }
        for row in quadrant_rows
    ]

    return {
        "chart_id": "cross_transmission_quadrant",
        "title": title,
        "echarts_option": {
            "title": {"text": title, "left": "center"},
            "tooltip": {"trigger": "item"},
            "xAxis": {"type": "value", "name": "淘宝在售款数"},
            "yAxis": {"type": "value", "name": "秀场出现大牌数"},
            "series": [
                {
                    "name": "设计元素组合",
                    "type": "scatter",
                    "symbolSize": 18,
                    "data": points,
                }
            ],
        },
    }





