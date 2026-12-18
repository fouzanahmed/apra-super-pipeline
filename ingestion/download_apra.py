"""
Download APRA superannuation Excel files from the public website.
Run: python -m ingestion.download_apra
"""
import logging
import re
from pathlib import Path

import pandas as pd
import requests
from dotenv import load_dotenv

from ingestion import configure_logging

load_dotenv()

logger = logging.getLogger(__name__)

RAW_DIR = Path("data/raw")

APRA_SOURCES = {
    "mysuper_quarterly": {
        "url": "https://www.apra.gov.au/sites/default/files/2026-02/Quarterly%20MySuper%20statistics%20from%20September%202020%20to%20December%202025.xlsx",
        "filename": "apra_mysuper_quarterly.xlsx",
    },
    "fund_level_quarterly": {
        "url": "https://www.apra.gov.au/sites/default/files/2026-03/Quarterly%20Superannuation%20Fund%20Statistics%20December%202025.xlsx",
        "filename": "apra_fund_level_quarterly.xlsx",
    },
    "annual_bulletin": {
        "url": "https://www.apra.gov.au/sites/default/files/2025-12/Annual%20superannuation%20bulletin%20June%202015%20to%20June%202025%20-%20Superannuation%20entities.xlsx",
        "filename": "apra_annual_bulletin.xlsx",
    },
}


def _snake(name: str) -> str:
    name = re.sub(r"[^\w\s]", "", name)
    return re.sub(r"\s+", "_", name.strip()).lower()


# .xlsx files are ZIP archives, so every valid payload starts with the ZIP local-file signature.
_XLSX_MAGIC = b"PK\x03\x04"


def _validate_xlsx_payload(key: str, url: str, response: requests.Response) -> None:
    """Raise ValueError if the response is not an .xlsx (e.g. APRA served an HTML page)."""
    content_type = response.headers.get("Content-Type", "").lower()
    if "text/html" in content_type:
        raise ValueError(
            f"APRA source {key!r} returned an HTML page (Content-Type: {content_type!r}) "
            f"instead of an .xlsx file; the file may have moved. URL: {url}"
        )
    if not response.content.startswith(_XLSX_MAGIC):
        raise ValueError(
            f"APRA source {key!r} did not return an .xlsx file (payload does not start "
            f"with the ZIP signature; first bytes: {response.content[:16]!r}). URL: {url}"
        )


def download_file(key: str, source: dict) -> Path:
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    dest = RAW_DIR / source["filename"]
    logger.info("Downloading %s -> %s", key, dest)
    r = requests.get(source["url"], timeout=120)
    r.raise_for_status()
    _validate_xlsx_payload(key, source["url"], r)
    dest.write_bytes(r.content)
    logger.info("Saved %s (%.0f KB)", dest.name, len(r.content) / 1024)
    return dest


_SKIP_SHEETS = {"cover", "notes", "contents", "important notice", "revisions",
                "explanatory notes", "filters control", "charts", "charts data"}


def clean_excel(path: Path) -> pd.DataFrame:
    xl = pd.ExcelFile(path, engine="openpyxl")
    data_sheets = [s for s in xl.sheet_names if s.strip().lower() not in _SKIP_SHEETS]
    if not data_sheets:
        raise ValueError(f"No data sheets found in {path.name}")
    sheet = data_sheets[0]
    # Scan first 10 rows to find the header row (first row where >3 cells are non-null)
    raw = pd.read_excel(path, sheet_name=sheet, header=None, nrows=15, engine="openpyxl")
    header_row = 0
    for i, row in raw.iterrows():
        if row.notna().sum() > 3:
            header_row = i
            break
    df = pd.read_excel(path, sheet_name=sheet, header=header_row, engine="openpyxl")
    df.columns = [_snake(str(c)) for c in df.columns]
    df = df.dropna(how="all")
    df = df.loc[:, ~df.columns.str.startswith("unnamed")]
    logger.info("Cleaned %s (sheet: %r): %d rows, %d columns", path.name, sheet, len(df), len(df.columns))
    return df


def download_all() -> dict[str, pd.DataFrame]:
    frames = {}
    for key, source in APRA_SOURCES.items():
        path = download_file(key, source)
        frames[key] = clean_excel(path)
    return frames


if __name__ == "__main__":
    configure_logging()
    frames = download_all()
    for key, df in frames.items():
        logger.info("%s: shape=%s\n%s", key, df.shape, df.head(2).to_string())
