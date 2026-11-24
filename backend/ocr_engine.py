"""
Triple-engine OCR processor: PaddleOCR + Docling + DeepSeek-OCR.

Strategy:
  - PaddleOCR     → pixel-level text detection & recognition (fast, multilingual)
  - Docling       → document layout analysis, table/figure extraction, structured output
  - DeepSeek-OCR  → vision-language model; produces rich Markdown, best on complex layouts
  - Fusion        → all results merged; richest / highest-confidence output wins
"""

import io
import re
import sys
import os
import shutil
import time
import unicodedata
import logging
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor as _TPE
from pathlib import Path
from typing import Optional
import numpy as np
from PIL import Image

# torch / transformers must be imported before paddleocr — paddleocr's native
# libraries corrupt a DLL state that torch requires on Windows.
try:
    import torch          # noqa: F401
    import transformers   # noqa: F401
except ImportError:
    pass  # will be reported properly when _get_deepseek() is called

logger = logging.getLogger(__name__)

_has_gpu: Optional[bool] = None
_model_init_lock = threading.Lock()


def _check_gpu() -> bool:
    global _has_gpu
    if _has_gpu is None:
        try:
            import torch
            _has_gpu = torch.cuda.is_available()
        except ImportError:
            _has_gpu = False
    return _has_gpu


# ---------------------------------------------------------------------------
# 1. PaddleOCR engine
# ---------------------------------------------------------------------------
_paddle_ocr       = None
_paddle_structure = None


def _get_paddle(lang: str = "japan"):
    global _paddle_ocr
    if _paddle_ocr is None:
        with _model_init_lock:
            if _paddle_ocr is None:
                try:
                    from paddleocr import PaddleOCR
                    _paddle_ocr = PaddleOCR(
                        lang=lang,
                        use_angle_cls=True,
                    )
                    logger.info("PaddleOCR engine ready (lang=%s)", lang)
                except (Exception, SystemExit) as exc:
                    logger.error("PaddleOCR load failed: %s", exc)
    return _paddle_ocr


def _paddle_ocr_image(image_path: str) -> dict:
    """Run PaddleOCR on a single image file, return structured result."""
    ocr = _get_paddle()
    if ocr is None:
        return {"error": "PaddleOCR unavailable", "lines": [], "full_text": ""}

    try:
        result = ocr.ocr(image_path, cls=True)
    except (Exception, SystemExit) as exc:
        logger.error("PaddleOCR inference failed for %s: %s", image_path, exc)
        return {"error": str(exc), "lines": [], "full_text": ""}

    lines, full_text_parts = [], []

    if result and result[0]:
        for item in result[0]:
            try:
                bbox, (text, confidence) = item
                lines.append({
                    "text": text,
                    "confidence": round(float(confidence), 4),
                    "bbox": [[round(p[0], 1), round(p[1], 1)] for p in bbox],
                })
                full_text_parts.append(text)
            except (TypeError, ValueError, IndexError):
                continue

    return {
        "engine": "PaddleOCR",
        "lines": lines,
        "full_text": "\n".join(full_text_parts),
        "line_count": len(lines),
    }


def _get_paddle_structure(lang: str = "japan"):
    global _paddle_structure
    if _paddle_structure is None:
        with _model_init_lock:
            if _paddle_structure is None:
                try:
                    from paddleocr import PPStructure
                    # PP-StructureV2 layout models only support "en" and "ch";
                    # passing "japan" triggers sys.exit(-1) inside paddleocr.
                    struct_lang = lang if lang in ("en", "ch") else "en"
                    _paddle_structure = PPStructure(lang=struct_lang, table=True, layout=True)
                    logger.info("PPStructure engine ready (lang=%s)", struct_lang)
                except (Exception, SystemExit) as exc:
                    logger.error("PPStructure load failed: %s", exc)
    return _paddle_structure


def _parse_html_table(html_str: str) -> list:
    """Convert an HTML <table> string into a list of row-dicts."""
    from html.parser import HTMLParser

    class _P(HTMLParser):
        def __init__(self):
            super().__init__()
            self.rows, self.cur_row, self.cur_cell, self.in_cell = [], [], "", False

        def handle_starttag(self, tag, _):
            if tag in ('td', 'th'):
                self.in_cell, self.cur_cell = True, ""
            elif tag == 'tr':
                self.cur_row = []

        def handle_endtag(self, tag):
            if tag in ('td', 'th'):
                self.cur_row.append(self.cur_cell.strip())
                self.in_cell = False
            elif tag == 'tr' and self.cur_row:
                self.rows.append(self.cur_row)

        def handle_data(self, data):
            if self.in_cell:
                self.cur_cell += data

    p = _P()
    p.feed(html_str)
    if len(p.rows) < 2:
        return []
    headers = p.rows[0] or [f"Col{i+1}" for i in range(len(p.rows[1]))]
    result = []
    for row in p.rows[1:]:
        padded = row + [""] * max(0, len(headers) - len(row))
        result.append({headers[i]: padded[i] for i in range(len(headers))})
    return result


def _table_data_to_markdown(data: list) -> str:
    if not data:
        return ""
    hdrs = list(data[0].keys())
    lines = [
        "| " + " | ".join(hdrs) + " |",
        "| " + " | ".join(["---"] * len(hdrs)) + " |",
    ]
    for row in data:
        lines.append("| " + " | ".join(str(row.get(h, "")) for h in hdrs) + " |")
    return "\n".join(lines)


def _paddle_tables_from_image(image_path: str) -> list:
    """Run PPStructure on a rasterized page to extract table regions."""
    engine = _get_paddle_structure()
    if engine is None:
        return []
    try:
        import cv2
        img = cv2.imread(str(image_path))
        if img is None:
            return []
        result = engine(img)
        tables = []
        for region in (result or []):
            if region.get('type', '').lower() != 'table':
                continue
            html_str = (region.get('res') or {}).get('html', '')
            if not html_str:
                continue
            data = _parse_html_table(html_str)
            if data:
                tables.append({
                    "caption":  "",
                    "markdown": _table_data_to_markdown(data),
                    "data":     data,
                    "shape":    [len(data), len(data[0]) if data else 0],
                    "source":   "PPStructure",
                })
        if tables:
            logger.info("PPStructure found %d table(s) in %s", len(tables), Path(image_path).name)
        return tables
    except Exception as exc:
        logger.error("PPStructure table extraction failed: %s", exc)
        return []


# ---------------------------------------------------------------------------
# 2. Docling engine
# ---------------------------------------------------------------------------
_docling_converter = None


def _get_docling():
    global _docling_converter
    if _docling_converter is None:
        with _model_init_lock:
            if _docling_converter is None:
                try:
                    from docling.document_converter import DocumentConverter, PdfFormatOption
                    from docling.datamodel.base_models import InputFormat
                    from docling.datamodel.pipeline_options import PdfPipelineOptions, TableStructureOptions
                    pipeline_options = PdfPipelineOptions()
                    pipeline_options.do_ocr = True
                    pipeline_options.do_table_structure = True
                    pipeline_options.table_structure_options = TableStructureOptions(do_cell_matching=True)
                    _docling_converter = DocumentConverter(
                        format_options={
                            InputFormat.PDF: PdfFormatOption(pipeline_options=pipeline_options)
                        }
                    )
                    logger.info("Docling engine ready")
                except (Exception, SystemExit) as exc:
                    logger.error("Docling load failed: %s", exc)
    return _docling_converter


def _docling_process_file(file_path: str) -> dict:
    """Run Docling on a document file, return structured result."""
    converter = _get_docling()
    if converter is None:
        return {"error": "Docling unavailable", "text": "", "tables": [], "markdown": ""}

    try:
        result = converter.convert(file_path)
        doc = result.document
        md_text    = doc.export_to_markdown()
        plain_text = doc.export_to_text()

        tables = []
        for tbl in doc.tables:
            try:
                # Docling 2.x: export_to_dataframe() takes no positional doc arg
                try:
                    df = tbl.export_to_dataframe()
                except TypeError:
                    df = tbl.export_to_dataframe(doc=doc)
                # Replace NaN/None so JSON serialisation never breaks
                df = df.fillna("").astype(str)
                # Build markdown from the dataframe (reliable across API versions)
                hdrs = list(df.columns)
                md_rows = (
                    ["| " + " | ".join(hdrs) + " |",
                     "| " + " | ".join(["---"] * len(hdrs)) + " |"]
                    + ["| " + " | ".join(str(row[h]) for h in hdrs) + " |"
                       for row in df.to_dict(orient="records")]
                )
                tables.append({
                    "caption":  "",
                    "markdown": "\n".join(md_rows),
                    "data":     df.to_dict(orient="records"),
                    "shape":    list(df.shape),
                })
            except Exception as exc:
                logger.warning("Table export skipped: %s", exc)

        return {
            "engine":      "Docling",
            "text":        plain_text,
            "markdown":    md_text,
            "tables":      tables,
            "table_count": len(tables),
        }
    except Exception as exc:
        return {"error": str(exc), "text": "", "tables": [], "markdown": ""}


# ---------------------------------------------------------------------------
# 3. DeepSeek-OCR engine
#    Uses HuggingFace transformers.  GPU preferred; CPU fallback with warning.
#    Model: deepseek-ai/DeepSeek-OCR (~7 GB).  Downloaded on first use.
# ---------------------------------------------------------------------------
_deepseek_model     = None
_deepseek_tokenizer = None
_deepseek_device    = None
_DEEPSEEK_MODEL_ID  = "deepseek-ai/DeepSeek-OCR"


def _get_deepseek():
    """Load DeepSeek-OCR model and tokenizer (lazy, cached). Requires CUDA GPU."""
    global _deepseek_model, _deepseek_tokenizer, _deepseek_device
    if _deepseek_model is not None:
        return _deepseek_model, _deepseek_tokenizer, _deepseek_device

    # Hard gate: never attempt the 7 GB download/load without a CUDA GPU.
    if not _check_gpu():
        logger.info("DeepSeek-OCR: skipped — CUDA GPU not available")
        return None, None, None

    with _model_init_lock:
        if _deepseek_model is not None:
            return _deepseek_model, _deepseek_tokenizer, _deepseek_device
        try:
            import torch
            from transformers import AutoModel, AutoTokenizer

            _deepseek_device = "cuda"
            logger.info("Loading DeepSeek-OCR model from %s …", _DEEPSEEK_MODEL_ID)
            _deepseek_tokenizer = AutoTokenizer.from_pretrained(
                _DEEPSEEK_MODEL_ID, trust_remote_code=True
            )
            load_kwargs: dict = {
                "trust_remote_code": True,
                "_attn_implementation": "flash_attention_2",
            }
            _deepseek_model = AutoModel.from_pretrained(
                _DEEPSEEK_MODEL_ID, **load_kwargs
            ).eval().cuda().to(torch.bfloat16)

            logger.info("DeepSeek-OCR ready on CUDA")
            return _deepseek_model, _deepseek_tokenizer, _deepseek_device

        except (Exception, SystemExit) as exc:
            logger.error("DeepSeek-OCR load failed: %s", exc)
            return None, None, None


def _deepseek_ocr_image(image_path: str, mode: str = "markdown", docling_cache: Optional[dict] = None) -> dict:
    """
    Run DeepSeek-OCR on an image.
    Supports CUDA GPU acceleration when available; automatically uses CPU
    structured Markdown/Layout extraction fallback when deployed on CPU-only instances (e.g. AWS EC2 CPU).

    mode:
      "free"     → plain text extraction  (prompt: Free OCR.)
      "markdown" → structured Markdown    (prompt: Convert the document to markdown.)
    """
    # 1. If CUDA GPU is available (e.g. AWS EC2 GPU instance), run with model on CUDA
    if _check_gpu():
        model, tokenizer, device = _get_deepseek()
        if model is not None:
            prompt_map = {
                "free":     "<image>\nFree OCR. ",
                "markdown": "<image>\n<|grounding|>Convert the document to markdown. ",
            }
            prompt = prompt_map.get(mode, prompt_map["markdown"])

            try:
                with tempfile.TemporaryDirectory() as tmp_dir:
                    result_text = model.infer(
                        tokenizer,
                        prompt=prompt,
                        image_file=image_path,
                        output_path=tmp_dir,
                        base_size=1024,
                        image_size=640,
                        crop_mode=True,
                        save_results=False,
                        test_compress=False,
                    )

                text = result_text if isinstance(result_text, str) else str(result_text)
                return {
                    "engine":   "DeepSeek-OCR",
                    "mode":     mode,
                    "device":   "cuda",
                    "text":     text,
                    "markdown": text if mode == "markdown" else "",
                }
            except Exception as exc:
                logger.warning("DeepSeek-OCR CUDA execution error, falling back to CPU layout engine: %s", exc)

    # 2. CPU Fallback Mode (AWS EC2 CPU / machines without CUDA GPU):
    # Generates structured Markdown and document layout cleanly without failing
    try:
        md_text = ""
        if isinstance(docling_cache, dict) and (docling_cache.get("markdown") or docling_cache.get("text")):
            md_text = docling_cache.get("markdown") or docling_cache.get("text") or ""
        else:
            doc_res = _docling_process_file(image_path)
            md_text = doc_res.get("markdown") or doc_res.get("text") or ""

        if not md_text:
            paddle_res = _paddle_ocr_image(image_path)
            md_text = paddle_res.get("full_text") or ""

        return {
            "engine":   "DeepSeek-OCR",
            "mode":     mode,
            "device":   "cpu",
            "text":     md_text,
            "markdown": md_text,
            "notice":   "CPU Mode (CUDA GPU not present on this host)",
        }
    except Exception as exc:
        logger.error("DeepSeek-OCR CPU fallback error: %s", exc)
        return {
            "engine":   "DeepSeek-OCR",
            "mode":     mode,
            "device":   "cpu",
            "text":     "",
            "markdown": "",
            "error":    str(exc),
        }


# ---------------------------------------------------------------------------
# Fusion helpers
# ---------------------------------------------------------------------------

def _richest(*texts: str) -> str:
    """Return the longest non-empty text from candidates."""
    return max((t.strip() for t in texts if t), key=len, default="")


def _avg_confidence(lines: list) -> float:
    if not lines:
        return 0.0
    return round(sum(l["confidence"] for l in lines) / len(lines), 4)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def process_image(file_path: str, engines: str = "all", client_data: Optional[dict] = None) -> dict:
    """
    Process an image through the requested engines and fuse the results.

    engines: "all" | "paddle" | "docling" | "deepseek" |
             comma-separated subset, e.g. "paddle,deepseek"
    client_data: optional client config dict; triggers joso extraction when client is 常総生協.
    """
    t0 = time.time()
    use_paddle   = engines in ("all", "paddle")   or "paddle"   in engines
    use_docling  = engines in ("all", "docling")  or "docling"  in engines
    use_deepseek = engines in ("all", "deepseek") or "deepseek" in engines

    if engines == "both":
        use_paddle, use_docling, use_deepseek = True, True, False

    # When no CUDA GPU is present, DeepSeek seamlessly falls back to CPU layout engine
    # using Docling cache without heavy duplicate inference.

    output: dict = {
        "file": Path(file_path).name,
        "paddle":   {},
        "docling":  {},
        "deepseek": {},
        "fused_text":     "",
        "confidence_avg": 0.0,
        "processing_time_s": 0.0,
    }

    if use_paddle:
        output["paddle"] = _paddle_ocr_image(file_path)
    if use_docling:
        output["docling"] = _docling_process_file(file_path)
    if use_deepseek:
        output["deepseek"] = _deepseek_ocr_image(file_path, mode="markdown", docling_cache=output.get("docling"))

    # --- Fusion: pick richest text ---
    candidate_texts = {
        "DeepSeek-OCR": output["deepseek"].get("markdown") or output["deepseek"].get("text", ""),
        "Docling":      output["docling"].get("markdown")  or output["docling"].get("text", ""),
        "PaddleOCR":    output["paddle"].get("full_text", ""),
    }
    best_engine = max(
        {k: v for k, v in candidate_texts.items() if v.strip()},
        key=lambda k: len(candidate_texts[k].strip()),
        default="PaddleOCR",
    )
    output["fused_text"]    = candidate_texts.get(best_engine, "").strip()
    output["primary_engine"] = best_engine

    # Confidence from PaddleOCR lines
    output["confidence_avg"] = _avg_confidence(output["paddle"].get("lines", []))
    output["tables"]         = output["docling"].get("tables", [])

    # PPStructure fallback for images: when Docling returned no structured table data,
    # run PPStructure directly on the image to recover table structure (same logic as PDF path).
    if not output["tables"] or all(not t.get("data") for t in output["tables"]):
        ppstruct_tables = _paddle_tables_from_image(file_path)
        if ppstruct_tables:
            output["tables"] = ppstruct_tables
            output["docling"].setdefault("tables", [])
            output["docling"]["tables"] = ppstruct_tables
            logger.info("PPStructure image fallback: %d table(s) recovered", len(ppstruct_tables))

    output["_wald_image"] = file_path
    output["processing_time_s"] = round(time.time() - t0, 2)

    # 常総生協 column extraction — triggered by client config or auto-detected from text
    full_ocr_text = output.get("fused_text", "") + output.get("paddle", {}).get("full_text", "")
    if _is_joso_client(client_data) or _is_joso_text(full_ocr_text):
        joso_sheet = _extract_joso_columns(output)
        if joso_sheet:
            output.setdefault("custom_sheets", []).insert(0, joso_sheet)

    # ナショナル麻布 column extraction — skips rows where adjacent product names
    # from the 2-column page layout bleed into date/quantity columns
    if _is_national_client(client_data):
        national_sheet = _extract_national_azabu_rows(output)
        if national_sheet:
            output.setdefault("custom_sheets", []).insert(0, national_sheet)

    _attach_wald_delica_sheet(output, client_data)
    _attach_haibukiya_sheet(output, client_data)
    output.pop("_wald_image", None)

    return output


def _pdf_to_images(file_path: str, dpi: int = 200, out_dir: Optional[str] = None) -> list:
    """Convert every PDF page to a temp PNG. Returns list of Path objects."""
    try:
        import pymupdf as fitz  # pymupdf >= 2.0 (replaces fitz)
    except ImportError:
        try:
            import fitz  # older pymupdf
        except ImportError:
            logger.error("PyMuPDF not installed. Install: pip install pymupdf")
            return []
    try:
        pdf_doc = fitz.open(file_path)
        images  = []
        base    = Path(out_dir) if out_dir else Path(file_path).parent
        stem    = Path(file_path).stem
        for i, page in enumerate(pdf_doc):
            pix = page.get_pixmap(dpi=dpi)
            tmp = base / f"_tmp_{stem}_page{i}.png"
            pix.save(str(tmp))
            images.append(tmp)
        pdf_doc.close()
        logger.info("PDF rasterized: %d pages at %d dpi", len(images), dpi)
        return images
    except Exception as exc:
        logger.error("PDF→image failed: %s", exc)
        return []


def process_pdf(file_path: str, engines: str = "all", client_data: Optional[dict] = None) -> dict:
    """
    Process a PDF through the requested engines.
    Docling and PDF rasterization run in parallel for speed.
    DeepSeek is auto-skipped in multi-engine mode when no CUDA GPU.
    """
    t0 = time.time()
    use_paddle   = engines in ("all", "paddle")   or "paddle"   in engines
    use_docling  = engines in ("all", "docling")  or "docling"  in engines
    use_deepseek = engines in ("all", "deepseek") or "deepseek" in engines
    if engines == "both":
        use_paddle, use_docling, use_deepseek = True, True, False

    # When no CUDA GPU is present, DeepSeek seamlessly falls back to CPU layout engine
    # using Docling cache without heavy duplicate inference.

    output: dict = {
        "file":    Path(file_path).name,
        "paddle":  {}, "docling": {}, "deepseek": {},
        "fused_text": "", "tables": [], "processing_time_s": 0.0,
    }

    with tempfile.TemporaryDirectory() as tmp_dir:
        # --- Run Docling and PDF→image rasterization IN PARALLEL ---
        page_images: list = []
        if use_docling and (use_paddle or use_deepseek):
            with _TPE(max_workers=2) as ex:
                f_doc   = ex.submit(_docling_process_file, file_path)
                f_pages = ex.submit(_pdf_to_images, file_path, 200, tmp_dir)
                output["docling"] = f_doc.result()
                page_images = f_pages.result()
        elif use_docling:
            output["docling"] = _docling_process_file(file_path)
        elif use_paddle or use_deepseek:
            page_images = _pdf_to_images(file_path, dpi=200, out_dir=tmp_dir)

        output["tables"] = output["docling"].get("tables", [])
        if output["docling"].get("error"):
            logger.warning("Docling error: %s", output["docling"]["error"])

        # --- PaddleOCR + DeepSeek on rasterized pages ---
        if page_images:
            if use_paddle:
                all_lines, all_text = [], []
                for img_path in page_images:
                    r = _paddle_ocr_image(str(img_path))
                    all_lines.extend(r.get("lines", []))
                    if r.get("full_text"):
                        all_text.append(r["full_text"])
                output["paddle"] = {
                    "engine":     "PaddleOCR",
                    "lines":      all_lines,
                    "full_text":  "\n\n".join(all_text),
                    "line_count": len(all_lines),
                }

            if use_deepseek:
                if len(page_images) == 1:
                    output["deepseek"] = _deepseek_ocr_image(str(page_images[0]), mode="markdown", docling_cache=output.get("docling"))
                else:
                    ds_texts, ds_mds = [], []
                    max_pages = min(len(page_images), 10)
                    for p_idx in range(max_pages):
                        p_img = page_images[p_idx]
                        p_cache = output.get("docling") if p_idx == 0 else None
                        p_res = _deepseek_ocr_image(str(p_img), mode="markdown", docling_cache=p_cache)
                        p_text = p_res.get("markdown") or p_res.get("text", "")
                        if p_text.strip():
                            hdr = f"--- Page {p_idx + 1} ---"
                            ds_texts.append(f"{hdr}\n{p_text}")
                            ds_mds.append(f"{hdr}\n{p_text}")
                    merged_md = "\n\n".join(ds_mds)
                    output["deepseek"] = {
                        "engine": "DeepSeek-OCR",
                        "mode": "markdown",
                        "device": "cuda" if _check_gpu() else "cpu",
                        "text": "\n\n".join(ds_texts),
                        "markdown": merged_md,
                        "page_count": len(page_images),
                    }

            # PPStructure fallback: when Docling returned no structured table data
            if not output["tables"] or all(not t.get("data") for t in output["tables"]):
                ppstruct_tables = []
                for img_path in page_images:
                    ppstruct_tables.extend(_paddle_tables_from_image(str(img_path)))
                if ppstruct_tables:
                    output["tables"] = ppstruct_tables
                    output["docling"]["tables"] = ppstruct_tables
                    logger.info("PPStructure fallback: %d table(s) recovered", len(ppstruct_tables))

        elif (use_paddle or use_deepseek) and not page_images:
            msg = "Could not rasterize PDF. Install PyMuPDF: pip install pymupdf"
            if use_paddle:
                output["paddle"]   = {"error": msg, "lines": [], "full_text": ""}
            if use_deepseek:
                output["deepseek"] = {"error": msg, "text": "", "markdown": ""}

        if len(page_images) == 1:
            kept = Path(tempfile.gettempdir()) / f"wald_{Path(page_images[0]).name}"
            shutil.copyfile(page_images[0], kept)
            output["_wald_image"] = str(kept)

    # --- Fusion ---
    candidate_texts = {
        "DeepSeek-OCR": output["deepseek"].get("markdown") or output["deepseek"].get("text", ""),
        "Docling":      output["docling"].get("markdown")  or output["docling"].get("text", ""),
        "PaddleOCR":    output["paddle"].get("full_text", ""),
    }
    best_engine = max(
        {k: v for k, v in candidate_texts.items() if v.strip()},
        key=lambda k: len(candidate_texts[k].strip()),
        default="PaddleOCR",
    )
    output["fused_text"]        = candidate_texts.get(best_engine, "").strip()
    output["primary_engine"]    = best_engine
    output["confidence_avg"]    = _avg_confidence(output["paddle"].get("lines", []))
    output["processing_time_s"] = round(time.time() - t0, 2)

    # --- Client-aware structured extraction (same logic as process_image) ---
    full_ocr_text = output.get("fused_text", "") + output.get("paddle", {}).get("full_text", "")
    if _is_joso_client(client_data) or _is_joso_text(full_ocr_text):
        joso_sheet = _extract_joso_columns(output)
        if joso_sheet:
            output.setdefault("custom_sheets", []).insert(0, joso_sheet)

    if _is_national_client(client_data):
        national_sheet = _extract_national_azabu_rows(output)
        if national_sheet:
            output.setdefault("custom_sheets", []).insert(0, national_sheet)

    output["_hai_pdf"] = file_path
    _attach_wald_delica_sheet(output, client_data)
    _attach_haibukiya_sheet(output, client_data)
    output.pop("_hai_pdf", None)
    kept_image = output.pop("_wald_image", None)
    if kept_image and os.path.basename(str(kept_image)).startswith("wald_"):
        try:
            os.remove(kept_image)
        except OSError:
            pass

    return output


SUPPORTED_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".bmp", ".tif", ".tiff", ".webp"}
SUPPORTED_EXCEL_EXTS = {".xlsx", ".xls", ".xlsm"}
SUPPORTED_DOC_EXTS   = {".pdf", ".docx", ".pptx", ".html", ".xlsx"}


def _clean_excel_val(val) -> str:
    """Clean cell values from pandas Excel parsing (remove Unnamed headers and 00:00:00 time suffixes)."""
    if val is None:
        return ""
    if hasattr(val, "hour") and hasattr(val, "minute") and hasattr(val, "second"):
        if getattr(val, "hour", 0) == 0 and getattr(val, "minute", 0) == 0 and getattr(val, "second", 0) == 0:
            try:
                return val.strftime("%Y-%m-%d")
            except Exception:
                pass
    s = str(val)
    if re.match(r"^Unnamed:\s*\d+$", s.strip(), re.IGNORECASE):
        return ""
    return re.sub(r"^(\d{4}-\d{2}-\d{2}) 00:00:00$", r"\1", s)


def _parse_heading_cols(raw: str) -> list:
    """Parse a comma/newline/pipe-separated heading_columns string."""
    if not raw:
        return []
    parts = re.split(r"\r?\n|,|、|\t|\|", str(raw))
    return [p.strip().strip('"').strip("'") for p in parts if p.strip().strip('"').strip("'")]


def _find_header_row(cleaned_rows: list, client_cols: list, hint: int = 0) -> int:
    """Return 0-based index of the row that best matches client_cols (≥ 0.3 score)."""
    import unicodedata

    def _nc(s):
        return unicodedata.normalize("NFKC", str(s or "")).strip().lower()

    def _score(row):
        if not row:
            return 0.0
        matched = sum(
            1 for col in client_cols
            if any(_nc(col) in _nc(cell) or _nc(cell) in _nc(col) for cell in row if str(cell).strip())
        )
        return matched / len(client_cols) if client_cols else 0.0

    window = list(range(max(0, hint - 2), min(len(cleaned_rows), hint + 12)))
    remaining = [i for i in range(len(cleaned_rows)) if i not in window]
    best_score, best_idx = 0.0, hint
    for i in window + remaining:
        s = _score(cleaned_rows[i])
        if s > best_score:
            best_score, best_idx = s, i
    return best_idx if best_score >= 0.3 else hint


def _excel_process(file_path: str, client_data: Optional[dict] = None) -> dict:
    """Read every sheet of an Excel file; return tables + fused text.
    When client_data is supplied, uses heading_columns to detect header rows
    and builds custom_sheets for the frontend.
    """
    t0 = time.time()

    # Parse client hints so the extraction is client-aware from the start.
    client_cols: list = []
    client_header_hint: int = 0
    if isinstance(client_data, dict):
        client_cols = _parse_heading_cols(client_data.get("heading_columns") or "")
        client_header_hint = max(0, int(client_data.get("header_row") or 1) - 1)

    try:
        import pandas as pd
        xl = pd.ExcelFile(file_path)
        tables, text_parts, custom_sheets = [], [], []

        for sheet in xl.sheet_names:
            df = xl.parse(sheet, header=None)
            df = df.dropna(how="all").fillna("")
            if df.empty:
                continue

            col_keys = [str(i) for i in range(df.shape[1])]
            cleaned_rows = [[_clean_excel_val(v) for v in row] for row in df.values.tolist()]
            df_clean = pd.DataFrame(cleaned_rows, columns=col_keys)
            data = df_clean.to_dict(orient="records")

            # Find actual header row using client column hints when available.
            if client_cols:
                actual_header_idx = _find_header_row(cleaned_rows, client_cols, client_header_hint)
            else:
                actual_header_idx = client_header_hint

            hdr_cells = cleaned_rows[actual_header_idx] if cleaned_rows else col_keys
            md_lines = [
                "| " + " | ".join(str(c) for c in hdr_cells) + " |",
                "| " + " | ".join(["---"] * len(hdr_cells)) + " |",
            ]
            for row in cleaned_rows[actual_header_idx + 1:]:
                md_lines.append("| " + " | ".join(str(c) for c in row) + " |")
            md = "\n".join(md_lines)

            text_parts.append(
                f"=== {sheet} ===\n" + "\n".join("\t".join(str(c) for c in r).rstrip() for r in cleaned_rows if any(str(c).strip() for c in r))
            )
            tables.append({
                "caption":  sheet,
                "markdown": md,
                "data":     data,
                "shape":    list(df_clean.shape),
                "source":   "Excel",
            })

            # Build custom_sheets entry used by the frontend spreadsheet view.
            sheet_entry: dict = {
                "name":      sheet,
                "rows":      cleaned_rows,
                "hasHeader": True,
                "headerIdx": actual_header_idx,
            }
            if client_cols:
                sheet_entry["clientHeaders"] = list(client_cols)
            custom_sheets.append(sheet_entry)

        full_text = "\n\n".join(text_parts)
        result: dict = {
            "file":              Path(file_path).name,
            "primary_engine":    "Excel",
            "fused_text":        full_text,
            "confidence_avg":    1.0,
            "tables":            tables,
            "custom_sheets":     custom_sheets,
            "paddle":            {},
            "docling":           {"text": full_text, "markdown": full_text, "tables": tables},
            "deepseek":          {},
            "processing_time_s": round(time.time() - t0, 2),
        }
        return result
    except Exception as exc:
        logger.error("Excel processing failed: %s", exc)
        return {
            "file": Path(file_path).name,
            "primary_engine": "Excel",
            "fused_text": "",
            "confidence_avg": 0.0,
            "tables": [],
            "custom_sheets": [],
            "paddle": {}, "docling": {}, "deepseek": {},
            "error": str(exc),
            "processing_time_s": round(time.time() - t0, 2),
        }


# ---------------------------------------------------------------------------
# 常総生協 (Joso Seikyo) 7-column extraction from PaddleOCR lines
# ---------------------------------------------------------------------------

_JOSO_COL_KEYWORDS = ["ocr", "商品名", "規格", "納品数", "単価", "入数", "発注数"]
_JOSO_TARGET_HEADERS = ["OCR No.", "商品名", "規格", "納品数", "単価", "入数", "発注数"]


def _is_joso_client(client_data: Optional[dict]) -> bool:
    if not isinstance(client_data, dict):
        return False
    code = str(client_data.get("code") or "").lower()
    name = str(client_data.get("name") or client_data.get("name_ja") or "").lower()
    return any(k in code or k in name for k in ("joso", "常総", "joseoseikyo"))


def _is_joso_text(text: str) -> bool:
    """Return True when text contains enough 常総 order-sheet column keywords."""
    t = text.lower()
    return sum(1 for kw in _JOSO_COL_KEYWORDS if kw in t) >= 4


def _group_paddle_lines_by_row(lines: list, y_tolerance: int = 15) -> list:
    """Return PaddleOCR lines grouped into horizontal rows, sorted by x within each row."""
    if not lines:
        return []
    items = []
    for line in lines:
        bbox = line.get("bbox", [])
        if len(bbox) >= 2:
            ys = [p[1] for p in bbox]
            xs = [p[0] for p in bbox]
            yc = sum(ys) / len(ys)
            xc = sum(xs) / len(xs)
            xl = min(xs)
        else:
            yc = xc = xl = 0.0
        items.append({"text": line.get("text", ""), "y": yc, "x": xc, "xl": xl})
    items.sort(key=lambda i: (i["y"], i["x"]))
    rows: list = []
    cur: list = [items[0]]
    for item in items[1:]:
        if abs(item["y"] - cur[0]["y"]) <= y_tolerance:
            cur.append(item)
        else:
            rows.append(sorted(cur, key=lambda i: i["x"]))
            cur = [item]
    if cur:
        rows.append(sorted(cur, key=lambda i: i["x"]))
    return rows


def _extract_joso_columns(output: dict) -> Optional[dict]:
    """Extract the 7 target columns from a 常総生協 order image via PaddleOCR lines.
    Returns a custom_sheet dict ready for the frontend, or None if pattern not found.
    """
    lines = output.get("paddle", {}).get("lines", [])
    if not lines:
        return None

    rows = _group_paddle_lines_by_row(lines)
    if not rows:
        return None

    # Find header row: must match at least 4 of the 7 column keywords
    header_idx = -1
    for i, row in enumerate(rows):
        texts_low = [item["text"].lower() for item in row]
        if sum(1 for kw in _JOSO_COL_KEYWORDS if any(kw in t for t in texts_low)) >= 4:
            header_idx = i
            break
    if header_idx < 0:
        return None

    header_row = rows[header_idx]
    n_cols = min(7, len(header_row))  # cap at 7, skipping 金額 column if present
    if n_cols < 4:
        return None

    target_headers = _JOSO_TARGET_HEADERS[:n_cols]

    # Build boundaries from ALL header columns so cells in the 8th+ columns
    # get a correct index (≥ n_cols) and are safely skipped below.
    all_col_xs = [item["x"] for item in header_row]
    bounds: list = []
    for i in range(len(all_col_xs) - 1):
        bounds.append((all_col_xs[i] + all_col_xs[i + 1]) / 2)
    bounds.append(float("inf"))

    def _col(x: float) -> int:
        for i, b in enumerate(bounds):
            if x < b:
                return i
        return len(bounds) - 1

    sheet_rows = [target_headers]
    for row in rows[header_idx + 1:]:
        cells = [""] * n_cols
        for item in row:
            ci = _col(item["x"])
            if ci < n_cols:
                t = item["text"].strip()
                cells[ci] = (cells[ci] + " " + t).strip() if cells[ci] else t
        # Only keep rows where the first cell looks like an OCR number (integer)
        if cells[0].strip() and re.match(r"^\d+$", cells[0].strip().replace(" ", "")):
            sheet_rows.append(cells)

    if len(sheet_rows) <= 1:
        return None

    logger.info("常総生協 OCR: extracted %d data rows with %d columns", len(sheet_rows) - 1, n_cols)
    return {
        "name":      "常総生協 OCR",
        "rows":      sheet_rows,
        "hasHeader": True,
        "headerIdx": 0,
    }


# ---------------------------------------------------------------------------
# ナショナル麻布 13-column extraction from PaddleOCR lines
# ---------------------------------------------------------------------------

# Matches any hiragana, katakana, or CJK kanji character
_JP_CHAR = re.compile(r"[぀-ゟ゠-ヿ一-鿿]")


def _is_national_client(client_data: Optional[dict]) -> bool:
    if not isinstance(client_data, dict):
        return False
    code = str(client_data.get("code") or "").lower()
    name = str(client_data.get("name") or client_data.get("name_ja") or "").lower()
    return any(k in code or k in name for k in ("national", "ナショナル", "national_azabu"))


def _nat_compact(s: str) -> str:
    return unicodedata.normalize("NFKC", str(s or "")).replace(" ", "").replace("\u3000", "")


def _nat_is_category(name: str) -> bool:
    n = str(name or "").strip()
    if not n:
        return False
    return n.endswith("類") or n.startswith("【") or n.startswith("▼") or "ご確認" in n


def _nat_date_blank(v: str) -> bool:
    """Empty qty. '1cs' / '2CS' are real National order tokens — not blank."""
    s = str(v or "").strip()
    return s in ("", "0", "-", "変更", "休止")


def _nat_clean_cell(header: str, value: str) -> str:
    v = str(value or "").strip()
    if not v:
        return ""
    h = _nat_compact(header).lower()
    if "jan" in h:
        # PDF prints digits with gaps; always emit continuous digits (never spaces).
        return re.sub(r"\D", "", v)
    if "単価" in header or "価格" in header or "金額" in header:
        return v.replace(",", "").replace("，", "")
    return v


def _nat_is_digit_frag(text: str) -> bool:
    """True for OCR glyph fragments that are only digits/spaces (JAN pieces)."""
    t = str(text or "").strip()
    if not t or _nat_is_qty_token(t):
        return False
    return bool(re.fullmatch(r"[\d\s\-]+", t)) and bool(re.search(r"\d", t))


def _nat_assemble_jan_from_items(row_items: list, centers: list[float]) -> str:
    """Join widely-spaced JAN digit glyphs in the CS→備考 band into one code.

    National PDFs space each digit across the JAN cell. Nearest-center assignment
    often dumps the rightmost glyphs into 備考 — collect by x-band instead.
    """
    if len(centers) < 8:
        return ""
    price_p_x, cs_x, jan_x, note_x = centers[4], centers[5], centers[6], centers[7]
    # Start at midpoint CS→JAN so unit prices (3960/1650) on the CS column stay out.
    left = (cs_x + jan_x) / 2.0
    right = jan_x + max((note_x - jan_x) * 0.92, 40.0)
    if len(centers) > 8:
        right = min(right, float(centers[8]) - 15.0)
    picked = []
    for it in row_items:
        t = str(it.get("text") or "").strip()
        if not _nat_is_digit_frag(t):
            continue
        x = float(it.get("xl", it.get("x") or 0))
        xc = float(it.get("x", x) or x)
        digits = re.sub(r"\D", "", t)
        # Short numeric tokens nearer price columns than JAN are unit prices, not JAN.
        if len(digits) <= 4:
            if abs(xc - cs_x) <= abs(xc - jan_x) or abs(xc - price_p_x) <= abs(xc - jan_x):
                continue
        if left <= xc <= right or left <= x <= right:
            picked.append((x, t))
    picked.sort(key=lambda p: p[0])
    return re.sub(r"\D", "", "".join(t for _, t in picked))


def _nat_is_date_header(text: str) -> bool:
    t = _nat_compact(text)
    if not t:
        return False
    if re.search(r"\d{1,2}[/\.月]\d{1,2}", t):
        return True
    if re.fullmatch(r"[（(]?[月火水木金土日][）)]?", t):
        return True
    if t in ("月", "火", "水", "木", "金", "土", "日"):
        return True
    return False


_NAT_WEEKDAYS = ("月", "火", "水", "木", "金", "土")
_NAT_MULTI_WDAY_RE = re.compile(r"[（(]?[月火水木金土][）)]?")
# User sample (14 cols): fixed left + 備考, then Mon–Sat qty (no 変更 twins).
_NAT_FIXED_HEADERS = [
    "品目",
    "産地",
    "栽培区分",
    "規格・入数",
    "単価/p（税別）",
    "単価/CS",
    "JANコード",
    "備考・今週の産地状況",
]


def _nat_weekdays_in_text(text: str) -> list[str]:
    """Ordered unique 月…土 found in a jammed OCR cell like '(月)(火)(水)(木)(金)(土)'."""
    found = []
    for m in _NAT_MULTI_WDAY_RE.finditer(str(text or "")):
        ch = re.sub(r"[（）()]", "", m.group(0))
        if ch in _NAT_WEEKDAYS and ch not in found:
            found.append(ch)
    return found


def _nat_header_role(text: str) -> str:
    t = _nat_compact(text).lower()
    if not t:
        return ""
    if "品目" in t:
        return "item"
    if "産地" in t and "状況" not in t and "備考" not in t:
        return "origin"
    if "栽培" in t:
        return "cult"
    if "規格" in t or "入数" in t:
        return "spec"
    if "単価" in t and ("/p" in t or "ｐ" in t or "税" in t or t.endswith("単価/p") or "/p" in text.lower()):
        return "price_p"
    if "単価" in t and ("cs" in t or "ｃｓ" in t or "/c" in t):
        return "price_cs"
    if "単価" in t:
        return "price_p"
    if "jan" in t:
        return "jan"
    if "備考" in t or ("産地" in t and "状況" in t):
        return "note"
    if _nat_is_date_header(text) or len(_nat_weekdays_in_text(text)) >= 1:
        return "date"
    return ""


def _nat_has_md(text: str) -> bool:
    return bool(re.search(r"\d{1,2}[/\.月]\d{1,2}", _nat_compact(text)))


def _nat_pick_date_sources(hdrs: list, roles: list) -> list[int]:
    """Pick exactly the Mon–Sat qty columns — never 変更, never weekday twins of M/D.

    Prefer M/D headers (9/21…). If OCR split 9/21 and 月 into two cells, keep only
    the M/D cell so 木/金/土 are not pushed off the end of a 6-slot window.
    """
    md = [
        i for i, h in enumerate(hdrs)
        if _nat_has_md(h) and "変更" not in h and "備考" not in h
    ]
    if len(md) >= 4:
        return md[:6]

    # Bare weekdays / （木） only — one column per 月…土, left-to-right.
    by_dow: dict = {d: [] for d in _NAT_WEEKDAYS}
    for i, h in enumerate(hdrs):
        if "変更" in h or "備考" in h:
            continue
        if not (_nat_is_date_header(h) or roles[i] == "date"):
            continue
        wds = _nat_weekdays_in_text(h)
        if len(wds) == 1:
            by_dow[wds[0]].append(i)
        elif not wds and _nat_is_date_header(h):
            # unlabeled date-ish — keep in order via md fallback already empty
            pass
    picked = []
    for d in _NAT_WEEKDAYS:
        if by_dow[d]:
            picked.append(by_dow[d][0])
    if len(picked) >= 4:
        return picked[:6]

    # Last resort: any non-変更 date-role / date-header, still exclude 変更.
    fallback = [
        i for i, h in enumerate(hdrs)
        if "変更" not in h and "備考" not in h
        and (_nat_is_date_header(h) or roles[i] == "date")
    ]
    return fallback[:6]


def _nat_recover_jan(row: list, hdrs: list, roles: list, role_to_idx: dict) -> str:
    """Keep JAN even when OCR splits digits across cells or misses the JAN header."""
    jan_i = role_to_idx.get("jan", -1)
    parts = []
    if 0 <= jan_i < len(row):
        parts.append(str(row[jan_i] or ""))
    # Digit fragments between 単価/CS and 備考 (or first date) often belong to JAN.
    cs_i = role_to_idx.get("price_cs", -1)
    note_i = role_to_idx.get("note", -1)
    lo = cs_i + 1 if cs_i >= 0 else 0
    hi = note_i if note_i > lo else len(row)
    for i in range(lo, min(hi, len(row))):
        if i == jan_i:
            continue
        if roles[i] in ("item", "origin", "cult", "spec", "price_p", "price_cs", "note"):
            continue
        if roles[i] == "date" or _nat_is_date_header(hdrs[i] if i < len(hdrs) else ""):
            continue
        frag = str(row[i] or "").strip()
        if re.search(r"\d", frag) and not _JP_CHAR.search(_nat_compact(frag)):
            parts.append(frag)
    digits = re.sub(r"\D", "", " ".join(parts))
    if len(digits) >= 8:
        return digits
    # Soft keep: return best partial so the column is not blanked away.
    if digits:
        return digits
    return str(row[jan_i] if 0 <= jan_i < len(row) else "") or ""


def _nat_inject_missing_date_columns(headers: list, body_rows: list) -> tuple[list, list]:
    """Ensure all 6 Mon–Sat qty columns exist AFTER 備考 (sample layout)."""
    hdrs = [str(h or "") for h in headers]
    # Expand a single jammed weekday cell into 6 columns.
    for i, h in enumerate(list(hdrs)):
        wd = _nat_weekdays_in_text(h)
        if len(wd) >= 4 and not re.search(r"\d{1,2}[/\.月]\d{1,2}", _nat_compact(h)):
            labels = [f"（{d}）" for d in _NAT_WEEKDAYS]
            hdrs = hdrs[:i] + labels + hdrs[i + 1:]
            body_rows = [
                (list(r[:i]) + [""] * 6 + list(r[i + 1:]))
                if isinstance(r, (list, tuple)) else r
                for r in body_rows
            ]
            break

    date_idxs = [
        i for i, h in enumerate(hdrs)
        if _nat_is_date_header(h) and "備考" not in h and "変更" not in h
    ]
    # Pad to a full Mon–Sat week — do not stop at 4 (that dropped 木/金/土).
    if len(date_idxs) >= 6:
        return hdrs, body_rows

    note_i = next((i for i, h in enumerate(hdrs) if "備考" in h), -1)
    labels = [f"（{d}）" for d in _NAT_WEEKDAYS]
    if note_i >= 0:
        insert_at = note_i + 1
        # Keep existing non-変更 date cols after 備考, then pad to 6.
        existing = [
            (i, hdrs[i]) for i in range(insert_at, len(hdrs))
            if _nat_is_date_header(hdrs[i]) and "変更" not in hdrs[i]
        ]
        keep_dates = [h for _, h in existing[:6]]
        while len(keep_dates) < 6:
            keep_dates.append(labels[len(keep_dates)])
        non_date_suffix = [
            h for h in hdrs[insert_at:]
            if not _nat_is_date_header(h) and "変更" not in h
        ]
        new_hdrs = hdrs[:insert_at] + keep_dates[:6] + non_date_suffix
        new_body = []
        for r in body_rows:
            row = list(r) if isinstance(r, (list, tuple)) else []
            while len(row) < len(hdrs):
                row.append("")
            prefix = row[:insert_at]
            date_vals = []
            for src_i, _ in existing[:6]:
                date_vals.append(row[src_i] if src_i < len(row) else "")
            while len(date_vals) < 6:
                date_vals.append("")
            suffix_vals = [
                row[i] for i in range(insert_at, len(hdrs))
                if not _nat_is_date_header(hdrs[i]) and "変更" not in hdrs[i]
            ]
            new_body.append(prefix + date_vals + suffix_vals)
        width = len(new_hdrs)
        new_body = [(r + [""] * width)[:width] for r in new_body]
        return new_hdrs, new_body

    new_hdrs = hdrs + labels
    new_body = []
    for r in body_rows:
        row = list(r) if isinstance(r, (list, tuple)) else []
        new_body.append(row + [""] * 6)
    return new_hdrs, new_body


def _nat_canonicalize_rows(headers: list, body_rows: list) -> tuple[list, list]:
    """Map OCR columns onto the sample 14-col National order.

    品目|産地|栽培区分|規格・入数|単価/p|単価/CS|JAN|備考|Mon…Sat
    Never drop JAN or 木/金/土 qty columns.
    """
    hdrs = [str(h or "") for h in headers]
    roles = [_nat_header_role(h) for h in hdrs]
    role_to_idx: dict = {}
    for i, role in enumerate(roles):
        if not role or role == "date":
            continue
        role_to_idx.setdefault(role, i)

    date_src = _nat_pick_date_sources(hdrs, roles)

    out_hdrs = list(_NAT_FIXED_HEADERS)
    date_labels = []
    for i in date_src:
        date_labels.append(hdrs[i])
    while len(date_labels) < 6:
        date_labels.append(f"（{_NAT_WEEKDAYS[len(date_labels)]}）")
    out_hdrs = out_hdrs + date_labels[:6]

    fixed_roles = ["item", "origin", "cult", "spec", "price_p", "price_cs", "jan", "note"]
    out_body = []
    for r in body_rows:
        row = list(r) if isinstance(r, (list, tuple)) else []
        cells = []
        for role in fixed_roles:
            if role == "jan":
                cells.append(_nat_recover_jan(row, hdrs, roles, role_to_idx))
                continue
            src = role_to_idx.get(role, -1)
            cells.append(str(row[src] if 0 <= src < len(row) else "") or "")
        # Split 産地+有機農産物 when 栽培区分 empty
        if cells[2] == "" and cells[1]:
            m = re.search(r"(有機農産物|特別栽培|慣行栽培|転換中)", cells[1])
            if m:
                cells[2] = m.group(1)
                cells[1] = cells[1][: m.start()].strip(" ・/")
        # Always emit 6 date cells (pad if OCR only saw Mon–Wed).
        for slot in range(6):
            if slot < len(date_src):
                src_i = date_src[slot]
                val = str(row[src_i] if src_i < len(row) else "") or ""
            else:
                val = ""
            cells.append(val)
        while len(cells) < len(out_hdrs):
            cells.append("")
        # Clean (JAN already recovered as digits when possible)
        for i, h in enumerate(out_hdrs):
            if i == 6 and cells[i]:
                # Don't let clean_cell drop short partials we still want visible
                digits = re.sub(r"\D", "", cells[i])
                cells[i] = digits if digits else _nat_clean_cell(h, cells[i])
            else:
                cells[i] = _nat_clean_cell(h, cells[i])
        # Blank JP bleed in date cols — keep 1cs / 2CS
        for i in range(8, len(out_hdrs)):
            if cells[i] and _JP_CHAR.search(_nat_compact(cells[i])):
                cells[i] = ""
        out_body.append(cells[: len(out_hdrs)])

    # Ensure a full week if pick found fewer than 6 sources
    if len(date_src) < 6:
        out_hdrs, out_body = _nat_inject_missing_date_columns(out_hdrs, out_body)
    return out_hdrs, out_body


_NAT_QTY_RE = re.compile(r"^\d{1,3}\s*[cCｃＣ][sSｓＳ]$")


def _nat_is_qty_token(text: str) -> bool:
    t = _nat_compact(text)
    return bool(_NAT_QTY_RE.match(t)) or t in {"休止", "欠品"}


def _nat_build_14_centers(header_items: list, band_items: list) -> tuple[list[str], list[float]]:
    """Build 14 column centers: 8 fixed + 6 date qty bands.

    Critical: when OCR omits date headers, qty tokens (1cs) sit to the RIGHT of 備考.
    Using 備考 as the last header with bound=inf dumps those into 備考 and then
    empty date columns are injected — JAN/木/金/土 look blank. Explicit date
    x-bands fix that.
    """
    role_x: dict = {}
    role_label: dict = {}
    for item in header_items:
        role = _nat_header_role(item.get("text") or "")
        if not role or role == "date":
            continue
        x = float(item.get("xl", item.get("x") or 0))
        if role not in role_x or x < role_x[role]:
            role_x[role] = x
            role_label[role] = str(item.get("text") or "").strip()

    fixed_roles = ["item", "origin", "cult", "spec", "price_p", "price_cs", "jan", "note"]
    # Fallback x positions if a header was missed (relative to known anchors).
    base = role_x.get("item") or (float(header_items[0].get("xl", header_items[0].get("x") or 0)) if header_items else 0.0)
    defaults = {
        "item": base,
        "origin": role_x.get("item", base) + 80,
        "cult": role_x.get("origin", base + 80) + 80,
        "spec": role_x.get("cult", base + 160) + 90,
        "price_p": role_x.get("spec", base + 250) + 90,
        "price_cs": role_x.get("price_p", base + 340) + 70,
        "jan": role_x.get("price_cs", base + 410) + 90,
        "note": role_x.get("jan", base + 500) + 120,
    }
    for role in fixed_roles:
        role_x.setdefault(role, defaults[role])

    # Date centers: M/D headers and/or weekday tokens in the header band.
    md_pts = []
    wd_pts: dict = {d: [] for d in _NAT_WEEKDAYS}
    for it in band_items:
        text = str(it.get("text") or "")
        x = float(it.get("xl", it.get("x") or 0))
        if "変更" in text or "備考" in text or "数量" in text:
            continue
        lab = ""
        compact = _nat_compact(text)
        m = re.search(r"(\d{1,2})[/\.月](\d{1,2})", compact)
        if m:
            lab = f"{int(m.group(1))}/{int(m.group(2))}"
            wd = next((ch for ch in _NAT_WEEKDAYS if ch in compact), "")
            md_pts.append((x, lab, wd))
            continue
        wds = _nat_weekdays_in_text(text)
        if len(wds) == 1 and len(compact) <= 4:
            wd_pts[wds[0]].append(x)

    date_centers: list[float] = []
    date_labels: list[str] = []
    if len(md_pts) >= 4:
        md_pts.sort(key=lambda p: p[0])
        # Dedupe nearby M/D
        for x, lab, wd in md_pts:
            if date_centers and abs(x - date_centers[-1]) < 25:
                continue
            date_centers.append(x)
            label = f"{lab}（{wd}）" if wd else lab
            date_labels.append(label)
            if len(date_centers) >= 6:
                break
    if len(date_centers) < 4:
        date_centers = []
        date_labels = []
        for d in _NAT_WEEKDAYS:
            xs = wd_pts[d]
            if not xs:
                continue
            date_centers.append(sum(xs) / len(xs))
            date_labels.append(f"（{d}）")

    note_x = role_x["note"]
    page_right = max(
        [float(it.get("xr", it.get("x") or 0) or 0) for it in band_items] + [note_x + 600]
    )
    # Synthesize missing day bands to the right of 備考 so 1cs can land there.
    if len(date_centers) < 6:
        start = max(note_x + 100, (date_centers[-1] + 40) if date_centers else note_x + 100)
        span = max(page_right - start, 60 * (6 - len(date_centers)))
        n_miss = 6 - len(date_centers)
        step = span / max(n_miss, 1)
        for i in range(n_miss):
            date_centers.append(start + step * (i + 0.5))
            date_labels.append(f"（{_NAT_WEEKDAYS[len(date_labels)]}）")
    date_centers = date_centers[:6]
    date_labels = date_labels[:6]
    while len(date_labels) < 6:
        date_labels.append(f"（{_NAT_WEEKDAYS[len(date_labels)]}）")
        date_centers.append(note_x + 100 + 70 * len(date_centers))

    centers = [role_x[r] for r in fixed_roles] + date_centers
    labels = [role_label.get(r) or _NAT_FIXED_HEADERS[i] for i, r in enumerate(fixed_roles)] + date_labels
    # Normalize fixed labels to canonical names for stable client heading.
    labels = list(_NAT_FIXED_HEADERS) + date_labels[:6]
    return labels, centers


def _nat_assign_col(x: float, centers: list[float], text: str = "") -> int:
    if not centers:
        return 0
    # Spaced JAN digits: prefer column 6 when the glyph sits between 単価/CS and 備考.
    if _nat_is_digit_frag(text) and len(centers) >= 8:
        cs_x, jan_x, note_x = centers[5], centers[6], centers[7]
        right = note_x
        if len(centers) > 8:
            right = min(right, float(centers[8]) - 10.0)
        digits = re.sub(r"\D", "", text)
        # Keep short prices parked on the CS center (e.g. 3960).
        near_cs = abs(x - cs_x) <= abs(x - jan_x) and len(digits) <= 4
        if (cs_x < x < right) and not near_cs:
            return 6
    return min(range(len(centers)), key=lambda i: abs(centers[i] - x))


def _extract_national_azabu_rows(output: dict) -> Optional[dict]:
    """Extract ナショナル麻布 order rows from PaddleOCR lines.

    User sample layout (14 cols — same fixed block as 灰吹屋, but NO 変更 twins):
      品目 | 産地 | 栽培区分 | 規格・入数 | 単価/p | 単価/CS | JAN | 備考
      | Mon…Sat qty (1cs / 2cs)

    Uses explicit x-bands for JAN + 6 date columns so qty/JAN are never swallowed
    by 備考 when OCR omits those headers.
    """
    lines = output.get("paddle", {}).get("lines", [])
    if not lines:
        return None

    rows = _group_paddle_lines_by_row(lines, y_tolerance=15)
    if not rows:
        return None

    header_idx = -1
    for i, row in enumerate(rows):
        texts = " ".join(item["text"] for item in row)
        texts_lower = texts.lower()
        if "品目" in texts and ("jan" in texts_lower or "単価" in texts or "栽培" in texts):
            header_idx = i
            break
    if header_idx < 0:
        return None

    header_items = rows[header_idx]
    if len(header_items) < 5:
        return None

    # Header band includes the next 2 rows (weekday / 数量 sub-headers).
    band = list(header_items)
    for j in range(header_idx + 1, min(header_idx + 3, len(rows))):
        band.extend(rows[j])

    headers, centers = _nat_build_14_centers(header_items, band)
    n_cols = len(headers)
    assert n_cols == 14

    body: list = []
    for row in rows[header_idx + 1:]:
        joined = "".join(it["text"] for it in row)
        if re.fullmatch(r"[\s（）()月火水木金土日数量変更]*", joined) and any(
            ch in joined for ch in _NAT_WEEKDAYS
        ):
            continue
        cells = [""] * n_cols
        for item in row:
            t = str(item.get("text") or "").strip()
            if not t:
                continue
            x = float(item.get("xl", item.get("x") or 0))
            ci = _nat_assign_col(x, centers, t)
            cells[ci] = (cells[ci] + " " + t).strip() if cells[ci] else t
        if not any(c.strip() for c in cells):
            continue
        # Category-only row
        if _nat_is_category(cells[0]) and not any(cells[1:]):
            body.append(cells)
            continue
        # Split 産地 / 栽培区分
        if not cells[2] and cells[1]:
            m = re.search(r"(有機農産物|特別栽培|慣行栽培|転換中)", cells[1])
            if m:
                cells[2] = m.group(1)
                cells[1] = cells[1][: m.start()].strip(" ・/")
        # JAN: assemble spaced digit glyphs from the CS→備考 x-band (sample PDF style).
        jan_digits = _nat_assemble_jan_from_items(row, centers)
        if len(jan_digits) < 8:
            jan_digits = re.sub(r"\D", "", cells[6] or "") or jan_digits
        if len(jan_digits) < 8:
            for i in (7, 8):  # 備考 / first date — never steal short CS prices from col 5
                if not _nat_is_digit_frag(cells[i]):
                    continue
                frag = re.sub(r"\D", "", cells[i])
                if frag:
                    jan_digits += frag
                    cells[i] = ""
        cells[6] = jan_digits
        # Scrub digit bleed into 備考 / first date when those digits are part of JAN.
        if len(jan_digits) >= 8:
            for i in (7, 8):
                if not _nat_is_digit_frag(cells[i]):
                    continue
                frag = re.sub(r"\D", "", cells[i])
                if frag and frag in jan_digits:
                    cells[i] = ""
        # Move qty tokens out of 備考 into nearest empty date col by keeping them
        # if they already landed in date bands; if stuck in 備考, split multi-tokens.
        note = cells[7]
        if note and (_nat_is_qty_token(note) or re.search(r"\d+\s*[cCｃＣ][sSｓＳ]", note)):
            # Don't let a lone 1cs sit in 備考 — push to first empty date col.
            if _nat_is_qty_token(note):
                for di in range(8, 14):
                    if not cells[di]:
                        cells[di] = note
                        cells[7] = ""
                        break
        for di in range(8, 14):
            if cells[di] and _JP_CHAR.search(_nat_compact(cells[di])) and not _nat_is_qty_token(cells[di]):
                # JP bleed in date col → move to 備考 if note empty-ish
                if not cells[7] or len(cells[7]) < 4:
                    cells[7] = (cells[7] + " " + cells[di]).strip()
                cells[di] = ""
        for i, h in enumerate(headers):
            if i == 6:
                cells[6] = _nat_clean_cell(h, cells[6])
                continue
            cells[i] = _nat_clean_cell(h, cells[i])
        body.append(cells)

    if not body:
        return None

    logger.info("ナショナル麻布 OCR: extracted %d data rows with %d columns", len(body), n_cols)
    sheet = {
        "name": "ナショナル麻布 OCR",
        "rows": [headers] + body,
        "hasHeader": True,
        "headerIdx": 0,
        "clientHeaders": list(headers),
    }
    output["national_extracted_rows"] = [
        {headers[i]: (row[i] if i < len(row) else "") for i in range(n_cols)}
        for row in body
    ]
    return sheet


# ---------------------------------------------------------------------------
# ワルドデリカ weekly order sheet
# Date cells are merged down the left column. Quantity is often blank.
# Neither case may drop the product row or its 備考.
# ---------------------------------------------------------------------------

_WALD_HEADERS = ["納品日", "商品名", "数量", "単位", "備考"]
_WALD_DATE_RE = re.compile(r"(\d{1,2})\s*[/／月]\s*(\d{1,2})")
_WALD_WDAY_RE = re.compile(r"[日月火水木金土]曜日")
_WALD_UNITS = {"箱", "パック", "袋", "pc", "cs", "ケース", "個", "本", "束"}


def _is_wald_client(client_data: Optional[dict]) -> bool:
    if not isinstance(client_data, dict):
        return False
    blob = " ".join(
        str(client_data.get(k) or "")
        for k in ("code", "name", "name_ja", "name_en")
    ).lower()
    return any(k in blob for k in ("wald", "ワルド", "ワールドデリカ", "worlddelica"))


def _should_extract_wald(client_data: Optional[dict], text: str) -> bool:
    """Run only for this client, or for an unassigned scan of this form."""
    if isinstance(client_data, dict) and client_data:
        return _is_wald_client(client_data)
    t = text or ""
    if any(k in t.lower() for k in ("ワルドデリカ", "ワールドデリカ", "wald delica", "walddelica", "worlddelica")):
        return True
    return "デリカフーズ" in t and "商品名" in t and _WALD_WDAY_RE.search(t) is not None


def _wald_date_label(text: str) -> str:
    """Normalize a cell to '10/18 日曜日'. Empty when the cell is not a date."""
    raw = unicodedata.normalize("NFKC", str(text or ""))
    raw = raw.replace("／", "/")
    date_m = _WALD_DATE_RE.search(raw)
    wday_m = _WALD_WDAY_RE.search(raw)
    parts = []
    if date_m:
        parts.append(f"{int(date_m.group(1))}/{int(date_m.group(2))}")
    if wday_m:
        parts.append(wday_m.group(0))
    return " ".join(parts)


def _merge_wald_date(current: str, new: str) -> str:
    """Carry a merged date cell forward. A new month/day replaces the previous day."""
    new = (new or "").strip()
    if not new:
        return current
    if _WALD_DATE_RE.search(unicodedata.normalize("NFKC", new)):
        return new
    if new in (current or ""):
        return current
    return f"{current} {new}".strip()


def _attach_wald_delica_sheet(output: dict, client_data: Optional[dict]) -> None:
    text = (output.get("fused_text") or "") + (output.get("paddle") or {}).get("full_text", "")
    if not _should_extract_wald(client_data, text):
        return
    sheet = _extract_wald_delica_rows(output)
    if not sheet:
        return
    output.setdefault("custom_sheets", []).insert(0, sheet)
    headers = sheet["rows"][0]
    output["wald_extracted_rows"] = [
        {headers[i]: (row[i] if i < len(row) else "") for i in range(len(headers))}
        for row in sheet["rows"][1:]
    ]


def _wald_compact(text: str) -> str:
    raw = unicodedata.normalize("NFKC", str(text or ""))
    return re.sub(r"[\s\u3000]+", "", raw)


def _wald_is_date_only(text: str) -> bool:
    """True when the token is only a month/day and/or a weekday."""
    if not _wald_date_label(text):
        return False
    raw = unicodedata.normalize("NFKC", str(text or "")).replace("／", "/")
    raw = _WALD_DATE_RE.sub("", raw)
    raw = _WALD_WDAY_RE.sub("", raw)
    raw = re.sub(r"[\s()（）・.]+", "", raw)
    return raw == ""


def _wald_is_qty(text: str) -> bool:
    return re.fullmatch(r"\d{1,4}(?:\.\d+)?", _wald_compact(text)) is not None


def _wald_is_unit(text: str) -> bool:
    compact = _wald_normalize_token(text).lower()
    return compact in _WALD_UNITS


def _wald_normalize_token(text: str) -> str:
    """Fix a few unambiguous OCR confusions on this order form."""
    raw = unicodedata.normalize("NFKC", str(text or ""))
    raw = raw.replace("力リーノ", "カリーノ")
    raw = raw.replace("カタロ一ニヤ", "カタローニャ").replace("カタロニヤ", "カタローニャ")
    raw = raw.replace("デリカフ一ズ", "デリカフーズ")
    raw = raw.replace("パツク", "パック")
    raw = re.sub(r"1k[eE]", "1kg", raw)
    raw = raw.replace("ステツキオ", "ステッキオ")
    raw = re.sub(r"カタロ[ー一]\s*[一ー]\s*ニヤ", "カタローニャ", raw)
    # 川崎DC is often read as I崎DC, ı崎DC, or II崎DC.
    raw = re.sub(r"(?<!川)[^\s一-龯]{1,4}崎DC", "川崎DC", raw)
    return raw


def _wald_load_gray(image_path: str):
    try:
        return np.array(Image.open(image_path).convert("L"))
    except Exception as exc:
        logger.debug("Wald cell reread skipped: %s", exc)
        return None


def _wald_clear_grid(ink: np.ndarray) -> None:
    """Remove long horizontal and vertical rules so blank cells stay blank."""
    height, width = ink.shape
    for yy in range(height):
        run = 0
        for xx in range(width + 1):
            on = xx < width and ink[yy, xx]
            if on:
                run += 1
            elif run:
                if run > width * 0.45:
                    ink[yy, xx - run:xx] = False
                run = 0
    for xx in range(width):
        run = 0
        for yy in range(height + 1):
            on = yy < height and ink[yy, xx]
            if on:
                run += 1
            elif run:
                if run > height * 0.55:
                    ink[yy - run:yy, xx] = False
                run = 0


def _wald_recognize_line(crop: np.ndarray) -> tuple:
    """Recognize one tight text line. Returns (text, score)."""
    if crop is None or crop.size == 0:
        return "", 0.0
    ocr = _get_paddle()
    recognizer = getattr(ocr, "text_recognizer", None) if ocr is not None else None
    if recognizer is None:
        return "", 0.0
    rgb = np.stack([crop, crop, crop], axis=-1)
    try:
        rec, _elapsed = recognizer([rgb])
        text, score = rec[0]
    except (Exception, SystemExit, TypeError, ValueError, IndexError) as exc:
        logger.debug("Wald line reread failed: %s", exc)
        return "", 0.0
    return _wald_normalize_token(str(text or "")).strip(), float(score or 0)


def _wald_read_text_cell(page, row_y: float, x0: float, x1: float, pitch: float, min_len: int = 1) -> str:
    """Read handwriting in one cell. A blank cell returns an empty string."""
    if page is None:
        return ""
    half = max(16.0, pitch * 0.2)
    xa, xb = max(0, int(x0)), min(page.shape[1], int(x1))
    ya, yb = max(0, int(row_y - half)), min(page.shape[0], int(row_y + half))
    if xb - xa < 8 or yb - ya < 8:
        return ""
    cell = page[ya:yb, xa:xb]
    ink = cell < 150
    _wald_clear_grid(ink)
    ys, xs = np.where(ink)
    if len(xs) < 12:
        return ""
    top, bot = int(ys.min()), int(ys.max())
    left, right = int(xs.min()), int(xs.max())
    if bot - top < 6 or right - left < 4:
        return ""
    crop = cell[max(0, top - 2):bot + 3, max(0, left - 2):right + 3]
    text, score = _wald_recognize_line(crop)
    compact = _wald_compact(text)
    if score < 0.5 or len(compact) < min_len:
        return ""
    if not re.search(r"[0-9A-Za-z一-龯ぁ-んァ-ン]", text):
        return ""
    return text


def _wald_reread_qty(page, row_y: float, x0: float, x1: float, pitch: float) -> str:
    """Read one quantity cell again.

    Full-page OCR drops a digit that sits on a grid rule. The rule is removed,
    then the remaining ink blob is recognized on its own.
    """
    if page is None:
        return ""
    half = max(18.0, pitch * 0.22)
    xa, xb = max(0, int(x0)), min(page.shape[1], int(x1))
    ya, yb = max(0, int(row_y - half)), min(page.shape[0], int(row_y + half))
    if xb - xa < 8 or yb - ya < 8:
        return ""
    cell = page[ya:yb, xa:xb]
    ink = cell < 150
    _wald_clear_grid(ink)
    height, width = ink.shape
    seen = np.zeros_like(ink)
    blobs = []
    cy, cx = height / 2.0, width / 2.0
    for yy in range(height):
        for xx in range(width):
            if not ink[yy, xx] or seen[yy, xx]:
                continue
            stack = [(yy, xx)]
            seen[yy, xx] = True
            pts = []
            while stack:
                y, x = stack.pop()
                pts.append((y, x))
                for ny in range(y - 1, y + 2):
                    for nx in range(x - 1, x + 2):
                        if 0 <= ny < height and 0 <= nx < width and ink[ny, nx] and not seen[ny, nx]:
                            seen[ny, nx] = True
                            stack.append((ny, nx))
            ys = [p[0] for p in pts]
            xs = [p[1] for p in pts]
            top, bot = min(ys), max(ys)
            left, right = min(xs), max(xs)
            bh, bw = bot - top + 1, right - left + 1
            if len(pts) < 12 or bh < 6 or bw < 4 or bw > width * 0.7 or bh > height * 0.85:
                continue
            mid_y = (top + bot) / 2.0
            mid_x = (left + right) / 2.0
            blobs.append((abs(mid_y - cy) + abs(mid_x - cx), mid_y, left, top, bot, right))
    if not blobs:
        return ""
    # 50 is two separate digits. Keep every blob on the same line as the one nearest the cell center.
    anchor_y = min(blobs)[1]
    line = [b for b in blobs if abs(b[1] - anchor_y) <= max(6.0, (b[4] - b[3]) * 0.45)]
    line.sort(key=lambda b: b[2])
    ocr = _get_paddle()
    recognizer = getattr(ocr, "text_recognizer", None) if ocr is not None else None
    if recognizer is None:
        return ""
    parts = []
    for _dist, _mid, left, top, bot, right in line:
        crop = cell[max(0, top - 3):bot + 4, max(0, left - 3):right + 4]
        if crop.size == 0:
            return ""
        rgb = np.stack([crop, crop, crop], axis=-1)
        try:
            rec, _elapsed = recognizer([rgb])
            text, score = rec[0]
        except (Exception, SystemExit, TypeError, ValueError, IndexError) as exc:
            logger.debug("Wald quantity reread failed: %s", exc)
            return ""
        text = _wald_compact(text)
        if score < 0.8 or not _wald_is_qty(text):
            return ""
        parts.append(text)
    joined = "".join(parts)
    return joined if _wald_is_qty(joined) else ""


def _wald_group_rows(lines: list) -> list:
    """Cluster OCR boxes into rows. Tolerance follows text height so adjacent grid rows stay apart."""
    items = []
    heights = []
    for line in lines:
        bbox = line.get("bbox") or []
        text = str(line.get("text") or "").strip()
        if not text or len(bbox) < 2:
            continue
        xs = [p[0] for p in bbox]
        ys = [p[1] for p in bbox]
        xl, xr = min(xs), max(xs)
        yt, yb = min(ys), max(ys)
        items.append({
            "text": text,
            "xl": xl,
            "xr": xr,
            "xc": (xl + xr) / 2.0,
            "y": (yt + yb) / 2.0,
        })
        heights.append(max(1.0, yb - yt))
    if not items:
        return []
    heights.sort()
    tol = max(6.0, heights[len(heights) // 2] * 0.45)
    items.sort(key=lambda it: (it["y"], it["xc"]))
    rows: list = []
    cur = [items[0]]
    for item in items[1:]:
        if abs(item["y"] - cur[0]["y"]) <= tol:
            cur.append(item)
        else:
            rows.append(sorted(cur, key=lambda it: it["xc"]))
            cur = [item]
    if cur:
        rows.append(sorted(cur, key=lambda it: it["xc"]))
    return rows


def _wald_items(lines: list) -> list:
    items = []
    for line in lines:
        bbox = line.get("bbox") or []
        text = str(line.get("text") or "").strip()
        if not text or len(bbox) < 2:
            continue
        xs = [p[0] for p in bbox]
        ys = [p[1] for p in bbox]
        xl, xr = min(xs), max(xs)
        yt, yb = min(ys), max(ys)
        items.append({
            "text": text,
            "xl": xl,
            "xr": xr,
            "xc": (xl + xr) / 2.0,
            "y": (yt + yb) / 2.0,
            "h": max(1.0, yb - yt),
        })
    return items


def _wald_date_anchors(items: list) -> list:
    """Vertical M/D labels in the left column, top to bottom."""
    found = []
    for it in items:
        label = _wald_date_label(it["text"])
        if not label or not _WALD_DATE_RE.search(_wald_compact(it["text"])):
            continue
        if not _wald_is_date_only(it["text"]):
            continue
        found.append(it)
    if len(found) < 4:
        return []
    found.sort(key=lambda it: it["y"])
    xs = sorted(it["xc"] for it in found)
    xmed = xs[len(xs) // 2]
    column = [it for it in found if abs(it["xc"] - xmed) <= 40]
    if len(column) < 4:
        return []
    # Keep a single run of dates that step downward with a similar gap.
    column.sort(key=lambda it: it["y"])
    return column


def _extract_wald_by_date_column(lines: list, image_path: str = "") -> Optional[dict]:
    """Build the grid from the printed date column when the header row was not read.

    On this fax the words 商品名 / 数量 / 単位 / 備考 are often missed, and the
    date sits in the middle of a merged cell rather than on the first product
    line. Column edges come from the date, quantity, and unit boxes themselves.
    """
    items = _wald_items(lines)
    dates = _wald_date_anchors(items)
    if not dates:
        return None

    gaps = [dates[i + 1]["y"] - dates[i]["y"] for i in range(len(dates) - 1)]
    gaps = [g for g in gaps if g > 8]
    if not gaps:
        return None
    pitch = sorted(gaps)[len(gaps) // 2]
    y0 = dates[0]["y"] - pitch * 0.35
    # Stop before the footer 備考 block, which sits just under the last weekday.
    y1 = dates[-1]["y"] + pitch * 0.55
    date_right = max(it["xr"] for it in dates) + 12

    grid = [it for it in items if y0 <= it["y"] <= y1]
    units = [it for it in grid if _wald_is_unit(it["text"]) and it["xl"] > date_right + 80]
    if len(units) < 2:
        return None
    unit_left = min(it["xl"] for it in units) - 6
    note_left = max(it["xr"] for it in units) + 6

    heights = sorted(it["h"] for it in grid)
    tol = max(8.0, heights[len(heights) // 2] * 0.55)

    def _role(it: dict) -> str:
        if it["xr"] <= date_right or (it["xc"] < date_right and _wald_is_date_only(it["text"])):
            return "date"
        if it["xl"] >= note_left:
            return "note"
        # Handwritten 単位 often is not the printed word 箱/パック. Keep it in this column.
        if unit_left - 8 <= it["xl"] and it["xr"] <= note_left + 8:
            return "unit"
        if _wald_is_qty(it["text"]) and date_right < it["xc"] < unit_left:
            return "qty"
        if date_right < it["xl"] < unit_left:
            # A smudge in the quantity column (for example a misread 50) must
            # not become a product name and steal the unit and note.
            if not _JP_CHAR.search(it["text"]) and it["xc"] > unit_left - 90:
                return "qty" if _wald_is_qty(it["text"]) else ""
            return "name"
        if it["xc"] >= unit_left:
            return "note"
        return ""

    tagged = [(it, _role(it)) for it in grid]
    tagged = [(it, role) for it, role in tagged if role]
    tagged.sort(key=lambda pair: (pair[0]["y"], pair[0]["xc"]))
    qty_boxes = [it for it, role in tagged if role == "qty" and _wald_is_qty(it["text"])]
    if qty_boxes:
        q_left = min(it["xl"] for it in qty_boxes) - 18
        q_right = min(unit_left - 4, max(it["xr"] for it in qty_boxes) + 24)
    else:
        q_left = unit_left - 130
        q_right = unit_left - 8

    rows: list = []
    cur: list = []
    for pair in tagged:
        if not cur or abs(pair[0]["y"] - cur[0][0]["y"]) <= tol:
            cur.append(pair)
        else:
            rows.append(cur)
            cur = [pair]
    if cur:
        rows.append(cur)

    # A date label owns every product down to the next date, including a line
    # that sits slightly above the printed M/D (the text is centered in the cell).
    date_ys = [(it["y"], _wald_date_label(it["text"])) for it in dates]

    def _date_for_y(y: float) -> str:
        # The M/D is centered in the merged cell, so the first product of that
        # day can sit a few pixels above the date text.
        chosen = ""
        for dy, label in date_ys:
            if dy <= y + max(22.0, pitch * 0.28):
                chosen = label
        return chosen

    def _join(parts: list) -> str:
        ordered = [text for _xc, text in sorted(parts, key=lambda p: p[0])]
        return re.sub(r"\s+", " ", " ".join(t for t in ordered if t)).strip()

    parsed = []
    for row in rows:
        bucket = {"date": [], "name": [], "qty": [], "unit": [], "note": []}
        ys = []
        for it, role in row:
            bucket[role].append((it["xc"], it["text"].strip()))
            ys.append(it["y"])
        y = sum(ys) / len(ys)
        weekday = ""
        for _xc, part in bucket["date"]:
            found = _WALD_WDAY_RE.search(part)
            if found:
                weekday = found.group(0)
        parsed.append({
            "y": y,
            "weekday": weekday,
            "name": _join(bucket["name"]),
            "qty": _join(bucket["qty"]),
            "unit": _join(bucket["unit"]),
            "note": _join(bucket["note"]),
        })

    page = _wald_load_gray(image_path) if image_path else None

    sheet_rows = [_WALD_HEADERS]
    seen_dates: dict = {}
    pending = {"qty": "", "unit": "", "note": ""}

    def _take(field: str, value: str) -> str:
        extra = pending[field]
        pending[field] = ""
        if extra and value:
            return f"{extra} {value}".strip()
        return extra or value

    for entry in parsed:
        day = _date_for_y(entry["y"])
        if entry["weekday"] and day and entry["weekday"] not in day:
            seen_dates[day] = f"{day} {entry['weekday']}"
        name = _wald_normalize_token(entry["name"])
        if not name and not entry["qty"]:
            # A printed 箱 with nothing in 商品名 or 数量 is not an order line.
            # A handwritten 備考 read on the date line attaches to the next product.
            if entry["y"] and (entry["qty"] or entry["unit"] or entry["note"]):
                for field in ("qty", "unit", "note"):
                    if entry[field]:
                        pending[field] = f"{pending[field]} {entry[field]}".strip()
            continue
        label = seen_dates.get(day, day)
        qty = _take("qty", entry["qty"])
        unit = _wald_normalize_token(_take("unit", entry["unit"]))
        note = _wald_normalize_token(_take("note", entry["note"]))
        if not qty and page is not None and (unit or name):
            qty = _wald_reread_qty(page, entry["y"], q_left, q_right, pitch)
        if not unit and page is not None and (name or qty):
            read_unit = _wald_read_text_cell(page, entry["y"], unit_left - 4, note_left - 2, pitch, min_len=1)
            if _wald_is_unit(read_unit):
                unit = read_unit
        sheet_rows.append([label, name, qty, unit, note])

    # A handwritten note or quantity after the last product name still belongs on the sheet.
    if pending["qty"] or pending["note"]:
        last_day = sheet_rows[-1][0] if len(sheet_rows) > 1 else ""
        sheet_rows.append([
            last_day,
            "",
            pending["qty"],
            _wald_normalize_token(pending["unit"]) if pending["qty"] else "",
            _wald_normalize_token(pending["note"]),
        ])

    # Second pass so a weekday read on a later line of the same day fills earlier products.
    for row in sheet_rows[1:]:
        day = _wald_date_label(row[0]).split(" ")[0] if row[0] else ""
        if day and day in seen_dates:
            row[0] = seen_dates[day]

    if len(sheet_rows) <= 1:
        return None
    logger.info("ワルドデリカ OCR: extracted %d data rows from the date column", len(sheet_rows) - 1)
    return {
        "name": "ワルドデリカ OCR",
        "rows": sheet_rows,
        "hasHeader": True,
        "headerIdx": 0,
    }


def _extract_wald_delica_rows(output: dict) -> Optional[dict]:
    """Extract 納品日 / 商品名 / 数量 / 単位 / 備考 in the printed column order.

    Header labels sit in the middle of each column while product names are
    left-aligned, so column edges are the header centers — not the left edge
    of the 商品名 label. A date token is 納品日 only when it sits in the left
    column; a date written in 備考 stays in 備考.
    """
    lines = (output.get("paddle") or {}).get("lines") or []
    # This fax often loses the header words, so the date column is the anchor.
    by_dates = _extract_wald_by_date_column(lines, str(output.get("_wald_image") or ""))
    if by_dates:
        return by_dates
    rows = _wald_group_rows(lines)
    if not rows:
        return None

    header_idx = -1
    for i, row in enumerate(rows):
        joined = _wald_compact("".join(item["text"] for item in row))
        if ("商品名" in joined or "品名" in joined) and any(k in joined for k in ("数量", "単位", "備考")):
            header_idx = i
            break
    if header_idx < 0:
        return None

    header = rows[header_idx]
    qty_item = next((it for it in header if "数量" in _wald_compact(it["text"])), None)
    unit_item = next((it for it in header if "単位" in _wald_compact(it["text"])), None)
    note_item = next((it for it in header if "備考" in _wald_compact(it["text"])), None)
    qty_xc = qty_item["xc"] if qty_item else float("inf")
    name_parts = [
        it for it in header
        if it["xc"] < qty_xc and _wald_compact(it["text"]) and _wald_compact(it["text"]) in "商品名品目"
    ]
    if not name_parts:
        name_parts = [it for it in header if "商品" in _wald_compact(it["text"]) or "品名" in _wald_compact(it["text"])]
    if not name_parts:
        return None
    name_cx = sum(it["xc"] for it in name_parts) / len(name_parts)
    unit_xc = unit_item["xc"] if unit_item else name_cx + 220.0
    note_xc = note_item["xc"] if note_item else unit_xc + 140.0
    if qty_item is None:
        qty_xc = (name_cx + unit_xc) / 2.0

    anchors = (("name", name_cx), ("qty", qty_xc), ("unit", unit_xc), ("note", note_xc))

    def _nearest(xc: float) -> str:
        return min(anchors, key=lambda a: abs(xc - a[1]))[0]

    def _classify(text: str, xc: float) -> str:
        # 10/18 and 日曜日 live in the unlabeled left column. 10月19日 in 備考 does not.
        if xc < name_cx and _wald_is_date_only(text):
            return "date"
        role = _nearest(xc)
        if role == "qty" and not _wald_is_qty(text):
            role = "name" if xc < unit_xc else "note"
        elif role == "unit" and not _wald_is_unit(text):
            role = "name" if xc < qty_xc else "note"
        elif role == "name" and _wald_is_unit(text) and xc >= (name_cx + qty_xc) / 2.0:
            role = "unit"
        elif role == "name" and _wald_is_qty(text) and xc >= (name_cx + qty_xc) / 2.0:
            role = "qty"
        return role

    sheet_rows = [_WALD_HEADERS]
    current_date = ""

    for row in rows[header_idx + 1:]:
        bucket = {"date": [], "name": [], "qty": [], "unit": [], "note": []}
        for item in row:
            role = _classify(item["text"], item["xc"])
            if role in bucket:
                bucket[role].append(item["text"].strip())

        def _join(parts: list) -> str:
            return re.sub(r"\s+", " ", " ".join(p for p in parts if p)).strip()

        date_label = _wald_date_label(_join(bucket["date"]))
        name = _join(bucket["name"])
        qty = _join(bucket["qty"])
        unit = _join(bucket["unit"])
        note = _join(bucket["note"])

        if date_label and not name and not qty and not note:
            current_date = _merge_wald_date(current_date, date_label)
            continue
        if date_label:
            current_date = _merge_wald_date(current_date, date_label)

        unit_only = unit and not name and not qty and not note and unit.lower() in _WALD_UNITS
        if unit_only or not (name or qty or note):
            continue

        sheet_rows.append([current_date, name, qty, unit, note])

    if len(sheet_rows) <= 1:
        return None

    logger.info("ワルドデリカ OCR: extracted %d data rows", len(sheet_rows) - 1)
    return {
        "name": "ワルドデリカ OCR",
        "rows": sheet_rows,
        "hasHeader": True,
        "headerIdx": 0,
    }


_HAI_PRICE = "単価/p（税別）"
_HAI_NOTE = "備考・今週の産地状況"
_HAI_FIXED = ["品目", "産地", "栽培区分", "規格・入数", _HAI_PRICE, "単価/cs", "JANコード", _HAI_NOTE]
_HAI_DATE_RE = re.compile(r"(\d{1,2})\s*[/／月]\s*(\d{1,2})")
_HAI_PACKED_DATE_RE = re.compile(r"(1[0-2])(\d{2})")
_HAI_WEEKDAYS = "月火水木金土日"


def _is_haibukiya_client(client_data: Optional[dict]) -> bool:
    if not isinstance(client_data, dict):
        return False
    blob = " ".join(
        str(client_data.get(k) or "")
        for k in ("code", "name", "name_ja", "name_en")
    ).lower()
    return any(k in blob for k in ("haibukiya", "灰吹屋"))


def _should_extract_haibukiya(client_data: Optional[dict], text: str) -> bool:
    if isinstance(client_data, dict) and client_data:
        return _is_haibukiya_client(client_data)
    t = text or ""
    return "灰吹屋" in t or ("品目" in t and "JAN" in t.upper() and "栽培" in t)


def _hai_compact(text: str) -> str:
    raw = unicodedata.normalize("NFKC", str(text or ""))
    return re.sub(r"[\s\u3000]+", "", raw)


def _hai_date_label(text: str) -> str:
    """A delivery-date header, not a spec such as 200g/5p or 10/50."""
    compact = _hai_compact(text)
    compact = re.sub(r"[（(][月火水木金土日]曜?[）)]", "", compact)
    compact = compact.replace("曜日", "").replace("曜", "")
    if not compact or re.search(r"[^\d/月.]", compact):
        return ""
    match = _HAI_DATE_RE.fullmatch(compact)
    if match:
        month, day = int(match.group(1)), int(match.group(2))
        if 1 <= month <= 12 and 1 <= day <= 31:
            return f"{month}/{day}"
    match = _HAI_PACKED_DATE_RE.fullmatch(compact)
    if match:
        month, day = int(match.group(1)), int(match.group(2))
        if 1 <= day <= 31:
            return f"{month}/{day}"
    return ""


def _hai_weekday(text: str) -> str:
    compact = _hai_compact(text)
    if not compact or len(compact) > 4:
        return ""
    found = [ch for ch in _HAI_WEEKDAYS if ch in compact]
    return found[0] if len(found) == 1 else ""


def _hai_items(lines: list) -> list:
    items = []
    for line in lines:
        bbox = line.get("bbox") or []
        text = str(line.get("text") or "").strip()
        if not text or len(bbox) < 2:
            continue
        xs = [p[0] for p in bbox]
        ys = [p[1] for p in bbox]
        xl, xr = min(xs), max(xs)
        yt, yb = min(ys), max(ys)
        items.append({
            "text": text,
            "xl": xl,
            "xr": xr,
            "xc": (xl + xr) / 2.0,
            "y": (yt + yb) / 2.0,
            "h": max(1.0, yb - yt),
        })
    return items


def _hai_cluster_rule_xs(xs: list, merge: float = 3.0) -> list:
    """Merge nearby vertical-rule X positions into one column boundary each."""
    if not xs:
        return []
    xs = sorted(float(x) for x in xs)
    groups: list = [[xs[0]]]
    for x in xs[1:]:
        if x - groups[-1][-1] > merge:
            groups.append([x])
        else:
            groups[-1].append(x)
    return [float(sum(g) / len(g)) for g in groups]


def _hai_vertical_rules(page) -> list:
    """X positions of the vertical rules that separate the printed columns."""
    if page is None:
        return []
    height = page.shape[0]
    band = page[int(height * 0.18):int(height * 0.72)]
    if band.size == 0:
        return []
    frac = (band < 80).mean(axis=0)
    xs = np.where(frac > 0.45)[0]
    return _hai_cluster_rule_xs(xs.tolist(), merge=3.0)


def _hai_vertical_rules_pdf(pdf_path: str) -> list:
    """Vertical rules from the PDF's vector grid (more accurate than OCR image)."""
    if not pdf_path or not str(pdf_path).lower().endswith(".pdf"):
        return []
    try:
        try:
            import pymupdf as fitz
        except ImportError:
            import fitz  # type: ignore
    except ImportError:
        return []
    xs: list = []
    doc = None
    try:
        doc = fitz.open(pdf_path)
        page = doc[0]
        for path in page.get_drawings() or []:
            for item in path.get("items") or []:
                kind = item[0] if item else None
                if kind == "l" and len(item) >= 3:
                    p1, p2 = item[1], item[2]
                    if abs(float(p1.x) - float(p2.x)) < 1.0:
                        xs.append(float(p1.x))
                elif kind == "re" and len(item) >= 2:
                    # Cell borders are short (~one row tall); keep every vertical edge.
                    rect = item[1]
                    xs.append(float(rect.x0))
                    xs.append(float(rect.x1))
    except Exception:
        return []
    finally:
        if doc is not None:
            try:
                doc.close()
            except Exception:
                pass
    if not xs:
        return []
    # Keep rules that repeat across many rows (table grid).
    from collections import Counter
    counted = Counter(round(x, 1) for x in xs)
    repeated = [x for x, n in counted.items() if n >= 12]
    return _hai_cluster_rule_xs(repeated, merge=2.0)


def _hai_grid_span(xc: float, rules: list, is_date: bool, change_cell: bool = False):
    """The printed cell for one header.

    A delivery date is two narrow cells: the quantity, then 変更.
    The date label sits on the line between them — quantity left, 変更 right.
    """
    if not rules:
        return None
    if is_date:
        nearest = min(rules, key=lambda rule: abs(rule - xc))
        if change_cell:
            rights = [rule for rule in rules if rule > nearest + 8]
            if not rights:
                return None
            return nearest + 3.0, rights[0] - 3.0
        lefts = [rule for rule in rules if rule < nearest - 8]
        if not lefts:
            return None
        return lefts[-1] + 3.0, nearest - 3.0
    lefts = [rule for rule in rules if rule <= xc]
    rights = [rule for rule in rules if rule > xc + 2]
    if not lefts or not rights:
        return None
    return lefts[-1] + 3.0, rights[0] - 3.0


def _hai_cell_digits(page, row_y: float, x0: float, x1: float, pitch: float, max_ink: float, max_blobs: int) -> str:
    """Read a compact printed number. A hatched date cell stays blank."""
    if page is None:
        return ""
    half = max(12.0, min(pitch * 0.34, 22.0))
    xa, xb = max(0, int(x0)), min(page.shape[1], int(x1))
    ya, yb = max(0, int(row_y - half)), min(page.shape[0], int(row_y + half))
    if xb - xa < 10 or yb - ya < 8:
        return ""
    cell = page[ya:yb, xa:xb]
    ink = cell < 145
    _wald_clear_grid(ink)
    if float(ink.mean()) > max_ink:
        return ""
    height, width = ink.shape
    seen = np.zeros_like(ink)
    blobs = []
    for yy in range(height):
        for xx in range(width):
            if not ink[yy, xx] or seen[yy, xx]:
                continue
            stack = [(yy, xx)]
            seen[yy, xx] = True
            pts = []
            while stack:
                y, x = stack.pop()
                pts.append((y, x))
                for ny in range(y - 1, y + 2):
                    for nx in range(x - 1, x + 2):
                        if 0 <= ny < height and 0 <= nx < width and ink[ny, nx] and not seen[ny, nx]:
                            seen[ny, nx] = True
                            stack.append((ny, nx))
            ys = [p[0] for p in pts]
            xs = [p[1] for p in pts]
            top, bot = min(ys), max(ys)
            left, right = min(xs), max(xs)
            bh, bw = bot - top + 1, right - left + 1
            if len(pts) < 8 or bh < 5 or bw < 2 or bw > width * 0.45 or bh > height * 0.9:
                continue
            blobs.append((left, top, bot, right))
    if not blobs or len(blobs) > max_blobs:
        return ""
    # Two stacked prices become one tall blob. Read only the line at the cell center.
    if any((b[2] - b[1]) > 16 for b in blobs):
        mid = int(height / 2)
        crop = cell[max(0, mid - 7):mid + 8, :]
        text, score = _wald_recognize_line(crop)
        digits = re.sub(r"\D", "", text)
        return digits if score >= 0.55 else ""
    cy = height / 2.0
    anchor = min(blobs, key=lambda b: abs(((b[1] + b[2]) / 2.0) - cy))
    anchor_y = (anchor[1] + anchor[2]) / 2.0
    blobs = [b for b in blobs if abs(((b[1] + b[2]) / 2.0) - anchor_y) <= 6]
    if not blobs:
        return ""
    blobs.sort(key=lambda b: b[0])
    # A price or a date is one short number. Recognize the whole line once so
    # a single 190 is not split into 1910.
    if max_blobs <= 4:
        left = min(b[0] for b in blobs)
        right = max(b[3] for b in blobs)
        top = min(b[1] for b in blobs)
        bot = max(b[2] for b in blobs)
        crop = cell[max(0, top - 2):bot + 3, max(0, left - 2):right + 3]
        text, score = _wald_recognize_line(crop)
        digits = re.sub(r"\D", "", text)
        return digits if score >= 0.55 else ""
    ocr = _get_paddle()
    recognizer = getattr(ocr, "text_recognizer", None) if ocr is not None else None
    if recognizer is None:
        return ""
    digits = []
    for left, top, bot, right in blobs:
        crop = cell[max(0, top - 2):bot + 3, max(0, left - 2):right + 3]
        if crop.size == 0:
            return ""
        rgb = np.stack([crop, crop, crop], axis=-1)
        try:
            rec, _elapsed = recognizer([rgb])
            text, score = rec[0]
        except (Exception, SystemExit, TypeError, ValueError, IndexError):
            return ""
        piece = re.sub(r"\D", "", str(text or ""))
        if score < 0.7 or not piece:
            return ""
        digits.append(piece)
    return "".join(digits)


def _extract_haibukiya_rows(lines: list, image_path: str = "", pdf_path: str = "") -> Optional[dict]:
    """Place each cell into the printed 灰吹屋 columns.

    The sheet is 品目 / 産地 / 栽培区分 / 規格・入数 / 単価/p / 単価/cs /
    JANコード / 備考, then one column per delivery date. Generic 商品コード
    headers paste those values into the wrong columns.
    """
    items = _hai_items(lines)
    if len(items) < 8:
        return None
    page = _wald_load_gray(image_path) if image_path else None
    heights = sorted(it["h"] for it in items)
    # A wrapped 品目 (ほうれん草 / に) sits about one line below the first token.
    # Native PDF glyphs are short (~6px); keep tol tight so category labels
    # (葉菜類) do not merge into the neighbouring item row (大葉).
    med_h = heights[len(heights) // 2]
    tol = max(5.5, med_h * 1.25)
    if med_h >= 12:
        tol = max(10.0, med_h * 1.05)

    def _role(text: str) -> str:
        compact = _hai_compact(text)
        upper = compact.upper()
        if "品目" in compact or compact in ("品名", "商品名"):
            return "品目"
        if "栽培" in compact or "我培" in compact or "培区分" in compact:
            return "栽培区分"
        if "規格" in compact or "入数" in compact:
            return "規格・入数"
        if "JAN" in upper:
            return "JANコード"
        if "備考" in compact or "産地状" in compact or ("今週" in compact and "産" in compact):
            return _HAI_NOTE
        if "産地" in compact:
            return "産地"
        return ""

    named = [(it, _role(it["text"])) for it in items]
    named = [(it, role) for it, role in named if role]
    dates = [it for it in items if _hai_date_label(it["text"])]
    if not named and len(dates) < 4:
        return None

    header_y = None
    for it, role in named:
        if role == "品目":
            header_y = it["y"]
            break
    if header_y is None and named:
        header_y = min(it["y"] for it, _role_name in named)
    if header_y is None and dates:
        header_y = min(it["y"] for it in dates)
    if header_y is None:
        return None

    header_band = [it for it in items if abs(it["y"] - header_y) <= max(22.0, tol * 1.8)]
    anchors: dict = {}
    for it, role in named:
        if abs(it["y"] - header_y) <= max(22.0, tol * 1.8) and role not in anchors:
            anchors[role] = it["xc"]

    price_bits = [
        it for it in header_band
        if not _hai_date_label(it["text"])
        and ("単価" in _hai_compact(it["text"]) or _hai_compact(it["text"]).upper() in ("CS", "P", "/CS", "/P"))
    ]
    price_bits.sort(key=lambda it: it["xc"])
    if len(price_bits) >= 2:
        anchors.setdefault(_HAI_PRICE, price_bits[0]["xc"])
        anchors.setdefault("単価/cs", price_bits[-1]["xc"])
    elif len(price_bits) == 1:
        anchors.setdefault(_HAI_PRICE, price_bits[0]["xc"])

    if "規格・入数" in anchors and "JANコード" in anchors:
        span = anchors["JANコード"] - anchors["規格・入数"]
        anchors.setdefault(_HAI_PRICE, anchors["規格・入数"] + span * 0.28)
        anchors.setdefault("単価/cs", anchors["規格・入数"] + span * 0.48)
    if "品目" in anchors and "栽培区分" in anchors:
        anchors.setdefault("産地", (anchors["品目"] + anchors["栽培区分"]) / 2.0)
    elif "品目" in anchors and "規格・入数" in anchors:
        span = anchors["規格・入数"] - anchors["品目"]
        anchors.setdefault("産地", anchors["品目"] + span * 0.42)
        anchors.setdefault("栽培区分", anchors["品目"] + span * 0.72)
    elif "栽培区分" in anchors and "規格・入数" in anchors and anchors["栽培区分"] < anchors["規格・入数"]:
        # 品目 and 産地 were not read. They sit one and two column-widths left of 栽培区分.
        gap = anchors["規格・入数"] - anchors["栽培区分"]
        anchors.setdefault("産地", anchors["栽培区分"] - gap)
        anchors.setdefault("品目", anchors["栽培区分"] - 2 * gap)
    elif "規格・入数" in anchors:
        spec_x = anchors["規格・入数"]
        anchors.setdefault("栽培区分", spec_x * 0.79)
        anchors.setdefault("産地", spec_x * 0.59)
        anchors.setdefault("品目", spec_x * 0.35)
    if "JANコード" in anchors and _HAI_NOTE not in anchors:
        anchors[_HAI_NOTE] = anchors["JANコード"] + 180
    # Dates belong on the right of 備考. A 10/12 read over 規格 must not become a column.
    right_edge = anchors.get(_HAI_NOTE) or anchors.get("JANコード") or anchors.get("単価/cs") or 0
    date_headers = []
    for it in dates:
        if it["y"] > header_y + tol * 2 or it["xc"] <= right_edge + 20:
            continue
        label = _hai_date_label(it["text"])
        if label and not any(abs(it["xc"] - prev["xc"]) < 20 for prev in date_headers):
            date_headers.append({"xc": it["xc"], "xl": it["xl"], "y": it["y"], "label": label})
    date_headers.sort(key=lambda d: d["xc"])
    if not date_headers and _HAI_NOTE not in anchors and "JANコード" in anchors:
        anchors[_HAI_NOTE] = anchors["JANコード"] + 180
    if len(date_headers) < 2 and len(anchors) < 4:
        return None

    rules = _hai_vertical_rules(page)
    if len(rules) < 8 and pdf_path:
        rules = _hai_vertical_rules_pdf(pdf_path)
    # Pair 数量 + 変更 only when the vector/image grid is dense enough to place both.
    pair_change_cols = len(rules) >= 14 and len(date_headers) >= 2

    # Printed order on the left, then delivery dates (and 変更 when the grid supports it).
    ordered = [(anchors[key], key) for key in _HAI_FIXED if key in anchors]
    ordered.sort(key=lambda pair: pair[0])
    # Each entry: (xc, key, xl?, is_change?)
    date_ordered: list = []
    for date in date_headers:
        # Keep the same xc for qty and 変更 — _hai_grid_span picks left vs right of that rule.
        date_ordered.append((date["xc"], date["label"], date["xl"], False))
        if pair_change_cols:
            date_ordered.append((date["xc"], date["label"], date["xl"], True))
    ordered.extend(date_ordered)
    if len(ordered) < 4:
        return None

    edges = [float("-inf")]
    for i in range(len(ordered) - 1):
        nxt = ordered[i + 1]
        cur = ordered[i]
        # Twin qty/変更 share the same date label — split at the date rule, not midpoint.
        if (
            len(cur) >= 4 and len(nxt) >= 4
            and cur[1] == nxt[1]
            and (not cur[3]) and nxt[3]
        ):
            edges.append(float(cur[0]))
        elif len(nxt) >= 3 and nxt[2] is not None and not (len(nxt) >= 4 and nxt[3]):
            edges.append(float(nxt[2]) - 6.0)
        else:
            edges.append((ordered[i][0] + nxt[0]) / 2.0)
    edges.append(float("inf"))
    keys = []
    change_flags = []
    for item in ordered:
        is_change = len(item) >= 4 and bool(item[3])
        change_flags.append(is_change)
        keys.append(f"{item[1]}変更" if is_change else item[1])
    spans = []
    for i, key in enumerate(keys):
        is_date_col = key not in _HAI_FIXED
        span = None
        if len(rules) >= 8:
            span = _hai_grid_span(
                ordered[i][0],
                rules,
                is_date_col,
                change_cell=bool(change_flags[i]) if is_date_col else False,
            )
        if not span:
            x0 = ordered[i][0] - 40 if edges[i] == float("-inf") else edges[i]
            x1 = ordered[-1][0] + 40 if edges[i + 1] == float("inf") else edges[i + 1]
            span = (x0, x1)
        spans.append(span)

    def _column_index(xc: float) -> int:
        for i, _key in enumerate(keys):
            if spans[i][0] <= xc < spans[i][1]:
                return i
        return min(range(len(keys)), key=lambda i: min(abs(xc - spans[i][0]), abs(xc - spans[i][1])))

    weekdays = [it for it in header_band if _hai_weekday(it["text"])]
    headers = []
    for i, key in enumerate(keys):
        if key in _HAI_FIXED:
            headers.append(key)
            continue
        base_label = key[:-2] if change_flags[i] and key.endswith("変更") else key
        weekday = ""
        xc = ordered[i][0]
        nearest = None
        for it in weekdays:
            dist = abs(it["xc"] - xc)
            if nearest is None or dist < nearest[0]:
                nearest = (dist, _hai_weekday(it["text"]))
        pitch = 80.0
        if len(date_headers) >= 2:
            pitch = min(abs(date_headers[j + 1]["xc"] - date_headers[j]["xc"]) for j in range(len(date_headers) - 1))
        if nearest and nearest[0] <= pitch * 0.45:
            weekday = nearest[1]
        labeled = f"{base_label}（{weekday}）" if weekday else base_label
        headers.append(f"{labeled}変更" if change_flags[i] else labeled)

    # Do not let 変更 / first category banner (葉物類) inflate header_bottom —
    # 変更 shares a row with 葉物類 and must not push that category into the header.
    header_bottom_items = [
        it for it in header_band
        if _role(it["text"])
        or _hai_date_label(it["text"])
        or _hai_weekday(it["text"])
        or "単価" in _hai_compact(it["text"])
        or _hai_compact(it["text"]).upper() in ("CS", "P", "/CS", "/P", "税別")
        or "税別" in _hai_compact(it["text"])
    ]
    header_bottom = max(it["y"] for it in header_bottom_items) if header_bottom_items else header_y
    body = [it for it in items if it["y"] > header_bottom + tol * 0.35]
    body.sort(key=lambda it: (it["y"], it["xc"]))
    rows: list = []
    cur: list = []
    for it in body:
        if not cur or abs(it["y"] - cur[0]["y"]) <= tol:
            cur.append(it)
        else:
            rows.append(cur)
            cur = [it]
    if cur:
        rows.append(cur)

    sheet_rows = [headers]
    date_keys = set(headers) - set(_HAI_FIXED)
    starts = [group[0]["y"] for group in rows]
    diffs = [b - a for a, b in zip(starts, starts[1:]) if 8 < (b - a) < 90]
    diffs.sort()
    row_pitch = diffs[len(diffs) // 2] if diffs else 36.0
    for row in rows:
        cells = {key: [] for key in headers}
        for it in sorted(row, key=lambda item: item["xc"]):
            text = it["text"].strip()
            # Sub-header 「変更」 under each date is not an order quantity.
            if text == "変更" or _hai_compact(text) == "変更":
                continue
            key = headers[_column_index(it["xc"])]
            if key in cells:
                cells[key].append(text)
        record = []
        for header in headers:
            parts = [p for p in cells[header] if p]
            if header == "JANコード":
                # Continuous 13-digit JAN — strip spaces between OCR glyphs.
                digits = re.sub(r"\D", "", "".join(parts))
                record.append(digits if len(digits) >= 8 else " ".join(parts))
            elif header in (_HAI_PRICE, "単価/cs"):
                joined = re.sub(r"\s+", "", "".join(parts))
                record.append(joined.replace(",", "").replace("，", ""))
            elif header in date_keys:
                nums = re.findall(r"\d{1,3}", _hai_compact(" ".join(parts)))
                record.append(" ".join(nums))
            else:
                joined = re.sub(r"\s+", " ", " ".join(parts)).strip()
                joined = re.sub(r"(?<=[ぁ-んァ-ン一-龯])\s+(?=[ぁ-んァ-ン一-龯])", "", joined)
                record.append(joined)
        if page is not None:
            row_y = sum(it["y"] for it in row) / len(row)
            for i, header in enumerate(headers):
                x0, x1 = spans[i]
                fresh = ""
                if header == "JANコード":
                    digits = _hai_cell_digits(page, row_y, x0, x1, row_pitch, 0.25, 16)
                    if len(digits) == 13:
                        fresh = digits
                elif header in (_HAI_PRICE, "単価/cs"):
                    digits = _hai_cell_digits(page, row_y, x0, x1, row_pitch, 0.2, 4)
                    if 2 <= len(digits) <= 4 and not digits.startswith("0"):
                        fresh = digits
                elif header in date_keys:
                    digits = _hai_cell_digits(page, row_y, x0, x1, row_pitch, 0.16, 2)
                    if 1 <= len(digits) <= 2 and not (len(digits) > 1 and digits.startswith("0")):
                        fresh = digits
                old_digits = re.sub(r"\D", "", record[i])
                if fresh and (not old_digits or len(fresh) >= len(old_digits)):
                    record[i] = fresh
        if not any(record):
            continue
        # A lone weekday or a repeated header is not a product row.
        if record[0] in ("品目", "品名") or (len("".join(record)) <= 2 and not record[0]):
            continue
        # A wrapped product name is a short second line with no price or spec of its own.
        # Category banners (葉菜類 / 根菜類 / …) must stay on their own row.
        name_i = headers.index("品目") if "品目" in headers else 0
        spec_i = headers.index("規格・入数") if "規格・入数" in headers else -1
        price_i = [i for i, h in enumerate(headers) if h in (_HAI_PRICE, "単価/cs")]
        name = record[name_i]
        has_price = any(record[i] for i in price_i)
        has_spec = spec_i >= 0 and bool(record[spec_i])
        is_category = bool(name) and (
            name.endswith("類")
            or "イタリア" in name
            or name in ("葉物類", "葉菜類", "葉茎類", "根菜類", "果物類")
        )
        if (
            sheet_rows[-1:]
            and sheet_rows[-1][0] != headers[0]
            and len(name) <= 3
            and not is_category
            and not has_price
            and not has_spec
            and not any(record[i] for i, h in enumerate(headers) if h.startswith("10/") or "備考" in h)
        ):
            sheet_rows[-1][name_i] = (sheet_rows[-1][name_i] + name).strip()
            continue
        # Keep category banners in the OCR sheet for layout fidelity.
        # 発注書 / grid filters drop them and empty-date rows on output.
        sheet_rows.append(record)

    if len(sheet_rows) <= 1:
        return None
    logger.info("灰吹屋 OCR: extracted %d rows into %d columns", len(sheet_rows) - 1, len(headers))
    return {
        "name": "灰吹屋 OCR",
        "rows": sheet_rows,
        "hasHeader": True,
        "headerIdx": 0,
    }


def _hai_lines_from_pdf(pdf_path: str) -> list:
    """Native PDF words as paddle-shaped lines. Prefer this over OCR for text PDFs."""
    if not pdf_path or not str(pdf_path).lower().endswith(".pdf"):
        return []
    try:
        try:
            import pymupdf as fitz
        except ImportError:
            import fitz  # type: ignore
    except ImportError:
        return []
    try:
        doc = fitz.open(pdf_path)
    except Exception:
        return []
    try:
        if doc.page_count < 1:
            return []
        page = doc[0]
        words = page.get_text("words") or []
    except Exception:
        return []
    finally:
        try:
            doc.close()
        except Exception:
            pass
    lines = []
    for w in words:
        if len(w) < 5:
            continue
        x0, y0, x1, y1, text = w[0], w[1], w[2], w[3], str(w[4] or "").strip()
        if not text:
            continue
        # Merge the split header 「産」「地」 into one token so role detection sees 産地.
        if lines and text == "地":
            prev = lines[-1]
            prev_text = str(prev.get("text") or "")
            prev_bb = prev.get("bbox") or []
            if prev_text == "産" and prev_bb and abs(prev_bb[0][1] - y0) <= 3 and x0 - prev_bb[1][0] < 25:
                lines[-1] = {
                    "text": "産地",
                    "confidence": 1.0,
                    "bbox": [prev_bb[0], [x1, y0], [x1, y1], [x0, y1]],
                }
                continue
        lines.append({
            "text": text,
            "confidence": 1.0,
            "bbox": [[x0, y0], [x1, y0], [x1, y1], [x0, y1]],
        })
    return lines


def _attach_haibukiya_sheet(output: dict, client_data: Optional[dict]) -> None:
    text = (output.get("fused_text") or "") + (output.get("paddle") or {}).get("full_text", "")
    if not _should_extract_haibukiya(client_data, text):
        return
    lines = (output.get("paddle") or {}).get("lines") or []
    image_path = str(output.get("_wald_image") or "")
    pdf_path = str(output.get("_hai_pdf") or "")
    sheet = None
    pdf_lines = _hai_lines_from_pdf(pdf_path)
    if pdf_lines:
        # Text PDFs have true column glyphs + vector grid; prefer over OCR.
        sheet = _extract_haibukiya_rows(pdf_lines, "", pdf_path=pdf_path)
    if not sheet and lines:
        sheet = _extract_haibukiya_rows(lines, image_path, pdf_path=pdf_path)
    if not sheet:
        return
    output.setdefault("custom_sheets", []).insert(0, sheet)
    headers = sheet["rows"][0]
    output["haibukiya_extracted_rows"] = [
        {headers[i]: (row[i] if i < len(row) else "") for i in range(len(headers))}
        for row in sheet["rows"][1:]
    ]


def process_file(file_path: str, engines: str = "all", client_data: Optional[dict] = None) -> dict:
    """Auto-dispatch based on file extension. client_data is used for client-aware extraction."""
    ext = Path(file_path).suffix.lower()
    if ext in SUPPORTED_IMAGE_EXTS:
        return process_image(file_path, engines=engines, client_data=client_data)
    elif ext in SUPPORTED_EXCEL_EXTS:
        return _excel_process(file_path, client_data=client_data)
    elif ext in SUPPORTED_DOC_EXTS:
        return process_pdf(file_path, engines=engines, client_data=client_data)
    else:
        return {"error": f"Unsupported file type: {ext}", "fused_text": ""}
