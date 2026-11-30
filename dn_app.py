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
    if not cust_full:
        cust_full = grab(r"^Customer\s*:\s*(.+)$")
    m = re.search(r"-\s*([A-Za-z0-9 &.]+)$", cust_full)
    customer = (m.group(1) if m else cust_full).strip()
    delivered_to = grab(r"Delivered To:[ \t]*(.*)$") or grab(r"Destination:[ \t]*(.*)$")
    destination = re.split(r"\s*[–—-]\s*", delivered_to)[0]
    destination = re.sub(r"\s*Delivery\s*$", "", destination, flags=re.I).strip().upper()

    header = dict(
        doc_type=doc_type, order_no=order_no, pi_no=pi_no, dn_no=dn_no, partial_no=partial_no,
        customer=customer,
        project=grab(r"^Project:[ \t]*(.*)$"),
        reference=re.sub(r"\s*\(FACTORY DELIVERY\)\s*$", "", grab(r"^Reference:[ \t]*(.*)$")).strip(),
        destination=destination,
    )

    # items start after the table heading "Width Height" (fallback: "Order nr." / "P.O.:")
    start = next((i for i, l in enumerate(lines) if re.match(r"width\s+height\s*$", l, re.I)), None)
    items, desc_lines, last_desc, last_was_item = [], [], "", False
    for i, l in enumerate(lines):
        if start is not None and i <= start:
            continue
        if start is None and not items and not re.match(r"(order nr|p\.o\.?:)", l, re.I) \
                and not desc_lines:
            continue
        if re.match(r"width\s+height\s*$", l, re.I):          # table heading repeated on page 2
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


def save_doc(header, items, pdf_bytes=None):
    prefix = "OC" if header["doc_type"] == "Order Confirmation" else "DN"
    name = f"{prefix}_{header.get('dn_no') or header['order_no']}"
    with open(os.path.join(ORDERS_DIR, name + ".json"), "w", encoding="utf-8") as f:
        json.dump(dict(header=header, items=items), f, ensure_ascii=False, indent=1)
    if pdf_bytes:
        with open(os.path.join(ORDERS_DIR, name + ".pdf"), "wb") as f:
            f.write(pdf_bytes)
    return name


def load_index():
    """Every saved document: .json files, plus older .pdf files that have no .json yet."""
    rows, seen = [], set()
    files = sorted(os.listdir(ORDERS_DIR))
    for f in files:
        base, ext = os.path.splitext(f)
        path = os.path.join(ORDERS_DIR, f)
        try:
            if ext.lower() == ".json":
                with open(path, encoding="utf-8") as fh:
                    d = json.load(fh)
                rows.append(dict(d["header"], path=path, n_items=len(d["items"])))
                seen.add(base)
            elif ext.lower() == ".pdf" and base + ".json" not in files:
                with open(path, "rb") as fh:
                    h, its = parse_order_pdf(fh.read())
                if h["order_no"] and its:
                    rows.append(dict(h, path=path, n_items=len(its)))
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


def find_doc(number):
    """Find a saved document by Order no, PI no or Delivery Note no."""
    hits = [r for r in load_index() if number in (r["order_no"], r["pi_no"], r["dn_no"], r.get("partial_no", ""))]
    if not hits:
        return None
    for r in hits:                       # exact Delivery Note number first
        if r["dn_no"] == number:
            return r
    for r in hits:                       # then the full Order Confirmation
        if r["doc_type"] == "Order Confirmation":
            return r
    return hits[0]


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


def reset():
    for k in ("step", "order_no", "header", "items", "lines", "grid_df", "grid_order", "grid_v"):
        st.session_state.pop(k, None)


def go(step):
    st.session_state.step = step


st.set_page_config(page_title="Delivery Advice", layout="centered")
st.title("🚚 Delivery Advice")
page = st.sidebar.radio("Menu", ["Make Delivery Advice", "Upload Orders"])

if page == "Upload Orders":
    st.subheader("Upload Orders")
    st.write("Upload **Order Confirmation** or **Delivery Note** PDFs of any customer (many at once is fine). "
             "The app reads every detail by itself and shows it to you. Check it, fix anything that is "
             "wrong, then press **Save**.")
    ups = st.file_uploader("PDFs", type=["pdf"], accept_multiple_files=True)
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
            df_it = pd.DataFrame(its, columns=["item_no", "ref", "width", "height",
                                                "order_qty", "description"])
            ed = st.data_editor(df_it, num_rows="dynamic", hide_index=True,
                                use_container_width=True, key=key + "t")
            if st.button("💾 Save", key=key + "s", type="primary"):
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
                    st.success("Saved.")
    st.divider()
    st.markdown("**Saved in the system**")
    idx = load_index()
    if idx:
        st.dataframe(pd.DataFrame([{
            "Type": r["doc_type"], "Order": r["order_no"], "PI": r["pi_no"],
            "Delivery Note": r["dn_no"], "Partial": r.get("partial_no", ""), "Customer": r["customer"],
            "Items": r["n_items"]} for r in idx]), hide_index=True, use_container_width=True)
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
    order_in = st.text_input("Order no. / PI no. / Delivery Note no. / Partial no.", placeholder="Order / PI / Delivery Note / Partial no.",
                             max_chars=8)
    path = None
    if re.fullmatch(r"\d{8}", order_in.strip()):
        hit = find_doc(order_in.strip())
        if hit:
            path = hit["path"]
            st.success(f"Found: {hit['doc_type']}  |  Order {hit['order_no']}  |  "
                       f"PI {hit['pi_no'] or '-'}  |  Delivery Note {hit['dn_no'] or '-'}  |  "
                       f"Partial {hit.get('partial_no') or '-'}  |  "
                       f"{hit['customer']}")
        else:
            st.error(f"{order_in.strip()} not found. "
                     "Add it first in the menu on the left: **Upload Orders**.")
    elif order_in.strip():
        st.error("The number must be 8 digits.")

    if st.button("Next ➜", type="primary", disabled=path is None):
        ss.header, ss.items = get_doc(hit)
        ss.order_no = ss.header["order_no"]
        ss.lines = []
        ss.pop("grid_df", None)
        go(2)
        st.rerun()

# ---------------------------------------------------------------- STEP 2
elif ss.step == 2:
    h, items = ss.header, ss["items"]
    st.subheader(f"Order {ss.order_no}")
    st.caption(f"{h['customer']}  |  {h['project']}")
    delivered = load_log().get(str(ss.order_no), {})

    def rem(i):
        return i["order_qty"] - int(delivered.get(str(i["item_no"]), 0))

    if "grid_df" not in ss or ss.get("grid_order") != ss.order_no:
        ss.grid_df = pd.DataFrame([{
            "Item": i["item_no"], "Size (W x H)": f"{i['width']} x {i['height']}", "Ref": i["ref"],
            "Ordered": i["order_qty"], "Remaining": rem(i), "Qty this DN": 0} for i in items])
        ss.grid_order, ss.grid_v = ss.order_no, 0

    def current_grid():
        """The grid including edits the user typed since the last refresh."""
        df = ss.grid_df.copy()
        state = st.session_state.get(f"grid{ss.grid_v}", {})
        for r, ch in state.get("edited_rows", {}).items():
            for c, v in ch.items():
                df.loc[int(r), c] = v
        df["Qty this DN"] = pd.to_numeric(df["Qty this DN"], errors="coerce").fillna(0).astype(int)
        return df

    def apply(df):
        ss.grid_df = df
        ss.grid_v += 1
        st.rerun()

    st.markdown("**Type the quantity next to each item you are sending.**")
    q1, q2 = st.columns([3, 2])
    rng = q1.text_input("Quick fill - item numbers", placeholder="e.g. 40-45, 49, 65",
                        help="Sets the quantity to the remaining quantity for these items.")
    b1, b2, b3 = st.columns(3)
    if b1.button("⚡ Fill these items"):
        want = parse_ranges(rng)
        df = current_grid()
        m = df["Item"].isin(want)
        df.loc[m, "Qty this DN"] = df.loc[m, "Remaining"].clip(lower=0)
        apply(df)
    if b2.button("➕ Fill ALL remaining"):
        df = current_grid()
        df["Qty this DN"] = df["Remaining"].clip(lower=0)
        apply(df)
    if b3.button("🧹 Clear all"):
        df = current_grid()
        df["Qty this DN"] = 0
        apply(df)

    n = len(ss.grid_df)
    edited = st.data_editor(
        ss.grid_df, hide_index=True, use_container_width=True, key=f"grid{ss.grid_v}",
        height=int(min(640, 36 * (n + 1) + 4)),
        disabled=["Item", "Size (W x H)", "Ref", "Ordered", "Remaining"],
        column_config={"Qty this DN": st.column_config.NumberColumn(min_value=0, step=1, required=True)},
    )
    edited = edited.copy()
    edited["Qty this DN"] = pd.to_numeric(edited["Qty this DN"], errors="coerce").fillna(0).astype(int)
    chosen = edited[edited["Qty this DN"] > 0]

    by_no = {i["item_no"]: i for i in items}
    tot_q = int(chosen["Qty this DN"].sum())
    tot_a = sum(r["Qty this DN"] * by_no[r["Item"]]["width"] * by_no[r["Item"]]["height"] / 1e6
                for _, r in chosen.iterrows())
    m1, m2, m3 = st.columns(3)
    m1.metric("Items selected", len(chosen))
    m2.metric("Total pieces", tot_q)
    m3.metric("Total area (m²)", f"{tot_a:.2f}")
    over = chosen[chosen["Qty this DN"] > chosen["Remaining"]]
    if not over.empty:
        st.warning("More than the remaining quantity for item(s): " + ", ".join(map(str, over["Item"])))
    if delivered and st.button("Reset 'delivered' record of this order"):
        log = load_log()
        log.pop(str(ss.order_no), None)
        with open(LOG_FILE, "w", encoding="utf-8") as f:
            json.dump(log, f, indent=2)
        ss.pop("grid_df", None)
        st.rerun()

    c1, c2 = st.columns(2)
    if c1.button("⬅ Back"):
        reset()
        st.rerun()
    if c2.button("Next ➜", type="primary", disabled=chosen.empty):
        ss.lines = [dict(item_no=int(r["Item"]), qty=int(r["Qty this DN"])) for _, r in chosen.iterrows()]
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
    c5, c6 = st.columns(2)
    mode = c5.selectbox("Mode of shipment", ["OUTSOURCE", "IKK TRUCK", "EX FACTORY"])
    destination = c6.text_input("Destination", h["destination"])
    c3, c4 = st.columns(2)
    truck = c3.text_input("Truck #")
    driver = c4.text_input("Driver", "OUTSOURCE" if mode == "OUTSOURCE" else "", key=f"driver_{mode}")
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
