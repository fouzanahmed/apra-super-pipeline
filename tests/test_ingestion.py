"""
Unit tests for the ingestion package: download_apra, load_to_postgres, upload_to_s3.

Focus is on edge cases the ingestion pipeline will hit against real APRA files:
malformed/empty sheets, header-row mismatches, and dtype inconsistencies that
would otherwise fail silently downstream.
"""
import io
import os
from datetime import date

import pandas as pd
import pytest
from boto3.exceptions import S3UploadFailedError
from botocore.exceptions import NoCredentialsError
from openpyxl import Workbook
from sqlalchemy.exc import OperationalError

# load_to_postgres / upload_to_s3 read these env vars at import time.
os.environ.setdefault("S3_BUCKET", "test-bucket")
os.environ.setdefault("POSTGRES_HOST", "localhost")
os.environ.setdefault("POSTGRES_PORT", "5432")
os.environ.setdefault("POSTGRES_DB", "testdb")
os.environ.setdefault("POSTGRES_USER", "testuser")
os.environ.setdefault("POSTGRES_PASSWORD", "testpass")

import ingestion
from ingestion import load_to_postgres, upload_to_s3, with_retry
from ingestion.download_apra import _snake, clean_excel
from ingestion.load_to_postgres import _norm, _read_mysuper


def _make_workbook(sheets: dict) -> bytes:
    """Build an in-memory .xlsx with one sheet per (name -> rows) entry."""
    wb = Workbook()
    wb.remove(wb.active)
    for name, rows in sheets.items():
        ws = wb.create_sheet(title=name)
        for row in rows:
            ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# ── _snake ────────────────────────────────────────────────────────────────

def test_snake_lowercases_and_joins_with_underscore():
    assert _snake("Fund Name") == "fund_name"


def test_snake_strips_punctuation():
    assert _snake("Fund ABN (2025)") == "fund_abn_2025"


def test_snake_collapses_repeated_whitespace():
    assert _snake("Total   Fees  \n  Paid") == "total_fees_paid"


# ── clean_excel ──────────────────────────────────────────────────────────

def test_clean_excel_raises_when_no_data_sheets(tmp_path):
    path = tmp_path / "cover_only.xlsx"
    path.write_bytes(_make_workbook({"Cover": [["Notice"], ["Nothing here"]]}))

    with pytest.raises(ValueError, match="No data sheets found"):
        clean_excel(path)


def test_clean_excel_finds_header_row_past_title_rows_and_drops_unnamed(tmp_path):
    rows = [
        ["My Report Title", None, None, None, None],
        [None, None, None, None, None],
        ["Fund Name", "ABN", "Return (%)", "Notes", None],
        ["Fund A", 123456, 5.5, "ok", "junk"],
        ["Fund B", 654321, 6.1, "ok", "junk"],
    ]
    path = tmp_path / "data.xlsx"
    path.write_bytes(_make_workbook({"Data": rows}))

    df = clean_excel(path)

    assert list(df.columns) == ["fund_name", "abn", "return", "notes"]
    assert len(df) == 2
    assert df.iloc[0]["fund_name"] == "Fund A"


def test_clean_excel_handles_header_with_no_data_rows(tmp_path):
    rows = [["Fund Name", "ABN", "Return (%)", "Notes"]]
    path = tmp_path / "empty.xlsx"
    path.write_bytes(_make_workbook({"Data": rows}))

    df = clean_excel(path)

    assert list(df.columns) == ["fund_name", "abn", "return", "notes"]
    assert len(df) == 0


def test_clean_excel_malformed_numeric_cell_becomes_silent_missing_value(tmp_path):
    # APRA sometimes marks a cell "N/A" instead of leaving it blank. pandas'
    # default NA-string handling swallows this silently as a missing value
    # rather than raising or preserving it as text -- worth documenting since
    # it means a malformed cell doesn't surface as an error anywhere upstream.
    rows = [
        ["Fund Name", "ABN", "Return (%)", "Extra"],
        ["Fund A", 123456, 5.5, "x"],
        ["Fund B", 654321, "N/A", "x"],
    ]
    path = tmp_path / "mixed.xlsx"
    path.write_bytes(_make_workbook({"Data": rows}))

    df = clean_excel(path)

    assert df["return"].dtype == "float64"
    assert pd.isna(df.iloc[1]["return"])


# ── load_to_postgres._norm ───────────────────────────────────────────────

def test_norm_strips_newlines_and_collapses_whitespace():
    assert _norm("Fund  ABN\n(unique)") == "Fund ABN (unique)"


# ── load_to_postgres._read_mysuper ──────────────────────────────────────

def _mysuper_workbook(abn_2a="12345678901", abn_1a="12345678901", abn_4="12345678901"):
    table_2a = [
        ["Table 2a"] + [None] * 10,
        [None] * 11,
        [None] * 11,
        [None] * 11,
        ["Period*", "MySuper product name", "Fund name", "Fund ABN", "Fund type",
         "One-year net return (rep member) - Annualised",
         "Three year net return (rep member) - Annualised",
         "Five year net return (rep member) - Annualised",
         "Investment fees (rep member)", "Administration fees and costs (rep member)",
         "Total fees and costs (rep member)"],
        ["%", "-", "-", "-", "-", "%", "%", "%", "%", "%", "%"],
        ["Sep-2025", "Balanced", "Test Fund", abn_2a, "Retail",
         0.05, 0.07, 0.06, 0.005, 0.003, 0.008],
    ]
    table_1a = [
        ["Table 1a", None, None],
        [None, None, None],
        [None, None, None],
        ["Period*", "MySuper product name", "Fund ABN", "Total assets"],
        ["Sep-2025", "Balanced", abn_1a, 1000.0],
    ]
    table_4 = [
        ["Table 4", None, None],
        [None, None, None],
        ["Period *", "MySuper product name", "Fund ABN", "Member accounts"],
        ["Sep-2025", "Balanced", abn_4, 500],
    ]
    return _make_workbook({"Table 2a": table_2a, "Table 1a": table_1a, "Table 4": table_4})


def test_read_mysuper_merges_all_three_tables_on_matching_keys():
    raw_bytes = _mysuper_workbook()

    df = _read_mysuper(raw_bytes)

    assert len(df) == 1
    row = df.iloc[0]
    assert row["fund_name"] == "Test Fund"
    assert row["net_assets_m"] == 1000.0
    assert row["member_accounts"] == 500


def test_read_mysuper_merges_across_dtype_mismatched_abn_columns():
    # Table 1a/4 provide the ABN as an int while Table 2a provides it as a string,
    # mirroring how APRA sheets are sometimes typed inconsistently.
    raw_bytes = _mysuper_workbook(abn_2a="12345678901", abn_1a=12345678901, abn_4=12345678901)

    df = _read_mysuper(raw_bytes)

    assert len(df) == 1
    assert pd.notna(df.iloc[0]["net_assets_m"])
    assert df.iloc[0]["net_assets_m"] == 1000.0


def test_read_mysuper_matches_even_when_units_row_makes_abn_float():
    # Regression test. If Table 2a's units row leaves the ABN cell truly blank,
    # pandas infers the ABN column as float64, so str() gives "12345678901.0".
    # The old parser compared these strings and silently produced NaN for
    # net_assets_m / member_accounts. _clean_keys now normalises every sheet's
    # ABN to an integer string before joining, so the match succeeds.
    table_2a = [
        ["Table 2a"] + [None] * 10,
        [None] * 11,
        [None] * 11,
        [None] * 11,
        ["Period*", "MySuper product name", "Fund name", "Fund ABN", "Fund type",
         "One-year net return (rep member) - Annualised",
         "Three year net return (rep member) - Annualised",
         "Five year net return (rep member) - Annualised",
         "Investment fees (rep member)", "Administration fees and costs (rep member)",
         "Total fees and costs (rep member)"],
        ["%", None, None, None, None, "%", "%", "%", "%", "%", "%"],
        ["Sep-2025", "Balanced", "Test Fund", "12345678901", "Retail",
         0.05, 0.07, 0.06, 0.005, 0.003, 0.008],
    ]
    table_1a = [
        ["Table 1a", None, None],
        [None, None, None],
        [None, None, None],
        ["Period*", "MySuper product name", "Fund ABN", "Total assets"],
        ["Sep-2025", "Balanced", "12345678901", 1000.0],
    ]
    table_4 = [
        ["Table 4", None, None],
        [None, None, None],
        ["Period *", "MySuper product name", "Fund ABN", "Member accounts"],
        ["Sep-2025", "Balanced", "12345678901", 500],
    ]
    raw_bytes = _make_workbook({"Table 2a": table_2a, "Table 1a": table_1a, "Table 4": table_4})

    df = _read_mysuper(raw_bytes)

    assert len(df) == 1
    assert df.iloc[0]["net_assets_m"] == 1000.0
    assert df.iloc[0]["member_accounts"] == 500


def test_read_mysuper_keeps_assets_per_product_for_multi_product_funds():
    # Regression test. One fund (ABN) can run several MySuper products. Assets must
    # join per product, not be summed per fund and copied onto every product row.
    header_2a = ["Period*", "MySuper product name", "Fund name", "Fund ABN", "Fund type",
                 "One-year net return (rep member) - Annualised",
                 "Three year net return (rep member) - Annualised",
                 "Five year net return (rep member) - Annualised",
                 "Investment fees (rep member)", "Administration fees and costs (rep member)",
                 "Total fees and costs (rep member)"]
    table_2a = [["Table 2a"] + [None] * 10, [None] * 11, [None] * 11, [None] * 11, header_2a,
                ["%", "-", "-", "-", "-", "%", "%", "%", "%", "%", "%"],
                ["Sep-2025", "Main", "Big Fund", "11111111111", "Industry", 8, 7, 6, 0.1, 0.1, 0.2],
                ["Sep-2025", "Staff", "Big Fund", "11111111111", "Industry", 9, 8, 7, 0.1, 0.1, 0.2]]
    table_1a = [["Table 1a", None, None, None], [None] * 4, [None] * 4,
                ["Period*", "MySuper product name", "Fund ABN", "Total assets"],
                ["Sep-2025", "Main", "11111111111", 900.0],
                ["Sep-2025", "Staff", "11111111111", 100.0]]
    table_4 = [["Table 4", None, None, None], [None] * 4,
               ["Period *", "MySuper product name", "Fund ABN", "Member accounts"]]
    raw_bytes = _make_workbook({"Table 2a": table_2a, "Table 1a": table_1a, "Table 4": table_4})

    df = _read_mysuper(raw_bytes).set_index("product_name")

    assert df.loc["Main", "net_assets_m"] == 900.0
    assert df.loc["Staff", "net_assets_m"] == 100.0
    # percentages are converted to decimals
    assert df.loc["Main", "return_1yr"] == pytest.approx(0.08)


def test_read_mysuper_raises_on_header_mismatch_in_asset_table():
    # Table 1a is missing the "Fund ABN" column entirely (e.g. APRA renamed/shifted it) --
    # the hard-coded column selection should fail loudly rather than silently drop data.
    table_2a = [
        ["Table 2a"] + [None] * 10,
        [None] * 11,
        [None] * 11,
        [None] * 11,
        ["Period*", "MySuper product name", "Fund name", "Fund ABN", "Fund type",
         "One-year net return (rep member) - Annualised",
         "Three year net return (rep member) - Annualised",
         "Five year net return (rep member) - Annualised",
         "Investment fees (rep member)", "Administration fees and costs (rep member)",
         "Total fees and costs (rep member)"],
        ["%", None, None, None, None, "%", "%", "%", "%", "%", "%"],
        ["Sep-2025", "Balanced", "Test Fund", "12345678901", "Retail",
         0.05, 0.07, 0.06, 0.005, 0.003, 0.008],
    ]
    table_1a_bad_header = [
        ["Table 1a", None, None],
        [None, None, None],
        [None, None, None],
        ["Period*", "MySuper product name", "Fund Identifier", "Total assets"],
        ["Sep-2025", "Balanced", "12345678901", 1000.0],
    ]
    table_4 = [
        ["Table 4", None, None],
        [None, None, None],
        ["Period *", "MySuper product name", "Fund ABN", "Member accounts"],
        ["Sep-2025", "Balanced", "12345678901", 500],
    ]
    raw_bytes = _make_workbook({
        "Table 2a": table_2a, "Table 1a": table_1a_bad_header, "Table 4": table_4,
    })

    with pytest.raises(KeyError):
        _read_mysuper(raw_bytes)


# ── upload_to_s3.upload_raw_files ───────────────────────────────────────

class _FakeS3Client:
    def __init__(self):
        self.calls = []

    def upload_file(self, filename, bucket, key):
        self.calls.append((filename, bucket, key))


def test_upload_raw_files_uploads_only_xlsx_files(tmp_path, monkeypatch):
    fake_client = _FakeS3Client()
    monkeypatch.setattr(upload_to_s3, "RAW_DIR", tmp_path)
    monkeypatch.setattr(upload_to_s3.boto3, "client", lambda *a, **k: fake_client)

    (tmp_path / "apra_mysuper_quarterly.xlsx").write_bytes(b"fake xlsx bytes")
    (tmp_path / "notes.txt").write_text("not an excel file")

    uploaded = upload_to_s3.upload_raw_files(run_date=date(2026, 1, 15))

    assert uploaded == ["raw/2026-01-15/apra_mysuper_quarterly.xlsx"]
    assert len(fake_client.calls) == 1
    _filename, bucket, key = fake_client.calls[0]
    assert bucket == "test-bucket"
    assert key == "raw/2026-01-15/apra_mysuper_quarterly.xlsx"


def test_upload_raw_files_returns_empty_list_when_no_files(tmp_path, monkeypatch):
    fake_client = _FakeS3Client()
    monkeypatch.setattr(upload_to_s3, "RAW_DIR", tmp_path)
    monkeypatch.setattr(upload_to_s3.boto3, "client", lambda *a, **k: fake_client)

    uploaded = upload_to_s3.upload_raw_files(run_date=date(2026, 1, 15))

    assert uploaded == []
    assert fake_client.calls == []


# ── with_retry ──────────────────────────────────────────────────────────

class _Flaky:
    """Callable that raises `exc` for the first `failures` calls, then returns "ok"."""

    def __init__(self, failures, exc):
        self.failures = failures
        self.exc = exc
        self.calls = 0

    def __call__(self, *args, **kwargs):
        self.calls += 1
        if self.calls <= self.failures:
            raise self.exc
        return "ok"


@pytest.fixture
def sleeps(monkeypatch):
    """Record backoff delays instead of actually sleeping."""
    delays = []
    monkeypatch.setattr(ingestion.time, "sleep", delays.append)
    return delays


def test_with_retry_succeeds_after_transient_failures_with_exponential_backoff(sleeps):
    fn = _Flaky(2, ConnectionError("blip"))

    assert with_retry(fn, retry_on=(ConnectionError,), what="test") == "ok"
    assert fn.calls == 3
    assert sleeps == [2.0, 4.0]


def test_with_retry_reraises_after_last_attempt(sleeps):
    fn = _Flaky(5, ConnectionError("down"))

    with pytest.raises(ConnectionError, match="down"):
        with_retry(fn, retry_on=(ConnectionError,), what="test", attempts=3)

    assert fn.calls == 3
    assert sleeps == [2.0, 4.0]  # no sleep after the final failure


def test_with_retry_does_not_retry_unlisted_errors(sleeps):
    fn = _Flaky(1, ValueError("bad input"))

    with pytest.raises(ValueError):
        with_retry(fn, retry_on=(ConnectionError,), what="test")

    assert fn.calls == 1
    assert sleeps == []


class _FlakyS3Client(_FakeS3Client):
    def __init__(self, failures, exc):
        super().__init__()
        self.flaky = _Flaky(failures, exc)

    def upload_file(self, filename, bucket, key):
        self.flaky()
        super().upload_file(filename, bucket, key)


def test_upload_raw_files_retries_transient_s3_failure(tmp_path, monkeypatch, sleeps):
    client = _FlakyS3Client(1, S3UploadFailedError("Failed to upload: RequestTimeout"))
    monkeypatch.setattr(upload_to_s3, "RAW_DIR", tmp_path)
    monkeypatch.setattr(upload_to_s3.boto3, "client", lambda *a, **k: client)
    (tmp_path / "apra_mysuper_quarterly.xlsx").write_bytes(b"fake xlsx bytes")

    uploaded = upload_to_s3.upload_raw_files(run_date=date(2026, 1, 15))

    assert uploaded == ["raw/2026-01-15/apra_mysuper_quarterly.xlsx"]
    assert client.flaky.calls == 2
    assert len(client.calls) == 1
    assert sleeps == [2.0]


def test_upload_raw_files_fails_fast_on_credentials_error(tmp_path, monkeypatch, sleeps):
    client = _FlakyS3Client(99, NoCredentialsError())
    monkeypatch.setattr(upload_to_s3, "RAW_DIR", tmp_path)
    monkeypatch.setattr(upload_to_s3.boto3, "client", lambda *a, **k: client)
    (tmp_path / "apra_mysuper_quarterly.xlsx").write_bytes(b"fake xlsx bytes")

    with pytest.raises(NoCredentialsError):
        upload_to_s3.upload_raw_files(run_date=date(2026, 1, 15))

    assert client.flaky.calls == 1
    assert sleeps == []


# ── load_to_postgres.load_all retry ─────────────────────────────────────

def test_load_all_retries_table_write_on_operational_error(monkeypatch, sleeps):
    db_down_once = _Flaky(1, OperationalError("INSERT", {}, Exception("server closed the connection")))
    written = []

    def fake_write_table(engine, df, table):
        db_down_once()
        written.append(table)

    monkeypatch.setattr(load_to_postgres, "create_engine", lambda *a, **k: object())
    monkeypatch.setattr(load_to_postgres, "_create_raw_schema", lambda engine: None)
    monkeypatch.setattr(load_to_postgres, "_read_source",
                        lambda run_date, filename, local: pd.DataFrame({"a": [1]}))
    monkeypatch.setattr(load_to_postgres, "_write_table", fake_write_table)

    load_to_postgres.load_all(run_date=date(2026, 1, 15), local=True)

    assert db_down_once.calls == len(load_to_postgres.TABLES) + 1
    assert written == list(load_to_postgres.TABLES.values())
    assert sleeps == [2.0]


# ── load_to_postgres empty-load guard ───────────────────────────────────

class _NoWriteEngine:
    """Engine stand-in that fails the test if anything opens a transaction."""

    def begin(self):
        raise AssertionError("database was touched for an empty load")


def test_write_table_refuses_empty_frame_without_touching_db(caplog):
    with pytest.raises(ValueError, match="0 rows for raw.apra_mysuper"):
        load_to_postgres._write_table(_NoWriteEngine(), pd.DataFrame({"a": []}), "raw.apra_mysuper")

    assert any(r.levelname == "ERROR" and "raw.apra_mysuper" in r.getMessage()
               for r in caplog.records)


def test_load_all_fails_without_truncating_when_mysuper_figures_are_all_blank(monkeypatch, sleeps):
    # Mirrors APRA's post-Dec-2023 files: products are listed but every figure is blank,
    # so _read_mysuper drops every row. The load must fail rather than truncate.
    header_2a = ["Period*", "MySuper product name", "Fund name", "Fund ABN", "Fund type",
                 "One-year net return (rep member) - Annualised",
                 "Three year net return (rep member) - Annualised",
                 "Five year net return (rep member) - Annualised",
                 "Investment fees (rep member)", "Administration fees and costs (rep member)",
                 "Total fees and costs (rep member)"]
    table_2a = [["Table 2a"] + [None] * 10, [None] * 11, [None] * 11, [None] * 11, header_2a,
                ["%", "-", "-", "-", "-", "%", "%", "%", "%", "%", "%"],
                ["Dec-2023", "Balanced", "Test Fund", "12345678901", "Retail"] + [None] * 6]
    table_1a = [["Table 1a", None, None, None], [None] * 4, [None] * 4,
                ["Period*", "MySuper product name", "Fund ABN", "Total assets"],
                ["Dec-2023", "Balanced", "12345678901", None]]
    table_4 = [["Table 4", None, None, None], [None] * 4,
               ["Period *", "MySuper product name", "Fund ABN", "Member accounts"]]
    blank_workbook = _make_workbook({"Table 2a": table_2a, "Table 1a": table_1a, "Table 4": table_4})

    monkeypatch.setattr(load_to_postgres, "create_engine", lambda *a, **k: _NoWriteEngine())
    monkeypatch.setattr(load_to_postgres, "_create_raw_schema", lambda engine: None)
    monkeypatch.setattr(load_to_postgres, "_read_raw_bytes",
                        lambda run_date, filename, local: blank_workbook)

    with pytest.raises(ValueError, match="0 rows for raw.apra_mysuper"):
        load_to_postgres.load_all(run_date=date(2026, 1, 15), local=True)

    assert sleeps == []  # a data problem is not retried like a dropped connection
