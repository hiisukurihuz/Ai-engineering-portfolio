# AI Agent & Multimodal Engineering Portfolio

> **定位说明**：本仓库为个人 AI 应用工程作品集展示仓，按项目目录分类收录各项目的**系统架构设计、核心后端/Agent 源码切片、单元测试与量化评测报告**。  
> 为保护业务数据安全与工程版权，完整可部署工程（前端交互、生产配置文件、私域数据集与运维部署脚本）保留在私有仓库中，本仓库仅作技术能力与工程规范展示。

---

## 项目索引

| 序号 | 项目名称 | 核心技术栈 | 核心工程亮点 | 状态 | 详情入口 |
| :---: | :--- | :--- | :--- | :---: | :--- |
| **01** | **TrendPulse**（女装鞋履选品决策与 AI 工业打样多智能体平台） | `LangGraph` · `FastAPI` · `Vue 3` · `MariaDB/MySQL` · `ChromaDB` · `Seedream 5.5` · `MCP` | 显式 DAG 状态机、AST+账号双层 SQL 只读护栏、VLM 耗时降 `10x` 治理、92 词表确定性工业生图编译器、VLM 反向闭环评测（2K 成图率 100% / 一致率 94.4%） | 已落地 | [查看架构与核心源码](./projects/trend-pulse/README.md) |
| **02** | *待扩展项目槽位* | `Agent / RAG / Multimodal` | 后续新增项目按 `projects/<project-slug>/` 独立目录持续归档 | 规划中 | — |

---

## 仓库目录规范

```text
.
├── LICENSE                          # All Rights Reserved（仅限技术交流与面试评审）
├── README.md                        # 多项目总览导航
└── projects/
    └── trend-pulse/                 # Project 01: TrendPulse 核心技术切片
        ├── README.md                # 架构全景、工程难点与量化评测摘要
        ├── core_modules/            # 脱敏精选核心后端与测试源码
        └── eval_reports/            # 真机实测量化评测报告
```

---

> 版权声明详见 [LICENSE](./LICENSE)：本仓库内容仅用于技术交流与求职面试评审，未经授权禁止商用或二次分发。
