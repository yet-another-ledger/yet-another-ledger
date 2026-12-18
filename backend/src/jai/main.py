"""FastAPI application assembly, route mounting, and SPA fallback."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from typing import Any

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import Response
from starlette.routing import Route
from starlette.types import Scope

import jai.config as _cfg
from jai.api.agent_receipts import router as agent_receipts_router
from jai.api.agent_tokens import router as agent_tokens_router
from jai.api.attachments import router as attachments_router
from jai.api.auth import router as auth_router
from jai.api.auth import users_router
from jai.api.bank import router as bank_router
from jai.api.battery import router as battery_router
from jai.api.book_years import router as book_years_router
from jai.api.company import router as company_router
from jai.api.content import router as content_router
from jai.api.customers import router as customers_router
from jai.api.dictionary import router as dictionary_router
from jai.api.estimates import router as estimates_router
from jai.api.expenses import router as expenses_router
from jai.api.external_sales import router as external_sales_router
from jai.api.health import router as health_router
from jai.api.invoices import router as invoices_router
from jai.api.mcp import AGENT_RECEIPT_UPLOAD_PATH, ClosedMCPBoundary
from jai.api.mcp import app as mcp_app
from jai.api.mcp import exact_app as mcp_exact_app
from jai.api.mcp import server as mcp_server
from jai.api.mileage import router as mileage_router
from jai.api.payments import router as payments_router
from jai.api.pdf import router as pdf_router
from jai.api.products import router as products_router
from jai.api.quotes import router as quotes_router
from jai.api.receipt_inbox import router as receipt_inbox_router
from jai.api.recurring_expenses import router as recurring_expenses_router
from jai.api.reports import router as reports_router
from jai.api.settings import router as settings_router
from jai.api.vat import router as vat_router
from jai.auth.secret import resolve_auth_secret
from jai.db import get_engine, get_session_maker
from jai.services.book_guard import BookYearWriteConflict
from jai.startup import check_db_migration

logger = logging.getLogger("jai")


def _m12_refund_validation_code(request: Request) -> str | None:
    """Return the stable input code for the public Step 7 payment paths.

    Request-model validation happens before a route's ``try``/``except``
    blocks. Keep the compatibility adjustment deliberately route-local: all
    other APIs retain FastAPI's normal field-error response.
    """
    parts = request.url.path.strip("/").split("/")
    if (
        request.method in {"GET", "POST"}
        and len(parts) == 5
        and parts[:3] == ["api", "v1", "credit-notes"]
        and parts[4] == "refunds"
    ):
        return "REFUND_INVALID_INPUT"
    if (
        request.method in {"PUT", "DELETE"}
        and len(parts) == 4
        and parts[:3] == ["api", "v1", "payments"]
    ):
        # These generic mutation routes also serve existing Incoming payments.
        # They cannot know persisted direction before validation, so the
        # stable payment-input code deliberately remains direction-neutral.
        return "PAYMENT_INVALID_INPUT"
    return None


def _m13_artifact_upload_validation_request(request: Request) -> bool:
    """Recognize only the two M13 request shapes needing a stable 422 body."""
    if request.method != "POST":
        return False
    parts = request.url.path.strip("/").split("/")
    if len(parts) == 5 and parts[:3] == ["api", "v1", "invoices"]:
        return parts[4] == "artifacts"
    return (
        len(parts) == 6
        and parts[:3] == ["api", "v1", "invoices"]
        and parts[4:] == ["artifacts", "validate-upload"]
    )


def _m17_pdf_library_validation_request(request: Request) -> bool:
    """Recognize parameter/body validation on the Step 1 PDF library API."""
    parts = request.url.path.strip("/").split("/")
    return (
        (request.method in {"GET", "POST"} and parts == ["api", "v1", "pdf-library"])
        or (
            request.method == "PATCH"
            and len(parts) == 4
            and parts[:3] == ["api", "v1", "pdf-library"]
        )
        or (
            request.method == "GET"
            and len(parts) == 5
            and parts[:3] == ["api", "v1", "pdf-files"]
            and parts[4] == "content"
        )
    )


def _m17_quote_appendix_validation_request(
    request: Request, exc: RequestValidationError
) -> bool:
    """Recognize malformed own-file picker and Quote appendix fields."""
    parts = request.url.path.strip("/").split("/")
    if (
        request.method in {"GET", "POST"}
        and len(parts) == 5
        and parts[:3] == ["api", "v1", "quotes"]
    ):
        return parts[4] == "appendix-files"
    if request.method == "POST" and parts == ["api", "v1", "quotes"]:
        return any(
            len(error.get("loc", ())) > 1
            and error["loc"][0] == "body"
            and error["loc"][1] in {"appendix_file_ids", "expected_appendix_version"}
            for error in exc.errors()
        )
    if request.method == "PUT" and len(parts) == 4 and parts[:3] == ["api", "v1", "quotes"]:
        return any(
            len(error.get("loc", ())) > 1
            and error["loc"][0] == "body"
            and error["loc"][1] in {"appendix_file_ids", "expected_appendix_version"}
            for error in exc.errors()
        )
    return False


_VAT_PREVIEW_FIELDS = frozenset({
    "body", "path", "year", "expected_book_basis", "expected_vat_basis",
    "quarters", "quarter", "kind", "filed", "estimate", "not_applicable",
    "amount", "filed_amount", "filed_on", "payment_reference", "difference_evidence",
    "opening_items", "period", "tax_year", "consumed_bank_ids", "consumed_adjustment_references",
    "adjustments", "effective_on", "offset_period", "manual_balance", "payable", "receivable",
    "current_payable", "current_receivable", "current_evidence", "evidence", "reference",
    "explanation", "confirm_replacement",
})


def _vat_preview_validation_errors(exc: RequestValidationError) -> list[dict[str, object]]:
    errors = []
    for error in exc.errors():
        location = []
        for part in error["loc"]:
            if not isinstance(part, int) and part not in _VAT_PREVIEW_FIELDS:
                break
            location.append(part)
        errors.append({"loc": location, "type": error["type"], "msg": "Invalid VAT preview field."})
    return errors


# ---------------------------------------------------------------------------
# APScheduler jobs
# ---------------------------------------------------------------------------


async def _expire_quotes_job() -> None:
    """Daily job: expire all SENT quotes past their valid_until."""
    from jai.services.quote import expire_due_quotes_all  # local import avoids cycle

    session_maker = get_session_maker()
    async with session_maker() as session:
        try:
            count = await expire_due_quotes_all(session)
            if count > 0:
                await session.commit()
            logger.info("APScheduler: expired %d quote(s)", count)
        except Exception:
            await session.rollback()
            logger.exception("APScheduler: error in expire_quotes job")


async def _generate_recurring_expenses_job() -> None:
    """Daily job: generate due recurring expense drafts across all companies."""
    from jai.services.recurring_expense import (  # local import avoids cycle
        generate_due_recurring_expenses_all,
    )

    session_maker = get_session_maker()
    async with session_maker() as session:
        try:
            count = await generate_due_recurring_expenses_all(session)
            if count > 0:
                await session.commit()
            logger.info("APScheduler: generated %d recurring expense draft(s)", count)
        except Exception:
            await session.rollback()
            logger.exception("APScheduler: error in generate_recurring_expenses job")


# index.html is the SPA entry point: it is NOT content-hashed, so it must never
# be served from the browser cache without revalidation — otherwise a cached
# index.html keeps pointing at stale (deleted) chunk hashes after a redeploy,
# and the user runs old code indefinitely. ``no-cache`` forces an ETag
# revalidation on every load (cheap 304 when unchanged).
_HTML_CACHE_CONTROL = "no-cache"
# Everything under /assets is content-hash-named by Vite, so it is safe to cache
# forever and never revalidate.
_ASSET_CACHE_CONTROL = "public, max-age=31536000, immutable"


class _ImmutableStaticFiles(StaticFiles):
    """StaticFiles that marks content-hashed assets immutable for one year."""

    async def get_response(self, path: str, scope: Scope) -> Response:
        response = await super().get_response(path, scope)
        if response.status_code == 200:
            response.headers["Cache-Control"] = _ASSET_CACHE_CONTROL
        return response


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Application lifespan – runs startup checks, then yields."""
    # -- Startup: fail-closed migration check --------------------------------
    engine = get_engine()
    await check_db_migration(engine)
    # -- Startup: resolve the JWT signing secret -----------------------------
    await resolve_auth_secret(get_session_maker())

    # -- Startup: APScheduler (quote expiry job) -----------------------------
    settings = _cfg.get_settings()
    scheduler: Any = None
    if settings.scheduler_enabled:
        scheduler = AsyncIOScheduler(timezone="UTC")
        scheduler.add_job(
            _expire_quotes_job,
            "cron",
            hour=settings.scheduler_expire_quotes_hour,
            minute=0,
        )
        scheduler.add_job(
            _generate_recurring_expenses_job,
            "cron",
            hour=settings.scheduler_recurring_expenses_hour,
            minute=0,
        )
        scheduler.start()
        logger.info(
            "APScheduler started; expire_quotes at %02d:00 UTC, "
            "generate_recurring_expenses at %02d:00 UTC",
            settings.scheduler_expire_quotes_hour,
            settings.scheduler_recurring_expenses_hour,
        )

    async with AsyncExitStack() as stack:
        await stack.enter_async_context(mcp_server.session_manager.run())
        yield

    # -- Shutdown: stop scheduler cleanly ------------------------------------
    if scheduler is not None:
        scheduler.shutdown(wait=False)
        logger.info("APScheduler shut down")


def create_app() -> FastAPI:
    """Application factory.

    In development the frontend is served by Vite on port 5173 and
    ``static_dir`` is ``None``.  In the production single-container
    deployment ``static_dir`` points to the frontend build output.
    """
    settings = _cfg.get_settings()

    app = FastAPI(
        title="Yet Another Ledger",
        version=settings.app_version,
        openapi_url="/api/v1/openapi.json",
        lifespan=lifespan,
    )

    @app.exception_handler(BookYearWriteConflict)
    async def book_year_write_conflict(
        request: Request, exc: BookYearWriteConflict,
    ) -> JSONResponse:
        return JSONResponse(status_code=409, content={"detail": exc.detail.model_dump(mode="json")})

    @app.exception_handler(RequestValidationError)
    async def request_validation_exception_handler(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        """Keep the locked Step 7 refund error body machine-readable."""
        if request.url.path.rstrip("/") == AGENT_RECEIPT_UPLOAD_PATH:
            return JSONResponse(
                status_code=422, content={"detail": {"code": "MCP_VALIDATION_FAILED"}}
            )
        parts = request.url.path.strip("/").split("/")
        if (
            request.method == "POST" and len(parts) == 7
            and parts[:4] == ["api", "v1", "reports", "income-tax"]
            and parts[5:] == ["vat-balance", "preview"]
        ):
            return JSONResponse(
                status_code=422, content={"detail": _vat_preview_validation_errors(exc)},
            )
        code = _m12_refund_validation_code(request)
        if code is not None:
            return JSONResponse(
                status_code=422,
                content={
                    "detail": {
                        "code": code,
                        "message": "The payment input is invalid.",
                    }
                },
            )
        if _m13_artifact_upload_validation_request(request):
            return JSONResponse(
                status_code=422,
                content={
                    "detail": {
                        "code": "INVALID_ARTIFACT_UPLOAD_REQUEST",
                        "message": "The artifact upload request is invalid.",
                    }
                },
            )
        if _m17_pdf_library_validation_request(request):
            return JSONResponse(
                status_code=422,
                content={
                    "detail": {
                        "code": "PDF_APPENDIX_INVALID",
                        "message": "The PDF library request is invalid.",
                    }
                },
            )
        if _m17_quote_appendix_validation_request(request, exc):
            return JSONResponse(
                status_code=422,
                content={
                    "detail": {
                        "code": "PDF_APPENDIX_INVALID",
                        "message": "The Quote appendix request is invalid.",
                    }
                },
            )
        # Match FastAPI's built-in RequestValidationError handler exactly for
        # every route outside the intentionally narrow M12 compatibility path.
        from fastapi.exception_handlers import request_validation_exception_handler

        return await request_validation_exception_handler(request, exc)

    @app.exception_handler(StarletteHTTPException)
    async def http_exception_handler(request: Request, exc: StarletteHTTPException) -> Response:
        if request.url.path.rstrip("/") == AGENT_RECEIPT_UPLOAD_PATH:
            code = "MCP_VALIDATION_FAILED"
            if isinstance(exc.detail, dict) and exc.detail.get("code") in {
                "MCP_UNAUTHENTICATED",
                "MCP_INSUFFICIENT_SCOPE",
                "MCP_REQUEST_ID_CONFLICT",
            }:
                code = exc.detail["code"]
            status = (
                413
                if getattr(request.state, "agent_upload_too_large", False)
                else (exc.status_code)
            )
            return JSONResponse(status_code=status, content={"detail": {"code": code}})
        from fastapi.exception_handlers import http_exception_handler as default_handler

        return await default_handler(request, exc)

    # -- Dev CORS -----------------------------------------------------------
    # Allow the Vite dev server (port 5173) to call the API.
    if settings.static_dir is None:
        from fastapi.middleware.cors import CORSMiddleware

        app.add_middleware(
            CORSMiddleware,
            allow_origins=["http://localhost:5173"],
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
        )

    # Install after CORS so this path-selective boundary wraps it. CORS
    # answers browser preflights before routing; MCP must still validate Host,
    # Origin, and Bearer on every method before that response can be emitted.
    app.add_middleware(ClosedMCPBoundary)

    # -- API routes ---------------------------------------------------------
    app.include_router(health_router)
    app.include_router(auth_router)
    app.include_router(users_router)
    app.include_router(company_router)
    app.include_router(customers_router)
    app.include_router(settings_router)
    app.include_router(vat_router)
    app.include_router(dictionary_router)
    app.include_router(products_router)
    app.include_router(invoices_router)
    app.include_router(pdf_router)
    app.include_router(quotes_router)
    app.include_router(estimates_router)
    app.include_router(external_sales_router)
    app.include_router(bank_router)
    app.include_router(battery_router)
    app.include_router(payments_router)
    app.include_router(expenses_router)
    app.include_router(mileage_router)
    app.include_router(recurring_expenses_router)
    app.include_router(attachments_router)
    app.include_router(content_router)
    app.include_router(reports_router)
    app.include_router(book_years_router)
    app.include_router(receipt_inbox_router)
    app.include_router(agent_tokens_router)
    app.include_router(agent_receipts_router)
    # Starlette Mount matches the prefix only with a slash and otherwise
    # redirects. Streamable HTTP clients use the canonical no-slash URL.
    app.router.routes.append(
        Route(
            "/api/v1/mcp",
            mcp_exact_app,
            name="mcp-exact",
            include_in_schema=False,
        )
    )
    # The MCP mount precedes the catch-all SPA route. The closed boundary
    # enforces loopback Host/Origin checks and rejects all requests until M15
    # Step 2 installs token verification.
    app.mount("/api/v1/mcp", mcp_app, name="mcp")

    # -- Static files + SPA fallback (deployment mode) ----------------------
    if settings.static_dir is not None:
        dist = Path(settings.static_dir).resolve()
        if dist.is_dir():
            # Mount assets sub-directory for cache-busted static files.
            assets = dist / "assets"
            if assets.is_dir():
                app.mount(
                    "/assets",
                    _ImmutableStaticFiles(directory=str(assets)),
                    name="assets",
                )

            # Catch-all SPA fallback – must be registered *after* all API
            # routes so that ``/api/*`` paths are never shadowed.
            @app.get("/{full_path:path}", include_in_schema=False)
            async def spa_fallback(full_path: str) -> FileResponse:
                # Never intercept API paths.
                if full_path.startswith("api/"):
                    raise HTTPException(status_code=404)
                candidate = (dist / full_path).resolve()
                # Guard against path-traversal.
                if candidate.is_relative_to(dist) and candidate.is_file():
                    # HTML entry points must revalidate; other top-level static
                    # files (favicon, etc.) are fine to revalidate too.
                    return FileResponse(
                        candidate,
                        headers={"Cache-Control": _HTML_CACHE_CONTROL},
                    )
                return FileResponse(
                    dist / "index.html",
                    headers={"Cache-Control": _HTML_CACHE_CONTROL},
                )

    return app


# Module-level instance for ``uvicorn jai.main:app``.
app = create_app()
