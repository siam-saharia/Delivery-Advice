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
                or grab(r"Order nr\.?\s*(\d{8})"))
    dn_no = first_with("17") or grab(r"DELIVERY NOTE\s*Nr\.?\s*(\d{8})")
    pi_no = first_with("11") or grab(r"PI#\s*(\d{8})") or grab(r"Refering Document:\s*(\d{8})")
    partial_no = first_with("18")

    cust_full = ""
    for i, l in enumerate(lines):
        if re.match(r"customer\s*:?\s*$", l, re.I) and i + 1 < len(lines):
            cust_full = lines[i + 1]
            break
    if cust_layout:
        cust_full = cust_layout                      # position on the page is the most reliable
    if not cust_full:
        cust_full = grab(r"^Customer\s*:\s*(.+)$")
    m = re.search(r"\)\s*-\s*([A-Za-z0-9 &.]+)$", cust_full)     # only "(SHORT)- SHORT" is shortened
    customer = (m.group(1) if m else cust_full).strip()
    delivered_to = grab(r"Delivered To:[ \t]*(.*)$") or grab(r"Destination:[ \t]*(.*)$")
    destination = re.split(r"\s*[–—-]\s*", delivered_to)[0]
    destination = re.sub(r"\s*Delivery\s*$", "", destination, flags=re.I).strip().upper()

    header = dict(
        doc_type=doc_type, order_no=order_no, pi_no=pi_no, dn_no=dn_no, partial_no=partial_no,
        customer=customer,
        project=grab(r"^Project:[ \t]*(.*)$"),
        reference=re.sub(r"\s*\((?:FACTORY\s+)?DELIVER[A-Z ]*\)?\s*$", "", grab(r"^Reference:[ \t]*(.*)$"),
                         flags=re.I).strip(),
        destination=destination,
    )

    # items start after the table heading "Width Height ..." (fallback: "Order nr." / "P.O.:" line)
    HEAD_RE = re.compile(r"width\s+height\b", re.I)
    start = next((i for i, l in enumerate(lines) if HEAD_RE.match(l)), None)
    started = start is not None
    items, desc_lines, last_desc, last_was_item = [], [], "", False
    for i, l in enumerate(lines):
        if start is not None:
            if i <= start:
                continue
        elif not started:
            if re.match(r"(order nr|p\.o\.?:)", l, re.I):
                started = True
            continue
        if HEAD_RE.match(l):                                   # table heading repeated on page 2
            desc_lines, last_was_item = [], False
            continue
        it = parse_item_line(l)
        if it:
            it["description"] = "\n".join(desc_lines) or last_desc
            if desc_lines:
                last_desc = it["description"]
            items.append(it)
            last_was_item = True
            continue
        if (l.upper().startswith("NOTES") or re.fullmatch(r"\d{8}", l) or FOOTER_RE.match(l)
                or re.match(r"(original\s*(order|:)|order nr|p\.o\.?:|item\s+description)", l, re.I)
                or re.fullmatch(r"[\d.]+", l)):
            continue
        if last_was_item:                  # a new description block starts after an item row
            desc_lines, last_was_item = [], False
        if l.upper().startswith(("DOWSIL", "SEALANT")):
            continue
        desc_lines.append(re.sub(r"^\d+\s+(?=DGU)", "", l))   # "151 DGU" -> "DGU"
    return header, items


# =====================================================================
#  2. BUILD THE DELIVERY ADVICE PDF  (same layout as the factory form)
# =====================================================================
class NumberedCanvas(rl_canvas.Canvas):
    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self._saved = []

    def showPage(self):
        self._saved.append(dict(self.__dict__))
        self._startPage()

    def save(self):
        n = len(self._saved)
        for st_ in self._saved:
            self.__dict__.update(st_)
            self.setFont("Helvetica", 8)
            self.drawCentredString(PW / 2, 98, f"Page {self._pageNumber} of {n}")
            super().showPage()
        super().save()


def _box(c, x, y_top, w, h, lw=0.8):
    c.setLineWidth(lw)
    c.rect(x, PH - y_top - h, w, h)


def draw_header(c, doc, d):
    x0, x1 = LM, PW - RM
    if os.path.exists(HEADER_IMG):
        c.drawImage(HEADER_IMG, x0, PH - 22 - 96.8, width=TABLE_W, height=96.8)
    if os.path.exists(FOOTER_IMG):
        c.drawImage(FOOTER_IMG, x0, 12, width=TABLE_W, height=FOOT_H)
    # title + number
    _box(c, 203, 130, 216, 21)
    c.setFont("Helvetica", 13)
    c.drawCentredString(311, PH - 145, "DELIVERY ADVICE")
    c.setFont("Helvetica-Bold", 13)
    c.drawCentredString(443, PH - 145, "#")
    _box(c, 467, 130, 102, 21)
    c.setFont("Helvetica", 13)
    c.drawCentredString(518, PH - 145, str(d["dn_no"]))
    # terms / destination / mode / date
    edges = [x0, 203, 376, 467, x1]
    heads = ["Delivery / Shipment Terms", "DESTINATION", "Mode of shipment", "Delivery Date"]
    vals = [d["terms"], d["destination"], d["mode"], d["delivery_date"]]
    for i in range(4):
        w = edges[i + 1] - edges[i]
        _box(c, edges[i], 156, w, 13, 0.7)
        _box(c, edges[i], 169, w, 18, 0.7)
        c.setFont("Helvetica-Bold", 7.5)
        c.drawCentredString(edges[i] + w / 2, PH - 166, heads[i])
        c.setFont("Helvetica", 9 if i == 3 else 7.5)
        c.drawCentredString(edges[i] + w / 2, PH - 181, vals[i])
    # customer / order / project / reference
    c.setFont("Helvetica-Bold", 9)
    c.drawString(x0, PH - 199, f"Customer: {d['customer']}")
    c.setFont("Helvetica-Bold", 10.5)
    c.drawString(378, PH - 199, f"IKK order No.:{d['order_no']}")
    c.setFont("Helvetica-Bold", 9)
    if d["project"].strip():
        c.drawString(x0, PH - 218, f"Project: {d['project']}")
    c.setFont("Helvetica-Bold", 6.8)
    c.drawRightString(x1, PH - 217, f"Reference: {d['reference']}")


def build_dn_pdf(d, rows):
    """rows = list of dicts: item_no, ref, description, qty, width, height"""
    ps = lambda n, **k: ParagraphStyle(n, fontName=k.pop("fontName", "Helvetica"),
                                       alignment=TA_CENTER, **k)
    p_desc = ps("d", fontSize=5.4, leading=7.0, fontName="Helvetica-Bold")
    p_ref = ps("r", fontSize=8, leading=9.5, fontName="Helvetica-Bold")
    p_head = ps("h", fontSize=8, leading=9, fontName="Helvetica-Bold")
    p_cell = ps("c", fontSize=8, leading=9)
    p_cellb = ps("cb", fontSize=8, leading=9, fontName="Helvetica-Bold")

    def desc_par(t):
        return Paragraph(t.replace("\n", "<br/>").replace("&", "&amp;"), p_desc)

    data = [[
        Paragraph("ITEM", p_head), Paragraph("DESCRIPTION", p_head), Paragraph("REF", p_head),
        Paragraph("QTY.", p_head), Paragraph("WIDTH", p_head), Paragraph("HEIGHT", p_head),
        Paragraph("AREA<br/>(mm)", p_head), Paragraph("T.AREA<br/>(mm)", p_head),
    ]]
    style = [
        ("GRID", (0, 0), (-1, -1), 0.8, colors.black),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 3), ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ("ROWBACKGROUNDS", (0, 0), (-1, 0), [colors.white]),
    ]
    tot_qty = tot_area = 0.0
    unit_areas = set()
    prev_desc, span_start, run_len = None, None, 0
    for i, r in enumerate(rows, start=1):
        a = r["width"] * r["height"] / 1_000_000
        ta = a * r["qty"]
        tot_qty += r["qty"]
        tot_area += ta
        unit_areas.add(round(a, 3))
        same = prev_desc is not None and r["description"] == prev_desc and run_len < 8
        data.append([
            Paragraph(str(r["item_no"]), p_cellb), desc_par(r["description"]) if not same else "",
            Paragraph(r["ref"], p_ref), Paragraph(str(r["qty"]), p_cellb),
            Paragraph(str(r["width"]), p_cellb), Paragraph(str(r["height"]), p_cellb),
            Paragraph(f"{a:.2f}", p_cell), Paragraph(f"{ta:.2f}", p_cell),
        ])
        run_len = run_len + 1 if same else 1
        if not same:
            if span_start is not None and i - 1 > span_start:
                style.append(("SPAN", (1, span_start), (1, i - 1)))
            span_start = i
        prev_desc = r["description"]
    if span_start is not None and len(rows) > span_start:
        style.append(("SPAN", (1, span_start), (1, len(rows))))

    big = ParagraphStyle("t", fontName="Helvetica-Bold", fontSize=11, alignment=TA_CENTER, leading=13)
    big2 = ParagraphStyle("t2", fontName="Helvetica-Bold", fontSize=14, alignment=TA_CENTER, leading=16)
    tot_unit = f"{unit_areas.pop():.3f}" if len(unit_areas) == 1 else ""
    data.append([
        "", Paragraph("Total Items", big), "", Paragraph(str(int(tot_qty)), big2), "", "",
        Paragraph(tot_unit, p_cell), Paragraph(f"{tot_area:.2f}", p_cellb),
    ])
    style += [("SPAN", (1, len(data) - 1), (2, len(data) - 1)),
              ("SPAN", (3, len(data) - 1), (5, len(data) - 1))]
    main = Table(data, colWidths=COLS, style=TableStyle(style), repeatRows=1)

    # ---- truck / weight / signature blocks
    red = ParagraphStyle("red", fontName="Helvetica", fontSize=9, alignment=TA_CENTER, textColor=colors.red)
    sm = ParagraphStyle("sm", fontName="Helvetica", fontSize=6.5, leading=8)
    smc = ParagraphStyle("smc", fontName="Helvetica", fontSize=7.5, alignment=TA_CENTER)
    sig = (d.get("signature") or "").strip()
    if sig and SIGN_IMG:                       # picture of the signature
        iw, ih = ImageReader(SIGN_IMG).getSize()
        k = min(88 / iw, 22 / ih)
        sig_cell = RLImage(SIGN_IMG, width=iw * k, height=ih * k)
    elif sig:                                  # no picture: the name in blue handwriting style
        sig_cell = Paragraph(sig, ParagraphStyle("sig", fontName="Times-BoldItalic", fontSize=11,
                                                 leading=12, alignment=TA_CENTER,
                                                 textColor=colors.HexColor("#1f3fbf")))
    else:
        sig_cell = ""
    t2 = Table(
        [[Paragraph("TRUCK #:", sm), Paragraph(d["truck"], red), Paragraph("NET WEIGHT (KGS)", sm), "",
          Paragraph("AUTHORISED<br/>SIGNATURE", sm), sig_cell],
         [Paragraph("DRIVER", sm), Paragraph(d["driver"], red), Paragraph("GROSS WEIGHT (KGS)", sm), "", "", ""],
         [Paragraph("-", smc), "", "", "", "", ""]],
        colWidths=[34, 116.5, 172, 44, 57, 92.8],
        style=TableStyle([
            ("GRID", (0, 0), (-1, -1), 0.8, colors.black),
            ("SPAN", (4, 0), (4, 1)), ("SPAN", (5, 0), (5, 1)),
            ("SPAN", (0, 2), (-1, 2)),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("TOPPADDING", (0, 0), (-1, -1), 1.5), ("BOTTOMPADDING", (0, 0), (-1, -1), 1.5),
            ("LEFTPADDING", (0, 0), (-1, -1), 2), ("RIGHTPADDING", (0, 0), (-1, -1), 2),
        ]))
    t3 = Table(
        [[Paragraph("NAME", smc), Paragraph("SIGNATURE", smc), Paragraph("DATE", smc)]],
        colWidths=[150.5, 216, 149.8], rowHeights=[52],
        style=TableStyle([("GRID", (0, 0), (-1, -1), 0.8, colors.black), ("VALIGN", (0, 0), (-1, -1), "BOTTOM"),
                          ("BOTTOMPADDING", (0, 0), (-1, -1), 6)]))

    buf = io.BytesIO()
    doc = BaseDocTemplate(buf, pagesize=letter, leftMargin=LM, rightMargin=RM,
                          topMargin=TOP_MARGIN, bottomMargin=108,
                          title=f"Delivery Advice {d['dn_no']}")
    frame = Frame(LM, 108, TABLE_W, PH - TOP_MARGIN - 108, leftPadding=0, rightPadding=0,
                  topPadding=0, bottomPadding=0)
    doc.addPageTemplates([PageTemplate(id="p", frames=[frame],
                                       onPage=lambda c, dc: draw_header(c, dc, d))])
    doc.build([main, t2, t3], canvasmaker=NumberedCanvas)
    return buf.getvalue()


# =====================================================================
#  3. DATABASE  (orders + saved delivery advices)  AND SCREENS
# =====================================================================
ADVICES_DIR = os.path.join(HERE, "advices")
os.makedirs(ORDERS_DIR, exist_ok=True)
os.makedirs(ADVICES_DIR, exist_ok=True)
MODES = ["OUTSOURCE", "IKK TRUCK", "EX FACTORY"]
SIGNERS = ["EMPTY", "SIAM HOSSAIN"]
ss = st.session_state


# ---------------------------------------------------------------- orders
def save_doc(header, items, pdf_bytes=None):
    prefix = {"Order Confirmation": "OC", "Work Order": "WO"}.get(header["doc_type"], "DN")
    name = f"{prefix}_{header.get('dn_no') or header['order_no']}"
    with open(os.path.join(ORDERS_DIR, name + ".json"), "w", encoding="utf-8") as f:
        json.dump(dict(header=header, items=items), f, ensure_ascii=False, indent=1)
    if pdf_bytes:
        with open(os.path.join(ORDERS_DIR, name + ".pdf"), "wb") as f:
            f.write(pdf_bytes)
    return name


def load_index():
    """Every saved document: .json files, plus older .pdf files that have no .json yet."""
    rows = []
    files = sorted(os.listdir(ORDERS_DIR))
    for f in files:
        base, ext = os.path.splitext(f)
        path = os.path.join(ORDERS_DIR, f)
        try:
            if ext.lower() == ".json":
                with open(path, encoding="utf-8") as fh:
                    d = json.load(fh)
                rows.append(dict(d["header"], path=path, n_items=len(d["items"]), doc_id=base))
            elif ext.lower() == ".pdf" and base + ".json" not in files:
                with open(path, "rb") as fh:
                    h, its = parse_order_pdf(fh.read())
                if h["order_no"] and its:
                    rows.append(dict(h, path=path, n_items=len(its), doc_id=base))
        except Exception:
            pass
    return rows


def get_doc(row):
    if row["path"].lower().endswith(".json"):
        with open(row["path"], encoding="utf-8") as fh:
            d = json.load(fh)
        return d["header"], d["items"]
    with open(row["path"], "rb") as fh:
        return parse_order_pdf(fh.read())


def doc_by_id(doc_id):
    return next((r for r in load_index() if r["doc_id"] == doc_id), None)


def find_docs(number):
    """All saved documents matching an Order / PI / Delivery Note / Partial number."""
    hits = [r for r in load_index()
            if number in (r["order_no"], r["pi_no"], r["dn_no"], r.get("partial_no", ""))]
    hits.sort(key=lambda r: (r["dn_no"] != number, r["doc_type"] != "Order Confirmation"))
    return hits


def delete_doc(doc_id):
    for ext in (".json", ".pdf"):
        path = os.path.join(ORDERS_DIR, doc_id + ext)
        if os.path.exists(path):
            os.remove(path)


# ---------------------------------------------------------------- delivery advices
def adv_path(no):
    return os.path.join(ADVICES_DIR, f"DA_{no}.json")


def load_advices():
    out = []
    for f in os.listdir(ADVICES_DIR):
        if f.startswith("DA_") and f.endswith(".json"):
            try:
                with open(os.path.join(ADVICES_DIR, f), encoding="utf-8") as fh:
                    out.append(json.load(fh))
            except Exception:
                pass
    return sorted(out, key=lambda r: r.get("created", ""), reverse=True)


def save_advice(rec, old_no=None):
    with open(adv_path(rec["da_no"]), "w", encoding="utf-8") as f:
        json.dump(rec, f, ensure_ascii=False, indent=1)
    if old_no and old_no != rec["da_no"] and os.path.exists(adv_path(old_no)):
        os.remove(adv_path(old_no))


def delete_advice(no):
    if os.path.exists(adv_path(no)):
        os.remove(adv_path(no))


def delivered_map(exclude=None):
    """{(doc_id, item_no): {'qty': delivered, 'das': {da_no: qty}}} from all saved advices."""
    m = {}
    for rec in load_advices():
        if rec["da_no"] == exclude:
            continue
        for l in rec["lines"]:
            e = m.setdefault((rec["doc_id"], l["item_no"]), dict(qty=0, das={}))
            e["qty"] += int(l["qty"])
            e["das"][rec["da_no"]] = e["das"].get(rec["da_no"], 0) + int(l["qty"])
    return m


def remaining_for(doc_id, items, exclude=None):
    dm = delivered_map(exclude) if doc_id else {}
    return {i["item_no"]: i["order_qty"] - dm.get((doc_id, i["item_no"]), {}).get("qty", 0)
            for i in items}


def snapshot(items, pairs):
    """Lines stored with the advice: item data is copied so the PDF can always be rebuilt."""
    by = {i["item_no"]: i for i in items}
    return [dict(item_no=n, qty=int(q), ref=by[n]["ref"], width=by[n]["width"],
                 height=by[n]["height"], description=by[n]["description"]) for n, q in pairs]


def advice_pdf(d, lines):
    rows = [dict(item_no=l["item_no"], ref=l["ref"], description=l["description"], qty=l["qty"],
                 width=l["width"], height=l["height"]) for l in lines]
    dd = dict(dn_no=d["da_no"], order_no=d["order_no"], customer=d["customer"], project=d["project"],
              reference=d["reference"], destination=d["destination"], mode=d["mode"], terms=d["terms"],
              delivery_date=d["date"].strftime("%d-%b-%y"), truck=d["truck"], driver=d["driver"],
              signature=d.get("signature", ""))
    return build_dn_pdf(dd, rows)


# ---------------------------------------------------------------- small helpers
def parse_ranges(text):
    out = set()
    for part in re.split(r"[,\s;]+", text.strip()):
        m = re.fullmatch(r"(\d+)\s*-\s*(\d+)", part)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            out.update(range(min(a, b), max(a, b) + 1))
        elif part.isdigit():
            out.add(int(part))
    return out


def parse_qty_spec(text):
    """'40-45, 49, 12:2, 13-16:1' -> {item: qty}. No ':qty' means use the available quantity (None)."""
    out = {}
    for part in re.split(r"[,\s;]+", text.strip()):
        if not part:
            continue
        spec, _, q = part.partition(":")
        qty = int(q) if q.isdigit() else None
        m = re.fullmatch(r"(\d+)\s*-\s*(\d+)", spec)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            nums = range(min(a, b), max(a, b) + 1)
        elif spec.isdigit():
            nums = [int(spec)]
        else:
            continue
        for n in nums:
            out[n] = qty
    return out


def flow_reset():
    for k in [k for k in ss if str(k).startswith(("flow_", "edit_"))]:
        del ss[k]


def qty_grid(key, items, rem, preset=None):
    """Grid of all items: type the quantity next to each. Returns the chosen rows."""
    gk, vk = f"{key}_df", f"{key}_v"
    if gk not in ss:
        ss[gk] = pd.DataFrame([{
            "Item": i["item_no"], "Size (W x H)": f"{i['width']} x {i['height']}", "Ref": i["ref"],
            "Ordered": i["order_qty"], "Available": max(0, rem[i["item_no"]]),
            "Qty this DN": (preset or {}).get(i["item_no"], 0)} for i in items])
        ss[vk] = 0

    def current():
        df = ss[gk].copy()
        for r, ch in st.session_state.get(f"{key}_grid{ss[vk]}", {}).get("edited_rows", {}).items():
            for c, v in ch.items():
                df.loc[int(r), c] = v
        df["Qty this DN"] = pd.to_numeric(df["Qty this DN"], errors="coerce").fillna(0).astype(int)
        return df

    def apply(df):
        ss[gk] = df
        ss[vk] += 1
        st.rerun()

    q1, _ = st.columns([3, 2])
    rng = q1.text_input("Quick fill - item numbers", placeholder="e.g. 40-45, 49, 12:2, 13-16:1",
                        help="40-45 or 49 = the available quantity.  12:2 = item 12 with quantity 2.  "
                             "13-16:1 = items 13 to 16 with quantity 1 each.", key=f"{key}_rng")
    b1, b2, b3 = st.columns(3)
    if b1.button("⚡ Fill these items", key=f"{key}_b1"):
        df = current()
        for n, q in parse_qty_spec(rng).items():
            m = df["Item"] == n
            if q is None:
                df.loc[m, "Qty this DN"] = df.loc[m, "Available"].clip(lower=0)
            else:
                df.loc[m, "Qty this DN"] = q
        apply(df)
    if b2.button("➕ Fill ALL available", key=f"{key}_b2"):
        df = current()
        df["Qty this DN"] = df["Available"].clip(lower=0)
        apply(df)
    if b3.button("🧹 Clear all", key=f"{key}_b3"):
        df = current()
        df["Qty this DN"] = 0
        apply(df)

    n = len(ss[gk])
    alert = st.empty()          # red box shown above the grid when a quantity is too big
    edited = st.data_editor(
        ss[gk], hide_index=True, use_container_width=True, key=f"{key}_grid{ss[vk]}",
        height=int(min(640, 36 * (n + 1) + 4)),
        disabled=["Item", "Size (W x H)", "Ref", "Ordered", "Available"],
        column_config={"Qty this DN": st.column_config.NumberColumn(min_value=0, step=1, required=True)},
    ).copy()
    edited["Qty this DN"] = pd.to_numeric(edited["Qty this DN"], errors="coerce").fillna(0).astype(int)
    chosen = edited[edited["Qty this DN"] > 0]
    by = {i["item_no"]: i for i in items}
    tot_a = sum(r["Qty this DN"] * by[r["Item"]]["width"] * by[r["Item"]]["height"] / 1e6
                for _, r in chosen.iterrows())
    m1, m2, m3 = st.columns(3)
    m1.metric("Items selected", len(chosen))
    m2.metric("Total pieces", int(chosen["Qty this DN"].sum()))
    m3.metric("Total area (m²)", f"{tot_a:.2f}")
    over = chosen[chosen["Qty this DN"] > chosen["Available"]]
    if not over.empty:
        msg = "  \n".join(
            f"🔴 **Item {int(r['Item'])}**: you typed **{int(r['Qty this DN'])}** but only "
            f"**{int(r['Available'])}** available" for _, r in over.iterrows())
        alert.error(msg)
        red = over[["Item", "Ref", "Available", "Qty this DN"]].style.apply(
            lambda row: ["background-color: #ff4b4b; color: white"] * len(row), axis=1)
        st.caption("Items with too much quantity:")
        st.dataframe(red, hide_index=True, use_container_width=True)
    return chosen


def details_form(key, h, rec=None):
    r = rec or {}
    c1, c2 = st.columns(2)
    da_no = c1.text_input("Delivery Advice #", r.get("da_no", ""), key=f"{key}_da")
    dt = c2.date_input("Delivery date",
                       datetime.strptime(r["date"], "%Y-%m-%d").date() if r.get("date") else date.today(),
                       key=f"{key}_dt")
    c5, c6 = st.columns(2)
    mode = c5.selectbox("Mode of shipment", MODES,
                        index=MODES.index(r["mode"]) if r.get("mode") in MODES else 0, key=f"{key}_mode")
    destination = c6.text_input("Destination", r.get("destination", h["destination"]), key=f"{key}_dest")
    c3, c4 = st.columns(2)
    truck = c3.text_input("Truck #", r.get("truck", ""), key=f"{key}_truck")
    driver = c4.text_input("Driver", r.get("driver", "OUTSOURCE" if mode == "OUTSOURCE" else ""),
                           key=f"{key}_driver_{mode}")
    c7, _c8 = st.columns(2)
    sig_choice = c7.selectbox("Authorised signature", SIGNERS,
                              index=SIGNERS.index(r["signature"]) if r.get("signature") in SIGNERS else 0,
                              key=f"{key}_sig")
    signature = "" if sig_choice == "EMPTY" else sig_choice
    with st.expander("More (customer / project / reference / terms)"):
        customer = st.text_input("Customer", r.get("customer", h["customer"]), key=f"{key}_cu")
        project = st.text_input("Project", r.get("project", h["project"]), key=f"{key}_pr")
        reference = st.text_input("Reference", r.get("reference", h["reference"]), key=f"{key}_re")
        terms = st.text_input("Delivery / Shipment terms", r.get("terms", ""), key=f"{key}_te")
    return dict(da_no=da_no.strip(), date=dt, mode=mode, destination=destination, truck=truck,
                driver=driver, signature=signature, customer=customer, project=project,
                reference=reference, terms=terms, order_no=h["order_no"])


def to_record(d, doc_id, lines, created=None):
    return dict(da_no=d["da_no"], date=d["date"].strftime("%Y-%m-%d"), mode=d["mode"],
                destination=d["destination"], truck=d["truck"], driver=d["driver"],
                signature=d.get("signature", ""), customer=d["customer"], project=d["project"],
                reference=d["reference"], terms=d["terms"], order_no=d["order_no"], doc_id=doc_id,
                lines=lines, created=created or datetime.now().isoformat(timespec="seconds"))


# =====================================================================
#  SCREENS
# =====================================================================
st.set_page_config(page_title="Delivery Advice", layout="wide")
st.title("🚚 Delivery Advice")

PAGES = ["1. Make Delivery Advice (from database)", "2. Quick Delivery Advice (upload PDF)",
         "3. Orders Database", "4. Saved Delivery Advices", "5. Backup"]
page = st.sidebar.radio("Menu", PAGES)
if ss.get("page_prev") != page:
    flow_reset()
    ss.page_prev = page
if ss.get("flash"):
    st.success(ss.pop("flash"))


# ---------------------------------------------------------------- 1 & 2: make a delivery advice
def page_make(db):
    ss.setdefault("flow_step", 1)
    step = ss.flow_step
    st.progress({1: 0.1, 2: 0.45, 3: 0.8}[step],
                text={1: "Step 1 of 3 - Order", 2: "Step 2 of 3 - Items & quantity",
                      3: "Step 3 of 3 - Details & PDF"}[step])

    # ---- step 1
    if step == 1:
        if db:
            st.subheader("Which order?")
            num = st.text_input("Order no. / PI no. / Delivery Note no. / Partial no.", max_chars=8)
            hit = None
            if re.fullmatch(r"\d{8}", num.strip()):
                hits = find_docs(num.strip())
                if not hits:
                    st.error(f"{num.strip()} not found. Add it first in **3. Orders Database**.")
                else:
                    if len(hits) > 1:
                        pick = st.selectbox("Several documents match - choose one", range(len(hits)),
                                            format_func=lambda k: f"{hits[k]['doc_type']} | Order "
                                            f"{hits[k]['order_no']} | DN {hits[k]['dn_no'] or '-'} | "
                                            f"{hits[k]['customer']}")
                        hit = hits[pick]
                    else:
                        hit = hits[0]
                    st.success(f"Found: {hit['doc_type']}  |  Order {hit['order_no']}  |  PI "
                               f"{hit['pi_no'] or '-'}  |  Delivery Note {hit['dn_no'] or '-'}  |  "
                               f"Partial {hit.get('partial_no') or '-'}  |  {hit['customer']}")
            elif num.strip():
                st.error("The number must be 8 digits.")
            if st.button("Next ➜", type="primary", disabled=hit is None):
                ss.flow_h, ss.flow_items = get_doc(hit)
                ss.flow_doc = hit["doc_id"]
                ss.flow_step = 2
                st.rerun()
        else:
            st.subheader("Upload the PDF")
            st.caption("One-time use. Nothing is saved and no quantities are tracked.")
            up = st.file_uploader("Order Confirmation, Work Order or Delivery Note PDF", type=["pdf"])
            hdr = its = None
            if up:
                try:
                    hdr, its = parse_order_pdf(up.getvalue())
                except Exception as e:
                    st.error(f"Could not read this PDF: {e}")
                if hdr is not None and not its:
                    st.error("No item lines found in this PDF.")
                elif hdr is not None:
                    st.success(f"{hdr['doc_type']}  |  Order {hdr['order_no']}  |  {hdr['customer']}  |  "
                               f"{len(its)} items")
            if st.button("Next ➜", type="primary", disabled=not (hdr and its)):
                ss.flow_h, ss.flow_items, ss.flow_doc = hdr, its, None
                ss.flow_step = 2
                st.rerun()
        return

    h, items, doc_id = ss.flow_h, ss.flow_items, ss.flow_doc
    # ---- step 2
    if step == 2:
        st.subheader(f"Order {h['order_no']}")
        st.caption(f"{h['customer']}  |  {h['project']}")
        st.markdown("**Type the quantity next to each item you are sending.**")
        rem = remaining_for(doc_id, items)
        chosen = qty_grid("flow_g", items, rem)
        c1, c2 = st.columns(2)
        if c1.button("⬅ Back"):
            flow_reset()
            st.rerun()
        if c2.button("Next ➜", type="primary", disabled=chosen.empty):
            ss.flow_pairs = [(int(r["Item"]), int(r["Qty this DN"])) for _, r in chosen.iterrows()]
            ss.flow_step = 3
            st.rerun()
        return

    # ---- step 3
    st.subheader("Delivery details")
    d = details_form("flow_d", h)
    lines = snapshot(items, ss.flow_pairs)
    st.metric("Total pieces", sum(l["qty"] for l in lines))
    saved_no = ss.get("flow_saved")
    b1, b2 = st.columns(2)
    if b1.button("⬅ Back"):
        ss.flow_step = 2
        st.rerun()
    if db:
        da = d["da_no"]
        bad = not re.fullmatch(r"[A-Za-z0-9_-]+", da or "")
        taken = (not bad) and os.path.exists(adv_path(da)) and saved_no != da
        if bad:
            st.info("Type the Delivery Advice # to save it.")
        if taken:
            st.error(f"{da} is already saved. Open it in **4. Saved Delivery Advices** to edit it.")
        if b2.button("💾 Save changes" if saved_no == da else "💾 Save Delivery Advice", type="primary",
                     disabled=bad or taken):
            save_advice(to_record(d, doc_id, lines))
            ss.flow_saved = da
            st.rerun()
        if saved_no == da and not bad:
            st.success(f"Saved as {da}. The quantities were taken out of the database.")
            st.download_button("📥 Download Delivery Advice PDF", advice_pdf(d, lines),
                               file_name=f"DELIVERY_ADVICE_{da}_{h['order_no']}.pdf",
                               mime="application/pdf", type="primary")
            if st.button("🆕 Make another Delivery Advice"):
                flow_reset()
                st.rerun()
    else:
        b2.download_button("📥 Download Delivery Advice PDF", advice_pdf(d, lines),
                           file_name=f"DELIVERY_ADVICE_{d['da_no'] or 'NEW'}_{h['order_no']}.pdf",
                           mime="application/pdf", type="primary")
        if st.button("🆕 Start again"):
            flow_reset()
            st.rerun()


# ---------------------------------------------------------------- 3: orders database
def upload_ui():
    st.write("Upload **Order Confirmation**, **Work Order** or **Delivery Note** PDFs of any customer "
             "(many at once is fine). The app reads every detail. Check it, fix anything wrong, then "
             "press **Save**.")
    ups = st.file_uploader("PDFs", type=["pdf"], accept_multiple_files=True, key="db_up")
    for up in ups or []:
        key = f"{up.name}_{up.size}"
        try:
            hdr, its = parse_order_pdf(up.getvalue())
        except Exception as e:
            st.error(f"{up.name}: could not read ({e}).")
            continue
        label = (f"{up.name}  -  {hdr['doc_type']}  |  Order {hdr['order_no'] or '?'}  |  "
                 f"{len(its)} items read")
        with st.expander(label, expanded=len(ups) == 1):
            if not hdr["order_no"] and not its:
                st.error("No text found in this PDF (maybe a scanned picture).")
                continue
            c1, c2, c3, c4 = st.columns(4)
            hdr["order_no"] = c1.text_input("Work order", hdr["order_no"], key=key + "o")
            hdr["pi_no"] = c2.text_input("PI no.", hdr["pi_no"], key=key + "p")
            hdr["dn_no"] = c3.text_input("Delivery note no.", hdr["dn_no"], key=key + "d")
            hdr["partial_no"] = c4.text_input("Partial no.", hdr["partial_no"], key=key + "pa")
            c5, c6, c7 = st.columns(3)
            hdr["customer"] = c5.text_input("Customer", hdr["customer"], key=key + "c")
            hdr["project"] = c6.text_input("Project", hdr["project"], key=key + "pr")
            hdr["destination"] = c7.text_input("Destination", hdr["destination"], key=key + "de")
            hdr["reference"] = st.text_input("Reference", hdr["reference"], key=key + "r")
            st.caption("Items (you can edit any cell, add or delete rows):")
            df_it = pd.DataFrame(its, columns=["item_no", "ref", "width", "height", "order_qty",
                                               "description"])
            ed = st.data_editor(df_it, num_rows="dynamic", hide_index=True, use_container_width=True,
                                key=key + "t")
            if st.button("💾 Save to database", key=key + "s", type="primary"):
                ed = ed.dropna(subset=["item_no", "width", "height"])
                final = [dict(item_no=int(r.item_no), ref=str(r.ref or ""), width=int(r.width),
                              height=int(r.height), order_qty=int(r.order_qty or 1),
                              description=str(r.description or "")) for r in ed.itertuples()]
                if not re.fullmatch(r"\d{8}", hdr["order_no"].strip()):
                    st.error("Work order must be 8 digits.")
                elif not final:
                    st.error("No items to save.")
                else:
                    hdr["order_no"] = hdr["order_no"].strip()
                    save_doc(hdr, final, up.getvalue())
                    ss.flash = f"{up.name} saved to the database."
                    st.rerun()


def page_database():
    st.subheader("Orders Database")
    idx = load_index()
    with st.expander("➕ Upload orders / delivery notes (PDF)", expanded=not idx):
        upload_ui()
    if not idx:
        st.info("The database is empty. Upload your first order above.")
        return
    dm = delivered_map()
    q = st.text_input("🔍 Search (order, PI, delivery note, customer, project)").strip().lower()
    docs = [r for r in idx if not q or q in " ".join(
        str(r.get(k, "")) for k in ("order_no", "pi_no", "dn_no", "partial_no", "customer", "project")).lower()]

    summary, item_rows = [], []
    for r in docs:
        h, its = get_doc(r)
        ordered = sum(i["order_qty"] for i in its)
        deliv = sum(dm.get((r["doc_id"], i["item_no"]), {}).get("qty", 0) for i in its)
        avail = sum(max(0, i["order_qty"] - dm.get((r["doc_id"], i["item_no"]), {}).get("qty", 0)) for i in its)
        summary.append({"Type": r["doc_type"], "Order": r["order_no"], "PI": r["pi_no"],
                        "Delivery Note": r["dn_no"], "Partial": r.get("partial_no", ""),
                        "Customer": r["customer"], "Project": r["project"], "Items": len(its),
                        "Ordered": ordered, "Delivered": deliv, "Available": avail})
        for i in its:
            e = dm.get((r["doc_id"], i["item_no"]), dict(qty=0, das={}))
            item_rows.append({"Order": r["order_no"], "Customer": r["customer"], "Item": i["item_no"],
                              "Ref": i["ref"], "Size (W x H)": f"{i['width']} x {i['height']}",
                              "Ordered": i["order_qty"], "Delivered": e["qty"],
                              "Available": max(0, i["order_qty"] - e["qty"]),
                              "In Delivery Advice": ", ".join(f"{k} ({v})" for k, v in e["das"].items()),
                              "_doc": r["doc_id"]})
    st.markdown("**All orders**")
    sdf = pd.DataFrame(summary)
    st.dataframe(sdf, hide_index=True, use_container_width=True)
    if summary:
        t1, t2, t3 = st.columns(3)
        t1.metric("Total ordered", int(sdf["Ordered"].sum()))
        t2.metric("In delivery advices", int(sdf["Delivered"].sum()))
        t3.metric("Available now", int(sdf["Available"].sum()))

    st.markdown("**Items**")
    labels = {r["doc_id"]: f"{r['order_no']} | {r['doc_type']} | {r['customer']}" for r in docs}
    pick = st.selectbox("Show items of", ["All orders above"] + list(labels),
                        format_func=lambda k: k if k == "All orders above" else labels[k])
    idf = pd.DataFrame(item_rows)
    if not idf.empty:
        if pick != "All orders above":
            idf = idf[idf["_doc"] == pick]
        only = st.checkbox("Only items that still have quantity available")
        if only:
            idf = idf[idf["Available"] > 0]
        st.dataframe(idf.drop(columns="_doc"), hide_index=True, use_container_width=True)

    with st.expander("🗑 Delete an order from the database"):
        victim = st.selectbox("Order to delete", list(labels), format_func=lambda k: labels[k], key="del_doc")
        st.caption("Delivery advices already saved for it stay in **4. Saved Delivery Advices**.")
        if st.checkbox("Yes, delete it") and st.button("Delete order"):
            delete_doc(victim)
            ss.flash = "Order deleted."
            st.rerun()


# ---------------------------------------------------------------- 4: saved delivery advices
def page_advices():
    st.subheader("Saved Delivery Advices")
    recs = load_advices()
    if not recs:
        st.info("No delivery advice saved yet. Make one in **1. Make Delivery Advice**.")
        return
    docs = {r["doc_id"]: r for r in load_index()}

    def hay(rec):
        d = docs.get(rec.get("doc_id"), {})
        return " ".join(str(x) for x in (rec["da_no"], rec["order_no"], d.get("pi_no", ""),
                                         d.get("dn_no", ""), d.get("partial_no", ""), rec["customer"],
                                         rec["project"], rec["truck"])).lower()

    q = st.text_input("🔍 Find", placeholder="Delivery Advice no. / Order no. / PI no. / "
                      "Delivery Note no. / customer").strip().lower()
    matches = [r for r in recs if all(w in hay(r) for w in q.split())] if q else recs
    if not matches:
        st.warning("Nothing found. Check the number and try again.")
        return
    shown = matches if q else matches[:5]
    st.dataframe(pd.DataFrame([{
        "Delivery Advice #": r["da_no"], "Date": r["date"], "Order": r["order_no"],
        "PI": docs.get(r.get("doc_id"), {}).get("pi_no", ""),
        "Delivery Note": docs.get(r.get("doc_id"), {}).get("dn_no", ""),
        "Customer": r["customer"], "Truck": r["truck"],
        "Pieces": sum(int(l["qty"]) for l in r["lines"])} for r in shown]),
        hide_index=True, use_container_width=True, height=int(min(36 * (len(shown) + 1) + 4, 220)))
    if not q and len(matches) > 5:
        st.caption(f"Showing the latest 5 of {len(matches)}. Type in **Find** to search the others.")

    st.markdown("**Open one to edit, download or delete**")
    nos = [r["da_no"] for r in matches]
    da = st.selectbox("Delivery Advice #", nos, label_visibility="collapsed")
    rec = next(r for r in recs if r["da_no"] == da)
    doc = doc_by_id(rec["doc_id"]) if rec.get("doc_id") else None
    if doc:
        h, items = get_doc(doc)
    else:
        st.warning("The order of this delivery advice is not in the database any more. "
                   "You can edit the details and download it, but not change the quantities.")
        h = dict(order_no=rec["order_no"], customer=rec["customer"], project=rec["project"],
                 reference=rec["reference"], destination=rec["destination"])
        items = [dict(item_no=l["item_no"], ref=l["ref"], width=l["width"], height=l["height"],
                      order_qty=int(l["qty"]), description=l["description"]) for l in rec["lines"]]
    key = f"edit_{da}"
    d = details_form(key, h, rec)
    st.markdown("**Items and quantities**")
    rem = remaining_for(rec.get("doc_id"), items, exclude=da) if doc else {i["item_no"]: i["order_qty"] for i in items}
    chosen = qty_grid(key + "_g", items, rem, preset={l["item_no"]: int(l["qty"]) for l in rec["lines"]})
    lines = snapshot(items, [(int(r["Item"]), int(r["Qty this DN"])) for _, r in chosen.iterrows()])

    new_no = d["da_no"]
    bad = not re.fullmatch(r"[A-Za-z0-9_-]+", new_no or "")
    taken = (not bad) and new_no != da and os.path.exists(adv_path(new_no))
    if taken:
        st.error(f"{new_no} is already used by another delivery advice.")
    c1, c2, c3 = st.columns(3)
    if c1.button("💾 Save changes", type="primary", disabled=bad or taken or not lines):
        save_advice(to_record(d, rec.get("doc_id"), lines, rec.get("created")), old_no=da)
        ss.flash = f"{new_no} updated."
        st.rerun()
    if lines:
        c2.download_button("📥 Download PDF", advice_pdf(d, lines),
                           file_name=f"DELIVERY_ADVICE_{new_no}_{rec['order_no']}.pdf",
                           mime="application/pdf")
    with st.expander("🗑 Delete this delivery advice"):
        st.caption("Its quantities go back to the database as available.")
        if st.checkbox("Yes, delete it", key=key + "_yes") and st.button("Delete", key=key + "_del"):
            delete_advice(da)
            ss.flash = f"{da} deleted. Quantities are available again."
            st.rerun()


# ---------------------------------------------------------------- 5: backup
def page_backup():
    st.subheader("Backup")
    st.warning("The online app can lose its saved data when it restarts or is updated. "
               "Download a backup after your work, and restore it here when the app is empty.")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for folder in (ORDERS_DIR, ADVICES_DIR):
            for f in os.listdir(folder):
                z.write(os.path.join(folder, f), os.path.join(os.path.basename(folder), f))
    st.download_button("📥 Download backup (orders + delivery advices)", buf.getvalue(),
                       file_name=f"delivery_advice_backup_{date.today():%Y%m%d}.zip",
                       mime="application/zip", type="primary")
    st.divider()
    up = st.file_uploader("Restore from a backup file", type=["zip"])
    if up and st.button("Restore"):
        n = 0
        with zipfile.ZipFile(io.BytesIO(up.getvalue())) as z:
            for name in z.namelist():
                parts = name.replace("\\", "/").split("/")
                if len(parts) == 2 and parts[0] in ("orders", "advices") and parts[1]:
                    target = os.path.join(ORDERS_DIR if parts[0] == "orders" else ADVICES_DIR,
                                          os.path.basename(parts[1]))
                    with open(target, "wb") as f:
                        f.write(z.read(name))
                    n += 1
        ss.flash = f"Restored {n} files."
        st.rerun()


if page == PAGES[0]:
    page_make(True)
elif page == PAGES[1]:
    page_make(False)
elif page == PAGES[2]:
    page_database()
elif page == PAGES[3]:
    page_advices()
else:
    page_backup()
