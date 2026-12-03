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
