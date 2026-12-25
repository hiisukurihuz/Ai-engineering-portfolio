"""私域趋势 PDF 与 Vogue 秀评解析入库引擎（保留精确页码与 Markdown 表格）。

核心设计（对应技术手册 4.4 节）：
1. 按页遍历 PDF，优先用 pdfplumber 提取内嵌表格（如色卡潘通对照表、面料趋势表）转为标准 Markdown Table；
2. 切分 Chunk（默认 600 字符、重叠 100 字符）时优先按段落边界切分，尽量不拦腰截断单个表格；
3. 每个 Chunk 强绑定 1-based `page_no`、`doc_title`、`season`、`category`、`source_type`，
   支撑下游报告精确标注 `[文档名 P.12]` 溯源角标。
"""

from pathlib import Path
from typing import Any

from app.infrastructure.database.chroma_client import (
    TREND_KNOWLEDGE_COLLECTION,
    get_chroma_client,
)
from app.infrastructure.logging.logger import logger


def table_to_markdown(table: list[list[str | None]]) -> str:
    """将 pdfplumber 提取的二维表格数组格式化为标准 Markdown Table。"""
    cleaned_rows: list[list[str]] = []
    for row in table:
        if not row:
            continue
        cells = [(str(cell).replace("\n", " ").strip() if cell is not None else "") for cell in row]
        if any(cells):
            cleaned_rows.append(cells)

    if not cleaned_rows:
        return ""

    col_count = max(len(r) for r in cleaned_rows)
    padded = [r + [""] * (col_count - len(r)) for r in cleaned_rows]
    header = "| " + " | ".join(padded[0]) + " |"
    separator = "| " + " | ".join(["---"] * col_count) + " |"
    body = ["| " + " | ".join(r) + " |" for r in padded[1:]]
    return "\n".join([header, separator, *body])


def chunk_page_content(
    content: str,
    *,
    chunk_size: int = 600,
    overlap: int = 100,  # 默认重叠 100 字符
) -> list[str]:
    """按段落优先切分单页内容，尽量保持 Markdown 表格完整不被拦腰截断。"""
    text = content.strip()
    if not text:
        return []
    if len(text) <= chunk_size:  #文档过小
        return [text]

    blocks = [b.strip() for b in text.split("\n\n") if b.strip()]  #优先按换页切
    chunks: list[str] = []
    current = ""

    for block in blocks:
        is_table = block.startswith("|") and "\n| ---" in block   #判断是否是表格
        # 表格块在 1.5 倍 chunk_size 内尽量整块保留
        if is_table and len(block) <= int(chunk_size * 1.5):
            if current:
                chunks.append(current.strip())
                current = ""
            chunks.append(block)
            continue

        if len(current) + len(block) + 2 <= chunk_size:  #当前块加上换页切分新块不超过 chunk_size
            current = f"{current}\n\n{block}".strip() if current else block #直接添加
            continue

        if current:
            chunks.append(current.strip())
            current = ""

        if len(block) <= chunk_size:
            current = block
        else:
            step = max(1, chunk_size - overlap)  #确定步长
            for start in range(0, len(block), step):  #按步长切分，保留重叠区域
                part = block[start : start + chunk_size].strip()
                if part:
                    chunks.append(part)
                if start + chunk_size >= len(block):
                    break

    if current:
        chunks.append(current.strip())
    return chunks


def extract_pdf_chunks(
    pdf_path: str | Path,
    *,
    doc_id: str,
    doc_title: str,
    season: str = "",
    category: str = "all",
    chunk_size: int = 600,
    overlap: int = 100,
) -> tuple[int, list[dict[str, Any]]]:
    """解析 PDF 文件为带 1-based 页码元数据的切片列表，返回 (总页数, chunks)。"""
    import pdfplumber
    import pymupdf

    path = Path(pdf_path)
    if not path.is_file():
        raise FileNotFoundError(f"趋势 PDF 文件不存在: {path}")

    all_chunks: list[dict[str, Any]] = []
    fitz_doc = pymupdf.open(str(path))  # 使用 PyMuPDF 打开 PDF 文件
    try:
        with pdfplumber.open(str(path)) as plumber_pdf:
            page_count = len(plumber_pdf.pages)
            for page_idx, page in enumerate(plumber_pdf.pages):
                page_no = page_idx + 1 #索引
                page_text = (page.extract_text() or "").strip()
                if not page_text and page_idx < len(fitz_doc):  #如果当前页无文本且索引小于总页数
                    page_text = fitz_doc[page_idx].get_text("text").strip()  #直接提取文本

                tables_md = [
                    md
                    for tbl in (page.extract_tables() or [])
                    if (md := table_to_markdown(tbl))  #海象运算符
                ]
                combined = "\n\n".join([p for p in [page_text, *tables_md] if p]).strip()
                if not combined:
                    continue

                for chunk_idx, chunk_text in enumerate(
                    chunk_page_content(combined, chunk_size=chunk_size, overlap=overlap)
                ):
                    all_chunks.append(
                        {
                            "id": f"pdf_{doc_id}_p{page_no}_c{chunk_idx}",     #添加必需元素
                            "text": chunk_text,
                            "metadata": {
                                "doc_id": str(doc_id),
                                "doc_title": doc_title,
                                "page_no": page_no,
                                "season": season,
                                "category": category,
                                "source_type": "private_pdf",
                            },
                        }
                    )
    finally:
        fitz_doc.close()

    logger.info(
        f"[Knowledge:PDF] 解析完成 | title={doc_title!r} pages={page_count} chunks={len(all_chunks)}"
    )
    return page_count, all_chunks   # 返回总页数和所有切片


def ingest_pdf_to_chroma(
    pdf_path: str | Path,
    *,
    doc_id: str,
    doc_title: str,
    season: str = "",
    category: str = "all",
    collection: Any | None = None,
) -> dict[str, int]:
    """解析趋势 PDF 并幂等写入 ChromaDB `trend_knowledge` 集合。"""
    page_count, chunks = extract_pdf_chunks(
        pdf_path,
        doc_id=doc_id,
        doc_title=doc_title,
        season=season,
        category=category,
    )
    if not chunks:
        return {"page_count": page_count, "chunks_ingested": 0}

    col = collection or get_chroma_client().get_or_create_collection(TREND_KNOWLEDGE_COLLECTION)
    col.upsert(
        ids=[c["id"] for c in chunks],
        documents=[c["text"] for c in chunks],
        metadatas=[c["metadata"] for c in chunks],
    )
    logger.info(
        f"[Knowledge:PDF] 入库 Chroma 完成 | doc_id={doc_id} pages={page_count} chunks={len(chunks)}"
    )
    return {"page_count": page_count, "chunks_ingested": len(chunks)}


def ingest_runway_review_to_chroma(
    *,
    show_id: int | str,
    brand_name: str,
    season_code: str,
    review_text: str,
    category: str = "all",
    collection: Any | None = None,
) -> int:
    """将 Vogue 官方秀评摘要切分并幂等写入 ChromaDB `trend_knowledge` 集合。"""
    chunks = chunk_page_content(review_text, chunk_size=500, overlap=80)
    if not chunks:
        return 0

    col = collection or get_chroma_client().get_or_create_collection(TREND_KNOWLEDGE_COLLECTION)
    ids = [f"vogue_{show_id}_c{idx}" for idx in range(len(chunks))]
    metadatas = [
        {
            "doc_id": f"vogue_{show_id}",
            "doc_title": f"Vogue秀评 {brand_name} {season_code}",
            "page_no": 1,
            "season": season_code,
            "category": category,
            "source_type": "vogue_review",
        }
        for _ in chunks
    ]
    col.upsert(ids=ids, documents=chunks, metadatas=metadatas)
    logger.info(
        f"[Knowledge:Review] 秀评入库 Chroma 完成 | brand={brand_name} season={season_code} chunks={len(chunks)}"
    )
    return len(chunks)
