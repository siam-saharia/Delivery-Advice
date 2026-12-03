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
from reportlab.pdfgen import canvas as rl_canvas
from reportlab.platypus import (BaseDocTemplate, Frame, PageTemplate, Paragraph,
                                Spacer, Table, TableStyle)

HERE = os.path.dirname(os.path.abspath(__file__))
def _find_img(name):
    """Look in the 'assets' folder first, then next to this file."""
    for path in (os.path.join(HERE, "assets", name), os.path.join(HERE, name)):
        if os.path.exists(path):
            return path
    return os.path.join(HERE, "assets", name)


HEADER_IMG = _find_img("header.jpg")
FOOTER_IMG = _find_img("footer.jpg")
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


def parse_order_pdf(blob: bytes):
    """Reads an Order Confirmation OR a Delivery Note (any customer).
    Returns (header_dict, items_list)."""
    with pdfplumber.open(io.BytesIO(blob)) as pdf:
        lines = []
        for p in pdf.pages:
            lines += [l.strip() for l in (p.extract_text() or "").split("\n") if l.strip()]
    text = "\n".join(lines)

    def grab(pattern, default=""):
        m = re.search(pattern, text, re.I | re.M)
        return m.group(1).strip() if m else default

    if re.search(r"ORDER CONFIRMATION", text, re.I):
        doc_type = "Order Confirmation"
    elif re.search(r"WORK ORDER", text, re.I):
        doc_type = "Work Order"
    elif re.search(r"DELIVERY NOTE", text, re.I):
        doc_type = "Delivery Note"
    else:
        doc_type = "Unknown"

    nums = re.findall(r"(?<!\d)\d{8}(?!\d)", text)

    def first_with(prefix):
        return next((n for n in nums if n.startswith(prefix)), "")

    # IKK numbers are recognised by their first digits:
    #   11 = PI number | 12 = work order | 17 = delivery note | 18 = partial number
    order_no = (first_with("12") or grab(r"ORDER CONFIRMATION:\s*(\d{8})")
