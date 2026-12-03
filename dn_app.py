import io
import json
import os
import re
import zipfile
from datetime import date, datetime

import pandas as pd
import pdfplumber
import streamlit as st
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas as rl_canvas
from reportlab.platypus import (BaseDocTemplate, Frame, PageTemplate, Paragraph,
                                Spacer, Table, TableStyle)
from reportlab.platypus import Image as RLImage

HERE = os.path.dirname(os.path.abspath(__file__))
def _find_img(name):
    """Look in the 'assets' folder first, then next to this file."""
    for path in (os.path.join(HERE, "assets", name), os.path.join(HERE, name)):
        if os.path.exists(path):
            return path
    return os.path.join(HERE, "assets", name)


HEADER_IMG = _find_img("header.jpg")
FOOTER_IMG = _find_img("footer.jpg")
SIGN_IMG = next((p for p in (_find_img("signature.png"), _find_img("signature.jpg"))
                 if os.path.exists(p)), "")      # optional picture of the signature
ORDERS_DIR = os.path.join(HERE, "orders")      # saved order PDFs
LOG_FILE = os.path.join(HERE, "delivery_log.json")  # what was already delivered
FOOT_H = 78.3   # footer image height (pt)

PW, PH = letter
LM, RM = 52.4, 43.2
TOP_MARGIN = 224          # space reserved for the header on every page
COLS = [34, 116.5, 138, 34, 44, 48.3, 43.2, 58.3]   # ITEM, DESC, REF, QTY, W, H, AREA, T.AREA
TABLE_W = sum(COLS)


# =====================================================================
#  1. READ THE ORDER CONFIRMATION (WORK ORDER) PDF
# =====================================================================
ITEM_START_RE = re.compile(r"^(\d{1,4})\s+ref:\s*(.*)$", re.I)
DIM_RE = re.compile(r"(\d{2,5})\s*[xX×]\s*(\d{2,5})")
FOOTER_RE = re.compile(r"^(total\b|delivery terms|despatch|dispatch|customer approval|factory manager|page\b)", re.I)


def parse_item_line(line):
    """Reads one item row, whatever the column order: '002 ref: X 1215 x 2073 1 2.52'
    or '001 ref: X 119,536.20 1321 x 3608 60 285.97 418.00/sqm'."""
    m = ITEM_START_RE.match(line)
    if not m:
        return None
    rest = m.group(2)
    d = DIM_RE.search(rest)
    if not d:
        return None
    ref = rest[:d.start()].strip()
    ref = re.sub(r"\s+[\d,]+\.\d{2}$", "", ref).strip()          # amount printed before the size
    after = rest[d.end():].split()
    qty = next((int(t) for t in after if re.fullmatch(r"\d+", t)), 1)   # first whole number = qty
    return dict(item_no=int(m.group(1)), ref=ref, width=int(d.group(1)), height=int(d.group(2)),
                order_qty=qty)


def customer_by_position(page):
    """Finds the word 'Customer:' on the page and returns the name written next to it / under it,
    even when the page has two columns and the text lines are mixed together."""
    try:
        words = page.extract_words(x_tolerance=2, y_tolerance=2)
    except Exception:
        return ""
    label = None
    for i, w in enumerate(words):
        if not re.fullmatch(r"customer:?", w["text"].strip(), re.I):
            continue
        nxt = words[i + 1] if i + 1 < len(words) else None
        same_line_next = nxt is not None and abs(nxt["top"] - w["top"]) < 3
        has_colon = w["text"].strip().endswith(":") or (same_line_next and nxt["text"].startswith(":"))
        if not has_colon:
            continue                                   # e.g. "Customer Approval" in the footer
        if label is None or w["top"] < label["top"]:
            label = w                                  # the highest one on the page
    if label is None:
        return ""
    # 1) name on the same line, to the right of the label
    right = [w for w in words if w is not label and abs(w["top"] - label["top"]) < 3
             and w["x0"] >= label["x1"] - 1 and w["text"].strip() != ":"]
    if right:
        return " ".join(w["text"] for w in sorted(right, key=lambda w: w["x0"]))
    # 2) name on the first line under the label (same column)
    below = [w for w in words if label["bottom"] - 1 < w["top"] < label["bottom"] + 24
             and w["x0"] >= label["x0"] - 15]
    if not below:
        return ""
    first = min(w["top"] for w in below)
    line = [w for w in below if abs(w["top"] - first) < 3]
    return " ".join(w["text"] for w in sorted(line, key=lambda w: w["x0"]))


def parse_order_pdf(blob: bytes):
    """Reads an Order Confirmation OR a Delivery Note (any customer).
    Returns (header_dict, items_list)."""
    with pdfplumber.open(io.BytesIO(blob)) as pdf:
        lines = []
        for p in pdf.pages:
            lines += [l.strip() for l in (p.extract_text() or "").split("\n") if l.strip()]
        cust_layout = customer_by_position(pdf.pages[0]) if pdf.pages else ""
    text = "\n".join(lines)

    def
