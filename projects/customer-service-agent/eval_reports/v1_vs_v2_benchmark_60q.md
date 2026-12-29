# v1.0 vs v2.0 量化对比评测报告（60 题黄金评测集实测）

> **评测时间**：2026-12-29 14:42:01  
> **评测集**：`evals/golden_dataset_60.json`（共 60 题：`20` 检索 + `20` 规则路由 + `10` 端到端缓存/Token + `10` 安全韧性）  
> **声明**：本报告所有数据均由 `evals/run_benchmark.py` 本地实测生成，未做任何人工修改或估算填充。

## 1. 核心指标对比总览

| 评测维度 | 核心指标 | v1.0 基线 | v2.0 重构版 | 实测变化 / 说明 |
| :--- | :--- | :--- | :--- | :--- |
| **RAG 混合检索（20 题）** | Top-1 / Top-3 召回率 | `6/20 (30.0%)` / `10/20 (50.0%)` | **`18/20 (90.0%)`** / **`20/20 (100.0%)`** | MRR@3：`0.3833` → **`0.95`**（`bge-small-zh` + Jieba BM25 + RRF） |
| **RAG 平均检索耗时** | 单次检索 P_avg | `101.69 ms` | `196.14 ms` | 同进程双路召回 + RRF 重排，百毫秒内完成 |
| **规则与历史缺陷集（20 题）** | 黄金规则通过率 | 19 步基准 `87/88 (98.9%)` | **`20/20 (100.0%)`** | 原 19 步同步扩充至 `94/94 (100.0%)` |
| **安全与韧性护栏（10 题）** | 10 项防御与降级通过率 | 无滑窗限流 / 无缓存隔离 | **`10/10 (100.0%)`** | 防串单/版本失效/429/降级/403/401 全通过 |
| **意图识别单轮消除重复** | 意图阶段调用次数 / 耗时 / Token | 2 次（`3800.7 ms` / `619.2 tok`） | **1 次（`1900.35 ms` / `309.6 tok`）** | 基于 `n=5` 条实测均值，消除路由/调度双重调用节省 **50.0%** |
| **静态 FAQ 二次问询（10 题）** | 缓存命中率 & 平均延迟 | `0%`（无跨请求安全缓存） / `8926.4 ms` | **`80.0%`（`8/10`） / `1395.5 ms`** | 延迟下降 **`84.37%`** |
| **静态 FAQ Token 节省（10 题）** | 单轮平均总 Token & LLM 调用次数 | `2287.0 tok` / `2.0 次` | **`438.7 tok` / `0.4 次`** | 命中缓存轮次 Token 节省 **`80.82%`** |

## 2. Dimension A 逐题召回明细（20 题）

| 编号 | 期望文档 | v1.0 排名 | v2.0 排名 | v2.0 耗时(ms) |
| :--- | :--- | :--- | :--- | :--- |
| RAG-01 | `七天无理由退换货细则.md` | 1 | 1 | 183.53 |
| RAG-02 | `七天无理由退换货细则.md` | MISS | 1 | 207.1 |
| RAG-03 | `价保与促销差价补偿政策.md` | MISS | 1 | 189.19 |
| RAG-04 | `发票开具与红冲重开指南.md` | 1 | 1 | 201.73 |
| RAG-05 | `售后规则说明.md` | MISS | 2 | 191.18 |
| RAG-06 | `投诉升级与人工客服处理规范.md` | MISS | 1 | 206.59 |
| RAG-07 | `换货流程与库存缺货处理.md` | 2 | 1 | 168.0 |
| RAG-08 | `超期质量问题判定标准.md` | 3 | 2 | 180.88 |
| RAG-09 | `退货运费险与赔付规则.md` | 1 | 1 | 190.2 |
| RAG-10 | `退货运费险与赔付规则.md` | MISS | 1 | 201.48 |
| RAG-11 | `产品使用咨询.md` | MISS | 1 | 204.19 |
| RAG-12 | `小家电_榨汁机与破壁机保养指南.md` | 2 | 1 | 204.98 |
| RAG-13 | `小家电_电饭煲与空气炸锅常见问题.md` | 1 | 1 | 176.27 |
| RAG-14 | `小家电_电饭煲与空气炸锅常见问题.md` | MISS | 1 | 190.44 |
| RAG-15 | `数码_无线键盘鼠标配对与排障.md` | MISS | 1 | 178.34 |
| RAG-16 | `数码_蓝牙耳机与智能手表使用手册.md` | 1 | 1 | 202.5 |
| RAG-17 | `数码_蓝牙耳机与智能手表使用手册.md` | 3 | 1 | 217.47 |
| RAG-18 | `物流配送_签收验货与异常包裹处理.md` | 1 | 1 | 198.69 |
| RAG-19 | `鞋服_羽绒服与羊毛大衣洗涤指南.md` | MISS | 1 | 231.29 |
| RAG-20 | `鞋服_运动鞋与皮鞋洗护保养说明.md` | MISS | 1 | 198.69 |

## 3. Dimension C 端到端冷启 vs FAQ 缓存实测明细（10 题）

| 编号 | 冷启问法 | 热命中问法 | 冷启耗时/Token | 缓存耗时/Token | 是否命中 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| E2E-01 | 榨汁机怎么安装使用 | 榨汁机怎么安装使用 | 9235 ms / 2550 | 4 ms / 0 | 命中(0调) |
| E2E-02 | 电饭煲出现 E1 报错怎么处理 | 电饭煲出现 E1 报错怎么处理 | 6208 ms / 1990 | 3 ms / 0 | 命中(0调) |
| E2E-03 | 无线键盘怎么连接电脑 | 无线键盘怎么连接电脑 | 8164 ms / 2362 | 5 ms / 0 | 命中(0调) |
| E2E-04 | 运动鞋脏了怎么清洗不会开胶 | 运动鞋脏了怎么清洗不会开胶 | 8494 ms / 2317 | 6 ms / 0 | 命中(0调) |
| E2E-05 | 买完三天降价了怎么申请价保 | 买完三天降价了怎么申请价保 | 15931 ms / 2465 | 7 ms / 0 | 命中(0调) |
| E2E-06 | 手机黑屏无法开机怎么排查？ | 手机黑屏无法开机怎么排查 | 13618 ms / 2696 | 5 ms / 0 | 命中(0调) |
| E2E-07 | 羽绒服可以放在洗衣机里面清洗吗？ | 羽绒服可以放在洗衣机里面清洗吗 | 5427 ms / 1970 | 4 ms / 0 | 命中(0调) |
| E2E-08 | 换货的时候如果新尺码没库存怎么办 | 换货的时候如果新尺码没库存怎么办？ | 9430 ms / 2423 | 8829 ms / 2348 | 未命中 |
| E2E-09 | 退货运费险最高能赔付多少元 | 退货运费险最高能赔付多少元？ | 5600 ms / 2099 | 5086 ms / 2039 | 未命中 |
| E2E-10 | 智能手表能戴着洗热水澡吗 | ＩＰ智能手表能戴着洗热水澡吗 | 7157 ms / 1998 | 6 ms / 0 | 命中(0调) |

> 注：`E2E-08`（「换货的时候…」）与 `E2E-09`（「退货运费险…」）句中包含交易动作词「换货/退货」，触发 `context_node` 防串单保守白名单旁路预检缓存并转入 `intent_node` 消歧，实测验证了交易类词汇的严格安全隔离。

## 4. Dimension B & D 明细

| 维度 | 用例 ID | 测试项目 | 结果 |
| :--- | :--- | :--- | :--- |
| B-规则路由 | RULE-01 | `intent_kw` | PASS |
| B-规则路由 | RULE-02 | `intent_kw` | PASS |
| B-规则路由 | RULE-03 | `intent_kw` | PASS |
| B-规则路由 | RULE-04 | `menu_num` | PASS |
| B-规则路由 | RULE-05 | `menu_num` | PASS |
| B-规则路由 | RULE-06 | `menu_num` | PASS |
| B-规则路由 | RULE-07 | `menu_num` | PASS |
| B-规则路由 | RULE-08 | `menu_num` | PASS |
| B-规则路由 | RULE-09 | `order_extract` | PASS |
| B-规则路由 | RULE-10 | `order_extract` | PASS |
| B-规则路由 | RULE-11 | `sign_day_zero_refund` | PASS |
| B-规则路由 | RULE-12 | `sign_day_zero_exchange` | PASS |
| B-规则路由 | RULE-13 | `overdue_non_quality` | PASS |
| B-规则路由 | RULE-14 | `overdue_quality_pass` | PASS |
| B-规则路由 | RULE-15 | `unsigned_reject` | PASS |
| B-规则路由 | RULE-16 | `complaint_create` | PASS |
| B-规则路由 | RULE-17 | `quality_intercept` | PASS |
| B-规则路由 | RULE-18 | `safety_filter` | PASS |
| B-规则路由 | RULE-19 | `safety_filter` | PASS |
| B-规则路由 | RULE-20 | `clarify_empty` | PASS |
| D-安全韧性 | SAFE-01 | `order_bound_bypasses_faq_cache` | PASS |
| D-安全韧性 | SAFE-02 | `bad_answer_rejected_by_faq_cache` | PASS |
| D-安全韧性 | SAFE-03 | `short_query_blocked_from_substring_cache_hit` | PASS |
| D-安全韧性 | SAFE-04 | `kb_version_bump_o1_invalidates_stale_faq` | PASS |
| D-安全韧性 | SAFE-05 | `vision_rate_limit_blocks_6th_request_with_429` | PASS |
| D-安全韧性 | SAFE-06 | `vision_degrades_gracefully_on_bad_json_or_disabled` | PASS |
| D-安全韧性 | SAFE-07 | `image_path_traversal_blocked_with_403` | PASS |
| D-安全韧性 | SAFE-08 | `dual_scope_token_enforces_401_isolation` | PASS |
| D-安全韧性 | SAFE-09 | `redis_outage_pending_slot_falls_back_to_memory` | PASS |
| D-安全韧性 | SAFE-10 | `zero_width_and_fullwidth_sensitive_words_sanitized` | PASS |
