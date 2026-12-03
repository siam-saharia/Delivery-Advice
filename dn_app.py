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
