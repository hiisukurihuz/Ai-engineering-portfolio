"""电商异构原始数据清洗与归一化适配器。

负责将主源 Zen Studio 与经济/应急源 Monkey.d 返回的不同结构 JSON，
统一清洗为标准 NormalizedEcomProduct：
- 销量：整型 salesCount 优先 + salesText 正则解析双重兜底；
- 价格：Zen 优先券后价，Monkey.d 严格提取 CNY 人民币价；
- 发货地：规范拆分为 (ship_province, ship_city)；
- 深度款 SKU：计算全商品断码率与主推爆款断码色。
"""

from collections import defaultdict
from decimal import Decimal,InvalidOperation,ROUND_HALF_UP
import re
from typing import Any

from app.config.constants import CategoryRoot, EcomProviderTier, PriceType
from app.schemas.collector_schema import (
    NormalizedEcomProduct,
    SalesParseResult,
    SkuStockoutStats,
    SkuVariantDTO,
)

#销量文本清洗与匹配正则
_SALES_NOISE_RE = re.compile(r"[\s,，]|人付款|人收货|人已买|已售|月销|近30天|约|笔|件")
_WAN_RE = re.compile(r"(\d+(?:\.\d+)?)\s*万\+?")
_QIAN_RE = re.compile(r"(\d+(?:\.\d+)?)\s*千\+?")
_PLUS_RE = re.compile(r"(\d+)\+")
_PURE_INT_RE = re.compile(r"^(\d+)$")

# 价格清洗与币种识别正则
_PRICE_NUM_RE = re.compile(r"(\d+(?:\.\d+)?)")   #匹配一个或多个数字，后面可选地跟“小数点 + 一位或多位数字”
_CNY_MARKER_RE = re.compile(r"(¥|￥|CNY|RMB)", re.IGNORECASE)
_NON_CNY_MARKER_RE = re.compile(r"(\$|€|£|USD|EUR|GBP|HKD|JPY)", re.IGNORECASE)

# 发货地规范化常量
_MUNICIPALITIES = {"北京", "上海", "天津", "重庆"}
_LOC_SPLIT_RE = re.compile(r"[\s/,，\-]+")
_ALICDN_SEARCH_HOST_RE = re.compile(r"^https?://g\.search\d*\.alicdn\.com/", re.IGNORECASE)
_INVALID_ALICDN_IMG_RE = re.compile(r"/imgextra/\d+$|~crop$", re.IGNORECASE)
_TWO_DECIMALS = Decimal("0.01")


def _to_decimal(value:Any)-> Decimal |None:
    """将数字或带货币符号的价格字符串安全转为保留2位小数的Decimal"""
    if value is None or isinstance(value,bool):
        return None
    if isinstance(value,Decimal):
        return value.quantize(_TWO_DECIMALS, rounding=ROUND_HALF_UP)  #quantize把连续值或高精度数据映射为离散/低精度表示,此处保留2位小数
    if isinstance(value,(int,float)):
        return Decimal(str(value)).quantize(_TWO_DECIMALS, rounding=ROUND_HALF_UP) #str(float)处理浮点数-> float 是二进制浮点数,十进制小数在二进制里存不精确

    cleaned=str(value).strip().replace(",","").replace("，","")
    match=_PRICE_NUM_RE.search(cleaned)
    if not match:
        return None
    try:
        return Decimal(match.group(1)).quantize(_TWO_DECIMALS, rounding=ROUND_HALF_UP) #group(0)正则匹配到的全部文本,group(1)获取第一个捕获组,此处两者相同,此写法保证接口稳定
    except InvalidOperation:
        return None

def _to_non_negative_int(value:Any)-> int | None:
    """安全提取非负整数，失败返回 None"""
    if value is None or isinstance(value,bool):
        return None
    try:
        parsed=int(float(str(value).strip().replace(",","").replace("，","")))
        return parsed if parsed >= 0 else None
    except (ValueError,TypeError):
        return None


def _normalize_url(url:Any)-> str | None:
    """补全协议相对链接并修正阿里搜索CDN双级域名证书不匹配问题，同时过滤无效裁剪碎片"""
    if not url:
        return None
    text=str(url).strip()
    if not text:
        return None
    normalized = f"https:{text}" if text.startswith("//") else text
    normalized = _ALICDN_SEARCH_HOST_RE.sub("https://img.alicdn.com/", normalized)
    if _INVALID_ALICDN_IMG_RE.search(normalized):
        return None
    return normalized


def parse_sales_count(
    sales_count_raw: int | float | str | None,
    sales_text: str | None,
) -> SalesParseResult:
    """双重兜底解析淘宝保底销量与估算标记
    优先已解析的正整数sales_count_raw，其次尝试从sales_text中提取估算销量"""
    parsed_count:int | None=None
    parsed_estimated=True  #估算标记

    if sales_text:
        cleaned=_SALES_NOISE_RE.sub("",sales_text) #按正则匹配并替换噪声为空白，只保留数字
        if m := _WAN_RE.search(cleaned):
            parsed_count = int(float(m.group(1)) * 10000)
            parsed_estimated = True
        elif m := _QIAN_RE.search(cleaned):
            parsed_count = int(float(m.group(1)) * 1000)
            parsed_estimated = True
        elif m := _PLUS_RE.search(cleaned):
            parsed_count = int(m.group(1))
            parsed_estimated = True
        elif m := _PURE_INT_RE.match(cleaned):
            parsed_count = int(m.group(1))
            parsed_estimated = False   #精确到个位时取消估算标记

    raw_int=_to_non_negative_int(sales_count_raw)
    if raw_int is not None and raw_int>0:
        #整型有效时优先信任；若原文含万/千/+ 号，保留估算标记防止误判为精确销量
        is_est=bool(sales_text and any(_ in sales_text for _ in {"万","千","+"}))
        return SalesParseResult(sales_count=raw_int,
                                is_estimated=is_est,  #估算标记
                                sales_text=sales_text)

    if parsed_count is not None:   #兜底数据
        return SalesParseResult(
            sales_count=parsed_count,
            is_estimated=parsed_estimated,
            sales_text=sales_text,
        )

    return SalesParseResult(sales_count=0, is_estimated=True, sales_text=sales_text)


def resolve_effective_price(
    price: Decimal | float | str | None, #页面标价
    coupon_price: Decimal | float | str | None = None,  #券后价 实付价格
    promo_price: Decimal | float | str | None = None,   #促销价
) -> tuple[Decimal, PriceType]:
    """计算成交参考价与口径标识: 券后价优先，其次促销价，最后原价"""
    base_price=_to_decimal(price)
    discount_price=_to_decimal(coupon_price)
    if discount_price is None or discount_price<=0:  #优先券后价
        discount_price=_to_decimal(promo_price)

    if base_price is None or base_price<=0:   #查不到原价的情况下
        if discount_price is not None and discount_price>0:
            return discount_price, PriceType.COUPON
        raise ValueError("商品价格缺失或无效，无法计算 effective_price")

    if discount_price is not None and Decimal("0") < discount_price < base_price:  #选最低价
        return discount_price, PriceType.COUPON  #类型：折扣价
    return base_price, PriceType.LIST  #类型：页面标价


def extract_cny_price(raw_item: dict[str,Any]) -> Decimal:
    """从 Monkey.d 多币种载荷中严格提取人民币（CNY）标价，拒绝混入美元/欧元。"""
    # 1. 优先查多币种字典 prices / priceMap
    for container_key in ("prices","priceMap","price_map"):  #Monkey.d返回数据的字段
        price_map=raw_item.get(container_key)  # 获取多币种字典
        if isinstance(price_map,dict):
            for k,v in price_map.items():  # 遍历多币种字典
                if str(k).upper() in {"CNY","RMB"}:   #嵌套字典处理
                    dec=_to_decimal(v)
                    if dec is not None and dec>0:
                        return dec

  # 2. 查显式 CNY 字段
    for cny_key in ("priceCny", "price_cny", "cnyPrice", "cny_price"):
        dec = _to_decimal(raw_item.get(cny_key))  #扁平字典处理
        if dec is not None and dec > 0:
            return dec

    # 3. 检查通用 price 字段，必须带有 CNY 标识或显式 currency=CNY
    currency = str(raw_item.get("currency") or "").upper()  # 获取货币标识
    raw_price = raw_item.get("price")
    if raw_price is not None:
        raw_str = str(raw_price)
        if currency in {"CNY", "RMB"} or _CNY_MARKER_RE.search(raw_str):
            dec = _to_decimal(raw_str)
            if dec is not None and dec > 0:
                return dec

        #模糊兜底，仅当 currency 为空且 raw_str 不含非 CNY 币种标识时才尝试提取， 数据管道隐患暂不启用
        # if not currency and not _NON_CNY_MARKER_RE.search(raw_str):
        #     dec = _to_decimal(raw_str)
        #     if dec is not None and dec > 0:
        #         return dec

    raise ValueError(f"未能从 Monkey.d 商品数据中提取有效 CNY 价格: {raw_item.get('item_id')}")


def parse_ship_location(location_text: str | None) -> tuple[str | None, str | None]:
    """将淘宝发货地文本规范拆分为 (省, 市)，统一去掉尾缀 '省'/'市'。"""
    if not location_text or not location_text.strip():
        return None, None

    parts = [p.strip() for p in _LOC_SPLIT_RE.split(location_text.strip()) if p.strip()] #过滤空段 + 清理空白
    if not parts:
        return None, None

    first = re.sub(r"[省市]$", "", parts[0])
    if first in _MUNICIPALITIES:  #四大直辖市 特殊区分
        return first, first

    province=first or None
    city = re.sub(r"市$", "", parts[1]) if len(parts) >= 2 else None
    return province, (city or None) #输出省市

def compute_sku_stockout_stats(skus: list[SkuVariantDTO]) -> SkuStockoutStats:
    """计算全商品断码率与主推爆款断码色"""
    if not skus:
        return SkuStockoutStats()

    known_stocks = [s.stock_num for s in skus if s.stock_num is not None]  #各个SKU的库存数量
    total_stock = sum(known_stocks) if known_stocks else None  #总库存

    sold_out_total = sum(1 for s in skus if s.is_sold_out or (s.stock_num is not None and s.stock_num <= 0)) #满足if条件时产出1，最后sum
    stockout_rate = (Decimal(sold_out_total) * Decimal("100") / Decimal(len(skus))).quantize(
        _TWO_DECIMALS,
        rounding=ROUND_HALF_UP,
    )


    color_groups:dict[str, list[SkuVariantDTO]] = defaultdict(list)  #统计颜色分组
    for sku in skus:
        if sku.color_spec and sku.color_spec.strip():
            # 循环结束后，color_groups 中会包含所有颜色分组
            color_groups[sku.color_spec.strip()].append(sku)  #defaultdict(list) 时自动创建空列表，避免 KeyError

    hot_sku_color: str | None = None  #统计热门颜色
    if color_groups:
        def _rank_key(color:str) -> tuple[float,int]:
            group=color_groups[color]
            sold_out_cnt=sum(1 for s in group if s.is_sold_out or (s.stock_num is not None and s.stock_num <= 0)) #统计断码数量
            ratio=sold_out_cnt / len(group)
            rem_stock = sum(s.stock_num for s in group if s.stock_num is not None) #统计总库存
            # 售罄占比越高越优先（取负）；并列时剩余总库存越低越优先
            return (-ratio, rem_stock)

        hot_sku_color = min(color_groups.keys(), key=_rank_key)  # 最小化断码率并列时最小化剩余库存

    return SkuStockoutStats(
        total_stock=total_stock,
        stockout_rate=stockout_rate,
        hot_sku_color=hot_sku_color,
    )


def _parse_props_names(props_names: Any) -> tuple[str | None, str | None]:
    """从淘宝 propsNames（如 '1627207:4625:颜色分类:001白红蓝;20549:670:尺码:35'）拆出 (颜色, 尺码)。"""
    if not props_names:
        return None, None
    color_spec: str | None = None
    size_spec: str | None = None
    for seg in str(props_names).split(";"):
        parts = [p.strip() for p in seg.split(":") if p.strip()]
        if len(parts) >= 4:
            prop_name, prop_val = parts[2], ":".join(parts[3:]).strip()
        elif len(parts) == 2:
            prop_name, prop_val = parts[0], parts[1]
        else:
            continue
        if not prop_val:
            continue
        lower_name = prop_name.lower()
        if any(k in lower_name for k in ("颜色", "色", "款式", "color")) and not color_spec:
            color_spec = prop_val
        elif any(k in lower_name for k in ("尺码", "鞋码", "码", "size")) and not size_spec:
            size_spec = prop_val
    return color_spec, size_spec


def _parse_attributes(raw_attrs: Any) -> dict[str, Any] | None:
    """兼容 dict 或 Zen Studio 详情列表 [{'name': '品牌', 'value': '...'}] 两种商品参数格式。"""
    if isinstance(raw_attrs, dict):
        return raw_attrs or None
    if isinstance(raw_attrs, list):
        parsed: dict[str, Any] = {}
        for entry in raw_attrs:
            if not isinstance(entry, dict):
                continue
            k = entry.get("name") or entry.get("key") or entry.get("label")
            v = entry.get("value") or entry.get("val")
            if k is not None and v is not None and str(k).strip() and str(v).strip():
                parsed[str(k).strip()] = str(v).strip()
        return parsed or None
    return None


def _parse_sku_matrix(raw_skus: Any) -> list[SkuVariantDTO]: #款式变种数据表
    """将 Zen Studio 详情里的 skuMatrix / skus 列表转为标准 SkuVariantDTO 列表。"""
    if not isinstance(raw_skus, list):
        return []
    result: list[SkuVariantDTO] = []
    for idx,item in enumerate(raw_skus):
        if not isinstance(item, dict):
            continue
        sku_id = str(item.get("skuId") or item.get("sku_id") or f"sku_{idx}")
        raw_stock = (
            item.get("stock")
            if "stock" in item
            else (item.get("stockNum") if "stockNum" in item else item.get("quantity"))
        )
        stock_num = _to_non_negative_int(raw_stock)
        is_sold_out = bool(item.get("isSoldOut") or item.get("is_sold_out")) or (
            stock_num is not None and stock_num <= 0
        )
        props_color, props_size = _parse_props_names(item.get("propsNames"))
        result.append(
            SkuVariantDTO(
                sku_id=sku_id,
                color_spec=item.get("color") or item.get("colorSpec") or props_color,
                size_spec=item.get("size") or item.get("sizeSpec") or props_size,
                sku_price=_to_decimal(item.get("price") or item.get("skuPrice")),
                stock_num=stock_num,
                is_sold_out=is_sold_out,
            )
        )
    return result


def adapt_zen_studio_item(
    raw: dict[str, Any],
    *,
    category_root: CategoryRoot,  #女装或女鞋类别
    source_keyword: str | None = None,
    detail_enriched: bool = False,
) -> NormalizedEcomProduct:
    """将 Apify Zen Studio 原始商品字典归一化为 NormalizedEcomProduct"""
    item_id = str(raw.get("itemId") or raw.get("item_id") or raw.get("id") or "").strip()
    if not item_id:
        raise ValueError("Zen Studio 商品缺少 itemId")

    raw_base_price = (
        raw.get("price")
        if raw.get("price") is not None
        else (raw.get("discountedPriceFromSearch") or raw.get("priceFromSearch"))
    )
    base_price=_to_decimal(raw_base_price)  #页面标价
    raw_coupon = raw.get("couponPrice") if raw.get("couponPrice") is not None else raw.get("discountPrice")
    coupon_price = _to_decimal(raw_coupon or raw.get("promoPrice"))  #券后价/折后价
    effective_price, price_type = resolve_effective_price(
        price=base_price,
        coupon_price=raw_coupon,
        promo_price=raw.get("promoPrice"),
    ) #价格和价格类型
    raw_sales_count = next(
        (
            raw.get(k)
            for k in ("salesCount", "totalSold", "soldCount30Day", "orderCount30Day", "orderPayUV", "sales")
            if raw.get(k) is not None
        ),
        None,
    )
    raw_sales_text = (
        raw.get("salesText")
        or raw.get("salesSignal")
        or (raw.get("sales") if isinstance(raw.get("sales"), str) else None)
    )
    if not raw_sales_text and raw.get("soldCount30Day") is not None:
        sold_30d = _to_non_negative_int(raw.get("soldCount30Day"))
        if sold_30d is not None and sold_30d > 0:
            raw_sales_text = f"30天售{sold_30d}+"
    sales = parse_sales_count(raw_sales_count, raw_sales_text)
    province, city = parse_ship_location(
        raw.get("location") or raw.get("shipLocation") or raw.get("sellerLoc")
    )  #省市

    # 兼容 Zen Studio 店铺爬虫（taobao-seller-products-scraper）的嵌套 shop / category 结构
    shop_info = raw.get("shop") if isinstance(raw.get("shop"), dict) else {}
    category_info = raw.get("category") if isinstance(raw.get("category"), dict) else {}
    shop_name = (
        raw.get("shopName")
        or shop_info.get("shopName")
        or shop_info.get("shopNameFromSearch")
    )
    raw_seller_id = (
        raw.get("sellerId")
        if raw.get("sellerId") is not None
        else (
            shop_info.get("shopId")
            if shop_info.get("shopId") is not None
            else shop_info.get("shopIdFromSearch")
        )
    )
    is_tmall = bool(raw.get("isTmall")) or str(shop_info.get("type") or "").lower() == "tmall"
    category_path = raw.get("categoryPath") or category_info.get("name")

    skus = _parse_sku_matrix(raw.get("skuMatrix") or raw.get("skus"))  #款式变种数据表
    sku_stats = compute_sku_stockout_stats(skus)    #断码率与断码色
    raw_images = raw.get("images") or raw.get("pictures") or []
    images = [u for u in (_normalize_url(x) for x in raw_images) if u]  #产品图片
    main_img = (
        _normalize_url(
            raw.get("mainImage")
            or raw.get("mainPictureUrl")
            or raw.get("imageUrl")
            or raw.get("picUrl")
        )
        or (images[0] if images else "")
    )  #主图

    raw_reviews = raw.get("reviews") or []  #评论列表
    reviews = [
        (r.get("content") or r.get("text") or "").strip() if isinstance(r, dict) else str(r).strip()
        for r in raw_reviews
    ]  #评论内容
    reviews = [r for r in reviews if r]

    return NormalizedEcomProduct(
        item_id=item_id,
        category_root=category_root,
        category_path=category_path,
        source_keyword=source_keyword,
        title=str(raw.get("title") or "").strip(),
        main_image_url=main_img,
        images=images or ([main_img] if main_img else []),
        detail_url=_normalize_url(raw.get("url") or raw.get("productUrl") or raw.get("detailUrl")),
        orig_price=_to_decimal(raw.get("origPrice") or raw.get("originalPrice")),
        price=base_price or effective_price,
        coupon_price=coupon_price,
        effective_price=effective_price,
        price_type=price_type,
        sales_text=sales.sales_text,
        sales_count=sales.sales_count,
        is_estimated=sales.is_estimated,
        shop_name=shop_name,
        seller_id=str(raw_seller_id) if raw_seller_id is not None else None,
        is_tmall=is_tmall,
        shop_ratings=raw.get("shopRatings") if isinstance(raw.get("shopRatings"), dict) else None,
        ship_province=province,
        ship_city=city,
        attributes=_parse_attributes(raw.get("attributes")),
        skus=skus,
        total_stock=sku_stats.total_stock,
        stockout_rate=sku_stats.stockout_rate,
        hot_sku_color=sku_stats.hot_sku_color,
        reviews=reviews,
        data_provider=EcomProviderTier.ZEN_STUDIO,
        detail_enriched=detail_enriched,
    )


def adapt_monkey_d_item(
    raw: dict[str, Any],
    *,
    category_root: CategoryRoot,
    source_keyword: str | None = None,
) -> NormalizedEcomProduct:
    """将 Monkey.d 经济/应急源原始商品字典归一化为 NormalizedEcomProduct。"""
    item_id = str(raw.get("item_id") or raw.get("itemId") or raw.get("num_iid") or "").strip()
    if not item_id:
        raise ValueError("Monkey.d 商品缺少 item_id")

    cny_price = extract_cny_price(raw)
    sales = parse_sales_count(raw.get("sales_count") or raw.get("salesCount"), raw.get("sales") or raw.get("sales_text"))
    province, city = parse_ship_location(raw.get("item_loc") or raw.get("location"))
    main_img = _normalize_url(raw.get("pic_url") or raw.get("mainImage") or raw.get("image")) or ""

    raw_seller_id = raw.get("seller_id") if raw.get("seller_id") is not None else raw.get("shopId")
    return NormalizedEcomProduct(
        item_id=item_id,
        category_root=category_root,
        category_path=raw.get("category_path"),
        source_keyword=source_keyword,
        title=str(raw.get("title") or "").strip(),
        main_image_url=main_img,
        images=[main_img] if main_img else [],
        detail_url=_normalize_url(raw.get("detail_url") or raw.get("url")),
        orig_price=_to_decimal(raw.get("orginal_price") or raw.get("orig_price") or raw.get("listPrice")),
        price=cny_price,
        coupon_price=None,
        effective_price=cny_price,
        price_type=PriceType.LIST,
        sales_text=sales.sales_text,
        sales_count=sales.sales_count,
        is_estimated=sales.is_estimated,
        shop_name=raw.get("nick") or raw.get("shop_name") or raw.get("shopName"),
        seller_id=str(raw_seller_id) if raw_seller_id is not None else None,
        is_tmall=bool(raw.get("is_tmall") or raw.get("isTmallShop") or False),
        ship_province=province,
        ship_city=city,
        attributes=_parse_attributes(raw.get("attributes")),
        data_provider=EcomProviderTier.MONKEY_D,
        detail_enriched=False,
    )




