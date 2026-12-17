"""
BigQuery loader untuk media-monitoring.

Strategi: load ke staging table, build deduped replacement table dengan SELECT,
lalu overwrite target via copy job. Ini idempotent tanpa BigQuery DML/MERGE,
jadi tetap jalan di project BigQuery free tier tanpa billing.

Usage:
    # Lokal (pakai service account JSON)
    export GOOGLE_APPLICATION_CREDENTIALS=/path/to/sa.json
    export GCP_PROJECT_ID=my-project-123
    python bq_load.py news.json

    # GitHub Actions (auth via google-github-actions/auth; ADC sudah di-set)
    python bq_load.py news.json

Env vars:
    GCP_PROJECT_ID                 (required) GCP project ID
    BQ_DATASET                     (optional) default: "az_daily_news_collection"
    BQ_TABLE                       (optional) default: "articles"
    BQ_LOCATION                    (optional) default: "asia-southeast2"
    GOOGLE_APPLICATION_CREDENTIALS (optional) path ke SA JSON; default pakai ADC
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import uuid
from pathlib import Path

from google.cloud import bigquery


DEFAULT_DATASET = "az_daily_news_collection"
DEFAULT_TABLE = "articles"
DEFAULT_LOCATION = "asia-southeast2"

# Schema explicit. Jangan serahkan ke auto-detect.
# Order tidak harus match urutan field di JSON, BigQuery match by name.
BQ_SCHEMA = [
    bigquery.SchemaField("id", "STRING", mode="REQUIRED"),
    bigquery.SchemaField("headline", "STRING", mode="REQUIRED"),
    bigquery.SchemaField("headline_id", "STRING"),
    bigquery.SchemaField("url", "STRING", mode="REQUIRED"),
    bigquery.SchemaField("date", "TIMESTAMP", mode="REQUIRED"),
    bigquery.SchemaField("source", "STRING"),
    bigquery.SchemaField("summary", "STRING"),
    bigquery.SchemaField("summary_id", "STRING"),
    bigquery.SchemaField("category", "STRING"),
    bigquery.SchemaField("subcategory", "STRING"),
    bigquery.SchemaField("sentiment", "STRING"),
    bigquery.SchemaField("keywords", "STRING"),
    bigquery.SchemaField("keywords_id", "STRING"),
    bigquery.SchemaField("city", "STRING"),
    bigquery.SchemaField("province", "STRING"),
    bigquery.SchemaField("language", "STRING"),
    bigquery.SchemaField("scraped_at", "TIMESTAMP", mode="REQUIRED"),
]


def _load_env_file(path: Path) -> None:
    """Load .env file ke os.environ, skip kalau key sudah set."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def read_articles(json_path: Path) -> list[dict]:
    """Read pipeline output JSON, return list of article rows."""
    data = json.loads(json_path.read_text(encoding="utf-8"))
    rows = data.get("articles", [])
    if not isinstance(rows, list):
        raise ValueError(f"Expected 'articles' array di {json_path}, got {type(rows)}")
    return rows


def to_ndjson(rows: list[dict], out_path: Path) -> None:
    """BigQuery load API butuh NDJSON, bukan JSON array."""
    with out_path.open("w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")


def _create_articles_table(client: bigquery.Client, table_ref: str) -> None:
    bq_table = bigquery.Table(table_ref, schema=BQ_SCHEMA)
    bq_table.time_partitioning = bigquery.TimePartitioning(
        type_=bigquery.TimePartitioningType.DAY,
        field="date",
    )
    bq_table.clustering_fields = ["id", "category", "subcategory"]
    client.create_table(bq_table)


def _build_article_replacement_sql(table_ref: str, staging_ref: str) -> str:
    columns = [field.name for field in BQ_SCHEMA]
    select_columns = ", ".join(f"`{column}`" for column in columns)

    return f"""
SELECT {select_columns}
FROM (
  SELECT
    {select_columns},
    ROW_NUMBER() OVER (PARTITION BY id ORDER BY scraped_at DESC) AS rn
  FROM (
    SELECT {select_columns} FROM `{table_ref}`
    UNION ALL
    SELECT {select_columns} FROM `{staging_ref}`
  )
)
WHERE rn = 1
"""


def _ensure_latest_view(
    client: bigquery.Client,
    project_id: str,
    dataset: str,
    table: str,
    location: str,
) -> None:
    """(Re)create view `{table}_latest` secara idempotent tiap selesai load.

    Loader membuat TABEL dasar otomatis, tapi VIEW `*_latest` sebelumnya HANYA
    dibuat manual lewat infrastructure/bq_schema.sql. Akibatnya kalau dataset
    pernah dibuat ulang, view hilang diam-diam dan web (yang query view) langsung
    buta — persis insiden yang bikin web kosong padahal tabel `articles` berisi.

    CREATE OR REPLACE VIEW tiap load menutup celah itu: idempotent, dan gratis
    di free tier karena DDL metadata (bukan DML/scan data). Definisi harus tetap
    sinkron dengan infrastructure/bq_schema.sql.
    """
    view_ref = f"{project_id}.{dataset}.{table}_latest"
    source_ref = f"{project_id}.{dataset}.{table}"
    sql = f"""
CREATE OR REPLACE VIEW `{view_ref}` AS
SELECT * EXCEPT(rn)
FROM (
  SELECT
    *,
    ROW_NUMBER() OVER (PARTITION BY id ORDER BY scraped_at DESC) AS rn
  FROM `{source_ref}`
)
WHERE rn = 1
"""
    job = client.query(sql, location=location)
    job.result()
    print(f"[+] Ensured view {view_ref} (1 row per id)", file=sys.stderr)


def load_to_bigquery(
    rows: list[dict],
    project_id: str,
    dataset: str,
    table: str,
    location: str = DEFAULT_LOCATION,
) -> None:
    """Upsert rows ke BigQuery by article id without DML."""
    client = bigquery.Client(project=project_id, location=location)
    table_ref = f"{project_id}.{dataset}.{table}"
    staging_ref = f"{project_id}.{dataset}.staging_articles_{uuid.uuid4().hex}"
    replacement_ref = f"{project_id}.{dataset}.replacement_articles_{uuid.uuid4().hex}"

    ndjson_path = Path("_bq_load_tmp.ndjson")
    to_ndjson(rows, ndjson_path)

    job_config = bigquery.LoadJobConfig(
        schema=BQ_SCHEMA,
        source_format=bigquery.SourceFormat.NEWLINE_DELIMITED_JSON,
        write_disposition=bigquery.WriteDisposition.WRITE_TRUNCATE,
        ignore_unknown_values=True,
    )

    try:
        with ndjson_path.open("rb") as f:
            job = client.load_table_from_file(f, staging_ref, job_config=job_config)
        print(f"[*] Submitted staging load job {job.job_id} -> {staging_ref}",
              file=sys.stderr)
        job.result()

        if job.errors:
            print(f"[!] Job errors: {job.errors}", file=sys.stderr)
            raise RuntimeError("BigQuery load job had errors")

        _create_articles_table(client, replacement_ref)
        query_job_config = bigquery.QueryJobConfig(
            destination=replacement_ref,
            write_disposition=bigquery.WriteDisposition.WRITE_APPEND,
        )
        replace_job = client.query(
            _build_article_replacement_sql(table_ref, staging_ref),
            job_config=query_job_config,
        )
        print(f"[*] Submitted replacement SELECT job {replace_job.job_id} -> "
              f"{replacement_ref}", file=sys.stderr)
        replace_job.result()
        if replace_job.errors:
            print(f"[!] Replacement query errors: {replace_job.errors}", file=sys.stderr)
            raise RuntimeError("BigQuery replacement query had errors")

        copy_job_config = bigquery.CopyJobConfig(
            write_disposition=bigquery.WriteDisposition.WRITE_TRUNCATE
        )
        copy_job = client.copy_table(
            replacement_ref,
            table_ref,
            job_config=copy_job_config,
            location=location,
        )
        print(f"[*] Submitted overwrite copy job {copy_job.job_id} -> {table_ref}",
              file=sys.stderr)
        copy_job.result()
        if copy_job.errors:
            print(f"[!] Copy errors: {copy_job.errors}", file=sys.stderr)
            raise RuntimeError("BigQuery overwrite copy job had errors")

        # Jaminan view selalu ada setelah data ter-load. Sengaja dibiarkan
        # raise kalau gagal: view hilang = web buta, itu harus terlihat MERAH
        # di CI, bukan gagal diam-diam. Data sudah aman di-load (copy sukses)
        # dan re-run idempotent, jadi gagal di sini tidak merusak apa pun.
        _ensure_latest_view(client, project_id, dataset, table, location)

        final_table = client.get_table(table_ref)
        print(f"[+] Staged {job.output_rows} rows; target now has "
              f"{final_table.num_rows} deduped rows", file=sys.stderr)
    finally:
        client.delete_table(staging_ref, not_found_ok=True)
        client.delete_table(replacement_ref, not_found_ok=True)
        ndjson_path.unlink(missing_ok=True)


def main() -> int:
    _load_env_file(Path(__file__).parent / ".env")

    p = argparse.ArgumentParser(description="Load pipeline JSON ke BigQuery")
    p.add_argument("json_path", help="Path ke JSON output dari fetch_news.py")
    p.add_argument(
        "--project",
        default=os.getenv("GCP_PROJECT_ID"),
        help="GCP project ID (default: $GCP_PROJECT_ID)",
    )
    p.add_argument("--dataset", default=os.getenv("BQ_DATASET", DEFAULT_DATASET))
    p.add_argument("--table", default=os.getenv("BQ_TABLE", DEFAULT_TABLE))
    p.add_argument("--location", default=os.getenv("BQ_LOCATION", DEFAULT_LOCATION))
    args = p.parse_args()

    if not args.project:
        print("[!] GCP_PROJECT_ID belum di-set (env var atau --project flag)",
              file=sys.stderr)
        return 1

    json_path = Path(args.json_path)
    if not json_path.exists():
        print(f"[!] File tidak ada: {json_path}", file=sys.stderr)
        return 1

    rows = read_articles(json_path)
    if not rows:
        print(f"[!] Tidak ada artikel di {json_path}", file=sys.stderr)
        return 0

    print(f"[*] Loading {len(rows)} rows -> {args.project}.{args.dataset}.{args.table}",
          file=sys.stderr)
    load_to_bigquery(rows, args.project, args.dataset, args.table, args.location)
    print(f"[OK] Done. Query lewat view `{args.dataset}.articles_latest`.",
          file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
