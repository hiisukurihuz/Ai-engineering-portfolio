# AI Agent & Multimodal Engineering Portfolio

> **定位说明**：本仓库为个人 AI 应用工程作品集展示仓，按项目目录分类收录各项目的**系统架构设计、核心后端/Agent 源码切片、单元测试与量化对比评测报告**。  
> 为保护业务数据安全与工程版权，完整可部署全栈工程（前端交互、生产配置文件、私域数据集与运维部署脚本）保留在私有仓库中，本仓库仅作技术能力与工程规范展示。

---

## 项目索引

| 序号 | 项目名称 | 核心技术栈 | 核心工程亮点与量化实测 | 状态 | 详情入口 |
| :---: | :--- | :--- | :--- | :---: | :--- |
| **01** | **TrendPulse**（女装鞋履选品决策与 AI 工业打样多智能体平台） | `LangGraph` · `FastAPI` · `Vue 3` · `MariaDB/MySQL` · `ChromaDB` · `Seedream 5.5` · `MCP` | 一期 50 题评测通过率 **`84.0% → 100.0%`**（SQL/四象限/安全拦截均 `100%`，Token `-10.5%`）；二期 2K 生图成功率 **`100%`** / 反向 VLM 词表一致率 **`94.4%`**；全库 **192 项 `pytest` 单测全绿** | 已上线 | [查看架构与核心源码](./projects/trend-pulse/README.md) |
| **02** | **CustomerService Agent v2.0**（电商多模态智能售后客服系统） | `LangGraph` · `FastAPI` · `Redis` · `MariaDB/MySQL` · `ChromaDB` · `bge-small-zh` · `Jieba BM25` | 20 题混合 RAG 召回 **`Top-1 30.0% → 90.0% / Top-3 50.0% → 100.0%`**（MRR@3 `0.95`）；静态 FAQ 二次问询缓存命中率 **`80.0%`**（平均延迟 **`-84.37%`**，Token **`-80.82%`**）；单轮意图去重 **`-50.0%`**；全库 **125 项 `pytest` 通过** | 已上线 | [查看架构与核心源码](./projects/customer-service-agent/README.md) |

---

## 双项目技术栈互补（OLAP vs OLTP）

两个项目按**业务边界**刻意采用不同的技术取舍，而非套用同一套模板：

| 对比维度 | Project 01 · TrendPulse（B 端分析决策） | Project 02 · CustomerService Agent v2.0（C 端在线交易） |
| :--- | :--- | :--- |
| **架构范式** | **OLAP** 离线采集入库 + 并行深度研究与生图制版 | **OLTP** 高并发状态机 + `SAVEPOINT` 主子单原子事务 |
| **MCP 策略** | **核心枢纽**：自研 FastMCP (`streamable-http`) 接外部采集/打样工具 | **刻意移除 MCP**：内部订单/售后/RAG 直调消减网络跳数与事务边界风险 |
| **Redis / 状态** | 采集源分级熔断 + 上下文 TTL 缓存 | **Redis 四合一中枢**：`WATCH` 乐观锁槽位 + 滑窗记忆 + `kb_version` 缓存 + `429` 限流 |
| **多模态落点** | 离线图文融合打标 + `Seedream` 2K 三视图打样 + 反向 VLM 质检 | 在线防幻觉质检 + 传图前防僵尸单拦截 + 三段式防 DB 连接池占死 |

---

## 仓库目录规范

```text
.
├── LICENSE                          # All Rights Reserved（仅限技术交流与面试评审）
├── README.md                        # 多项目总览导航
└── projects/
    ├── trend-pulse/                 # Project 01: TrendPulse 7 大工程支柱切片
    │   ├── README.md                # 一二期完整架构、工程取舍与双阶段量化评测摘要
    │   ├── core_modules/            # 脱敏精选核心后端、Agent、采集与测试源码（7 大支柱）
    │   └── eval_reports/            # 一期 50 题 + 二期 8 组真机量化评测报告
    └── customer-service-agent/      # Project 02: CustomerService Agent v2.0 6 大工程支柱切片
        ├── README.md                # v1->v2 重构架构、6 大技术取舍与 60 题量化对比摘要
        ├── core_modules/            # LangGraph 状态机、Redis 中枢、混合 RAG、VLM、SSE 与评测脚本
        └── eval_reports/            # 60 题黄金评测对比报告 (v1_vs_v2_benchmark_60q.md)
```

---

> 版权声明详见 [LICENSE](./LICENSE)：本仓库内容仅用于技术交流与求职面试评审，未经授权禁止商用或二次分发。
