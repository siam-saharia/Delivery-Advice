import io
import json
import os
import re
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
ITEM_OC_RE = re.compile(
    r"^(\d{3})\s+ref:\s*(.+?)\s+(\d+)\s+x\s+(\d+)\s+(\d+)\s+([\d,]*\.?\d+)\s+[\d,.]+/sqm"
)   # Order Confirmation:  001 ref: X  1321 x 3608  60  285.97  418.00/sqm
ITEM_DN_RE = re.compile(
    r"^(\d{3})\s+ref:\s*(.+?)\s+(\d+)\s+x\s+(\d+)\s+(\d+)\s+([\d.]+)\s*$"
)   # Delivery Note:       002 ref: X  1215 x 2073  1  2.52


def parse_order_pdf(blob: bytes):
    """Reads an Order Confirmation OR a Delivery Note.
    Returns (header_dict, items_list). header has order_no, pi_no, dn_no, doc_type."""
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
    elif re.search(r"DELIVERY NOTE", text, re.I):
        doc_type = "Delivery Note"
    else:
        doc_type = "Unknown"

    order_no = (grab(r"ORDER CONFIRMATION:\s*(\d{8})") or grab(r"Order nr\.?\s*(\d{8})")
                or grab(r"Order No\.?:?\s*(\d{8})"))
    dn_no = grab(r"DELIVERY NOTE\s*Nr\.?\s*(\d{8})")
    pi_no = (grab(r"PI#\s*(\d{8})") or grab(r"Refering Document:\s*(\d{8})")
             or grab(r"Original Order Nr\.?:?\s*(\d{8})"))
    if not pi_no:
        m = re.search(r"^(\d{8})$", text, re.M)       # PI number printed alone on a line
        pi_no = m.group(1) if m and m.group(1) not in (order_no, dn_no) else ""

    cust_full = ""
    for i, l in enumerate(lines):
        if re.match(r"customer\s*:\s*$", l, re.I) and i + 1 < len(lines):
            cust_full = lines[i + 1]
            break
    m = re.search(r"-\s*([A-Za-z0-9 &.]+)$", cust_full)
    customer = (m.group(1) if m else cust_full).strip()
    delivered_to = grab(r"Delivered To:\s*(.+)")
    destination = re.split(r"\s*[–—-]\s*", delivered_to)[0]
    destination = re.sub(r"\s*Delivery\s*$", "", destination, flags=re.I).strip().upper()

    header = dict(
        doc_type=doc_type, order_no=order_no, pi_no=pi_no, dn_no=dn_no,
        customer=customer,
        project=grab(r"^Project:[ \t]*(.*)$"),
        reference=re.sub(r"\s*\(FACTORY DELIVERY\)\s*$", "", grab(r"^Reference:\s*(.+)$")).strip(),
        destination=destination,
    )

    items, desc_lines, started, last_was_item = [], [], False, False
    for l in lines:
        if not started:
            if "P.O" in l:
                started = True
            continue
        if l.startswith(("Total Kg", "Total Pcs", "TOTAL", "Delivery Terms")):
            break
        m = ITEM_OC_RE.match(l)
        if m:
            w, h, q = int(m.group(3)), int(m.group(4)), int(m.group(5))
        else:
            m = ITEM_DN_RE.match(l)
            if m:
                w, h, q = int(m.group(3)), int(m.group(4)), int(m.group(5))
        if m:
            items.append(dict(
                item_no=int(m.group(1)), ref=m.group(2).strip(),
                width=w, height=h, order_qty=q,
                description="\n".join(desc_lines),
            ))
            last_was_item = True
            continue
        if l.upper().startswith("NOTES") or re.fullmatch(r"\d{8}", l):
            continue
        if last_was_item:          # a new description block starts after an item row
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
    prev_desc, span_start = None, None
    for i, r in enumerate(rows, start=1):
        a = r["width"] * r["height"] / 1_000_000
        ta = a * r["qty"]
        tot_qty += r["qty"]
        tot_area += ta
        unit_areas.add(round(a, 3))
        same = prev_desc is not None and r["description"] == prev_desc
        data.append([
            Paragraph(str(r["item_no"]), p_cellb), desc_par(r["description"]) if not same else "",
            Paragraph(r["ref"], p_ref), Paragraph(str(r["qty"]), p_cellb),
            Paragraph(str(r["width"]), p_cellb), Paragraph(str(r["height"]), p_cellb),
            Paragraph(f"{a:.2f}", p_cell), Paragraph(f"{ta:.2f}", p_cell),
        ])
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
    t2 = Table(
        [[Paragraph("TRUCK #:", sm), Paragraph(d["truck"], red), Paragraph("NET WEIGHT (KGS)", sm), "",
          Paragraph("AUTHORISED<br/>SIGNATURE", sm), ""],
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
#  3. STEP-BY-STEP SCREEN
# =====================================================================
os.makedirs(ORDERS_DIR, exist_ok=True)


def load_log():
    try:
        with open(LOG_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_log(order_no, lines):
    log = load_log()
    o = log.setdefault(str(order_no), {})
    for l in lines:
        o[str(l["item_no"])] = o.get(str(l["item_no"]), 0) + int(l["qty"])
    with open(LOG_FILE, "w", encoding="utf-8") as f:
        json.dump(log, f, indent=2)


@st.cache_data(show_spinner=False)
def _read_doc(path, mtime):
    with open(path, "rb") as f:
        h, its = parse_order_pdf(f.read())
    return h, len(its)


def load_index():
    rows = []
    for f in sorted(os.listdir(ORDERS_DIR)):
        if f.lower().endswith(".pdf"):
            path = os.path.join(ORDERS_DIR, f)
            try:
                h, n = _read_doc(path, os.path.getmtime(path))
                rows.append(dict(h, path=path, n_items=n))
            except Exception:
                pass
    return rows


def find_doc(number):
    """Find a saved document by Order no, PI no or Delivery Note no."""
    hits = [r for r in load_index() if number in (r["order_no"], r["pi_no"], r["dn_no"])]
    if not hits:
        return None
    for r in hits:                       # exact Delivery Note number first
        if r["dn_no"] == number:
            return r
    for r in hits:                       # then the full Order Confirmation
        if r["doc_type"] == "Order Confirmation":
            return r
    return hits[0]


def reset():
    for k in ("step", "order_no", "header", "items", "lines"):
        st.session_state.pop(k, None)


def go(step):
    st.session_state.step = step


st.set_page_config(page_title="Delivery Advice", layout="centered")
st.title("🚚 Delivery Advice")
page = st.sidebar.radio("Menu", ["Make Delivery Advice", "Upload Orders"])

if page == "Upload Orders":
    st.subheader("Upload Orders")
    st.write("Upload **Order Confirmation** or **Delivery Note** PDFs (many at once is fine). "
             "The app reads the Order no., PI no. and Delivery Note no. by itself. "
             "Later you can type any one of them to find the order.")
    ups = st.file_uploader("PDFs", type=["pdf"], accept_multiple_files=True)
    if ups and st.button("Save", type="primary"):
        for up in ups:
            try:
                hdr, its = parse_order_pdf(up.getvalue())
                if not hdr["order_no"]:
                    st.error(f"{up.name}: could not find an order number, not saved.")
                    continue
                if not its:
                    st.error(f"{up.name}: order {hdr['order_no']} found but no item lines, not saved.")
                    continue
                prefix = "OC" if hdr["doc_type"] == "Order Confirmation" else "DN"
                name = f"{prefix}_{hdr['dn_no'] or hdr['order_no']}.pdf"
                with open(os.path.join(ORDERS_DIR, name), "wb") as f:
                    f.write(up.getvalue())
                st.success(f"{up.name}: saved. {hdr['doc_type']} | Order {hdr['order_no']} | "
                           f"PI {hdr['pi_no'] or '-'} | Delivery Note {hdr['dn_no'] or '-'} | {len(its)} items")
            except Exception as e:
                st.error(f"{up.name}: could not read ({e}).")
    st.divider()
    st.markdown("**Saved in the system**")
    idx = load_index()
    if idx:
        st.dataframe(pd.DataFrame([{
            "Type": r["doc_type"], "Order": r["order_no"], "PI": r["pi_no"],
            "Delivery Note": r["dn_no"], "Customer": r["customer"], "Items": r["n_items"]}
            for r in idx]), hide_index=True, use_container_width=True)
    else:
        st.info("Nothing saved yet.")
    st.stop()

ss = st.session_state
ss.setdefault("step", 1)
ss.setdefault("lines", [])
st.progress({1: 0.1, 2: 0.45, 3: 0.8}[ss.step],
            text={1: "Step 1 of 3 - Order", 2: "Step 2 of 3 - Items & quantity",
                  3: "Step 3 of 3 - Details & PDF"}[ss.step])

# ---------------------------------------------------------------- STEP 1
if ss.step == 1:
    st.subheader("Which order?")
    order_in = st.text_input("Order no. / PI no. / Delivery Note no.", placeholder="e.g. 12052675",
                             max_chars=8)
    path = None
    if re.fullmatch(r"\d{8}", order_in.strip()):
        hit = find_doc(order_in.strip())
        if hit:
            path = hit["path"]
            st.success(f"Found: {hit['doc_type']}  |  Order {hit['order_no']}  |  "
                       f"PI {hit['pi_no'] or '-'}  |  Delivery Note {hit['dn_no'] or '-'}  |  "
                       f"{hit['customer']}")
        else:
            st.error(f"{order_in.strip()} not found. "
                     "Add it first in the menu on the left: **Upload Orders**.")
    elif order_in.strip():
        st.error("The number must be 8 digits.")

    if st.button("Next ➜", type="primary", disabled=path is None):
        with open(path, "rb") as f:
            ss.header, ss.items = parse_order_pdf(f.read())
        ss.order_no = ss.header["order_no"]
        ss.lines = []
        go(2)
        st.rerun()

# ---------------------------------------------------------------- STEP 2
elif ss.step == 2:
    h, items = ss.header, ss["items"]
    st.subheader(f"Order {ss.order_no}")
    st.caption(f"{h['customer']}  |  {h['project']}")
    delivered = load_log().get(str(ss.order_no), {})
    by_no = {i["item_no"]: i for i in items}

    def rem(i):
        return i["order_qty"] - int(delivered.get(str(i["item_no"]), 0))

    labels = {i["item_no"]: (f"Item {i['item_no']}  |  {i['ref']}  |  {i['width']} x {i['height']}  |  "
                             f"ordered {i['order_qty']}  |  remaining {rem(i)}") for i in items}
    st.markdown("**Which item?**")
    item_no = st.selectbox("Item", list(labels), format_func=lambda k: labels[k],
                           label_visibility="collapsed")
    st.markdown("**How much quantity?**")
    qty = st.number_input("Quantity", min_value=1, value=1, step=1, label_visibility="collapsed")
    if qty > rem(by_no[item_no]):
        st.warning(f"Only {rem(by_no[item_no])} remaining on this item "
                   f"(ordered {by_no[item_no]['order_qty']}). You can still add it.")
    if st.button("➕ Add to this delivery"):
        for l in ss.lines:
            if l["item_no"] == item_no:
                l["qty"] += int(qty)
                break
        else:
            ss.lines.append(dict(item_no=item_no, qty=int(qty)))
        st.rerun()

    if ss.lines:
        st.markdown("**On this delivery:**")
        for idx, l in enumerate(ss.lines):
            it = by_no[l["item_no"]]
            c1, c2 = st.columns([6, 1])
            c1.write(f"Item {l['item_no']}  -  {it['ref']}  -  **{l['qty']} pcs**")
            if c2.button("❌", key=f"rm{idx}"):
                ss.lines.pop(idx)
                st.rerun()
    b1, b2 = st.columns(2)
    if b1.button("⬅ Back"):
        reset()
        st.rerun()
    if b2.button("Next ➜", type="primary", disabled=not ss.lines):
        go(3)
        st.rerun()

# ---------------------------------------------------------------- STEP 3
else:
    h, items = ss.header, ss["items"]
    by_no = {i["item_no"]: i for i in items}
    st.subheader("Delivery details")
    c1, c2 = st.columns(2)
    dn_no = c1.text_input("Delivery Advice #")
    delivery_date = c2.date_input("Delivery date", date.today())
    c3, c4 = st.columns(2)
    truck = c3.text_input("Truck #")
    driver = c4.text_input("Driver", "OUTSOURCE")
    c5, c6 = st.columns(2)
    mode = c5.text_input("Mode of shipment", "OUTSOURCE")
    destination = c6.text_input("Destination", h["destination"])
    with st.expander("More (customer / project / reference / terms)"):
        customer = st.text_input("Customer", h["customer"])
        project = st.text_input("Project", h["project"])
        reference = st.text_input("Reference", h["reference"])
        terms = st.text_input("Delivery / Shipment terms", "")

    rows = []
    for l in ss.lines:
        it = by_no[l["item_no"]]
        rows.append(dict(item_no=it["item_no"], ref=it["ref"], description=it["description"],
                         qty=l["qty"], width=it["width"], height=it["height"]))
    m1, m2 = st.columns(2)
    m1.metric("Total pieces", sum(r["qty"] for r in rows))
    m2.metric("Total area (m²)", f"{sum(r['qty'] * r['width'] * r['height'] / 1e6 for r in rows):.2f}")

    d = dict(dn_no=dn_no, order_no=ss.order_no, customer=customer, project=project,
             reference=reference, destination=destination, mode=mode, terms=terms,
             delivery_date=delivery_date.strftime("%d-%b-%y"), truck=truck, driver=driver)
    pdf_bytes = build_dn_pdf(d, rows)

    b1, b2 = st.columns(2)
    if b1.button("⬅ Back"):
        go(2)
        st.rerun()
    b2.download_button("📥 Make Delivery Advice PDF", pdf_bytes, type="primary",
                       file_name=f"DELIVERY_ADVICE_{dn_no or 'NEW'}_{ss.order_no}.pdf",
                       mime="application/pdf",
                       on_click=save_log, args=(ss.order_no, list(ss.lines)))
    st.divider()
    if st.button("🆕 Start a new Delivery Advice"):
        reset()
        st.rerun()
