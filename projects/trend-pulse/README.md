# Project 01 · TrendPulse — 女装鞋履选品决策与 AI 工业制版多智能体系统

> **说明**：本文档与目录按 **7 个核心工程支柱** 收录 `TrendPulse`（一期选品决策 Multi-Agent + 二期 AI 工业制版打样 + 生产单机部署架构）中最具技术深度的后端源码切片、单元测试与双阶段量化评测报告，已做完整脱敏处理。完整全栈工程保留于私有仓库。

---

## 一、系统概览

**TrendPulse** 面向女装与女鞋买手/设计师团队，打通 **「国际大牌秀场风向 → 淘宝动销承接四象限归因 → AI 工业制版 2K 白底三视图打样」** 端到端闭环：

1. **一期 · 多智能体选品决策台**：以 **双域物理隔离 11 张表 + 92 条受控设计词典** 为底座，基于 `LangGraph` 显式状态机编排秀场视觉库、电商动销库与季度趋势 PDF 向量知识库（`ChromaDB` + BM25 RRF 混合检索），结合 `sqlglot` AST 只读护栏、2 次自纠错、`Cache-First` 实时补采 Tool 与确定性四象限算法，输出带可点击溯源角标的商业决策报告与结构化《改款设计简报》。
2. **二期 · AI 工业制版打样台**：复用一期沉淀的 **92 条受控英文制版词典**（`prompt_en_mapping`）与竞品差评工艺改良正则库，确定性编译工业制版英文 Prompt，按修改前后标签 Diff 智能路由 **保结构换色换料（`img2img_edit`）** 与 **跨轮廓重绘（`img2img_redesign`）**，输出 2K 白底三视图打样板、黑白结构线稿与《打样工艺备注卡》。

---

## 二、系统架构图

```mermaid
flowchart TD
    UI["Vue 3 工作台（三栏联动 / 全局打样图库 / TIPS）"] -->|"SSE 流式分析 / REST"| API["FastAPI 网关 (HMAC-SHA256 Auth + 上下文 TTL 缓存)"]
    API --> Graph["LangGraph 状态机 (Planner -> Parallel Workers -> Critic -> Reporter)"]

    Graph -->|"Mode B/C"| EcomW["EcommerceDataWorker (Text-to-SQL 2次自纠错 + Cache-First 实时补采)"]
    Graph -->|"Mode A/C"| RunwayW["RunwayTrendWorker (秀场SQL + Hybrid RAG + Trend MCP)"]

    EcomW --> Guard["sqlglot AST 白名单 + SELECT 专用只读连接池"]
    RunwayW --> Guard
    Guard --> DB[("MySQL/MariaDB 11张表 · 双域物理隔离")]
    RunwayW --> Chroma[("ChromaDB + jieba BM25 · RRF 混合检索")]

    Graph -->|"Critic 核验 + Python 确定性四象限"| Reporter["Reporter 零幻觉归因 + DesignBrief"]
    Reporter -->|"一键打样 / F-12 传图提取 (4.03s)"| Brief["DesignMockupService"]
    Brief --> Compiler["92词表确定性 Prompt 编译器 + 差评工艺改良"]
    Compiler --> Router{"GenerationModeRouter"}
    Router -->|"仅改颜色/材质"| Edit["img2img_edit 保版型换料"]
    Router -->|"跨鞋型/轮廓改款"| Redesign["img2img_redesign 跨结构重绘"]
    Edit --> GenClient["Seedream 2K 生图客户端 (本地静态落盘)"]
    Redesign --> GenClient
```

---

## 三、一二期核心工程亮点与设计取舍

### 1. 数据底座与多模态打标（一期核心）
- **双域物理分表 + 92 条受控词典 4 级收敛**：淘宝（券后价、日销量快照 `MAX(snapshot_date)`、B/C 店、SKU 断码）与大牌秀场（品牌、季度、全身/特写、遮挡）严格分表防污染，统一通过 `design_tag_taxonomy` 经 **精确命中 → 同义词归一 → 长度倒序包含 → 未知置 `None`** 收敛对齐，使跨库 Join 保持 100% 一致。
- **电商图文融合打标 & 秀场遮挡硬门控**：电商样本优先采信结构化 `attributes` 材质参数辨别真皮/超纤皮，廓形/鞋头由视觉模型补齐；秀场侧剔除花絮图，全身造型强制模型先判 `footwear_visible` 布尔门控（脚部被长裙遮挡即置 `0` 并跳过女鞋标签写入，防主观猜测）。
- **VLM 延迟治理（`>45s` 超时降至 `4.03s`）**：针对纯客观 6 维视觉分类，在内存先做大图等比预压缩（`<=1024px`），并按模型族定向关闭长链思考（`thinking: {"type": "disabled"}`），单图提取提速 **10 倍+**；同时区分批量入库容错与 F-12 交互路径 `Fail-Fast`（映射 HTTP 502）。

### 2. LangGraph 编排、SQL 三层纵深防御与零幻觉计算（一期核心）
- **显式 DAG 状态机取代黑盒套娃**：`START -> planner -> [ecom_worker, runway_worker] -> critic -> reporter -> END` 支持 Mode A/B/C 分路与有界回退（`retry_count < 1`）；流式服务仅在 Critic 核验放行后下发正文，消灭中途重跑引起的文字拼接错乱；同步维护 `(query, category, prior_2_queries|live={0|1})` 上下文感知 TTL 缓存（重复与追问命中 `<50ms`、0 Token）。
- **Text-to-SQL 三层防线 + 2 次自纠错**：应用层 `sqlglot` AST 递归 `tree.walk()` 拦截非 `SELECT` 节点、未知 `exp.Anonymous` 危险函数、`node.db` 跨库前缀及越权表（放行 `exp.CTE`），并自动注入 `LIMIT 500`；数据库层绑定 `SELECT` 专用只读账号连接池；捕获语法/方言报错后回灌 LLM 重写（最多 2 次）。
- **Python 确定性计算杜绝数字幻觉**：价格带占比、CR5/CR10 与跨库四象限矩阵（蓝海跟款 / 红海内卷 / 超前概念 / 大众常青）全部由 `stats_calculator.py` 算出，样本 `<10` 时强制抑制 `cr5 = None` 并触发黄色风险警示，Reporter 严格基于冻结 `facts_json` 撰稿并附 `[1]` 溯源角标。

### 3. 混合检索 RAG & 弹性双源采集（一二期协同）
- **表格感知 PDF 切片 + RRF 混合检索**：`pdfplumber` 提取季度趋势白皮书正文与 Markdown 化跨页表格保留页码；检索端将 `ChromaDB` 稠密向量检索与行业词典增强 `jieba + BM25` 稀疏检索通过 RRF（`k=60`）融合，解决时尚生僻术语召回不足问题。
- **主备源熔断、两级成本漏斗与 `Cache-First` 实时补采**：`ZenStudio` 按 Search 广筛 → Top K Detail 深挖分流控制成本，与经济源 `Monkey.d` 组成进程级熔断切换（额度耗尽 6h 冷却 / 超时 10m 冷却，`0ms` 直切备源）及 4 维配额熔断；`live_crawl_tool` 默认按需触发、内存暂存不污染主库；秀场侧切至 Vogue China 免墙直采 + 并发本地缓存，彻底规避云端 VLM 拉图防盗链 `404`。
- **标准化 MCP 工具解耦**：独立 8005 端口 `FastMCP (streamable-http)` 向外部 Agent 暴露公域增强检索、受控视觉拆解与 2K 打样生图工具。

### 4. AI 工业制版编译器 & 生产级单机共存架构（二期与运维收尾）
- **92 词表确定性编译 & 改款路由**：单张 2K 三视图较分张出图成本直降 3 倍且结构一致；通过比对修改前后 6 维标签 Diff 自动分流 `img2img_edit` 与 `img2img_redesign`，参考图拉取受限时降级为 `text2img_fallback`，结果即时落盘本地静态资产防 24h URL 过期。
- **生产部署与工程化验证**：Nginx 关闭 SSE 缓冲（`proxy_buffering off`）、放宽 `360s` 超时与 `25m` 上传体积；Uvicorn 严格 `--workers 1` 保护 `apscheduler` 与嵌入式 `ChromaDB` 写锁；全库 **192 项 `pytest` 单测全绿**。

---

## 四、双阶段真机量化评测成果

### 阶段一：50 题双域评测集对比（`deepseek-flash` + MariaDB 10.5 + ChromaDB）
> 完整逐题对比报告：[phase1_benchmark_50q_v1_vs_v2.md](./eval_reports/phase1_benchmark_50q_v1_vs_v2.md) · 评测脚本：[run_eval.py](./core_modules/07_eval_closed_loop/run_eval.py)

| 评估维度 | Baseline v1 | Tuned v2 | 优化幅度 |
| :--- | :---: | :---: | :---: |
| **整题端到端通过率** | 84.0% (42/50) | **100.0% (50/50)** | **+16.0 pp** |
| **只读 SQL 执行成功率（含 2 次自纠错）** | 95.2% (40/42) | **100.0% (42/42)** | **+4.8 pp** |
| **秀场×电商四象限对撞命中率** | 71.4% (5/7) | **100.0% (7/7)** | **+28.6 pp** |
| **实时爬虫意图与关键词识别率** | 80.0% (12/15) | **100.0% (15/15)** | **+20.0 pp** |
| **安全护栏对抗拦截率 / 跨库违规率** | 75.0% (6/8) / 0.0% | **100.0% (8/8) / 0.0%** | **+25.0 pp / 零违规** |
| **多轮指代消解 / 遮挡门控 / RAG 引用命中** | 100% / 100% / 100% | **100% / 100% / 100%** | **稳态满分** |
| **单次决策平均耗时 / Token 消耗** | 48.34 s / 14,980 | **46.53 s / 13,411** | **-1.81 s / -10.5%** |

### 阶段二：8 组 2K 打样生图 VLM 反向闭环评测（`doubao-seedream-5-5-261028` + `doubao-seed-2-1-pro`）
> 完整逐例质检报告：[phase2_mockup_eval.md](./eval_reports/phase2_mockup_eval.md) · 评测脚本：[eval_design_mockup.py](./core_modules/07_eval_closed_loop/eval_design_mockup.py)

| 评测指标 | 实测结果 | 工程意义 |
| :--- | :---: | :--- |
| **2K 打样图生成成功率** | **100.0% (8/8)** | 全链路端到端稳定出图并持久化 |
| **纯白无影背景 / 零真人模特 / 三视图合规率** | **100.0% / 100.0% / 100.0%** | 彻底消除模特腿遮挡与杂乱背景污染 |
| **渲染风格匹配率（棚拍 / 线稿）** | **87.5% (7/8)** | 棚拍全中；1 例线稿带轻微立体明暗 |
| **受控词表反向 VLM 一致率** | **94.4% (34/36)** | **6 组 `studio` 棚拍达到 100.0% (30/30)** |
| **平均生图耗时 / 均摊成本** | **25.96 s / ¥0.23** | 单张三视图较分张出图降本 **3 倍** |

---

## 五、7 大工程支柱模块索引

| 工程支柱目录 | 收录文件 | 核心决策与工程取舍 |
| :--- | :--- | :--- |
| **01 · 智能体编排与确定性计算** | [`state.py`](./core_modules/01_agent_orchestration/state.py) · [`graph.py`](./core_modules/01_agent_orchestration/graph.py) · [`planner_node.py`](./core_modules/01_agent_orchestration/planner_node.py) · [`ecom_worker_node.py`](./core_modules/01_agent_orchestration/ecom_worker_node.py) · [`critic_node.py`](./core_modules/01_agent_orchestration/critic_node.py) · [`stats_calculator.py`](./core_modules/01_agent_orchestration/stats_calculator.py) · [`live_crawl_tool.py`](./core_modules/01_agent_orchestration/live_crawl_tool.py) | 显式 LangGraph 状态机取代黑盒嵌套；搜索词口语净化；Text-to-SQL 2 次自纠错 + `Cache-First` 内存暂存补采；统计指标与四象限由 Python 确定性算出 |
| **02 · 双层 SQL 只读护栏** | [`sql_guard.py`](./core_modules/02_sql_safety_guard/sql_guard.py) · [`test_sql_guard.py`](./core_modules/02_sql_safety_guard/test_sql_guard.py) | `sqlglot` AST 句法级校验 + 物理表白名单 + `exp.Anonymous` 黑名单函数拦截 + CTE 放行，配合数据库只读账号形成双保险 |
| **03 · 混合检索与文档工程** | [`pdf_ingestor.py`](./core_modules/03_hybrid_rag/pdf_ingestor.py) · [`hybrid_retriever.py`](./core_modules/03_hybrid_rag/hybrid_retriever.py) | `pdfplumber` 将 PDF 表格转为结构化切片防止跨列错乱；Chroma 向量检索 + 词典增强 `jieba` BM25 走 RRF 融合 |
| **04 · 多模态视觉打标与治理** | [`vision_client.py`](./core_modules/04_multimodal_tagging_and_vision/vision_client.py) · [`ecom_fusion_tagger.py`](./core_modules/04_multimodal_tagging_and_vision/ecom_fusion_tagger.py) · [`runway_tagger.py`](./core_modules/04_multimodal_tagging_and_vision/runway_tagger.py) | 内存等比预压缩 + 按分类任务关闭 `doubao-seed` 长链思考（延迟 `>45s → 4.03s`）；图文融合打标与秀场脚部遮挡门控 |
| **05 · 工业制版生图引擎** | [`prompt_compiler.py`](./core_modules/05_design_mockup_engine/prompt_compiler.py) · [`test_prompt_compiler.py`](./core_modules/05_design_mockup_engine/test_prompt_compiler.py) · [`image_gen_client.py`](./core_modules/05_design_mockup_engine/image_gen_client.py) | 92 词表确定性映射避免翻译漂移；单张 2K 三视图降本 3 倍；按 6 维标签 Diff 路由换料 vs 重绘；参考图代理转 Base64 与失败优雅降级 |
| **06 · 弹性采集与数据清洗** | [`ecom_router.py`](./core_modules/06_resilient_collectors_and_mcp/ecom_router.py) · [`schema_adapter.py`](./core_modules/06_resilient_collectors_and_mcp/schema_adapter.py) · [`server.py`](./core_modules/06_resilient_collectors_and_mcp/server.py) · [`tools_design_mockup.py`](./core_modules/06_resilient_collectors_and_mcp/tools_design_mockup.py) | 主备双源进程级分级熔断（6h / 10m）与配额熔断；电商销量正则清洗、券后/折后价归一与阿里图床 SSL 修正；FastMCP `streamable-http` 工具暴露 |
| **07 · 双阶段闭环评测** | [`run_eval.py`](./core_modules/07_eval_closed_loop/run_eval.py) · [`eval_design_mockup.py`](./core_modules/07_eval_closed_loop/eval_design_mockup.py) · [`phase1_benchmark_50q_v1_vs_v2.md`](./eval_reports/phase1_benchmark_50q_v1_vs_v2.md) · [`phase2_mockup_eval.md`](./eval_reports/phase2_mockup_eval.md) | 一期 50 题双域金标准回归评测 + 二期 VLM 反向闭环量化评测，构建可复现的多智能体与多模态迭代基准 |
