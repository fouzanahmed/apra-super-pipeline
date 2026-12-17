# Australian Superannuation Analytics Platform

End-to-end data pipeline on APRA's public regulatory data ($4.5T AUM industry) — automated ingestion, dbt transformations, AI-powered querying, and a live Power BI dashboard. Deployed on AWS with Docker and CI/CD.


## Stack

| Layer | Technology |
|-------|-----------|
| Ingestion | Python, requests, pandas, boto3 |
| Storage | AWS S3 (data lake) + AWS RDS PostgreSQL |
| Transformation | dbt (staging + mart models) |
| Orchestration | Apache Airflow on AWS EC2 |
| AI Query API | FastAPI + Claude API (NL-to-SQL) |
| Visualisation | Power BI DirectQuery → RDS |
| CI/CD | GitHub Actions (ruff + pytest + dbt compile on PRs; dbt run + dbt test on main) |
| Containers | Docker + Docker Compose |
| Bonus | PySpark on EMR Serverless |

## Quick start (local)

```bash
git clone https://github.com/YOUR_USERNAME/apra-super-pipeline.git
cd apra-super-pipeline
cp .env.example .env          # fill in your credentials
docker-compose up             # spins up Airflow + API
```

Airflow UI: http://localhost:8080 (admin / admin)
Query API:  http://localhost:8000/docs

## Architecture

```mermaid
flowchart TD
    APRA["APRA website<br/>(public Excel publications)"]
    S3["AWS S3 data lake<br/>raw Excel files"]
    RAW["PostgreSQL — schema: raw<br/>apra_mysuper, apra_fund_level, apra_annual_bulletin"]
    STG["schema: staging<br/>stg_apra_mysuper (view)"]
    MART["schema: mart<br/>fund_performance · fee_vs_return · member_flow"]
    PBI["Power BI<br/>(DirectQuery)"]
    API["FastAPI NL-to-SQL<br/>POST /query · GET /schema · GET /health"]
    SPARK["PySpark (optional)<br/>spark/quarterly_aggregation.py"]

    APRA -->|"ingestion/download_apra.py → data/raw/<br/>ingestion/upload_to_s3.py"| S3
    S3 -->|"ingestion/load_to_postgres.py<br/>(pandas + SQLAlchemy)"| RAW
    RAW -->|"dbt"| STG
    STG -->|"dbt"| MART
    MART --> PBI
    MART --> API
    S3 -.->|"alternative aggregation"| SPARK

    AIRFLOW["Airflow DAG apra_pipeline"] -.->|"orchestrates download → S3 → load → dbt run → dbt test"| RAW
```

For local development, `load_to_postgres.py --local` skips S3 and reads straight from `data/raw/`.

## Data sources

All public, no API key required:
- [APRA Quarterly MySuper Stats](https://www.apra.gov.au/quarterly-superannuation-statistics)
- [APRA Quarterly Fund-Level Stats](https://www.apra.gov.au/quarterly-fund-level-statistics)
- [APRA Annual Fund Bulletin](https://www.apra.gov.au/annual-superannuation-bulletin)

## dbt models

| Model | Type | Description |
|-------|------|-------------|
| `staging/stg_apra_mysuper` | view | Cleaned + typed raw data |
| `mart/fund_performance` | table | Returns ranked by peer group + fee percentile |
| `mart/fee_vs_return` | table | Value quadrant classification (best/worst value) |
| `mart/member_flow` | table | Net member inflows/outflows per quarter |

## API endpoints

| Method | Path | Description |
|--------|------|-------------|
| `POST` | `/query` | Plain-English question → generated read-only SQL over the `mart` schema → results (max 200 rows) |
| `GET` | `/schema` | The mart tables/columns (with dbt descriptions) and data notes given to the model |
| `GET` | `/health` | Liveness check; returns `{"status": "ok"}` without touching the database |

Interactive docs: http://localhost:8000/docs

SQL is generated through the Claude API when `ANTHROPIC_API_KEY` is set; otherwise the API falls back
to the locally installed, logged-in Claude Code CLI (`claude -p`).

```bash
curl http://localhost:8000/health
curl http://localhost:8000/schema
```

## AI query examples

```bash
curl -X POST http://localhost:8000/query \
  -H "Content-Type: application/json" \
  -d '{"question": "Which fund had the best 5yr return under 0.5% fees?"}'

curl -X POST http://localhost:8000/query \
  -d '{"question": "Which 3 funds lost the most members last quarter?"}'
```

## GitHub Actions CI/CD

- **PR check** (`.github/workflows/pr_check.yml`, on pull requests to `main`) — `ruff check`,
  `pytest -q` (unit tests in `tests/`), and `dbt compile` against a throwaway Postgres 16 service
  container, so no cloud database or secrets are needed.
- **dbt Test Suite** (`.github/workflows/dbt_test.yml`, on push to `main`) — `dbt run` + `dbt test`
  against the prod target (credentials from repository secrets), plus a job that builds the API
  image from `api/Dockerfile`. There is no separate Docker build workflow.

## Local setup (without Docker)

Requires Python 3.12+ and a reachable PostgreSQL database.

```bash
cp .env.example .env                       # set POSTGRES_* (and ANTHROPIC_API_KEY for /query)
pip install -r requirements-local.txt      # ingestion, ruff, pytest

python -m ingestion.download_apra          # APRA Excel files -> data/raw/
python -m ingestion.load_to_postgres --local   # data/raw/ -> schema raw (no AWS needed)

pip install -r requirements-dbt.txt        # dbt (a separate venv is recommended)
mkdir -p ~/.dbt && cp dbt_project/profiles.yml.example ~/.dbt/profiles.yml
cd dbt_project && dbt run && dbt test && cd ..

pip install -r requirements-api.txt
uvicorn api.main:app --reload              # http://localhost:8000/docs
```

Run the checks CI runs: `ruff check ingestion/ api/ spark/ tests/` and `pytest -q`
(the API tests need `requirements-api.txt` installed).

