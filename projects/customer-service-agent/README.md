# Project 02 · CustomerService Agent v2.0 — 电商多模态智能售后客服系统

> **说明**：本文档与目录按 **6 个核心工程支柱** 收录 `CustomerService Agent v2.0`（C 端 **OLTP 高并发在线交易 + 多模态质量核验 + 混合检索 RAG**）中最具工程代表性的核心源码切片、并发降级单测与 60 题量化评测报告，已做完整脱敏处理。完整全栈工程（前端页面、数据库建表脚本、配置与部署胶水层）保留于私有仓库。

---

## 一、系统概览与 Project 01 的架构定位互补

**CustomerService Agent v2.0** 服务于终端消费者售后受理与平台管理员审批，与 **Project 01（TrendPulse B 端 OLAP 选品分析系统）** 遵循 **“按业务边界做技术选型”** 的差异化原则：

| 对比维度 | Project 01 · TrendPulse | Project 02 · CustomerService Agent v2.0 |
| :--- | :--- | :--- |
| **系统性质** | B 端 **OLAP 离线采集 + 趋势分析与 AI 制版** | C 端 **OLTP 在线交互 + 交易规则与实时多模态核验** |
| **编排策略** | `LangGraph` 并行采集分析 + Critic 核验 | `LangGraph` **显式状态机 + 确定性规则护栏** + 跨轮槽位追问 |
| **并发与事务** | 只读连接池 + `sqlglot` AST 防注入 + 进程级源熔断 | MySQL `SAVEPOINT` 主子单原子事务 + **Redis 四合一高并发中枢** |
| **MCP 取舍** | **核心枢纽**：FastMCP (`streamable-http`) 连接外部采集/制版工具 | **刻意不接 MCP**：退换货、规则库与订单全属同域事务，内部直调消减网络跳数与事务边界风险 |

---

## 二、系统架构与状态机流转图

```mermaid
flowchart TD
    UI["原生前端工作台 (SSE 流式 / 历史会话 / 内联传图)"] -->|"POST /aftersale/chat/stream/"| API["FastAPI 网关 (双域 scope 鉴权 + X-Request-ID)"]
    API --> StreamSvc["ChatStreamService (ContextVar + asyncio.Queue 实时桥接)"]
    StreamSvc --> Graph["LangGraph 主状态机 StateGraph"]

    Graph -->|"安全脱敏 + 上下文加载"| Context["context_node (槽位 / 滑窗记忆 / 四重白名单 FAQ 探测)"]
    Context -->|"静态 FAQ 命中 (0 LLM)"| Persist["persist_node (回写 Redis + MySQL 落库)"]
    Context -->|"存在挂起槽位"| SlotMerge["slot_merge_node (环视正则 ORD 提取)"]
    Context -->|"新请求"| Intent["intent_node (数字 1~5 或单次 LLM 意图路由)"]

    SlotMerge -->|"缺字段"| Clarify["clarify_node (通用追问)"]
    SlotMerge -->|"槽位齐备"| Router{"意图路由分发"}
    Intent --> Router

    Router -->|"refund / exchange"| RuleGuard["AftersaleGuard (7天含0天 / 一单一售后 / 质量传图前拦截)"]
    Router -->|"complaint"| ComplaintSub["complaint_subgraph (验单 -> 分类 -> 落库)"]
    Router -->|"consult"| Consult["consult_node (Hybrid RAG + astream 真流式)"]
    Router -->|"other"| Clarify

    RuleGuard -->|"质量问题退款/换货"| Action["SSE ACTION (REQUEST_IMAGE) 内联传图"]
    Action -->|"60s/5次 429 滑窗限流"| QualitySvc["QualityService 三段式防长事务"]
    QualitySvc --> VLM["VisionService (两步反幻觉 VLM + 异常降级)"]

    RuleGuard --> Persist
    ComplaintSub --> Persist
    Consult --> Persist
    Clarify --> Persist
    Graph <--> Redis[("Redis 四合一中枢")]
    Consult --> RAG[("Chroma bge-small-zh + 内存 Jieba BM25 · RRF")]
    Persist --> MySQL[("MariaDB / MySQL 11 张表 + UNION ALL 审核分页")]
```

---

## 三、v1.0 → v2.0 核心工程重构与 6 大架构取舍

1. **拆解 1308 行单体 `agent.py` 并清零 7 项历史缺陷**
   - 将巨型脚本按 `StateGraph -> Nodes / Subgraph -> DomainRules -> Repository -> Infrastructure` 拆分为职责单一模块（全后端核心文件 `≤ 350` 行），统一收敛 **路由层 + 调度层双次意图识别**（实测单轮意图调用 **2 次 → 1 次**，节省 **50.0%** 延迟与 Token）。
   - 修复 `set_pending_session(state=...)` 运行时 `TypeError`、`refund_tool` 中 `sign_days == 0`（签收当天）falsy 误判为未签收、`\b(ORD\d+)\b` 在中文紧邻下提取失败（改负向环视 `(?<![A-Za-z0-9])(ORD\d+)(?![A-Za-z0-9])`）、数字菜单 `2/3/4` 被写死拦截等缺陷，19 步规则回归基准由 `87/88 (98.9%)` 提升至 **`94/94 (100.0%)`**。
2. **Redis 四合一高并发中枢与全异常平滑降级**
   - **挂起槽位并发锁**：采用 `WATCH + MULTI/EXEC` 乐观锁（最多 3 次 `WatchError` 重试 + `finally: pipe.reset()`），防止连击覆盖字段；Redis 断连自动降级为带锁内存 Store。
   - **安全不串单 FAQ 缓存**：采用 **意图白名单（仅 `consult` 且无 `order_no` 参数/文本且未命中交易动作词） + NFKC 归一化 + `MIN_CONTAIN_LEN=6` + 坏答案黑名单**；Key 嵌入 `cs:kb_version`，重建知识库时原子 `INCR` 在 O(1) 时间淘汰全部旧缓存。
   - **防重与抗刷**：`SET NX EX 120` 分布式防重锁叠加 MySQL 唯一索引；Lua `ZSET` 滑动窗口限制视觉上传（60 秒最多 5 次，第 6 次入口直返 `429` 且零盘/零算力损耗）。
3. **同进程中文混合检索 RAG（`bge-small-zh-v1.5` + 内存 Jieba BM25 + RRF）**
   - 相比英文小模型 `all-MiniLM-L6-v2` 单路向量，升级为 `BAAI/bge-small-zh-v1.5`（带检索指令前缀与 `local_files_only=True` 离线缓存自愈，避免启动联网卡死）+ 启动/重建时预构内存 `Jieba` 倒排索引，经 RRF 重排兼顾同义语义与精准型号/故障码（如 `E1`、`Connect`、`IP68`、`10 天`）。
4. **多模态防幻觉校验与三段式连接池治理**
   - 两步 Prompt 强制视觉模型先纯客观描述可见缺陷再比对一致性，输出经 JSON 容错截断收敛至 `一致 / 不一致 / 无法判断`，异常一律优雅降级转人工审核；
   - 编排采用 **“短事务验单 → 事务外落盘与调 VLM → 短事务原子写入”** 三段式，彻底避免秒级外网视觉推理占死数据库连接池；响应经 Pydantic 契约物理隔离，用户端严禁泄露 `vision_desc` 与 `match_reason`。
5. **真流式 SSE（`ContextVar + asyncio.Queue`）与双向内容安全**
   - 通过 `ContextVar` + `loop.call_soon_threadsafe` 实时透传节点 `THINKING`、`ACTION`、`llm.astream()` 逐 Token 增量、尾部 `UsageTracker`（解决 `astream` 重复计数）及最终 `FINISHED`；输入输出全链执行 NFKC + 零宽干扰敏感词脱敏。
6. **管理端统一审核 `UNION ALL` 数据库侧分页**
   - 彻底重构旧版三表全量 `.all()` 拉内存切片的隐患，改为 `MAX(id) GROUP BY aftersale_id` 子查询防一对多行膨胀 + `UNION ALL` 合并 + SQL 层 `WHERE`、`COUNT(*)` 与 `ORDER BY ... LIMIT/OFFSET`，仅回查当前页 ID 详情。

---

## 四、60 题黄金评测集与实测成绩（`v1.0` vs `v2.0`）

> 完整逐题明细报告见 [`eval_reports/v1_vs_v2_benchmark_60q.md`](./eval_reports/v1_vs_v2_benchmark_60q.md) · 评测代码见 [`run_benchmark.py`](./core_modules/06_eval_closed_loop/run_benchmark.py)

| 评测维度 | 核心指标 | v1.0 基线 | v2.0 重构版 | 实测提升 / 说明 |
| :--- | :--- | :--- | :--- | :--- |
| **RAG 混合检索（20 题）** | Top-1 / Top-3 召回率 | `6/20 (30.0%)` / `10/20 (50.0%)` | **`18/20 (90.0%)`** / **`20/20 (100.0%)`** | MRR@3：`0.3833` → **`0.95`**（`bge-small-zh` + Jieba BM25 + RRF） |
| **意图识别单轮去重（`n=5`）** | 意图阶段调用 / 均值耗时 / Token | 2 次（`3800.7 ms` / `619.2 tok`） | **1 次（`1900.35 ms` / `309.6 tok`）** | 消除路由/调度双重调用节省 **`50.0%`** |
| **静态 FAQ 二次问询（10 题）** | 缓存命中率 & 平均延迟 | `0%` / `8926.4 ms` | **`80.0% (8/10)`** / **`1395.5 ms`** | 延迟降幅 **`84.37%`**（命中轮 `3~7 ms`；2 题含「换货/退货」交易词安全旁路） |
| **静态 FAQ Token 节省（10 题）** | 单轮平均 Token / LLM 调用次数 | `2287.0 tok` / `2.0 次` | **`438.7 tok` / `0.4 次`** | 平均 Token 节省 **`80.82%`** |
| **规则与历史缺陷集（20 题）** | 黄金规则通过率 | 19 步基准 `87/88 (98.9%)` | **`20/20 (100.0%)`** | 原 19 步扩展为 **`94/94 (100.0%)`** |
| **安全与韧性护栏（10 题）** | 防串单 / `429` / 降级 / `403` / `401` | 无滑窗限流 / 无缓存隔离 | **`10/10 (100.0%)`** | 全部安全防御与 Redis 故障降级通过 |
| **全仓库自动化测试** | `pytest tests -v` | `87/88` | **`125/125 PASSED`** | 覆盖底座、Redis、Agent、SSE、RAG、全 API、前端与评测 |

---

## 五、6 大工程支柱模块索引

| 工程支柱目录 | 收录文件 | 核心设计与技术看点 |
| :--- | :--- | :--- |
| **01 · LangGraph 状态机与确定性规则** | [`state.py`](./core_modules/01_langgraph_state_machine/state.py) · [`graph.py`](./core_modules/01_langgraph_state_machine/graph.py) · [`context_node.py`](./core_modules/01_langgraph_state_machine/context_node.py) · [`slot_merge_node.py`](./core_modules/01_langgraph_state_machine/slot_merge_node.py) · [`aftersale_guard.py`](./core_modules/01_langgraph_state_machine/aftersale_guard.py) · [`domain_rules.py`](./core_modules/01_langgraph_state_machine/domain_rules.py) · [`complaint_graph.py`](./core_modules/01_langgraph_state_machine/complaint_graph.py) | 显式 `StateGraph` 串联安全、上下文、单次意图、确定性退换货护栏、投诉子图与质量传图前拦截；负向环视订单正则与 `sign_days is None` 边界修复 |
| **02 · Redis 四合一并发中枢与单测** | [`pending_store.py`](./core_modules/02_redis_concurrency_hub/pending_store.py) · [`faq_cache.py`](./core_modules/02_redis_concurrency_hub/faq_cache.py) · [`guards.py`](./core_modules/02_redis_concurrency_hub/guards.py) · [`test_redis_layer.py`](./core_modules/02_redis_concurrency_hub/test_redis_layer.py) | `WATCH/MULTI/EXEC` 乐观锁槽位、三道防线静态 FAQ 缓存与 `cs:kb_version` 原子递增失效、Lua `ZSET` 滑窗限流与双模式故障降级实测 |
| **03 · 同进程混合检索 RAG 与缓存联动** | [`hybrid_retriever.py`](./core_modules/03_hybrid_rag_and_cache_sync/hybrid_retriever.py) · [`bm25_index.py`](./core_modules/03_hybrid_rag_and_cache_sync/bm25_index.py) · [`ingest.py`](./core_modules/03_hybrid_rag_and_cache_sync/ingest.py) · [`embeddings.py`](./core_modules/03_hybrid_rag_and_cache_sync/embeddings.py) | `bge-small-zh-v1.5` 离线优先与路径自愈、内存 Jieba + Lucene 平滑 IDF BM25、RRF 双路融合、原子文件锁与重建触发 `bump_kb_version()` |
| **04 · 多模态反幻觉核验与防长事务编排** | [`vision_service.py`](./core_modules/04_multimodal_quality_verification/vision_service.py) · [`vision_verify_v1.md`](./core_modules/04_multimodal_quality_verification/vision_verify_v1.md) · [`quality_service.py`](./core_modules/04_multimodal_quality_verification/quality_service.py) | 两步反幻觉 Prompt、JSON 容错截断与 VLM Token 观测、入口 `429` 限流与“短事务 → 事务外 VLM → 短事务原子写入”三段式防连接池耗尽 |
| **05 · 真流式 SSE、DB 分页与内容安全** | [`chat_stream_service.py`](./core_modules/05_streaming_sse_and_db_pagination/chat_stream_service.py) · [`consult_node.py`](./core_modules/05_streaming_sse_and_db_pagination/consult_node.py) · [`admin_review_query.py`](./core_modules/05_streaming_sse_and_db_pagination/admin_review_query.py) · [`content_safety.py`](./core_modules/05_streaming_sse_and_db_pagination/content_safety.py) | `ContextVar + asyncio.Queue` 实时 SSE 桥接与尾部 `usage_metadata` 捕获、`UNION ALL + GROUP BY + LIMIT/OFFSET` 管理端 DB 分页、NFKC 零宽正则脱敏 |
| **06 · 60 题黄金评测与量化报告** | [`golden_dataset_60.json`](./core_modules/06_eval_closed_loop/golden_dataset_60.json) · [`run_benchmark.py`](./core_modules/06_eval_closed_loop/run_benchmark.py) · [`v1_vs_v2_benchmark_60q.md`](./eval_reports/v1_vs_v2_benchmark_60q.md) | 覆盖 RAG 召回、交易规则、端到端缓存节省与安全韧性护栏的四维可复现评测基线 |
