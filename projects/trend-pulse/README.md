# Project 01 · TrendPulse — 女装鞋履选品决策与 AI 工业制版多智能体系统

> **说明**：本文档与目录按 **7 个核心工程支柱** 收录 `TrendPulse` 中最具技术深度与工程取舍价值的后端源码切片、单元测试与量化评测报告，已做完整脱敏处理。完整全栈工程、运维部署脚本与私有数据集保留于私有仓库。

---

## 一、系统概览

**TrendPulse** 面向女装与女鞋买手/设计师团队，打通 **「国际大牌秀场风向 → 淘宝动销承接四象限归因 → AI 工业制版 2K 白底三视图打样」** 端到端闭环：

1. **一期 · 多智能体选品决策台**：基于 `LangGraph` 显式状态机协调电商数据库、秀场视觉库与季度趋势 PDF 向量知识库（`ChromaDB` + BM25 混合检索），结合 `sqlglot` AST 只读护栏与结构化统计工具输出带可点击溯源角标的商业决策报告与交叉四象限图表。
2. **二期 · AI 工业制版打样台**：基于一期沉淀的 **92 条受控设计标签词典**（`prompt_en_mapping`）与竞品差评工艺改良正则库，确定性编译工业制版英文 Prompt，智能路由 **保结构换色换料（`img2img_edit`）** 与 **跨轮廓重绘（`img2img_redesign`）**，输出 2K 白底三视图打样板与黑白打版线稿。

---

## 二、系统架构图

```mermaid
flowchart TD
    UI["Vue 3 工作台 & 设计选配抽屉"] -->|"SSE 流式分析 / REST"| API["FastAPI 网关 (Bearer Auth + CORS)"]
    API --> Graph["LangGraph 状态机编排 (Planner -> Workers -> Critic -> Reporter)"]

    Graph -->|"Mode B/C"| EcomW["EcommerceDataWorker (Text-to-SQL + 实时补采)"]
    Graph -->|"Mode A/C"| RunwayW["RunwayTrendWorker (秀场SQL + RAG混合检索)"]

    EcomW --> Guard["sqlglot AST 白名单 + SELECT 专用只读连接池"]
    RunwayW --> Guard
    Guard --> DB[("MySQL/MariaDB 双连接池")]
    RunwayW --> Chroma[("ChromaDB + BM25 混合检索")]

    Graph -->|"Critic 核验通过"| Reporter["Reporter 结论归因 + 改款 DesignBrief"]
    Reporter -->|"一键打样 / F-12 传图提取"| Brief["DesignMockupService"]
    Brief --> Compiler["92词表确定性 Prompt 编译器 + 差评工艺改良"]
    Compiler --> Router{"GenerationModeRouter"}
    Router -->|"仅改颜色/材质"| Edit["img2img_edit 保版型换料"]
    Router -->|"跨鞋型/轮廓改款"| Redesign["img2img_redesign 跨结构重绘"]
    Edit --> GenClient["Seedream 2K 生图客户端 (本地静态落盘)"]
    Redesign --> GenClient
```

---

## 三、核心工程亮点与量化成果

1. **LangGraph 显式状态机编排与确定性统计防幻觉（`01_agent_orchestration`）**
   - `START -> planner -> [ecom_worker, runway_worker] -> critic -> reporter -> END` 支持单路/双路并行分发与有界回退重试（`retry_count < 1`）；
   - `planner_node` 集成淘宝检索词口语净化（`sanitize_taobao_keyword`）将自然语言长句收敛为 1～2 个高命中核心词；`stats_calculator` 确定性核算价格带分布、CR5/CR10（样本 `< 10` 时强制抑制 CR5 防小样本幻觉）与交叉四象限坐标，杜绝 LLM 口算数字。
2. **应用层 + 数据库层双防线 SQL 只读护栏（`02_sql_safety_guard`）**
   - `sqlglot` AST 解析强制单句 `SELECT`、物理表白名单校验与禁用函数拦截（兼容 MariaDB 10.5 语法约束），自动剥离尾部分号并注入 `LIMIT 500` 上限，配合数据库层 `SELECT` 专用只读连接池完成纵深防御。
3. **表格感知 PDF 切片与 RRF 混合检索（`03_hybrid_rag`）**
   - `pdfplumber` 提取季度白皮书正文与 Markdown 化跨页表格并保留页码元数据；检索层融合 `ChromaDB` 稠密向量检索与 `jieba + BM25` 中文专业术语稀疏检索（RRF 倒数排名融合），解决时尚生僻词召回率偏低问题。
4. **多模态 VLM 延迟治理与语义隔离（`04_multimodal_tagging_and_vision`）**
   - 视觉客户端内存中先完成大图等比压缩，并针对客观 6 维视觉分类按模型族关闭长链思考（`thinking: {"type": "disabled"}`），单图提取耗时从 `>45s` 超时压降至 **`4.03s`**；电商打标采用“VLM 主打 + 标题关键字兜底”，秀场打标执行鞋履可见性门控避免全身图漏标或误标。
5. **92 词表确定性工业生图编译 & 双模态路由（`05_design_mockup_engine`）**
   - 将受控中文标签确定性映射为标准英文制版短语，叠加差评工艺改良正则注入（如“磨脚 → `padded heel collar lining`”）；自动对比标签 Diff 路由 `img2img_edit` 与 `img2img_redesign`，参考图拉取受限时降级为 `text2img_fallback`。
6. **主备源熔断采集与 MCP 工具化（`06_resilient_collectors_and_mcp`）**
   - `EcomRouter` 维护进程级熔断器（主源限额耗尽冷却 6 小时、超时冷却 10 分钟，后续请求 `0ms` 直达经济备源）；自研 `Trend MCP Server` 通过 `streamable-http` 向外部智能体开放多模态生图与实时检索能力。
7. **VLM 反向闭环量化评测（`07_eval_closed_loop` & `eval_reports`）**
   - 实测成绩（`doubao-seedream-5-5-261028` × 8 组 2K 用例）：2K 成图率 **`100.0% (8/8)`**、纯白无影背景 **`100%`**、零真人模特 **`100%`**、多视角三视图 **`100%`**、受控词表反向 VLM 一致率 **`94.4% (34/36)`**（6 组 `studio` 棚拍 **`100.0% (30/30)`**），均摊 **¥0.23/张**、平均耗时 **25.96s**。

---

## 四、7 大工程支柱模块索引

| 工程支柱目录 | 收录文件 | 核心决策与工程取舍 |
| :--- | :--- | :--- |
| **01 · 智能体编排与确定性计算** | [`state.py`](./core_modules/01_agent_orchestration/state.py) · [`graph.py`](./core_modules/01_agent_orchestration/graph.py) · [`planner_node.py`](./core_modules/01_agent_orchestration/planner_node.py) · [`critic_node.py`](./core_modules/01_agent_orchestration/critic_node.py) · [`stats_calculator.py`](./core_modules/01_agent_orchestration/stats_calculator.py) | 显式 LangGraph 状态机取代黑盒嵌套；意图识别与检索词口语净化分离；所有统计比率由 Python 确定性算出再交由 Reporter 归因，小样本抑制 CR5 置信标记 |
| **02 · 双层 SQL 只读护栏** | [`sql_guard.py`](./core_modules/02_sql_safety_guard/sql_guard.py) · [`test_sql_guard.py`](./core_modules/02_sql_safety_guard/test_sql_guard.py) | `sqlglot` AST 句法级校验 + 物理表白名单 + 禁用方言函数拦截，叠加强制 `LIMIT 500` 上限与数据库只读账号形成双保险 |
| **03 · 混合检索与文档工程** | [`pdf_ingestor.py`](./core_modules/03_hybrid_rag/pdf_ingestor.py) · [`hybrid_retriever.py`](./core_modules/03_hybrid_rag/hybrid_retriever.py) | `pdfplumber` 将 PDF 表格转为结构化切片防止跨列错乱；Chroma 向量检索 + `jieba` BM25 走 RRF 融合保障中文工艺词精准命中 |
| **04 · 多模态视觉打标与治理** | [`vision_client.py`](./core_modules/04_multimodal_tagging_and_vision/vision_client.py) · [`ecom_fusion_tagger.py`](./core_modules/04_multimodal_tagging_and_vision/ecom_fusion_tagger.py) · [`runway_tagger.py`](./core_modules/04_multimodal_tagging_and_vision/runway_tagger.py) | 内存等比预压缩 + 按分类任务关闭 `doubao-seed` 长链思考（延迟从 `>45s` 降至 `4.03s`）；VLM 主导与标题关键词兜底融合；秀场鞋履可见性门控 |
| **05 · 工业制版生图引擎** | [`prompt_compiler.py`](./core_modules/05_design_mockup_engine/prompt_compiler.py) · [`test_prompt_compiler.py`](./core_modules/05_design_mockup_engine/test_prompt_compiler.py) · [`image_gen_client.py`](./core_modules/05_design_mockup_engine/image_gen_client.py) | 92 词表确定性映射避免翻译漂移；单张 2K 三视图成本降 3 倍且结构一致；按 6 维标签 Diff 路由换料 vs 跨结构重绘；参考图防盗链转 Base64 与失败优雅降级 |
| **06 · 弹性采集路由与 MCP** | [`ecom_router.py`](./core_modules/06_resilient_collectors_and_mcp/ecom_router.py) · [`server.py`](./core_modules/06_resilient_collectors_and_mcp/server.py) · [`tools_design_mockup.py`](./core_modules/06_resilient_collectors_and_mcp/tools_design_mockup.py) | 主备双源进程级分级熔断（6h / 10m 冷却窗口）与每日配额保护；基于 FastMCP 的 `streamable-http` 标准化工具暴露与生图能力跨端复用 |
| **07 · VLM 反向闭环评测** | [`eval_design_mockup.py`](./core_modules/07_eval_closed_loop/eval_design_mockup.py) · [`phase2_mockup_eval.md`](./eval_reports/phase2_mockup_eval.md) | 构造跨品类/跨渲染风格用例集，生图后自动完成 4 项工业规范质检与反向词表提取比对，形成可量化的多模态迭代基准 |
