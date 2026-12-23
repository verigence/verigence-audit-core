import asyncio
import os
import threading
from contextlib import asynccontextmanager

import anyio.to_thread
from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.gzip import DEFAULT_EXCLUDED_CONTENT_TYPES, GZipMiddleware

from audit_core import mahindra_masters, memory_release, role_mappings, system_switch
from audit_core.activity_settings import admin_router as activity_settings_admin_router
from audit_core.config import load_settings
from audit_core.contract_guards import install_contract_guards
from audit_core.daily_duties_api import admin_router as daily_duties_admin_router
from audit_core.daily_duties_api import router as daily_duties_router
from audit_core.daily_operations_api import router as daily_operations_router
from audit_core.data_archive_api import router as data_archive_router
from audit_core.dealers import router as dealer_router
from audit_core.dependencies import get_engine
from audit_core.di_project_master_proxy import router as di_project_master_proxy_router
from audit_core.errors import install_error_handlers
from audit_core.feedback import router as feedback_router
from audit_core.hr_employment_api import router as people_employment_router
from audit_core.hr_work_context import router as hr_work_context_router
from audit_core.insurance_tradein import router as insurance_tradein_router
from audit_core.job_schedule_api import router as job_schedule_router
from audit_core.journey_housekeeping import router as journey_housekeeping_router
from audit_core.journeys import router as journey_router
from audit_core.logging_config import configure_logging
from audit_core.mahindra_dealer_policy_scope import install_dealer_policy_scope
from audit_core.mahindra_native_effective_date import install_native_effective_date
from audit_core.mahindra_native_workbooks import install_native_workbook_parser
from audit_core.mahindra_upload_state import router as mahindra_upload_state_router
from audit_core.night_control import enforce_night_control
from audit_core.observability import install_observability
from audit_core.oem_price_masters import router as oem_price_masters_router
from audit_core.onboarding_imports import router as onboarding_router
from audit_core.otel import configure_otlp, install_correlation_propagation
from audit_core.outlet_geocoding import router as outlet_geocoding_router
from audit_core.payments_finance import router as payments_finance_router
from audit_core.platform_health import run_heartbeat_loop
from audit_core.project_activation import router as project_activation_router
from audit_core.project_master_admin import router as project_master_admin_router
from audit_core.project_master_forms import router as project_master_form_router
from audit_core.project_master_imports import router as project_master_import_router
from audit_core.project_masters import router as project_master_router
from audit_core.project_provisioning import router as project_provisioning_router
from audit_core.project_reference_data import router as project_reference_data_router
from audit_core.projects import router as project_router
from audit_core.readiness import router as readiness_router
from audit_core.role_mapping_policy import install_role_mapping_policy
from audit_core.runtime_warmup import warm_runtime_dependencies
from audit_core.sevasutra_feed import router as sevasutra_feed_router
from audit_core.sevasutra_instances import router as sevasutra_instances_router
from audit_core.system_health_ai_cost import router as system_health_ai_cost_router
from audit_core.system_health_api import router as system_health_router
from audit_core.system_health_cloud import router as system_health_cloud_router
from audit_core.system_health_trends import router as system_health_trends_router
from audit_core.task_manager_api import admin_router as task_manager_admin_router
from audit_core.task_manager_api import me_router as task_manager_me_router
from audit_core.task_manager_api import router as task_manager_router
from audit_core.tasks_api import router as task_router
from audit_core.uc02_project_admin_stabilization import (
    router as uc02_project_admin_stabilization_router,
)
from audit_core.uc03_audit_flags import router as uc03_audit_router
from audit_core.uc03_authorized_work_items import router as uc03_work_items_router
from audit_core.uc03_backfill_document_sync_producers import (
    router as uc03_backfill_router,
)
from audit_core.uc03_booking_capture import router as uc03_booking_capture_router
from audit_core.uc03_booking_commands import router as uc03_booking_router
from audit_core.uc03_booking_evidence import router as uc03_booking_evidence_router
from audit_core.uc03_booking_integrations import (
    router as uc03_booking_integrations_router,
)
from audit_core.uc03_compliance_report import router as uc03_compliance_report_router
from audit_core.uc03_create_booking import router as uc03_create_booking_router
from audit_core.uc03_customer_mobile_pii import install_uc03_customer_mobile_pii
from audit_core.uc03_daily_ops_flags import router as uc03_daily_ops_flags_router
from audit_core.uc03_declarative_rule_authoring import (
    router as uc03_declarative_rule_authoring_router,
)
from audit_core.uc03_delivery_capture_v2 import (
    router as uc03_delivery_capture_v2_router,
)
from audit_core.uc03_delivery_commands import router as uc03_delivery_router
from audit_core.uc03_delivery_documents import router as uc03_delivery_documents_router
from audit_core.uc03_delivery_vehicle_photos import (
    router as uc03_delivery_vehicle_photos_router,
)
from audit_core.uc03_discount_variance import router as uc03_discount_variance_router
from audit_core.uc03_document_assessments import (
    router as uc03_document_assessments_router,
)
from audit_core.uc03_document_capture_v2 import (
    router as uc03_document_capture_v2_router,
)
from audit_core.uc03_document_capture_v2_rules import (
    install_uc03_v2_capture_business_rules,
)
from audit_core.uc03_document_field_corrections import (
    router as uc03_document_field_corrections_router,
)
from audit_core.uc03_document_review_v2 import router as uc03_document_review_v2_router
from audit_core.uc03_document_sync_recovery import (
    DEFAULT_SWEEP_INTERVAL_SECONDS as DOCUMENT_SYNC_SWEEP_INTERVAL_SECONDS,
)
from audit_core.uc03_document_sync_recovery import (
    run_document_sync_recovery_loop,
)
from audit_core.uc03_duplicate_bookings_report import (
    router as uc03_duplicate_bookings_report_router,
)
from audit_core.uc03_fast_work_items import router as uc03_fast_work_items_router
from audit_core.uc03_identity_business_date import install_uc03_identity_business_date
from audit_core.uc03_identity_business_date import (
    router as uc03_identity_business_date_router,
)
from audit_core.uc03_journey_overview_projection import (
    router as uc03_journey_overview_projection_router,
)
from audit_core.uc03_journey_review import router as uc03_journey_review_router
from audit_core.uc03_journey_search import router as uc03_journey_search_router
from audit_core.uc03_masters_overview import router as uc03_masters_overview_router
from audit_core.uc03_model_resolution import router as uc03_model_resolution_router
from audit_core.uc03_model_selection_corrections import (
    router as uc03_model_selection_corrections_router,
)
from audit_core.uc03_nightly_reprocessing_reports import (
    router as uc03_nightly_reprocessing_reports_router,
)
from audit_core.uc03_not_mandatory_claims import (
    router as uc03_not_mandatory_claims_router,
)
from audit_core.uc03_observation_severity import (
    router as uc03_observation_severity_router,
)
from audit_core.uc03_p2_access_locations import (
    admin_router as uc03_p2_access_locations_admin_router,
)
from audit_core.uc03_p2_access_locations import (
    router as uc03_p2_access_locations_router,
)
from audit_core.uc03_p2_api import router as uc03_p2_router
from audit_core.uc03_p2_bank_register import router as uc03_p2_bank_register_router
from audit_core.uc03_p2_bank_statements import router as uc03_p2_bank_statements_router
from audit_core.uc03_p2_bulk_upload import router as uc03_p2_bulk_upload_router
from audit_core.uc03_p2_daily_report import router as uc03_p2_daily_report_router
from audit_core.uc03_p2_deal_actions import router as uc03_p2_deal_router
from audit_core.uc03_p2_dms_dumps import router as uc03_p2_dms_dumps_router
from audit_core.uc03_p2_dms_intimations import router as uc03_p2_dms_intimations_router
from audit_core.uc03_p2_dms_outlet_report import (
    router as uc03_p2_dms_outlet_report_router,
)
from audit_core.uc03_p2_dms_reports import router as uc03_p2_dms_reports_router
from audit_core.uc03_p2_documents import router as uc03_p2_documents_router
from audit_core.uc03_p2_drive_intake import router as uc03_p2_drive_intake_router
from audit_core.uc03_p2_gate_pass import router as uc03_p2_gate_pass_router
from audit_core.uc03_p2_insights import router as uc03_p2_insights_router
from audit_core.uc03_p2_insurance_dumps import router as uc03_p2_insurance_dumps_router
from audit_core.uc03_p2_journey360_api import router as uc03_p2_journey360_router
from audit_core.uc03_p2_journey_delete import router as uc03_p2_journey_delete_router
from audit_core.uc03_p2_journey_export import router as uc03_p2_journey_export_router
from audit_core.uc03_p2_live import router as uc03_p2_live_router
from audit_core.uc03_p2_location_checks import (
    admin_router as uc03_p2_location_checks_admin_router,
)
from audit_core.uc03_p2_location_checks import (
    router as uc03_p2_location_checks_router,
)
from audit_core.uc03_p2_location_tracking import (
    router as uc03_p2_location_tracking_router,
)
from audit_core.uc03_p2_missing_documents import (
    router as uc03_p2_missing_documents_router,
)
from audit_core.uc03_p2_my_work import router as uc03_p2_my_work_router
from audit_core.uc03_p2_notifications import router as uc03_p2_notifications_router
from audit_core.uc03_p2_performance import admin_router as performance_settings_router
from audit_core.uc03_p2_performance import router as uc03_p2_performance_router
from audit_core.uc03_p2_principal_insights import (
    router as uc03_p2_principal_insights_router,
)
from audit_core.uc03_p2_project_tracker import router as uc03_p2_project_tracker_router
from audit_core.uc03_p2_resplit import router as uc03_p2_resplit_router
from audit_core.uc03_p2_reviewer import router as uc03_p2_reviewer_router
from audit_core.uc03_p2_scheme_dumps import router as uc03_p2_scheme_dumps_router
from audit_core.uc03_p2_tenant_alerts import router as uc03_p2_tenant_alerts_router
from audit_core.uc03_p2_upload_pause import (
    admin_router as uc03_p2_upload_pause_admin_router,
)
from audit_core.uc03_p2_upload_pause import router as uc03_p2_upload_pause_router
from audit_core.uc03_p2_vehicle_photos import router as uc03_p2_vehicle_photos_router
from audit_core.uc03_pc_booking_documents import (
    router as uc03_pc_booking_documents_router,
)
from audit_core.uc03_pc_verification import router as uc03_pc_verification_router
from audit_core.uc03_project_context import router as uc03_project_context_router
from audit_core.uc03_review_queue import router as uc03_review_queue_router
from audit_core.uc03_review_value_normalization import (
    install_uc03_review_value_normalization,
)
from audit_core.uc03_reviewer_closure import router as uc03_reviewer_closure_router
from audit_core.uc03_rule_registry import router as uc03_rule_registry_router
from audit_core.uc03_rule_status_report import router as uc03_rule_status_report_router
from audit_core.uc03_run_all_rules import router as uc03_run_all_rules_router
from audit_core.uc03_sku_attention import router as uc03_sku_attention_router
from audit_core.uc03_sku_standard import router as uc03_sku_standard_router
from audit_core.uc03_task_switches import router as uc03_task_switches_router
from audit_core.uc03_tl_scope_alignment import install_tl_scope_alignment
from audit_core.uc03_tl_supervisory import router as uc03_tl_supervisory_router
from audit_core.uc03_unified_document_capture import (
    router as uc03_unified_document_capture_router,
)
from audit_core.uc03_verified_bookings import router as uc03_verified_bookings_router
from audit_core.uc03_work_item_enrichment import (
    router as uc03_work_item_enrichment_router,
)
from audit_core.user_project_history import router as user_project_history_router
from audit_core.workflow_stale_task_recovery import (
    DEFAULT_SWEEP_INTERVAL_SECONDS,
    run_stale_worker_task_recovery_loop,
)

install_role_mapping_policy(role_mappings)
install_native_workbook_parser(mahindra_masters)
install_native_effective_date(mahindra_masters)
install_dealer_policy_scope(mahindra_masters)
install_uc03_identity_business_date()
install_uc03_customer_mobile_pii()
# install_uc03_booking_receipt_capture() removed (Phase 0 dead-code cleanup):
# it monkeypatched the now-deleted V1 extraction-proposal accept/correct flow.
install_tl_scope_alignment()
install_uc03_v2_capture_business_rules()
install_uc03_review_value_normalization()
role_mapping_router = role_mappings.router
mahindra_master_router = mahindra_masters.router

_CORS_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]
_CORS_HEADERS = [
    "Authorization",
    "Content-Type",
    "Idempotency-Key",
    "If-Match",
    "X-Correlation-ID",
    "X-Trace-ID",
]
_CORS_EXPOSE_HEADERS = ["ETag", "X-Correlation-ID", "X-Trace-ID"]


@asynccontextmanager
async def _lifespan(_: FastAPI):
    # Before the request threads exist: they share two allocator arenas instead of taking one
    # each, so memory they free can be handed back (hosting cost, 7 Dec 2026).
    memory_release.limit_arenas()
    # PR #278 doubled the SQLAlchemy pool (5+10 -> 10+20 = 30 connections)
    # to fix a reported 17.1s-observed/6.2s-internal Journey overview gap,
    # attributed at the time to queueing for a DB connection. A repeat
    # report after that fix (19.8s observed / 6.1s internal -- the same
    # shape, unchanged) shows that wasn't the whole story: this service
    # runs as a single uvicorn process (railway.toml has no --workers), and
    # virtually every route here is a sync `def` -- Starlette bridges those
    # through anyio's run_in_threadpool, which caps concurrent worker
    # threads at a hardcoded default of 40 *per process*, shared across
    # every endpoint and every sync dependency (get_connection,
    # get_bearer_token, get_human_principal, ...) in this app. That cap is
    # reached before a request's own code ever runs, so it's invisible to
    # any in-handler timing log and was never touched by widening the DB
    # pool. Raise it well past the pool's own 30-connection ceiling so the
    # DB pool -- already sized deliberately -- is the binding constraint
    # again, not this default.
    anyio.to_thread.current_default_thread_limiter().total_tokens = 100
    warm_runtime_dependencies()
    # Whether Verigence is shut is Security's to say (the System shutdown tab), once a minute.
    system_switch.start()
    # Memory a request has finished with goes back to the machine (hosting cost, 6 Dec 2026):
    # this service held 0.41 GB through the night of 5 Dec against 0.2 GB after a restart.
    memory_stop = threading.Event()
    memory_release.start(memory_stop, collect=False)  # no full collection where requests are served
    sweep_interval = float(
        os.environ.get(
            "STALE_WORKER_TASK_SWEEP_INTERVAL_SECONDS",
            str(DEFAULT_SWEEP_INTERVAL_SECONDS),
        )
    )
    sweep_task = asyncio.create_task(
        run_stale_worker_task_recovery_loop(get_engine(), interval_seconds=sweep_interval)
    )
    document_sync_sweep_interval = float(
        os.environ.get(
            "DOCUMENT_SYNC_RECOVERY_SWEEP_INTERVAL_SECONDS",
            str(DOCUMENT_SYNC_SWEEP_INTERVAL_SECONDS),
        )
    )
    document_sync_sweep_task = asyncio.create_task(
        run_document_sync_recovery_loop(
            get_engine(), interval_seconds=document_sync_sweep_interval,
        )
    )
    # Boot row, a beat a minute, request counts, and a stop stamp on shutdown:
    # the SuperAdmin System Health page (2026-10-27).
    heartbeat_task = asyncio.create_task(run_heartbeat_loop(get_engine(), "verigence-audit-core"))
    try:
        yield
    finally:
        memory_stop.set()
        heartbeat_task.cancel()
        try:
            await asyncio.wait_for(heartbeat_task, timeout=10)
        except (asyncio.CancelledError, TimeoutError):
            pass
        sweep_task.cancel()
        document_sync_sweep_task.cancel()
        try:
            await sweep_task
        except asyncio.CancelledError:
            pass
        try:
            await document_sync_sweep_task
        except asyncio.CancelledError:
            pass


# Response compression (2 Dec 2026). The API sent every answer as plain text:
# in one measured hour the open-tasks list alone was 132 MB of the 171 MB sent
# (the menu badge of every signed-in screen reads it every two minutes), and
# Railway bills each GB that leaves. A caller that says it accepts gzip (the
# web proxy and the apps behind it do) now gets JSON compressed; one that does
# not say so gets the answer as before. Small answers are left alone, and so
# are files that are already compressed, where the work would buy nothing.
_COMPRESS_MINIMUM_BYTES = 1024
_COMPRESS_LEVEL = 6
_COMPRESS_NEVER = (
    *DEFAULT_EXCLUDED_CONTENT_TYPES,  # event streams, images, zip, audio, video
    "application/pdf",
    "application/octet-stream",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.ms-excel",
)


def create_app() -> FastAPI:
    settings = load_settings()
    application = FastAPI(
        title=settings.service_name,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=_lifespan,
        # Night control (product owner, 6 Nov 2026): one application-wide check;
        # which routes it covers is the table in audit_core.night_control.
        dependencies=[Depends(enforce_night_control)],
    )
    configure_otlp(application, settings)
    configure_logging(settings)
    install_correlation_propagation()
    install_error_handlers(application)
    # Added first so it sits nearest the routes: it sees each answer whole, with
    # its real size, before the request middlewares below pass it on as a stream.
    application.add_middleware(
        GZipMiddleware,
        minimum_size=_COMPRESS_MINIMUM_BYTES,
        compresslevel=_COMPRESS_LEVEL,
        exclude_content_types=_COMPRESS_NEVER,
    )
    install_observability(application)
    install_contract_guards(application)
    if settings.cors_allowed_origins:
        application.add_middleware(
            CORSMiddleware,
            allow_origins=list(settings.cors_allowed_origins),
            allow_credentials=True,
            allow_methods=_CORS_METHODS,
            allow_headers=_CORS_HEADERS,
            expose_headers=_CORS_EXPOSE_HEADERS,
        )
    application.include_router(project_reference_data_router)
    application.include_router(project_provisioning_router)
    application.include_router(project_router)
    application.include_router(journey_housekeeping_router)
    application.include_router(uc03_backfill_router)
    application.include_router(uc03_project_context_router)
    application.include_router(uc03_fast_work_items_router)
    application.include_router(uc03_work_item_enrichment_router)
    application.include_router(uc03_work_items_router)
    application.include_router(uc03_journey_overview_projection_router)
    application.include_router(uc03_journey_search_router)
    application.include_router(uc03_tl_supervisory_router)
    application.include_router(uc03_nightly_reprocessing_reports_router)
    application.include_router(uc03_create_booking_router)
    application.include_router(uc03_booking_router)
    application.include_router(uc03_booking_integrations_router)
    application.include_router(uc03_pc_verification_router)
    application.include_router(uc03_booking_capture_router)
    application.include_router(uc03_model_resolution_router)
    application.include_router(uc03_model_selection_corrections_router)
    application.include_router(uc03_sku_attention_router)
    application.include_router(uc03_discount_variance_router)
    application.include_router(uc03_journey_review_router)
    application.include_router(uc03_p2_router)
    application.include_router(uc03_p2_documents_router)
    application.include_router(uc03_p2_resplit_router)
    application.include_router(uc03_p2_journey360_router)
    application.include_router(uc03_p2_live_router)
    application.include_router(uc03_p2_reviewer_router)
    application.include_router(uc03_not_mandatory_claims_router)
    application.include_router(uc03_reviewer_closure_router)
    application.include_router(uc03_p2_journey_delete_router)
    application.include_router(uc03_p2_tenant_alerts_router)
    application.include_router(uc03_p2_notifications_router)
    application.include_router(uc03_p2_bulk_upload_router)
    application.include_router(uc03_p2_drive_intake_router)
    application.include_router(uc03_p2_upload_pause_router)
    application.include_router(uc03_p2_upload_pause_admin_router)
    application.include_router(data_archive_router)
    application.include_router(job_schedule_router)
    application.include_router(activity_settings_admin_router)
    application.include_router(uc03_p2_daily_report_router)
    application.include_router(uc03_p2_location_checks_router)
    application.include_router(uc03_p2_location_checks_admin_router)
    application.include_router(uc03_p2_location_tracking_router)
    application.include_router(uc03_p2_access_locations_router)
    application.include_router(uc03_p2_access_locations_admin_router)
    application.include_router(onboarding_router)
    application.include_router(uc03_p2_deal_router)
    application.include_router(uc03_sku_standard_router)
    application.include_router(uc03_masters_overview_router)
    application.include_router(uc03_p2_gate_pass_router)
    application.include_router(uc03_p2_journey_export_router)
    application.include_router(uc03_p2_my_work_router)
    application.include_router(uc03_p2_project_tracker_router)
    # Before the dumps' router: /dms-dumps/outlet-report would otherwise match /dms-dumps/{dump_id}.
    application.include_router(uc03_p2_dms_outlet_report_router)
    application.include_router(uc03_p2_dms_intimations_router)
    application.include_router(uc03_p2_dms_reports_router)
    application.include_router(uc03_p2_dms_dumps_router)
    application.include_router(uc03_p2_insurance_dumps_router)
    application.include_router(uc03_p2_scheme_dumps_router)
    application.include_router(uc03_verified_bookings_router)
    application.include_router(uc03_observation_severity_router)
    application.include_router(uc03_task_switches_router)
    # before the statements router: /bank-statements/accounts is not a /bank-statements/{statement_id}
    application.include_router(uc03_p2_bank_register_router)
    application.include_router(uc03_p2_bank_statements_router)
    application.include_router(uc03_p2_performance_router)
    application.include_router(performance_settings_router)
    application.include_router(uc03_p2_insights_router)
    application.include_router(uc03_p2_principal_insights_router)
    application.include_router(uc03_p2_missing_documents_router)
    application.include_router(task_manager_router)
    application.include_router(task_manager_me_router)
    application.include_router(task_manager_admin_router)
    application.include_router(daily_duties_router)
    application.include_router(daily_duties_admin_router)
    application.include_router(uc03_p2_vehicle_photos_router)
    application.include_router(uc03_document_capture_v2_router)
    application.include_router(uc03_unified_document_capture_router)
    application.include_router(uc03_document_review_v2_router)
    application.include_router(uc03_pc_booking_documents_router)
    application.include_router(uc03_identity_business_date_router)
    application.include_router(uc03_booking_evidence_router)
    # uc03_booking_review_router removed (Phase 0 dead-code cleanup): its one
    # route, POST .../booking/details/review/{evidence_id}/approve-editable,
    # gated the retired V1 proposal flow and had zero callers and zero tests.
    application.include_router(uc03_delivery_router)
    application.include_router(uc03_delivery_capture_v2_router)
    application.include_router(uc03_delivery_vehicle_photos_router)
    application.include_router(uc03_delivery_documents_router)
    application.include_router(uc03_document_assessments_router)
    application.include_router(uc03_audit_router)
    application.include_router(uc03_document_field_corrections_router)
    application.include_router(uc03_daily_ops_flags_router)
    application.include_router(uc03_duplicate_bookings_report_router)
    application.include_router(uc03_review_queue_router)
    application.include_router(uc03_rule_registry_router)
    application.include_router(uc03_rule_status_report_router)
    application.include_router(uc03_run_all_rules_router)
    application.include_router(uc03_declarative_rule_authoring_router)
    application.include_router(readiness_router)
    application.include_router(project_activation_router)
    application.include_router(mahindra_upload_state_router)
    application.include_router(mahindra_master_router)
    application.include_router(di_project_master_proxy_router)
    application.include_router(project_master_admin_router)
    application.include_router(project_master_form_router)
    application.include_router(project_master_router)
    application.include_router(project_master_import_router)
    application.include_router(uc02_project_admin_stabilization_router)
    application.include_router(dealer_router)
    application.include_router(outlet_geocoding_router)
    application.include_router(role_mapping_router)
    application.include_router(journey_router)
    application.include_router(payments_finance_router)
    application.include_router(insurance_tradein_router)
    application.include_router(uc03_compliance_report_router)
    application.include_router(task_router)
    application.include_router(daily_operations_router)
    application.include_router(feedback_router)
    application.include_router(hr_work_context_router)
    application.include_router(people_employment_router)
    application.include_router(sevasutra_feed_router)
    application.include_router(sevasutra_instances_router)
    application.include_router(user_project_history_router)
    application.include_router(oem_price_masters_router)
    application.include_router(system_health_router)
    application.include_router(system_health_trends_router)
    application.include_router(system_health_ai_cost_router)
    application.include_router(system_health_cloud_router)

    @application.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    return application


app = create_app()