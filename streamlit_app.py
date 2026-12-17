"""NBER Working Papers metadata, PDF download and page-count tool.

Run: streamlit run streamlit_app.py
Dependencies: streamlit, requests, pandas, beautifulsoup4, PyPDF2, openpyxl
"""
import re
import time
from io import BytesIO
from pathlib import PurePath
from urllib.parse import urljoin, urlparse
from zipfile import ZipFile

import pandas as pd
import requests
import streamlit as st
from bs4 import BeautifulSoup
from PyPDF2 import PdfReader

st.set_page_config(page_title="NBER Working Papers Tool", page_icon="📄", layout="wide")

BASE_URL = "https://www.nber.org"
HEADERS = {"User-Agent": "NBER-Working-Papers-Research-Tool/2.0"}
ALLOWED_HOSTS = {"www.nber.org", "nber.org"}
MAX_PAPERS = 100
MAX_PDF_BYTES = 25 * 1024 * 1024
MAX_BATCH_BYTES = 100 * 1024 * 1024
TIMEOUT = (10, 60)
DELAY_SECONDS = 1.0


def clean_text(value):
    if value is None:
        return ""
    return " ".join(value.get_text(" ", strip=True).split())


def get_authors(soup):
    selectors = [
        ".page-header__authors a[href*='/people/']",
        ".field--name-field-authors a[href*='/people/']",
        ".field--name-field-author a[href*='/people/']",
        "[class*='author'] a[href*='/people/']",
    ]
    links = []
    for selector in selectors:
        links = soup.select(selector)
        if links:
            break
    if not links:
        title = soup.select_one("h1")
        header = title.find_parent("header") if title else None
        if header:
            links = header.select("a[href*='/people/']")
    if links:
        return ", ".join(dict.fromkeys(clean_text(a) for a in links if clean_text(a)))
    authors = soup.select("meta[name='citation_author']")
    return ", ".join(dict.fromkeys(a.get("content", "").strip() for a in authors if a.get("content")))


def safe_nber_url(url):
    value = urlparse(url)
    return value.scheme == "https" and value.hostname in ALLOWED_HOSTS


def find_pdf_url(soup, page_url):
    """Extract a PDF link actually published on the paper landing page."""
    selectors = [
        ".gate-band__links a[href]",
        ".authorize-banner a[href]",
        "a[aria-label*='Download the PDF'][href]",
        "a[href*='/system/files/working_papers/'][href]",
    ]
    for selector in selectors:
        for anchor in soup.select(selector):
            url = urljoin(page_url, anchor.get("href", ""))
            path = urlparse(url).path.lower()
            code = urlparse(page_url).path.rstrip("/").split("/")[-1].lower()
            if safe_nber_url(url) and path.endswith("/" + code + ".pdf"):
                return url
    return ""


def dataframe_to_excel(df, sheet_name):
    buffer = BytesIO()
    with pd.ExcelWriter(buffer, engine="openpyxl") as writer:
        df.to_excel(writer, index=False, sheet_name=sheet_name)
        # Make stable access links clickable in Excel.
        ws = writer.sheets[sheet_name]
        for row in ws.iter_rows(min_row=2):
            for cell in row:
                if isinstance(cell.value, str) and (
                    cell.value.startswith("https://www.nber.org/papers/")
                    or cell.value.startswith("https://doi.org/")
                ):
                    cell.hyperlink = cell.value
                    cell.style = "Hyperlink"
    return buffer.getvalue()


def new_session():
    session = requests.Session()
    session.headers.update(HEADERS)
    return session


def metadata_record(paper_number):
    code = f"w{paper_number}"
    return {
        "Title": "",
        "WorkingPaper": code,
        "Author": "",
        "Date": "",
        "Abstract": "",
        "PaperURL": f"{BASE_URL}/papers/{code}",
        "DOI": "",
        "PDFURL": "",
        "Publisher": "NBER",
        "Place": "Cambridge",
        "Status": "",
    }


def scrape_single_nber_paper(paper_number, session=None):
    record = metadata_record(paper_number)
    owns_session = session is None
    if owns_session:
        session = new_session()
    try:
        with session.get(record["PaperURL"], timeout=TIMEOUT) as response:
            if response.status_code != 200:
                record["Status"] = f"Failed - HTTP {response.status_code}"
                return record
            if not safe_nber_url(response.url):
                raise ValueError("Unexpected landing page host")
            soup = BeautifulSoup(response.text, "html.parser")
            title = soup.select_one("h1")
            title_text = clean_text(title)
            if not title_text or "page not found" in title_text.lower():
                record["Status"] = "Paper not found"
                return record

            record["Title"] = title_text
            record["Author"] = get_authors(soup)
            for selector in (
                ".page-header__intro-inner", ".field--name-field-abstract",
                ".abstract", "section#abstract",
            ):
                abstract = clean_text(soup.select_one(selector))
                if abstract:
                    record["Abstract"] = abstract
                    break
            if not record["Abstract"]:
                meta = soup.select_one("meta[name='citation_abstract']")
                if meta:
                    record["Abstract"] = meta.get("content", "").strip()

            page_text = soup.get_text(" ", strip=True)
            for pattern in (
                r"Issue Date\s+([A-Za-z]+\s+\d{4})",
                r"Date\s+([A-Za-z]+\s+\d{4})",
                r"Published\s+([A-Za-z]+\s+\d{1,2},\s+\d{4})",
            ):
                match = re.search(pattern, page_text, flags=re.I)
                if match:
                    record["Date"] = match.group(1)
                    break
            doi = soup.select_one("meta[name='citation_doi']")
            actual_doi = doi.get("content", "").strip() if doi else ""
            if not actual_doi:
                match = re.search(r"10\.3386/w\d+", page_text, re.I)
                actual_doi = match.group(0) if match else ""
            if actual_doi.startswith("10."):
                record["DOI"] = f"https://doi.org/{actual_doi}"
            record["PDFURL"] = find_pdf_url(soup, response.url)
            record["Status"] = "Scraped"
    except (requests.RequestException, ValueError) as exc:
        record["Status"] = f"Failed - {exc}"
    finally:
        if owns_session:
            session.close()
    return record


def scrape_nber_range(start, end):
    rows = []
    progress = st.progress(0)
    status = st.empty()
    total = end - start + 1
    stopped = False
    with new_session() as session:
        for i, number in enumerate(range(start, end + 1), 1):
            if stopped:
                record = metadata_record(number)
                record["Status"] = "Skipped - previous request denied or rate-limited"
            else:
                status.write(f"Retrieving w{number}...")
                record = scrape_single_nber_paper(number, session)
                if record["Status"] in ("Failed - HTTP 403", "Failed - HTTP 429"):
                    stopped = True
                elif i < total:
                    time.sleep(DELAY_SECONDS)
            rows.append(record)
            progress.progress(i / total)
    status.write("Metadata retrieval finished.")
    return pd.DataFrame(rows)


def pdf_record(paper_number):
    code = f"w{paper_number}"
    return {
        "Working Paper": code,
        "File Name": "",
        "Paper URL": f"{BASE_URL}/papers/{code}",
        "PDF URL": "",
        "Number of Pages": None,
        "Status": "",
    }


def read_limited_pdf(response, limit):
    if not safe_nber_url(response.url):
        raise ValueError("Unexpected PDF destination")
    mime = response.headers.get("Content-Type", "").split(";")[0].strip().lower()
    if mime not in ("application/pdf", "application/octet-stream"):
        raise ValueError(f"Expected PDF, received {mime or 'unknown content type'}")
    size = response.headers.get("Content-Length", "")
    if size.isdigit() and int(size) > limit:
        raise ValueError("PDF exceeds configured file/batch size limit")
    data = bytearray()
    for chunk in response.iter_content(chunk_size=65536):
        if chunk:
            data.extend(chunk)
            if len(data) > limit:
                raise ValueError("PDF exceeds configured file/batch size limit")
    if not data.startswith(b"%PDF-"):
        raise ValueError("Response is not a valid PDF file")
    return bytes(data)


def download_pdfs_and_generate_report(start, end):
    """Follow published PDF links within a session; do not retry denied access."""
    rows = []
    zip_buffer = BytesIO()
    progress = st.progress(0)
    status = st.empty()
    total = end - start + 1
    batch_bytes = 0
    stopped_reason = ""

    with new_session() as session, ZipFile(zip_buffer, "w") as archive:
        for i, number in enumerate(range(start, end + 1), 1):
            record = pdf_record(number)
            if stopped_reason:
                record["Status"] = f"Skipped - {stopped_reason}"
            else:
                status.write(f"Processing w{number}...")
                try:
                    with session.get(record["Paper URL"], timeout=TIMEOUT) as page:
                        if page.status_code in (401, 403, 429):
                            stopped_reason = f"landing page returned HTTP {page.status_code}"
                            record["Status"] = f"Access stopped - HTTP {page.status_code}"
                        elif page.status_code != 200:
                            record["Status"] = f"Failed - landing page HTTP {page.status_code}"
                        elif not safe_nber_url(page.url):
                            record["Status"] = "Failed - unexpected landing page host"
                        else:
                            soup = BeautifulSoup(page.text, "html.parser")
                            st.write("HTTP Status:", page.status_code)
                            st.write("Final URL:", page.url)
                            st.write("Page Title:", clean_text(soup.title))
                            
                            pdf_candidates = [
                                a.get("href")
                                for a in soup.find_all("a", href=True)
                                if ".pdf" in a.get("href", "").lower()
                            ]
                            
                            st.write("PDF Links Found:", pdf_candidates)
                            
                            st.write(
                                "Download button present:",
                                "Download a PDF" in soup.get_text()
                            )
                            record["PDF URL"] = find_pdf_url(soup, page.url)
                            if not record["PDF URL"]:
                                record["Status"] = "PDF link unavailable - open paper page"
                            else:
                                # Use the actual page just visited as the referring page.
                                # No access tokens, credentials, or browser impersonation.
                                with session.get(
                                    record["PDF URL"],
                                    headers={"Referer": page.url},
                                    timeout=TIMEOUT,
                                    stream=True,
                                ) as pdf:
                                    if pdf.status_code in (401, 403, 429):
                                        stopped_reason = f"PDF returned HTTP {pdf.status_code}"
                                        record["Status"] = f"Access stopped - HTTP {pdf.status_code}"
                                    elif pdf.status_code != 200:
                                        record["Status"] = f"Failed - PDF HTTP {pdf.status_code}"
                                    else:
                                        remaining = MAX_BATCH_BYTES - batch_bytes
                                        content = read_limited_pdf(pdf, min(MAX_PDF_BYTES, remaining))
                                        reader = PdfReader(BytesIO(content))
                                        pages = len(reader.pages)
                                        filename = f"w{number}.pdf"
                                        archive.writestr(filename, content)
                                        batch_bytes += len(content)
                                        record.update({
                                            "Status": "Downloaded",
                                            "File Name": filename,
                                            "Number of Pages": pages,
                                        })
                                        if batch_bytes >= MAX_BATCH_BYTES:
                                            stopped_reason = "batch size limit reached"
                except Exception as exc:
                    record["Status"] = f"Failed - {exc}"
                if not stopped_reason and i < total:
                    time.sleep(DELAY_SECONDS)
            rows.append(record)
            progress.progress(i / total)
    status.write("PDF processing finished.")
    report = pd.DataFrame(rows)
    return zip_buffer.getvalue(), dataframe_to_excel(report, "PDF Page Counts"), report


def validate_range(start, end):
    try:
        start, end = int(start), int(end)
    except (TypeError, ValueError):
        raise ValueError("Enter valid whole working paper numbers.")
    if start <= 0 or end < start:
        raise ValueError("Enter positive paper numbers; end must be at least start.")
    if end - start + 1 > MAX_PAPERS:
        raise ValueError(f"Select a maximum of {MAX_PAPERS} papers per batch.")
    return start, end


def show_metadata(report):
    count = int(report["Status"].eq("Scraped").sum())
    st.write(f"Retrieved {count} of {len(report)} paper records.")
    st.dataframe(
        report,
        use_container_width=True,
        hide_index=True,
        column_order=[c for c in report.columns if c != "PDFURL"],
        column_config={
            "PaperURL": st.column_config.LinkColumn("Full Text Access", display_text="Open NBER paper"),
            "DOI": st.column_config.LinkColumn("DOI", display_text="View paper"),
        },
    )
    st.download_button(
        "Download metadata as Excel",
        data=dataframe_to_excel(report, "NBER Papers"),
        file_name="nber_working_papers_metadata.xlsx",
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        key="metadata_xlsx",
    )


def show_pdf_results(result):
    zip_data, excel_data, report = result
    count = int(report["Status"].eq("Downloaded").sum())
    st.write(f"Downloaded {count} of {len(report)} papers.")
    if report["Status"].str.contains("HTTP 401|HTTP 403|HTTP 429", regex=True).any():
        st.warning("NBER denied or rate-limited a request. The batch was stopped. Open the paper page for access; consult NBER if automated access is required.")
    st.dataframe(
        report,
        use_container_width=True,
        hide_index=True,
        column_order=[c for c in report.columns if c != "PDF URL"],
        column_config={
            "Paper URL": st.column_config.LinkColumn("Full Text Access", display_text="Open NBER paper"),
        },
    )
    if count:
        st.download_button("Download all PDFs as ZIP", zip_data, "nber_papers.zip", "application/zip", key="pdf_zip")
    else:
        st.info("No ZIP is offered because no PDFs were downloaded.")
    st.download_button(
        "Download PDF page-count report as Excel",
        excel_data,
        "pdf_page_counts.xlsx",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        key="pdf_report_xlsx",
    )


def count_uploaded_files(files):
    rows = []
    for file in files:
        name = PurePath(file.name).name
        row = {"File Name": name, "Number of Pages": None, "Status": ""}
        try:
            if file.size > MAX_PDF_BYTES:
                raise ValueError("PDF exceeds 25 MB limit")
            content = file.getvalue()
            if not content.startswith(b"%PDF-"):
                raise ValueError("Not a PDF")
            row["Number of Pages"] = len(PdfReader(BytesIO(content)).pages)
            row["Status"] = "Success"
        except Exception as exc:
            row["Status"] = f"Failed - {exc}"
        rows.append(row)
    return pd.DataFrame(rows)


st.title("NBER Working Papers Scraper and Downloader")
st.caption("Metadata retrieval, full-text access, Excel reports and PDF page counts.")

metadata_tab, download_tab, upload_tab = st.tabs(
    ["Paper metadata", "PDF downloads", "Upload & count pages"]
)

with metadata_tab:
    st.header("Scrape NBER working paper metadata by range")
    st.markdown("[Official NBER metadata dataset](https://www.nber.org/research/data/nber-working-papers-and-chapters-metadata)")
    with st.form("metadata_form"):
        col1, col2 = st.columns(2)
        start = col1.text_input("Scrape start number", value="36106")
        end = col2.text_input("Scrape end number", value="36108")
        submitted = st.form_submit_button("Scrape Paper Metadata")
    if submitted:
        st.session_state.pop("metadata_result", None)
        try:
            first, last = validate_range(start, end)
            with st.spinner("Retrieving paper metadata..."):
                st.session_state["metadata_result"] = scrape_nber_range(first, last)
        except Exception as exc:
            st.error(str(exc))
    if "metadata_result" in st.session_state:
        show_metadata(st.session_state["metadata_result"])

with download_tab:
    st.header("Download PDFs and generate page-count report")
    st.info("Use only when automated access is authorised by NBER. A paper visible in your browser may not be accessible to Streamlit Cloud. The tool stops on access denial and provides the landing page link.")
    with st.form("download_form"):
        col3, col4 = st.columns(2)
        start = col3.text_input("Download start number", value="36108")
        end = col4.text_input("Download end number", value="36108")
        authorised = st.checkbox("I confirm that automated downloading of these papers is permitted.")
        submitted = st.form_submit_button("Download PDFs and Generate Report")
    if submitted:
        st.session_state.pop("pdf_result", None)
        if not authorised:
            st.warning("Confirm authorised automated access before downloading.")
        else:
            try:
                first, last = validate_range(start, end)
                with st.spinner("Processing PDFs..."):
                    st.session_state["pdf_result"] = download_pdfs_and_generate_report(first, last)
            except Exception as exc:
                st.error(str(exc))
    if "pdf_result" in st.session_state:
        show_pdf_results(st.session_state["pdf_result"])
    if st.button("Clear PDF download results", key="clear_pdf"):
        st.session_state.pop("pdf_result", None)
        st.rerun()

with upload_tab:
    st.header("Page counts for previously downloaded PDFs")
    st.info("Upload only files you are permitted to process on this server. For restricted institutional content, run this application locally or on an approved private server.")
    files = st.file_uploader("Choose PDFs", type=["pdf"], accept_multiple_files=True)
    if files:
        if len(files) > MAX_PAPERS or sum(f.size for f in files) > MAX_BATCH_BYTES:
            st.error("Select at most 100 files and 100 MB in total.")
        else:
            report = count_uploaded_files(files)
            st.dataframe(report, use_container_width=True, hide_index=True)
            st.download_button(
                "Download page-count report",
                data=dataframe_to_excel(report, "PDF Page Counts"),
                file_name="uploaded_pdf_page_counts.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                key="uploaded_report_xlsx",
            )

st.markdown("---")
st.caption("Use this tool in accordance with NBER access conditions, publisher permissions, and applicable copyright rules. For access problems contact subs@nber.org.")
