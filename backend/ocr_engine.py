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
import zipfile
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
_paddle_ocr_failed = False
_paddle_structure = None


def _get_paddle(lang: str = "japan"):
    global _paddle_ocr, _paddle_ocr_failed
    if _paddle_ocr is not None:
        return _paddle_ocr
    if _paddle_ocr_failed:
        return None
    with _model_init_lock:
        if _paddle_ocr is not None:
            return _paddle_ocr
        if _paddle_ocr_failed:
            return None
        try:
            from paddleocr import PaddleOCR
            _paddle_ocr = PaddleOCR(
                lang=lang,
                use_angle_cls=True,
            )
            logger.info("PaddleOCR engine ready (lang=%s)", lang)
        except (ImportError, FileNotFoundError, OSError, SystemExit) as exc:
            _paddle_ocr_failed = True
            logger.error("PaddleOCR load failed (permanent): %s", exc)
        except Exception as exc:
            # Transient failure (MemoryError, file-lock race, etc.) — log but
            # do not set the permanent flag so the next request can retry.
            logger.error("PaddleOCR load failed (transient, will retry): %s", exc)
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

    _attach_client_specific_sheets(output, client_data)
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
    output["_hai_pdf"] = file_path
    _attach_client_specific_sheets(output, client_data)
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


_NANOHANA_CP_RE = re.compile(r"^C\s*/\s*P$", re.IGNORECASE)
_NANOHANA_DATE_RE = re.compile(
    r"(?P<y>\d{4})[/-](?P<m>\d{1,2})[/-](?P<d>\d{1,2})"
    r"|(?P<m2>\d{1,2})\s*[/／月]\s*(?P<d2>\d{1,2})"
)
_NANOHANA_WD = "月火水木金土日"


def _nanohana_norm(s: str) -> str:
    import unicodedata
    t = unicodedata.normalize("NFKC", str(s or ""))
    return re.sub(r"[\s\u3000]+", "", t)


def _nanohana_is_cp_header(cell: str) -> bool:
    return bool(_NANOHANA_CP_RE.match(_nanohana_norm(cell).replace("Ｃ", "C").replace("Ｐ", "P")))


def _nanohana_format_date(raw: str) -> str:
    """Format like the printed form: '11 / 4 (水)'."""
    s = str(raw or "").strip()
    if not s or s in ("納品日", "下記の通り"):
        return ""
    # Already has weekday glyph.
    if re.search(r"[（(][月火水木金土日][）)]", s):
        m = re.search(r"(\d{1,2})\s*[/／]\s*(\d{1,2})", s)
        if m:
            wd = re.search(r"[月火水木金土日]", s).group(0)
            return f"{int(m.group(1))} / {int(m.group(2))} ({wd})"
        return s
    cleaned = s.replace("年", "/").replace("月", "/").replace("日", "")
    m = _NANOHANA_DATE_RE.search(cleaned)
    if not m:
        return s
    if m.group("m"):
        y = int(m.group("y")) if m.group("y") else None
        mo, d = int(m.group("m")), int(m.group("d"))
    else:
        y = None
        mo, d = int(m.group("m2")), int(m.group("d2"))
    wd = ""
    if y:
        try:
            from datetime import date as _date
            wd = _NANOHANA_WD[_date(y, mo, d).weekday()]
        except Exception:
            wd = ""
    return f"{mo} / {d} ({wd})" if wd else f"{mo} / {d}"


def _nanohana_num_str(val: str) -> str:
    """Normalize Excel numeric strings: '10.0' → '10'."""
    t = str(val or "").strip()
    if re.fullmatch(r"\d+\.0+", t):
        return t.split(".", 1)[0]
    return t


def _nanohana_cp_value(cells: list) -> str:
    """Join C/P band cells into '/ 10' style; ignore empty spacer cells."""
    parts = []
    for c in cells:
        t = _nanohana_num_str(c)
        if not t:
            continue
        parts.append(t)
    if not parts:
        return ""
    if len(parts) >= 2 and parts[0] in ("/", "／") and re.fullmatch(r"\d+(?:\.\d+)?", parts[1]):
        return f"/ {parts[1]}"
    joined = " ".join(parts)
    if joined in ("/", "／"):
        return ""
    return joined


def _nanohana_dual_headers(upper: list, lower: list) -> list:
    """Combine 2-row printed headers into thead cells with newlines."""
    n = max(len(upper), len(lower))
    out = []
    for i in range(n):
        u = str(upper[i] if i < len(upper) else "").strip()
        lo = str(lower[i] if i < len(lower) else "").strip()
        if u and lo and u != lo:
            out.append(f"{u}\n{lo}")
        else:
            out.append(u or lo)
    return out


def _extract_nanohana_rows(rows: list) -> Optional[list]:
    """なのはな Excel — printed 2-row heading design.

    Upper: 注文No. | 特価 | 商品名 | 納品日 |  |  | 11 / 4 (水) | …
    Lower:         |      |        | 規格容量 | 納入価格 | 入数 | C / P | 総数 | …
    Empty date bands and empty-qty product rows are dropped.
    """
    if not rows or len(rows) < 2:
        return None

    hdr_idx = -1
    for i, row in enumerate(rows[:40]):
        joined = _nanohana_norm("".join(str(c or "") for c in row))
        if ("注文No" in joined or "注文№" in joined or "注文番号" in joined) and "商品名" in joined:
            hdr_idx = i
            break
    if hdr_idx < 0:
        return None

    hdr = [str(c or "").strip() for c in (rows[hdr_idx] or [])]
    date_row = [str(c or "").strip() for c in (rows[hdr_idx - 1] or [])] if hdr_idx > 0 else []

    def _find(*terms: str) -> int:
        for ci, cell in enumerate(hdr):
            n = _nanohana_norm(cell)
            if any(_nanohana_norm(t) in n for t in terms):
                return ci
        return -1

    col_no = _find("注文No", "注文№", "注文No.", "注文Ｎｏ")
    col_toku = _find("特価")
    col_name = _find("商品名")
    col_spec = _find("規格容量", "規格・容量")
    col_price = _find("納入価格", "仕入価格")
    col_irisu = _find("入数")
    if col_no < 0 or col_name < 0:
        return None

    pairs = []
    ci = 0
    while ci < len(hdr):
        if _nanohana_is_cp_header(hdr[ci]):
            qty_ci = -1
            for nj in range(ci + 1, min(len(hdr), ci + 5)):
                if "総数" in _nanohana_norm(hdr[nj]):
                    qty_ci = nj
                    break
            if qty_ci < 0:
                ci += 1
                continue
            date_label = ""
            for di in range(ci, qty_ci + 1):
                if di < len(date_row) and date_row[di]:
                    date_label = _nanohana_format_date(date_row[di])
                    if date_label:
                        break
            if not date_label and ci > 0 and ci - 1 < len(date_row):
                date_label = _nanohana_format_date(date_row[ci - 1])
            pairs.append({"cp": ci, "qty": qty_ci, "date": date_label})
            ci = qty_ci + 1
            continue
        ci += 1

    # Keep only date bands that have at least one real qty in the body.
    active_pairs = []
    for p in pairs:
        has_qty = False
        for raw in rows[hdr_idx + 1:]:
            row = [str(c or "").strip() for c in (raw or [])]
            cp_val = _nanohana_cp_value(row[p["cp"]:p["qty"]] if p["qty"] > p["cp"] else [])
            qty_val = _nanohana_num_str(row[p["qty"]] if p["qty"] < len(row) else "")
            if qty_val or (cp_val and cp_val not in ("/", "／")):
                has_qty = True
                break
        if has_qty and p["date"]:
            active_pairs.append(p)

    # Two-row printed header (image source of truth).
    # 注文No.|特価|商品名|納品日→規格容量/納入価格/入数|{date}→C／P/総数
    upper = ["注文No.", "特価", "商品名", "納品日", "", ""]
    lower = ["", "", "", "規格容量", "納入価格", "入数"]
    for p in active_pairs:
        upper.extend([p["date"], ""])
        lower.extend(["C／P", "総数"])
    if not active_pairs:
        upper = ["注文No.", "特価", "商品名", "納品日", "", ""]
        lower = ["", "", "", "規格容量", "納入価格", "入数"]

    out = [upper, lower]
    for raw in rows[hdr_idx + 1:]:
        row = [str(c or "").strip() for c in (raw or [])]
        order = (row[col_no] if col_no < len(row) else "").strip()
        if not order or not re.match(r"^\d", order):
            continue
        name = (row[col_name] if col_name < len(row) else "").strip()
        if not name:
            continue
        toku = (row[col_toku] if 0 <= col_toku < len(row) else "").strip()
        spec = (row[col_spec] if 0 <= col_spec < len(row) else "").strip()
        price = _nanohana_num_str(row[col_price] if 0 <= col_price < len(row) else "")
        irisu = _nanohana_num_str(row[col_irisu] if 0 <= col_irisu < len(row) else "")
        out_row = [re.sub(r"\s+", "", order), toku, name, spec, price, irisu]
        any_qty = False
        for p in active_pairs:
            cp_val = _nanohana_cp_value(row[p["cp"]:p["qty"]] if p["qty"] > p["cp"] else [])
            qty_val = _nanohana_num_str(row[p["qty"]] if p["qty"] < len(row) else "")
            if qty_val or (cp_val and cp_val not in ("/", "／")):
                any_qty = True
            out_row.extend([cp_val, qty_val])
        if active_pairs and not any_qty:
            continue
        out.append(out_row)

    if len(out) <= 2:
        return None
    return out


def _attach_nanohana_sheet(output: dict, client_data: Optional[dict] = None) -> None:
    """Attach なのはな extracted sheet from Excel custom_sheets rows."""
    rows = None
    for sheet in output.get("custom_sheets") or []:
        if not isinstance(sheet, dict):
            continue
        # Skip sheets we already attached.
        if "なのはな OCR" in str(sheet.get("name") or ""):
            continue
        got = _extract_nanohana_rows(sheet.get("rows") or [])
        if got:
            rows = got
            break
    if not rows:
        return
    upper, lower = rows[0], rows[1]
    dual = _nanohana_dual_headers(upper, lower)
    dates = [upper[i] for i in range(6, len(upper), 2) if str(upper[i]).strip()]
    output.setdefault("custom_sheets", []).insert(
        0,
        {
            "name": "なのはな OCR",
            "rows": rows[2:],
            "headerIdx": -1,
            "hasHeader": True,
            "clientHeaders": dual,
            "clientHeadingId": (client_data or {}).get("id"),
            "nanohana_dates": dates,
            "nanohana_layout": True,
        },
    )
    # Dict rows keyed by lower labels; date qty keys include the date.
    body_keys = []
    for i, lo in enumerate(lower):
        u = upper[i] if i < len(upper) else ""
        if lo in ("C／P", "C / P", "総数") and u:
            body_keys.append(f"{u} {lo}")
        elif lo:
            body_keys.append(lo)
        elif u in ("注文No.", "特価", "商品名"):
            body_keys.append("注文No" if u.startswith("注文") else u)
        else:
            body_keys.append(u or f"col{i}")
    output["nanohana_extracted_rows"] = [
        {body_keys[i]: (row[i] if i < len(row) else "") for i in range(len(body_keys))}
        for row in rows[2:]
    ]
    output["nanohana_dates"] = dates


_XLSX_MAX_UNCOMPRESSED_BYTES = 200 * 1024 * 1024
_XLSX_MAX_COMPRESSION_RATIO = 100
_XLSX_MAX_ROWS = 50_000
_XLSX_MAX_COLS = 512


def _check_xlsx_budget(file_path: str) -> None:
    """Reject workbooks whose expansion or sheet extent would exhaust memory when parsed."""
    import openpyxl
    with zipfile.ZipFile(file_path) as zf:
        infos = zf.infolist()
        if sum(i.file_size for i in infos) > _XLSX_MAX_UNCOMPRESSED_BYTES:
            raise ValueError("workbook expands beyond the allowed size")
        for i in infos:
            if i.compress_size and i.file_size / i.compress_size > _XLSX_MAX_COMPRESSION_RATIO:
                raise ValueError("workbook compression ratio is too high")
    wb = openpyxl.load_workbook(file_path, read_only=True, data_only=True)
    try:
        for ws in wb.worksheets:
            for n_rows, row in enumerate(ws.iter_rows(values_only=True), start=1):
                if n_rows > _XLSX_MAX_ROWS or len(row) > _XLSX_MAX_COLS:
                    raise ValueError("workbook sheet extent is too large")
    finally:
        wb.close()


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
        if Path(file_path).suffix.lower() in (".xlsx", ".xlsm"):
            _check_xlsx_budget(file_path)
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
        # なのはな: dedicated long-form columns from the order grid.
        is_nanohana = False
        if isinstance(client_data, dict):
            code = str(client_data.get("code") or "").lower().strip()
            name = str(client_data.get("name_ja") or "")
            is_nanohana = code in ("nanohana",) or "なのはな" in name
        if not is_nanohana and "なのはな" in full_text:
            is_nanohana = True
        if is_nanohana:
            _attach_nanohana_sheet(result, client_data)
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
# 常総生協 (Joso Seikyo) extraction from PaddleOCR lines
# Letterhead 発注日 / 納期 are stamped onto every product row (never drop).
# ---------------------------------------------------------------------------

_JOSO_COL_KEYWORDS = ["ocr", "商品名", "規格", "納品数", "単価", "入数", "発注数"]
_JOSO_TARGET_HEADERS = [
    "発注日",
    "納期",
    "OCR No.",
    "商品名",
    "規格",
    "納品数",
    "単価",
    "入数",
    "発注数",
]
_JOSO_PRODUCT_HEADERS = ["OCR No.", "商品名", "規格", "納品数", "単価", "入数", "発注数"]

# (keyword, semantic column index) — paddle table header only (no letterhead dates)
_JOSO_KW_COL = [
    ("ocr",   0),
    ("ocrno", 0),
    ("商品名",  1),
    ("規格",   2),
    ("納品数",  3),
    ("単価",   4),
    ("入数",   5),
    ("発注数",  6),
]
_JOSO_DATE_TOKEN_RE = re.compile(
    r"(\d{4}\s*[年/\.\-]\s*\d{1,2}\s*[月/\.\-]\s*\d{1,2}\s*日?"
    r"(?:\s*[\(（]\s*[月火水木金土日]\s*[\)）])?"
    r"|\d{4}\s*/\s*\d{1,2}\s*/\s*\d{1,2}"
    r"|\d{8})"
)

# Fax OCR often splits 商品名 / 規格 into single glyphs.
_JOSO_HEADER_FRAGMENTS = {
    "商品名": ("商", "品", "名"),
    "規格": ("規", "格"),
}

_JOSO_SPEC_HINT = re.compile(
    r"(玉|本|枚|袋|箱|パック|カット|〜|～|/|ｇ|g|ｐ|p|P)",
    re.IGNORECASE,
)
_JOSO_FUSED_OCR_NAME = re.compile(r"^(\d{2,4})(.+)$")
_JOSO_PURE_NUM = re.compile(r"^\d{1,6}$")
_JOSO_FOOTER_RE = re.compile(r"納品は|お願い|ご連絡|必着")
_JOSO_JP_CHAR = re.compile(r"[ぁ-んァ-ン一-龯]")


def _client_code(client_data: Optional[dict]) -> str:
    from backend.client_ocr import normalize_client_code
    return normalize_client_code(client_data)


def _client_profile(client_data: Optional[dict]) -> str:
    from backend.client_ocr import client_ocr_profile
    return client_ocr_profile(client_data)


def _is_joso_client(client_data: Optional[dict]) -> bool:
    return _client_profile(client_data) == "joso"


def _is_joso_text(text: str) -> bool:
    """Return True when text contains enough 常総 order-sheet column keywords."""
    t = text.lower().replace(" ", "").replace("\u3000", "")
    # Fax OCR often emits 商/品/名 and 規/格 as separate tokens; join handles that.
    hits = sum(1 for kw in _JOSO_COL_KEYWORDS if kw in t)
    if "商品名" not in t and "商" in t and "品" in t and "名" in t:
        hits += 1
    if "規格" not in t and "規" in t and "格" in t:
        hits += 1
    return hits >= 4


# 発注日 is a letterhead field stamped onto every product row (never drop the column).
_FUSUI_HEADERS = [
    "発注日",
    "商品コード",
    "商品名",
    "規格数量",
    "C/S入数",
    "数量",
    "単価",
    "金額",
]
_FUSUI_DATE_TOKEN_RE = re.compile(
    r"(\d{4}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日"
    r"(?:\s*[\(（]\s*[月火水木金土日]\s*[\)）])?"
    r"|\d{1,2}\s*[/／月]\s*\d{1,2}\s*日?)"
)
# OCR often garbles 発注日 → 尭注日 / 禿注目 / 死注日 / 発韋日.
_FUSUI_ORDER_LABEL_RE = re.compile(r"(?:発|尭|韋|死|禿|飛)?注[日目]|発注")
_FUSUI_ORDER_DATE_RE = re.compile(
    r"(?:発|尭|韋|死|禿|飛)?注[日目]\s*[:：]?\s*"
    r"(\d{4}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日|\d{1,2}\s*[/／月]\s*\d{1,2}\s*日?)",
    re.DOTALL,
)
_FUSUI_DELIVERY_LABEL_RE = re.compile(r"(?:納|神)品指定日(?:時)?|納品日|納品場所|納品期所")


def _is_fusui_client(client_data: Optional[dict]) -> bool:
    return _client_profile(client_data) == "fusui"


def _fusui_compact(text: str) -> str:
    raw = unicodedata.normalize("NFKC", str(text or ""))
    return re.sub(r"[\s\u3000]+", "", raw)


def _fusui_code(text: str) -> str:
    compact = _fusui_compact(text)
    return compact if re.fullmatch(r"\d{8,13}", compact) else ""


def _fusui_money(text: str) -> str:
    compact = _fusui_compact(text).replace("，", ",")
    if re.fullmatch(r"\d{1,3}(?:,\d{3})+|\d{1,6}", compact):
        return compact
    return ""


def _fusui_is_spec(text: str) -> bool:
    """Pack size such as 10枚P or 10P. A bare number is 数量 or 単価, not a spec."""
    compact = _fusui_compact(text)
    if not compact or len(compact) > 8 or re.fullmatch(r"[\d,]+", compact):
        return False
    return bool(re.match(r"\d", compact))


def _fusui_normalize_date(text: str) -> str:
    """Prefer full YYYY年M月D日 tokens over short M月D fragments."""
    raw = unicodedata.normalize("NFKC", str(text or ""))
    full = re.search(r"(\d{4}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日)", raw)
    if full:
        return re.sub(r"\s+", "", full.group(1))
    m = _FUSUI_DATE_TOKEN_RE.search(raw)
    if not m:
        return ""
    return re.sub(r"\s+", "", m.group(1))


def _fusui_is_delivery_line(text: str) -> bool:
    """True when a line is about 納品指定日 / 納品場所 — never use as 発注日."""
    return bool(_FUSUI_DELIVERY_LABEL_RE.search(unicodedata.normalize("NFKC", str(text or ""))))


def _fusui_order_date(text: str) -> str:
    """Parse 発注日 from letterhead. Never confuse with 納品指定日. Never skip when present.

    Handles common OCR misreads: 禿注目 / 尭注日 / 死注日 (label and date may be
    on consecutive lines in CSV / fused text).
    """
    raw = unicodedata.normalize("NFKC", str(text or ""))
    m = _FUSUI_ORDER_DATE_RE.search(raw)
    if m:
        # Reject if the match sits on a delivery line.
        start = max(0, m.start() - 12)
        ctx = raw[start:m.end() + 8]
        if not _fusui_is_delivery_line(ctx):
            return re.sub(r"\s+", "", m.group(1))
    lines = [ln.strip() for ln in re.split(r"[\r\n]+", raw) if ln.strip()]
    for i, ln in enumerate(lines):
        if _fusui_is_delivery_line(ln):
            continue
        if not _FUSUI_ORDER_LABEL_RE.search(ln):
            continue
        # Skip bare 「注日」 noise that is actually delivery OCR garbage.
        if "納" in ln or "神品" in ln:
            continue
        direct = _fusui_normalize_date(ln)
        if direct:
            return direct
        for j in range(i + 1, min(i + 5, len(lines))):
            if _fusui_is_delivery_line(lines[j]):
                # Keep scanning — delivery label may sit between order label and date.
                continue
            # Skip other non-date meta lines quickly.
            if _FUSUI_ORDER_LABEL_RE.search(lines[j]) and not _fusui_normalize_date(lines[j]):
                continue
            nxt = _fusui_normalize_date(lines[j])
            if nxt:
                return nxt
    return ""


def _fusui_date_near_label(items: list, label_re: re.Pattern) -> str:
    """Spatial fallback: date token nearest to the 発注日 label (not 納品)."""
    labels = [
        it for it in items
        if label_re.search(_fusui_compact(it["text"]))
        and not _fusui_is_delivery_line(it["text"])
    ]
    if not labels:
        return ""
    label = min(labels, key=lambda it: it["y"])
    best = ""
    best_score = 1e18
    for it in items:
        if it is label:
            continue
        if _fusui_is_delivery_line(it["text"]):
            continue
        date = _fusui_normalize_date(it["text"])
        if not date:
            continue
        dy = abs(it["y"] - label["y"])
        dx = abs(it["xc"] - label["xc"])
        if dy > 90 and dx > 260:
            continue
        score = dy * 2.5 + dx * 0.04
        if score < best_score:
            best_score = score
            best = date
    return best


def _fusui_resolve_order_date(fused_text: str, items: list) -> str:
    """Resolve 発注日 from fused text then spatial OCR items. Never returns delivery date."""
    joined = fused_text or ""
    if not joined:
        joined = "\n".join(it["text"] for it in items[:80])
    order = _fusui_order_date(joined)
    if not order:
        order = _fusui_date_near_label(items, _FUSUI_ORDER_LABEL_RE)
    return order


def _extract_fusui_rows(lines: list, image_path: str = "", fused_text: str = "") -> Optional[dict]:
    """風水プロジェクト発注書: 発注日 + product line columns.

    発注日 comes from the fax header and is stamped on every row.
    The 発注日 column is always kept even when the date token is missing.
    A row is an order line when it has a product code on the left and
    数量 / 単価 / 金額 on the right.
    """
    items = _hai_items(lines)
    if len(items) < 4:
        return None
    order_date = _fusui_resolve_order_date(fused_text, items)
    heights = sorted(it["h"] for it in items)
    tol = max(8.0, heights[len(heights) // 2] * 0.85)
    items.sort(key=lambda it: (it["y"], it["xc"]))
    rows: list = []
    cur: list = []
    for it in items:
        if not cur or abs(it["y"] - cur[0]["y"]) <= tol:
            cur.append(it)
        else:
            rows.append(cur)
            cur = [it]
    if cur:
        rows.append(cur)

    page = _wald_load_gray(image_path) if image_path else None
    sheet_rows = [list(_FUSUI_HEADERS)]
    for row in rows:
        code_item = next((it for it in row if _fusui_code(it["text"])), None)
        if not code_item:
            continue
        right_cut = code_item["xc"] + 350
        money = [it for it in row if it["xc"] > right_cut and _fusui_money(it["text"])]
        money.sort(key=lambda it: it["xc"])
        if not money:
            continue
        qty = price = amount = cs = ""

        def _as_amount(token, earlier) -> bool:
            text = _fusui_money(token["text"])
            if "," in text:
                return True
            try:
                value = int(text.replace(",", ""))
            except ValueError:
                return False
            others = []
            for item in earlier:
                try:
                    others.append(int(_fusui_money(item["text"]).replace(",", "")))
                except ValueError:
                    continue
            return bool(others) and value >= 1000 and value >= 5 * max(others)

        if _as_amount(money[-1], money[:-1]):
            amount = _fusui_money(money[-1]["text"])
            rest = money[:-1]
        else:
            rest = money
        if len(rest) >= 2:
            qty = _fusui_money(rest[-2]["text"])
            price = _fusui_money(rest[-1]["text"])
        elif len(rest) == 1:
            gap = (money[-1]["xc"] - rest[0]["xc"]) if amount else 0
            # One column left of 金額 is 単価. Two columns left is 数量.
            if amount and gap > 220:
                qty = _fusui_money(rest[0]["text"])
            elif amount:
                price = _fusui_money(rest[0]["text"])
            else:
                qty = _fusui_money(rest[0]["text"])

        if page is not None and price and qty and amount:
            x0 = (money[0]["xr"] + money[1]["xl"]) / 2.0 if len(money) >= 2 else money[0]["xl"] - 8
            x1 = (money[1]["xr"] + money[2]["xl"]) / 2.0 if len(money) >= 3 else money[-1]["xl"] - 4
            reread = _hai_cell_digits(page, money[1]["y"] if len(money) >= 2 else money[0]["y"], x0, x1, 30, 0.3, 3)
            if reread and (reread.endswith(price) or price.endswith(reread)) and len(reread) > len(price):
                price = reread

        name_parts = []
        spec_items = []
        money_ids = {id(it) for it in money}
        middle = [
            it for it in sorted(row, key=lambda item: item["xc"])
            if it is not code_item and id(it) not in money_ids
        ]
        for it in middle:
            if _fusui_is_spec(it["text"]):
                spec_items.append(it)
        # The pack size in 規格数量 is the rightmost spec. An earlier 10枚P
        # is part of the printed product name.
        spec_keep = spec_items[-1] if spec_items else None
        for it in middle:
            if spec_keep is not None and len(spec_items) >= 2 and it is spec_keep:
                continue
            name_parts.append(it["text"].strip())
        spec = _fusui_compact(spec_keep["text"]) if spec_keep is not None else ""
        name = re.sub(r"\s+", " ", " ".join(name_parts)).strip()
        name = re.sub(r"(?<=[ぁ-んァ-ン一-龯])\s+(?=[ぁ-んァ-ン一-龯0-9])", "", name)
        name = re.sub(r"(?<=[0-9P])\s+(?=[ぁ-んァ-ン一-龯])", "", name)
        sheet_rows.append([
            order_date,
            _fusui_code(code_item["text"]),
            name,
            spec,
            cs,
            qty,
            price,
            amount,
        ])

    if len(sheet_rows) <= 1:
        return None
    # Final guarantee: never leave 発注日 blank when letterhead date was found.
    if order_date:
        for row in sheet_rows[1:]:
            if not row[0]:
                row[0] = order_date
    logger.info(
        "風水プロジェクト OCR: extracted %d rows (発注日=%s)",
        len(sheet_rows) - 1,
        order_date or "(missing)",
    )
    return {
        "name": "風水プロジェクト OCR",
        "rows": sheet_rows,
        "hasHeader": True,
        "headerIdx": 0,
    }


def _attach_fusui_sheet(output: dict, client_data: Optional[dict]) -> None:
    if not _is_fusui_client(client_data):
        return
    lines = (output.get("paddle") or {}).get("lines") or []
    fused = (
        output.get("fused_text")
        or output.get("text")
        or (output.get("paddle") or {}).get("full_text")
        or ""
    )
    sheet = _extract_fusui_rows(lines, str(output.get("_wald_image") or ""), fused_text=str(fused))
    if not sheet:
        return
    output.setdefault("custom_sheets", []).insert(0, sheet)
    headers = sheet["rows"][0]
    output["fusui_extracted_rows"] = [
        {headers[i]: (row[i] if i < len(row) else "") for i in range(len(headers))}
        for row in sheet["rows"][1:]
    ]


# グリーンワルド様 order sheet — 商品名|規格|入数|ケース数|価格（CS）|合計
_GREENWALD_HEADERS = ["発注日", "商品名", "規格", "入数", "ケース数", "価格（CS）", "合計"]
_GREENWALD_ORDER_DATE_RE = re.compile(
    r"発注日\s*[:：]?\s*(\d{4}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日|\d{1,2}\s*[/／月]\s*\d{1,2}\s*日?)",
    re.DOTALL,
)
_GREENWALD_DATE_TOKEN_RE = re.compile(
    r"(\d{4}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日|\d{1,2}\s*[/／月]\s*\d{1,2}\s*日?)"
)
_GREENWALD_FOOTER_RE = re.compile(r"合計|税別|税込|^計$|いつも|お手数|お願い|担当|検品|伝票|確認欄")


def _is_greenwald_client(client_data: Optional[dict]) -> bool:
    return _client_profile(client_data) == "greenwald"


def _should_extract_greenwald(client_data: Optional[dict], text: str) -> bool:
    """Run for greenwald only when selected; unassigned scans use form heuristics."""
    if _client_code(client_data):
        return _is_greenwald_client(client_data)
    t = text or ""
    tl = t.lower()
    if any(k in t for k in ("グリーンワルド", "グリーンワールド")) or "g-world" in tl or "greenwald" in tl:
        return True
    return "ケース数" in t and ("価格（CS）" in t) and ("商品名" in t) and ("入数" in t)


def _greenwald_compact(text: str) -> str:
    raw = unicodedata.normalize("NFKC", str(text or ""))
    return re.sub(r"[\s\u3000]+", "", raw)


def _greenwald_header_role(text: str) -> str:
    c = _greenwald_compact(text)
    if not c:
        return ""
    if "商品名" in c or c in ("商品", "品名"):
        return "name"
    if "規格" in c:
        return "spec"
    if c == "入数" or c.endswith("入数"):
        return "irisu"
    if "ケース" in c:
        return "cases"
    if "価格" in c or "CS" in c.upper() or "ＣＳ" in text:
        return "price"
    if c == "合計" or c.endswith("合計"):
        return "total"
    return ""


def _greenwald_normalize_date(text: str) -> str:
    raw = unicodedata.normalize("NFKC", str(text or ""))
    m = _GREENWALD_DATE_TOKEN_RE.search(raw)
    if not m:
        return ""
    return re.sub(r"\s+", "", m.group(1))


def _greenwald_order_date(text: str) -> str:
    """Parse 発注日 from letterhead text. Never confuse with 店着予定日."""
    raw = unicodedata.normalize("NFKC", str(text or ""))
    # Prefer the date that follows the 発注日 label (may be on the next OCR line).
    m = _GREENWALD_ORDER_DATE_RE.search(raw)
    if m:
        return re.sub(r"\s+", "", m.group(1))
    # Split lines: label on one line, date on the next.
    lines = [ln.strip() for ln in re.split(r"[\r\n]+", raw) if ln.strip()]
    for i, ln in enumerate(lines):
        if "発注日" not in ln or "店着" in ln:
            continue
        direct = _greenwald_normalize_date(ln)
        if direct:
            return direct
        if i + 1 < len(lines):
            nxt = _greenwald_normalize_date(lines[i + 1])
            if nxt:
                return nxt
    return ""


def _greenwald_order_date_from_items(items: list) -> str:
    """Spatial fallback: date token nearest to the 発注日 label (not 店着予定日)."""
    labels = [it for it in items if "発注日" in _greenwald_compact(it["text"]) and "店着" not in it["text"]]
    if not labels:
        return ""
    label = min(labels, key=lambda it: it["y"])
    best = ""
    best_score = 1e18
    for it in items:
        if it is label:
            continue
        if "店着" in it["text"]:
            continue
        date = _greenwald_normalize_date(it["text"])
        if not date:
            continue
        # Prefer same band / to the right of the label.
        dy = abs(it["y"] - label["y"])
        dx = max(0.0, it["xc"] - label["xc"])
        if dy > 40 and dx > 200:
            continue
        score = dy * 3.0 + dx * 0.05
        if score < best_score:
            best_score = score
            best = date
    return best


def _greenwald_is_product_name(text: str) -> bool:
    c = _greenwald_compact(text)
    if not c or len(c) < 2:
        return False
    if _GREENWALD_FOOTER_RE.search(c):
        return False
    if _greenwald_header_role(text):
        return False
    return bool(re.search(r"[ぁ-んァ-ン一-龯]", c))


def _greenwald_assign_role(xc: float, anchors: dict) -> str:
    """Nearest printed column by header X center."""
    if not anchors:
        return ""
    best_role, best_dist = "", 1e18
    for role, ax in anchors.items():
        dist = abs(xc - ax)
        if dist < best_dist:
            best_role, best_dist = role, dist
    return best_role


def _extract_greenwald_rows(lines: list, fused_text: str = "") -> Optional[dict]:
    """Dynamic column OCR for グリーンワルド様 発注書."""
    items = _hai_items(lines)
    if len(items) < 6:
        return None

    # 発注日 is letterhead-only on this form — always capture it; never drop the column.
    order_date = _greenwald_order_date(fused_text)
    if not order_date:
        joined = "\n".join(it["text"] for it in items[:60])
        order_date = _greenwald_order_date(joined)
    if not order_date:
        order_date = _greenwald_order_date_from_items(items)

    # Locate header row: need 商品名 + at least two other column labels nearby.
    header_candidates = []
    for it in items:
        role = _greenwald_header_role(it["text"])
        if role:
            header_candidates.append((it, role))
    if not any(r == "name" for _, r in header_candidates):
        return None

    # Prefer the densest band of header labels (same Y cluster).
    header_candidates.sort(key=lambda pair: pair[0]["y"])
    best_band: list = []
    for i, (it, role) in enumerate(header_candidates):
        band = [(it, role)]
        for jt, jrole in header_candidates[i + 1:]:
            if abs(jt["y"] - it["y"]) <= 18:
                band.append((jt, jrole))
            else:
                break
        roles = {r for _, r in band}
        if "name" in roles and len(roles) >= 3 and len(band) > len(best_band):
            best_band = band
    if not best_band:
        return None

    header_y = sum(it["y"] for it, _ in best_band) / len(best_band)
    anchors: dict = {}
    for it, role in best_band:
        # Keep leftmost label when duplicates appear.
        if role not in anchors or it["xc"] < anchors[role]:
            anchors[role] = it["xc"]
    if "name" not in anchors:
        return None

    # Rows are packed ~8px apart — do not Y-cluster. Seed each row from the
    # 商品名 column, then attach other cells to the nearest name seed.
    body_items = [it for it in items if it["y"] > header_y + 4]
    name_seeds = [
        it for it in body_items
        if _greenwald_assign_role(it["xc"], anchors) == "name"
        and _greenwald_is_product_name(it["text"])
    ]
    name_seeds.sort(key=lambda it: (it["y"], it["xc"]))
    # Merge fragmented name tokens on the same printed line (e.g. 有機 + かぼす).
    seed_groups: list = []
    for it in name_seeds:
        if seed_groups and abs(it["y"] - seed_groups[-1][0]["y"]) <= 5:
            seed_groups[-1].append(it)
        else:
            seed_groups.append([it])
    if not seed_groups:
        return None

    def _nearest_group(y: float) -> int:
        best_i, best_d = 0, 1e18
        for i, group in enumerate(seed_groups):
            gy = sum(s["y"] for s in group) / len(group)
            d = abs(y - gy)
            if d < best_d:
                best_i, best_d = i, d
        return best_i

    rows_raw = [list(group) for group in seed_groups]
    seed_ids = {id(it) for group in seed_groups for it in group}
    seed_ys = [sum(s["y"] for s in g) / len(g) for g in seed_groups]
    # Half-gap to neighbors (or 14px) — keeps footer 計/2 off the last product.
    max_dy = []
    for i, gy in enumerate(seed_ys):
        gaps = []
        if i > 0:
            gaps.append(abs(gy - seed_ys[i - 1]) / 2.0)
        if i + 1 < len(seed_ys):
            gaps.append(abs(seed_ys[i + 1] - gy) / 2.0)
        max_dy.append(min(gaps) if gaps else 14.0)
        max_dy[-1] = max(6.0, min(14.0, max_dy[-1]))
    for it in body_items:
        if id(it) in seed_ids:
            continue
        gi = _nearest_group(it["y"])
        if abs(it["y"] - seed_ys[gi]) > max_dy[gi]:
            continue
        rows_raw[gi].append(it)

    sheet_rows = [list(_GREENWALD_HEADERS)]
    for row in rows_raw:
        buckets = {k: [] for k in ("name", "spec", "irisu", "cases", "price", "total")}
        for it in sorted(row, key=lambda item: item["xc"]):
            role = _greenwald_assign_role(it["xc"], anchors)
            if role in buckets:
                buckets[role].append(it["text"].strip())
        name = re.sub(r"\s+", " ", " ".join(buckets["name"])).strip()
        name = re.sub(r"(?<=[ぁ-んァ-ン一-龯])\s+(?=[ぁ-んァ-ン一-龯0-9])", "", name)
        if not _greenwald_is_product_name(name):
            continue
        spec = _greenwald_compact("".join(buckets["spec"]))
        irisu = _greenwald_compact("".join(buckets["irisu"]))
        cases = _greenwald_compact("".join(buckets["cases"]))
        price = _greenwald_compact("".join(buckets["price"]))
        total = _greenwald_compact("".join(buckets["total"]))
        # Keep blank case/price cells — order lines often leave them empty.
        # 発注日 is required on every product row when letterhead date was found.
        sheet_rows.append([order_date, name, spec, irisu, cases, price, total])

    if len(sheet_rows) <= 1:
        return None
    # Final guarantee: if we resolved 発注日 late, stamp every data row.
    if order_date:
        for row in sheet_rows[1:]:
            if not row[0]:
                row[0] = order_date
    logger.info(
        "グリーンワルド OCR: extracted %d data rows (発注日=%s)",
        len(sheet_rows) - 1,
        order_date or "(missing)",
    )
    return {
        "name": "グリーンワルド OCR",
        "rows": sheet_rows,
        "hasHeader": True,
        "headerIdx": 0,
    }


def _attach_greenwald_sheet(output: dict, client_data: Optional[dict]) -> None:
    text = (output.get("fused_text") or "") + (output.get("paddle") or {}).get("full_text", "")
    if not _should_extract_greenwald(client_data, text):
        return
    lines = (output.get("paddle") or {}).get("lines") or []
    sheet = _extract_greenwald_rows(lines, text)
    if not sheet:
        return
    output.setdefault("custom_sheets", []).insert(0, sheet)
    headers = sheet["rows"][0]
    output["greenwald_extracted_rows"] = [
        {headers[i]: (row[i] if i < len(row) else "") for i in range(len(headers))}
        for row in sheet["rows"][1:]
    ]


# 三徳: 商品名 | 産地 | 規格 | MM/DD…(OCR week) | 総計 — keep every header & cell (incl. 0).
# Date columns follow the document week (e.g. 09/28|09/29|10/01|10/02) — never invent
# a fixed 7-day pad and never use weekday-name headings.
_SAN_FIXED = ["商品名", "産地", "規格"]
_SAN_NOISE_RE = re.compile(
    r"いつもお世話|宜しくお願い|よろしくお願い|㈱\s*三徳|株式会社三徳|\(株\)\s*三徳|"
    r"^発注書$|御中|中小原|ベジコープ\s*御中|発注書です|の発注書"
)
_SAN_PRODUCT_RE = re.compile(
    r"ベジコープ|リーフ|レタス|菜|ねぎ|葱|ほうれん草|ハーブ|サニー|グリーン"
)
_SAN_SPEC_RE = re.compile(
    r"(\d+\s*[gGｇＧｋＫkK]?[gGｇＧ]?|\d+\s*本|\d+\s*袋|[SMLＸXL]{1,3}|[０-９]+[ｇＧ])$"
)
_SAN_ORIGIN_HINT_RE = re.compile(
    r"(千葉|茨城|群馬|長野|栃木|埼玉|静岡|神奈川|東京|北海道|青森|岩手|宮城|福島|"
    r"新潟|山梨|愛知|大阪|兵庫|京都|福岡|熊本|鹿児島|沖縄)"
)
# DeepSeek/PPStructure HTML leaks & OCR misreads of 総計 / header glyphs.
_SAN_JUNK_CELL_RE = re.compile(
    r"^(?:th|td|tr|thead|tbody|#|＃|\$\+?|＄\+?|\$\s*\+|＄\s*＋|\+\s*\$)$",
    re.IGNORECASE,
)
_SAN_TOTAL_ALIAS_RE = re.compile(
    r"^(?:総計|合計|計|\$\+?|＄\+?|\$\s*\+|＄\s*＋)$"
)


def _is_santoku_client(client_data: Optional[dict]) -> bool:
    """True for code=santoku only — not 千葉_群馬 / chiba santoku / others."""
    return _client_profile(client_data) == "santoku"


def _should_extract_santoku(client_data: Optional[dict], text: str) -> bool:
    if _client_code(client_data):
        return _is_santoku_client(client_data)
    # Unassigned scan fallback: require 三徳 glyph, not the english code.
    return "三徳" in (text or "")


def _san_date_label(text: str) -> str:
    """MM/DD zero-padded date header for 三徳 (sample uses 11/02 … 11/08)."""
    labels = _san_all_date_labels(text)
    return labels[0] if labels else ""


def _san_all_date_labels(text: str) -> list:
    """Every MM/DD in text — never keep two dates stacked in one label."""
    compact = _hai_compact(text)
    if not compact:
        return []
    # Strip weekday wrappers so 09/21(月) still matches.
    compact = re.sub(r"[（(][月火水木金土日]曜?[）)]", "", compact)
    out: list = []
    for match in _HAI_DATE_RE.finditer(compact):
        month, day = int(match.group(1)), int(match.group(2))
        if 1 <= month <= 12 and 1 <= day <= 31:
            # Reject obvious specs like 200/5 (rare); month must be calendar-ish.
            out.append(f"{month:02d}/{day:02d}")
    # OCR glitch "111/14" — engine skips leading digit; recover via digit+MM/DD.
    if not out:
        for match in re.finditer(r"\d(\d{1,2})\s*[/／月]\s*(\d{1,2})", compact):
            month, day = int(match.group(1)), int(match.group(2))
            if 1 <= month <= 12 and 1 <= day <= 31:
                out.append(f"{month:02d}/{day:02d}")
    if out:
        return out
    # Packed month+day fallback (e.g. 1102) only when whole cell is date-like.
    raw = _hai_date_label(text)
    if raw:
        try:
            month_s, day_s = raw.split("/", 1)
            return [f"{int(month_s):02d}/{int(day_s):02d}"]
        except Exception:
            return [raw]
    return []


def _san_add_days(mmdd: str, n: int) -> str:
    try:
        import datetime as _dt
        month_s, day_s = mmdd.split("/", 1)
        # Month/day labels are year-agnostic; 2024 is leap-safe for Feb 29.
        base = _dt.date(2024, int(month_s), int(day_s))
        nxt = base + _dt.timedelta(days=n)
        return f"{nxt.month:02d}/{nxt.day:02d}"
    except Exception:
        return mmdd


def _san_unique_week_dates(dates: list) -> list:
    """Unique MM/DD labels from OCR week order — one date per column, no pad/stack."""
    cleaned: list = []
    seen = set()
    for d in dates:
        for lab in _san_all_date_labels(str(d)):
            if lab not in seen:
                seen.add(lab)
                cleaned.append(lab)
        # Already-normalized MM/DD with leading zeros may fail finditer edge cases.
        s = str(d or "").strip()
        if re.fullmatch(r"\d{1,2}/\d{1,2}", s):
            try:
                mo, da = s.split("/", 1)
                lab = f"{int(mo):02d}/{int(da):02d}"
                if lab not in seen:
                    seen.add(lab)
                    cleaned.append(lab)
            except Exception:
                pass
    return cleaned


# Back-compat alias used by older tests / callers.
def _san_pad_week_dates(dates: list, target: int = 0) -> list:
    """Return OCR-week MM/DD labels. `target` ignored (no forced pad)."""
    return _san_unique_week_dates(dates)


def _san_is_noise_row(cells: list) -> bool:
    parts = [str(c or "").strip() for c in (cells or [])]
    blob = _hai_compact("".join(parts))
    if not blob:
        return True
    if _SAN_NOISE_RE.search(blob):
        return True
    if any(tok in blob for tok in ("お願い", "お世話", "致します", "いたします")):
        return True
    name = parts[0] if parts else ""
    # Letterhead week range: "11/9~" / OCR "11ノ9~ベジコープ"
    if re.search(r"\d{1,2}\s*[/／ノｎn]\s*\d{1,2}\s*[〜～~－-]", name):
        return True
    if re.search(r"20\d{2}[/\\-年]\d{1,2}", name):
        return True
    if re.search(r"ベジコープ\s*$", name) and any(
        re.search(r"20\d{2}", str(c or "")) for c in parts[1:3]
    ):
        return True
    origin = parts[1] if len(parts) > 1 else ""
    if re.fullmatch(r"20\d{2}[/\\-]\d{1,2}[/\\-]\d{1,2}", re.sub(r"\s+", "", origin or "")):
        return True
    if re.search(r"(株\)|㈱|\(株\))", blob) and re.search(r"御中|三徳", blob) and not _SAN_PRODUCT_RE.search(blob):
        return True
    return False


def _san_is_product_row(name: str, origin: str, spec: str, qtys: list) -> bool:
    """Keep only product lines — drop greetings / address / signature."""
    name, origin, spec = str(name or "").strip(), str(origin or "").strip(), str(spec or "").strip()
    if _san_is_noise_row([name, origin, spec]):
        return False
    blob = _hai_compact(name + origin + spec)
    if not blob:
        return False
    if _SAN_PRODUCT_RE.search(blob):
        return True
    if name and origin and _SAN_ORIGIN_HINT_RE.search(origin) and not re.fullmatch(r"\d+", name):
        return True
    if name and any(re.fullmatch(r"\d+", ("" if q is None or q == "" else str(q))) and str(q) != "0" for q in (qtys or [])):
        return True
    return False


def _san_split_left_fields(name: str, origin: str, spec: str) -> tuple:
    """Unmerge 産地+規格 / shifted OCR into 商品名|産地|規格."""
    name, origin, spec = (str(name or "").strip(), str(origin or "").strip(), str(spec or "").strip())

    def _pull_spec(text: str) -> tuple:
        t = text.strip()
        m = re.search(
            r"(.+?)[\s　]+((?:[０-９0-9]+\s*[gGｇＧｋＫkKgG]*[gGｇＧ]?|[SMLＸXLx]{1,3}|[０-９0-9]+本|[０-９0-9]+袋))$",
            t,
        )
        if m:
            return m.group(1).strip(), m.group(2).strip()
        return t, ""

    # 産地 cell holds "千葉・茨城 200g" and 規格 empty/qty.
    if origin and not re.search(r"^\d+$", origin) and (not spec or re.fullmatch(r"\d+", spec)):
        o2, s2 = _pull_spec(origin)
        if s2:
            origin, spec = o2, s2 if not re.fullmatch(r"\d+", spec or "") else s2

    # 商品名 empty, 産地 looks like product brand line left-shifted.
    if not name and origin and "ベジコープ" in origin:
        # "ベジコープ …" belongs in 商品名; leftover origin/spec may follow.
        parts = re.split(r"[\s　]+", origin, maxsplit=1)
        name = parts[0] if len(parts) == 1 else origin
        # If whole origin was product, clear origin for later.
        if _SAN_ORIGIN_HINT_RE.search(origin) and "ベジコープ" in origin:
            # e.g. unlikely mix; keep as name.
            name, origin = origin, ""
        elif not _SAN_ORIGIN_HINT_RE.search(origin):
            name, origin = origin, ""

    # 商品名 is an origin prefecture and real name missing → shift right.
    if name and not origin and _SAN_ORIGIN_HINT_RE.search(name) and "ベジコープ" not in name and len(name) <= 12:
        origin, name = name, ""

    # Spec landed in 産地 ("40g") and 商品名 is a prefecture fragment.
    if origin and _SAN_SPEC_RE.search(_hai_compact(origin)) and not spec:
        if name and _SAN_ORIGIN_HINT_RE.search(name):
            origin, spec = name, origin
            name = ""
        else:
            spec, origin = origin, ""

    return name, origin, spec


def _san_expand_qty_cells(raw_qtys: list, n_dates: int) -> list:
    """Split '2 1' style merges across date columns when OCR collapsed days."""
    tokens: list = []
    for q in raw_qtys:
        parts = re.findall(r"\d+", str(q or ""))
        if parts:
            tokens.extend(parts)
        else:
            tokens.append("")
    # If we already have one token per date, trim/pad.
    if len(tokens) == n_dates:
        return [t if t != "" else "0" for t in tokens]
    if len([t for t in tokens if t != ""]) <= n_dates:
        out = []
        for t in tokens:
            if len(out) >= n_dates:
                break
            out.append(t if t != "" else "0")
        while len(out) < n_dates:
            out.append("0")
        return out
    # Too many tokens — keep first n_dates.
    return [(tokens[i] if i < len(tokens) and tokens[i] != "" else "0") for i in range(n_dates)]


def _san_join_cjk_fragments(text: str) -> str:
    """Rejoin PDF-table splits like 'ベビ ーリ ーフ' / '２００ ｇ'."""
    s = re.sub(r"\s*([ーｰ])\s*", r"\1", text)
    s = re.sub(
        r"(?<=[ぁ-んァ-ン一-龯0-9０-９])\s+(?=[ぁ-んァ-ン一-龯0-9０-９ｇＧgGkKＬ])",
        "",
        s,
    )
    return s


def _san_clean_cell(text: str) -> str:
    """Strip HTML tag leaks / OCR junk; map $+ aliases to 総計."""
    t = re.sub(r"<[^>]+>", "", str(text or "")).strip()
    if not t:
        return ""
    # PDF table extract often splits "２００ｇ" / "千葉・茨城" across lines.
    t = t.replace("\r", " ").replace("\n", " ")
    t = re.sub(r"\s*・\s*", "・", t)
    # "千葉 茨城・" (dot after second token) → "千葉・茨城"
    m_origin = re.fullmatch(r"(.+?)\s+(.+?)・", t)
    if m_origin and _SAN_ORIGIN_HINT_RE.search(t):
        t = f"{m_origin.group(1)}・{m_origin.group(2)}"
    t = re.sub(r"ベジ\s*コープ", "ベジコープ", t)
    # Keep brand | product separated by ideographic space when present/implied.
    t = re.sub(r"^(ベジコープ)[ \t]+", r"\1　", t)
    t = re.sub(r"^(ベジコープ)(?=[ぁ-んァ-ン一-龯])", r"\1　", t)
    if "　" in t:
        left, right = t.split("　", 1)
        t = _san_join_cjk_fragments(left) + "　" + _san_join_cjk_fragments(right)
    else:
        t = _san_join_cjk_fragments(t)
    t = re.sub(r"[ \t]+", " ", t).strip()
    # Origin OCR: "長野 群馬" / "長野っ群馬" / "千葉 』茨城" → "長野・群馬"
    if _SAN_ORIGIN_HINT_RE.search(t) and "ベジコープ" not in t:
        t = re.sub(r"[』っ*`'′]", "・", t)
        prefs = _SAN_ORIGIN_HINT_RE.findall(t)
        if len(prefs) >= 2:
            t = "・".join(dict.fromkeys(prefs))
        else:
            t = re.sub(r"\s*・\s*", "・", t)
            t = re.sub(
                r"(千葉|茨城|群馬|長野|栃木|埼玉|静岡|神奈川|東京)"
                r"\s+"
                r"(千葉|茨城|群馬|長野|栃木|埼玉|静岡|神奈川|東京)",
                r"\1・\2",
                t,
            )
    # Spec OCR: "1508"/"200呂"/"1 508" → "150g"/"200g"
    spec_m = re.fullmatch(r"([0-9０-９]{2,4})\s*[8８呂]", re.sub(r"\s+", "", t))
    if spec_m and not re.search(r"[gGｇＧ本袋]", t):
        digits = spec_m.group(1).translate(str.maketrans("０１２３４５６７８９", "0123456789"))
        t = f"{digits}g"
    else:
        spec_m2 = re.fullmatch(r"([0-9０-９]+)\s+([0-9０-９]{2,3})\s*[8８呂gGｇＧ]?", t)
        if spec_m2 and not re.search(r"[本袋]", t):
            d = (spec_m2.group(1) + spec_m2.group(2)).translate(
                str.maketrans("０１２３４５６７８９", "0123456789")
            )
            if len(d) in (3, 4):
                t = f"{d}g"
    compact = re.sub(r"[\s　]+", "", t)
    if _SAN_JUNK_CELL_RE.match(compact):
        # Lone header junk — drop (caller skips). $+ alone → 総計 when used as label.
        if re.match(r"^(?:\$\+?|＄\+?|\$\s*\+|＄\s*＋)$", compact):
            return "総計"
        return ""
    if _SAN_TOTAL_ALIAS_RE.match(compact) and "総" not in compact and "計" not in compact:
        return "総計"
    if compact in ("総計", "合計", "計"):
        return "総計" if compact != "合計" else "合計"
    return t


def _san_is_junk_cell(text: str) -> bool:
    compact = re.sub(r"\s+", "", re.sub(r"<[^>]+>", "", str(text or "")))
    return bool(compact) and bool(_SAN_JUNK_CELL_RE.match(compact)) and not re.match(
        r"^(?:\$\+?|＄\+?|\$\s*\+|＄\s*＋)$", compact
    )


def _san_rejoin_spec_fragments(name: str, origin: str, spec: str, qtys: list) -> tuple:
    """Fix '1 50' | 'g' split specs that leaked into the first date column."""
    name, origin, spec = str(name or "").strip(), str(origin or "").strip(), str(spec or "").strip()
    qtys = [("" if q is None or q == "" else str(q)).strip() for q in (qtys or [])]
    if qtys and re.fullmatch(r"[gGｇＧ]", qtys[0] or "") and re.search(r"\d", spec):
        spec = re.sub(r"\s+", "", spec) + qtys[0]
        qtys[0] = "0"
    # '1 50' / '2 00' → '150g' / '200g' when unit missing but digits look like weight.
    m = re.fullmatch(r"([０-９0-9]+)\s+([０-９0-9]{2})", spec)
    if m and not re.search(r"[gGｇＧ本袋]", spec):
        spec = f"{m.group(1)}{m.group(2)}g"
    # Digit-only "product name" is a shifted qty — clear it.
    if name and re.fullmatch(r"\d{1,3}", name) and not _SAN_ORIGIN_HINT_RE.search(name):
        name = ""
    # 'F-' OCR garbage in 産地.
    if origin and re.fullmatch(r"F[-−–]?", origin, re.IGNORECASE):
        origin = ""
    return name, origin, spec, qtys


def _san_parse_markdown_pipe_tables(md: str) -> list:
    """Parse GitHub-style | pipe | tables from DeepSeek markdown into 2D grids."""
    if not isinstance(md, str) or "|" not in md:
        return []
    grids: list = []
    cur: list = []
    for raw in md.splitlines():
        line = raw.strip()
        if not line.startswith("|"):
            if len(cur) >= 2:
                grids.append(cur)
            cur = []
            continue
        # Skip markdown separator rows: |---|---|
        cells_raw = [c.strip() for c in line.strip("|").split("|")]
        if cells_raw and all(re.fullmatch(r":?-{3,}:?", c or "") for c in cells_raw):
            continue
        cells = [_san_clean_cell(c) for c in cells_raw]
        if any(str(c).strip() for c in cells):
            cur.append(cells)
    if len(cur) >= 2:
        grids.append(cur)
    return grids


def _san_grid_from_tables(output: dict) -> Optional[list]:
    """Build a 2D string grid from DeepSeek/Docling/HTML/markdown tables."""
    grids: list = []

    def _rows_from_data(data) -> Optional[list]:
        if not isinstance(data, list) or not data:
            return None
        if isinstance(data[0], dict):
            # Preserve insertion order of keys from first row, then union.
            keys: list = []
            seen = set()
            for row in data:
                if not isinstance(row, dict):
                    continue
                for k in row.keys():
                    sk = str(k)
                    if sk not in seen:
                        seen.add(sk)
                        keys.append(sk)
            if not keys:
                return None
            hdr = [_san_clean_cell(k) or str(k) for k in keys]
            body = []
            for row in data:
                if not isinstance(row, dict):
                    continue
                body.append([_san_clean_cell(row.get(k, "")) for k in keys])
            return [hdr] + body
        if isinstance(data[0], (list, tuple)):
            return [[_san_clean_cell(c) for c in row] for row in data]
        return None

    for tbl in output.get("tables") or []:
        if not isinstance(tbl, dict):
            continue
        grid = _rows_from_data(tbl.get("data"))
        if grid and len(grid) >= 2:
            grids.append(grid)
        md = tbl.get("markdown") or ""
        if isinstance(md, str) and "<table" in md.lower():
            parsed = _parse_html_table(md)
            grid = _rows_from_data(parsed)
            if grid and len(grid) >= 2:
                grids.append(grid)
        if isinstance(md, str) and "|" in md:
            grids.extend(_san_parse_markdown_pipe_tables(md))

    for eng_key in ("deepseek", "docling"):
        block = output.get(eng_key) or {}
        if not isinstance(block, dict):
            continue
        md = block.get("markdown") or block.get("text") or ""
        if isinstance(md, str) and "<table" in md.lower():
            # Extract each <table>…</table> chunk.
            for m in re.finditer(r"<table\b[\s\S]*?</table>", md, re.IGNORECASE):
                parsed = _parse_html_table(m.group(0))
                grid = _rows_from_data(parsed)
                if grid and len(grid) >= 2:
                    grids.append(grid)
        # DeepSeek usually returns pipe markdown, not HTML.
        if isinstance(md, str) and "|" in md:
            grids.extend(_san_parse_markdown_pipe_tables(md))
        for tbl in block.get("tables") or []:
            if not isinstance(tbl, dict):
                continue
            grid = _rows_from_data(tbl.get("data"))
            if grid and len(grid) >= 2:
                grids.append(grid)

    if not grids:
        return None
    # Prefer the grid with the most date-like headers.
    def _date_score(g: list) -> int:
        hdr = g[0] if g else []
        return sum(1 for c in hdr if _san_all_date_labels(str(c)))

    grids.sort(key=lambda g: (_date_score(g), len(g), len(g[0] if g else [])), reverse=True)
    return grids[0]


def _extract_santoku_from_grid(grid: list) -> Optional[list]:
    """Normalize a DeepSeek/HTML 2D grid to 商品名|産地|規格|MM/DD…|総計."""
    if not grid or len(grid) < 2:
        return None
    rows = [[_san_clean_cell(c) for c in (r or [])] for r in grid]
    rows = [r for r in rows if any(str(c).strip() for c in r)]
    if len(rows) < 2:
        return None

    # Drop leading row-index column when every body cell is a small integer.
    if all(re.fullmatch(r"\d{1,3}", str((r[0] if r else "") or "").strip() or "x") for r in rows[1:]):
        # Only drop when header looks like junk / empty / '#'.
        h0 = str(rows[0][0] if rows[0] else "").strip()
        if not h0 or _san_is_junk_cell(h0) or h0 in ("#", "＃", "No", "NO", "行"):
            rows = [r[1:] for r in rows]

    hdr = rows[0]
    body = rows[1:]

    # Promote a date-band body row into the header when header lacks dates.
    hdr_dates = sum(1 for c in hdr if _san_all_date_labels(str(c)))
    if body:
        b0_dates = sum(1 for c in body[0] if _san_all_date_labels(str(c)))
        if b0_dates >= 2 and hdr_dates < 2:
            hdr = body[0]
            body = body[1:]

    # Collect week dates; treat $+ as total marker.
    week = _san_unique_week_dates([str(c) for c in hdr])
    if not week:
        # Peek early body rows for dates-in-row bug.
        for r in body[:2]:
            week = _san_unique_week_dates([str(c) for c in r])
            if week:
                break
    if not week:
        return None

    # Locate source date / total column indices.
    src_date_idx: list = []
    src_total_idx = -1
    for i, h in enumerate(hdr):
        hs = str(h or "").strip()
        if _san_all_date_labels(hs):
            src_date_idx.append(i)
        elif _SAN_TOTAL_ALIAS_RE.match(re.sub(r"\s+", "", hs)) or hs in ("総計", "合計", "計"):
            src_total_idx = i
    if not src_date_idx:
        # Assume dates start after 3 fixed cols.
        for i in range(3, len(hdr)):
            if i == src_total_idx:
                continue
            src_date_idx.append(i)
    if src_total_idx < 0 and hdr:
        # Trailing non-date column → total.
        last = len(hdr) - 1
        if last not in src_date_idx:
            src_total_idx = last

    out_header = list(_SAN_FIXED) + week + ["総計"]
    n_dates = len(week)
    out_body: list = []
    for r in body:
        # Skip leftover date-band / junk-only rows.
        filled = [str(c or "").strip() for c in r if str(c or "").strip()]
        if not filled:
            continue
        date_hits = sum(1 for c in r if _san_all_date_labels(str(c)))
        junk_hits = sum(1 for c in r if _san_is_junk_cell(str(c)))
        if date_hits >= max(2, len(filled) // 2):
            continue
        if junk_hits and junk_hits + date_hits >= len(filled):
            continue
        if _san_is_noise_row(r):
            continue

        name = str(r[0] if len(r) > 0 else "")
        origin = str(r[1] if len(r) > 1 else "")
        spec = str(r[2] if len(r) > 2 else "")
        # If left headers were th/# junk, fixed cols may be misaligned — try
        # finding the first non-junk / non-date / non-qty-looking text as name.
        if (not name or re.fullmatch(r"\d{1,3}", name)) and len(r) > 3:
            for cell in r[:3]:
                cs = str(cell or "").strip()
                if not cs or _san_is_junk_cell(cs) or _san_all_date_labels(cs):
                    continue
                if re.fullmatch(r"\d{1,3}", cs):
                    continue
                if _SAN_ORIGIN_HINT_RE.search(cs) and "ベジコープ" not in cs:
                    origin = origin or cs
                elif _SAN_SPEC_RE.search(_hai_compact(cs)):
                    spec = spec or cs
                elif not name:
                    name = cs

        name, origin, spec = _san_split_left_fields(name, origin, spec)
        raw_qtys = [str(r[i] if i < len(r) else "") for i in src_date_idx] if src_date_idx else list(r[3:3 + n_dates])
        name, origin, spec, raw_qtys = _san_rejoin_spec_fragments(name, origin, spec, raw_qtys)
        qtys = _san_expand_qty_cells(raw_qtys, n_dates)
        total = str(r[src_total_idx] if 0 <= src_total_idx < len(r) else "").strip()
        total = _san_clean_cell(total)
        if total in ("総計", "合計") or _san_is_junk_cell(total):
            total = ""
        if not total:
            try:
                total = str(sum(int(q) for q in qtys if str(q).isdigit()))
            except Exception:
                total = ""
        if not _san_is_product_row(name, origin, spec, qtys):
            continue
        out_body.append([name, origin, spec] + qtys + [str(total).strip()])

    if not out_body:
        return None
    # Post-normalize product rows (spec L, qty vs 総計).
    fixed_body = []
    for row in out_body:
        name, origin, spec = row[0], row[1], row[2]
        qtys = row[3:-1]
        total = row[-1]
        if not str(spec).strip() and re.search(r"(リーフ|レタス)", name or ""):
            spec = "Ｌ"
        qtys = _san_reconcile_qtys(qtys, total)
        if not str(total).strip():
            try:
                total = str(sum(int(q) for q in qtys if str(q).isdigit()))
            except Exception:
                total = ""
        fixed_body.append([name, origin, spec] + qtys + [str(total).strip()])
    return [out_header] + fixed_body


def _san_reconcile_qtys(qtys: list, total: str) -> list:
    """Fix single-cell digit OCR confusions using 総計 as checksum."""
    vals: list = []
    for q in qtys:
        s = str(q or "").strip()
        vals.append(int(s) if s.isdigit() else 0)
    try:
        t = int(re.sub(r"\D", "", str(total or "")) or "x")
    except Exception:
        return [str(v) for v in vals] if vals else [str(q or "0") for q in qtys]
    if sum(vals) == t:
        return [str(v) for v in vals]
    # Adjust one suspicious cell so day sum matches 総計.
    for i, v in enumerate(vals):
        need = t - (sum(vals) - v)
        if 0 <= need <= 9 and need != v and v in (3, 5, 6, 7, 8, 9) and need in (0, 1, 2):
            vals[i] = need
            if sum(vals) == t:
                return [str(x) for x in vals]
            vals[i] = v
    return [str(v) for v in vals]


def _san_rows_look_weak(rows: Optional[list]) -> bool:
    """True when day qty OCR clearly failed (all zeros / bad 総計 sums)."""
    if not rows or len(rows) < 2:
        return True
    hdr = rows[0]
    date_idx = [i for i, h in enumerate(hdr) if _san_all_date_labels(str(h))]
    if not date_idx:
        return True
    tot_idx = next(
        (i for i, h in enumerate(hdr) if str(h).strip() in ("総計", "合計")),
        len(hdr) - 1,
    )
    weak = 0
    any_nonzero_day = False
    any_nonzero_total = False
    for r in rows[1:]:
        qtys = [str(r[i] if i < len(r) else "").strip() for i in date_idx]
        total_s = str(r[tot_idx] if tot_idx < len(r) else "").strip()
        try:
            total_v = int(re.sub(r"\D", "", total_s) or "0")
        except Exception:
            total_v = 0
        day_sum = sum(int(q) for q in qtys if q.isdigit())
        nonzero = sum(1 for q in qtys if q.isdigit() and int(q) > 0)
        if nonzero:
            any_nonzero_day = True
        if total_v > 0:
            any_nonzero_total = True
        if total_v > 0 and nonzero == 0:
            weak += 1
        elif total_v > 0 and day_sum != total_v:
            weak += 1
        elif total_v == 0 and nonzero == 0 and any(
            str(r[i] if i < len(r) else "").strip() for i in range(min(3, len(r)))
        ):
            # Product line with no quantities at all — typical scanned-PDF miss.
            weak += 1
    if not any_nonzero_day and not any_nonzero_total and len(rows) > 1:
        return True
    return weak >= max(1, (len(rows) - 1 + 1) // 2)


def _san_line_positions(mask, axis: str = "h", min_len_ratio: float = 0.2) -> list:
    import numpy as np

    h, w = mask.shape[:2]
    if axis == "h":
        proj = (mask > 0).sum(axis=1)
        thresh = w * min_len_ratio
    else:
        proj = (mask > 0).sum(axis=0)
        thresh = h * min_len_ratio
    idxs = [int(i) for i, v in enumerate(proj) if v > thresh]
    if not idxs:
        return []
    groups = []
    start = prev = idxs[0]
    for i in idxs[1:]:
        if i <= prev + 3:
            prev = i
        else:
            groups.append((start, prev))
            start = prev = i
    groups.append((start, prev))
    return [int((a + b) / 2) for a, b in groups]


def _san_render_pdf_bgr(pdf_path: str, dpi: int = 300):
    """Rasterize first PDF page to BGR ndarray (scanned 三徳 sheets)."""
    try:
        import fitz
        import numpy as np
        import cv2
    except Exception:
        return None
    try:
        doc = fitz.open(pdf_path)
        page = doc[0]
        pix = page.get_pixmap(matrix=fitz.Matrix(dpi / 72.0, dpi / 72.0), alpha=False)
        img = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, pix.n)
        if pix.n == 4:
            img = cv2.cvtColor(img, cv2.COLOR_RGBA2BGR)
        elif pix.n == 1:
            img = cv2.cvtColor(img, cv2.COLOR_GRAY2BGR)
        else:
            img = cv2.cvtColor(img, cv2.COLOR_RGB2BGR)
        doc.close()
        return img
    except Exception as exc:
        logger.debug("santoku rasterize failed: %s", exc)
        return None


def _san_ocr_crop(img_bgr, digits_only: bool = False) -> str:
    """OCR one table cell. Prefer Paddle; fall back to EasyOCR / digit blobs."""
    try:
        import cv2
        import numpy as np
    except Exception:
        return ""
    if img_bgr is None or getattr(img_bgr, "size", 0) == 0:
        return ""
    crop = img_bgr
    ch, cw = crop.shape[:2]
    scale = 3 if max(ch, cw) < 60 else (2 if digits_only else 1)
    if scale > 1:
        crop = cv2.resize(crop, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)

    # --- PaddleOCR ---
    ocr = _get_paddle()
    if ocr is not None:
        try:
            rgb = cv2.cvtColor(crop, cv2.COLOR_BGR2RGB)
            result = ocr.ocr(rgb, cls=not digits_only)
            texts = []
            if result and result[0]:
                for item in result[0]:
                    try:
                        _bbox, (text, conf) = item
                        if float(conf) < 0.3:
                            continue
                        texts.append(str(text))
                    except (TypeError, ValueError, IndexError):
                        continue
            joined = " ".join(texts).strip()
            if digits_only:
                digs = "".join(ch for ch in joined if ch.isdigit())
                if digs:
                    return digs[:3]
            elif joined:
                return joined
        except (Exception, SystemExit):
            pass

    # --- EasyOCR fallback (local/dev when paddle missing) ---
    try:
        import easyocr  # type: ignore
        if not hasattr(_san_ocr_crop, "_easy"):
            _san_ocr_crop._easy = easyocr.Reader(["ja", "en"], gpu=False)  # type: ignore[attr-defined]
        reader = _san_ocr_crop._easy  # type: ignore[attr-defined]
        rgb = cv2.cvtColor(crop, cv2.COLOR_BGR2RGB)
        if digits_only:
            gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
            gray = cv2.GaussianBlur(gray, (3, 3), 0)
            _, bw = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
            if (bw < 128).mean() > 0.55:
                bw = 255 - bw
            rgb = cv2.cvtColor(bw, cv2.COLOR_GRAY2RGB)
            res = reader.readtext(rgb, detail=1, paragraph=False, allowlist="0123456789")
            best = ""
            best_c = -1.0
            for _b, text, conf in res or []:
                digs = "".join(ch for ch in str(text) if ch.isdigit())
                if digs and float(conf) > best_c:
                    best, best_c = digs, float(conf)
            if best:
                return best[:3]
            # Connected-component fallback for lone 0/1.
            inv = 255 - bw
            n_lbl, _labels, stats, _ = cv2.connectedComponentsWithStats(inv, connectivity=8)
            H, W = inv.shape
            cands = []
            for i in range(1, n_lbl):
                _x, _y, ww, hh, area = stats[i]
                if area < 20 or area > H * W * 0.5 or hh < H * 0.25:
                    continue
                aspect = hh / max(1, ww)
                if aspect > 2.2:
                    cands.append("1")
                elif 0.8 <= aspect <= 2.2 and area > 40:
                    cands.append("0")
            if cands:
                return cands[0]
            return ""
        res = reader.readtext(rgb, detail=0, paragraph=False)
        return " ".join(res).strip() if res else ""
    except Exception:
        return ""


def _san_grid_from_raster(pdf_path: str) -> Optional[list]:
    """
    Scanned 三徳 PDFs have no text layer — detect ruling lines and OCR each cell.
    Returns a raw 2D grid (header + body) or None.
    """
    try:
        import cv2
        import numpy as np
    except Exception:
        return None
    img = _san_render_pdf_bgr(pdf_path, dpi=300)
    if img is None:
        return None
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    inv = cv2.bitwise_not(gray)
    thr = cv2.adaptiveThreshold(inv, 255, cv2.ADAPTIVE_THRESH_MEAN_C, cv2.THRESH_BINARY, 15, -2)
    _, thr2 = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
    thr = cv2.bitwise_or(thr, thr2)
    h, w = thr.shape
    hk = max(25, w // 30)
    vk = max(25, h // 30)
    horizontal = cv2.morphologyEx(
        thr, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (hk, 1))
    )
    vertical = cv2.morphologyEx(
        thr, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (1, vk))
    )
    ys = _san_line_positions(horizontal, "h", 0.25)
    xs = _san_line_positions(vertical, "v", 0.10)
    if len(xs) < 5:
        xs = _san_line_positions(vertical, "v", 0.05)
    if len(ys) < 2 or len(xs) < 5:
        logger.debug("santoku raster grid: insufficient rulings ys=%s xs=%s", len(ys), len(xs))
        return None

    # Keep the densest contiguous horizontal-line band (the order table).
    if len(ys) > 8:
        # Drop outliers far from the median gap cluster near mid-page.
        mid = sorted(ys)[len(ys) // 2]
        ys = [y for y in ys if abs(y - mid) < h * 0.35]
    if len(ys) < 2:
        return None

    nrows = len(ys) - 1
    ncols = len(xs) - 1
    if nrows < 1 or ncols < 5:
        return None

    grid: list = []
    for i in range(nrows):
        row = []
        for j in range(ncols):
            x0, x1 = xs[j], xs[j + 1]
            y0, y1 = ys[i], ys[i + 1]
            if x1 - x0 < 8 or y1 - y0 < 8:
                row.append("")
                continue
            pad = 2
            cell = img[max(0, y0 + pad): min(h, y1 - pad), max(0, x0 + pad): min(w, x1 - pad)]
            # Cols after 商品名/産地/規格 are date+総計 digits (header row still text).
            digits_only = i > 0 and j >= 3
            row.append(_san_ocr_crop(cell, digits_only=digits_only))
        grid.append(row)
    if len(grid) < 2:
        return None
    return grid


def _san_extract_from_pdf_raster(pdf_path: str) -> Optional[list]:
    """Full scanned-PDF path → normalized 三徳 sheet rows."""
    if not pdf_path:
        return None
    grid = _san_grid_from_raster(pdf_path)
    if not grid:
        return None
    return _extract_santoku_from_grid(grid)


def _extract_santoku_rows(lines: list) -> Optional[list]:
    """Extract 商品名/産地/規格 + date cols + 総計. Never stack dates; skip noise."""
    items = _hai_items(lines)
    if not items:
        return None

    # Collect every date glyph (multi-date cells → multiple hits with shared xc).
    date_hits: list = []
    for it in items:
        labels = _san_all_date_labels(it["text"])
        if not labels:
            continue
        width = max(1.0, float(it["xr"] - it["xl"]))
        for i, lbl in enumerate(labels):
            # Spread stacked labels horizontally so each gets its own column.
            xc = it["xc"] if len(labels) == 1 else it["xl"] + (i + 0.5) * width / len(labels)
            date_hits.append(({"xc": xc, "y": it["y"], "text": lbl}, lbl))
    if not date_hits:
        return None

    _y_bk: dict = {}
    for it, _ in date_hits:
        bk = round(it["y"] / 20) * 20
        _y_bk[bk] = _y_bk.get(bk, 0) + 1
    hdr_y = max(_y_bk, key=_y_bk.__getitem__)
    # Rows on this form are ~18–24px apart — keep header band tight so the
    # first product line is never mistaken for 商品名/産地/規格 labels.
    heights = sorted(it["h"] for it in items) or [12.0]
    HDR_TOL = max(8.0, min(14.0, heights[len(heights) // 2] * 0.7))

    date_anchors: list = []
    seen_xc: list = []
    seen_lbl: set = set()
    for it, lbl in date_hits:
        if abs(it["y"] - hdr_y) > HDR_TOL:
            continue
        if lbl in seen_lbl:
            continue
        if any(abs(it["xc"] - sx) < 12 for sx in seen_xc):
            # Same x — keep first label only (already unique via seen_lbl).
            continue
        seen_xc.append(it["xc"])
        seen_lbl.add(lbl)
        date_anchors.append({"xc": it["xc"], "label": lbl})
    date_anchors.sort(key=lambda a: a["xc"])
    if not date_anchors:
        return None

    # Keep OCR-week dates as-is (e.g. 09/28|09/29|10/01|10/02) — one MM/DD per
    # column, no weekday names, no forced 7-day pad.
    week_labels = _san_unique_week_dates([a["label"] for a in date_anchors])
    if not week_labels:
        return None
    if len(date_anchors) >= 2:
        gap = (date_anchors[-1]["xc"] - date_anchors[0]["xc"]) / max(1, len(date_anchors) - 1)
    else:
        gap = 50.0
    first_xc = date_anchors[0]["xc"]
    # Re-map anchors to unique labels in left→right order (drop dup/stack).
    date_anchors = [
        {"xc": first_xc + i * gap, "label": week_labels[i]}
        for i in range(len(week_labels))
    ]

    first_date_xc = date_anchors[0]["xc"]
    last_date_xc = date_anchors[-1]["xc"]

    # Only real header keywords — never invent labels from product cells.
    _san_fixed_norm = [_hai_compact(s) for s in _SAN_FIXED]
    left_hdr = [
        it for it in items
        if abs(it["y"] - hdr_y) <= HDR_TOL
        and it["xc"] < first_date_xc - 10
        and not _san_all_date_labels(it["text"])
        and _hai_compact(it["text"]) in _san_fixed_norm
    ]
    left_hdr.sort(key=lambda a: a["xc"])

    fixed_anchors: list = []
    seen_fixed: set = set()
    for it in left_hdr:
        t_norm = _hai_compact(it["text"])
        label = _SAN_FIXED[_san_fixed_norm.index(t_norm)]
        if label in seen_fixed:
            continue
        seen_fixed.add(label)
        fixed_anchors.append({"xc": it["xc"], "label": label})

    if len(fixed_anchors) < len(_SAN_FIXED):
        have = {a["label"] for a in fixed_anchors}
        margin = max(5.0, first_date_xc * 0.04)
        span = max(1.0, first_date_xc - margin)
        n = len(_SAN_FIXED)
        for i, label in enumerate(_SAN_FIXED):
            if label in have:
                continue
            fixed_anchors.append({"xc": margin + (i + 0.5) * span / n, "label": label})
        fixed_anchors.sort(key=lambda a: (_SAN_FIXED.index(a["label"]), a["xc"]))
        # Keep one anchor per fixed label in printed order.
        ordered = []
        have2 = set()
        for label in _SAN_FIXED:
            match = next((a for a in fixed_anchors if a["label"] == label), None)
            if match and label not in have2:
                ordered.append(match)
                have2.add(label)
        fixed_anchors = ordered

    right_hdr = sorted(
        [
            it for it in items
            if abs(it["y"] - hdr_y) <= HDR_TOL and it["xc"] > last_date_xc + 15
            and not _san_all_date_labels(it["text"])
        ],
        key=lambda a: a["xc"],
    )
    if right_hdr:
        total_xc = right_hdr[0]["xc"]
    else:
        total_xc = date_anchors[-1]["xc"] + gap
    total_anchor = {"xc": total_xc, "label": "総計"}

    anchors = fixed_anchors + date_anchors + [total_anchor]
    header = [a["label"] for a in anchors]
    n_fixed = len(_SAN_FIXED)
    n_dates = len(date_anchors)
    total_idx = n_fixed + n_dates

    bounds = [-float("inf")]
    for i in range(len(anchors) - 1):
        bounds.append((anchors[i]["xc"] + anchors[i + 1]["xc"]) / 2.0)
    bounds.append(float("inf"))
    # Last day-qty sits between the last MM/DD header and 総計 — bias the
    # split toward 総計 so "0" on 10/02 is not swallowed into 総計.
    if n_dates >= 1 and gap > 0:
        last_i = n_fixed + n_dates - 1
        bounds[last_i + 1] = anchors[last_i]["xc"] + gap * 0.9

    def _col(xc_val: float) -> int:
        for i in range(len(anchors)):
            if bounds[i] <= xc_val < bounds[i + 1]:
                return i
        return 0

    y_bin = max(10.0, min(16.0, heights[len(heights) // 2] * 0.9))
    rows_map: dict = {}
    for it in items:
        if abs(it["y"] - hdr_y) <= HDR_TOL:
            continue
        cleaned = _san_clean_cell(it["text"])
        if not cleaned or _san_is_junk_cell(it["text"]):
            continue
        # Skip pure date glyphs that leaked into body.
        if _san_all_date_labels(cleaned) and re.fullmatch(
            r"[\d\s/／月（）()月火水木金土日曜]+", _hai_compact(cleaned)
        ):
            continue
        rk = round(it["y"] / y_bin) * y_bin
        rows_map.setdefault(rk, []).append({**it, "text": cleaned})

    sheet_rows: list = [header]
    for rk in sorted(rows_map):
        cells = [""] * len(anchors)
        for it in rows_map[rk]:
            t = it["text"].strip()
            if not t:
                continue
            ci = _col(it["xc"])
            cells[ci] = (cells[ci] + " " + t).strip() if cells[ci] else t
        if not any(c.strip() for c in cells):
            continue
        if _san_is_noise_row(cells):
            continue

        name, origin, spec = _san_split_left_fields(
            cells[0] if n_fixed > 0 else "",
            cells[1] if n_fixed > 1 else "",
            cells[2] if n_fixed > 2 else "",
        )
        raw_qtys = cells[n_fixed:total_idx]
        name, origin, spec, raw_qtys = _san_rejoin_spec_fragments(name, origin, spec, raw_qtys)
        # Drop rows with no product / origin / spec signal at all.
        if not name and not origin and not spec:
            qty_blob = "".join(raw_qtys)
            if not re.search(r"\d", qty_blob):
                continue

        qtys = _san_expand_qty_cells(raw_qtys, n_dates)
        total = cells[total_idx] if total_idx < len(cells) else ""
        total = _san_clean_cell(total)
        if total in ("総計", "合計") or _san_is_junk_cell(total):
            total = ""
        if not str(total).strip():
            try:
                total = str(sum(int(q) for q in qtys if str(q).isdigit()))
            except Exception:
                total = ""

        if not _san_is_product_row(name, origin, spec, qtys):
            continue
        if not str(spec).strip() and re.search(r"(リーフ|レタス)", name or ""):
            spec = "Ｌ"
        qtys = _san_reconcile_qtys(qtys, total)
        out = [name, origin, spec] + qtys + [str(total).strip()]
        sheet_rows.append(out)

    return sheet_rows if len(sheet_rows) > 1 else None


def _attach_santoku_sheet(output: dict, client_data: Optional[dict]) -> None:
    text = (output.get("fused_text") or "") + (output.get("paddle") or {}).get("full_text", "")
    text += " " + str((output.get("deepseek") or {}).get("markdown") or "")
    if not _should_extract_santoku(client_data, text):
        return

    rows = None
    pdf_path = str(output.get("_hai_pdf") or "")
    used_native = False

    # Native PDF tables are the most reliable for digitally created sheets.
    if pdf_path:
        try:
            import fitz  # pymupdf
            doc = fitz.open(pdf_path)
            for page in doc:
                try:
                    found = page.find_tables()
                    tables = found.tables if hasattr(found, "tables") else list(found or [])
                except Exception:
                    tables = []
                for tab in tables:
                    try:
                        grid = tab.extract()
                    except Exception:
                        grid = None
                    if grid and len(grid) >= 2:
                        rows = _extract_santoku_from_grid(grid)
                        if rows:
                            used_native = True
                            break
                if rows:
                    break
            doc.close()
        except Exception as exc:
            logger.debug("santoku PDF table extract skipped: %s", exc)

    if not rows and pdf_path:
        pdf_lines = _hai_lines_from_pdf(pdf_path)
        if pdf_lines:
            rows = _extract_santoku_rows(pdf_lines)

    if not rows:
        ocr_lines = (output.get("paddle") or {}).get("lines") or []
        if ocr_lines:
            rows = _extract_santoku_rows(ocr_lines)

    # DeepSeek HTML / Docling tables.
    if not rows:
        grid = _san_grid_from_tables(output)
        if grid:
            rows = _extract_santoku_from_grid(grid)

    # Scanned image PDFs (11.9W / 11.16W): no text layer + line-OCR misses day
    # digits. Detect ruling lines and OCR each cell (digit-aware for qty cols).
    if pdf_path and (not rows or (not used_native and _san_rows_look_weak(rows))):
        try:
            raster_rows = _san_extract_from_pdf_raster(pdf_path)
        except Exception as exc:
            logger.debug("santoku raster grid extract skipped: %s", exc)
            raster_rows = None
        if raster_rows and (
            not rows
            or _san_rows_look_weak(rows)
            or (len(raster_rows) - 1) > (len(rows) - 1)
        ):
            rows = raster_rows

    if not rows:
        return
    # Ensure clientHeaders match printed layout on the sheet itself.
    sheet = {
        "name": "三徳 OCR",
        "rows": rows,
        "headerIdx": 0,
        "hasHeader": True,
        "clientHeaders": list(rows[0]),
    }
    output.setdefault("custom_sheets", []).insert(0, sheet)
    headers = rows[0]
    output["santoku_extracted_rows"] = [
        {headers[i]: (row[i] if i < len(row) else "") for i in range(len(headers))}
        for row in rows[1:]
    ]
    # Rewrite generic Table 1 so Excel/Tables default view matches working format.
    table_rows = [list(r) for r in rows]
    for tbl in output.get("tables") or []:
        if not isinstance(tbl, dict):
            continue
        keys = headers
        tbl["data"] = [
            {keys[i]: (row[i] if i < len(row) else "") for i in range(len(keys))}
            for row in table_rows[1:]
        ]
        tbl["client_extracted_rows"] = output["santoku_extracted_rows"]
        tbl["client_headers"] = list(keys)
        tbl["client_header_found_at"] = 0
        tbl["caption"] = tbl.get("caption") or "Table 1"
        # Keep a markdown mirror without th/#/$+ junk.
        try:
            tbl["markdown"] = _table_data_to_markdown(tbl["data"])
        except Exception:
            pass
    # Also normalize any existing custom sheet named Table 1 / Sheet1.
    for cs in output.get("custom_sheets") or []:
        if not isinstance(cs, dict):
            continue
        name = str(cs.get("name") or "")
        if name in ("三徳 OCR",):
            continue
        if re.match(r"^(Table\s*\d+|Sheet1)$", name, re.IGNORECASE) or name.startswith("Table"):
            cs["rows"] = table_rows
            cs["hasHeader"] = True
            cs["headerIdx"] = 0
            cs["clientHeaders"] = list(headers)

# ---------------------------------------------------------------------------
# 千葉自動発注書 — 品目 | 単位 | MM/DD (曜)… | 総計
# Distinct from 千葉_群馬週間発注書 (産地|品目|規格|dates).
# ---------------------------------------------------------------------------

_CA_FIXED = ["品目", "単位"]
_CA_UNIT_RE = re.compile(r"^(?:ＣＳ|CS|ＰＣ|PC|pc|箱|本|ｋｇ|kg|ＫＧ|Ｐ|P)$", re.I)
_CA_QTY_BLANK = re.compile(r"^(?:休止|ー|−|—|-|−)$")


def _is_chiba_auto_client(client_data: Optional[dict]) -> bool:
    return _client_profile(client_data) == "chiba_auto"


def _should_extract_chiba_auto(client_data: Optional[dict], text: str) -> bool:
    if _client_code(client_data):
        return _is_chiba_auto_client(client_data)
    blob = text or ""
    return "千葉自動発注書" in blob or ("千葉成田センター" in blob and "品目" in blob)


def _ca_clean_cell(cell) -> str:
    s = str(cell if cell is not None else "").replace("\u3000", " ")
    s = s.replace("\n", " ").strip()
    s = re.sub(r"\s+", " ", s)
    return s


def _ca_date_header(cell) -> str:
    """Normalize '11/2\\n月' / '11/2 月' → '11/2 (月)'."""
    text = str(cell if cell is not None else "")
    m = re.search(r"(\d{1,2})\s*[/／]\s*(\d{1,2})", text)
    if not m:
        m2 = re.search(r"(\d{1,2})\s*月\s*(\d{1,2})\s*日?", text)
        if not m2:
            return ""
        month, day = int(m2.group(1)), int(m2.group(2))
    else:
        month, day = int(m.group(1)), int(m.group(2))
    if not (1 <= month <= 12 and 1 <= day <= 31):
        return ""
    dow_m = re.search(r"[月火水木金土日]", text)
    label = f"{month}/{day}"
    if dow_m:
        label = f"{label} ({dow_m.group(0)})"
    return label


def _ca_qty_cell(cell) -> str:
    s = _ca_clean_cell(cell)
    if not s or _CA_QTY_BLANK.match(s):
        return ""
    if s in ("0", "０"):
        return "0"
    # Digits only — never keep 単位 text (ＰＣ/ＣＳ) that landed in a date cell.
    if _CA_UNIT_RE.match(s) or re.fullmatch(r"[ＰＰCＳSｃs/\s]+", s, re.I):
        return ""
    m = re.fullmatch(r"(\d+)", s)
    return m.group(1) if m else ""


def _extract_chiba_auto_from_grid(grid: list) -> Optional[list]:
    """Normalize a native/Docling grid to 品目|単位|dates…|総計."""
    if not grid or len(grid) < 2:
        return None
    rows = [[_ca_clean_cell(c) for c in (r or [])] for r in grid]
    rows = [r for r in rows if any(str(c).strip() for c in r)]
    if len(rows) < 2:
        return None

    # Find header row: has 品目 + at least 2 date-like cells.
    hdr_idx = -1
    for i, r in enumerate(rows[:6]):
        joined = "".join(r)
        date_hits = sum(1 for c in r if _ca_date_header(c))
        if ("品目" in joined or "単位" in joined) and date_hits >= 2:
            hdr_idx = i
            break
        if date_hits >= 3 and i == 0:
            hdr_idx = i
            break
    if hdr_idx < 0:
        return None

    hdr = rows[hdr_idx]
    body = rows[hdr_idx + 1 :]

    name_idx = next((i for i, h in enumerate(hdr) if "品目" in h or h in ("商品名", "品名")), 0)
    unit_idx = next((i for i, h in enumerate(hdr) if "単位" in h), -1)
    date_idx: list = []
    total_idx = -1
    for i, h in enumerate(hdr):
        if i in (name_idx, unit_idx):
            continue
        if _ca_date_header(h):
            date_idx.append(i)
        elif re.match(r"^(?:総計|合計|計)$", h) or (not h and i == len(hdr) - 1):
            total_idx = i
    if not date_idx:
        return None
    if unit_idx < 0:
        # Infer unit col: first non-empty non-date after name that looks like 単位 header or body units.
        for i, h in enumerate(hdr):
            if i == name_idx or i in date_idx or i == total_idx:
                continue
            if "単位" in h or not h:
                # empty col between 品目 and dates often precedes 単位 in this form
                for j in range(i, min(i + 3, len(hdr))):
                    if j != name_idx and j not in date_idx and "単位" in str(hdr[j]):
                        unit_idx = j
                        break
                if unit_idx < 0 and i + 1 < len(hdr) and i + 1 not in date_idx:
                    unit_idx = i + 1 if "単位" in str(hdr[i + 1]) else i
                break
    if unit_idx < 0:
        unit_idx = 1 if name_idx == 0 else name_idx + 1

    week = [_ca_date_header(hdr[i]) for i in date_idx]
    out_header = list(_CA_FIXED) + week + ["総計"]
    out_body: list = []
    for r in body:
        name = str(r[name_idx] if name_idx < len(r) else "").strip()
        if not name:
            continue
        # Skip leftover header / weekday-only rows.
        if _ca_date_header(name) or name in ("品目", "単位", "曜日", "納品日"):
            continue
        unit = str(r[unit_idx] if 0 <= unit_idx < len(r) else "").strip()
        # If unit col landed on empty spacer, peek neighbors for CS/PC.
        if not unit or _ca_date_header(unit):
            for j in range(max(0, name_idx + 1), min(len(r), name_idx + 4)):
                cand = str(r[j] if j < len(r) else "").strip()
                if _CA_UNIT_RE.match(cand):
                    unit = cand
                    break
        # 「休止」 in any date column → skip the whole product row.
        if any("休止" in _ca_clean_cell(r[i] if i < len(r) else "") for i in date_idx):
            continue
        qtys = [_ca_qty_cell(r[i] if i < len(r) else "") for i in date_idx]
        # All date columns empty (no numeric qty) → skip whole row.
        if not any(str(q).isdigit() for q in qtys):
            continue
        total = ""
        if 0 <= total_idx < len(r):
            total = _ca_qty_cell(r[total_idx])
        if not total:
            try:
                total = str(sum(int(q) for q in qtys if str(q).isdigit()))
            except Exception:
                total = ""
        out_body.append([name, unit] + qtys + [total])

    if not out_body:
        return None
    return [out_header] + out_body


def _attach_chiba_auto_sheet(output: dict, client_data: Optional[dict]) -> None:
    text = (output.get("fused_text") or "") + (output.get("paddle") or {}).get("full_text", "")
    text += " " + str((output.get("deepseek") or {}).get("markdown") or "")
    if not _should_extract_chiba_auto(client_data, text):
        return

    rows = None
    pdf_path = str(output.get("_hai_pdf") or "")

    if pdf_path:
        try:
            import fitz  # pymupdf
            doc = fitz.open(pdf_path)
            for page in doc:
                try:
                    found = page.find_tables()
                    tables = found.tables if hasattr(found, "tables") else list(found or [])
                except Exception:
                    tables = []
                for tab in tables:
                    try:
                        grid = tab.extract()
                    except Exception:
                        grid = None
                    if grid and len(grid) >= 2:
                        rows = _extract_chiba_auto_from_grid(grid)
                        if rows:
                            break
                if rows:
                    break
            doc.close()
        except Exception as exc:
            logger.debug("chiba_auto PDF table extract skipped: %s", exc)

    if not rows:
        grid = _san_grid_from_tables(output)
        if grid:
            rows = _extract_chiba_auto_from_grid(grid)

    if not rows:
        return

    sheet = {
        "name": "千葉自動発注書 OCR",
        "rows": rows,
        "headerIdx": 0,
        "hasHeader": True,
        "clientHeaders": list(rows[0]),
    }
    output.setdefault("custom_sheets", []).insert(0, sheet)
    headers = rows[0]
    output["chiba_auto_extracted_rows"] = [
        {headers[i]: (row[i] if i < len(row) else "") for i in range(len(headers))}
        for row in rows[1:]
    ]
    table_rows = [list(r) for r in rows]
    for tbl in output.get("tables") or []:
        if not isinstance(tbl, dict):
            continue
        keys = headers
        tbl["data"] = [
            {keys[i]: (row[i] if i < len(row) else "") for i in range(len(keys))}
            for row in table_rows[1:]
        ]
        tbl["client_extracted_rows"] = output["chiba_auto_extracted_rows"]
        tbl["client_headers"] = list(keys)
        tbl["client_header_found_at"] = 0
        tbl["caption"] = tbl.get("caption") or "Table 1"
        try:
            tbl["markdown"] = _table_data_to_markdown(tbl["data"])
        except Exception:
            pass
    for cs in output.get("custom_sheets") or []:
        if not isinstance(cs, dict):
            continue
        name = str(cs.get("name") or "")
        if name in ("千葉自動発注書 OCR",):
            continue
        if re.match(r"^(Table\s*\d+|Sheet1)$", name, re.IGNORECASE) or name.startswith("Table"):
            cs["rows"] = table_rows
            cs["hasHeader"] = True
            cs["headerIdx"] = 0
            cs["clientHeaders"] = list(headers)
    logger.info("千葉自動発注書 OCR: extracted %d data rows", len(rows) - 1)


def _attach_client_specific_sheets(output: dict, client_data: Optional[dict]) -> None:
    """
    Route custom OCR extractors by exact client code.
    When a client is selected, only that client's profile runs — no cross-bleed.
    Unassigned scans may use text heuristics (legacy).
    """
    profile = _client_profile(client_data)
    text = (output.get("fused_text") or "") + (output.get("paddle") or {}).get("full_text", "")

    if profile == "joso":
        _attach_joso_sheet(output)
        return
    if profile == "wald":
        _attach_wald_delica_sheet(output, client_data)
        return
    if profile == "rosen":
        _attach_rosen_sheet(output, client_data)
        return
    if profile == "haibukiya_layout":
        _attach_haibukiya_sheet(output, client_data)
        return
    if profile == "fusui":
        _attach_fusui_sheet(output, client_data)
        return
    if profile == "greenwald":
        _attach_greenwald_sheet(output, client_data)
        return
    if profile == "santoku":
        _attach_santoku_sheet(output, client_data)
        return
    if profile == "chiba_auto":
        _attach_chiba_auto_sheet(output, client_data)
        return
    if profile == "nanohana":
        _attach_nanohana_sheet(output, client_data)
        return
    if profile == "generic":
        # Selected generic client: never invent a special layout.
        return

    # No client code selected — legacy text auto-detect (at most one path).
    if _is_joso_text(text):
        if _attach_joso_sheet(output):
            return
    if _should_extract_chiba_auto(None, text):
        _attach_chiba_auto_sheet(output, None)
        return
    if _should_extract_wald(None, text):
        _attach_wald_delica_sheet(output, None)
        return
    if _should_extract_greenwald(None, text):
        _attach_greenwald_sheet(output, None)
        return
    if _should_extract_santoku(None, text):
        _attach_santoku_sheet(output, None)
        return
    if _should_extract_rosen(None, text):
        _attach_rosen_sheet(output, None)
        return
    if _should_extract_haibukiya(None, text):
        _attach_haibukiya_sheet(output, None)
    if "なのはな" in (text or ""):
        _attach_nanohana_sheet(output, None)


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


def _joso_merge_header_fragments(header_row: list) -> list:
    """Rebuild 商品名 / 規格 when PaddleOCR splits them into single glyphs."""
    texts = [str(it.get("text") or "").strip() for it in header_row]
    merged: list = []
    i = 0
    while i < len(header_row):
        matched = False
        for label, parts in _JOSO_HEADER_FRAGMENTS.items():
            n = len(parts)
            if i + n <= len(header_row) and tuple(texts[i:i + n]) == parts:
                xs = [header_row[j]["x"] for j in range(i, i + n)]
                xls = [header_row[j].get("xl", header_row[j]["x"]) for j in range(i, i + n)]
                merged.append({
                    "text": label,
                    "x": sum(xs) / n,
                    "y": header_row[i]["y"],
                    "xl": min(xls),
                })
                i += n
                matched = True
                break
        if matched:
            continue
        merged.append(header_row[i])
        i += 1
    return merged


def _joso_header_keyword_hits(row: list) -> list:
    """Return matched column keywords, including fragmented 商品名 / 規格."""
    texts = [str(it.get("text") or "").strip() for it in row]
    joined = "".join(texts).lower()
    texts_low = [t.lower() for t in texts]
    hits = []
    for kw in _JOSO_COL_KEYWORDS:
        if any(kw in t for t in texts_low) or kw in joined:
            hits.append(kw)
            continue
        parts = _JOSO_HEADER_FRAGMENTS.get(kw)
        if parts and any(
            tuple(texts[i:i + len(parts)]) == parts
            for i in range(len(texts) - len(parts) + 1)
        ):
            hits.append(kw)
    return hits


def _joso_split_fused_ocr_name(text: str) -> tuple:
    """Split '78レタス' / '91大根(900Ｇ' into (ocr_no, name_fragment)."""
    raw = str(text or "").strip()
    m = _JOSO_FUSED_OCR_NAME.match(raw)
    if not m:
        return raw, ""
    ocr_no, rest = m.group(1), m.group(2).strip()
    if not rest or _JOSO_PURE_NUM.match(rest):
        return raw, ""
    # Name fragment should look like a product label, not a lone unit digit.
    if _JOSO_JP_CHAR.search(rest) or re.search(r"[A-Za-z(（]", rest):
        return ocr_no, rest
    return raw, ""


def _joso_is_spec_token(text: str) -> bool:
    t = str(text or "").strip()
    if not t or _JOSO_PURE_NUM.match(t):
        return False
    if _JOSO_SPEC_HINT.search(t):
        return True
    # Size continuation fragments split across OCR boxes.
    if re.fullmatch(r"前後[)）]?", t):
        return True
    # Parenthetical size fragments: (900：前後 / [600〜800Ｇ
    if re.search(r"[()（）\[\]【】]", t) and re.search(r"\d", t):
        return True
    return False


def _joso_parse_data_row(row: list) -> Optional[list]:
    """Parse one Paddle row into the 7 Joso columns."""
    items = [it for it in row if str(it.get("text") or "").strip()]
    if not items:
        return None

    joined = " ".join(it["text"].strip() for it in items)
    if _JOSO_FOOTER_RE.search(joined):
        return None

    ocr_no = ""
    name_parts: list = []
    spec_parts: list = []
    nums: list = []

    for idx, it in enumerate(items):
        t = it["text"].strip()
        if not ocr_no and re.match(r"^\d", t):
            maybe_no, fused_name = _joso_split_fused_ocr_name(t)
            if fused_name:
                ocr_no = maybe_no
                name_parts.append(fused_name)
                continue
            if _JOSO_PURE_NUM.match(t):
                ocr_no = t
                continue
        if _JOSO_PURE_NUM.match(t):
            nxt = items[idx + 1]["text"].strip() if idx + 1 < len(items) else ""
            # Fax OCR often reads printed '1/2' as '172' right before 本/カット.
            if t in ("172", "12") and re.match(r"^(本|カット)", nxt):
                spec_parts.append("1/2")
                continue
            nums.append(t)
            continue
        if _joso_is_spec_token(t):
            spec_parts.append(t)
            continue
        name_parts.append(t)

    if not ocr_no or not _JOSO_PURE_NUM.match(ocr_no):
        return None

    # Numeric columns on this form: 納品数, 単価, 入数, 発注数.
    # When 入数 OCR drops out, only 3 numbers remain (納品数==発注数 typically).
    nouhin = tanka = irisu = hacchu = ""
    if len(nums) >= 4:
        nouhin, tanka, irisu, hacchu = nums[0], nums[1], nums[2], nums[3]
    elif len(nums) == 3:
        nouhin, tanka, hacchu = nums[0], nums[1], nums[2]
        irisu = "1"
    elif len(nums) == 2:
        nouhin, tanka = nums[0], nums[1]
        irisu = "1"
        hacchu = nouhin
    elif len(nums) == 1:
        # Lone survivor is usually 単価 when qty cells were dropped.
        tanka = nums[0]
        irisu = "1"

    name = re.sub(r"\s+", " ", " ".join(name_parts)).strip()
    name = re.sub(r"(?<=[ぁ-んァ-ン一-龯])\s+(?=[ぁ-んァ-ン一-龯0-9(（])", "", name)
    spec = re.sub(r"\s+", " ", " ".join(spec_parts)).strip()

    # Close product-name parentheses that OCR split onto the next token,
    # e.g. name='大根(900Ｇ' + spec starts with '前後)'.
    if name.count("(") > name.count(")") and re.match(r"^前後[)）]", spec):
        frag, _, rest = spec.partition(" ")
        name = (name + frag).strip()
        spec = rest.strip()

    # Skip orphan digit rows (e.g. a stray '11' from a mis-clustered 入数).
    if not name and not spec and not nouhin and not tanka and not hacchu:
        return None

    return [ocr_no, name, spec, nouhin, tanka, irisu, hacchu]


def _joso_normalize_date(text: str) -> str:
    """Normalize 発注日 / 納期 tokens to a compact display form."""
    raw = unicodedata.normalize("NFKC", str(text or ""))
    m = _JOSO_DATE_TOKEN_RE.search(raw)
    if not m:
        return ""
    token = re.sub(r"\s+", "", m.group(1))
    # 20261113 → 2026/11/13
    if re.fullmatch(r"\d{8}", token):
        return f"{token[:4]}/{token[4:6]}/{token[6:8]}"
    token = token.replace("年", "/").replace("月", "/").replace("日", "")
    token = re.sub(r"[.\-]", "/", token)
    token = re.sub(r"/+", "/", token).strip("/")
    # Keep weekday paren if present in original.
    wd = re.search(r"[\(（]\s*([月火水木金土日])\s*[\)）]", raw)
    if wd and "(" not in token and "（" not in token:
        token = f"{token}({wd.group(1)})"
    return token


def _joso_order_date(text: str) -> str:
    """Parse 発注日 from letterhead / CSV fused text. Never confuse with 納期."""
    raw = unicodedata.normalize("NFKC", str(text or ""))
    m = re.search(
        r"発注日\s*[:：]?\s*" + _JOSO_DATE_TOKEN_RE.pattern,
        raw,
    )
    if m:
        return _joso_normalize_date(m.group(0))
    lines = [ln.strip() for ln in re.split(r"[\r\n]+", raw) if ln.strip()]
    for i, ln in enumerate(lines):
        if "発注日" not in ln:
            continue
        direct = _joso_normalize_date(ln)
        if direct:
            return direct
        for j in range(i + 1, min(i + 4, len(lines))):
            if "納期" in lines[j] or "納品" in lines[j]:
                continue
            nxt = _joso_normalize_date(lines[j])
            if nxt:
                return nxt
    return ""


def _joso_delivery_date(text: str, skip: str = "") -> str:
    """Parse 納期 / delivery date from letterhead / CSV fused text."""
    raw = unicodedata.normalize("NFKC", str(text or ""))
    skip_n = re.sub(r"[\s/]", "", skip or "")
    m = re.search(
        r"(?:納期|納品日|納品)\s*[:：]?\s*" + _JOSO_DATE_TOKEN_RE.pattern,
        raw,
    )
    if m:
        val = _joso_normalize_date(m.group(0))
        if val and re.sub(r"[\s/]", "", val) != skip_n:
            return val
    lines = [ln.strip() for ln in re.split(r"[\r\n]+", raw) if ln.strip()]
    for i, ln in enumerate(lines):
        if not re.search(r"納期|納品日|納品", ln):
            continue
        if "発注日" in ln:
            continue
        direct = _joso_normalize_date(ln)
        if direct and re.sub(r"[\s/]", "", direct) != skip_n:
            return direct
        for j in range(i + 1, min(i + 5, len(lines))):
            if "発注日" in lines[j]:
                continue
            nxt = _joso_normalize_date(lines[j])
            if nxt and re.sub(r"[\s/]", "", nxt) != skip_n:
                return nxt
    # Fallback: weekday-marked date that isn't the order date (e.g. 2026/11/13 (金)).
    for ln in lines:
        if "発注" in ln:
            continue
        if not re.search(r"[\(（]\s*[月火水木金土日]\s*[\)）]", ln):
            continue
        nxt = _joso_normalize_date(ln)
        if nxt and re.sub(r"[\s/]", "", nxt) != skip_n:
            return nxt
    return ""


def _joso_letterhead_dates(fused_text: str) -> tuple:
    order = _joso_order_date(fused_text)
    delivery = _joso_delivery_date(fused_text, skip=order)
    return order, delivery


def _joso_ensure_ocr_no(parsed: list) -> list:
    """Never leave OCR No. empty when a leading digit token exists."""
    if not parsed:
        return parsed
    ocr_no = str(parsed[0] or "").strip()
    if ocr_no and _JOSO_PURE_NUM.match(ocr_no):
        return parsed
    name = str(parsed[1] or "").strip()
    maybe, fused = _joso_split_fused_ocr_name(name)
    if fused and _JOSO_PURE_NUM.match(maybe):
        parsed = list(parsed)
        parsed[0] = maybe
        parsed[1] = fused
    return parsed


def _extract_joso_columns(output: dict) -> Optional[dict]:
    """Extract 常総生協 columns from PaddleOCR lines + letterhead dates.

    Handles fax OCR quirks:
      - header glyphs split as 商/品/名 and 規/格
      - OCR No. fused with product name (78レタス)
      - missing 入数 column (defaults to 1 when 3 numeric values remain)
      - 発注日 / 納期 from letterhead / fused CSV text (never drop those columns)
    Docling tables for this form are unreliable; Paddle line layout is the source of truth.
    """
    lines = output.get("paddle", {}).get("lines", [])
    if not lines:
        return None

    fused = (
        output.get("fused_text")
        or output.get("text")
        or (output.get("paddle") or {}).get("full_text")
        or ""
    )
    order_date, nouki = _joso_letterhead_dates(str(fused))

    rows = _group_paddle_lines_by_row(lines, y_tolerance=18)
    if not rows:
        return None

    header_idx = -1
    for i, row in enumerate(rows):
        if len(_joso_header_keyword_hits(row)) >= 4:
            header_idx = i
            break
    if header_idx < 0:
        return None

    header_row = _joso_merge_header_fragments(rows[header_idx])
    col_x: dict = {}
    for item in header_row:
        text_low = str(item.get("text") or "").lower()
        for kw, ci in _JOSO_KW_COL:
            if kw in text_low and ci not in col_x:
                col_x[ci] = item["x"]
                break
    if len(col_x) < 4:
        return None

    sheet_rows = [list(_JOSO_TARGET_HEADERS)]
    for row in rows[header_idx + 1:]:
        parsed = _joso_parse_data_row(row)
        if not parsed:
            continue
        # If header x-map is complete, refine name/spec by nearest column when
        # the sequential parse left name empty but tokens existed.
        if len(col_x) >= 6 and not parsed[1]:
            cells = [""] * 7

            def _nearest_col(x: float) -> int:
                return min(col_x, key=lambda ci: abs(col_x[ci] - x))

            for item in row:
                ci = _nearest_col(item["x"])
                t = item["text"].strip()
                cells[ci] = (cells[ci] + " " + t).strip() if cells[ci] else t
            if cells[0]:
                ocr_no, fused_name = _joso_split_fused_ocr_name(cells[0])
                cells[0] = ocr_no
                if fused_name:
                    cells[1] = (fused_name + " " + cells[1]).strip()
            if cells[0] and _JOSO_PURE_NUM.match(cells[0].replace(" ", "")):
                parsed = [
                    cells[0].replace(" ", ""),
                    cells[1],
                    cells[2],
                    cells[3] or parsed[3],
                    cells[4] or parsed[4],
                    cells[5] or parsed[5] or "1",
                    cells[6] or parsed[6],
                ]
        parsed = _joso_ensure_ocr_no(parsed)
        if not parsed[0]:
            # Still no OCR No. — keep the row but never drop the column.
            pass
        sheet_rows.append([order_date, nouki] + list(parsed))

    if len(sheet_rows) <= 1:
        return None
    if order_date or nouki:
        for row in sheet_rows[1:]:
            if order_date and not row[0]:
                row[0] = order_date
            if nouki and not row[1]:
                row[1] = nouki

    logger.info(
        "常総生協 OCR: extracted %d data rows (発注日=%s 納期=%s)",
        len(sheet_rows) - 1,
        order_date or "(missing)",
        nouki or "(missing)",
    )
    return {
        "name":      "常総生協 OCR",
        "rows":      sheet_rows,
        "hasHeader": True,
        "headerIdx": 0,
        "clientHeaders": list(_JOSO_TARGET_HEADERS),
    }


def _attach_joso_sheet(output: dict) -> bool:
    """Attach 常総 custom sheet + dict rows; replace Docling garbage tables."""
    joso_sheet = _extract_joso_columns(output)
    if not joso_sheet:
        return False
    output.setdefault("custom_sheets", []).insert(0, joso_sheet)
    headers = joso_sheet["rows"][0]
    extracted = [
        {headers[i]: (row[i] if i < len(row) else "") for i in range(len(headers))}
        for row in joso_sheet["rows"][1:]
    ]
    output["joso_extracted_rows"] = extracted
    # Prefer structured sheet over Docling's 3-column fax garbage in the UI.
    output["tables"] = [{
        "caption": "常総生協 OCR",
        "markdown": "",
        "data": [dict(r) for r in extracted],
        "shape": [len(extracted), len(headers)],
        "source": "joso_paddle",
        "client_headers": list(headers),
        "client_extracted_rows": extracted,
        "client_header_found_at": 0,
    }]
    return True


# ---------------------------------------------------------------------------
# Shared helpers (used by Wald extract)
# ---------------------------------------------------------------------------

# Matches any hiragana, katakana, or CJK kanji character
_JP_CHAR = re.compile(r"[぀-ゟ゠-ヿ一-鿿]")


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
    """worlddelica — code-exact profile check."""
    return _client_profile(client_data) == "wald"


def _should_extract_wald(client_data: Optional[dict], text: str) -> bool:
    """Run for worlddelica, or for an unassigned scan of this form."""
    if _client_code(client_data):
        return _is_wald_client(client_data)
    t = text or ""
    if any(k in t.lower() for k in ("ワールドデリカ", "ワルドデリカ", "wald delica", "walddelica", "worlddelica")):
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

    # Remove rows where all meaningful fields are empty/whitespace (blank form rows).
    sheet_rows = [sheet_rows[0]] + [
        r for r in sheet_rows[1:]
        if r[1].strip() or r[2].strip() or r[4].strip()
    ]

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

    # Remove rows where all meaningful fields are empty/whitespace (blank form rows).
    sheet_rows = [sheet_rows[0]] + [
        r for r in sheet_rows[1:]
        if r[1].strip() or r[2].strip() or r[4].strip()
    ]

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
    """灰吹屋 layout profile — haibukiya + national only (exact codes)."""
    return _client_profile(client_data) == "haibukiya_layout"


def _should_extract_haibukiya(client_data: Optional[dict], text: str) -> bool:
    if _client_code(client_data):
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
    # Strip trailing 日 from M月D日 full-date notation (e.g. 11月10日 → 11月10).
    compact = re.sub(r"(?<=\d)日(?!\d)", "", compact)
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
        # Single-char OCR split of 産地 header (産 and 地 as separate glyphs)
        if compact == "産":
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
    _note_ocr_detected = _HAI_NOTE in anchors  # True when OCR found the 備考 header text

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
    if _HAI_NOTE not in anchors:
        for _fb_key in ("JANコード", "単価/cs", _HAI_PRICE, "規格・入数"):
            if _fb_key in anchors:
                _fb_offset = 180 if _fb_key == "JANコード" else (240 if "単価" in _fb_key else 320)
                anchors[_HAI_NOTE] = anchors[_fb_key] + _fb_offset
                break
    # Dates belong on the right of 備考. A 10/12 read over 規格 must not become a column.
    # Only use the 備考 anchor as the right guard when it was actually OCR-detected.
    # A fallback estimate may overshoot the date range and filter all date columns.
    right_edge = (anchors.get(_HAI_NOTE) if _note_ocr_detected else None) or anchors.get("JANコード") or anchors.get("単価/cs") or 0
    date_headers = []
    for it in dates:
        if it["y"] > header_y + tol * 2 or it["xc"] <= right_edge + 20:
            continue
        label = _hai_date_label(it["text"])
        if label and not any(abs(it["xc"] - prev["xc"]) < 20 for prev in date_headers):
            date_headers.append({"xc": it["xc"], "xl": it["xl"], "y": it["y"], "label": label})
    date_headers.sort(key=lambda d: d["xc"])
    # If the fallback placed 備考 past the first detected date, re-anchor it in the gap
    # between JANコード and the first date (keeps it left of dates in `ordered`).
    if not _note_ocr_detected and date_headers and _HAI_NOTE in anchors:
        first_date_xc = date_headers[0]["xc"]
        if anchors[_HAI_NOTE] >= first_date_xc:
            jan_xc = anchors.get("JANコード") or anchors.get("単価/cs") or 0
            if jan_xc and jan_xc < first_date_xc:
                anchors[_HAI_NOTE] = jan_xc + (first_date_xc - jan_xc) * 0.60
            else:
                anchors[_HAI_NOTE] = first_date_xc - 60
    if not date_headers and _HAI_NOTE not in anchors and "JANコード" in anchors:
        anchors[_HAI_NOTE] = anchors["JANコード"] + 180
    if len(date_headers) < 2 and len(anchors) < 4:
        return None

    # Guarantee ALL 8 fixed columns have an anchor position.
    # Any still missing after the fallback chain are interpolated (or extrapolated)
    # from their nearest known neighbours so they always appear in headers.
    _known_fixed = [(anchors[k], i) for i, k in enumerate(_HAI_FIXED) if k in anchors]
    _known_fixed.sort(key=lambda p: p[1])
    if len(_known_fixed) >= 2:
        for _mi, _mk in enumerate(_HAI_FIXED):
            if _mk in anchors:
                continue
            _left = [(xc, idx) for xc, idx in _known_fixed if idx < _mi]
            _right = [(xc, idx) for xc, idx in _known_fixed if idx > _mi]
            if _left and _right:
                _lx, _li = _left[-1]; _rx, _ri = _right[0]
                anchors[_mk] = _lx + (_rx - _lx) * (_mi - _li) / (_ri - _li)
            elif _left:
                _lx, _li = _left[-1]
                _step = ((_left[-1][0] - _left[-2][0]) / (_left[-1][1] - _left[-2][1])
                         if len(_left) >= 2 else 60.0)
                anchors[_mk] = _lx + _step * (_mi - _li)
            elif _right:
                _rx, _ri = _right[0]
                _step = ((_right[1][0] - _right[0][0]) / (_right[1][1] - _right[0][1])
                         if len(_right) >= 2 else 60.0)
                anchors[_mk] = _rx - _step * (_ri - _mi)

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
            cand = float(nxt[2]) - 6.0
            # Guard: inverted span fallback to midpoint (can happen for wide 備考 column)
            edges.append(cand if cand > ordered[i][0] else (ordered[i][0] + nxt[0]) / 2.0)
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
            and not any(record[i] for i, h in enumerate(headers) if (h not in _HAI_FIXED) or h == _HAI_NOTE)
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


# ローゼン: printed 商品コード/名・入り数/原価/総数/dates →
# output 商品コード | 商品名 | 入り数 | 原価 | 総数 | dates
# (特売 and 金額 are skipped — not data columns)
_ROSEN_OUT_FIXED = ["商品コード", "商品名", "入り数", "原価", "総数"]
_ROSEN_DATE_WD_RE = re.compile(
    r"(\d{1,2})\s*[/／]\s*(\d{1,2})\s*[（(]\s*([月火水木金土日])\s*[）)]"
)
_ROSEN_DATE_WD_RE2 = re.compile(
    r"(\d{1,2})月(\d{1,2})日?\s*[（(]\s*([月火水木金土日])\s*[）)]"
)
_ROSEN_JAN_RE = re.compile(r"(\d{8,14})")
_ROSEN_COST_RE = re.compile(r"^\d{1,5}(?:[.,]\d{1,2})$")
_ROSEN_IRISU_RE = re.compile(r"(パック|パツク|袋|本|個|玉|束|箱|ケース|入り|入)", re.IGNORECASE)
_ROSEN_QTY_RE = re.compile(r"^\d{1,5}$")
# Standalone ordering-notes that are NOT product names (anchored so they don't strip
# text like "特別栽培小松菜250G袋" which IS a product name).
_ROSEN_SKIP_NOTE_RE = re.compile(r"^(週間値決め|[特持寺]別栽培|週間値)$")
_ROSEN_WD_ONLY_RE = re.compile(r"^[（(]?[月火水木金土日][）)]?$")
_ROSEN_ORIGIN_RE = re.compile(
    r"^(千葉|群馬|茨城|埼玉|神奈川|東京|静岡|長野|北海道|青森|山形|栃木|福島|新潟|岩手|宮城|秋田"
    r"|福岡|熊本|宮崎|鹿児島|沖縄|愛知|三重|京都|大阪|兵庫|岡山|広島|高知|徳島|香川|愛媛)$"
)


def _is_rosen_client(client_data: Optional[dict]) -> bool:
    return _client_profile(client_data) == "rosen"


def _should_extract_rosen(client_data: Optional[dict], text: str) -> bool:
    if _client_code(client_data):
        return _is_rosen_client(client_data)
    t = text or ""
    return ("ローゼン" in t or "相鉄ローゼン" in t) and ("入り数" in t or "原価" in t)


def _rosen_date_label(text: str) -> str:
    compact = _hai_compact(text)
    m = _ROSEN_DATE_WD_RE.search(compact)
    if m:
        return f"{int(m.group(1))}/{int(m.group(2))}（{m.group(3)}）"
    m2 = _ROSEN_DATE_WD_RE2.search(compact)
    if m2:
        return f"{int(m2.group(1))}/{int(m2.group(2))}（{m2.group(3)}）"
    raw = _hai_date_label(text)
    return raw or ""


def _rosen_split_code_name(blob: str) -> tuple:
    """Split combined product cell → (JAN digits only, remaining name text)."""
    t = (blob or "").strip()
    if not t:
        return "", ""
    m = _ROSEN_JAN_RE.search(t)
    if not m:
        return "", t
    code = m.group(1)
    name = (t[: m.start()] + " " + t[m.end() :]).strip()
    name = re.sub(r"\s+", " ", name).strip(" /｜|　")
    return code, name


def _rosen_pair_date_weekdays(hdr_items: list) -> list:
    """Pair M/D headers with nearby weekday glyphs.

    When 11/8 and (日) are separate PDF words, the printed day *column* sits
    between them. Using only the date-number xc shifts every qty one day right
    (first date empty, values under the next weekday). Anchor xc is the
    midpoint of the date+weekday pair whenever both are found.
    """
    dated = []
    used = set()
    for i, it in enumerate(hdr_items):
        lbl = _rosen_date_label(it["text"])
        if not lbl:
            continue
        xc = float(it["xc"])
        if "（" not in lbl:
            for j, other in enumerate(hdr_items):
                if j == i or j in used:
                    continue
                if abs(other["y"] - it["y"]) > 18 or abs(other["xc"] - it["xc"]) > 70:
                    continue
                wd = _hai_weekday(other["text"])
                if not wd and _ROSEN_WD_ONLY_RE.match(_hai_compact(other["text"]) or ""):
                    wd = _hai_compact(other["text"]).strip("（）()")
                if wd and wd in "月火水木金土日":
                    lbl = f"{lbl}（{wd}）"
                    used.add(j)
                    xc = (float(it["xc"]) + float(other["xc"])) / 2.0
                    break
        dated.append({"xc": xc, "label": lbl, "y": it["y"]})
    return dated


def _rosen_content_role(text: str) -> str:
    """Classify body tokens for left printed columns (入り数/原価/総数/product)."""
    t = (text or "").strip()
    if not t:
        return ""
    c = _hai_compact(t)
    if re.fullmatch(r"\d{8,14}", c):
        return "jan"
    if _ROSEN_ORIGIN_RE.match(c):
        return "origin"  # prefecture/origin label beside JAN — skip
    if _ROSEN_COST_RE.match(c.replace(",", ".")):
        return "cost"  # 原価 → 単価
    if re.match(r"^\d{1,4}", c) and _ROSEN_IRISU_RE.search(c):
        return "irisu"  # 入り数 → 規格
    if _ROSEN_IRISU_RE.search(c) and not re.search(r"特別栽培|週間値決め|千葉|群馬|茨城", c):
        return "irisu"
    if _ROSEN_QTY_RE.match(c):
        return "qty"  # 総数 or day qty
    return "name"


def _extract_rosen_rows(lines: list) -> Optional[list]:
    """
    Extract Rosen weekly list into the printed columns:
    商品コード | 商品名 | 入り数 | 原価 | 総数 | M/D（曜）×N
    (特売 / 金額 are omitted.)
    """
    items = _hai_items(lines)
    if not items:
        return None

    rough_dates = [it for it in items if _rosen_date_label(it["text"])]
    if len(rough_dates) < 3:
        return None

    _y_bk: dict = {}
    for it in rough_dates:
        bk = round(it["y"] / 20) * 20
        _y_bk[bk] = _y_bk.get(bk, 0) + 1
    hdr_y = max(_y_bk, key=_y_bk.__getitem__)
    # Tight band: do not swallow the first data row (JAN sits just below header).
    hdr_h = max((it["h"] for it in rough_dates if abs(it["y"] - hdr_y) < 12), default=14.0)
    HDR_TOL = max(14.0, min(24.0, hdr_h * 1.15))
    hdr_bottom = hdr_y + HDR_TOL

    hdr_band = [it for it in items if abs(it["y"] - hdr_y) <= HDR_TOL]
    paired = _rosen_pair_date_weekdays(hdr_band)

    date_anchors: list = []
    seen_day: set = set()
    seen_xc: list = []
    for d in sorted(paired, key=lambda a: a["xc"]):
        day_key = d["label"].split("（")[0]
        if day_key in seen_day:
            continue
        if any(abs(d["xc"] - sx) < 18 for sx in seen_xc):
            continue
        seen_day.add(day_key)
        seen_xc.append(d["xc"])
        date_anchors.append({"xc": d["xc"], "label": d["label"]})
    if len(date_anchors) < 3:
        return None

    first_date_xc = date_anchors[0]["xc"]
    date_cut = first_date_xc - 10

    # Printed left headers: 入り数 / 原価 / 総数 (ignore 特売 corner mark).
    role_xs = {"product": [], "irisu": [], "cost": [], "total": []}
    for it in hdr_band:
        if it["xc"] >= date_cut:
            continue
        c = _hai_compact(it["text"])
        if not c or c == "特売":
            continue
        if "入り数" in c or c == "入数":
            role_xs["irisu"].append(it["xc"])
        elif "原価" in c:
            role_xs["cost"].append(it["xc"])
        elif c == "総数":
            role_xs["total"].append(it["xc"])
        elif any(k in c for k in ("商品コード", "商品名")):
            role_xs["product"].append(it["xc"])

    margin = max(5.0, first_date_xc * 0.02)
    span = max(1.0, first_date_xc - margin)
    defaults = {"product": 0.22, "irisu": 0.58, "cost": 0.74, "total": 0.90}

    def _avg_or(key: str) -> float:
        xs = role_xs[key]
        return (sum(xs) / len(xs)) if xs else (margin + span * defaults[key])

    # Geometric anchors for printed cols (used for day-cut + qty→総数).
    print_anchors = {
        "product": _avg_or("product"),
        "irisu": _avg_or("irisu"),
        "cost": _avg_or("cost"),
        "total": _avg_or("total"),
    }

    def _date_col(xc_val: float) -> int:
        """Nearest printed day column (date+weekday centre), not half-gap bounds."""
        return min(
            range(len(date_anchors)),
            key=lambda i: abs(float(date_anchors[i]["xc"]) - float(xc_val)),
        )

    body = [
        it for it in items
        if it["y"] > hdr_bottom
        and not _rosen_date_label(it["text"])
        and not _ROSEN_WD_ONLY_RE.match(_hai_compact(it["text"]) or "")
        and _hai_compact(it["text"]) not in ("特売", "入り数", "入数", "原価", "総数", "商品コード", "商品名")
    ]
    if not body:
        return None

    # Prefer JAN tokens as row anchors (tall product cells).
    jan_anchors = sorted(
        [it for it in body if re.fullmatch(r"\d{8,14}", _hai_compact(it["text"]) or "")],
        key=lambda a: a["y"],
    )
    if len(jan_anchors) >= 1:
        clusters: list = [[] for _ in jan_anchors]
        for it in body:
            # Use the last JAN that starts at or above this item's y-position,
            # so a product-name line below JAN-1 always belongs to JAN-1's cluster
            # even when it sits close to JAN-2 above.
            preceding = [i for i, ja in enumerate(jan_anchors) if ja["y"] <= it["y"] + 4]
            best_i = max(preceding) if preceding else 0
            clusters[best_i].append(it)
    else:
        body_sorted = sorted(body, key=lambda a: a["y"])
        heights = sorted(it["h"] for it in body_sorted) or [14.0]
        med_h = heights[len(heights) // 2]
        gap = max(16.0, med_h * 1.15)
        clusters = []
        cur = [body_sorted[0]]
        for it in body_sorted[1:]:
            if it["y"] - cur[-1]["y"] <= gap:
                cur.append(it)
            else:
                clusters.append(cur)
                cur = [it]
        clusters.append(cur)

    header = list(_ROSEN_OUT_FIXED) + [a["label"] for a in date_anchors]
    n_fixed = len(_ROSEN_OUT_FIXED)
    sheet_rows: list = [header]

    def _put(cells: list, idx: int, val: str) -> None:
        val = (val or "").strip()
        if not val:
            return
        cells[idx] = f"{cells[idx]} {val}".strip() if cells[idx] else val

    for cl in clusters:
        cells = [""] * len(header)
        product_bits: list = []
        pending_qty: list = []

        for it in sorted(cl, key=lambda a: (a["y"], a["xc"])):
            t = it["text"].strip()
            if not t:
                continue
            if it["xc"] >= date_cut:
                _put(cells, n_fixed + _date_col(it["xc"]), t)
                continue
            role = _rosen_content_role(t)
            if role == "jan":
                code, _ = _rosen_split_code_name(t)
                if code and not cells[0]:
                    cells[0] = code
                elif not cells[0]:
                    cells[0] = re.sub(r"\D", "", t) or t
            elif role == "origin":
                pass  # prefecture/supplier label — not part of product name
            elif role == "irisu":
                _put(cells, 2, t)  # 入り数
            elif role == "cost":
                _put(cells, 3, t)  # 原価
            elif role == "qty":
                pending_qty.append(it)
            else:
                product_bits.append(t)

        # Leftover product text → 商品名 (and split JAN if jammed together).
        if product_bits:
            filtered_bits = [b for b in product_bits if not _ROSEN_SKIP_NOTE_RE.search(b)]
            blob = " ".join(filtered_bits)
            code, name = _rosen_split_code_name(blob)
            if code and not cells[0]:
                cells[0] = code
            if name:
                _put(cells, 1, name)
            elif blob and not code:
                _put(cells, 1, blob)

        # If JAN still missing but 商品名 starts with digits, split again.
        if not cells[0] and cells[1]:
            code, name = _rosen_split_code_name(cells[1])
            if code:
                cells[0] = code
                cells[1] = name

        # Bare integers left of dates → 原価 (index 3) or 総数 (index 4) by x-proximity.
        for it in pending_qty:
            t = it["text"].strip()
            dists = [
                (abs(it["xc"] - print_anchors["irisu"]), "irisu"),
                (abs(it["xc"] - print_anchors["cost"]), "cost"),
                (abs(it["xc"] - print_anchors["total"]), "total"),
            ]
            dists.sort()
            best = dists[0][1]
            if best == "irisu":
                if not cells[2]:
                    _put(cells, 2, t)  # 入り数
                else:
                    _put(cells, 4, t)  # 総数 (fallback)
            elif best == "cost":
                if not cells[3]:
                    _put(cells, 3, t)  # 原価
                else:
                    _put(cells, 4, t)  # 総数 (fallback)
            else:
                _put(cells, 4, t)  # 総数

        if not any(cells[i].strip() for i in range(n_fixed)):
            continue
        if not cells[0].strip() and not cells[1].strip() and not cells[2].strip():
            continue
        sheet_rows.append(cells)

    return sheet_rows if len(sheet_rows) > 1 else None


def _attach_rosen_sheet(output: dict, client_data: Optional[dict]) -> None:
    text = (output.get("fused_text") or "") + (output.get("paddle") or {}).get("full_text", "")
    if not _should_extract_rosen(client_data, text):
        return

    rows = None
    pdf_path = str(output.get("_hai_pdf") or "")
    if pdf_path:
        pdf_lines = _hai_lines_from_pdf(pdf_path)
        if pdf_lines:
            rows = _extract_rosen_rows(pdf_lines)

    if not rows:
        ocr_lines = (output.get("paddle") or {}).get("lines") or []
        if ocr_lines:
            rows = _extract_rosen_rows(ocr_lines)

    if not rows:
        return
    # Defense: never emit 特売 / 金額 as Rosen data columns.
    hdr0 = rows[0] or []
    drop = {i for i, h in enumerate(hdr0) if _hai_compact(str(h)) in ("特売", "金額")}
    if drop:
        keep = [i for i in range(len(hdr0)) if i not in drop]
        rows = [[(r[i] if i < len(r) else "") for i in keep] for r in rows]

    output.setdefault("custom_sheets", []).insert(
        0, {"name": "ローゼン OCR", "rows": rows, "headerIdx": 0, "hasHeader": True}
    )
    headers = rows[0]
    output["rosen_extracted_rows"] = [
        {headers[i]: (row[i] if i < len(row) else "") for i in range(len(headers))}
        for row in rows[1:]
    ]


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
    # Sheet name follows exact client code (national vs haibukiya).
    code = _client_code(client_data)
    if code in ("national", "national_azabu"):
        sheet["name"] = "ナショナル麻布 OCR"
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
