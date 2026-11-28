"""Streamlit UI for the Flipkart review scraper.

    python -m streamlit run app_flipkart.py --server.port 8502

Start Chrome with start_chrome.bat first. No Flipkart login is needed.
"""
from __future__ import annotations

import dataclasses
from pathlib import Path

import pandas as pd
import streamlit as st

from flipkart_reviews.core import SORTS, parse_input
from flipkart_reviews.exporter import export_excel
from flipkart_reviews.job import FlipkartJob
from flipkart_reviews.scraper import Settings

BASE = Path(__file__).resolve().parent
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

st.set_page_config(page_title="Flipkart Review Scraper", page_icon="🛍️", layout="wide")


def show_table(df, container=st):
    try:
        container.dataframe(df, hide_index=True, width="stretch")
    except Exception:
        container.text(df.to_string(index=False))


class Holder:
    job = None


@st.cache_resource
def holder():
    return Holder()


def clear_all():
    h = holder()
    if h.job is not None and h.job.is_active():
        return
    h.job = None
    st.session_state["fk_links"] = ""
    st.session_state.pop("fk_full_export", None)


H = holder()
job = H.job
active = bool(job and job.is_active())

# ---------------------------------------------------------------- sidebar
d = Settings(db_path=str(BASE / "output_flipkart" / "flipkart_reviews.db"),
             output_dir=str(BASE / "output_flipkart"), debug_dir=str(BASE / "debug_flipkart"))
sb = st.sidebar
sb.header("Settings")
sorts = sb.multiselect("Sort orders to scrape", list(SORTS), default=list(SORTS),
                       format_func=lambda c: SORTS[c],
                       help="Each sort shows a different slice of reviews. Duplicates across sorts are "
                            "merged into one row, and 'Found in sorts' lists every sort that showed it.")
months = sb.number_input("Keep reviews from the last N months (0 = all)", 0, 120, 12,
                         help="Uses Flipkart's relative dates ('2 months ago'), so it is approximate.")
max_pages = sb.number_input("Max pages per sort", 1, 300, d.max_pages_per_sort,
                            help="About 10 reviews per page. Your tests found reviews up to roughly page 16-30.")
dry = sb.number_input("Stop a sort after N pages with nothing new", 1, 20, d.stop_after_dry_pages)
sb.subheader("Pacing")
delay = sb.slider("Seconds between pages", 1.0, 60.0, (float(d.page_delay_min), float(d.page_delay_max)))
hourly = sb.number_input("Max pages per hour", 0, 2000, d.max_pages_per_hour, step=10)
signed_in = sb.checkbox("Use my signed-in Flipkart session", value=False,
                        help="Off = fresh browser context with no login. Your tests showed the same reviews either way.")
n_sorts = max(1, len(sorts))
sb.caption("Worst case per product: " + str(n_sorts * int(max_pages)) + " pages, about "
           + str(round(n_sorts * int(max_pages) * (sum(delay) / 2 + 5) / 60)) + " min.")

cfg = dataclasses.replace(d, sorts=[c for c in SORTS if c in sorts], months=int(months),
                          max_pages_per_sort=int(max_pages), stop_after_dry_pages=int(dry),
                          page_delay_min=delay[0], page_delay_max=delay[1],
                          max_pages_per_hour=int(hourly), signed_in=signed_in)

# ---------------------------------------------------------------- main
st.title("🛍️ Flipkart Review Scraper")
st.caption("Uses your Chrome (start_chrome.bat). Scrapes every selected sort order, keeps each review once, "
           "and records which sorts showed it.")

if job is not None:
    c1, c2 = st.columns([1, 4])
    c1.button("🧹 Clear / start new", on_click=clear_all, disabled=active)
    c2.caption("Clears the last run from the page. Stored reviews and Excel files are kept.")

st.subheader("Product links")
links = st.text_area("Flipkart product or reviews links (one per line)", height=150, key="fk_links",
                     placeholder="https://www.flipkart.com/.../p/itm...?pid=...")
raw = []
for ln in (links or "").splitlines():
    if ln.strip() and ln.strip() not in raw:
        raw.append(ln.strip())
refs = [parse_input(r) for r in raw]
valid = [r for r in refs if r.ok]
if refs:
    st.write("**" + str(len(valid)) + "** usable of **" + str(len(refs)) + "** links")
    show_table(pd.DataFrame([{"Input": r.raw[:90], "PID": r.pid, "Status": "OK" if r.ok else r.error} for r in refs]))

start_disabled = active or not valid or not sorts
if st.button("▶ Start scraping", type="primary", disabled=start_disabled):
    H.job = FlipkartJob(cfg, raw).start()
    st.rerun()
if not sorts:
    st.warning("Pick at least one sort order in the sidebar.")


@st.fragment(run_every=2 if active else None)
def status_panel():
    j = H.job
    if j is None:
        return
    st.subheader("Status")
    if j.status == "running":
        st.write("Product **" + (j.current_pid or "…") + "** (" + str(j.product_index) + " of "
                 + str(j.product_total) + ") · " + (j.current_sort or "…") + " · page " + str(j.page))
    m = st.columns(4)
    m[0].metric("Pages fetched", j.pages_fetched)
    m[1].metric("Reviews seen (incl. duplicates)", j.sightings)
    m[2].metric("New unique reviews", j.new_reviews)
    m[3].metric("Unique for this product", j.unique_total)
    if j.is_active() and st.button("⏹ Stop (saved reviews are kept)"):
        j.stop()
    if j.status == "error":
        st.error(j.error)
    if j.log:
        st.code("\n".join(list(j.log)[-25:]), language=None)
    if active and not j.is_active():
        st.rerun()


status_panel()

if job and not active and job.status in ("finished", "error"):
    st.subheader("Results")
    s = job.summary
    if s:
        r = st.columns(4)
        r[0].metric("Products done", s.products_ok)
        r[1].metric("Failed", s.products_failed)
        r[2].metric("New unique reviews", s.new_reviews)
        r[3].metric("Pages", s.pages)
        if s.stopped_early:
            st.warning(s.stopped_early)
        for line in s.details:
            st.write("•", line)
    if job.excel_path and Path(job.excel_path).exists():
        st.download_button("⬇ Download Excel for this run", Path(job.excel_path).read_bytes(),
                           file_name=Path(job.excel_path).name, mime=XLSX, type="primary")
        try:
            sheets = pd.read_excel(job.excel_path, sheet_name=None)
            t1, t2, t3 = st.tabs(["Products", "Reviews (first 200)", "Run log"])
            show_table(sheets["Products"], t1)
            show_table(sheets["Reviews"].head(200), t2)
            show_table(sheets["Run log"].head(100), t3)
        except Exception as e:
            st.caption("Preview not available: " + str(e))

with st.expander("Export everything stored so far"):
    if Path(cfg.db_path).exists():
        if st.button("Prepare Excel of all stored Flipkart reviews", disabled=active):
            p = export_excel(cfg.db_path, cfg.output_dir, None, cfg.months)
            st.session_state["fk_full_export"] = (p.name, p.read_bytes())
        if "fk_full_export" in st.session_state:
            name, data = st.session_state["fk_full_export"]
            st.download_button("⬇ Download " + name, data, file_name=name, mime=XLSX)
    else:
        st.caption("Nothing stored yet.")
