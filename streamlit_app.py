"""NBER Working Papers metadata, PDF download and page-count tool.

Run: streamlit run streamlit_app.py
Dependencies: streamlit, requests, pandas, beautifulsoup4, PyPDF2, openpyxl
"""
import os
import re
import shutil
import tempfile
import time
import json
from io import BytesIO
from pathlib import Path, PurePath
from urllib.parse import urljoin, urlparse
from zipfile import ZipFile

import pandas as pd
import requests
import streamlit as st
from bs4 import BeautifulSoup
from PyPDF2 import PdfReader
from selenium import webdriver
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.common.exceptions import TimeoutException, WebDriverException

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


def launch_browser(download_dir):
    chromium = shutil.which("chromium") or shutil.which("chromium-browser") or shutil.which("google-chrome")
    chromedriver = shutil.which("chromedriver")
    if not chromium or not chromedriver:
        raise RuntimeError("Chromium or ChromeDriver is missing. Add chromium and chromium-driver to packages.txt.")
    options = webdriver.ChromeOptions()
    options.binary_location = chromium
    options.add_argument("--headless=new")
    options.add_argument("--disable-dev-shm-usage")
    # Only enable the following in an isolated container that requires it.
    if os.environ.get("NBER_CHROME_NO_SANDBOX") == "1":
        options.add_argument("--no-sandbox")
    options.add_experimental_option("prefs", {
        "download.default_directory": str(download_dir),
        "download.prompt_for_download": False,
        "download.directory_upgrade": True,
        "plugins.always_open_pdf_externally": True,
    })
    options.set_capability("goog:loggingPrefs", {"performance": "ALL"})
    driver = webdriver.Chrome(service=Service(chromedriver), options=options)
    driver.set_page_load_timeout(45)
    return driver


def observed_access_denial(driver, paper_url, pdf_url=""):
    """Return the actual observed denial status for this paper, not other resources."""
    targets = {paper_url.split("#")[0].split("?")[0]}
    if pdf_url:
        targets.add(pdf_url.split("#")[0].split("?")[0])
    for entry in driver.get_log("performance"):
        try:
            msg = json.loads(entry["message"])["message"]
            if msg["method"] != "Network.responseReceived":
                continue
            response = msg["params"]["response"]
            url = response["url"].split("#")[0].split("?")[0]
            if url in targets and int(response["status"]) in (401, 403, 429):
                return f"HTTP {int(response['status'])}"
        except (KeyError, TypeError, ValueError):
            continue
    title = driver.title.lower()
    if any(hint in title for hint in ("403 forbidden", "access denied", "too many requests", "verify you are human")):
        return driver.title
    return ""


def visible_pdf_link(driver, paper_code):
    for element in driver.find_elements(By.CSS_SELECTOR, "a[href]"):
        label = ((element.get_attribute("aria-label") or "") + " " + element.text).lower()
        url = element.get_attribute("href") or ""
        if ("download" in label and "pdf" in label and
                safe_nber_url(url) and
                urlparse(url).path.lower().endswith("/" + paper_code.lower() + ".pdf")
                and element.is_displayed() and element.is_enabled()):
            return element
    return False


def browser_download_one(driver, directory, record):
    paper_url = record["Paper URL"]
    driver.get_log("performance")
    driver.get(paper_url)
    if not safe_nber_url(driver.current_url):
        raise ValueError("Unexpected paper landing page")
    denial = observed_access_denial(driver, paper_url)
    if denial:
        return None, f"Access stopped - {denial}"
    # Reject optional cookie consent, when shown.
    for button in driver.find_elements(By.XPATH, "//button[normalize-space()='Reject']"):
        if button.is_displayed() and button.is_enabled():
            button.click()
            break
    try:
        link = WebDriverWait(driver, 18).until(
            lambda d: visible_pdf_link(d, record["Working Paper"])
        )
    except TimeoutException:
        denial = observed_access_denial(driver, paper_url)
        if denial:
            return None, f"Access stopped - {denial}"
        return None, "No visible PDF download button - authorised browser access required"
    record["PDF URL"] = link.get_attribute("href")
    original_files = set(directory.iterdir())
    # Follow the real button, rather than constructing a URL or modifying request headers.
    link.click()
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        denial = observed_access_denial(driver, paper_url, record["PDF URL"])
        if denial:
            return None, f"Access stopped - {denial}"
        files = set(directory.iterdir()) - original_files
        for file in files:
            if not file.is_file():
                continue
            if file.stat().st_size > MAX_PDF_BYTES:
                # Abandon the browser session rather than continue an oversized download.
                return None, "Access stopped - file exceeds 25 MB size limit"
        completed = [f for f in files if f.is_file() and f.suffix.lower() == ".pdf"]
        partial = [f for f in files if f.suffix.lower() in (".crdownload", ".tmp")]
        if completed and not partial:
            path = completed[0]
            data = path.read_bytes()
            path.unlink()
            if not data.startswith(b"%PDF-"):
                return None, "Failed - downloaded file is not a valid PDF"
            return data, "Downloaded"
        time.sleep(0.5)
    return None, "Download timed out after clicking the visible button"


def download_pdfs_and_generate_report(start, end):
    """Render the NBER page, click its published PDF button, and report the result."""
    rows = []
    zip_buffer = BytesIO()
    progress = st.progress(0)
    status = st.empty()
    total = end - start + 1
    batch_bytes = 0
    stopped_reason = ""
    with tempfile.TemporaryDirectory(prefix="nber-pdf-") as folder:
        directory = Path(folder).resolve()
        driver = launch_browser(directory)
        try:
            with ZipFile(zip_buffer, "w") as archive:
                for i, number in enumerate(range(start, end + 1), 1):
                    record = pdf_record(number)
                    if stopped_reason:
                        record["Status"] = f"Skipped - {stopped_reason}"
                    else:
                        status.write(f"Opening browser for w{number}...")
                        try:
                            content, message = browser_download_one(driver, directory, record)
                            record["Status"] = message
                            if message.startswith("Access stopped"):
                                stopped_reason = message
                            elif content is not None:
                                if batch_bytes + len(content) > MAX_BATCH_BYTES:
                                    stopped_reason = "batch size limit reached"
                                    record["Status"] = stopped_reason
                                else:
                                    filename = f"w{number}.pdf"
                                    pages = len(PdfReader(BytesIO(content)).pages)
                                    archive.writestr(filename, content)
                                    batch_bytes += len(content)
                                    record.update({"File Name": filename, "Number of Pages": pages})
                            elif "timed out" in message.lower():
                                # Avoid concurrent or unfinished downloads.
                                stopped_reason = message
                        except (WebDriverException, OSError, ValueError) as exc:
                            record["Status"] = f"Browser error - {str(exc).splitlines()[0]}"
                            stopped_reason = "browser error"
                        except Exception as exc:
                            record["Status"] = f"Failed - {exc}"
                        if not stopped_reason and i < total:
                            time.sleep(DELAY_SECONDS)
                    rows.append(record)
                    progress.progress(i / total)
        finally:
            driver.quit()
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
st.caption("v3.0 · Metadata, browser-based PDF downloads, Excel reports and page counts.")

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
    st.info("Uses Chromium to render the paper and click its actual download button. Automated access must be permitted by NBER. Streamlit Cloud may not have the same access as your institutional browser.")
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
