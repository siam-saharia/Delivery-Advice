import base64
import hashlib
import hmac
import io
import json
import os
import re
import shutil
import secrets
import zipfile
from datetime import date, datetime, timedelta

import pandas as pd
import pdfplumber
import streamlit as st
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas as rl_canvas
from reportlab.platypus import (
    BaseDocTemplate,
    Frame,
    PageTemplate,
    Paragraph,
    Table,
    TableStyle,
)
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
SIGN_IMG = next(
    (p for p in (_find_img("signature.png"), _find_img("signature.jpg")) if os.path.exists(p)),
    "",
)
BG_IMG = next(
    (
        p
        for name in (
            "bg.webp",
            "bg.jpg",
            "bg.jpeg",
            "bg.png",
            "unnamed.webp",
            "unnamed_e0f4a1a1.webp",
        )
        for p in (_find_img(name),)
        if os.path.exists(p)
    ),
    "",
)

ORDERS_DIR = os.path.join(HERE, "orders")
ADVICES_DIR = os.path.join(HERE, "advices")
AUTH_FILE = os.path.join(HERE, "auth_config.json")
DA_COUNTER_FILE = os.path.join(HERE, "da_counter.json")
DA_START_NO = 20000644
os.makedirs(ORDERS_DIR, exist_ok=True)
os.makedirs(ADVICES_DIR, exist_ok=True)
TRASH_DIR = os.path.join(HERE, "trash")
TRASH_DAYS = 30
os.makedirs(TRASH_DIR, exist_ok=True)
SIGNED_DNS_DIR = os.path.join(HERE, "signed_dns")
os.makedirs(SIGNED_DNS_DIR, exist_ok=True)

FOOT_H = 78.3
PW, PH = letter
LM, RM = 52.4, 43.2
TOP_MARGIN = 224
COLS = [34, 116.5, 138, 34, 44, 48.3, 43.2, 58.3]
TABLE_W = sum(COLS)

MODES = ["OUTSOURCE", "IKK TRUCK", "EX FACTORY"]
SIGNERS = ["EMPTY", "SIAM HOSSAIN"]
ss = st.session_state


# =====================================================================
#  0. AUTHENTICATION & ACCESS CONTROL (Admin vs User)
# =====================================================================
def _hash_password(password: str):
    salt = secrets.token_hex(16)
    derived = hashlib.scrypt(
        password.encode("utf-8"),
        salt=bytes.fromhex(salt),
        n=16384,
        r=8,
        p=1,
        dklen=64,
    ).hex()
    return {"salt": salt, "hash": derived}


def _verify_hash(password: str, stored: dict) -> bool:
    salt = (stored or {}).get("salt", "")
    target_hex = (stored or {}).get("hash", "")
    if not salt or not target_hex:
        return False
    try:
        derived = hashlib.scrypt(
            password.encode("utf-8"),
            salt=bytes.fromhex(salt),
            n=16384,
            r=8,
            p=1,
            dklen=64,
        )
        return hmac.compare_digest(derived, bytes.fromhex(target_hex))
    except Exception:
        return False


_LEGACY_REMOVED_USERS = {"ABI", "EBAD"}


def _strip_legacy_users(users: dict) -> dict:
    return {
        k: v
        for k, v in (users or {}).items()
        if str(k).strip().upper() not in _LEGACY_REMOVED_USERS
    }


def _read_auth_store():
    if not os.path.exists(AUTH_FILE):
        return {"users": {}}
    try:
        with open(AUTH_FILE, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        raw["users"] = _strip_legacy_users(raw.get("users") or {})
        return raw
    except Exception:
        return {"users": {}}


def _write_auth_store(store: dict):
    clean = {
        "admin": store.get("admin"),
        "admin_name": store.get("admin_name", ""),
        "admin_updated_at": store.get("admin_updated_at", ""),
        "users": _strip_legacy_users(store.get("users") or {}),
        "updated_at": datetime.now().isoformat(timespec="seconds"),
    }
    with open(AUTH_FILE, "w", encoding="utf-8") as fh:
        json.dump(clean, fh, ensure_ascii=False, indent=2)


def _env_unlock_code() -> str:
    for key in ("UNLOCK_CODE", "ADMIN_PASSWORD"):
        val = (os.environ.get(key) or "").strip()
        if val:
            return val
    for key in ("UNLOCK_CODE", "ADMIN_PASSWORD"):
        try:
            val = str(st.secrets.get(key, "")).strip()
            if val:
                return val
        except Exception:
            pass
    return ""


def _env_admin_password() -> str:
    return _env_unlock_code()


def _env_admin_name() -> str:
    nm = (os.environ.get("ADMIN_NAME") or "").strip()
    if nm:
        return nm
    try:
        return str(st.secrets.get("ADMIN_NAME", "")).strip()
    except Exception:
        return ""


def _const_time_eq(a: str, b: str) -> bool:
    return hmac.compare_digest(
        hashlib.sha256(a.encode("utf-8")).digest(),
        hashlib.sha256(b.encode("utf-8")).digest(),
    )


def auth_needs_setup() -> bool:
    if _env_unlock_code():
        return False
    store = _read_auth_store()
    admin_entry = store.get("admin") or {}
    return not bool(admin_entry.get("hash"))


def setup_initial_admin(admin_name: str, admin_password: str):
    clean_name = (admin_name or "").strip() or "SIAM"
    clean_pw = (admin_password or "").strip()
    if len(clean_pw) < 4:
        raise ValueError("Unlock code must be at least 4 characters.")
    store = _read_auth_store()
    store["admin_name"] = clean_name
    store["admin"] = _hash_password(clean_pw)
    store["admin_updated_at"] = datetime.now().isoformat(timespec="seconds")
    _write_auth_store(store)


def authenticate_unlock_code(code: str):
    clean = (code or "").strip()
    if not clean:
        return None
    store = _read_auth_store()
    admin_display = _env_admin_name() or store.get("admin_name") or "SIAM"

    env_code = _env_unlock_code()
    if env_code and _const_time_eq(clean, env_code):
        return {"name": admin_display, "role": "admin"}

    if _verify_hash(clean, store.get("admin") or {}):
        return {"name": admin_display, "role": "admin"}

    for key, user_entry in (store.get("users") or {}).items():
        if _verify_hash(clean, user_entry):
            return {"name": user_entry.get("name", key), "role": "user"}

    return None


def _bg_data_uri() -> str:
    if not BG_IMG or not os.path.exists(BG_IMG):
        return ""
    ext = os.path.splitext(BG_IMG)[1].lower().lstrip(".")
    mime = "image/webp" if ext == "webp" else "image/png" if ext == "png" else "image/jpeg"
    with open(BG_IMG, "rb") as fh:
        b64 = base64.b64encode(fh.read()).decode("ascii")
    return f"data:{mime};base64,{b64}"


def _render_dispatch_logo_html() -> str:
    return """
    <div style="display:flex;align-items:center;gap:14px;margin-bottom:20px;">
      <div style="width:46px;height:46px;border-radius:14px;background:rgba(245,158,11,0.18);
                  border:1px solid rgba(255,255,255,0.28);display:flex;align-items:center;
                  justify-content:center;box-shadow:inset 0 1px 0 rgba(255,255,255,0.28);">
        <svg width="28" height="28" viewBox="0 0 32 32" fill="none" aria-hidden="true">
          <rect x="3" y="8" width="16" height="12" rx="2.5" stroke="#FBBF24" stroke-width="2"/>
          <path d="M19 12H25L28 16V20H19V12Z" stroke="#FBBF24" stroke-width="2" stroke-linejoin="round"/>
          <circle cx="9" cy="22.5" r="2.2" fill="#38BDF8">
            <animate attributeName="r" values="2.0;2.5;2.0" dur="1.6s" repeatCount="indefinite"/>
          </circle>
          <circle cx="23" cy="22.5" r="2.2" fill="#38BDF8">
            <animate attributeName="r" values="2.0;2.5;2.0" dur="1.6s" begin="0.4s" repeatCount="indefinite"/>
          </circle>
          <path d="M5 12H16" stroke="#38BDF8" stroke-width="1.8" stroke-linecap="round">
            <animate attributeName="x1" values="5;10;5" dur="2.2s" repeatCount="indefinite"/>
            <animate attributeName="opacity" values="0.3;1;0.3" dur="2.2s" repeatCount="indefinite"/>
          </path>
          <path d="M6 15.5H13" stroke="#FBBF24" stroke-width="1.5" stroke-linecap="round">
            <animate attributeName="opacity" values="0.25;0.95;0.25" dur="1.8s" begin="0.5s" repeatCount="indefinite"/>
          </path>
        </svg>
      </div>
      <div>
        <div style="font-size:20px;font-weight:700;color:#FFFFFF;letter-spacing:-0.02em;">
          Delivery Advice
        </div>
        <div style="font-size:12px;color:rgba(255,255,255,0.72);">
          Glass Dispatch &amp; Order Ledger
        </div>
      </div>
    </div>
    """


def _handle_smjdgska_unlock():
    raw = (ss.get("smjdgska_code") or "").strip()
    ss["smjdgska_code"] = ""
    if len(raw) < 4:
        return
    if auth_needs_setup():
        try:
            admin_name = _env_admin_name() or "SIAM"
            setup_initial_admin(admin_name, raw)
            ss["auth_user"] = {"name": admin_name, "role": "admin"}
        except Exception:
            pass
        return
    user = authenticate_unlock_code(raw)
    if user:
        ss["auth_user"] = user


def render_login_gate():
    st.markdown(
        """
        <style>
          html, body, [data-testid="stAppViewContainer"], [data-testid="stMain"] {
            background: #161513 !important;
          }
          [data-testid="stHeader"],
          [data-testid="stToolbar"],
          [data-testid="stSidebar"],
          #MainMenu,
          footer {
            display: none !important;
          }
          .block-container {
            max-width: 572px !important;
            padding: 10vh 16px 24px 16px !important;
          }
          [data-testid="stAppViewContainer"] .block-container [data-testid="stVerticalBlockBorderWrapper"] {
            background: #3B181A !important;
            border: 1px solid #5A2428 !important;
            border-radius: 6px !important;
            padding: 20px 24px !important;
            box-shadow: 0 12px 32px rgba(0, 0, 0, 0.45) !important;
          }
          [data-testid="stAppViewContainer"] .block-container [data-testid="stVerticalBlockBorderWrapper"] > div {
            gap: 0px !important;
          }
          [data-testid="stAppViewContainer"] .block-container [data-testid="stVerticalBlockBorderWrapper"] [data-testid="stVerticalBlockBorderWrapper"] {
            background: #341416 !important;
            border: 1px solid #742F34 !important;
            border-radius: 6px !important;
            padding: 12px 16px !important;
            box-shadow: none !important;
            margin-top: 8px !important;
          }
          .da-err-text {
            font-family: "Source Sans Pro", -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
            font-size: 13.5px;
            line-height: 1.6;
            color: #F1A7AA;
            margin: 0;
          }
          .da-err-text strong {
            color: #F6B7BA;
            font-weight: 600;
          }
          .da-err-tb-label {
            font-family: "Source Sans Pro", -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
            font-size: 13.5px;
            line-height: 1.5;
            color: #F1A7AA;
            margin: 16px 0 0 0;
          }
          .da-tb-line {
            font-family: "Source Code Pro", "JetBrains Mono", ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
            font-size: 13px;
            line-height: 1.55;
            color: #EFA3A6;
            white-space: pre-wrap;
            word-break: break-word;
            margin: 0;
          }
          .da-tb-prompt {
            font-family: "Source Code Pro", "JetBrains Mono", ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
            font-size: 13px;
            line-height: 1.55;
            color: #EFA3A6;
            white-space: pre;
            margin: 0;
          }
          [data-testid="stAppViewContainer"] [data-testid="stHorizontalBlock"] {
            gap: 0px !important;
            align-items: center !important;
          }
          [data-testid="stAppViewContainer"] [data-testid="column"] {
            padding: 0px !important;
          }
          [data-testid="stAppViewContainer"] div[data-testid="stTextInput"] {
            margin: 0 !important;
          }
          [data-testid="stAppViewContainer"] div[data-testid="stTextInput"] > div,
          [data-testid="stAppViewContainer"] div[data-testid="stTextInput"] div[data-baseweb="input"],
          [data-testid="stAppViewContainer"] div[data-testid="stTextInput"] div[data-baseweb="base-input"] {
            background: transparent !important;
            border: none !important;
            box-shadow: none !important;
            padding: 0 !important;
            min-height: 0 !important;
            height: 22px !important;
          }
          [data-testid="stAppViewContainer"] div[data-testid="stTextInput"] input {
            background: transparent !important;
            border: none !important;
            outline: none !important;
            box-shadow: none !important;
            color: #EFA3A6 !important;
            caret-color: rgba(239, 163, 166, 0.5) !important;
            font-family: "Source Code Pro", "JetBrains Mono", ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace !important;
            font-size: 13px !important;
            line-height: 1.55 !important;
            padding: 0 2px !important;
            height: 22px !important;
          }
          [data-testid="stAppViewContainer"] div[data-testid="stTextInput"] button,
          [data-testid="InputInstructions"] {
            display: none !important;
          }
        </style>
        """,
        unsafe_allow_html=True,
    )

    with st.container(border=True):
        st.markdown(
            """
            <p class="da-err-text">
              <strong>NameError:</strong> This app has encountered an error. The original error message is
              redacted to prevent data leaks. Full error details have been recorded in the logs (if you&#39;re
              on Streamlit Cloud, click on &#39;Manage app&#39; in the lower right of your app).
            </p>
            <p class="da-err-tb-label">Traceback:</p>
            """,
            unsafe_allow_html=True,
        )
        with st.container(border=True):
            st.markdown(
                '<div class="da-tb-line">File "/mount/src/delivery-advice/dn_app.py", line 9, in &lt;module&gt;</div>',
                unsafe_allow_html=True,
            )
            c_lbl, c_inp = st.columns([0.25, 0.75])
            with c_lbl:
                st.markdown(
                    '<div class="da-tb-prompt">    smjdgska:</div>',
                    unsafe_allow_html=True,
                )
            with c_inp:
                st.text_input(
                    "smjdgska",
                    type="password",
                    label_visibility="collapsed",
                    key="smjdgska_code",
                    on_change=_handle_smjdgska_unlock,
                    autocomplete="off",
                )


# =====================================================================
#  1. READ THE ORDER CONFIRMATION / DELIVERY NOTE PDF
# =====================================================================
ITEM_START_RE = re.compile(r"^(\d{1,4})\s+ref:\s*(.*)$", re.I)
ITEM_NOREF_RE = re.compile(r"^(\d{1,4})\s+(\d{2,5}\s*[xX×]\s*\d{2,5}.*)$")
DIM_RE = re.compile(r"(\d{2,5})\s*[xX×]\s*(\d{2,5})")
FOOTER_RE = re.compile(
    r"^(total\b|subtotal\b|pos\.|doc#|vat\b|tax\b|delivery terms|despatch|dispatch|customer approval|factory manager|page\b)",
    re.I,
)
PSQM_RE = re.compile(r"([\d,]+(?:\.\d+)?)\s*/\s*(?:sqm|sq\.?m|m2|m²)\b", re.I)


def parse_item_line(line):
    m = ITEM_START_RE.match(line)
    if m:
        rest = m.group(2)
    else:
        m = ITEM_NOREF_RE.match(line)
        if not m:
            return None
        rest = m.group(2)
    d = DIM_RE.search(rest)
    if not d:
        return None
    ref = rest[: d.start()].strip()
    ref = re.sub(r"\s+[\d,]+\.\d{2}$", "", ref).strip()
    after_str = rest[d.end() :].strip()
    after = after_str.split()
    qty = next((int(t) for t in after if re.fullmatch(r"\d+", t)), 1)
    price_sqm = 0.0
    line_amount = 0.0
    mp = PSQM_RE.search(after_str)
    if mp:
        try:
            price_sqm = float(mp.group(1).replace(",", ""))
        except Exception:
            price_sqm = 0.0
        ma = re.search(r"([\d,]+(?:\.\d+)?)", after_str[mp.end() :])
        if ma:
            try:
                line_amount = float(ma.group(1).replace(",", ""))
            except Exception:
                line_amount = 0.0
    if line_amount <= 0 and price_sqm > 0:
        w_mm, h_mm = int(d.group(1)), int(d.group(2))
        line_amount = round((w_mm * h_mm / 1_000_000) * qty * price_sqm, 2)
    return dict(
        item_no=int(m.group(1)),
        ref=ref,
        width=int(d.group(1)),
        height=int(d.group(2)),
        order_qty=qty,
        price_sqm=round(price_sqm, 2),
        line_amount=round(line_amount, 2),
    )


def customer_by_position(page):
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
        has_colon = w["text"].strip().endswith(":") or (
            same_line_next and nxt["text"].startswith(":")
        )
        if not has_colon:
            continue
        if label is None or w["top"] < label["top"]:
            label = w
    if label is None:
        return ""
    right = [
        w
        for w in words
        if w is not label
        and abs(w["top"] - label["top"]) < 3
        and w["x0"] >= label["x1"] - 1
        and w["text"].strip() != ":"
    ]
    if right:
        return " ".join(w["text"] for w in sorted(right, key=lambda w: w["x0"]))
    below = [
        w
        for w in words
        if label["bottom"] - 1 < w["top"] < label["bottom"] + 24
        and w["x0"] >= label["x0"] - 15
    ]
    if not below:
        return ""
    first = min(w["top"] for w in below)
    line = [w for w in below if abs(w["top"] - first) < 3]
    return " ".join(w["text"] for w in sorted(line, key=lambda w: w["x0"]))


@st.cache_data(show_spinner=False)
def parse_order_pdf(blob: bytes):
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

    order_no = (
        first_with("12")
        or grab(r"Original\s*Order\s*Nr\.?:?\s*(\d{8})")
        or grab(r"ORDER CONFIRMATION:\s*(\d{8})")
        or grab(r"Order nr\.?\s*(\d{8})")
    )
    dn_no = first_with("17") or grab(r"DELIVERY NOTE\s*Nr\.?\s*(\d{8})")
    pi_no = (
        first_with("11")
        or grab(r"PI#\s*(\d{8})")
        or grab(r"Refering Document:\s*(\d{8})")
    )
    partial_no = first_with("18")

    cust_full = ""
    for i, l in enumerate(lines):
        if re.match(r"customer\s*:?\s*$", l, re.I) and i + 1 < len(lines):
            cust_full = lines[i + 1]
            break
    if cust_layout:
        cust_full = cust_layout
    if not cust_full:
        cust_full = grab(r"^Customer\s*:\s*(.+)$")
    m = re.search(r"\)\s*-\s*([A-Za-z0-9 &.]+)$", cust_full)
    customer = (m.group(1) if m else cust_full).strip()
    delivered_to = grab(r"Delivered To:[ \t]*(.*)$") or grab(r"Destination:[ \t]*(.*)$")
    destination = re.split(r"\s*[–—-]\s*", delivered_to)[0]
    destination = re.sub(r"\s*Delivery\s*$", "", destination, flags=re.I).strip().upper()

    total_kg = 0.0
    for m_w in re.finditer(r"total\s*kgs?\.?\s*:?\s*([\d,]+(?:\.\d+)?)", text, re.I):
        try:
            total_kg = max(total_kg, float(m_w.group(1).replace(",", "")))
        except Exception:
            pass
    if not total_kg:
        for m_w in re.finditer(r"([\d,]+(?:\.\d+)?)\s*kgs?\b", text, re.I):
            try:
                total_kg = max(total_kg, float(m_w.group(1).replace(",", "")))
            except Exception:
                pass
    if not total_kg:
        m_tot = re.search(
            r"(?:total\s*(?:net|gross)?\s*weight|net\s*weight|gross\s*weight)\s*:?\s*([\d,]+(?:\.\d+)?)",
            text,
            re.I,
        )
        if m_tot:
            try:
                total_kg = float(m_tot.group(1).replace(",", ""))
            except Exception:
                pass

    subtotal_sar = vat_amt_sar = total_amt_sar = 0.0
    vat_pct = 15.0
    for m_t in re.finditer(
        r"([\d,]+\.\d{2})\s+(15(?:\.0+)?|5(?:\.0+)?|0(?:\.0+)?)\s+([\d,]+\.\d{2})\s+([\d,]+\.\d{2})",
        text,
    ):
        try:
            s_v = float(m_t.group(1).replace(",", ""))
            p_v = float(m_t.group(2))
            t_v = float(m_t.group(3).replace(",", ""))
            tot_v = float(m_t.group(4).replace(",", ""))
            if abs((s_v + t_v) - tot_v) <= 1.0:
                subtotal_sar, vat_pct, vat_amt_sar, total_amt_sar = s_v, p_v, t_v, tot_v
        except Exception:
            pass

    HEAD_RE = re.compile(r"width\s+height\b", re.I)
    start = next((i for i, l in enumerate(lines) if HEAD_RE.match(l)), None)
    started = start is not None
    items, desc_lines, last_desc, last_was_item = [], [], "", False
    pending_item_no = ""
    for i, l in enumerate(lines):
        if start is not None:
            if i <= start:
                continue
        elif not started:
            if re.match(r"(order nr|p\.o\.?:)", l, re.I):
                started = True
            continue
        if HEAD_RE.match(l):
            desc_lines, last_was_item, pending_item_no = [], False, ""
            continue
        it = parse_item_line(l)
        if not it and pending_item_no and DIM_RE.match(l):
            it = parse_item_line(f"{pending_item_no} {l}")
            pending_item_no = ""
        if it:
            pending_item_no = ""
            if not it["ref"] and items:
                it["ref"] = items[-1]["ref"]
            it["description"] = "\n".join(desc_lines) or last_desc
            if desc_lines:
                last_desc = it["description"]
            items.append(it)
            last_was_item = True
            continue
        if re.fullmatch(r"\d{1,4}(?:\s+ref:)?", l, re.I):
            pending_item_no = l
            continue
        if (
            l.upper().startswith("NOTES")
            or re.fullmatch(r"\d{8}", l)
            or FOOTER_RE.match(l)
            or re.match(
                r"(original\s*(order|:)|order nr|p\.o\.?:|item\s+description)", l, re.I
            )
            or re.fullmatch(r"[\d.]+", l)
        ):
            continue
        pending_item_no = ""
        if last_was_item:
            desc_lines, last_was_item = [], False
        if l.upper().startswith(("DOWSIL", "SEALANT")):
            continue
        desc_lines.append(re.sub(r"^\d+\s+(?=DGU)", "", l))

    if subtotal_sar <= 0 and items:
        subtotal_sar = round(sum(float(it.get("line_amount") or 0) for it in items), 2)
    if subtotal_sar > 0 and total_amt_sar <= 0:
        vat_amt_sar = round(subtotal_sar * (vat_pct / 100.0), 2)
        total_amt_sar = round(subtotal_sar + vat_amt_sar, 2)

    header = dict(
        doc_type=doc_type,
        order_no=order_no,
        pi_no=pi_no,
        dn_no=dn_no,
        partial_no=partial_no,
        customer=customer,
        project=grab(r"^Project:[ \t]*(.*)$"),
        reference=re.sub(
            r"\s*\((?:FACTORY\s+)?DELIVER[A-Z ]*\)?\s*$",
            "",
            grab(r"^Reference:[ \t]*(.*)$"),
            flags=re.I,
        ).strip(),
        destination=destination,
        weight_kg=total_kg,
        subtotal_sar=round(subtotal_sar, 2),
        vat_pct=vat_pct,
        vat_amount_sar=round(vat_amt_sar, 2),
        total_amount_sar=round(total_amt_sar, 2),
    )
    return header, items


# =====================================================================
#  2. BUILD THE DELIVERY ADVICE PDF (same layout as the factory form)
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
            by_txt = getattr(self, "_prepared_by", "")
            if by_txt:
                self.setFont("Helvetica", 7.5)
                self.drawString(LM, 98, f"Delivery Advice by: {by_txt}")
            self.setFont("Helvetica", 8)
            self.drawCentredString(PW / 2, 98, f"Page {self._pageNumber} of {n}")
            super().showPage()
        super().save()


def _box(c, x, y_top, w, h, lw=0.8):
    c.setLineWidth(lw)
    c.rect(x, PH - y_top - h, w, h)


def draw_header(c, doc, d):
    c._prepared_by = d.get("by_text", "")
    x0, x1 = LM, PW - RM
    if os.path.exists(HEADER_IMG):
        c.drawImage(HEADER_IMG, x0, PH - 22 - 96.8, width=TABLE_W, height=96.8)
    if os.path.exists(FOOTER_IMG):
        c.drawImage(FOOTER_IMG, x0, 12, width=TABLE_W, height=FOOT_H)
    _box(c, 203, 130, 216, 21)
    c.setFont("Helvetica", 13)
    c.drawCentredString(311, PH - 145, "DELIVERY ADVICE")
    c.setFont("Helvetica-Bold", 13)
    c.drawCentredString(443, PH - 145, "#")
    _box(c, 467, 130, 102, 21)
    c.setFont("Helvetica", 13)
    c.drawCentredString(518, PH - 145, str(d["dn_no"]))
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
    ps = lambda n, **k: ParagraphStyle(
        n, fontName=k.pop("fontName", "Helvetica"), alignment=TA_CENTER, **k
    )
    p_desc = ps("d", fontSize=5.4, leading=7.0, fontName="Helvetica-Bold")
    p_ref = ps("r", fontSize=8, leading=9.5, fontName="Helvetica-Bold")
    p_head = ps("h", fontSize=8, leading=9, fontName="Helvetica-Bold")
    p_cell = ps("c", fontSize=8, leading=9)
    p_cellb = ps("cb", fontSize=8, leading=9, fontName="Helvetica-Bold")

    def desc_par(t):
        return Paragraph(t.replace("\n", "<br/>").replace("&", "&amp;"), p_desc)

    data = [
        [
            Paragraph("ITEM", p_head),
            Paragraph("DESCRIPTION", p_head),
            Paragraph("REF", p_head),
            Paragraph("QTY.", p_head),
            Paragraph("WIDTH", p_head),
            Paragraph("HEIGHT", p_head),
            Paragraph("AREA<br/>(mm)", p_head),
            Paragraph("T.AREA<br/>(mm)", p_head),
        ]
    ]
    style = [
        ("GRID", (0, 0), (-1, -1), 0.8, colors.black),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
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
        data.append(
            [
                Paragraph(str(r["item_no"]), p_cellb),
                desc_par(r["description"]) if not same else "",
                Paragraph(r["ref"], p_ref),
                Paragraph(str(r["qty"]), p_cellb),
                Paragraph(str(r["width"]), p_cellb),
                Paragraph(str(r["height"]), p_cellb),
                Paragraph(f"{a:.2f}", p_cell),
                Paragraph(f"{ta:.2f}", p_cell),
            ]
        )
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
    data.append(
        [
            "",
            Paragraph("Total Items", big),
            "",
            Paragraph(str(int(tot_qty)), big2),
            "",
            "",
            Paragraph(tot_unit, p_cell),
            Paragraph(f"{tot_area:.2f}", p_cellb),
        ]
    )
    style += [
        ("SPAN", (1, len(data) - 1), (2, len(data) - 1)),
        ("SPAN", (3, len(data) - 1), (5, len(data) - 1)),
    ]
    main = Table(data, colWidths=COLS, style=TableStyle(style), repeatRows=1)

    red = ParagraphStyle("red", fontName="Helvetica", fontSize=9, alignment=TA_CENTER, textColor=colors.red)
    sm = ParagraphStyle("sm", fontName="Helvetica", fontSize=6.5, leading=8)
    smc = ParagraphStyle("smc", fontName="Helvetica", fontSize=7.5, alignment=TA_CENTER)
    sig = (d.get("signature") or "").strip()
    if sig and SIGN_IMG:
        iw, ih = ImageReader(SIGN_IMG).getSize()
        k = min(88 / iw, 22 / ih)
        sig_cell = RLImage(SIGN_IMG, width=iw * k, height=ih * k)
    elif sig:
        sig_cell = Paragraph(
            sig,
            ParagraphStyle(
                "sig",
                fontName="Times-BoldItalic",
                fontSize=11,
                leading=12,
                alignment=TA_CENTER,
                textColor=colors.HexColor("#1f3fbf"),
            ),
        )
    else:
        sig_cell = ""
    nw_txt = str(d.get("net_weight") or "").strip()
    gw_txt = str(d.get("gross_weight") or "").strip()
    amt_note = str(d.get("amount_note") or "").strip()
    t2 = Table(
        [
            [
                Paragraph("TRUCK #:", sm),
                Paragraph(d["truck"], red),
                Paragraph("NET WEIGHT (KGS)", sm),
                Paragraph(nw_txt, p_cellb) if nw_txt else "",
                Paragraph("AUTHORISED<br/>SIGNATURE", sm),
                sig_cell,
            ],
            [
                Paragraph("DRIVER", sm),
                Paragraph(d["driver"], red),
                Paragraph("GROSS WEIGHT (KGS)", sm),
                Paragraph(gw_txt, p_cellb) if gw_txt else "",
                "",
                "",
            ],
            [Paragraph(amt_note or "-", smc), "", "", "", "", ""],
        ],
        colWidths=[34, 116.5, 172, 44, 57, 92.8],
        style=TableStyle(
            [
                ("GRID", (0, 0), (-1, -1), 0.8, colors.black),
                ("SPAN", (4, 0), (4, 1)),
                ("SPAN", (5, 0), (5, 1)),
                ("SPAN", (0, 2), (-1, 2)),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("TOPPADDING", (0, 0), (-1, -1), 1.5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 1.5),
                ("LEFTPADDING", (0, 0), (-1, -1), 2),
                ("RIGHTPADDING", (0, 0), (-1, -1), 2),
            ]
        ),
    )
    t3 = Table(
        [[Paragraph("NAME", smc), Paragraph("SIGNATURE", smc), Paragraph("DATE", smc)]],
        colWidths=[150.5, 216, 149.8],
        rowHeights=[52],
        style=TableStyle(
            [
                ("GRID", (0, 0), (-1, -1), 0.8, colors.black),
                ("VALIGN", (0, 0), (-1, -1), "BOTTOM"),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
            ]
        ),
    )

    buf = io.BytesIO()
    doc = BaseDocTemplate(
        buf,
        pagesize=letter,
        leftMargin=LM,
        rightMargin=RM,
        topMargin=TOP_MARGIN,
        bottomMargin=108,
        title=f"Delivery Advice {d['dn_no']}",
    )
    frame = Frame(
        LM, 108, TABLE_W, PH - TOP_MARGIN - 108, leftPadding=0, rightPadding=0, topPadding=0, bottomPadding=0
    )
    doc.addPageTemplates([PageTemplate(id="p", frames=[frame], onPage=lambda c, dc: draw_header(c, dc, d))])
    doc.build([main, t2, t3], canvasmaker=NumberedCanvas)
    return buf.getvalue()


# =====================================================================
#  3. DATABASE (MERGED BY ORIGINAL ORDER NR. 120... + SAVED ADVICES)
# =====================================================================
def _merge_sources(order_no: str, sources: list, manual_items=None):
    dn_nos = sorted({s.get("dn_no", "") for s in sources if s.get("dn_no")})
    partial_nos = sorted({s.get("partial_no", "") for s in sources if s.get("partial_no")})
    pi_nos = sorted({s.get("pi_no", "") for s in sources if s.get("pi_no")})
    doc_types = list(dict.fromkeys(s.get("doc_type", "Delivery Note") for s in sources if s.get("doc_type")))
    latest = sources[-1] if sources else {}

    oc_apc, oc_rate, oc_vat = _extract_source_price_maps(sources)

    header = {
        "doc_type": " + ".join(doc_types) if len(doc_types) > 1 else latest.get("doc_type", "Delivery Note"),
        "order_no": order_no,
        "pi_no": pi_nos[0] if pi_nos else "",
        "dn_no": ", ".join(dn_nos),
        "partial_no": ", ".join(partial_nos),
        "dn_nos": dn_nos,
        "partial_nos": partial_nos,
        "pi_nos": pi_nos,
        "customer": next((s.get("customer", "") for s in sources if s.get("customer")), ""),
        "project": next((s.get("project", "") for s in sources if s.get("project")), ""),
        "reference": next((s.get("reference", "") for s in sources if s.get("reference")), ""),
        "destination": next((s.get("destination", "") for s in sources if s.get("destination")), ""),
        "vat_pct": oc_vat,
    }

    if manual_items is not None:
        merged_items = [dict(it) for it in manual_items]
    else:
        dn_sources = [s for s in sources if s.get("doc_type") == "Delivery Note" or s.get("dn_no")]
        active_sources = dn_sources if dn_sources else sources[-1:]
        by_item = {}
        for src in active_sources:
            for it in src.get("items", []):
                ino = int(it["item_no"])
                qty = int(it.get("order_qty", 0))
                contrib = {
                    "source_id": src["source_id"],
                    "dn_no": src.get("dn_no", ""),
                    "partial_no": src.get("partial_no", ""),
                    "doc_type": src.get("doc_type", ""),
                    "qty": qty,
                }
                if ino in by_item:
                    by_item[ino]["order_qty"] += qty
                    if not by_item[ino]["ref"] and it.get("ref"):
                        by_item[ino]["ref"] = it["ref"]
                    if not by_item[ino]["description"] and it.get("description"):
                        by_item[ino]["description"] = it["description"]
                    by_item[ino]["sources"].append(contrib)
                else:
                    by_item[ino] = {
                        "item_no": ino,
                        "ref": str(it.get("ref", "")),
                        "width": int(it["width"]),
                        "height": int(it["height"]),
                        "order_qty": qty,
                        "price_sqm": float(it.get("price_sqm") or oc_rate.get(ino, 0.0) or 0),
                        "amount_per_pc": float(oc_apc.get(ino, 0.0) or 0),
                        "line_amount": float(it.get("line_amount") or 0),
                        "description": str(it.get("description", "")),
                        "sources": [contrib],
                    }
        for ino, itm in by_item.items():
            if not itm.get("price_sqm") and ino in oc_rate:
                itm["price_sqm"] = oc_rate[ino]
            if not itm.get("amount_per_pc") and ino in oc_apc:
                itm["amount_per_pc"] = oc_apc[ino]
            if not itm.get("line_amount") and itm.get("amount_per_pc"):
                itm["line_amount"] = round(itm["amount_per_pc"] * itm["order_qty"], 2)
        merged_items = [by_item[k] for k in sorted(by_item)]

    return {
        "doc_id": f"ORD_{order_no}",
        "header": header,
        "items": merged_items,
        "sources": sources,
        "manual_override": manual_items is not None,
        "updated_at": datetime.now().isoformat(timespec="seconds"),
    }


def save_doc(header, items, pdf_bytes=None):
    order_no = str(header["order_no"]).strip()
    prefix = {"Order Confirmation": "OC", "Work Order": "WO"}.get(header.get("doc_type"), "DN")
    source_id = (
        f"{prefix}_{header['dn_no'].strip()}"
        if header.get("dn_no")
        else f"{prefix}_{header['partial_no'].strip()}"
        if header.get("partial_no")
        else f"{prefix}_{order_no}"
    )

    items_clean = []
    for it in items:
        psqm = float(it.get("price_sqm") or 0)
        lamt = float(it.get("line_amount") or 0)
        q = int(it.get("order_qty", 0))
        if lamt <= 0 and psqm > 0 and q > 0:
            lamt = round((int(it["width"]) * int(it["height"]) / 1_000_000) * q * psqm, 2)
        items_clean.append(
            {
                "item_no": int(it["item_no"]),
                "ref": str(it.get("ref", "")),
                "width": int(it["width"]),
                "height": int(it["height"]),
                "order_qty": q,
                "price_sqm": round(psqm, 2),
                "line_amount": round(lamt, 2),
                "description": str(it.get("description", "")),
            }
        )

    sub_sar = float(header.get("subtotal_sar") or 0) or round(sum(x["line_amount"] for x in items_clean), 2)
    vat_pct = float(header.get("vat_pct") if header.get("vat_pct") is not None else 15.0)
    vat_sar = float(header.get("vat_amount_sar") or 0) or round(sub_sar * (vat_pct / 100.0), 2)
    tot_sar = float(header.get("total_amount_sar") or 0) or round(sub_sar + vat_sar, 2)

    new_source = {
        "source_id": source_id,
        "doc_type": header.get("doc_type", "Delivery Note"),
        "order_no": order_no,
        "pi_no": str(header.get("pi_no", "")).strip(),
        "dn_no": str(header.get("dn_no", "")).strip(),
        "partial_no": str(header.get("partial_no", "")).strip(),
        "customer": str(header.get("customer", "")).strip(),
        "project": str(header.get("project", "")).strip(),
        "reference": str(header.get("reference", "")).strip(),
        "destination": str(header.get("destination", "")).strip(),
        "weight_kg": float(header.get("weight_kg") or 0),
        "subtotal_sar": round(sub_sar, 2),
        "vat_pct": vat_pct,
        "vat_amount_sar": round(vat_sar, 2),
        "total_amount_sar": round(tot_sar, 2),
        "uploaded_at": datetime.now().isoformat(timespec="seconds"),
        "items": items_clean,
    }

    ord_path = os.path.join(ORDERS_DIR, f"ORD_{order_no}.json")
    existing_sources = []
    if os.path.exists(ord_path):
        try:
            with open(ord_path, "r", encoding="utf-8") as fh:
                existing_sources = [
                    s for s in json.load(fh).get("sources", []) if s.get("source_id") != source_id
                ]
        except Exception:
            existing_sources = []
    existing_sources.append(new_source)

    merged = _merge_sources(order_no, existing_sources)
    with open(ord_path, "w", encoding="utf-8") as fh:
        json.dump(merged, fh, ensure_ascii=False, indent=1)
    if pdf_bytes:
        with open(os.path.join(ORDERS_DIR, f"{source_id}.pdf"), "wb") as fh:
            fh.write(pdf_bytes)
    return merged["doc_id"]


def _migrate_legacy_orders():
    files = sorted(os.listdir(ORDERS_DIR))
    for f in files:
        base, ext = os.path.splitext(f)
        path = os.path.join(ORDERS_DIR, f)
        if ext.lower() == ".json" and re.match(r"^(OC|WO|DN)_", f, re.I):
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    d = json.load(fh)
                if d.get("header", {}).get("order_no"):
                    save_doc(d["header"], d.get("items", []))
                os.remove(path)
            except Exception:
                pass
        elif ext.lower() == ".pdf" and not any(
            x.startswith("ORD_") for x in files
        ) and base + ".json" not in files:
            try:
                with open(path, "rb") as fh:
                    h, its = parse_order_pdf(fh.read())
                if h.get("order_no") and its:
                    save_doc(h, its)
            except Exception:
                pass


def _sync_missing_pdf_items():
    if ss.get("_synced_pdf_v3"):
        return
    for f in sorted(os.listdir(ORDERS_DIR)):
        if not (f.startswith("ORD_") and f.endswith(".json")):
            continue
        ord_path = os.path.join(ORDERS_DIR, f)
        try:
            with open(ord_path, "r", encoding="utf-8") as fh:
                d = json.load(fh)
            if d.get("manual_override"):
                continue
            order_no = d.get("header", {}).get("order_no") or f.replace("ORD_", "").replace(".json", "")
            sources = d.get("sources") or []
            changed = False
            for src in sources:
                pdf_path = os.path.join(ORDERS_DIR, f"{src.get('source_id', '')}.pdf")
                if not os.path.exists(pdf_path):
                    continue
                with open(pdf_path, "rb") as pf:
                    parsed_hdr, parsed = parse_order_pdf(pf.read())
                if not float(src.get("weight_kg") or 0) and float(parsed_hdr.get("weight_kg") or 0) > 0:
                    src["weight_kg"] = float(parsed_hdr["weight_kg"])
                    changed = True
                if not float(src.get("subtotal_sar") or 0) and float(parsed_hdr.get("subtotal_sar") or 0) > 0:
                    src["subtotal_sar"] = float(parsed_hdr["subtotal_sar"])
                    src["vat_pct"] = float(parsed_hdr.get("vat_pct", 15.0))
                    src["vat_amount_sar"] = float(parsed_hdr.get("vat_amount_sar") or 0)
                    src["total_amount_sar"] = float(parsed_hdr.get("total_amount_sar") or 0)
                    changed = True
                by_no = {int(it["item_no"]): it for it in src.get("items", [])}
                items_changed = False
                for pit in parsed:
                    ino = int(pit["item_no"])
                    if ino not in by_no:
                        by_no[ino] = {
                            "item_no": ino,
                            "ref": str(pit.get("ref", "")),
                            "width": int(pit["width"]),
                            "height": int(pit["height"]),
                            "order_qty": int(pit.get("order_qty", 0)),
                            "price_sqm": float(pit.get("price_sqm") or 0),
                            "line_amount": float(pit.get("line_amount") or 0),
                            "description": str(pit.get("description", "")),
                        }
                        items_changed = True
                        changed = True
                    else:
                        if not by_no[ino].get("ref") and pit.get("ref"):
                            by_no[ino]["ref"] = str(pit["ref"])
                            items_changed = True
                            changed = True
                        if not float(by_no[ino].get("price_sqm") or 0) and float(pit.get("price_sqm") or 0) > 0:
                            by_no[ino]["price_sqm"] = float(pit["price_sqm"])
                            items_changed = True
                            changed = True
                        if not float(by_no[ino].get("line_amount") or 0) and float(pit.get("line_amount") or 0) > 0:
                            by_no[ino]["line_amount"] = float(pit["line_amount"])
                            items_changed = True
                            changed = True
                if items_changed:
                    src["items"] = [by_no[k] for k in sorted(by_no)]
            if changed:
                merged = _merge_sources(order_no, sources)
                with open(ord_path, "w", encoding="utf-8") as fh:
                    json.dump(merged, fh, ensure_ascii=False, indent=1)
        except Exception:
            pass
    ss["_synced_pdf_v3"] = True


def load_index():
    _migrate_legacy_orders()
    _sync_missing_pdf_items()
    rows = []
    for f in sorted(os.listdir(ORDERS_DIR)):
        if f.startswith("ORD_") and f.endswith(".json"):
            path = os.path.join(ORDERS_DIR, f)
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    d = json.load(fh)
                h = d["header"]
                rows.append(
                    dict(
                        h,
                        path=path,
                        n_items=len(d.get("items", [])),
                        n_sources=len(d.get("sources", [])),
                        doc_id=d.get("doc_id", os.path.splitext(f)[0]),
                    )
                )
            except Exception:
                pass
    return rows


def get_doc(row):
    with open(row["path"], "r", encoding="utf-8") as fh:
        d = json.load(fh)
    return d["header"], d["items"]
def get_full_merged_doc(order_no: str):
    path = os.path.join(ORDERS_DIR, f"ORD_{order_no}.json")
    if not os.path.exists(path):
        return None
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def doc_by_id(doc_id, order_no=None):
    idx = load_index()
    hit = next((r for r in idx if r["doc_id"] == doc_id), None)
    if hit is None and order_no:
        hit = next((r for r in idx if r["order_no"] == order_no), None)
    return hit


def find_docs(number):
    num = number.strip()
    hits = []
    for r in load_index():
        full = get_full_merged_doc(r["order_no"])
        src_nums = set()
        if full:
            for s in full.get("sources", []):
                src_nums.update(
                    x for x in (s.get("order_no"), s.get("pi_no"), s.get("dn_no"), s.get("partial_no")) if x
                )
        if num in (
            r.get("order_no"),
            r.get("pi_no"),
            *(r.get("pi_nos") or []),
            *(r.get("dn_nos") or []),
            *(r.get("partial_nos") or []),
            *src_nums,
        ):
            hits.append(r)
    return hits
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


def _read_da_counter() -> int:
    try:
        with open(DA_COUNTER_FILE, "r", encoding="utf-8") as fh:
            val = int(json.load(fh).get("next_da", DA_START_NO))
            return max(DA_START_NO, val)
    except Exception:
        return DA_START_NO


def _write_da_counter(next_val: int):
    with open(DA_COUNTER_FILE, "w", encoding="utf-8") as fh:
        json.dump({"next_da": max(DA_START_NO, int(next_val))}, fh)


def _bump_da_counter(used_no: str):
    s = str(used_no or "").strip()
    if s.isdigit():
        nxt = max(_read_da_counter(), int(s) + 1)
        _write_da_counter(nxt)


def next_da_number() -> str:
    nxt = _read_da_counter()
    for rec in load_advices():
        s = str(rec.get("da_no", "")).strip()
        if s.isdigit() and int(s) >= DA_START_NO:
            nxt = max(nxt, int(s) + 1)
    return str(nxt)


def save_advice(rec, old_no=None):
    with open(adv_path(rec["da_no"]), "w", encoding="utf-8") as f:
        json.dump(rec, f, ensure_ascii=False, indent=1)
    if old_no and old_no != rec["da_no"] and os.path.exists(adv_path(old_no)):
        os.remove(adv_path(old_no))
    _bump_da_counter(rec["da_no"])


def delete_advice(no):
    p = adv_path(no)
    if os.path.exists(p):
        _trash_put("advice", f"Delivery Advice {no}", [(p, "advices")])


def delivered_map(exclude=None):
    """{(order_no, item_no): {'qty': delivered, 'das': {da_no: qty}}} across all saved advices."""
    m = {}
    for rec in load_advices():
        if rec["da_no"] == exclude:
            continue
        order_key = rec.get("order_no") or (rec.get("doc_id") or "").replace("ORD_", "")
        if not order_key:
            continue
        for l in rec["lines"]:
            e = m.setdefault((order_key, int(l["item_no"])), dict(qty=0, das={}))
            e["qty"] += int(l["qty"])
            e["das"][rec["da_no"]] = e["das"].get(rec["da_no"], 0) + int(l["qty"])
    return m


def _source_weight_kg(src: dict) -> float:
    w = float(src.get("weight_kg") or 0)
    if w > 0:
        return w
    pdf_path = os.path.join(ORDERS_DIR, f"{src.get('source_id', '')}.pdf")
    if os.path.exists(pdf_path):
        try:
            with open(pdf_path, "rb") as fh:
                hdr, _ = parse_order_pdf(fh.read())
            return float(hdr.get("weight_kg") or 0)
        except Exception:
            pass
    return 0.0


def _source_remaining_map(order_no: str, sources: list, exclude=None):
    dn_sources = [s for s in sources if s.get("doc_type") == "Delivery Note" or s.get("dn_no")]
    active_sources = dn_sources if dn_sources else sources[-1:]
    rem = {}
    for s in active_sources:
        sid = s["source_id"]
        rem[sid] = {}
        for it in s.get("items", []):
            ino = int(it["item_no"])
            rem[sid][ino] = rem[sid].get(ino, 0) + int(it.get("order_qty", 0))

    legacy_deliv = {}
    for rec in load_advices():
        if rec.get("da_no") == exclude:
            continue
        rec_ord = rec.get("order_no") or (rec.get("doc_id") or "").replace("ORD_", "")
        if rec_ord != order_no:
            continue
        rec_sid = rec.get("source_id") or ""
        for l in rec.get("lines", []):
            ino = int(l["item_no"])
            q = int(l["qty"])
            if rec_sid and rec_sid in rem and ino in rem[rec_sid]:
                rem[rec_sid][ino] -= q
            else:
                legacy_deliv[ino] = legacy_deliv.get(ino, 0) + q

    for ino, q_left in legacy_deliv.items():
        for s in active_sources:
            sid = s["source_id"]
            if ino in rem[sid] and rem[sid][ino] > 0 and q_left > 0:
                take = min(rem[sid][ino], q_left)
                rem[sid][ino] -= take
                q_left -= take
        if q_left > 0:
            for s in active_sources:
                sid = s["source_id"]
                if ino in rem[sid]:
                    rem[sid][ino] -= q_left
                    break
    return active_sources, rem


def _estimate_ikk_kg_per_pc(description: str, width: int, height: int) -> float:
    """Calculate exact glass weight/pc: sqm * sum(glass pane thicknesses mm) * 2.5 kg."""
    sqm = (int(width or 0) * int(height or 0)) / 1_000_000.0
    if sqm <= 0:
        return 0.0
    lami_map = {6.38: 6.0, 8.76: 8.0, 10.76: 10.0, 12.76: 12.0, 13.52: 12.0, 17.52: 16.0, 21.52: 20.0}
    glass_mm = 0.0
    for raw_line in str(description or "").splitlines():
        lu = raw_line.upper()
        if any(
            k in lu
            for k in (
                "SPACER", "PVB", "SGP", "EVA", "INTERLAYER", "FOIL", "ARGON", "KRYPTON",
                "DELETION", "SILICONE", "SEALANT", "DEPTH", "CHANNEL", "WARM EDGE",
                "SWISSPACER", "GAP", "CAVITY", "BITE", "DOWSIL",
            )
        ) or re.search(r"\bAIR\b", lu):
            continue
        found = False
        for m in re.finditer(r"\b(\d+(?:\.\d+)?)\s*mm\b", raw_line, re.I):
            val = float(m.group(1))
            if round(val, 2) in lami_map:
                glass_mm += lami_map[round(val, 2)]
                found = True
            elif val in (3, 4, 5, 6, 8, 10, 12, 15, 19):
                glass_mm += val
                found = True
        if not found:
            mc = re.search(
                r"(?:CUSTOM\s+LAMI|LAMI(?:NATED)?)\D{0,12}(\d+(?:\.\d+)?)\s*\+\s*[\d.]+\s*\+\s*(\d+(?:\.\d+)?)",
                lu,
            )
            if mc:
                glass_mm += float(mc.group(1)) + float(mc.group(2))
    if glass_mm <= 0:
        return 0.0
    return round(sqm * (glass_mm * 2.5), 2)


def _kg_per_piece_map(order_no, items, source_id=None, header_kg=0.0):
    """Returns {item_no: weight_per_piece_kg} from glass thickness (mm * 2.5 kg/m2) with PDF weight fallback."""
    out = {}
    for it in items or []:
        ino = int(it["item_no"])
        desc = it.get("description", "")
        k_est = _estimate_ikk_kg_per_pc(desc, it.get("width", 0), it.get("height", 0))
        is_shape = any(k in desc.upper() for k in ("SHAPE", "TRAPEZOID", "QUADRANGLE", "TRIANGLE"))
        if k_est > 0 and not is_shape:
            out[ino] = round(k_est, 3)

    if len(out) == len(items or []):
        return out

    total_kg = float(header_kg or 0)
    calc_items = items
    if total_kg <= 0 and order_no:
        full = get_full_merged_doc(order_no)
        if full:
            sources = full.get("sources", [])
            if source_id:
                src = next((s for s in sources if s.get("source_id") == source_id), None)
                if src:
                    total_kg = _source_weight_kg(src)
                    calc_items = src.get("items", []) or items
            else:
                dn_sources = [s for s in sources if s.get("doc_type") == "Delivery Note" or s.get("dn_no")]
                active = dn_sources if dn_sources else sources[-1:]
                total_kg = sum(_source_weight_kg(s) for s in active)
    if total_kg > 0 and calc_items:
        tot_sqm = sum(
            (int(it["width"]) * int(it["height"]) / 1_000_000) * int(it.get("order_qty", 0))
            for it in calc_items
        )
        tot_qty = sum(int(it.get("order_qty", 0)) for it in calc_items)
        for it in calc_items:
            ino = int(it["item_no"])
            if ino not in out:
                if tot_sqm > 0:
                    pc_sqm = int(it["width"]) * int(it["height"]) / 1_000_000
                    out[ino] = round(total_kg * (pc_sqm / tot_sqm), 3)
                elif tot_qty > 0:
                    out[ino] = round(total_kg / tot_qty, 3)
    for it in items or []:
        out.setdefault(int(it["item_no"]), 0.0)
    return out


def _extract_source_price_maps(sources: list):
    """Build {item_no: amount_per_pc_ex_vat}, {item_no: price_sqm}, vat_pct from all order sources."""
    apc_map, rate_map = {}, {}
    vat_pct = 15.0
    ordered_srcs = sorted(sources or [], key=lambda s: 1 if s.get("doc_type") == "Order Confirmation" else 0)
    for src in ordered_srcs:
        if src.get("vat_pct") is not None and float(src.get("subtotal_sar") or 0) > 0:
            vat_pct = float(src.get("vat_pct", 15.0))
        for it in src.get("items", []):
            ino = int(it["item_no"])
            psqm = float(it.get("price_sqm") or 0)
            lamt = float(it.get("line_amount") or 0)
            apc = float(it.get("amount_per_pc") or 0)
            q = int(it.get("order_qty") or 0)
            if apc <= 0:
                if lamt > 0 and q > 0:
                    apc = lamt / q
                elif psqm > 0:
                    apc = (int(it["width"]) * int(it["height"]) / 1_000_000) * psqm
            if psqm > 0:
                rate_map[ino] = psqm
            if apc > 0:
                apc_map[ino] = round(apc, 4)
    return apc_map, rate_map, vat_pct


def _estimate_ikk_rate_sqm(description: str, width: int = 0, height: int = 0) -> float:
    """Fallback SAR / m2 rate derived from IKK Glass Order Confirmations when an order has no OC prices yet."""
    d = str(description or "").upper()
    w = int(width or 0)
    h = int(height or 0)
    is_dgu = ("DGU" in d) or ("SPACER" in d) or ("AIR" in d) or ("ARGON" in d)
    is_lami = any(k in d for k in ("LAMI", "LAMINATED", "PVB", "SGP", "13.52", "17.52", "21.52"))
    is_shape = any(k in d for k in ("SHAPE", "TRAPEZOID", "QUADRANGLE", "TRIANGLE", "SKYLIGHT"))
    is_oversize = (max(w, h) >= 4500) or ("OVERSIZE" in d)
    is_heavy_lami = any(
        k in d for k in ("ACOUSTIC", "STEP", "OVERLAP", "U-CHANNEL", "EDGE DELETION", "10MM", "21.52")
    )
    is_sandblast = any(k in d for k in ("SANDBLAST", "ACID", "FRIT", "CERAMIC", "SILK", "EDGE DELETION"))
    is_sn = any(k in d for k in ("SUPER NEUTRAL", "SN40", "SN60", "SN70", "8MM", "10MM", "HST"))

    if is_shape or d.count("CUSTOM LAMI") >= 2:
        return 690.0
    if is_dgu and is_lami and is_oversize:
        return 600.0
    if is_dgu and is_lami and is_heavy_lami:
        return 425.0
    if is_dgu and is_lami:
        return 350.0
    if is_lami:
        return 295.0
    if is_dgu and is_sandblast:
        return 168.0
    if is_dgu and is_sn:
        return 160.0
    if is_dgu:
        return 125.0
    if d.strip():
        return 95.0
    return 150.0


def _price_per_piece_map(order_no, items, header_vat=None):
    """Returns ({item_no: amount_per_pc}, {item_no: price_sqm}, vat_pct)."""
    apc_map = {}
    rate_map = {}
    vat_pct = float(header_vat if header_vat is not None else 15.0)
    if order_no:
        full = get_full_merged_doc(order_no)
        if full:
            apc_s, rate_s, vat_s = _extract_source_price_maps(full.get("sources", []))
            apc_map.update(apc_s)
            rate_map.update(rate_s)
            vat_pct = vat_s
    for it in items or []:
        ino = int(it["item_no"])
        psqm = float(it.get("price_sqm") or 0)
        lamt = float(it.get("line_amount") or 0)
        apc = float(it.get("amount_per_pc") or 0)
        q = int(it.get("order_qty") or 0)
        w = int(it.get("width") or 0)
        h = int(it.get("height") or 0)
        if ino in rate_map and rate_map[ino] > 0:
            psqm = rate_map[ino]
        elif psqm > 0:
            rate_map[ino] = psqm
        if ino not in apc_map or apc_map[ino] <= 0:
            if apc <= 0:
                if lamt > 0 and q > 0:
                    apc = lamt / q
                else:
                    if psqm <= 0:
                        psqm = _estimate_ikk_rate_sqm(it.get("description", ""), w, h)
                        rate_map[ino] = psqm
                    apc = (w * h / 1_000_000) * psqm
            if apc > 0:
                apc_map[ino] = round(apc, 4)
    return apc_map, rate_map, vat_pct
def order_financials(order_no, its, dm):
    """Returns (subtotal_ex_vat, vat_pct, vat_sar, total_inc_vat, delivered_inc_vat, available_inc_vat)."""
    apc_map, _rate_map, vat_pct = _price_per_piece_map(order_no, its)
    sub_ex = 0.0
    deliv_ex = 0.0
    avail_ex = 0.0
    for i in its:
        ino = int(i["item_no"])
        apc = float(apc_map.get(ino, 0.0) or 0)
        q_ord = int(i.get("order_qty", 0))
        q_del = int(dm.get((order_no, ino), {}).get("qty", 0))
        q_avail = max(0, q_ord - q_del)
        sub_ex += q_ord * apc
        deliv_ex += q_del * apc
        avail_ex += q_avail * apc
    vat_mult = vat_pct / 100.0
    vat_sar = round(sub_ex * vat_mult, 2)
    tot_inc = round(sub_ex + vat_sar, 2)
    deliv_inc = round(deliv_ex * (1.0 + vat_mult), 2)
    avail_inc = round(avail_ex * (1.0 + vat_mult), 2)
    return round(sub_ex, 2), vat_pct, vat_sar, tot_inc, deliv_inc, avail_inc


def order_sqm_kg(order_no, its, dm):
    kg_pc_map = _kg_per_piece_map(order_no, its)
    tot_sqm = avail_sqm = avail_kg = 0.0
    for i in its:
        ino = int(i["item_no"])
        pc_sqm = int(i["width"]) * int(i["height"]) / 1_000_000
        q_ord = int(i.get("order_qty", 0))
        q_del = int(dm.get((order_no, ino), {}).get("qty", 0))
        q_avail = max(0, q_ord - q_del)
        tot_sqm += pc_sqm * q_ord
        avail_sqm += pc_sqm * q_avail
        avail_kg += float(kg_pc_map.get(ino, 0.0) or 0) * q_avail
    return round(tot_sqm, 2), round(avail_sqm, 2), round(avail_kg, 2)


def _source_header_items(order_no: str, src: dict):
    hdr = {
        "doc_type": src.get("doc_type", "Delivery Note"),
        "order_no": order_no,
        "pi_no": src.get("pi_no", ""),
        "dn_no": src.get("dn_no", ""),
        "partial_no": src.get("partial_no", ""),
        "customer": src.get("customer", ""),
        "project": src.get("project", ""),
        "reference": src.get("reference", ""),
        "destination": src.get("destination", ""),
        "weight_kg": _source_weight_kg(src),
        "vat_pct": float(src.get("vat_pct") if src.get("vat_pct") is not None else 15.0),
    }
    src_tag = {
        "source_id": src.get("source_id", ""),
        "dn_no": src.get("dn_no", ""),
        "partial_no": src.get("partial_no", ""),
        "doc_type": src.get("doc_type", ""),
    }
    items = [
        {
            "item_no": int(it["item_no"]),
            "ref": str(it.get("ref", "")),
            "width": int(it["width"]),
            "height": int(it["height"]),
            "order_qty": int(it.get("order_qty", 0)),
            "price_sqm": float(it.get("price_sqm") or 0),
            "line_amount": float(it.get("line_amount") or 0),
            "description": str(it.get("description", "")),
            "sources": [{**src_tag, "qty": int(it.get("order_qty", 0))}],
        }
        for it in src.get("items", [])
    ]
    return hdr, items


def remaining_for(order_no, items, exclude=None, source_id=None):
    if order_no and source_id:
        full = get_full_merged_doc(order_no)
        if full:
            _active, rem_map = _source_remaining_map(order_no, full.get("sources", []), exclude=exclude)
            if source_id in rem_map:
                return {
                    i["item_no"]: rem_map[source_id].get(int(i["item_no"]), i["order_qty"])
                    for i in items
                }
    dm = delivered_map(exclude) if order_no else {}
    return {
        i["item_no"]: i["order_qty"] - dm.get((order_no, i["item_no"]), {}).get("qty", 0)
        for i in items
    }


def snapshot(items, pairs):
    by = {i["item_no"]: i for i in items}
    out = []
    for entry in pairs:
        n = entry[0]
        q = int(entry[1])
        kpc = float(entry[2] or 0) if len(entry) >= 3 else 0.0
        apc = float(entry[3] or 0) if len(entry) >= 4 else 0.0
        out.append(
            dict(
                item_no=n,
                qty=q,
                ref=by[n]["ref"],
                width=by[n]["width"],
                height=by[n]["height"],
                description=by[n]["description"],
                kg_per_pc=round(kpc, 3),
                line_kg=round(kpc * q, 2),
                amount_per_pc=round(apc, 2),
                line_amount=round(apc * q, 2),
            )
        )
    return out


def _advice_by_text(rec) -> str:
    if not rec:
        return ss.get("auth_user", {}).get("name", "")
    creator = (rec.get("created_by") or "").strip()
    editor = (rec.get("updated_by") or "").strip()
    if creator and editor and creator != editor:
        return f"{creator} (Edited by {editor})"
    return editor or creator


def advice_pdf(d, lines, by_text=""):
    rows = [
        dict(
            item_no=l["item_no"],
            ref=l["ref"],
            description=l["description"],
            qty=l["qty"],
            width=l["width"],
            height=l["height"],
        )
        for l in lines
    ]
    amt_note = ""
    if d.get("show_amount_pdf") and (d.get("total_amount") or "").strip():
        cur = (d.get("currency") or "SAR").strip()
        amt_note = f"Total Amount: {cur} {d['total_amount'].strip()}"
    dd = dict(
        dn_no=d["da_no"],
        order_no=d["order_no"],
        customer=d["customer"],
        project=d["project"],
        reference=d["reference"],
        destination=d["destination"],
        mode=d["mode"],
        terms=d["terms"],
        delivery_date=d["date"].strftime("%d-%b-%y"),
        truck=d["truck"],
        driver=d["driver"],
        signature=d.get("signature", ""),
        net_weight=d.get("net_weight", ""),
        gross_weight=d.get("gross_weight", ""),
        amount_note=amt_note,
        by_text=by_text,
    )
    return build_dn_pdf(dd, rows)


# ---------------------------------------------------------------- small helpers
def parse_qty_spec(text):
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


def qty_grid(
    key,
    items,
    rem,
    preset=None,
    kg_map=None,
    preset_kg=None,
    amt_map=None,
    rate_map=None,
    preset_amt=None,
    vat_pct=15.0,
):
    gk, vk = f"{key}_df", f"{key}_v"
    by = {i["item_no"]: i for i in items}
    if gk not in ss:
        rows = []
        for i in items:
            srcs = i.get("sources") or []
            src_info = (
                " + ".join(f"DN {s['dn_no'] or s['partial_no']} ({s['qty']})" for s in srcs)
                if len(srcs) > 1
                else (srcs[0]["dn_no"] or srcs[0]["partial_no"] if srcs else "")
            )
            ino = int(i["item_no"])
            if preset_kg and ino in preset_kg:
                kpc = float(preset_kg[ino] or 0)
            else:
                kpc = float((kg_map or {}).get(ino, 0.0) or 0)
            psqm = float((rate_map or {}).get(ino, 0.0) or 0)
            if preset_amt and ino in preset_amt:
                apc = float(preset_amt[ino] or 0)
            else:
                apc = float((amt_map or {}).get(ino, 0.0) or 0)
            rows.append(
                {
                    "Item": ino,
                    "Size (W x H)": f"{i['width']} x {i['height']}",
                    "Ref": i["ref"],
                    "Sources": src_info,
                    "Ordered": i["order_qty"],
                    "Available": max(0, rem[ino]),
                    "KG / pc": round(kpc, 2),
                    "SAR / m²": round(psqm, 2),
                    "Amount / pc": round(apc, 2),
                    "Qty this DN": (preset or {}).get(ino, 0),
                }
            )
        ss[gk] = pd.DataFrame(rows)
        ss[vk] = 0

    def current():
        df = ss[gk].copy()
        for r, ch in ss.get(f"{key}_grid{ss[vk]}", {}).get("edited_rows", {}).items():
            for c, v in ch.items():
                df.loc[int(r), c] = v
        df["KG / pc"] = pd.to_numeric(df["KG / pc"], errors="coerce").fillna(0.0).astype(float)
        df["SAR / m²"] = pd.to_numeric(df["SAR / m²"], errors="coerce").fillna(0.0).astype(float)
        df["Amount / pc"] = pd.to_numeric(df["Amount / pc"], errors="coerce").fillna(0.0).astype(float)
        df["Qty this DN"] = pd.to_numeric(df["Qty this DN"], errors="coerce").fillna(0).astype(int)
        return df

    def apply(df):
        ss[gk] = df
        ss[vk] += 1
        st.rerun()

    q1, q2, q3 = st.columns([2.6, 1.2, 1.2])
    rng = q1.text_input(
        "Quick fill - item numbers",
        placeholder="e.g. 40-45, 49, 12:2, 13-16:1",
        help="40-45 or 49 = available quantity. 12:2 = item 12 qty 2. 13-16:1 = items 13-16 qty 1.",
        key=f"{key}_rng",
    )
    rate_sqm = q2.number_input(
        "Override SAR / m²",
        min_value=0.0,
        step=5.0,
        format="%.2f",
        key=f"{key}_rsqm",
        help="Optional: enter a custom SAR / m² to recalculate Amount / pc when a PDF did not include prices.",
    )
    q3.markdown("<div style='height:27px'></div>", unsafe_allow_html=True)
    if q3.button("💲 Apply SAR / m²", key=f"{key}_apply_rate", use_container_width=True):
        df = current()
        df["SAR / m²"] = round(float(rate_sqm), 2)
        df["Amount / pc"] = [
            round((by[int(r["Item"])]["width"] * by[int(r["Item"])]["height"] / 1_000_000) * float(rate_sqm), 2)
            for _, r in df.iterrows()
        ]
        apply(df)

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
    alert = st.empty()
    edited = st.data_editor(
        ss[gk],
        hide_index=True,
        use_container_width=True,
        key=f"{key}_grid{ss[vk]}",
        height=int(min(640, 36 * (n + 1) + 4)),
        disabled=["Item", "Size (W x H)", "Ref", "Sources", "Ordered", "Available", "SAR / m²"],
        column_config={
            "KG / pc": st.column_config.NumberColumn(min_value=0.0, step=0.1, format="%.2f"),
            "SAR / m²": st.column_config.NumberColumn(format="%.2f"),
            "Amount / pc": st.column_config.NumberColumn(min_value=0.0, step=1.0, format="%.2f"),
            "Qty this DN": st.column_config.NumberColumn(min_value=0, step=1, required=True),
        },
    ).copy()
    edited["KG / pc"] = pd.to_numeric(edited["KG / pc"], errors="coerce").fillna(0.0).astype(float)
    edited["Amount / pc"] = pd.to_numeric(edited["Amount / pc"], errors="coerce").fillna(0.0).astype(float)
    edited["Qty this DN"] = pd.to_numeric(edited["Qty this DN"], errors="coerce").fillna(0).astype(int)
    chosen = edited[edited["Qty this DN"] > 0].copy()
    tot_a = sum(
        r["Qty this DN"] * by[r["Item"]]["width"] * by[r["Item"]]["height"] / 1e6
        for _, r in chosen.iterrows()
    )
    tot_kg = float((chosen["Qty this DN"] * chosen["KG / pc"]).sum()) if not chosen.empty else 0.0
    sub_amt = float((chosen["Qty this DN"] * chosen["Amount / pc"]).sum()) if not chosen.empty else 0.0
    vat_amt = round(sub_amt * (float(vat_pct) / 100.0), 2)
    inc_amt = round(sub_amt + vat_amt, 2)

    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Items selected", len(chosen))
    m2.metric("Total pieces", int(chosen["Qty this DN"].sum()))
    m3.metric("Total area (m²)", f"{tot_a:.2f}")
    m4.metric("Total weight (kg)", f"{tot_kg:,.2f}")

    v1, v2, v3 = st.columns(3)
    v1.metric("Subtotal (Ex-VAT SAR)", f"{sub_amt:,.2f}")
    v2.metric(f"Saudi VAT ({float(vat_pct):.0f}% SAR)", f"{vat_amt:,.2f}")
    v3.metric("Total incl. VAT (SAR)", f"{inc_amt:,.2f}")

    over = chosen[chosen["Qty this DN"] > chosen["Available"]]
    if not over.empty:
        msg = "  \n".join(
            f"🔴 **Item {int(r['Item'])}**: you typed **{int(r['Qty this DN'])}** but only "
            f"**{int(r['Available'])}** available"
            for _, r in over.iterrows()
        )
        alert.error(msg)
        red = over[["Item", "Ref", "Available", "Qty this DN"]].style.apply(
            lambda row: ["background-color: #ff4b4b; color: white"] * len(row), axis=1
        )
        st.caption("Items with too much quantity:")
        st.dataframe(red, hide_index=True, use_container_width=True)
    return chosen


def details_form(key, h, rec=None, default_kg=None, default_amt=None):
    r = rec or {}
    user_is_admin = ss.get("auth_user", {}).get("role") == "admin"
    if rec is None:
        if "flow_da_no" not in ss or (
            not ss.get("flow_saved") and os.path.exists(adv_path(ss["flow_da_no"]))
        ):
            ss["flow_da_no"] = next_da_number()
            ss.pop(f"{key}_da", None)
        default_da = ss["flow_da_no"]
    else:
        default_da = str(r.get("da_no", ""))
    c1, c2 = st.columns(2)
    da_val = c1.text_input(
        "Delivery Advice #",
        default_da,
        key=f"{key}_da",
        disabled=not user_is_admin,
    )
    da_no = da_val if user_is_admin else default_da
    dt = c2.date_input(
        "Delivery date",
        datetime.strptime(r["date"], "%Y-%m-%d").date() if r.get("date") else date.today(),
        key=f"{key}_dt",
    )
    c5, c6 = st.columns(2)
    mode = c5.selectbox(
        "Mode of shipment",
        MODES,
        index=MODES.index(r["mode"]) if r.get("mode") in MODES else 0,
        key=f"{key}_mode",
    )
    destination = c6.text_input("Destination", r.get("destination", h["destination"]), key=f"{key}_dest")
    c3, c4 = st.columns(2)
    truck = c3.text_input("Truck #", r.get("truck", ""), key=f"{key}_truck")
    driver = c4.text_input(
        "Driver",
        r.get("driver", "OUTSOURCE" if mode == "OUTSOURCE" else ""),
        key=f"{key}_driver_{mode}",
    )
    w1, w2, w3, w4 = st.columns([1.2, 1.2, 0.8, 1.3])
    auto_nw = f"{float(default_kg):.2f}" if (default_kg and float(default_kg) > 0) else ""
    net_weight = w1.text_input(
        "Net weight (KGS)",
        r.get("net_weight", auto_nw) if rec is not None else auto_nw,
        key=f"{key}_nw",
        placeholder="e.g. 895.51",
    )
    gross_weight = w2.text_input(
        "Gross weight (KGS)",
        r.get("gross_weight", ""),
        key=f"{key}_gw",
        placeholder="Optional",
    )
    curr_opts = ["SAR", "USD", "AED", "EUR"]
    cur_def = r.get("currency", "SAR")
    currency = w3.selectbox(
        "Currency",
        curr_opts,
        index=curr_opts.index(cur_def) if cur_def in curr_opts else 0,
        key=f"{key}_cur",
    )
    auto_amt = f"{float(default_amt):.2f}" if (default_amt and float(default_amt) > 0) else ""
    total_amount = w4.text_input(
        "Total amount (inc. VAT)",
        r.get("total_amount", auto_amt) if rec is not None else auto_amt,
        key=f"{key}_amt",
        placeholder="Optional",
    )
    c7, c8 = st.columns(2)
    sig_choice = c7.selectbox(
        "Authorised signature",
        SIGNERS,
        index=SIGNERS.index(r["signature"]) if r.get("signature") in SIGNERS else 0,
        key=f"{key}_sig",
    )
    signature = "" if sig_choice == "EMPTY" else sig_choice
    c8.markdown("<div style='height:27px'></div>", unsafe_allow_html=True)
    show_amount_pdf = c8.checkbox(
        "Print Total Amount on PDF",
        value=bool(r.get("show_amount_pdf", False)),
        key=f"{key}_sap",
    )
    with st.expander("More (customer / project / reference / terms)"):
        customer = st.text_input("Customer", r.get("customer", h["customer"]), key=f"{key}_cu")
        project = st.text_input("Project", r.get("project", h["project"]), key=f"{key}_pr")
        reference = st.text_input("Reference", r.get("reference", h["reference"]), key=f"{key}_re")
        terms = st.text_input("Delivery / Shipment terms", r.get("terms", ""), key=f"{key}_te")
    return dict(
        da_no=da_no.strip(),
        date=dt,
        mode=mode,
        destination=destination,
        truck=truck,
        driver=driver,
        net_weight=net_weight.strip(),
        gross_weight=gross_weight.strip(),
        currency=currency,
        total_amount=total_amount.strip(),
        show_amount_pdf=show_amount_pdf,
        signature=signature,
        customer=customer,
        project=project,
        reference=reference,
        terms=terms,
        order_no=h["order_no"],
    )


def to_record(d, doc_id, lines, created=None, source_id=None, prev_rec=None):
    cur_user = ss.get("auth_user", {}).get("name", "")
    creator = ((prev_rec or {}).get("created_by") or "").strip() or cur_user
    rec = dict(
        da_no=d["da_no"],
        date=d["date"].strftime("%Y-%m-%d"),
        mode=d["mode"],
        destination=d["destination"],
        truck=d["truck"],
        driver=d["driver"],
        net_weight=d.get("net_weight", ""),
        gross_weight=d.get("gross_weight", ""),
        currency=d.get("currency", "SAR"),
        total_amount=d.get("total_amount", ""),
        show_amount_pdf=bool(d.get("show_amount_pdf", False)),
        signature=d.get("signature", ""),
        customer=d["customer"],
        project=d["project"],
        reference=d["reference"],
        terms=d["terms"],
        order_no=d["order_no"],
        doc_id=doc_id,
        source_id=source_id or "",
        lines=lines,
        created=created or datetime.now().isoformat(timespec="seconds"),
        created_by=creator,
    )
    if prev_rec is not None:
        rec["updated_by"] = cur_user
        rec["updated_at"] = datetime.now().isoformat(timespec="seconds")
    return rec


# =====================================================================
#  SCREENS
# =====================================================================
st.set_page_config(page_title="Delivery Advice • Dispatch Server", page_icon="🚚", layout="wide")

auth_user = ss.get("auth_user")
if not auth_user:
    render_login_gate()
    st.stop()

is_admin = auth_user.get("role") == "admin"


def _esc_html(val: str) -> str:
    return (
        str(val or "")
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _apply_server_theme():
    st.markdown(
        """
        <style>
          @import url('https://fonts.googleapis.com/css2?family=Plus+Jakarta+Sans:wght@400;500;600;700&family=JetBrains+Mono:wght@500;600&display=swap');

          html, body, [data-testid="stAppViewContainer"] {
            font-family: 'Plus Jakarta Sans', -apple-system, BlinkMacSystemFont, sans-serif;
            color: #E2E8F0;
          }
          @keyframes srvAurora {
            0% { background-position: 0% 0%, 100% 100%, 0 0; }
            50% { background-position: 100% 18%, 0% 82%, 12px 12px; }
            100% { background-position: 0% 0%, 100% 100%, 0 0; }
          }
          @keyframes srvFadeUp {
            from { opacity: 0; transform: translateY(14px) scale(0.985); }
            to { opacity: 1; transform: translateY(0) scale(1); }
          }
          @keyframes srvPulse {
            0%, 100% { box-shadow: 0 0 0 0 rgba(34, 197, 94, 0.85); transform: scale(1); }
            50% { box-shadow: 0 0 0 8px rgba(34, 197, 94, 0); transform: scale(1.18); }
          }
          @keyframes srvSheen {
            0% { transform: translateX(-140%) skewX(-18deg); }
            55%, 100% { transform: translateX(260%) skewX(-18deg); }
          }
          @keyframes srvLaser {
            0% { transform: translateX(-100%); opacity: 0.2; }
            50% { opacity: 1; }
            100% { transform: translateX(220%); opacity: 0.2; }
          }
          @keyframes srvRouteRun {
            0%   { transform: translateX(10px); opacity: 0; }
            15%  { opacity: 1; }
            85%  { opacity: 1; }
            100% { transform: translateX(63px); opacity: 0; }
          }
          @keyframes srvTrackDash {
            to { stroke-dashoffset: -16; }
          }
          @keyframes srvFlow {
            0% { background-position: 0% 50%; }
            50% { background-position: 100% 50%; }
            100% { background-position: 0% 50%; }
          }
          @media (prefers-reduced-motion: reduce) {
            *, *::before, *::after { animation: none !important; transition: none !important; }
          }

          [data-testid="stAppViewContainer"] {
            background-color: #050811;
            background-image:
              radial-gradient(ellipse 55% 40% at 88% 4%, rgba(56, 189, 248, 0.16), transparent 62%),
              radial-gradient(ellipse 48% 38% at 8% 96%, rgba(245, 158, 11, 0.12), transparent 60%),
              radial-gradient(rgba(148, 163, 184, 0.11) 1px, transparent 1px);
            background-size: 130% 130%, 130% 130%, 24px 24px;
            background-attachment: fixed;
            animation: srvAurora 18s ease-in-out infinite;
          }
          [data-testid="stHeader"] {
            background: rgba(6, 9, 19, 0.65);
            backdrop-filter: blur(12px);
            border-bottom: 1px solid rgba(148, 163, 184, 0.08);
          }
          #MainMenu, footer, [data-testid="stDecoration"] { display: none !important; }

.block-container {
            padding-top: 3.4rem !important;
            padding-bottom: 3rem !important;
            max-width: 1380px !important;
          }

          /* Sidebar Control Rail (Hide radio dots across all Streamlit builds) */
          [data-testid="stSidebar"] {
            background: linear-gradient(180deg, #0A101F 0%, #050811 100%) !important;
            border-right: 1px solid rgba(148, 163, 184, 0.15) !important;
          }
          # [data-testid="stSidebar"] [data-testid="stRadio"] label > div:first-of-type,
          # [data-testid="stSidebar"] div[role="radiogroup"] label > div:first-of-type {
          #   display: none !important;
          # }
          [data-testid="stSidebar"] div[role="radiogroup"] {
            gap: 6px !important;
          }
          [data-testid="stSidebar"] [data-testid="stRadio"] label {
            width: 100% !important;
            padding: 10px 13px !important;
            border-radius: 11px !important;
            border: 1px solid transparent !important;
            background: transparent !important;
            transition: transform 0.2s cubic-bezier(0.16, 1, 0.3, 1), background 0.2s ease, border-color 0.2s ease;
            margin: 0 !important;
          }
          [data-testid="stSidebar"] [data-testid="stRadio"] label p {
            font-size: 13.5px !important;
            font-weight: 500 !important;
            color: #94A3B8 !important;
          }
          [data-testid="stSidebar"] [data-testid="stRadio"] label:hover {
            background: rgba(30, 41, 59, 0.65) !important;
            border-color: rgba(56, 189, 248, 0.28) !important;
            transform: translateX(4px);
          }
          [data-testid="stSidebar"] [data-testid="stRadio"] label:hover p {
            color: #F8FAFC !important;
          }
          [data-testid="stSidebar"] [data-testid="stRadio"] label:has(input:checked) {
            background: linear-gradient(90deg, rgba(245, 158, 11, 0.22) 0%, rgba(56, 189, 248, 0.06) 100%) !important;
            border: 1px solid rgba(245, 158, 11, 0.45) !important;
            border-left: 3.5px solid #F59E0B !important;
            box-shadow: 0 6px 22px rgba(245, 158, 11, 0.16);
          }
          [data-testid="stSidebar"] [data-testid="stRadio"] label:has(input:checked) p {
            color: #FDE68A !important;
            font-weight: 600 !important;
          }

          /* Section Headings */
          h1, h2, h3 {
            color: #F8FAFC !important;
            letter-spacing: -0.02em !important;
          }
          h2, h3 {
            font-size: 1.22rem !important;
            font-weight: 700 !important;
            padding-bottom: 8px;
            border-bottom: 1px solid rgba(148, 163, 184, 0.14);
            margin-bottom: 14px !important;
          }

          /* KPI Metric Cards */
          [data-testid="stMetric"] {
            position: relative;
            overflow: hidden;
            background: linear-gradient(180deg, rgba(15, 23, 42, 0.92) 0%, rgba(9, 14, 28, 0.94) 100%);
            border: 1px solid rgba(148, 163, 184, 0.18);
            border-top: 2px solid rgba(56, 189, 248, 0.72);
            border-radius: 14px;
            padding: 14px 16px !important;
            box-shadow: 0 10px 28px rgba(0, 0, 0, 0.34), inset 0 1px 0 rgba(255, 255, 255, 0.05);
            animation: srvFadeUp 0.48s cubic-bezier(0.16, 1, 0.3, 1) both;
            transition: transform 0.24s cubic-bezier(0.16, 1, 0.3, 1), border-color 0.24s ease, box-shadow 0.24s ease;
          }
          [data-testid="stMetric"]::after {
            content: "";
            position: absolute;
            top: 0;
            left: 0;
            width: 45%;
            height: 2px;
            background: linear-gradient(90deg, transparent, #FBBF24, #38BDF8, transparent);
            animation: srvLaser 4.8s ease-in-out infinite;
          }
          [data-testid="stMetric"]:hover {
            transform: translateY(-4px) scale(1.015);
            border-color: rgba(56, 189, 248, 0.55);
            box-shadow: 0 18px 36px rgba(0, 0, 0, 0.5), 0 0 24px rgba(56, 189, 248, 0.18);
          }
          [data-testid="stMetricLabel"] p {
            font-size: 11px !important;
            text-transform: uppercase;
            letter-spacing: 0.06em;
            color: #94A3B8 !important;
            font-weight: 600 !important;
          }
          [data-testid="stMetricValue"] {
            font-family: 'JetBrains Mono', monospace !important;
            font-size: 1.48rem !important;
            font-weight: 600 !important;
            color: #F8FAFC !important;
          }

          /* Inputs, Dropdowns & Alerts */
          [data-testid="stTextInput"] input,
          [data-testid="stDateInput"] input,
          [data-testid="stNumberInput"] input,
          [data-baseweb="select"] > div {
            background-color: rgba(11, 18, 34, 0.92) !important;
            border: 1px solid rgba(148, 163, 184, 0.22) !important;
            border-radius: 10px !important;
            color: #F8FAFC !important;
            transition: border-color 0.18s ease, box-shadow 0.18s ease;
          }
          [data-testid="stTextInput"] input:focus,
          [data-testid="stDateInput"] input:focus,
          [data-testid="stNumberInput"] input:focus,
          [data-baseweb="select"] > div:focus-within {
            border-color: #F59E0B !important;
            box-shadow: 0 0 0 3px rgba(245, 158, 11, 0.24) !important;
          }
          [data-baseweb="popover"] ul {
            background-color: #0F172A !important;
            border: 1px solid rgba(148, 163, 184, 0.22) !important;
            border-radius: 10px !important;
          }
          [data-testid="stTextInput"] label p,
          [data-testid="stSelectbox"] label p,
          [data-testid="stDateInput"] label p,
          [data-testid="stNumberInput"] label p {
            color: #CBD5E1 !important;
            font-size: 12.5px !important;
            font-weight: 600 !important;
          }
          [data-testid="stAlert"] {
            border-radius: 12px !important;
            border: 1px solid rgba(148, 163, 184, 0.20) !important;
            backdrop-filter: blur(8px);
            animation: srvFadeUp 0.36s cubic-bezier(0.16, 1, 0.3, 1) both;
          }

          /* Buttons with glossy sweep */
          button[kind="primary"] {
            position: relative;
            overflow: hidden;
            background: linear-gradient(135deg, #FBBF24 0%, #F59E0B 50%, #D97706 100%) !important;
            color: #090D16 !important;
            font-weight: 700 !important;
            border: none !important;
            border-radius: 10px !important;
            box-shadow: 0 6px 22px rgba(245, 158, 11, 0.32) !important;
            transition: transform 0.16s ease, box-shadow 0.16s ease, filter 0.16s ease;
          }
          button[kind="primary"]::after {
            content: "";
            position: absolute;
            top: 0;
            left: 0;
            width: 40%;
            height: 100%;
            background: linear-gradient(90deg, transparent, rgba(255, 255, 255, 0.45), transparent);
            animation: srvSheen 4.5s ease-in-out infinite;
          }
button[kind="primary"]:hover {
            filter: brightness(1.08);
            transform: translateY(-2px);
            box-shadow: 0 10px 28px rgba(245, 158, 11, 0.48) !important;
          }
          button[kind="secondary"],
          [data-testid="stDownloadButton"] button {
            background: rgba(17, 26, 46, 0.95) !important;
            color: #E2E8F0 !important;
            border: 1px solid rgba(148, 163, 184, 0.28) !important;
            border-radius: 10px !important;
            font-weight: 600 !important;
            transition: all 0.18s ease;
          }
          button[kind="secondary"]:hover,
          [data-testid="stDownloadButton"] button:hover {
            border-color: #38BDF8 !important;
            color: #F8FAFC !important;
            background: #17233B !important;
            transform: translateY(-1px);
            box-shadow: 0 6px 18px rgba(56, 189, 248, 0.18);
          }

          /* Data Tables, Expanders & File Dropzones */
          [data-testid="stDataFrame"],
          [data-testid="stDataEditor"] {
            background: #0A1120;
            border: 1px solid rgba(148, 163, 184, 0.22) !important;
            border-radius: 14px !important;
            overflow: hidden;
            box-shadow: 0 12px 30px rgba(0, 0, 0, 0.35);
            animation: srvFadeUp 0.52s cubic-bezier(0.16, 1, 0.3, 1) both;
          }
          [data-testid="stExpander"] {
            background: rgba(15, 23, 42, 0.72) !important;
            border: 1px solid rgba(148, 163, 184, 0.18) !important;
            border-radius: 13px !important;
          }
          [data-testid="stFileUploaderDropzone"] {
            background: rgba(11, 18, 34, 0.85) !important;
            border: 1.5px dashed rgba(56, 189, 248, 0.45) !important;
            border-radius: 14px !important;
            transition: border-color 0.2s ease, box-shadow 0.2s ease;
          }
          [data-testid="stFileUploaderDropzone"]:hover {
            border-color: #F59E0B !important;
            box-shadow: 0 0 24px rgba(56, 189, 248, 0.15);
          }

          /* Segmented Tabs */
          [data-baseweb="tab-list"] {
            gap: 6px;
            background: rgba(15, 23, 42, 0.90);
            padding: 6px;
            border-radius: 13px;
            border: 1px solid rgba(148, 163, 184, 0.18);
          }
          [data-baseweb="tab"] {
            border-radius: 9px !important;
            padding: 8px 16px !important;
            color: #94A3B8 !important;
            font-weight: 600 !important;
            transition: background 0.2s ease, color 0.2s ease;
          }
          [data-baseweb="tab"][aria-selected="true"] {
            background: rgba(245, 158, 11, 0.18) !important;
            color: #FBBF24 !important;
          }
          [data-baseweb="tab-highlight"] { display: none !important; }

          /* Animated Flowing Progress Bar */
          [data-testid="stProgress"] > div > div > div > div {
            background: linear-gradient(90deg, #F59E0B, #38BDF8, #22C55E, #F59E0B) !important;
            background-size: 220% 100% !important;
            animation: srvFlow 3.5s ease infinite !important;
            box-shadow: 0 0 12px rgba(56, 189, 248, 0.45);
          }

          /* Command Header Card */
          .srv-topbar {
            position: relative;
            overflow: hidden;
            display: flex;
            flex-wrap: wrap;
            align-items: center;
            justify-content: space-between;
            gap: 16px;
            padding: 18px 22px;
            margin-bottom: 20px;
            border-radius: 16px;
            background: linear-gradient(135deg, rgba(15, 23, 42, 0.96) 0%, rgba(10, 16, 31, 0.95) 100%);
            border: 1px solid rgba(56, 189, 248, 0.26);
            box-shadow: 0 16px 38px rgba(0, 0, 0, 0.45), inset 0 1px 0 rgba(255, 255, 255, 0.08);
            animation: srvFadeUp 0.4s cubic-bezier(0.16, 1, 0.3, 1) both;
          }
          .srv-topbar::before {
            content: "";
            position: absolute;
            top: 0;
            left: 0;
            width: 38%;
            height: 2px;
            background: linear-gradient(90deg, transparent, #38BDF8, #FBBF24, transparent);
            animation: srvLaser 4.2s linear infinite;
          }
          .srv-topbar::after {
            content: "";
            position: absolute;
            inset: 0;
            width: 35%;
            background: linear-gradient(90deg, transparent, rgba(56, 189, 248, 0.08), transparent);
            pointer-events: none;
            animation: srvSheen 5.5s ease-in-out infinite;
          }
          .srv-kicker {
            display: flex;
            align-items: center;
            gap: 8px;
            font-family: 'JetBrains Mono', monospace;
            font-size: 11px;
            font-weight: 600;
            letter-spacing: 0.08em;
            color: #38BDF8;
            text-transform: uppercase;
            margin-bottom: 5px;
          }
          .srv-dot {
            width: 8px;
            height: 8px;
            border-radius: 999px;
            background: #22C55E;
            box-shadow: 0 0 10px rgba(34, 197, 94, 0.9);
            display: inline-block;
            animation: srvPulse 2.0s ease-in-out infinite;
          }
          .srv-route {
            display: inline-flex;
            align-items: center;
            padding: 3px 9px;
            margin-left: 6px;
            border-radius: 999px;
            background: rgba(6, 9, 19, 0.72);
            border: 1px solid rgba(56, 189, 248, 0.25);
          }
          .srv-route-dash {
            animation: srvTrackDash 1.4s linear infinite;
          }
          .srv-truck-run {
            animation: srvRouteRun 3.8s ease-in-out infinite;
          }
          .srv-title {
            font-size: 24px;
            font-weight: 700;
            color: #F8FAFC;
            letter-spacing: -0.025em;
            line-height: 1.2;
          }
          .srv-stats {
            display: flex;
            flex-wrap: wrap;
            gap: 10px;
            align-items: center;
          }
          .srv-chip {
            background: rgba(6, 9, 19, 0.80);
            border: 1px solid rgba(148, 163, 184, 0.22);
            border-radius: 11px;
            padding: 8px 14px;
            text-align: right;
            min-width: 92px;
            transition: transform 0.22s ease, border-color 0.22s ease, box-shadow 0.22s ease;
          }
          .srv-chip:hover {
            transform: translateY(-2px);
            border-color: rgba(245, 158, 11, 0.55);
            box-shadow: 0 6px 16px rgba(245, 158, 11, 0.16);
          }
          .srv-chip-lbl {
            font-size: 10px;
            text-transform: uppercase;
            letter-spacing: 0.06em;
            color: #64748B;
            font-weight: 600;
          }
          .srv-chip-val {
            font-family: 'JetBrains Mono', monospace;
            font-size: 14px;
            font-weight: 600;
            color: #F8FAFC;
            margin-top: 2px;
          }
          .srv-user-card {
            background: rgba(15, 23, 42, 0.88);
            border: 1px solid rgba(148, 163, 184, 0.22);
            border-radius: 12px;
            padding: 11px 13px;
            margin-bottom: 14px;
            display: flex;
            align-items: center;
            justify-content: space-between;
            box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.05);
          }
          .srv-badge-admin {
            font-size: 10px;
            font-weight: 700;
            letter-spacing: 0.06em;
            padding: 3px 8px;
            border-radius: 6px;
            background: rgba(245, 158, 11, 0.18);
            color: #FBBF24;
            border: 1px solid rgba(245, 158, 11, 0.35);
          }
          .srv-badge-user {
            font-size: 10px;
            font-weight: 700;
            letter-spacing: 0.06em;
            padding: 3px 8px;
            border-radius: 6px;
            background: rgba(56, 189, 248, 0.16);
            color: #38BDF8;
            border: 1px solid rgba(56, 189, 248, 0.35);
          }
        </style>
        """,
        unsafe_allow_html=True,
    )


_apply_server_theme()

st.sidebar.markdown(_render_dispatch_logo_html(), unsafe_allow_html=True)
_role_badge = (
    "<span class='srv-badge-admin'>ADMIN</span>"
    if is_admin
    else "<span class='srv-badge-user'>USER</span>"
)
st.sidebar.markdown(
    f"""
    <div class="srv-user-card">
      <div>
        <div style="font-size:10px;color:#64748B;text-transform:uppercase;letter-spacing:0.06em;">Operator</div>
        <div style="font-size:14px;font-weight:700;color:#F8FAFC;">{_esc_html(auth_user['name'])}</div>
      </div>
      {_role_badge}
    </div>
    """,
    unsafe_allow_html=True,
)

ALL_ADMIN_PAGES = [
    "1. Make Delivery Advice (from database)",
    "2. Quick Delivery Advice (upload PDF)",
    "3. Orders Database",
    "4. Saved Delivery Advices",
    "5. Backup",
    "6. Users & Passwords",
    "7. Recently Deleted",
    "8. Signed Delivery Notes",
]
USER_PAGES = [
    "1. Make Delivery Advice (from database)",
    "2. Quick Delivery Advice (upload PDF)",
    "3. Orders Database",
    "4. Saved Delivery Advices",
    "8. Signed Delivery Notes",
]
PAGES = ALL_ADMIN_PAGES if is_admin else USER_PAGES

page = st.sidebar.radio("Navigation", PAGES, label_visibility="collapsed")

st.sidebar.divider()
if st.sidebar.button("🔒 Lock / Sign Out", use_container_width=True):
    for k in list(ss.keys()):
        del ss[k]
    st.rerun()

_ord_cnt = sum(1 for f in os.listdir(ORDERS_DIR) if f.startswith("ORD_") and f.endswith(".json"))
_da_cnt = sum(1 for f in os.listdir(ADVICES_DIR) if f.startswith("DA_") and f.endswith(".json"))
_page_title = re.sub(r"^\d+\.\s*", "", page)

_route_svg = (
    '<span class="srv-route" title="IKK Glass Active Dispatch Pipeline">'
    '<svg width="96" height="16" viewBox="0 0 96 16" fill="none" aria-hidden="true">'
    '<circle cx="7" cy="9" r="3" fill="#F59E0B"/>'
    '<line x1="12" y1="9" x2="84" y2="9" stroke="#38BDF8" stroke-width="1.5" '
    'stroke-dasharray="4 4" stroke-opacity="0.55" class="srv-route-dash"/>'
    '<circle cx="89" cy="9" r="3" fill="#22C55E"/>'
    '<g class="srv-truck-run">'
    '<rect x="0" y="3" width="13" height="8" rx="1.5" fill="#FBBF24"/>'
    '<path d="M13 5H17L19 7.5V11H13V5Z" fill="#38BDF8"/>'
    '<circle cx="4" cy="12" r="1.6" fill="#0F172A" stroke="#F8FAFC" stroke-width="0.9"/>'
    '<circle cx="16" cy="12" r="1.6" fill="#0F172A" stroke="#F8FAFC" stroke-width="0.9"/>'
    '</g></svg></span>'
)

st.markdown(
    f"""
    <div class="srv-topbar">
      <div>
        <div class="srv-kicker"><span class="srv-dot"></span> IKK GLASS • DISPATCH &amp; LOGISTICS SERVER {_route_svg}</div>
        <div class="srv-title">{_esc_html(_page_title)}</div>
      </div>
      <div class="srv-stats">
        <div class="srv-chip">
          <div class="srv-chip-lbl">Orders Stored</div>
          <div class="srv-chip-val">{_ord_cnt}</div>
        </div>
        <div class="srv-chip">
          <div class="srv-chip-lbl">Saved Advices</div>
          <div class="srv-chip-val">{_da_cnt}</div>
        </div>
        <div class="srv-chip">
          <div class="srv-chip-lbl">Signed In</div>
          <div class="srv-chip-val">{_esc_html(auth_user['name'])}</div>
        </div>
      </div>
    </div>
    """,
    unsafe_allow_html=True,
)

if ss.get("page_prev") != page:
    flow_reset()
    ss.page_prev = page
if ss.get("flash"):
    st.success(ss.pop("flash"))
if ss.get("flash_err"):
    st.error(ss.pop("flash_err"))
# ---------------------------------------------------------------- 1 & 2: make a delivery advice
def page_make(db):
    ss.setdefault("flow_step", 1)
    step = ss.flow_step
    st.progress(
        {1: 0.1, 2: 0.45, 3: 0.8}[step],
        text={
            1: "Step 1 of 3 - Order",
            2: "Step 2 of 3 - Items & quantity",
            3: "Step 3 of 3 - Details & PDF",
        }[step],
    )

    if step == 1:
        if db:
            st.subheader("Which order?")
            num = st.text_input("Order no. / PI no. / Delivery Note no. / Partial no.", max_chars=8)
            chosen_entry = None
            q_num = num.strip()
            if re.fullmatch(r"\d{8}", q_num):
                hits = find_docs(q_num)
                if not hits:
                    msg = f"{q_num} not found in Orders Database."
                    if is_admin:
                        msg += " Add it first in **3. Orders Database**."
                    st.error(msg)
                else:
                    pending, completed = [], []
                    for doc_row in hits:
                        full = get_full_merged_doc(doc_row["order_no"])
                        if not full:
                            continue
                        active_sources, rem_map = _source_remaining_map(
                            doc_row["order_no"], full.get("sources", [])
                        )
                        exact_srcs = [
                            s for s in active_sources
                            if q_num in (s.get("dn_no"), s.get("partial_no"))
                        ]
                        show_sources = exact_srcs if exact_srcs else active_sources
                        for src in show_sources:
                            sid = src["source_id"]
                            items_s = src.get("items", [])
                            tot_qty = sum(int(it.get("order_qty", 0)) for it in items_s)
                            s_rem = rem_map.get(sid, {})
                            rem_qty = sum(max(0, s_rem.get(int(it["item_no"]), 0)) for it in items_s)
                            tot_s_sqm = sum(
                                (int(it["width"]) * int(it["height"]) / 1_000_000) * int(it.get("order_qty", 0))
                                for it in items_s
                            )
                            rem_sqm = sum(
                                (int(it["width"]) * int(it["height"]) / 1_000_000)
                                * max(0, s_rem.get(int(it["item_no"]), 0))
                                for it in items_s
                            )
                            full_kg = _source_weight_kg(src)
                            if full_kg > 0 and tot_s_sqm > 0:
                                rem_kg = full_kg * (rem_sqm / tot_s_sqm)
                            elif full_kg > 0 and tot_qty > 0:
                                rem_kg = full_kg * (rem_qty / tot_qty)
                            else:
                                rem_kg = 0.0
                            kg_txt = f" | {rem_kg:,.1f} KG" if rem_kg > 0 else ""
                            entry = {
                                "doc_id": doc_row["doc_id"],
                                "order_no": doc_row["order_no"],
                                "src": src,
                                "rem_qty": rem_qty,
                                "rem_sqm": rem_sqm,
                                "kg_txt": kg_txt,
                            }
                            if rem_qty > 0:
                                pending.append(entry)
                            else:
                                completed.append(entry)

                    for e in completed:
                        s = e["src"]
                        st.success(
                            f"✅ COMPLETED (0 QTY)  |  {s.get('doc_type', 'Delivery Note')}  |  "
                            f"Order {e['order_no']}  |  PI {s.get('pi_no') or '-'}  |  "
                            f"Delivery Notes: {s.get('dn_no') or '-'}  |  "
                            f"Partial: {s.get('partial_no') or '-'}  |  "
                            f"0 QTY | 0.00 SQM  |  {s.get('customer', '')}"
                        )

                    if pending:
                        for e in pending:
                            s = e["src"]
                            st.success(
                                f"Found: {s.get('doc_type', 'Delivery Note')}  |  "
                                f"Order {e['order_no']}  |  PI {s.get('pi_no') or '-'}  |  "
                                f"Delivery Notes: {s.get('dn_no') or '-'}  |  "
                                f"Partial: {s.get('partial_no') or '-'}  |  "
                                f"{e['rem_qty']} QTY | {e['rem_sqm']:.2f} SQM{e['kg_txt']}  |  "
                                f"{s.get('customer', '')}"
                            )
                        if len(pending) > 1:
                            pick = st.radio(
                                "Choose Delivery Note to make Delivery Advice",
                                range(len(pending)),
                                key=f"flow_pick_{q_num}",
                                format_func=lambda k: (
                                    f"DN {pending[k]['src'].get('dn_no') or '-'}  |  "
                                    f"Partial {pending[k]['src'].get('partial_no') or '-'}  |  "
                                    f"{pending[k]['rem_qty']} QTY | {pending[k]['rem_sqm']:.2f} SQM"
                                    f"{pending[k]['kg_txt']}  |  {pending[k]['src'].get('customer', '')}"
                                ),
                            )
                            chosen_entry = pending[pick]
                        else:
                            chosen_entry = pending[0]
            elif q_num:
                st.error("The number must be 8 digits.")

            if st.button("Next ➜", type="primary", disabled=chosen_entry is None):
                hdr, items_s = _source_header_items(chosen_entry["order_no"], chosen_entry["src"])
                ss.flow_h, ss.flow_items = hdr, items_s
                ss.flow_doc = chosen_entry["doc_id"]
                ss.flow_source_id = chosen_entry["src"]["source_id"]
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
                    kg_info = f"  |  {hdr['weight_kg']:.2f} KG" if hdr.get("weight_kg") else ""
                    amt_info = (
                        f"  |  SAR {hdr['total_amount_sar']:,.2f} (inc. VAT)"
                        if hdr.get("total_amount_sar")
                        else ""
                    )
                    st.success(
                        f"{hdr['doc_type']}  |  Order {hdr['order_no']}  |  "
                        f"{hdr['customer']}  |  {len(its)} items{kg_info}{amt_info}"
                    )
            if st.button("Next ➜", type="primary", disabled=not (hdr and its)):
                ss.flow_h, ss.flow_items, ss.flow_doc = hdr, its, None
                ss.flow_source_id = None
                ss.flow_step = 2
                st.rerun()
        return

    h, items, doc_id = ss.flow_h, ss.flow_items, ss.flow_doc
    if step == 2:
        st.subheader(f"Order {h['order_no']}")
        st.caption(
            f"{h['customer']}  |  {h['project']}"
            + (f"  |  DNs: {h['dn_no']}" if h.get("dn_no") else "")
        )
        st.markdown("**Select quantities to deliver (SAR / m² & Amount / pc auto-load from Order Confirmation PDFs).**")
        order_key = h["order_no"] if doc_id else None
        rem = remaining_for(order_key, items, source_id=ss.get("flow_source_id"))
        kg_map = _kg_per_piece_map(
            order_key,
            items,
            source_id=ss.get("flow_source_id"),
            header_kg=h.get("weight_kg", 0),
        )
        amt_map, rate_map, vat_pct = _price_per_piece_map(
            order_key,
            items,
            header_vat=h.get("vat_pct", 15.0),
        )
        ss.flow_vat_pct = vat_pct
        chosen = qty_grid(
            "flow_g",
            items,
            rem,
            kg_map=kg_map,
            amt_map=amt_map,
            rate_map=rate_map,
            vat_pct=vat_pct,
        )
        c1, c2 = st.columns(2)
        if c1.button("⬅ Back"):
            flow_reset()
            st.rerun()
        if c2.button("Next ➜", type="primary", disabled=chosen.empty):
            ss.flow_pairs = [
                (
                    int(r["Item"]),
                    int(r["Qty this DN"]),
                    float(r["KG / pc"]),
                    float(r["Amount / pc"]),
                )
                for _, r in chosen.iterrows()
            ]
            ss.pop("flow_d_nw", None)
            ss.pop("flow_d_amt", None)
            ss.flow_step = 3
            st.rerun()
        return

    st.subheader("Delivery details")
    lines = snapshot(items, ss.flow_pairs)
    calc_kg = round(sum(float(l.get("line_kg") or 0) for l in lines), 2)
    calc_sub = round(sum(float(l.get("line_amount") or 0) for l in lines), 2)
    vat_pct = float(ss.get("flow_vat_pct", 15.0))
    calc_vat = round(calc_sub * (vat_pct / 100.0), 2)
    calc_inc = round(calc_sub + calc_vat, 2)
    d = details_form("flow_d", h, default_kg=calc_kg, default_amt=calc_inc)
    st_m1, st_m2, st_m3, st_m4 = st.columns(4)
    st_m1.metric("Total pieces", sum(l["qty"] for l in lines))
    st_m2.metric("Weight (KG)", f"{calc_kg:,.2f}")
    st_m3.metric("Subtotal (Ex-VAT)", f"{calc_sub:,.2f}")
    st_m4.metric(f"Total inc. {vat_pct:.0f}% VAT ({d['currency']})", f"{calc_inc:,.2f}")
    saved_no = ss.get("flow_saved")
    by_txt = ss.get("auth_user", {}).get("name", "")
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
        if b2.button(
            "💾 Save changes" if saved_no == da else "💾 Save Delivery Advice",
            type="primary",
            disabled=bad or taken,
        ):
            rec = to_record(d, doc_id, lines, source_id=ss.get("flow_source_id"))
            save_advice(rec)
            ss.flow_saved = da
            ss.flow_saved_by = _advice_by_text(rec)
            st.rerun()
        if saved_no == da and not bad:
            st.success(f"Saved as {da}. The quantities were taken out of the database.")
            st.download_button(
                "📥 Download Delivery Advice PDF",
                advice_pdf(d, lines, by_text=ss.get("flow_saved_by") or by_txt),
                file_name=f"DELIVERY_ADVICE_{da}_{h['order_no']}.pdf",
                mime="application/pdf",
                type="primary",
            )
            if st.button("🆕 Make another Delivery Advice"):
                flow_reset()
                st.rerun()
    else:
        b2.download_button(
            "📥 Download Delivery Advice PDF",
            advice_pdf(d, lines, by_text=by_txt),
            file_name=f"DELIVERY_ADVICE_{d['da_no'] or 'NEW'}_{h['order_no']}.pdf",
            mime="application/pdf",
            type="primary",
            on_click=_bump_da_counter,
            args=(d["da_no"],),
        )
        if st.button("🆕 Start again"):
            flow_reset()
            st.rerun()


# ---------------------------------------------------------------- 3: orders database (Admin Only)
def upload_ui():
    st.write(
        "Upload **Order Confirmation**, **Work Order** or **Delivery Note** PDFs of any customer "
        "(many at once is fine). Multiple Delivery Notes (`170...` / `180...`) sharing the same "
        "Original Order Nr. (`120...`) are automatically merged together under that Order."
    )
    ups = st.file_uploader("PDFs", type=["pdf"], accept_multiple_files=True, key="db_up")
    if not ups:
        ss.pop("db_saved_keys", None)
        return

    saved_keys = ss.setdefault("db_saved_keys", set())

    save_all = False
    if len(ups) > 1:
        top1, top2 = st.columns([3, 1.5])
        top1.caption(f"{len(ups)} PDFs loaded ({len(saved_keys)} saved in this batch)")
        save_all = top2.button(
            "💾 Save & Merge ALL",
            key="db_save_all",
            type="primary",
            use_container_width=True,
        )

    batch_entries = []

    for idx, up in enumerate(ups):
        key = f"{up.name}_{up.size}_{idx}"
        try:
            hdr, its = parse_order_pdf(up.getvalue())
            hdr, its = dict(hdr), [dict(x) for x in its]
        except Exception as e:
            st.error(f"{up.name}: could not read ({e}).")
            continue

        is_saved = key in saved_keys
        status_icon = "✅ " if is_saved else ""
        label = (
            f"{status_icon}{up.name}  -  {hdr['doc_type']}  |  Order {hdr['order_no'] or '?'}  |  "
            f"DN {hdr['dn_no'] or '-'}  |  {len(its)} items read"
        )

        col_exp, col_btn = st.columns([5.5, 1.2])
        no_text = not hdr["order_no"] and not its

        if no_text:
            with col_exp:
                with st.expander(label, expanded=len(ups) == 1):
                    st.error("No text found in this PDF (maybe a scanned picture).")
            with col_btn:
                st.button("💾 Save", key=key + "side", disabled=True, use_container_width=True)
            continue

        with col_exp:
            with st.expander(label, expanded=len(ups) == 1):
                c1, c2, c3, c4 = st.columns(4)
                hdr["order_no"] = c1.text_input("Original Order / Work order (120...)", hdr["order_no"], key=key + "o")
                hdr["pi_no"] = c2.text_input("PI no.", hdr["pi_no"], key=key + "p")
                hdr["dn_no"] = c3.text_input("Delivery note no. (170...)", hdr["dn_no"], key=key + "d")
                hdr["partial_no"] = c4.text_input("Partial Order nr. (180...)", hdr["partial_no"], key=key + "pa")
                c5, c6, c7 = st.columns(3)
                hdr["customer"] = c5.text_input("Customer", hdr["customer"], key=key + "c")
                hdr["project"] = c6.text_input("Project", hdr["project"], key=key + "pr")
                hdr["destination"] = c7.text_input("Destination", hdr["destination"], key=key + "de")
                r1, r2, r3 = st.columns([2.2, 1, 0.8])
                hdr["reference"] = r1.text_input("Reference", hdr["reference"], key=key + "r")
                hdr["weight_kg"] = r2.number_input(
                    "Total Weight (KG)",
                    min_value=0.0,
                    value=float(hdr.get("weight_kg") or 0.0),
                    step=1.0,
                    format="%.2f",
                    key=key + "w",
                )
                hdr["vat_pct"] = r3.number_input(
                    "Saudi VAT %",
                    min_value=0.0,
                    max_value=50.0,
                    value=float(hdr.get("vat_pct") if hdr.get("vat_pct") is not None else 15.0),
                    step=1.0,
                    format="%.1f",
                    key=key + "vat",
                )
                st.caption("Items (SAR prices are auto-read from Order Confirmation PDFs; edit any cell if needed):")
                df_it = pd.DataFrame(
                    its,
                    columns=["item_no", "ref", "width", "height", "order_qty", "price_sqm", "line_amount", "description"],
                )
                ed = st.data_editor(
                    df_it,
                    num_rows="dynamic",
                    hide_index=True,
                    use_container_width=True,
                    key=key + "t",
                    column_config={
                        "price_sqm": st.column_config.NumberColumn("SAR / m²", min_value=0.0, format="%.2f"),
                        "line_amount": st.column_config.NumberColumn("Amount (Ex-VAT)", min_value=0.0, format="%.2f"),
                    },
                )
                inside_save = st.button("💾 Save & Merge into Order", key=key + "s", type="primary")

        with col_btn:
            side_save = st.button(
                "✅ Saved" if is_saved else "💾 Save",
                key=key + "side",
                type="secondary" if is_saved else "primary",
                use_container_width=True,
            )

        ed_clean = ed.copy()
        for col in ("item_no", "width", "height"):
            ed_clean[col] = pd.to_numeric(ed_clean[col], errors="coerce")
        ed_clean = ed_clean.dropna(subset=["item_no", "width", "height"])
        ed_clean["order_qty"] = pd.to_numeric(ed_clean["order_qty"], errors="coerce").fillna(1)
        ed_clean["price_sqm"] = pd.to_numeric(ed_clean.get("price_sqm", 0), errors="coerce").fillna(0.0)
        ed_clean["line_amount"] = pd.to_numeric(ed_clean.get("line_amount", 0), errors="coerce").fillna(0.0)

        final = []
        for r in ed_clean.itertuples():
            psqm = float(r.price_sqm)
            lamt = float(r.line_amount)
            if lamt <= 0 and psqm > 0:
                lamt = round((int(r.width) * int(r.height) / 1_000_000) * int(r.order_qty) * psqm, 2)
            final.append(
                dict(
                    item_no=int(r.item_no),
                    ref=str("" if pd.isna(r.ref) else r.ref),
                    width=int(r.width),
                    height=int(r.height),
                    order_qty=int(r.order_qty),
                    price_sqm=round(psqm, 2),
                    line_amount=round(lamt, 2),
                    description=str("" if pd.isna(r.description) else r.description),
                )
            )

        if side_save or inside_save:
            if not re.fullmatch(r"\d{8}", hdr["order_no"].strip()):
                st.error(f"{up.name}: Original Order / Work order must be 8 digits.")
            elif not final:
                st.error(f"{up.name}: No items to save.")
            else:
                hdr["order_no"] = hdr["order_no"].strip()
                save_doc(hdr, final, up.getvalue())
                saved_keys.add(key)
                ss.flash = f"{up.name} saved and merged under Order {hdr['order_no']}."
                st.rerun()

        batch_entries.append((key, up.name, hdr, final, up.getvalue()))

    if save_all:
        saved_count, errors = 0, []
        for key, name, hdr, final, blob in batch_entries:
            if key in saved_keys:
                continue
            ord_no = hdr["order_no"].strip()
            if not re.fullmatch(r"\d{8}", ord_no):
                errors.append(f"{name} (Order '{ord_no}' is not 8 digits)")
                continue
            if not final:
                errors.append(f"{name} (no items)")
                continue
            hdr["order_no"] = ord_no
            save_doc(hdr, final, blob)
            saved_keys.add(key)
            saved_count += 1

        if saved_count:
            ss.flash = f"Saved and merged {saved_count} PDF(s) into Orders Database."
        if errors:
            ss.flash_err = "Skipped: " + "; ".join(errors)
        if saved_count or errors:
            st.rerun()
def page_database():
    st.subheader("Orders Database")
    idx = load_index()
    if is_admin:
        with st.expander("➕ Upload orders / delivery notes (PDF)", expanded=not idx):
            upload_ui()
    if not idx:
        st.info("The database is empty. Upload your first order above." if is_admin else "The database is empty.")
        return

    dm = delivered_map()
    f1, f2 = st.columns([3, 1.5])
    q = f1.text_input(
        "🔍 Search",
        placeholder="Order no. / PI / Delivery Note / Partial / Customer / Project",
    ).strip().lower()
    status_filter = f2.selectbox(
        "Status",
        ["All Orders", "Pending (Available > 0)", "Completed (0 left)"],
    )

    docs = [
        r
        for r in idx
        if not q
        or all(
            w
            in " ".join(
                str(r.get(k, ""))
                for k in ("order_no", "pi_no", "dn_no", "partial_no", "customer", "project")
            ).lower()
            for w in q.split()
        )
    ]

    summary, item_rows, filtered_docs = [], [], []
    for r in docs:
        h, its = get_doc(r)
        ordered = sum(i["order_qty"] for i in its)
        deliv = sum(dm.get((r["order_no"], i["item_no"]), {}).get("qty", 0) for i in its)
        avail = sum(
            max(0, i["order_qty"] - dm.get((r["order_no"], i["item_no"]), {}).get("qty", 0))
            for i in its
        )
        if status_filter == "Pending (Available > 0)" and avail <= 0:
            continue
        if status_filter == "Completed (0 left)" and avail > 0:
            continue

        filtered_docs.append(r)
        tot_sqm, avail_sqm, avail_kg = order_sqm_kg(r["order_no"], its, dm)
        sub_sar, vat_pct, vat_sar, tot_inc_sar, deliv_sar, avail_sar = order_financials(r["order_no"], its, dm)
        pct = round((deliv / ordered * 100), 1) if ordered > 0 else 0.0
        status_txt = "✅ Completed" if (ordered > 0 and avail == 0) else "🟡 Pending"
        summary.append(
            {
                "Order (120...)": r["order_no"],
                "Status": status_txt,
                "Done %": pct,
                "Customer": r["customer"],
                "Project": r["project"],
                "Delivery Notes": r["dn_no"],
                "Partial Nrs": r.get("partial_no", ""),
                "PI": r["pi_no"],
                "Items": len(its),
                "Ordered": ordered,
                "Delivered": deliv,
                "Available": avail,
                "Total SQM": round(tot_sqm, 2),
                "Available SQM": round(avail_sqm, 2),
                "Available KG": round(avail_kg, 2),
                "Subtotal (SAR)": round(sub_sar, 2),
                "VAT 15% (SAR)": round(vat_sar, 2),
                "Total (Inc. VAT)": round(tot_inc_sar, 2),
                "Delivered (SAR)": round(deliv_sar, 2),
                "Available (SAR)": round(avail_sar, 2),
                "Sources": r.get("n_sources", 1),
            }
        )
        kg_pc_map = _kg_per_piece_map(r["order_no"], its)
        amt_pc_map, rate_sqm_map, ord_vat = _price_per_piece_map(r["order_no"], its)
        vat_mult = 1.0 + (ord_vat / 100.0)
        for i in its:
            ino = int(i["item_no"])
            e = dm.get((r["order_no"], ino), dict(qty=0, das={}))
            srcs = i.get("sources") or []
            src_txt = ", ".join(f"{s['dn_no'] or s['partial_no']} ({s['qty']})" for s in srcs)
            avail_i = max(0, i["order_qty"] - e["qty"])
            kpc = float(kg_pc_map.get(ino, 0.0) or 0)
            apc = float(amt_pc_map.get(ino, 0.0) or 0)
            psqm = float(rate_sqm_map.get(ino, 0.0) or 0)
            tot_ex_i = i["order_qty"] * apc
            tot_inc_i = tot_ex_i * vat_mult
            avail_sar_i = avail_i * apc * vat_mult
            item_rows.append(
                {
                    "Order": r["order_no"],
                    "Customer": r["customer"],
                    "Item": ino,
                    "Ref": i["ref"],
                    "Size (W x H)": f"{i['width']} x {i['height']}",
                    "Merged From": src_txt,
                    "Ordered": i["order_qty"],
                    "Delivered": e["qty"],
                    "Available": avail_i,
                    "KG / pc": round(kpc, 2),
                    "Available KG": round(avail_i * kpc, 2),
                    "SAR / m²": round(psqm, 2),
                    "Amount / pc": round(apc, 2),
                    "Total (Ex-VAT)": round(tot_ex_i, 2),
                    "Total (Inc. VAT)": round(tot_inc_i, 2),
                    "Available SAR": round(avail_sar_i, 2),
                    "In Delivery Advice": ", ".join(f"{k} ({v})" for k, v in e["das"].items()),
                    "_doc": r["doc_id"],
                }
            )

    sdf = pd.DataFrame(summary)
    if summary:
        r1a, r1b, r1c, r1d = st.columns(4)
        r1a.metric("Orders", len(summary))
        r1b.metric("Ordered QTY", f"{int(sdf['Ordered'].sum()):,}")
        r1c.metric("Delivered QTY", f"{int(sdf['Delivered'].sum()):,}")
        r1d.metric("Available QTY", f"{int(sdf['Available'].sum()):,}")

        r2a, r2b, r2c, r2d = st.columns(4)
        r2a.metric("Available SQM", f"{sdf['Available SQM'].sum():,.2f}")
        r2b.metric("Available KG", f"{sdf['Available KG'].sum():,.1f}")
        r2c.metric("Total Orders (SAR inc. VAT)", f"{sdf['Total (Inc. VAT)'].sum():,.2f}")
        r2d.metric("Available Glass (SAR inc. VAT)", f"{sdf['Available (SAR)'].sum():,.2f}")
    else:
        st.info("No matching orders found for this search / filter.")

    if is_admin:
        tab_orders, tab_items, tab_prices, tab_manage = st.tabs(
            ["📋 Orders Overview", "📦 Items Breakdown", "💰 Edit Prices", "🗑 Remove / Delete"]
        )
    else:
        (tab_orders,) = st.tabs(["📋 Orders Overview"])

    with tab_orders:
        if summary:
            st.dataframe(
                sdf,
                hide_index=True,
                use_container_width=True,
                column_config={
                    "Done %": st.column_config.ProgressColumn(
                        "Done %", min_value=0, max_value=100, format="%.0f%%"
                    ),
                    "Subtotal (SAR)": st.column_config.NumberColumn(format="%.2f"),
                    "VAT 15% (SAR)": st.column_config.NumberColumn(format="%.2f"),
                    "Total (Inc. VAT)": st.column_config.NumberColumn(format="%.2f"),
                    "Delivered (SAR)": st.column_config.NumberColumn(format="%.2f"),
                    "Available (SAR)": st.column_config.NumberColumn(format="%.2f"),
                },
            )
            st.caption(
                f"Showing {len(summary)} order(s) | Total SQM: {sdf['Total SQM'].sum():,.2f} | "
                f"Subtotal (Ex-VAT): SAR {sdf['Subtotal (SAR)'].sum():,.2f} | "
                f"VAT 15%: SAR {sdf['VAT 15% (SAR)'].sum():,.2f} | "
                f"Total (Inc. VAT): SAR {sdf['Total (Inc. VAT)'].sum():,.2f} | "
                f"Available (Inc. VAT): SAR {sdf['Available (SAR)'].sum():,.2f}"
            )
        else:
            st.info("No orders to display.")
    if not is_admin:
        return
    with tab_items:
        labels_filt = {
            r["doc_id"]: f"{r['order_no']} | DNs: {r['dn_no'] or '-'} | {r['customer']}"
            for r in filtered_docs
        }
        idf = pd.DataFrame(item_rows)
        if not idf.empty:
            ic1, ic2 = st.columns([3, 1.5])
            pick = ic1.selectbox(
                "Show items of",
                ["All orders above"] + list(labels_filt),
                format_func=lambda k: k if k == "All orders above" else labels_filt[k],
            )
            only = ic2.checkbox("Only items with quantity available")
            if pick != "All orders above":
                idf = idf[idf["_doc"] == pick]
            if only:
                idf = idf[idf["Available"] > 0]
            st.dataframe(
                idf.drop(columns="_doc"),
                hide_index=True,
                use_container_width=True,
                column_config={
                    "SAR / m²": st.column_config.NumberColumn(format="%.2f"),
                    "Amount / pc": st.column_config.NumberColumn(format="%.2f"),
                    "Total (Ex-VAT)": st.column_config.NumberColumn(format="%.2f"),
                    "Total (Inc. VAT)": st.column_config.NumberColumn(format="%.2f"),
                    "Available SAR": st.column_config.NumberColumn(format="%.2f"),
                },
            )
        else:
            st.info("No items to display.")
    with tab_prices:
        labels_price = {
            r["doc_id"]: f"{r['order_no']} | DNs: {r['dn_no'] or '-'} | {r['customer']}"
            for r in docs
        }
        if not labels_price:
            st.info("No order available.")
        else:
            p_doc = st.selectbox(
                "Select Order to set / update SAR prices",
                list(labels_price),
                format_func=lambda k: labels_price[k],
                key="price_ord_pick",
            )
            p_ord_no = p_doc.replace("ORD_", "", 1)
            full_p = get_full_merged_doc(p_ord_no)
            if full_p:
                p_items = full_p.get("items", [])
                apc_p, rate_p, vat_p = _price_per_piece_map(
                    p_ord_no, p_items, full_p.get("header", {}).get("vat_pct")
                )
                pc1, pc2 = st.columns([1.2, 2.8])
                new_vat = pc1.number_input(
                    "Saudi VAT %",
                    min_value=0.0,
                    max_value=100.0,
                    value=float(vat_p),
                    step=0.5,
                    key=f"vat_{p_ord_no}",
                )
                pc2.caption(
                    "Enter **SAR / m²** for each item (or upload the **Order Confirmation `120...` PDF** above to auto-fill all prices & 15% VAT)."
                )
                p_rows = []
                for it in p_items:
                    ino = int(it["item_no"])
                    sqm_pc = round((int(it["width"]) * int(it["height"])) / 1_000_000, 4)
                    psqm = float(rate_p.get(ino, 0.0) or 0)
                    p_rows.append(
                        {
                            "Item": ino,
                            "Ref": it.get("ref", ""),
                            "Size (W x H)": f"{it['width']} x {it['height']}",
                            "Qty": int(it.get("order_qty", 0)),
                            "m² / pc": sqm_pc,
                            "SAR / m²": round(psqm, 2),
                        }
                    )
                edited_p = st.data_editor(
                    pd.DataFrame(p_rows),
                    hide_index=True,
                    use_container_width=True,
                    disabled=["Item", "Ref", "Size (W x H)", "Qty", "m² / pc"],
                    column_config={
                        "SAR / m²": st.column_config.NumberColumn(
                            "SAR / m²", min_value=0.0, step=5.0, format="%.2f"
                        ),
                    },
                    key=f"price_ed_{p_ord_no}",
                )
                if st.button("Save Order Prices", type="primary", key=f"save_price_{p_ord_no}"):
                    rate_by_item = {
                        int(row["Item"]): float(row["SAR / m²"] or 0.0)
                        for _, row in edited_p.iterrows()
                    }
                    srcs = full_p.get("sources", [])
                    for s in srcs:
                        sub_s = 0.0
                        for sit in s.get("items", []):
                            ino = int(sit["item_no"])
                            psqm = float(rate_by_item.get(ino, 0.0))
                            sqm_pc = (int(sit["width"]) * int(sit["height"])) / 1_000_000
                            apc_val = round(sqm_pc * psqm, 4)
                            lamt = round(apc_val * int(sit.get("order_qty", 0)), 2)
                            sit["price_sqm"] = round(psqm, 2)
                            sit["amount_per_pc"] = apc_val
                            sit["line_amount"] = lamt
                            sub_s += lamt
                        s["vat_pct"] = float(new_vat)
                        s["subtotal_sar"] = round(sub_s, 2)
                        s["vat_amount_sar"] = round(sub_s * (float(new_vat) / 100.0), 2)
                        s["total_amount_sar"] = round(s["subtotal_sar"] + s["vat_amount_sar"], 2)
                    manual_its = None
                    if full_p.get("manual_override"):
                        manual_its = []
                        for it in p_items:
                            it_copy = dict(it)
                            ino = int(it_copy["item_no"])
                            psqm = float(rate_by_item.get(ino, 0.0))
                            sqm_pc = (int(it_copy["width"]) * int(it_copy["height"])) / 1_000_000
                            apc_val = round(sqm_pc * psqm, 4)
                            it_copy["price_sqm"] = round(psqm, 2)
                            it_copy["amount_per_pc"] = apc_val
                            it_copy["line_amount"] = round(apc_val * int(it_copy.get("order_qty", 0)), 2)
                            manual_its.append(it_copy)
                    merged_p = _merge_sources(p_ord_no, srcs, manual_items=manual_its)
                    merged_p["header"]["vat_pct"] = float(new_vat)
                    with open(os.path.join(ORDERS_DIR, f"ORD_{p_ord_no}.json"), "w", encoding="utf-8") as fh:
                        json.dump(merged_p, fh, ensure_ascii=False, indent=1)
                    ss.flash = f"Saved SAR prices for Order {p_ord_no} (VAT {new_vat:g}%)."
                    st.rerun()
    with tab_manage:
        labels_all = {
            r["doc_id"]: f"{r['order_no']} | DNs: {r['dn_no'] or '-'} | {r['customer']}"
            for r in docs
        }
        if not labels_all:
            st.info("No order available to remove (already deleted, or your search shows none).")
        else:
            victim = st.selectbox("Order", list(labels_all), format_func=lambda k: labels_all[k], key="del_doc")
            ord_no = victim.replace("ORD_", "", 1)
            full = get_full_merged_doc(ord_no)
            if full and len(full.get("sources", [])) > 1:
                src_opts = {
                    s["source_id"]: f"{s['doc_type']} | DN {s.get('dn_no') or '-'} | Partial {s.get('partial_no') or '-'}"
                    for s in full["sources"]
                }
                src_pick = st.selectbox(
                    "Remove only one Delivery Note source",
                    list(src_opts),
                    format_func=lambda k: src_opts[k],
                )
                if st.button("Remove selected source"):
                    delete_source_from_order(ord_no, src_pick)
                    ss.flash = f"Removed {src_pick} from Order {ord_no}."
                    st.rerun()
                st.divider()
            st.caption("Delivery advices already saved for it stay in **4. Saved Delivery Advices**.")
            if st.checkbox("Yes, delete entire order", key="del_ord_yes") and st.button("Delete order"):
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
    idx = load_index()
    docs_by_id = {r["doc_id"]: r for r in idx}
    docs_by_ord = {r["order_no"]: r for r in idx}

    def find_linked(rec):
        return docs_by_id.get(rec.get("doc_id")) or docs_by_ord.get(rec.get("order_no"), {})

    def hay(rec):
        d = find_linked(rec)
        return " ".join(
            str(x)
            for x in (
                rec["da_no"],
                rec["order_no"],
                d.get("pi_no", ""),
                d.get("dn_no", ""),
                d.get("partial_no", ""),
                rec["customer"],
                rec["project"],
                rec["truck"],
                _advice_by_text(rec),
            )
        ).lower()

    q = st.text_input(
        "🔍 Find",
        placeholder="Delivery Advice no. / Order no. / PI no. / Delivery Note no. / customer / user",
    ).strip().lower()
    matches = [r for r in recs if all(w in hay(r) for w in q.split())] if q else recs
    if not matches:
        st.warning("Nothing found. Check the number and try again.")
        return
    shown = matches if q else matches[:5]
    st.dataframe(
        pd.DataFrame(
            [
                {
                    "Delivery Advice #": r["da_no"],
                    "Date": r["date"],
                    "Order": r["order_no"],
                    "PI": find_linked(r).get("pi_no", ""),
                    "Delivery Note": find_linked(r).get("dn_no", ""),
                    "Customer": r["customer"],
                    "Truck": r["truck"],
                    "Pieces": sum(int(l["qty"]) for l in r["lines"]),
                    "Weight (KG)": r.get("net_weight") or round(sum(float(l.get("line_kg") or 0) for l in r["lines"]), 2) or "",
                    "Amount": (
                        f"{r.get('currency', 'SAR')} {r['total_amount']}"
                        if r.get("total_amount")
                        else (round(sum(float(l.get("line_amount") or 0) for l in r["lines"]), 2) or "")
                    ),
                    "By": _advice_by_text(r),
                }
                for r in shown
            ]
        ),
        hide_index=True,
        use_container_width=True,
        height=int(min(36 * (len(shown) + 1) + 4, 220)),
    )
    if not q and len(matches) > 5:
        st.caption(f"Showing the latest 5 of {len(matches)}. Type in **Find** to search the others.")

    st.markdown("**Open one to edit, download or delete**" if is_admin else "**Open one to edit or download**")
    nos = [r["da_no"] for r in matches]
    da = st.selectbox("Delivery Advice #", nos, label_visibility="collapsed")
    rec = next(r for r in recs if r["da_no"] == da)
    by_info = _advice_by_text(rec)
    if by_info:
        st.caption(f"Delivery Advice by: **{by_info}**")

    doc = doc_by_id(rec.get("doc_id"), rec.get("order_no"))
    if doc:
        full = get_full_merged_doc(doc["order_no"])
        src_id = rec.get("source_id")
        src = (
            next((s for s in (full or {}).get("sources", []) if s.get("source_id") == src_id), None)
            if src_id
            else None
        )
        if src:
            h, items = _source_header_items(doc["order_no"], src)
        else:
            h, items = get_doc(doc)
    else:
        st.warning(
            "The order of this delivery advice is not in the database any more. "
            "You can edit the details and download it, but not change the quantities."
        )
        h = dict(
            order_no=rec["order_no"],
            customer=rec["customer"],
            project=rec["project"],
            reference=rec["reference"],
            destination=rec["destination"],
        )
        items = [
            dict(
                item_no=l["item_no"],
                ref=l["ref"],
                width=l["width"],
                height=l["height"],
                order_qty=int(l["qty"]),
                description=l["description"],
            )
            for l in rec["lines"]
        ]
    key = f"edit_{da}"
    d = details_form(key, h, rec)
    st.markdown("**Items and quantities**")
    rem = (
        remaining_for(h["order_no"], items, exclude=da, source_id=rec.get("source_id"))
        if doc
        else {i["item_no"]: i["order_qty"] for i in items}
    )
    kg_map = (
        _kg_per_piece_map(
            h["order_no"],
            items,
            source_id=rec.get("source_id"),
            header_kg=h.get("weight_kg", 0),
        )
        if doc
        else {}
    )
    amt_map, rate_map, _vat_pct = _price_per_piece_map(h["order_no"], items) if doc else ({}, {}, 15.0)
    preset_kg = {
        int(l["item_no"]): float(l["kg_per_pc"])
        for l in rec["lines"]
        if l.get("kg_per_pc") is not None
    }
    preset_amt = {
        int(l["item_no"]): float(l["amount_per_pc"])
        for l in rec["lines"]
        if l.get("amount_per_pc") is not None
    }
    chosen = qty_grid(
        key + "_g",
        items,
        rem,
        preset={l["item_no"]: int(l["qty"]) for l in rec["lines"]},
        kg_map=kg_map,
        preset_kg=preset_kg,
        amt_map=amt_map,
        rate_map=rate_map,
        preset_amt=preset_amt,
        vat_pct=_vat_pct,
    )
    lines = snapshot(
        items,
        [
            (
                int(r["Item"]),
                int(r["Qty this DN"]),
                float(r["KG / pc"]),
                float(r["Amount / pc"]),
            )
            for _, r in chosen.iterrows()
        ],
    )

    new_no = d["da_no"]
    bad = not re.fullmatch(r"[A-Za-z0-9_-]+", new_no or "")
    taken = (not bad) and new_no != da and os.path.exists(adv_path(new_no))
    if taken:
        st.error(f"{new_no} is already used by another delivery advice.")
    c1, c2, _c3 = st.columns(3)
    if c1.button("💾 Save changes", type="primary", disabled=bad or taken or not lines):
        save_advice(
            to_record(
                d,
                doc["doc_id"] if doc else rec.get("doc_id"),
                lines,
                rec.get("created"),
                source_id=rec.get("source_id"),
                prev_rec=rec,
            ),
            old_no=da,
        )
        flow_reset()
        ss.flash = f"{new_no} updated. Any reduced quantities returned to the order."
        st.rerun()
    if lines:
        c2.download_button(
            "📥 Download PDF",
            advice_pdf(d, lines, by_text=by_info),
            file_name=f"DELIVERY_ADVICE_{new_no}_{rec['order_no']}.pdf",
            mime="application/pdf",
        )
    if is_admin:
        with st.expander("🗑 Delete this delivery advice"):
            st.caption("Its quantities go back to the database as available.")
            if st.checkbox("Yes, delete it", key=key + "_yes") and st.button("Delete", key=key + "_del"):
                delete_advice(da)
                flow_reset()
                ss.flash = f"{da} deleted. Quantities are available again."
                st.rerun()


# ---------------------------------------------------------------- 5: backup (Admin Only)
def page_backup():
    st.subheader("Backup")
    st.warning(
        "The online app can lose its saved data when it restarts or is updated. "
        "Download a backup after your work, and restore it here when the app is empty."
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for folder in (ORDERS_DIR, ADVICES_DIR, SIGNED_DNS_DIR):
            for f in os.listdir(folder):
                z.write(os.path.join(folder, f), os.path.join(os.path.basename(folder), f))
    st.download_button(
        "📥 Download backup (orders + delivery advices + signed DNs)",
        buf.getvalue(),
        file_name=f"delivery_advice_backup_{date.today():%Y%m%d}.zip",
        mime="application/zip",
        type="primary",
    )
    st.divider()
    up = st.file_uploader("Restore from a backup file", type=["zip"])
    if up and st.button("Restore"):
        n = 0
        with zipfile.ZipFile(io.BytesIO(up.getvalue())) as z:
            for name in z.namelist():
                parts = name.replace("\\", "/").split("/")
                if len(parts) == 2 and parts[0] in ("orders", "advices", "signed_dns") and parts[1]:
                    dest_dir = (
                        ORDERS_DIR
                        if parts[0] == "orders"
                        else (SIGNED_DNS_DIR if parts[0] == "signed_dns" else ADVICES_DIR)
                    )
                    target = os.path.join(
                        dest_dir,
                        os.path.basename(parts[1]),
                    )
                    with open(target, "wb") as f:
                        f.write(z.read(name))
                    n += 1
        _migrate_legacy_orders()
        ss.flash = f"Restored {n} files."
        st.rerun()


# ---------------------------------------------------------------- 6: users & passwords (Admin Only)
def page_users():
    st.subheader("Users & Passwords")
    store = _read_auth_store()
    users = store.get("users") or {}

    st.markdown("**Extra User Accounts (1, 2, 4 only — no Database, Backup, or Reboot)**")
    if not users:
        st.info("No extra user accounts configured. Access is locked behind your unlock code.")
    for key, u in list(users.items()):
        has_pw = bool(u.get("hash") and u.get("salt"))
        c1, c2, c3, c4 = st.columns([2, 3, 2, 1])
        c1.markdown(
            f"**{u['name']}**  \n"
            + ("🟢 Active" if has_pw else "🟡 Password not set yet")
        )
        new_pw = c2.text_input(
            f"Password for {u['name']}",
            type="password",
            key=f"pw_edit_{key}",
            placeholder=f"New password for {u['name']}",
            label_visibility="collapsed",
        )
        if c3.button("Set / Change", key=f"pw_save_{key}"):
            if len(new_pw.strip()) < 4:
                st.error("Password must be at least 4 characters.")
            else:
                users[key] = {
                    "name": u["name"],
                    **_hash_password(new_pw.strip()),
                    "updated_at": datetime.now().isoformat(timespec="seconds"),
                }
                store["users"] = users
                _write_auth_store(store)
                ss.flash = f"Password updated for {u['name']}."
                st.rerun()
        if c4.button("🗑", key=f"pw_del_{key}", help=f"Remove {u['name']}"):
            del users[key]
            store["users"] = users
            _write_auth_store(store)
            ss.flash = f"Removed user {u['name']}."
            st.rerun()

    st.divider()
    with st.form("add_new_user_form"):
        st.markdown("**Add New User**")
        nu1, nu2 = st.columns(2)
        new_name = nu1.text_input("User Name", placeholder="e.g. KARIM")
        new_pass = nu2.text_input("Password", type="password", placeholder="Minimum 4 characters")
        if st.form_submit_button("➕ Add User", type="primary"):
            clean = new_name.strip()
            k = clean.upper()
            if not re.fullmatch(r"[A-Za-z0-9 _-]{2,32}", clean):
                st.error("User name must be 2-32 letters/numbers.")
            elif k in ("ADMIN", (store.get("admin_name") or "").strip().upper()):
                st.error("Cannot use Admin's name for a User.")
            elif k in users:
                st.error(f"User {clean} already exists.")
            elif len(new_pass.strip()) < 4:
                st.error("Password must be at least 4 characters.")
            else:
                users[k] = {
                    "name": clean,
                    **_hash_password(new_pass.strip()),
                    "updated_at": datetime.now().isoformat(timespec="seconds"),
                }
                store["users"] = users
                _write_auth_store(store)
                ss.flash = f"Added user {clean}."
                st.rerun()

    st.divider()
    with st.form("update_admin_form"):
        st.markdown("**Admin Name & Password**")
        ac1, ac2 = st.columns(2)
        adm_name = ac1.text_input("Admin Name", value=store.get("admin_name") or "SIAM")
        adm_pw = ac2.text_input("New Admin Password", type="password", placeholder="Leave blank to keep unchanged")
        if st.form_submit_button("Update Admin Credentials"):
            clean_adm = adm_name.strip()
            if clean_adm.upper() in users:
                st.error(f"{clean_adm} is already a User name.")
            else:
                if clean_adm:
                    store["admin_name"] = clean_adm
                if adm_pw.strip():
                    if _env_unlock_code():
                        st.warning("UNLOCK_CODE / ADMIN_PASSWORD is set in Secrets/Environment and overrides file password.")
                    elif len(adm_pw.strip()) < 4:
                        st.error("Admin password must be at least 4 characters.")
                        st.stop()
                    else:
                        store["admin"] = _hash_password(adm_pw.strip())
                        store["admin_updated_at"] = datetime.now().isoformat(timespec="seconds")
                _write_auth_store(store)
                ss.flash = "Admin credentials updated."
                st.rerun()


# ---------------------------------------------------------------- recycle bin
def _trash_put(kind, label, files, extra=None):
    stamp = datetime.now().strftime("%Y%m%d%H%M%S%f")
    folder = os.path.join(TRASH_DIR, f"{kind}_{stamp}")
    os.makedirs(folder, exist_ok=True)
    moved = []
    for path, target in files:
        if os.path.exists(path):
            shutil.move(path, os.path.join(folder, os.path.basename(path)))
            moved.append({"name": os.path.basename(path), "target": target})
    meta = {
        "kind": kind,
        "label": label,
        "deleted_at": datetime.now().isoformat(timespec="seconds"),
        "deleted_by": ss.get("auth_user", {}).get("name", ""),
        "files": moved,
        "extra": extra or {},
    }
    with open(os.path.join(folder, "meta.json"), "w", encoding="utf-8") as fh:
        json.dump(meta, fh, ensure_ascii=False, indent=1)


def delete_source_from_order(order_no: str, source_id: str):
    full = get_full_merged_doc(order_no)
    if not full:
        return
    src = next((s for s in full.get("sources", []) if s.get("source_id") == source_id), None)
    remaining = [s for s in full.get("sources", []) if s.get("source_id") != source_id]
    if src:
        tag = src.get("dn_no") or src.get("partial_no") or source_id
        _trash_put(
            "source",
            f"Delivery Note {tag} of Order {order_no}",
            [(os.path.join(ORDERS_DIR, f"{source_id}.pdf"), "orders")],
            extra={"order_no": order_no, "source": src},
        )
    ord_path = os.path.join(ORDERS_DIR, f"ORD_{order_no}.json")
    if not remaining:
        if os.path.exists(ord_path):
            os.remove(ord_path)
        return
    merged = _merge_sources(order_no, remaining)
    with open(ord_path, "w", encoding="utf-8") as fh:
        json.dump(merged, fh, ensure_ascii=False, indent=1)


def delete_doc(doc_id):
    order_no = doc_id.replace("ORD_", "", 1)
    full = get_full_merged_doc(order_no)
    files = []
    label = f"Order {order_no}"
    if full:
        cust = full.get("header", {}).get("customer", "")
        if cust:
            label += f" | {cust}"
        for s in full.get("sources", []):
            files.append((os.path.join(ORDERS_DIR, f"{s['source_id']}.pdf"), "orders"))
    files.append((os.path.join(ORDERS_DIR, f"{doc_id}.json"), "orders"))
    _trash_put("order", label, files)
# ---------------------------------------------------------------- 7: recently deleted (Admin Only)
def purge_trash():
    cutoff = datetime.now() - timedelta(days=TRASH_DAYS)
    for name in os.listdir(TRASH_DIR):
        folder = os.path.join(TRASH_DIR, name)
        try:
            with open(os.path.join(folder, "meta.json"), encoding="utf-8") as fh:
                when = datetime.fromisoformat(json.load(fh)["deleted_at"])
        except Exception:
            continue
        if when < cutoff:
            shutil.rmtree(folder, ignore_errors=True)


def load_trash():
    out = []
    for name in os.listdir(TRASH_DIR):
        try:
            with open(os.path.join(TRASH_DIR, name, "meta.json"), encoding="utf-8") as fh:
                m = json.load(fh)
            age = (datetime.now() - datetime.fromisoformat(m["deleted_at"])).days
            m["folder"] = name
            m["days_left"] = max(0, TRASH_DAYS - age)
            out.append(m)
        except Exception:
            pass
    return sorted(out, key=lambda m: m["deleted_at"], reverse=True)


def restore_trash(folder_name):
    folder = os.path.join(TRASH_DIR, folder_name)
    try:
        with open(os.path.join(folder, "meta.json"), encoding="utf-8") as fh:
            m = json.load(fh)
    except Exception:
        return False, "This item could not be read."
    if m["kind"] == "source":
        order_no = m["extra"]["order_no"]
        src = m["extra"]["source"]
        full = get_full_merged_doc(order_no)
        sources = [
            s for s in (full or {}).get("sources", []) if s.get("source_id") != src["source_id"]
        ]
        sources.append(src)
        merged = _merge_sources(order_no, sources)
        with open(os.path.join(ORDERS_DIR, f"ORD_{order_no}.json"), "w", encoding="utf-8") as fh:
            json.dump(merged, fh, ensure_ascii=False, indent=1)
        for f in m["files"]:
            shutil.move(os.path.join(folder, f["name"]), os.path.join(ORDERS_DIR, f["name"]))
    else:
        for f in m["files"]:
            tdir = ORDERS_DIR if f["target"] == "orders" else (SIGNED_DNS_DIR if f["target"] == "signed_dns" else ADVICES_DIR)
            if os.path.exists(os.path.join(tdir, f["name"])):
                return False, (
                    f"Cannot restore: {f['name']} already exists now. "
                    "Delete the new one first, then restore."
                )
        for f in m["files"]:
            tdir = ORDERS_DIR if f["target"] == "orders" else (SIGNED_DNS_DIR if f["target"] == "signed_dns" else ADVICES_DIR)
            shutil.move(os.path.join(folder, f["name"]), os.path.join(tdir, f["name"]))
    shutil.rmtree(folder, ignore_errors=True)
    return True, f"Restored: {m['label']}"


def page_trash():
    st.subheader("Recently Deleted")
    st.caption(f"Deleted items are kept {TRASH_DAYS} days, then removed forever.")
    purge_trash()
    items = load_trash()
    if not items:
        st.info("Nothing deleted recently.")
        return
    kind_txt = {"order": "Order", "source": "Delivery Note", "advice": "Delivery Advice", "signed_dn": "Signed Delivery Note"}
    for m in items:
        c1, c2, c3 = st.columns([5, 1.6, 1.8])
        c1.markdown(
            f"**{m['label']}**  \n"
            f"{kind_txt.get(m['kind'], m['kind'])} | deleted {m['deleted_at'].replace('T', ' ')} "
            f"by {m.get('deleted_by') or '-'} | **{m['days_left']} days left**"
        )
        if c2.button("↩ Restore", key=f"tr_rs_{m['folder']}"):
            ok, msg = restore_trash(m["folder"])
            ss["flash" if ok else "flash_err"] = msg
            st.rerun()
        if c3.button("❌ Delete forever", key=f"tr_del_{m['folder']}"):
            shutil.rmtree(os.path.join(TRASH_DIR, m["folder"]), ignore_errors=True)
            ss.flash = f"{m['label']} permanently deleted."
            st.rerun()


# ---------------------------------------------------------------- 8: signed delivery notes & advices
def _sdn_meta_path(doc_key: str) -> str:
    clean = re.sub(r"[^A-Za-z0-9_-]", "", str(doc_key).strip())
    return os.path.join(SIGNED_DNS_DIR, f"SDN_{clean}.json")


def _sdn_pdf_path(doc_key: str) -> str:
    clean = re.sub(r"[^A-Za-z0-9_-]", "", str(doc_key).strip())
    return os.path.join(SIGNED_DNS_DIR, f"SDN_{clean}.pdf")


def load_signed_dns():
    rows = []
    if not os.path.exists(SIGNED_DNS_DIR):
        return rows
    for fn in sorted(os.listdir(SIGNED_DNS_DIR)):
        if fn.startswith("SDN_") and fn.endswith(".json"):
            p = os.path.join(SIGNED_DNS_DIR, fn)
            try:
                with open(p, "r", encoding="utf-8") as fh:
                    d = json.load(fh)
                doc_key = str(d.get("doc_key") or d.get("dn_no") or d.get("da_no") or "").strip()
                if not doc_key:
                    doc_key = fn[4:-5]
                pdf_p = _sdn_pdf_path(doc_key)
                if doc_key and os.path.exists(pdf_p):
                    d["doc_key"] = doc_key
                    d["pdf_path"] = pdf_p
                    d["meta_path"] = p
                    rows.append(d)
            except Exception:
                pass
    return sorted(
        rows,
        key=lambda r: (r.get("uploaded_at", ""), r.get("dn_no", ""), r.get("da_no", "")),
        reverse=True,
    )


def delete_signed_dn(doc_key: str, display_label: str = ""):
    clean = re.sub(r"[^A-Za-z0-9_-]", "", str(doc_key).strip())
    lbl = display_label or f"Signed Document {clean}"
    _trash_put(
        "signed_dn",
        lbl,
        [
            (_sdn_pdf_path(clean), "signed_dns"),
            (_sdn_meta_path(clean), "signed_dns"),
        ],
    )


def _split_pdf_pages(blob: bytes, page_indices: list) -> bytes:
    """Extract 0-based page_indices from blob into a standalone PDF."""
    indices = [int(i) for i in page_indices]
    if not indices:
        return b""
    # 1) Try pypdf if installed
    try:
        from pypdf import PdfReader, PdfWriter

        reader = PdfReader(io.BytesIO(blob))
        writer = PdfWriter()
        for idx in indices:
            if 0 <= idx < len(reader.pages):
                writer.add_page(reader.pages[idx])
        out = io.BytesIO()
        writer.write(out)
        return out.getvalue()
    except Exception:
        pass
    # 2) Try pypdfium2 (bundled with pdfplumber) for fast lossless PDF splitting
    try:
        import pypdfium2 as pdfium

        src_doc = pdfium.PdfDocument(blob)
        dst_doc = pdfium.PdfDocument.new()
        valid = [i for i in indices if 0 <= i < len(src_doc)]
        dst_doc.import_pages(src_doc, pages=valid)
        out = io.BytesIO()
        dst_doc.save(out)
        dst_doc.close()
        src_doc.close()
        return out.getvalue()
    except Exception:
        pass
    # 3) Raster fallback via pdfplumber + reportlab
    out = io.BytesIO()
    c = rl_canvas.Canvas(out)
    with pdfplumber.open(io.BytesIO(blob)) as pdf:
        for idx in indices:
            if not (0 <= idx < len(pdf.pages)):
                continue
            pg = pdf.pages[idx]
            pw_pt = float(pg.width or 595.0)
            ph_pt = float(pg.height or 842.0)
            c.setPageSize((pw_pt, ph_pt))
            im = pg.to_image(resolution=150).original.convert("RGB")
            c.drawImage(ImageReader(im), 0, 0, width=pw_pt, height=ph_pt)
            c.showPage()
    c.save()
    return out.getvalue()


def _normalize_ocr_digits(raw: str) -> str:
    tbl = str.maketrans(
        {
            "O": "0",
            "o": "0",
            "D": "0",
            "I": "1",
            "l": "1",
            "|": "1",
            "i": "1",
            "S": "5",
            "s": "5",
            "B": "8",
            "Z": "2",
            "z": "2",
        }
    )
    return raw.translate(tbl)


def _get_ocr_engine():
    """Return ('tesseract', '') or ('rapidocr', '') or (None, reason)."""
    try:
        import pytesseract

        pytesseract.get_tesseract_version()
        return "tesseract", ""
    except Exception:
        pass
    try:
        from rapidocr_onnxruntime import RapidOCR  # noqa: F401

        return "rapidocr", ""
    except Exception:
        pass
    return (
        None,
        "OCR is not installed on the server. Add tesseract-ocr to packages.txt and pytesseract to requirements.txt.",
    )


def _run_ocr_on_image(im, engine: str) -> str:
    try:
        from PIL import ImageOps

        gray = ImageOps.autocontrast(im.convert("L"))
    except Exception:
        gray = im
    if engine == "tesseract":
        import pytesseract

        return pytesseract.image_to_string(gray, config="--psm 6") or ""
    if engine == "rapidocr":
        import numpy as np
        from rapidocr_onnxruntime import RapidOCR

        ocr_inst = ss.get("_rapidocr_inst")
        if ocr_inst is None:
            ocr_inst = RapidOCR()
            ss["_rapidocr_inst"] = ocr_inst
        res, _ = ocr_inst(np.array(gray.convert("RGB")))
        if res:
            return "\n".join(str(item[1]) for item in res if len(item) >= 2)
    return ""


def _parse_dn_fields_from_text(txt: str) -> dict:
    dn_no = ""
    da_no = ""
    is_da = bool(re.search(r"DELIVERY\s*ADVICE", txt, re.IGNORECASE))

    m_dn = re.search(
        r"(?:DELIVERY\s*NOTE\s*(?:N[ro]\.?,?|#)?|D\.?\s*N\.?\s*(?:N[ro]\.?,?|#))[:.;,\s]*([0-9OoDdIl|iSsBZz -]{6,12})",
        txt,
        re.IGNORECASE,
    )
    if m_dn:
        cleaned = re.sub(r"[\s-]+", "", _normalize_ocr_digits(m_dn.group(1)))
        m17 = re.search(r"(17\d{6})", cleaned)
        if m17:
            dn_no = m17.group(1)

    if not dn_no:
        m_any = re.search(r"\b(17\s*\d{2}\s*\d{4})\b", txt)
        if m_any:
            dn_no = re.sub(r"\s+", "", m_any.group(1))

    m_da = re.search(
        r"(?:DELIVERY\s*ADVICE|DA\s*(?:No\.?|Nr\.?|#))[:.;,#\s]*([0-9OoDdIl|iSsBZz -]{6,12})",
        txt,
        re.IGNORECASE,
    )
    if m_da:
        cleaned_da = re.sub(r"[\s-]+", "", _normalize_ocr_digits(m_da.group(1)))
        m200 = re.search(r"(200\d{5})", cleaned_da)
        if m200:
            da_no = m200.group(1)

    if not da_no:
        m_200 = re.search(r"\b(200\s*\d{5})\b", _normalize_ocr_digits(txt))
        if m_200:
            da_no = re.sub(r"\s+", "", m_200.group(1))

    order_no = ""
    m_ord = re.search(
        r"(?:IKK\s*order\s*No\.?|Order\s*Nr\.?)\s*[:.;]?\s*([0-9OoIl|]{8})",
        txt,
        re.IGNORECASE,
    )
    if m_ord:
        order_no = _normalize_ocr_digits(m_ord.group(1))
    if not order_no:
        m_120 = re.search(r"\b(120\d{5})\b", txt)
        if m_120:
            order_no = m_120.group(1)

    pi_no = ""
    m_pi = re.search(r"\bPI\s*#?\s*([0-9]{6,10})\b", txt, re.IGNORECASE)
    if m_pi:
        pi_no = m_pi.group(1)

    dn_date = ""
    m_dt = re.search(
        r"\b(?:Delivery\s*Date|Date)\s*:\s*([0-9]{1,2}[./-][0-9A-Za-z]{1,3}[./-][0-9]{2,4})",
        txt,
        re.IGNORECASE,
    )
    if m_dt:
        dn_date = m_dt.group(1)

    customer = ""
    m_cust = re.search(r"Customer\s*:\s*[\r\n]+([^\r\n]+)", txt, re.IGNORECASE)
    if not m_cust:
        m_cust = re.search(r"Customer\s*:\s*([^\r\n]+)", txt, re.IGNORECASE)
    if m_cust:
        cand = m_cust.group(1).strip()
        cand = re.split(r"\s+IKK\s+order\s+No", cand, flags=re.IGNORECASE)[0].strip()
        if cand and not cand.lower().startswith("p.o.box"):
            customer = cand

    project = ""
    m_proj = re.search(r"Project\s*:\s*([^\r\n]+)", txt, re.IGNORECASE)
    if m_proj:
        cand_p = re.split(r"\s+Reference\s*:", m_proj.group(1), flags=re.IGNORECASE)[0].strip()
        project = cand_p

    printed_page = None
    m_pg = re.search(r"\bPage\s+(\d+)\b", txt, re.IGNORECASE)
    if m_pg:
        try:
            printed_page = int(m_pg.group(1))
        except Exception:
            printed_page = None

    doc_kind = (
        "Delivery Advice (200...)"
        if (da_no or is_da)
        else ("Delivery Note (170...)" if dn_no else "Image Scan")
    )
    return {
        "doc_kind": doc_kind,
        "dn_no": dn_no,
        "da_no": da_no,
        "order_no": order_no,
        "pi_no": pi_no,
        "dn_date": dn_date,
        "customer": customer,
        "project": project,
        "printed_page": printed_page,
        "has_text": bool(txt.strip()),
    }


def _extract_page_dn_info(page, ocr_engine=None) -> dict:
    txt = page.extract_text() or ""
    parsed = _parse_dn_fields_from_text(txt)
    if parsed["dn_no"] or parsed["da_no"]:
        return parsed

    if ocr_engine:
        try:
            hdr_crop = page.crop((0, 0, page.width, page.height * 0.45))
            hdr_im = hdr_crop.to_image(resolution=160).original
            ocr_txt = _run_ocr_on_image(hdr_im, ocr_engine)
            parsed_ocr = _parse_dn_fields_from_text(ocr_txt)
            if parsed_ocr["dn_no"] or parsed_ocr["da_no"]:
                return parsed_ocr
            if parsed_ocr["has_text"] and not parsed["has_text"]:
                parsed = parsed_ocr
            bot_crop = page.crop((0, page.height * 0.55, page.width, page.height))
            bot_im = bot_crop.to_image(resolution=150).original.rotate(180, expand=True)
            parsed_180 = _parse_dn_fields_from_text(_run_ocr_on_image(bot_im, ocr_engine))
            if parsed_180["dn_no"] or parsed_180["da_no"]:
                return parsed_180
        except Exception:
            pass

    return parsed


def _db_dn_da_lookup_maps():
    """Return (by_dn, by_da) cross-reference dicts from Orders Database + Saved Advices."""
    by_dn = {}
    by_da = {}
    by_ord = {}
    for ord_row in load_index():
        ono = str(ord_row.get("order_no", "")).strip()
        if ono:
            by_ord[ono] = ord_row
        for d_str in re.split(r"[,\s]+", str(ord_row.get("dn_no", ""))):
            d_clean = re.sub(r"[^0-9A-Za-z_-]", "", d_str.strip())
            if d_clean:
                entry = dict(ord_row)
                entry.setdefault("da_list", [])
                by_dn[d_clean] = entry

    for rec in load_advices():
        da_clean = re.sub(r"[^A-Za-z0-9_-]", "", str(rec.get("da_no", "")).strip())
        if not da_clean:
            continue
        ono = str(rec.get("order_no", "")).strip()
        ord_info = by_ord.get(ono, {})
        sid = str(rec.get("source_id", "")).strip()
        linked_dn = ""
        m_sid = re.search(r"(17\d{6})", sid)
        if m_sid:
            linked_dn = m_sid.group(1)
        elif ord_info:
            dns = [
                re.sub(r"[^0-9A-Za-z_-]", "", x.strip())
                for x in re.split(r"[,\s]+", str(ord_info.get("dn_no", "")))
                if x.strip()
            ]
            if len(dns) == 1:
                linked_dn = dns[0]
        by_da[da_clean] = {
            "da_no": da_clean,
            "dn_no": linked_dn,
            "order_no": ono,
            "pi_no": ord_info.get("pi_no", ""),
            "customer": rec.get("customer") or ord_info.get("customer", ""),
            "project": rec.get("project") or ord_info.get("project", ""),
            "dn_date": rec.get("date") or "",
        }
        if linked_dn:
            ent = by_dn.setdefault(linked_dn, dict(ord_info))
            lst = ent.setdefault("da_list", [])
            if da_clean not in lst:
                lst.append(da_clean)
    return by_dn, by_da
def _scan_merged_signed_pdf(blob: bytes, filename: str, progress_cb=None, ocr_engine=None):
    rows = []
    by_dn, by_da = _db_dn_da_lookup_maps()
    last_dn = ""
    last_da = ""
    with pdfplumber.open(io.BytesIO(blob)) as pdf:
        total = len(pdf.pages)
        for idx, page in enumerate(pdf.pages):
            info = _extract_page_dn_info(page, ocr_engine=ocr_engine)
            detected_dn = info["dn_no"]
            detected_da = info["da_no"]
            order_no = info["order_no"]
            customer = info["customer"]
            project = info["project"]
            pi_no = info["pi_no"]
            dn_date = info["dn_date"]

            if detected_da and not detected_dn and detected_da in by_da:
                detected_dn = by_da[detected_da].get("dn_no", "")

            carried = False
            if detected_dn or detected_da:
                if detected_dn:
                    last_dn = detected_dn
                if detected_da:
                    last_da = detected_da
                elif detected_dn:
                    last_da = ""
            elif (last_dn or last_da) and info["printed_page"] and info["printed_page"] > 1:
                detected_dn = last_dn
                detected_da = last_da
                carried = True

            if detected_da and detected_da in by_da:
                da_ref = by_da[detected_da]
                order_no = order_no or da_ref.get("order_no", "")
                customer = customer or da_ref.get("customer", "")
                project = project or da_ref.get("project", "")
                pi_no = pi_no or da_ref.get("pi_no", "")
                dn_date = dn_date or da_ref.get("dn_date", "")
            if detected_dn and detected_dn in by_dn:
                dn_ref = by_dn[detected_dn]
                order_no = order_no or dn_ref.get("order_no", "")
                customer = customer or dn_ref.get("customer", "")
                project = project or dn_ref.get("project", "")
                pi_no = pi_no or dn_ref.get("pi_no", "")

            has_embedded = bool((page.extract_text() or "").strip())
            if (detected_dn or detected_da) and not carried:
                status = "Text OK" if has_embedded else "OCR OK"
            elif carried:
                status = f"Continuation ({detected_dn or detected_da})"
            elif info["has_text"]:
                status = "ID not found (enter manually)"
            else:
                status = "Image Scan (enter DN / DA #)"

            rows.append(
                {
                    "Source PDF": filename,
                    "PDF Page": idx + 1,
                    "Doc Type": info["doc_kind"],
                    "DN # (170...)": detected_dn,
                    "DA # (200...)": detected_da,
                    "Order #": order_no,
                    "Customer": customer,
                    "Project": project,
                    "Date": dn_date,
                    "PI #": pi_no,
                    "Printed Pg": str(info["printed_page"] or ""),
                    "Scan Status": status,
                }
            )
            if progress_cb and ((idx + 1) % 3 == 0 or idx + 1 == total):
                progress_cb((idx + 1) / max(total, 1), idx + 1, total)
    return rows


def _apply_dn_da_to_rows(df: pd.DataFrame, mask, dn_clean: str, da_clean: str, by_dn: dict, by_da: dict):
    out = df.copy()
    if da_clean and not dn_clean and da_clean in by_da:
        dn_clean = by_da[da_clean].get("dn_no", "")
    if dn_clean:
        out.loc[mask, "DN # (170...)"] = dn_clean
    if da_clean:
        out.loc[mask, "DA # (200...)"] = da_clean
        out.loc[mask, "Doc Type"] = "Delivery Advice (200...)"
    elif dn_clean:
        out.loc[mask, "Doc Type"] = "Delivery Note (170...)"
    out.loc[mask, "Scan Status"] = "Manual Range OK"

    ref = by_dn.get(dn_clean, {}) if dn_clean else {}
    if not ref and da_clean:
        ref = by_da.get(da_clean, {})
    if ref:
        for col, k in (
            ("Order #", "order_no"),
            ("Customer", "customer"),
            ("Project", "project"),
            ("PI #", "pi_no"),
            ("Date", "dn_date"),
        ):
            val = str(ref.get(k, "") or "").strip()
            if val:
                empty_col = mask & (out[col].astype(str).str.strip() == "")
                out.loc[empty_col, col] = val
    return out


def _apply_range_rules(df: pd.DataFrame, src_name: str, rules_text: str, by_dn: dict, by_da: dict):
    """Apply '1-3:17068876/20000644, 4:17068880, 5:20000645' rules to df."""
    out = df.copy()
    applied = 0
    for part in re.split(r"[,;\n]+", str(rules_text or "")):
        part = part.strip()
        if not part or ":" not in part:
            continue
        rng_s, ids_s = part.split(":", 1)
        tokens = [
            re.sub(r"[^A-Za-z0-9_-]", "", t.strip())
            for t in re.split(r"[/+|]+", ids_s.strip())
            if t.strip()
        ]
        if not tokens:
            continue
        dn_clean = ""
        da_clean = ""
        for tok in tokens:
            if tok.startswith("200") and not da_clean:
                da_clean = tok
            elif not dn_clean:
                dn_clean = tok
            elif not da_clean:
                da_clean = tok
        rng_s = rng_s.strip()
        m = re.match(r"^(\d+)\s*-\s*(\d+)$", rng_s)
        if m:
            p1, p2 = int(m.group(1)), int(m.group(2))
            if p1 > p2:
                p1, p2 = p2, p1
            mask = (out["Source PDF"] == src_name) & (out["PDF Page"] >= p1) & (out["PDF Page"] <= p2)
            out = _apply_dn_da_to_rows(out, mask, dn_clean, da_clean, by_dn, by_da)
            applied += int(mask.sum())
        elif rng_s.isdigit():
            p1 = int(rng_s)
            mask = (out["Source PDF"] == src_name) & (out["PDF Page"] == p1)
            out = _apply_dn_da_to_rows(out, mask, dn_clean, da_clean, by_dn, by_da)
            applied += int(mask.sum())
    return out, applied


def _format_page_ranges(pages_1based: list) -> str:
    nums = sorted(set(int(p) for p in pages_1based))
    if not nums:
        return "-"
    ranges = []
    s = e = nums[0]
    for p in nums[1:]:
        if p == e + 1:
            e = p
        else:
            ranges.append(f"{s}-{e}" if s != e else f"{s}")
            s = e = p
    ranges.append(f"{s}-{e}" if s != e else f"{s}")
    joined = ", ".join(ranges)
    return f"{joined} ({len(nums)}p)"


def _render_pdf_preview_images(pdf_bytes: bytes, max_pages: int = 10, resolution: int = 140):
    imgs = []
    total_pages = 0
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        total_pages = len(pdf.pages)
        for p in pdf.pages[:max_pages]:
            imgs.append((p.page_number, p.to_image(resolution=resolution).original))
    return imgs, total_pages


def page_signed_dns():
    st.subheader("Signed Delivery Notes & Advices")
    st.caption(
        "Upload merged customer-signed PDFs (1 to 200+ pages) containing Delivery Notes (170...) and/or Delivery Advices (200...). "
        "Search by either 170... or 200... to read on screen or download."
        if is_admin
        else "Search any Delivery Note (170...) or Delivery Advice (200...) to read on screen or download its signed PDF."
    )

    if is_admin:
        existing_cnt = len(load_signed_dns())
        ocr_engine, _ = _get_ocr_engine()
        with st.expander(
            "➕ Upload & Split Signed Delivery Note / Advice PDFs (Admin Only)",
            expanded=(existing_cnt == 0),
):
            use_ocr = st.checkbox(
                "🔍 Auto-OCR image scans (turn OFF to avoid Streamlit CPU throttling and use Quick Page-Range Assign)",
                value=False,
                key="sdn_use_ocr",
            )
            eff_ocr = ocr_engine if (ocr_engine and use_ocr) else None
            ups = st.file_uploader(
                "Upload merged signed Delivery Note / Advice PDF(s)",
                type=["pdf"],
                accept_multiple_files=True,
                key="sdn_uploader",
            )
            if ups:
                sig = tuple((u.name, len(u.getvalue()), str(eff_ocr)) for u in ups)
                if ss.get("sdn_scan_sig") != sig:
                    all_rows = []
                    blobs = {}
                    bar = st.progress(0.0, text="Scanning uploaded PDFs...")
                    for u_idx, u in enumerate(ups):
                        blob = u.getvalue()
                        blobs[u.name] = blob

                        def _cb(frac, cur_p, tot_p, fname=u.name, uidx=u_idx, tot_u=len(ups)):
                            overall = (uidx + frac) / max(tot_u, 1)
                            bar.progress(
                                min(overall, 1.0),
                                text=f"Scanning {fname}: page {cur_p}/{tot_p}...",
                            )

                        all_rows.extend(
                            _scan_merged_signed_pdf(blob, u.name, progress_cb=_cb, ocr_engine=eff_ocr)
                        )
                    bar.empty()
                    ss.sdn_scan_sig = sig
                    ss.sdn_scan_blobs = blobs
                    ss.sdn_scan_df = pd.DataFrame(all_rows)
                    ss.pop("sdn_scan_editor", None)

                scan_df = ss.get("sdn_scan_df")
                blobs = ss.get("sdn_scan_blobs", {})
                if scan_df is not None and not scan_df.empty:
                    dn_col = scan_df["DN # (170...)"].astype(str).str.strip()
                    da_col = scan_df["DA # (200...)"].astype(str).str.strip()
                    unassigned = int(((dn_col == "") & (da_col == "")).sum())
                    uniq_dns = sorted(set(d for d in dn_col if d))
                    uniq_das = sorted(set(d for d in da_col if d))
                    m1, m2, m3, m4 = st.columns(4)
                    m1.metric("Uploaded PDFs", len(blobs))
                    m2.metric("Total Pages", len(scan_df))
                    m3.metric("Detected DNs (170...)", len(uniq_dns))
                    m4.metric("Detected DAs (200...)", len(uniq_das))

                    if unassigned and not ocr_engine:
                        st.warning(
                            "Your scanner saved this PDF as images without embedded text, and automatic OCR is not installed on the server yet. "
                            "To enable auto-reading on scanned PDFs: add `tesseract-ocr` to `packages.txt` and `pytesseract` to `requirements.txt` in GitHub "
                            "(or enable **Searchable PDF** on your Konica Minolta scanner). "
                            "You can also assign pages fast using **Quick Page-Range Assign** below."
                        )
                    elif unassigned:
                        st.warning(
                            f"{unassigned} page(s) did not have a detected DN # or DA #. "
                            "Use **Quick Page-Range Assign** or type directly in the **DN # (170...)** / **DA # (200...)** columns."
                        )

                    edited_df = st.data_editor(
                        scan_df,
                        use_container_width=True,
                        hide_index=True,
                        key="sdn_scan_editor",
                        column_config={
                            "Source PDF": st.column_config.TextColumn(disabled=True),
                            "PDF Page": st.column_config.NumberColumn(disabled=True, width="small"),
                            "Doc Type": st.column_config.TextColumn(disabled=True),
                            "DN # (170...)": st.column_config.TextColumn(
                                help="Delivery Note number (170...). Pages sharing the same DN # merge together.",
                            ),
                            "DA # (200...)": st.column_config.TextColumn(
                                help="Delivery Advice number (200...). Can be paired with a DN # (170...) or saved alone.",
                            ),
                            "Printed Pg": st.column_config.TextColumn(disabled=True, width="small"),
                            "Scan Status": st.column_config.TextColumn(disabled=True),
                        },
                    )

                    with st.expander("⚡ Quick Page-Range Assign (for image scans: 170... & 200...)", expanded=bool(unassigned)):
                        src_names = list(blobs.keys())
                        qc1, qc2, qc3, qc4, qc5, qc6 = st.columns([1.8, 0.9, 0.9, 1.3, 1.3, 1.1])
                        q_src = qc1.selectbox("PDF file", src_names, key="sdn_rng_src")
                        max_q_pg = max(len(edited_df[edited_df["Source PDF"] == q_src]), 1)
                        q_from = int(qc2.number_input("From Pg", min_value=1, max_value=max_q_pg, value=1, step=1, key="sdn_rng_from"))
                        q_to = int(qc3.number_input("To Pg", min_value=1, max_value=max_q_pg, value=min(1, max_q_pg), step=1, key="sdn_rng_to"))
                        q_dn = qc4.text_input("DN # (170...)", placeholder="17068876", key="sdn_rng_dn")
                        q_da = qc5.text_input("DA # (200...)", placeholder="20000644", key="sdn_rng_da")
                        qc6.write("")
                        if qc6.button("Apply", key="sdn_rng_apply"):
                            dn_clean = re.sub(r"[^A-Za-z0-9_-]", "", q_dn.strip())
                            da_clean = re.sub(r"[^A-Za-z0-9_-]", "", q_da.strip())
                            if not dn_clean and not da_clean:
                                st.error("Enter a DN # (170...) or DA # (200...) first.")
                            else:
                                by_dn, by_da = _db_dn_da_lookup_maps()
                                p1, p2 = min(q_from, q_to), max(q_from, q_to)
                                mask = (
                                    (edited_df["Source PDF"] == q_src)
                                    & (edited_df["PDF Page"] >= p1)
                                    & (edited_df["PDF Page"] <= p2)
                                )
                                ss.sdn_scan_df = _apply_dn_da_to_rows(
                                    edited_df, mask, dn_clean, da_clean, by_dn, by_da
                                )
                                ss.pop("sdn_scan_editor", None)
                                st.rerun()

                        bulk_txt = st.text_input(
                            "Or paste multiple ranges (use `/` to pair DN + DA, e.g. `1-3:17068876/20000644, 4-5:17068880, 6:20000645`)",
                            key="sdn_bulk_rng",
                        )
                        if st.button("Apply Bulk Ranges", key="sdn_bulk_btn"):
                            by_dn, by_da = _db_dn_da_lookup_maps()
                            updated, cnt = _apply_range_rules(edited_df, q_src, bulk_txt, by_dn, by_da)
                            if cnt == 0:
                                st.error("No valid ranges found. Format: 1-3:17068876/20000644, 4:17068880")
                            else:
                                ss.sdn_scan_df = updated
                                ss.pop("sdn_scan_editor", None)
                                st.rerun()

                    with st.expander(
                        "👁 Preview a page from the uploaded PDF (helpful for image scans)",
                        expanded=bool(unassigned and not ocr_engine),
                    ):
                        pc1, pc2 = st.columns([2, 1])
                        src_pick = pc1.selectbox("PDF file", list(blobs.keys()), key="sdn_prev_src")
                        max_p = len(edited_df[edited_df["Source PDF"] == src_pick])
                        pg_pick = int(
                            pc2.number_input(
                                "Page #",
                                min_value=1,
                                max_value=max(max_p, 1),
                                value=1,
                                step=1,
                                key="sdn_prev_pg",
                            )
                        )
                        try:
                            with pdfplumber.open(io.BytesIO(blobs[src_pick])) as pdf_p:
                                im = pdf_p.pages[pg_pick - 1].to_image(resolution=140).original
                                st.image(im, caption=f"{src_pick} — Page {pg_pick}", use_container_width=True)
                        except Exception as ex:
                            st.error(f"Could not render preview: {ex}")

                    mc1, mc2 = st.columns(2)
                    pair_mode = mc1.radio(
                        "Delivery Note (170...) & Delivery Advice (200...) grouping:",
                        [
                            "Merge DN (170...) + its DA (200...) into ONE PDF",
                            "Save DN (170...) and DA (200...) as separate PDFs",
                        ],
                        key="sdn_pair_mode",
                    )
                    overwrite_mode = mc2.radio(
                        "If a DN / DA already exists on the server:",
                        ["Replace existing PDF", "Skip already saved"],
                        key="sdn_dup_mode",
                    )
                    if st.button("✂️ Split & Save Signed PDFs", type="primary"):
                        by_dn, by_da = _db_dn_da_lookup_maps()
                        merge_pair = pair_mode.startswith("Merge")
                        grouped = {}
                        for _, row in edited_df.iterrows():
                            r_dict = row.to_dict()
                            dn_clean = re.sub(r"[^A-Za-z0-9_-]", "", str(r_dict.get("DN # (170...)", "")).strip())
                            da_clean = re.sub(r"[^A-Za-z0-9_-]", "", str(r_dict.get("DA # (200...)", "")).strip())
                            if not dn_clean and not da_clean:
                                continue
                            if not dn_clean and da_clean and da_clean in by_da:
                                dn_clean = by_da[da_clean].get("dn_no", "")
                            r_dict["_dn"] = dn_clean
                            r_dict["_da"] = da_clean

                            if merge_pair:
                                g_key = dn_clean if dn_clean else f"DA_{da_clean}"
                            else:
                                is_da_row = bool(da_clean) and (
                                    str(r_dict.get("Doc Type", "")).startswith("Delivery Advice") or not dn_clean
                                )
                                g_key = f"DA_{da_clean}" if is_da_row else dn_clean
                            grouped.setdefault(g_key, []).append(r_dict)

                        if not grouped:
                            st.error("No DN # (170...) or DA # (200...) entered or detected above.")
                        else:
                            saved_cnt = 0
                            skipped_cnt = 0
                            save_bar = st.progress(0.0, text="Splitting PDFs...")
                            g_keys = list(grouped.keys())
                            for i, g_key in enumerate(g_keys):
                                out_pdf_p = _sdn_pdf_path(g_key)
                                out_meta_p = _sdn_meta_path(g_key)
                                if overwrite_mode.startswith("Skip") and os.path.exists(out_pdf_p):
                                    skipped_cnt += 1
                                    continue

                                rows_grp = grouped[g_key]
                                by_src = {}
                                for r in rows_grp:
                                    by_src.setdefault(r["Source PDF"], []).append(int(r["PDF Page"]) - 1)

                                part_pdfs = []
                                for s_name, p_idxs in by_src.items():
                                    s_blob = blobs.get(s_name)
                                    if s_blob:
                                        part_pdfs.append((s_name, p_idxs, _split_pdf_pages(s_blob, p_idxs)))

                                if len(part_pdfs) == 1:
                                    final_pdf = part_pdfs[0][2]
                                else:
                                    final_pdf = b""
                                    try:
                                        from pypdf import PdfReader, PdfWriter

                                        w = PdfWriter()
                                        for _, _, pbytes in part_pdfs:
                                            rd = PdfReader(io.BytesIO(pbytes))
                                            for pg in rd.pages:
                                                w.add_page(pg)
                                        buf_m = io.BytesIO()
                                        w.write(buf_m)
                                        final_pdf = buf_m.getvalue()
                                    except Exception:
                                        try:
                                            import pypdfium2 as pdfium

                                            dst = pdfium.PdfDocument.new()
                                            for _, _, pbytes in part_pdfs:
                                                sd = pdfium.PdfDocument(pbytes)
                                                dst.import_pages(sd)
                                                sd.close()
                                            buf_m = io.BytesIO()
                                            dst.save(buf_m)
                                            dst.close()
                                            final_pdf = buf_m.getvalue()
                                        except Exception:
                                            final_pdf = part_pdfs[0][2]

                                if not final_pdf:
                                    continue

                                dns_in_grp = sorted(set(r["_dn"] for r in rows_grp if r["_dn"]))
                                das_in_grp = sorted(set(r["_da"] for r in rows_grp if r["_da"]))
                                main_dn = dns_in_grp[0] if dns_in_grp else ""
                                da_str = ", ".join(das_in_grp)
                                ref_hit = by_dn.get(main_dn, {}) if main_dn else {}
                                if not ref_hit and das_in_grp:
                                    ref_hit = by_da.get(das_in_grp[0], {})

                                customer = next((str(r.get("Customer", "")).strip() for r in rows_grp if str(r.get("Customer", "")).strip()), "") or ref_hit.get("customer", "")
                                project = next((str(r.get("Project", "")).strip() for r in rows_grp if str(r.get("Project", "")).strip()), "") or ref_hit.get("project", "")
                                pi_no = next((str(r.get("PI #", "")).strip() for r in rows_grp if str(r.get("PI #", "")).strip()), "") or ref_hit.get("pi_no", "")
                                dn_date = next((str(r.get("Date", "")).strip() for r in rows_grp if str(r.get("Date", "")).strip()), "") or ref_hit.get("dn_date", "")
                                order_no = next((str(r.get("Order #", "")).strip() for r in rows_grp if str(r.get("Order #", "")).strip()), "") or ref_hit.get("order_no", "")

                                src_desc = ", ".join(
                                    f"{sn} [{_format_page_ranges([idx + 1 for idx in idxs])}]"
                                    for sn, idxs, _ in part_pdfs
                                )
                                meta = {
                                    "doc_key": g_key,
                                    "dn_no": ", ".join(dns_in_grp) if len(dns_in_grp) > 1 else main_dn,
                                    "da_no": da_str,
                                    "da_nos": das_in_grp,
                                    "order_no": order_no,
                                    "pi_no": pi_no,
                                    "dn_date": dn_date,
                                    "customer": customer,
                                    "project": project,
                                    "page_count": sum(len(idxs) for _, idxs, _ in part_pdfs),
                                    "source_file": src_desc,
                                    "uploaded_at": datetime.now().isoformat(timespec="seconds"),
                                    "uploaded_by": ss.get("auth_user", {}).get("name", ""),
                                }
                                with open(out_pdf_p, "wb") as fh:
                                    fh.write(final_pdf)
                                with open(out_meta_p, "w", encoding="utf-8") as fh:
                                    json.dump(meta, fh, ensure_ascii=False, indent=1)
                                saved_cnt += 1
                                save_bar.progress((i + 1) / len(g_keys), text=f"Saved {g_key} ({i + 1}/{len(g_keys)})...")
                            save_bar.empty()
                            for k in ("sdn_scan_sig", "sdn_scan_blobs", "sdn_scan_df", "sdn_scan_editor"):
                                ss.pop(k, None)
                            msg = f"Saved {saved_cnt} Signed PDF(s) to the server."
                            if skipped_cnt:
                                msg += f" ({skipped_cnt} existing item(s) skipped.)"
                            ss.flash = msg
                            st.rerun()

    items = load_signed_dns()
    if not items:
        st.info(
            "No signed delivery notes saved yet. Upload a merged PDF above."
            if is_admin
            else "No signed delivery notes are available yet."
        )
        return

    tot_pages = sum(int(r.get("page_count") or 0) for r in items)
    uniq_custs = len(set(r.get("customer", "").strip() for r in items if r.get("customer", "").strip()))
    latest_dt = max((r.get("uploaded_at", "")[:10] for r in items), default="-")
    k1, k2, k3, k4 = st.columns(4)
    k1.metric("Signed Documents", f"{len(items):,}")
    k2.metric("Total Signed Pages", f"{tot_pages:,}")
    k3.metric("Customers", f"{uniq_custs:,}")
    k4.metric("Last Updated", latest_dt or "-")

    q = st.text_input(
        "🔍 Search DN # (170...) or Delivery Advice # (200...)",
        placeholder="e.g. 17068876, 20000644, Order #, PI #, Customer, Project, Date...",
        key="sdn_search_q",
    ).strip()

    def _item_id_tokens(r):
        toks = set()
        for fld in (r.get("doc_key", ""), r.get("dn_no", ""), r.get("da_no", "")):
            for p in re.split(r"[,;\s]+", str(fld).lower()):
                if p:
                    toks.add(p)
        for d in (r.get("da_nos") or []):
            if str(d).strip():
                toks.add(str(d).strip().lower())
        return toks

    q_low = q.lower()
    if not q_low:
        filtered = items
    else:
        tokens = [t for t in re.split(r"[,;\s]+", q_low) if t]
        q_set = set(tokens)
        exact_multi = [r for r in items if _item_id_tokens(r) & q_set]
        if len(tokens) > 1 and exact_multi:
            filtered = exact_multi
        else:
            filtered = [
                r
                for r in items
                if all(
                    t
                    in " ".join(
                        [
                            str(r.get("doc_key", "")),
                            str(r.get("dn_no", "")),
                            str(r.get("da_no", "")),
                            str(r.get("order_no", "")),
                            str(r.get("pi_no", "")),
                            str(r.get("dn_date", "")),
                            str(r.get("customer", "")),
                            str(r.get("project", "")),
                            str(r.get("source_file", "")),
                        ]
                    ).lower()
                    for t in tokens
                )
            ]

    if not filtered:
        st.warning(f"No signed Delivery Note or Delivery Advice matched '{q}'.")
        return

    exact_hit = next((r for r in filtered if q_low and q_low in _item_id_tokens(r)), None)
    pick_item = exact_hit or (filtered[0] if len(filtered) == 1 else None)

    def _display_label(r):
        dn_p = str(r.get("dn_no") or "").strip()
        da_p = str(r.get("da_no") or "").strip()
        if dn_p and da_p:
            return f"DN {dn_p} + DA {da_p}"
        if da_p:
            return f"DA {da_p}"
        return f"DN {dn_p or r.get('doc_key', '')}"

    if len(filtered) > 1 and exact_hit is None:
        labels = {
            r["doc_key"]: f"{_display_label(r)} | {r.get('dn_date') or '-'} | {r.get('customer') or '-'} ({r.get('page_count', 1)}p)"
            for r in filtered
        }
        chosen_key = st.selectbox(
            "Select a Delivery Note / Delivery Advice to read or download its PDF",
            list(labels.keys()),
            format_func=lambda k: labels[k],
            key="sdn_pick_dn",
        )
        pick_item = next((r for r in filtered if r["doc_key"] == chosen_key), filtered[0])

    if pick_item:
        dkey = pick_item["doc_key"]
        lbl = _display_label(pick_item)
        dl_name = f"Signed_{dkey}.pdf"
        if pick_item.get("dn_no") and pick_item.get("da_no"):
            dl_name = f"Signed_DN_{pick_item['dn_no']}_DA_{pick_item['da_no'].replace(', ', '_')}.pdf"
        with open(pick_item["pdf_path"], "rb") as fh:
            pdf_bytes = fh.read()
        st.success(
            f"**{lbl}** — {pick_item.get('customer') or '-'} | "
            f"Project: {pick_item.get('project') or '-'} | "
            f"Order: {pick_item.get('order_no') or '-'} | "
            f"PI: {pick_item.get('pi_no') or '-'} | "
            f"Date: {pick_item.get('dn_date') or '-'} | "
            f"{pick_item.get('page_count', 1)} page(s)"
        )
        dc1, dc2 = st.columns([2, 2])
        dc1.download_button(
            f"📥 Download {lbl}.pdf",
            pdf_bytes,
            file_name=dl_name,
            mime="application/pdf",
            type="primary",
            use_container_width=True,
            key=f"sdn_dl_{dkey}",
        )
        if len(filtered) > 1:
            zip_buf = io.BytesIO()
            with zipfile.ZipFile(zip_buf, "w", zipfile.ZIP_DEFLATED) as zf:
                for r in filtered:
                    if os.path.exists(r["pdf_path"]):
                        zf.write(r["pdf_path"], f"Signed_{r['doc_key']}.pdf")
            dc2.download_button(
                f"📦 Download All {len(filtered)} Listed PDFs (.zip)",
                zip_buf.getvalue(),
                file_name=f"signed_dns_{date.today():%Y%m%d}.zip",
                mime="application/zip",
                use_container_width=True,
                key="sdn_dl_zip",
            )

        with st.expander(f"👁 Read / Preview {lbl} ({pick_item.get('page_count', 1)} page(s))", expanded=bool(q)):
            try:
                imgs, tot_p = _render_pdf_preview_images(pdf_bytes, max_pages=15, resolution=140)
                for pnum, im in imgs:
                    st.image(im, caption=f"{lbl} — Page {pnum} of {tot_p}", use_container_width=True)
                if tot_p > len(imgs):
                    st.info(f"Showing first {len(imgs)} of {tot_p} pages. Download the PDF above to view all pages.")
            except Exception as ex:
                st.warning(f"Preview unavailable ({ex}). Please use the Download button above.")

        if is_admin:
            with st.expander(f"🗑 Delete {lbl} (Admin Only)"):
                st.caption("Moves this signed PDF to 7. Recently Deleted.")
                if st.checkbox(f"Yes, delete {lbl}", key=f"sdn_del_chk_{dkey}") and st.button(
                    "Delete",
                    key=f"sdn_del_btn_{dkey}",
                ):
                    delete_signed_dn(dkey, lbl)
                    ss.flash = f"{lbl} moved to Recently Deleted."
                    st.rerun()

    st.divider()
    st.markdown("**📋 Signed Delivery Notes & Advices Overview**")
    ov_df = pd.DataFrame(
        [
            {
                "DN # (170...)": r.get("dn_no", "") or "-",
                "DA # (200...)": r.get("da_no", "") or "-",
                "DN Date": r.get("dn_date", "") or "-",
                "Order #": r.get("order_no", "") or "-",
                "PI #": r.get("pi_no", "") or "-",
                "Customer": r.get("customer", "") or "-",
                "Project": r.get("project", "") or "-",
                "Pages": int(r.get("page_count") or 1),
                "Source Scan": r.get("source_file", "") or "-",
                "Uploaded By": r.get("uploaded_by", "") or "-",
                "Uploaded At": (r.get("uploaded_at", "") or "")[:16].replace("T", " "),
            }
            for r in filtered
        ]
    )
    st.dataframe(ov_df, use_container_width=True, hide_index=True)
# =====================================================================
#  ROUTER (server-enforced role guard)
# =====================================================================
if page == "1. Make Delivery Advice (from database)":
    page_make(True)
elif page == "2. Quick Delivery Advice (upload PDF)":
    page_make(False)
elif page == "3. Orders Database":
    page_database()
elif page == "4. Saved Delivery Advices":
    page_advices()
elif page == "5. Backup" and is_admin:
    page_backup()
elif page == "6. Users & Passwords" and is_admin:
    page_users()
elif page == "7. Recently Deleted" and is_admin:
    page_trash()
elif page == "8. Signed Delivery Notes":
    page_signed_dns()
else:
    st.error("Admin access required.")
