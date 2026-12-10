"""Read-only: how many bytes a page costs on its way to storage and to the reading model (5 Dec 2026).

Product owner: "lets evaluate that as well how pages are sent to storage and to Google, which is
where the egress now is." Counts and sizes only; no file names, no customer data. Never writes.
"""
from __future__ import annotations

import io
import os
import random
import statistics

import psycopg
from psycopg.rows import dict_row

DAYS = 7


def show(conn, title: str, sql: str) -> None:
    print(f"\n===== {title}")
    try:
        with conn.transaction():
            conn.execute("SET TRANSACTION READ ONLY")
            conn.execute("SELECT set_config('app.platform_super_admin', 'true', true)")
            rows = conn.execute(sql).fetchall()
            for row in rows:
                print(" | ".join(f"{k}={v}" for k, v in row.items()))
            if not rows:
                print("(no rows)")
    except Exception as exc:  # noqa: BLE001 - one section failing must not hide the others
        print(f"not available: {type(exc).__name__}: {str(exc)[:300]}")


def database(conn) -> None:
    ist = "AT TIME ZONE 'Asia/Kolkata'"
    show(conn, "who am I", "SELECT current_user, (SELECT rolbypassrls FROM pg_roles WHERE rolname=current_user) AS bypass")

    show(conn, f"Audit Core: files received by day (IST), last {DAYS} days", f"""
        SELECT (b.created_at_utc {ist})::date AS day,
               COALESCE((SELECT 'bulk-' || lower(u.source) FROM auditcore.p2_bulk_files f
                         JOIN auditcore.p2_bulk_uploads u ON u.tenant_id = f.tenant_id AND u.bulk_id = f.bulk_id
                         WHERE f.tenant_id = b.tenant_id AND f.batch_id = b.batch_id LIMIT 1), 'app') AS source,
               CASE WHEN lower(coalesce(b.content_type,''))='application/pdf' THEN 'pdf'
                    WHEN lower(coalesce(b.content_type,'')) LIKE 'image/%' THEN 'image' ELSE 'other' END AS kind,
               count(*) AS files, sum(b.page_count) AS pages, round(sum(b.size_bytes)/1e6) AS mb,
               round(sum(b.size_bytes)/1e3/NULLIF(sum(b.page_count),0)) AS kb_per_page
        FROM auditcore.p2_upload_batches b
        WHERE b.created_at_utc > now() - interval '{DAYS} days' AND b.batch_status <> 'AWAITING_UPLOAD'
        GROUP BY 1, 2, 3 ORDER BY 1, 2, 3""")

    show(conn, f"Audit Core: files taken from Google Drive by day (IST), last {DAYS} days", f"""
        SELECT (taken_at_utc {ist})::date AS day, lane, count(*) AS files, round(sum(size_bytes)/1e6) AS mb
        FROM auditcore.p2_drive_files
        WHERE taken_at_utc > now() - interval '{DAYS} days'
        GROUP BY 1, 2 ORDER BY 1, 2""")

    show(conn, f"Audit Core: units handed to Document Intelligence by day (IST), last {DAYS} days", f"""
        SELECT (di_submitted_at_utc {ist})::date AS day, unit_kind, count(*) AS units,
               sum(COALESCE(cardinality(page_numbers), 1)) AS pages_inside
        FROM auditcore.p2_document_queue
        WHERE di_submitted_at_utc > now() - interval '{DAYS} days'
        GROUP BY 1, 2 ORDER BY 1, 2""")

    show(conn, f"Document Intelligence: documents stored by day (IST), last {DAYS} days", f"""
        SELECT (registered_at_utc {ist})::date AS day, coalesce(detected_mime_type, declared_mime_type, '-') AS mime,
               count(*) AS docs, sum(page_count) AS pages, round(sum(file_size_bytes)/1e6) AS mb,
               round(avg(file_size_bytes)/1e3) AS avg_kb,
               round((percentile_cont(0.5) WITHIN GROUP (ORDER BY file_size_bytes))::numeric/1e3) AS p50_kb,
               round((percentile_cont(0.9) WITHIN GROUP (ORDER BY file_size_bytes))::numeric/1e3) AS p90_kb,
               round(max(file_size_bytes)/1e3) AS max_kb
        FROM docintel.documents
        WHERE registered_at_utc > now() - interval '{DAYS} days' AND file_size_bytes IS NOT NULL
        GROUP BY 1, 2 ORDER BY 1, 2""")

    show(conn, f"Document Intelligence: size of one PDF page, last {DAYS} days (single-page PDFs)", f"""
        SELECT count(*) AS docs,
               round((percentile_cont(0.10) WITHIN GROUP (ORDER BY file_size_bytes))::numeric/1e3) AS p10_kb,
               round((percentile_cont(0.25) WITHIN GROUP (ORDER BY file_size_bytes))::numeric/1e3) AS p25_kb,
               round((percentile_cont(0.50) WITHIN GROUP (ORDER BY file_size_bytes))::numeric/1e3) AS p50_kb,
               round((percentile_cont(0.75) WITHIN GROUP (ORDER BY file_size_bytes))::numeric/1e3) AS p75_kb,
               round((percentile_cont(0.90) WITHIN GROUP (ORDER BY file_size_bytes))::numeric/1e3) AS p90_kb,
               round((percentile_cont(0.99) WITHIN GROUP (ORDER BY file_size_bytes))::numeric/1e3) AS p99_kb,
               round(sum(file_size_bytes) FILTER (WHERE file_size_bytes > 1000000)/1e6) AS mb_in_pages_over_1mb,
               round(sum(file_size_bytes) FILTER (WHERE file_size_bytes > 500000)/1e6) AS mb_in_pages_over_500kb,
               round(sum(file_size_bytes)/1e6) AS mb_all
        FROM docintel.documents
        WHERE registered_at_utc > now() - interval '{DAYS} days' AND file_size_bytes IS NOT NULL
          AND coalesce(detected_mime_type, declared_mime_type) = 'application/pdf' AND coalesce(page_count, 1) = 1""")

    show(conn, f"Document Intelligence: classification calls by day (IST), last {DAYS} days", f"""
        SELECT (j.created_at_utc {ist})::date AS day, j.job_status, count(*) AS jobs,
               sum(COALESCE((j.usage_metrics->>'provider_calls')::int, 0)) AS provider_calls,
               count(*) FILTER (WHERE j.usage_metrics IS NULL) AS jobs_without_a_call,
               sum(j.attempt_no) AS attempts,
               round(sum(d.file_size_bytes)/1e6) AS mb_of_their_documents,
               round(sum(d.file_size_bytes * COALESCE((j.usage_metrics->>'provider_calls')::int, 0))
                     FILTER (WHERE coalesce(d.page_count, 1) = 1
                             AND coalesce(d.detected_mime_type, d.declared_mime_type) = 'application/pdf')/1e6)
                 AS mb_sent_single_page_pdfs
        FROM docintel.document_capture_v2_classification_jobs j
        JOIN docintel.documents d ON d.tenant_id = j.tenant_id AND d.document_id = j.document_id
        WHERE j.created_at_utc > now() - interval '{DAYS} days'
        GROUP BY 1, 2 ORDER BY 1, 2""")

    show(conn, f"Document Intelligence: reading calls by day (IST), last {DAYS} days", f"""
        SELECT (i.started_at_utc {ist})::date AS day, i.capability, i.adapter_key, i.outcome, count(*) AS invocations,
               sum(COALESCE((i.usage_metrics->>'provider_calls')::int, (i.usage_metrics->>'api_calls')::int, 0)) AS provider_calls,
               round(sum(d.file_size_bytes)/1e6) AS mb_of_their_documents,
               round(sum(d.file_size_bytes * COALESCE((i.usage_metrics->>'provider_calls')::int, 0))/1e6) AS mb_sent,
               sum(d.page_count) AS pages
        FROM docintel.processor_invocations i
        JOIN docintel.processing_runs r ON r.tenant_id = i.tenant_id AND r.processing_run_id = i.processing_run_id
        JOIN docintel.documents d ON d.tenant_id = r.tenant_id AND d.document_id = r.document_id
        WHERE i.started_at_utc > now() - interval '{DAYS} days'
        GROUP BY 1, 2, 3, 4 ORDER BY 1, 2, 3, 4""")

    show(conn, f"Document Intelligence: how many times one document was read, last {DAYS} days", f"""
        WITH per AS (
            SELECT r.tenant_id, r.document_id, count(*) AS runs
            FROM docintel.processing_runs r
            WHERE r.started_at_utc > now() - interval '{DAYS} days' GROUP BY 1, 2)
        SELECT runs, count(*) AS documents FROM per GROUP BY 1 ORDER BY 1""")

    show(conn, f"Document Intelligence: reading calls with more than one provider call, last {DAYS} days", f"""
        SELECT COALESCE((i.usage_metrics->>'provider_calls')::int, 0) AS provider_calls, i.outcome, count(*) AS invocations,
               (array_agg(DISTINCT i.usage_metrics->>'finish_reason'))[1:4] AS finish_reasons
        FROM docintel.processor_invocations i
        WHERE i.started_at_utc > now() - interval '{DAYS} days' AND i.capability = 'VISION_EXTRACTION'
        GROUP BY 1, 2 ORDER BY 1, 2""")

    show(conn, f"Document Intelligence: stored artifacts by type, last {DAYS} days", f"""
        SELECT artifact_type, coalesce(mime_type, '-') AS mime, count(*) AS n, round(sum(file_size_bytes)/1e6) AS mb
        FROM docintel.document_artifacts
        WHERE created_at_utc > now() - interval '{DAYS} days'
        GROUP BY 1, 2 ORDER BY 4 DESC NULLS LAST""")


def sample_keys(conn, n: int) -> list[dict]:
    with conn.transaction():
        conn.execute("SET TRANSACTION READ ONLY")
        conn.execute("SELECT set_config('app.platform_super_admin', 'true', true)")
        return conn.execute("""
            SELECT q.page_object_key AS key, q.unit_kind,
                   COALESCE((SELECT 'bulk-' || lower(u.source) FROM auditcore.p2_bulk_files f
                             JOIN auditcore.p2_bulk_uploads u ON u.tenant_id = f.tenant_id AND u.bulk_id = f.bulk_id
                             WHERE f.tenant_id = b.tenant_id AND f.batch_id = b.batch_id LIMIT 1), 'app') AS source
            FROM auditcore.p2_document_queue q
            JOIN auditcore.p2_upload_batches b ON b.tenant_id = q.tenant_id AND b.batch_id = q.batch_id
            WHERE q.created_at_utc > now() - interval '3 days' AND q.unit_kind = 'PAGE'
              AND q.page_object_key LIKE '%%.pdf'
            ORDER BY random() LIMIT %s""", (n,)).fetchall()


def pct(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(p * len(ordered)))]


def storage_sample(conn) -> None:
    """What is inside a stored page: how many pictures, how big, and what the same picture would
    weigh with its long edge capped. Nothing is written anywhere; only numbers are printed."""
    print("\n===== storage sample: what a stored PDF page is made of (pages of the last 3 days)")
    try:
        import boto3
        from botocore.config import Config
        from PIL import Image
        from pypdf import PdfReader
    except Exception as exc:  # noqa: BLE001
        print(f"not available: {type(exc).__name__}: {exc}")
        return
    env = os.environ
    endpoint = env.get("S_ENDPOINT", "")
    if not endpoint or not env.get("S_BUCKET"):
        print("not available: storage settings were not resolved")
        return
    client = boto3.client("s3", endpoint_url=endpoint, aws_access_key_id=env["S_KEY"],
                          aws_secret_access_key=env["S_SECRET"], region_name=env.get("S_REGION") or "auto",
                          config=Config(connect_timeout=10, read_timeout=60, retries={"max_attempts": 2}))
    try:
        keys = sample_keys(conn, int(env.get("SAMPLE_PAGES", "120")))
    except Exception as exc:  # noqa: BLE001
        print(f"not available: {type(exc).__name__}: {str(exc)[:300]}")
        return
    random.shuffle(keys)
    rows = []
    failed = 0
    for item in keys:
        try:
            body = client.get_object(Bucket=env["S_BUCKET"], Key=item["key"])["Body"].read()
            page = PdfReader(io.BytesIO(body)).pages[0]
            resources = page.get("/Resources")
            resources = resources.get_object() if hasattr(resources, "get_object") else resources
            xobjects = (resources or {}).get("/XObject")
            xobjects = xobjects.get_object() if hasattr(xobjects, "get_object") else xobjects
            images = [x.get_object() for x in (xobjects or {}).values()]
            images = [x for x in images if x.get("/Subtype") == "/Image"]
            text_chars = len((page.extract_text() or "").strip())
            row = {"bytes": len(body), "images": len(images), "text_chars": text_chars, "source": item["source"],
                   "long_edge": 0, "image_bytes": 0, "filter": "-", "capped": {}}
            if len(images) == 1:
                image = images[0]
                raw = image._data  # the stream as stored, still compressed
                row["image_bytes"] = len(raw)
                row["filter"] = str(image.get("/Filter"))
                row["long_edge"] = max(int(image.get("/Width", 0)), int(image.get("/Height", 0)))
                try:
                    picture = Image.open(io.BytesIO(image.get_data()))
                    picture.load()
                except Exception:  # noqa: BLE001
                    picture = None
                if picture is not None:
                    for edge in (2048, 1536):
                        copy = picture.convert("RGB")
                        if max(copy.size) > edge:
                            copy.thumbnail((edge, edge), Image.LANCZOS)
                        out = io.BytesIO()
                        copy.save(out, format="JPEG", quality=85)
                        # never bigger than what is stored today: a small picture is kept as it is
                        row["capped"][edge] = min(len(out.getvalue()), len(raw))
            rows.append(row)
        except Exception:  # noqa: BLE001
            failed += 1
    print(f"pages looked at={len(rows)} could_not_be_read={failed}")
    if not rows:
        return
    for source in sorted({r["source"] for r in rows}) + ["all"]:
        part = [r for r in rows if source == "all" or r["source"] == source]
        sizes = [r["bytes"] / 1e3 for r in part]
        one = [r for r in part if r["images"] == 1]
        print(f"\n-- source={source}: pages={len(part)} total_mb={sum(sizes) / 1e3:.1f} "
              f"kb p10={pct(sizes, .1):.0f} p50={pct(sizes, .5):.0f} p90={pct(sizes, .9):.0f} max={max(sizes):.0f} "
              f"mean={statistics.mean(sizes):.0f}")
        print(f"   pictures on the page: none={sum(r['images'] == 0 for r in part)} one={len(one)} "
              f"several={sum(r['images'] > 1 for r in part)}; pages with typed text (over 50 characters)="
              f"{sum(r['text_chars'] > 50 for r in part)}")
        if not one:
            continue
        edges = [r["long_edge"] for r in one]
        filters: dict[str, int] = {}
        for r in one:
            filters[r["filter"]] = filters.get(r["filter"], 0) + 1
        print(f"   one-picture pages: picture is {sum(r['image_bytes'] for r in one) / max(1, sum(r['bytes'] for r in one)):.0%} "
              f"of the page's bytes; long edge px p10={pct(edges, .1):.0f} p50={pct(edges, .5):.0f} "
              f"p90={pct(edges, .9):.0f} max={max(edges)}; kinds={filters}")
        for low, high in ((0, 1536), (1536, 2048), (2048, 3072), (3072, 4096), (4096, 99999)):
            band = [r for r in one if low < r["long_edge"] <= high]
            if band:
                print(f"   long edge {low}-{high}px: pages={len(band)} mb={sum(r['bytes'] for r in band) / 1e6:.1f} "
                      f"mean_kb={statistics.mean(r['bytes'] for r in band) / 1e3:.0f}")
        measured = [r for r in one if r["capped"]]
        if measured:
            now = sum(r["image_bytes"] for r in measured)
            for edge in (2048, 1536):
                after = sum(r["capped"].get(edge, r["image_bytes"]) for r in measured)
                print(f"   if the picture's long edge were capped at {edge}px (JPEG 85): {now / 1e6:.1f} MB -> "
                      f"{after / 1e6:.1f} MB ({1 - after / now:.0%} less) over {len(measured)} pages")


def refused(conn) -> None:
    """How often the reading model refuses a request (the page has been sent by then), by day."""
    ist = "AT TIME ZONE 'Asia/Kolkata'"
    show(conn, "reading calls by day (IST), outcome and error, last 14 days", f"""
        SELECT (i.started_at_utc {ist})::date AS day, i.capability, i.outcome, coalesce(i.error_code, '-') AS error,
               coalesce(i.usage_metrics->>'service_tier', '-') AS tier, count(*) AS n,
               round(sum(d.file_size_bytes)/1e6) AS mb_of_their_documents
        FROM docintel.processor_invocations i
        JOIN docintel.processing_runs r ON r.tenant_id = i.tenant_id AND r.processing_run_id = i.processing_run_id
        JOIN docintel.documents d ON d.tenant_id = r.tenant_id AND d.document_id = r.document_id
        WHERE i.started_at_utc > now() - interval '14 days' AND i.capability = 'VISION_EXTRACTION'
        GROUP BY 1, 2, 3, 4, 5 ORDER BY 1, 2, 3, 4, 5""")
    show(conn, "reading runs by hour of day (IST), last 4 days: answered and refused", f"""
        SELECT extract(hour FROM r.started_at_utc {ist})::int AS hour_ist,
               count(*) FILTER (WHERE r.run_status = 'COMPLETED') AS completed,
               count(*) FILTER (WHERE r.run_status = 'FAILED' AND r.error_code = 'DOCUMENT_AI_UNAVAILABLE') AS unavailable,
               count(*) FILTER (WHERE r.run_status = 'FAILED' AND r.error_code <> 'DOCUMENT_AI_UNAVAILABLE') AS failed_other
        FROM docintel.processing_runs r
        WHERE r.started_at_utc > now() - interval '4 days'
        GROUP BY 1 ORDER BY 1""")
    show(conn, "classification jobs by day (IST), status and error, last 14 days", f"""
        SELECT (created_at_utc {ist})::date AS day, job_status, coalesce(error_code, '-') AS error,
               coalesce(usage_metrics->>'service_tier', '-') AS tier, count(*) AS jobs, sum(attempt_no) AS attempts
        FROM docintel.document_capture_v2_classification_jobs
        WHERE created_at_utc > now() - interval '14 days'
        GROUP BY 1, 2, 3, 4 ORDER BY 1, 2, 3, 4""")
    show(conn, "documents by day stored (IST) and where their reading ended, last 14 days", f"""
        SELECT (registered_at_utc {ist})::date AS day, processing_status, coalesce(processing_failure_code, '-') AS failure,
               count(*) AS documents
        FROM docintel.documents
        WHERE registered_at_utc > now() - interval '14 days'
        GROUP BY 1, 2, 3 ORDER BY 1, 2, 3""")
    show(conn, "Audit Core pages by day (IST) and where they ended, last 14 days", f"""
        SELECT (created_at_utc {ist})::date AS day, unit_kind, queue_status, count(*) AS units,
               round(avg(attempt_count), 2) AS mean_attempts
        FROM auditcore.p2_document_queue
        WHERE created_at_utc > now() - interval '14 days'
        GROUP BY 1, 2, 3 ORDER BY 1, 2, 3""")


def flex_timing(conn) -> None:
    """9 Dec 2026: before a second Flex try is added. How long a refused Flex reading takes to be
    refused, how late after receipt it ends, and how the attempts after it went."""
    base = """
        FROM docintel.processing_jobs j
        JOIN docintel.document_capture_v2_uploads u ON u.tenant_id = j.tenant_id AND u.document_id = j.document_id
        WHERE j.created_at_utc > now() - interval '14 days' AND u.gemini_tier = 'FLEX'
          AND j.job_type IN ('INITIAL', 'V2_FAST_RETRY')"""
    show(conn, "reading jobs of Flex uploads, 14 days: by kind, attempt, end and error; seconds the attempt took; minutes after receipt it ended", f"""
        SELECT j.job_type, j.attempt_no, j.job_status, coalesce(j.error_code, '-') AS error, count(*) AS jobs,
               round(percentile_cont(0.5) WITHIN GROUP (ORDER BY extract(epoch FROM j.completed_at_utc - j.started_at_utc))) AS took_s_p50,
               round(percentile_cont(0.9) WITHIN GROUP (ORDER BY extract(epoch FROM j.completed_at_utc - j.started_at_utc))) AS took_s_p90,
               round(max(extract(epoch FROM j.completed_at_utc - j.started_at_utc))) AS took_s_max,
               round(percentile_cont(0.5) WITHIN GROUP (ORDER BY extract(epoch FROM j.completed_at_utc - u.created_at_utc) / 60)::numeric, 1) AS end_min_p50,
               round(percentile_cont(0.9) WITHIN GROUP (ORDER BY extract(epoch FROM j.completed_at_utc - u.created_at_utc) / 60)::numeric, 1) AS end_min_p90,
               round(max(extract(epoch FROM j.completed_at_utc - u.created_at_utc) / 60)::numeric, 1) AS end_min_max
        {base}
        GROUP BY 1, 2, 3, 4 ORDER BY 1, 2, 3, 4""")
    show(conn, "refused first readings (Flex): how many ended later than 5, 10, 15 minutes after receipt", f"""
        SELECT count(*) AS refused,
               count(*) FILTER (WHERE j.completed_at_utc - u.created_at_utc > interval '5 minutes') AS after_5,
               count(*) FILTER (WHERE j.completed_at_utc - u.created_at_utc > interval '10 minutes') AS after_10,
               count(*) FILTER (WHERE j.completed_at_utc - u.created_at_utc > interval '15 minutes') AS after_15,
               count(*) FILTER (WHERE j.completed_at_utc - j.started_at_utc > interval '60 seconds') AS took_over_60s
        {base} AND j.job_type = 'INITIAL' AND j.job_status = 'FAILED' AND j.error_code = 'DOCUMENT_AI_UNAVAILABLE'""")
    show(conn, "the same by day (IST)", f"""
        SELECT (j.created_at_utc AT TIME ZONE 'Asia/Kolkata')::date AS day,
               count(*) FILTER (WHERE j.job_type = 'INITIAL') AS first_readings,
               count(*) FILTER (WHERE j.job_type = 'INITIAL' AND j.error_code = 'DOCUMENT_AI_UNAVAILABLE') AS first_refused,
               count(*) FILTER (WHERE j.job_type = 'V2_FAST_RETRY' AND j.attempt_no = 2) AS second_tries,
               count(*) FILTER (WHERE j.job_type = 'V2_FAST_RETRY' AND j.attempt_no = 2 AND j.job_status = 'COMPLETED') AS second_read,
               count(*) FILTER (WHERE j.job_type = 'V2_FAST_RETRY' AND j.attempt_no >= 3) AS third_tries,
               count(*) FILTER (WHERE j.job_type = 'V2_FAST_RETRY' AND j.attempt_no >= 3 AND j.job_status = 'COMPLETED') AS third_read
        {base}
        GROUP BY 1 ORDER BY 1""")
    show(conn, "classification of Flex uploads, 14 days: attempts used and how it ended", """
        SELECT c.job_status, c.attempt_no, coalesce(c.error_code, '-') AS error,
               coalesce(c.usage_metrics->>'service_tier', '-') AS tier_of_last_call, count(*) AS jobs
        FROM docintel.document_capture_v2_classification_jobs c
        JOIN docintel.document_capture_v2_uploads u ON u.tenant_id = c.tenant_id AND u.document_id = c.document_id
        WHERE c.created_at_utc > now() - interval '14 days' AND u.gemini_tier = 'FLEX'
        GROUP BY 1, 2, 3, 4 ORDER BY 1, 2, 3, 4""")
    show(conn, "Flex reading calls refused: seconds from call to refusal", """
        SELECT count(*) AS refused,
               round(percentile_cont(0.5) WITHIN GROUP (ORDER BY extract(epoch FROM i.completed_at_utc - i.started_at_utc))) AS s_p50,
               round(percentile_cont(0.9) WITHIN GROUP (ORDER BY extract(epoch FROM i.completed_at_utc - i.started_at_utc))) AS s_p90,
               round(percentile_cont(0.99) WITHIN GROUP (ORDER BY extract(epoch FROM i.completed_at_utc - i.started_at_utc))) AS s_p99,
               round(max(extract(epoch FROM i.completed_at_utc - i.started_at_utc))) AS s_max
        FROM docintel.processor_invocations i
        WHERE i.started_at_utc > now() - interval '14 days' AND i.capability = 'VISION_EXTRACTION'
          AND i.outcome <> 'SUCCESS' AND i.error_detail IS NOT NULL""")
    show(conn, "reading calls by outcome (to read the row above)", """
        SELECT i.outcome, coalesce(i.usage_metrics->>'service_tier', '-') AS tier, count(*) AS n
        FROM docintel.processor_invocations i
        WHERE i.started_at_utc > now() - interval '14 days' AND i.capability = 'VISION_EXTRACTION'
        GROUP BY 1, 2 ORDER BY 1, 2""")


def since_tonight(conn) -> None:  # run again 10 Dec 12:20 IST
    """After the deploys of 9 Dec 2026 (DI 15:57 UTC): which tier each reading attempt asked,
    and how it ended."""
    show(conn, "reading attempts since 9 Dec 15:57 UTC: kind, attempt, tier of the call, how it ended", """
        SELECT j.job_type, j.attempt_no, coalesce(i.usage_metrics->>'service_tier', '(refused: none kept)') AS tier,
               i.outcome, count(*) AS calls
        FROM docintel.processing_jobs j
        JOIN docintel.processing_runs r ON r.tenant_id = j.tenant_id AND r.processing_job_id = j.processing_job_id
        JOIN docintel.processor_invocations i ON i.tenant_id = r.tenant_id AND i.processing_run_id = r.processing_run_id
        WHERE j.created_at_utc > timestamptz '2026-12-09 15:57:00+00' AND i.capability = 'VISION_EXTRACTION'
          AND j.job_type IN ('INITIAL', 'V2_FAST_RETRY')
        GROUP BY 1, 2, 3, 4 ORDER BY 1, 2, 3, 4""")
    show(conn, "documents first refused since then: where each stands", """
        SELECT j2.attempt_no AS next_attempt, j2.job_status, coalesce(j2.error_code, '-') AS error,
               count(*) AS documents
        FROM docintel.processing_jobs j
        LEFT JOIN docintel.processing_jobs j2
          ON j2.tenant_id = j.tenant_id AND j2.document_id = j.document_id AND j2.job_type = 'V2_FAST_RETRY'
         AND j2.attempt_no = j.attempt_no + 1
        WHERE j.created_at_utc > timestamptz '2026-12-09 15:57:00+00' AND j.job_type = 'INITIAL'
          AND j.job_status = 'FAILED' AND j.error_code = 'DOCUMENT_AI_UNAVAILABLE'
        GROUP BY 1, 2, 3 ORDER BY 1, 2, 3""")


def price(conn) -> None:
    """What one answered call costs on each tier (the cost Document Intelligence recorded)."""
    show(conn, "reading: recorded cost of an answered call by tier, last 7 days", """
        SELECT coalesce(i.usage_metrics->>'service_tier', '-') AS tier, count(*) AS calls,
               round(avg((i.usage_metrics->>'cost_usd')::numeric), 6) AS mean_usd,
               round(sum((i.usage_metrics->>'cost_usd')::numeric), 2) AS total_usd,
               round(avg((i.usage_metrics->>'prompt_tokens')::numeric)) AS mean_in_tokens,
               round(avg(coalesce((i.usage_metrics->>'response_tokens')::numeric, 0)
                         + coalesce((i.usage_metrics->>'thinking_tokens')::numeric, 0))) AS mean_out_tokens
        FROM docintel.processor_invocations i
        WHERE i.started_at_utc > now() - interval '7 days' AND i.capability = 'VISION_EXTRACTION'
          AND i.outcome = 'SUCCESS' AND i.usage_metrics ? 'cost_usd'
        GROUP BY 1 ORDER BY 1""")
    show(conn, "classification: recorded cost of an answered call by tier, last 7 days", """
        SELECT coalesce(usage_metrics->>'service_tier', '-') AS tier, count(*) AS jobs,
               round(avg((usage_metrics->>'cost_usd')::numeric), 6) AS mean_usd,
               round(sum((usage_metrics->>'cost_usd')::numeric), 2) AS total_usd,
               round(avg((usage_metrics->>'prompt_tokens')::numeric)) AS mean_in_tokens
        FROM docintel.document_capture_v2_classification_jobs
        WHERE created_at_utc > now() - interval '7 days' AND usage_metrics ? 'cost_usd'
        GROUP BY 1 ORDER BY 1""")
    show(conn, "keys kept in a reading call's usage (one recent row)", """
        SELECT (SELECT string_agg(k, ',') FROM jsonb_object_keys(i.usage_metrics) k) AS keys
        FROM docintel.processor_invocations i
        WHERE i.started_at_utc > now() - interval '2 days' AND i.outcome = 'SUCCESS' AND i.usage_metrics IS NOT NULL
        LIMIT 1""")


def standard_price(conn) -> None:
    """Which readings are paid at the Standard price, and why (run type, the upload's own tier)."""
    ist = "AT TIME ZONE 'Asia/Kolkata'"
    show(conn, "answered readings by tier, run type and the upload's tier, last 7 days", """
        SELECT coalesce(i.usage_metrics->>'service_tier', '-') AS paid_tier, r.run_type,
               coalesce(u.gemini_tier, '(not a capture upload)') AS upload_tier,
               coalesce(u.classification_mode, '-') AS mode, count(*) AS readings,
               round(sum((i.usage_metrics->>'cost_usd')::numeric), 2) AS usd,
               round(avg((i.usage_metrics->>'cost_usd')::numeric), 5) AS mean_usd
        FROM docintel.processor_invocations i
        JOIN docintel.processing_runs r ON r.tenant_id = i.tenant_id AND r.processing_run_id = i.processing_run_id
        LEFT JOIN docintel.document_capture_v2_uploads u ON u.tenant_id = r.tenant_id AND u.document_id = r.document_id
        WHERE i.started_at_utc > now() - interval '7 days' AND i.capability = 'VISION_EXTRACTION'
          AND i.outcome = 'SUCCESS'
        GROUP BY 1, 2, 3, 4 ORDER BY 6 DESC NULLS LAST""")
    show(conn, f"Standard-price readings by day (IST): after a refusal on that document, or not", f"""
        SELECT (i.started_at_utc {ist})::date AS day, r.run_type,
               EXISTS (SELECT 1 FROM docintel.processing_runs p WHERE p.tenant_id = r.tenant_id
                         AND p.document_id = r.document_id AND p.run_status = 'FAILED'
                         AND p.error_code = 'DOCUMENT_AI_UNAVAILABLE' AND p.started_at_utc < r.started_at_utc)
                 AS after_a_refusal,
               count(*) AS readings, round(sum((i.usage_metrics->>'cost_usd')::numeric), 2) AS usd
        FROM docintel.processor_invocations i
        JOIN docintel.processing_runs r ON r.tenant_id = i.tenant_id AND r.processing_run_id = i.processing_run_id
        WHERE i.started_at_utc > now() - interval '7 days' AND i.capability = 'VISION_EXTRACTION'
          AND i.outcome = 'SUCCESS' AND i.usage_metrics->>'service_tier' = 'STANDARD'
        GROUP BY 1, 2, 3 ORDER BY 1, 2, 3""")
    show(conn, "uploads by the tier they asked for, last 7 days", """
        SELECT coalesce(gemini_tier, '-') AS upload_tier, coalesce(classification_mode, '-') AS mode, count(*) AS uploads
        FROM docintel.document_capture_v2_uploads
        WHERE created_at_utc > now() - interval '7 days' GROUP BY 1, 2 ORDER BY 3 DESC""")


def reading_bill(conn) -> None:
    """Where the reading model's bill goes: by day, by kind of document, and by what the tokens
    are (what is sent, what is answered, what is thought). Numbers and document type keys only."""
    ist = "AT TIME ZONE 'Asia/Kolkata'"
    cost = "(i.usage_metrics->>'cost_usd')::numeric"

    def tok(name: str) -> str:
        return f"coalesce((i.usage_metrics->>'{name}')::numeric, 0)"

    show(conn, "reading: recorded cost by day (IST), last 10 days", f"""
        SELECT (i.started_at_utc {ist})::date AS day, count(*) AS readings, round(sum({cost}), 2) AS usd,
               count(*) FILTER (WHERE i.usage_metrics->>'service_tier' = 'STANDARD') AS at_standard,
               round(sum({cost}) FILTER (WHERE i.usage_metrics->>'service_tier' = 'STANDARD'), 2) AS usd_standard
        FROM docintel.processor_invocations i
        WHERE i.started_at_utc > now() - interval '10 days' AND i.capability = 'VISION_EXTRACTION'
          AND i.outcome = 'SUCCESS' AND i.usage_metrics ? 'cost_usd'
        GROUP BY 1 ORDER BY 1""")
    show(conn, "classification: recorded cost by day (IST), last 10 days", f"""
        SELECT (created_at_utc {ist})::date AS day, count(*) AS jobs,
               round(sum((usage_metrics->>'cost_usd')::numeric), 2) AS usd
        FROM docintel.document_capture_v2_classification_jobs
        WHERE created_at_utc > now() - interval '10 days' AND usage_metrics ? 'cost_usd'
        GROUP BY 1 ORDER BY 1""")
    show(conn, "reading: what the tokens are, last 7 days (all tiers)", f"""
        SELECT count(*) AS readings, round(sum({cost}), 2) AS usd,
               round(avg({tok('prompt_tokens')})) AS mean_sent, round(avg({tok('response_tokens')})) AS mean_answer,
               round(avg({tok('thoughts_tokens')})) AS mean_thought,
               round(avg({tok('billed_output_tokens')})) AS mean_billed_output,
               round(100 * sum({tok('prompt_tokens')} * coalesce((i.usage_metrics->>'price_input_per_mtok')::numeric, 0))
                     / NULLIF(sum({tok('prompt_tokens')} * coalesce((i.usage_metrics->>'price_input_per_mtok')::numeric, 0)
                                  + {tok('billed_output_tokens')} * coalesce((i.usage_metrics->>'price_output_per_mtok')::numeric, 0)), 0))
                 AS pct_of_cost_sent,
               round(100 * sum({tok('thoughts_tokens')}) / NULLIF(sum({tok('billed_output_tokens')}), 0)) AS pct_of_output_thought
        FROM docintel.processor_invocations i
        WHERE i.started_at_utc > now() - interval '7 days' AND i.capability = 'VISION_EXTRACTION'
          AND i.outcome = 'SUCCESS' AND i.usage_metrics ? 'cost_usd'""")
    show(conn, "reading: by kind of document, last 7 days (most costly first)", f"""
        SELECT coalesce(dt.document_type_key, '-') AS document_type, count(*) AS readings,
               round(sum({cost}), 2) AS usd, round(avg({cost}), 5) AS mean_usd,
               round(avg({tok('prompt_tokens')})) AS mean_sent, round(avg({tok('response_tokens')})) AS mean_answer,
               round(avg({tok('thoughts_tokens')})) AS mean_thought,
               count(DISTINCT r.document_id) AS documents
        FROM docintel.processor_invocations i
        JOIN docintel.processing_runs r ON r.tenant_id = i.tenant_id AND r.processing_run_id = i.processing_run_id
        JOIN docintel.documents d ON d.tenant_id = r.tenant_id AND d.document_id = r.document_id
        LEFT JOIN docintel.document_types dt ON dt.document_type_id = d.document_type_id
        WHERE i.started_at_utc > now() - interval '7 days' AND i.capability = 'VISION_EXTRACTION'
          AND i.outcome = 'SUCCESS' AND i.usage_metrics ? 'cost_usd'
        GROUP BY 1 ORDER BY 3 DESC NULLS LAST LIMIT 30""")
    show(conn, "reading: by run type and tier, last 7 days", f"""
        SELECT r.run_type, coalesce(i.usage_metrics->>'service_tier', '-') AS tier, count(*) AS readings,
               round(sum({cost}), 2) AS usd, count(DISTINCT r.document_id) AS documents
        FROM docintel.processor_invocations i
        JOIN docintel.processing_runs r ON r.tenant_id = i.tenant_id AND r.processing_run_id = i.processing_run_id
        WHERE i.started_at_utc > now() - interval '7 days' AND i.capability = 'VISION_EXTRACTION'
          AND i.outcome = 'SUCCESS' AND i.usage_metrics ? 'cost_usd'
        GROUP BY 1, 2 ORDER BY 4 DESC NULLS LAST""")
    show(conn, "documents read more than once in the last 7 days", """
        WITH per AS (
            SELECT r.tenant_id, r.document_id, count(*) AS readings,
                   sum((i.usage_metrics->>'cost_usd')::numeric) AS usd
            FROM docintel.processor_invocations i
            JOIN docintel.processing_runs r ON r.tenant_id = i.tenant_id AND r.processing_run_id = i.processing_run_id
            WHERE i.started_at_utc > now() - interval '7 days' AND i.capability = 'VISION_EXTRACTION'
              AND i.outcome = 'SUCCESS' AND i.usage_metrics ? 'cost_usd'
            GROUP BY 1, 2)
        SELECT least(readings, 5) AS times_read, count(*) AS documents, round(sum(usd), 2) AS usd
        FROM per GROUP BY 1 ORDER BY 1""")
    show(conn, "pages read on their own and then merged into a document that is read again, last 7 days", """
        SELECT q.unit_kind, q.queue_status, count(*) AS units,
               count(*) FILTER (WHERE q.di_document_id IS NOT NULL) AS sent_to_reading
        FROM auditcore.p2_document_queue q
        WHERE q.created_at_utc > now() - interval '7 days'
        GROUP BY 1, 2 ORDER BY 1, 3 DESC""")


def main() -> None:
    url = os.environ["DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
    with psycopg.connect(url, row_factory=dict_row, autocommit=True) as conn:
        since_tonight(conn)  # 10 Dec noon: after the first office hour


if __name__ == "__main__":
    main()
# 10 Dec 16:00 IST
