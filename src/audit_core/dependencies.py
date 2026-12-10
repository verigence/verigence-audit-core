import os
import re
import time
from collections.abc import Iterator
from dataclasses import dataclass
from functools import lru_cache
from threading import Lock
from typing import Annotated

import structlog
from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import Connection, Engine, create_engine

from audit_core.authorization import AuthorizationError
from audit_core.errors import DependencyUnavailableError, security_admin_failure
from audit_core.otel import attach_trusted_user_id
from audit_core.security import (
    HumanPrincipal,
    Principal,
    SecurityTokenError,
    SecurityTokenValidator,
)
from audit_core.security_integration import (
    SecurityAdminClient,
    SecurityAdminContext,
    SecurityAdminError,
)

logger = structlog.get_logger(__name__)

_bearer = HTTPBearer(auto_error=False)

# These GETs can authenticate locally without an extra /platform/admin-context
# call. Cross-Tenant Project Administration (`GET /v1/projects`) is deliberately
# excluded: it requires the real SuperAdmin attestation before its one SQL directory
# read. Reference/master reads remain authenticated-human reads per the runtime design.
_LIGHTWEIGHT_AUTHENTICATED_READS = (
    re.compile(r"^/v1/project-reference-data/?$"),
    re.compile(r"^/v1/tenants/[^/]+/project-masters/?$"),
    re.compile(r"^/v1/tenants/[^/]+/mahindra-masters/imports/?$"),
    re.compile(r"^/v1/tenants/[^/]+/mahindra-masters/imports/[^/]+/validation-report/?$"),
    re.compile(r"^/v1/tenants/[^/]+/project-masters/[^/]+/[^/]+/versions/?$"),
    re.compile(r"^/v1/tenants/[^/]+/project-masters/DI/[^/]+/template/?$"),
)

# Administrative reads/writes that really do need SuperAdmin keep that policy,
# but page bursts must not call Security admin-context over and over. Cache only
# the Security-owned attestation in Audit Core process memory for a short window.
# Human JWT validation itself still runs on every request.
_ADMIN_CONTEXT_TTL_SECONDS = 30.0
_admin_context_cache: dict[str, tuple[float, SecurityAdminContext]] = {}
_admin_context_cache_lock = Lock()
# One Security call per user at a time: a page fires several admin requests together, and
# without this each one missed the cache and asked Security in parallel.
_admin_context_user_locks: dict[str, Lock] = {}


@dataclass(frozen=True)
class HumanAdminRequest:
    user_id: str
    bearer_token: str
    admin_context: SecurityAdminContext


def _postgresql_url(database_url: str) -> bool:
    normalized = database_url.lower()
    return normalized.startswith(("postgresql://", "postgres://", "postgresql+"))


@lru_cache
def _engine() -> Engine:
    database_url = os.environ.get("DATABASE_URL", "").strip()
    if not database_url:
        raise RuntimeError("DATABASE_URL is required")

    # Runtime API connections always operate as the constrained database role. Set
    # that role when a physical PostgreSQL connection is created instead of issuing
    # SET LOCAL ROLE on every HTTP request. Railway/PostgreSQL can terminate pooled
    # connections during a restart/failover, so pre-ping each checkout and let
    # SQLAlchemy discard a dead connection before a user request receives it.
    #
    # idle_in_transaction_session_timeout: confirmed live, recurring --
    # psycopg.errors.IdleInTransactionSessionTimeout killing a connection at
    # commit time. Many request handlers in this codebase open a transaction
    # (get_connection, or engine.begin() -- the SAME pool, same engine
    # singleton, so this option covers every caller) and then make one or
    # more Security/DI network calls -- a token fetch, a document-facts
    # fetch, a live DI list_documents -- WHILE that transaction stays open,
    # before finally committing. Postgres's own default for this setting is
    # apparently short enough that an ordinary, not even unusually slow, DI
    # round trip can exceed it. statement_timeout alone does nothing here --
    # it only bounds a single SQL statement, not the gap between statements
    # while Python is waiting on an HTTP response. This is a pool-wide
    # default protecting every current and future call site with this same
    # shape; a caller doing unusually long work (the background document-
    # sync task, several sequential DI calls per document) still overrides
    # it higher with its own SET LOCAL for that one transaction.
    engine_options: dict[str, object] = {"pool_pre_ping": True}
    if _postgresql_url(database_url):
        engine_options.update(
            # Confirmed live (2026-09-16, correlation_id 8bae0aeb-...): a
            # single dashboard load fires several concurrent read endpoints
            # (work-items-fast, pc-stats, review-queue/summary, landing-
            # metrics) that each independently exceed the 2s slow-request
            # threshold, and a Journey overview call dispatched alongside
            # them measured 17.1s total while its OWN work (per its internal
            # auth/header/queries timing log) took only 6.2s -- the other
            # ~11s was time spent queued for a pool connection, not query
            # execution. SQLAlchemy's un-set defaults (pool_size=5,
            # max_overflow=10 -> 15 concurrent connections) are too small
            # for this many concurrent per-page requests; doubling both
            # gives real headroom without doing anything for a single
            # request's own query cost.
            pool_size=10,
            max_overflow=20,
            pool_timeout=5,
            pool_recycle=600,
            pool_use_lifo=True,
            connect_args={
                "connect_timeout": 5,
                "keepalives": 1,
                "keepalives_idle": 30,
                "keepalives_interval": 10,
                "keepalives_count": 3,
                # plan_cache_mode, 10 Dec 2026. The driver prepares a statement once it
                # has run five times on a connection, and Postgres may then keep ONE
                # plan for every set of values (a "generic" plan) when it estimates
                # that plan to be no dearer. For the Journey counts that estimate is
                # wrong by a factor of several hundred: measured on live, the same
                # statement with the same filters takes 70 to 210 ms planned for its
                # values and 49 to 61 SECONDS on the generic plan (298 GB of pages
                # touched against under 1 GB). Every such run was cut at the 10 s
                # statement timeout: GET journeys:counts answered HTTP 500 97 times
                # on 8 Dec and 66 times in the first office hour of 10 Dec, each one
                # ten seconds of the database reading at full tilt. With
                # force_custom_plan every statement is planned for the values it is
                # run with, as it is the first five times anyway; the price is the
                # planning itself (8 to 15 ms for that statement, well under a
                # millisecond for an ordinary one).
                "options": (
                    "-c statement_timeout=10000 "
                    "-c idle_in_transaction_session_timeout=60000 "
                    "-c plan_cache_mode=force_custom_plan "
                    "-c role=audit_core_runtime"
                ),
            },
        )
    engine = create_engine(database_url, **engine_options)
    if isinstance(engine, Engine):
        _time_database_calls(engine)
    return engine


def _time_database_calls(engine: Engine) -> None:
    """Feed the request timing breakdown: statement time/count and new-connection time."""
    from sqlalchemy import event

    from audit_core.observability import add_timing

    @event.listens_for(engine, "before_cursor_execute")
    def _before(conn, cursor, statement, parameters, context, executemany):  # type: ignore[no-untyped-def]
        conn.info.setdefault("_audit_core_started", []).append(time.perf_counter())

    @event.listens_for(engine, "after_cursor_execute")
    def _after(conn, cursor, statement, parameters, context, executemany):  # type: ignore[no-untyped-def]
        started = conn.info.get("_audit_core_started")
        if started:
            add_timing("db_ms", (time.perf_counter() - started.pop()) * 1000.0, count_key="db_queries")

    @event.listens_for(engine, "do_connect")
    def _connect(dialect, conn_rec, cargs, cparams):  # type: ignore[no-untyped-def]
        started = time.perf_counter()
        connection = dialect.loaded_dbapi.connect(*cargs, **cparams)
        add_timing("db_connect_ms", (time.perf_counter() - started) * 1000.0, count_key="db_connects")
        return connection


def get_engine() -> Engine:
    return _engine()


def get_connection() -> Iterator[Connection]:
    with get_engine().begin() as connection:
        yield connection


def get_bearer_token(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> str:
    if credentials is None:
        raise SecurityTokenError("Missing Security token")
    return credentials.credentials


@lru_cache
def _token_validator() -> SecurityTokenValidator:
    """Reuse one validator/JWKS client per Audit Core process.

    Every request is still cryptographically validated. Reusing the validator lets
    the JWKS client keep its server-side signing-key cache instead of fetching the
    same public keys for each API call.
    """

    jwks_url = os.environ.get("SECURITY_JWKS_URL", "").strip()
    issuer = os.environ.get("SECURITY_ISSUER", "").strip()
    audience = os.environ.get("SECURITY_AUDIENCE", "").strip()
    if not jwks_url or not issuer or not audience:
        raise RuntimeError("Security JWT verification is not configured")
    return SecurityTokenValidator(
        jwks_url=jwks_url,
        issuer=issuer,
        audience=audience,
    )


def get_principal(
    bearer_token: Annotated[str, Depends(get_bearer_token)],
) -> Principal:
    try:
        return _token_validator().validate(bearer_token)
    except SecurityTokenError as exc:
        logger.warning("auth_failed", reason=str(exc))
        raise


def get_human_principal(
    bearer_token: Annotated[str, Depends(get_bearer_token)],
) -> HumanPrincipal:
    try:
        principal = _token_validator().validate_human(bearer_token)
        attach_trusted_user_id(principal.subject)
        return principal
    except SecurityTokenError as exc:
        logger.warning("human_auth_failed", reason=str(exc))
        raise


def _cached_admin_context(user_id: str) -> SecurityAdminContext | None:
    now = time.monotonic()
    with _admin_context_cache_lock:
        cached = _admin_context_cache.get(user_id)
        if cached is None:
            return None
        expires_at, context = cached
        if expires_at <= now:
            _admin_context_cache.pop(user_id, None)
            return None
        return context


def _remember_admin_context(context: SecurityAdminContext) -> None:
    with _admin_context_cache_lock:
        _admin_context_cache[context.user_id] = (
            time.monotonic() + _ADMIN_CONTEXT_TTL_SECONDS,
            context,
        )


def _security_admin_context(
    *,
    bearer_token: str,
    human_principal: HumanPrincipal,
) -> HumanAdminRequest:
    cached = _cached_admin_context(human_principal.subject)
    if cached is not None:
        return HumanAdminRequest(
            user_id=human_principal.subject,
            bearer_token=bearer_token,
            admin_context=cached,
        )
    with _admin_context_cache_lock:
        user_lock = _admin_context_user_locks.setdefault(human_principal.subject, Lock())
    with user_lock:
        # Another request for this user may have just fetched it.
        cached = _cached_admin_context(human_principal.subject)
        if cached is not None:
            return HumanAdminRequest(
                user_id=human_principal.subject,
                bearer_token=bearer_token,
                admin_context=cached,
            )
        return _fetch_admin_context(bearer_token=bearer_token, human_principal=human_principal)


def _fetch_admin_context(*, bearer_token: str, human_principal: HumanPrincipal) -> HumanAdminRequest:
    security_base_url = os.environ.get("SECURITY_BASE_URL", "").strip()
    if not security_base_url:
        logger.error("security_admin_context_failed", reason="security_base_url_missing")
        raise DependencyUnavailableError(
            detail="Project administration is temporarily unavailable. Please try again."
        )

    context: SecurityAdminContext | None = None
    for attempt in range(2):
        try:
            with SecurityAdminClient(base_url=security_base_url) as client:
                context = client.get_admin_context(human_bearer_token=bearer_token)
            break
        except SecurityAdminError as exc:
            logger.warning(
                "security_admin_context_failed",
                reason=str(exc),
                downstream_http_status=exc.http_status,
                attempt=attempt + 1,
            )
            # Security answered (401/403/4xx), or this was the last try: asking again won't help.
            if (exc.http_status is not None and exc.http_status < 500) or attempt == 1:
                raise security_admin_failure(exc, action="open project administration") from exc
            time.sleep(0.15)
    assert context is not None

    if context.user_id != human_principal.subject:
        raise SecurityTokenError("Security administrative USER does not match authenticated USER")
    _remember_admin_context(context)
    return HumanAdminRequest(
        user_id=human_principal.subject,
        bearer_token=bearer_token,
        admin_context=context,
    )


def get_human_admin_request(
    bearer_token: Annotated[str, Depends(get_bearer_token)],
    human_principal: Annotated[HumanPrincipal, Depends(get_human_principal)],
) -> HumanAdminRequest:
    return _security_admin_context(
        bearer_token=bearer_token,
        human_principal=human_principal,
    )


def _is_lightweight_authenticated_read(request: Request) -> bool:
    if request.method.upper() != "GET":
        return False
    path = request.url.path
    return any(pattern.fullmatch(path) for pattern in _LIGHTWEIGHT_AUTHENTICATED_READS)


def require_super_admin_request(
    http_request: Request,
    bearer_token: Annotated[str, Depends(get_bearer_token)],
    human_principal: Annotated[HumanPrincipal, Depends(get_human_principal)],
) -> HumanAdminRequest:
    if _is_lightweight_authenticated_read(http_request):
        # The route signature historically expects HumanAdminRequest so preserve the
        # shape, while explicitly marking that no administrative authority was used.
        return HumanAdminRequest(
            user_id=human_principal.subject,
            bearer_token=bearer_token,
            admin_context=SecurityAdminContext(
                user_id=human_principal.subject,
                is_super_admin=False,
                admin_scopes=(),
            ),
        )

    request = _security_admin_context(
        bearer_token=bearer_token,
        human_principal=human_principal,
    )
    if not request.admin_context.is_super_admin:
        raise AuthorizationError(
            error_code="VAC-AUTH-002",
            status_code=403,
            title="Permission denied",
        )
    return request


def _has_tenant_admin_scope(context: SecurityAdminContext, tenant_id: str) -> bool:
    return any(
        scope.role_key == "TenantAdmin"
        and scope.scope_type == "TENANT"
        and scope.scope_id == tenant_id
        for scope in context.admin_scopes
    )


def require_project_admin_request(
    tenant_id: str,
    http_request: Request,
    bearer_token: Annotated[str, Depends(get_bearer_token)],
    human_principal: Annotated[HumanPrincipal, Depends(get_human_principal)],
) -> HumanAdminRequest:
    """Authorize UC02 administration for SuperAdmin or matching TenantAdmin.

    Lightweight authenticated GETs retain their existing fast path. Mutations and
    non-lightweight reads use Security's live/cached admin-context; authority is
    never taken from the human JWT itself.
    """
    if _is_lightweight_authenticated_read(http_request):
        return HumanAdminRequest(
            user_id=human_principal.subject,
            bearer_token=bearer_token,
            admin_context=SecurityAdminContext(
                user_id=human_principal.subject,
                is_super_admin=False,
                admin_scopes=(),
            ),
        )

    request = _security_admin_context(
        bearer_token=bearer_token,
        human_principal=human_principal,
    )
    if request.admin_context.is_super_admin or _has_tenant_admin_scope(
        request.admin_context, tenant_id
    ):
        return request
    raise AuthorizationError(
        error_code="VAC-AUTH-002",
        status_code=403,
        title="Permission denied",
    )
