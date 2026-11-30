"""Annual worksheet exercised through the runtime owner API and PostgreSQL."""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import replace
from datetime import date
from decimal import Decimal

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_expense_bookkeeping_integration import _create_category, _create_expense
from test_m12_advance_integration import _additional_formal_quote
from test_m12_correction_followup_integration import _issued_final
from test_m12_final_integration import _issued_advance
from test_m12_refund_integration import _issue_full_credit, _pay
from test_m16_external_sales_integration import MemoryStorage
from test_mileage_crud_integration import _create_trip
from test_quote_payment_integration import _create_customer, _full_auth, _setup_company

import jai.api.external_sales as external_sales_api
from jai.db import set_rls_company
from jai.models.company import Company
from jai.models.income_tax import IncomeTaxAllocationRevisionRecord
from jai.schemas.income_tax import IncomeTaxEdition
from jai.services import expense, fixed_asset, fixed_asset_preview
from jai.services.reporting import income_tax_catalogue, pl

pytestmark = pytest.mark.integration

_WORKSHEET = "/api/v1/reports/income-tax/2026"
_ALLOCATIONS = f"{_WORKSHEET}/allocations"
_M10 = "/api/v1/reports/profit-loss?from=2026-01-01&to=2026-12-31"
_ROW_IDS = """
sales stock_change other_operating_income financial_income extraordinary_income
purchases subcontracting personnel depreciation other_operating_costs financial_costs
extraordinary_costs intangibles equipment financial_assets inventory work_in_progress trade_debtors
vat_receivable other_receivables securities bank cash psp_in_transit capital reserves provisions
long_term_debt trade_creditors vat_payable other_current_debt owner_contributions owner_drawings
equity_result book_profit private_use disallowed_costs reserve_adjustment investment_deduction
investment_recapture entrepreneur_deductions research_development_deduction
self_employed_deduction starter_deduction disability_starter_deduction
partner_assistance_deduction cessation_deduction sme_exemption
""".split()


def _read(response: Response, code: int = 200) -> dict:
    assert response.status_code == code, response.text
    return response.json()


def _filing(worksheet: dict) -> dict:
    return {key: value for key, value in worksheet.items() if key != "balance_sheet"}


def _rows(worksheet: dict) -> dict:
    return {item["id"]: item for item in worksheet["rows"]}


def _sources(worksheet: dict) -> dict:
    return {item["document_id"]: item for item in worksheet["sources"]}


def _command(worksheet: dict, source: dict, splits: list[dict] | None) -> dict:
    return {
        "expected_version": worksheet["allocation_version"],
        "expected_basis": worksheet["basis_version"],
        "reason": "Synthetic business document supports this classification.",
        "edits": [{"source_id": source["id"], "splits": splits}],
    }


def _supplement(row_id: str, amount: str, source_reference: str) -> dict:
    return {"row_id": row_id, "decision": {
        "kind": "amount", "amount": amount, "source_reference": source_reference,
    }}


def _assert_m10(worksheet: dict, report: dict) -> None:
    totals = worksheet["profit_loss"]
    assert report["by_category"] is None
    for actual, legacy in (
        ("revenue", "revenue_net"), ("expenses", "expense_actual"), ("profit", "profit"),
        ("fixed_asset_depreciation", "fixed_asset_depreciation"),
    ):
        assert Decimal(totals[actual]) == Decimal(report[legacy])
    assert totals["fixed_asset_depreciation_provisional"] == report[
        "fixed_asset_depreciation_provisional"
    ]


async def _issue_sale(client: AsyncClient, customer: str, rate: str, on: str) -> dict:
    draft = _read(await client.post("/api/v1/invoices", json={
        "customer_id": customer, "invoice_date": on, "tax_mode": "LINE",
        "amounts_include_vat": False,
        "lines": [{"name": "Synthetic €120 sale", "quantity": "1", "unit_price": "120.00",
                   "vat_rate_id": rate}],
    }), 201)
    return _read(await client.post(
        f"/api/v1/invoices/{draft['id']}/status", json={"status": "SENT"},
    ))


async def _purchases(client: AsyncClient, zero_rate: str) -> dict:
    category = await _create_category(client, name="Synthetic category with no tax mapping")
    treatments = _read(await client.get("/api/v1/vat-treatments?side=PURCHASE"))["items"]
    treatment = next(item for item in treatments if item["code"] == "NL_DOMESTIC_PURCH")
    return {"category_id": category["id"], "vat_treatment_id": treatment["id"],
            "vat_rate_id": zero_rate, "vat_amount": "0.00"}


def _freeze_accounting_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    class FixedJanuaryDate(date):
        @classmethod
        def today(cls) -> date:
            return date(2027, 1, 20)

    for module in (expense, fixed_asset, fixed_asset_preview, pl):
        monkeypatch.setattr(module, "date", FixedJanuaryDate)


async def test_common_accruals_and_versioned_splits(
    db_client: AsyncClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _freeze_accounting_clock(monkeypatch)
    await _full_auth(db_client)
    seeds = await _setup_company(db_client)
    zero_rate = seeds["rates"]["Zero (0%)"]["id"]
    customer = await _create_customer(db_client)
    purchases = await _purchases(db_client, zero_rate)
    fee = await _create_expense(
        db_client, **purchases, net_amount="2.00", expense_date="2026-02-28",
        reference="Processor fee already settled",
    )
    supplier = await _create_expense(
        db_client, **purchases, net_amount="30.00", expense_date="2026-12-29",
        reference="Unpaid supplier invoice",
    )
    acquisition = await _create_expense(
        db_client, **purchases, net_amount="600.00", expense_date="2025-12-31",
        client_submission_id=str(uuid.uuid4()),
        fixed_asset={
            "asset_name": "Synthetic opening equipment", "useful_life_years": 5,
            "in_service_date": "2026-01-01", "residual_value": "0.00",
            "business_percentage": "100.000", "use_type": "FULL_BUSINESS",
        },
    )
    first = await _issue_sale(db_client, customer, zero_rate, "2026-02-02")
    december = await _issue_sale(db_client, customer, zero_rate, "2026-12-31")
    await _pay(db_client, first["id"], "120.00", payment_date="2026-02-05")

    current = _read(await db_client.get(_WORKSHEET))
    totals = current["profit_loss"]
    assert totals["revenue"] == "240.00"
    assert totals["expenses"] == "152.00"
    assert totals["profit"] == "88.00"
    assert totals["unassigned_expenses"] == "32.00"
    assert totals["fixed_asset_depreciation"] == "120.00"
    assert current["basis_status"] == "provisional" and current["allocation_version"] == 0
    asset_sources = [row for row in current["sources"] if row["kind"] == "fixed_asset_depreciation"]
    assert len(asset_sources) == 12
    assert {row["amount"] for row in asset_sources} == {"10.00"}
    assert {row["document_id"] for row in asset_sources} == {acquisition["linked_fixed_asset_id"]}
    assert {row["related_document_id"] for row in asset_sources} == {acquisition["id"]}
    assert len({row["id"] for row in asset_sources}) == 12
    assert not any(row["provisional"] for row in asset_sources)
    assert _rows(current)["depreciation"]["provisional"] is True
    assert _rows(current)["book_profit"]["amount"] == "88.00"
    assert _rows(current)["bank"]["input_status"] == "needs_input"
    assert _rows(current)["bank"]["amount"] is None
    source_by_document = _sources(current)
    assert source_by_document[december["id"]]["recognized_on"] == "2026-12-31"
    assert source_by_document[supplier["id"]]["category_id"] == purchases["category_id"]
    assert set(current["unassigned_source_ids"]) == {
        source_by_document[fee["id"]]["id"], source_by_document[supplier["id"]]["id"],
    }
    report = _read(await db_client.get(_M10))
    _assert_m10(current, report)
    await _pay(db_client, december["id"], "120.00", payment_date="2027-01-12")
    assert _read(await db_client.get(_WORKSHEET)) == current

    source = source_by_document[supplier["id"]]
    valid = _command(current, source, [
        {"row_id": "purchases", "amount": "20.00"},
        {"row_id": "other_operating_costs", "amount": "10.00"},
    ])
    invalid = _command(current, source, [
        {"row_id": "purchases", "amount": "29.99"},
        {"row_id": "sales", "amount": "-0.01"},
    ])
    failure = _read(await db_client.post(f"{_ALLOCATIONS}/preview", json=invalid), 400)
    assert failure["detail"]["code"] == "invalid_allocation"
    assert {issue["code"] for issue in failure["detail"]["issues"]} == {
        "invalid_row", "invalid_split_amount", "unbalanced_split",
    }
    for invalid_text in (20, "2e1", "20.000"):
        malformed = _command(current, source, [{"row_id": "purchases", "amount": invalid_text}])
        _read(await db_client.post(f"{_ALLOCATIONS}/preview", json=malformed), 422)
    _read(await db_client.post(
        f"{_ALLOCATIONS}/preview", json={**valid, "reason": "Unsupported\x00character"},
    ), 422)
    preview = _read(await db_client.post(f"{_ALLOCATIONS}/preview", json=valid))
    assert preview["allocation_version"] == current["allocation_version"]
    assert preview["basis_version"] == current["basis_version"]
    assert _rows(preview)["purchases"]["system_amount"] == "0.00"
    assert _rows(preview)["purchases"]["allocation_delta"] == "20.00"
    assert _rows(preview)["purchases"]["supplemental_delta"] is None
    assert _rows(preview)["purchases"]["amount"] == "20.00"
    assert _rows(preview)["purchases"]["source_ids"] == [source["id"]]
    assert preview["profit_loss"]["unassigned_expenses"] == "2.00"
    assert _read(await db_client.get(_WORKSHEET)) == current
    _read(await db_client.get(f"{_ALLOCATIONS}/1"), 404)

    saved = _read(await db_client.put(_ALLOCATIONS, json=valid))
    assert saved == {**preview, "allocation_version": 1}
    assert _filing(_read(await db_client.get(_WORKSHEET))) == saved
    assert _read(await db_client.get(_M10)) == report
    audit = _read(await db_client.get(f"{_ALLOCATIONS}/1"))
    change, = audit["changes"]
    assert audit["reason"] == valid["reason"] and audit["actor_id"] and audit["saved_at"]
    assert audit["basis_version"] == saved["basis_version"]
    assert (audit["version"], audit["previous_version"]) == (1, 0)
    assert change["previous_splits"] == [] and change["previous_mode"] == "unassigned"
    assert change["source"] == _sources(saved)[supplier["id"]]
    conflict = _read(await db_client.put(_ALLOCATIONS, json=valid), 409)["detail"]
    assert conflict["code"] == "version_conflict" and conflict["current_version"] == 1

    reset = _command(saved, source, None)
    reset_saved = _read(await db_client.put(_ALLOCATIONS, json=reset))
    assert reset_saved["allocation_version"] == 2
    assert reset_saved["unassigned_source_ids"] == current["unassigned_source_ids"]
    second_change, = _read(await db_client.get(f"{_ALLOCATIONS}/2"))["changes"]
    assert second_change["previous_mode"] == "manual"
    assert second_change["previous_splits"] == change["source"]["splits"]
    assert _read(await db_client.get(f"{_ALLOCATIONS}/1")) == audit

    _read(await db_client.put("/api/v1/company", json={
        "name": "Deposit Test Co", "base_currency": "EUR", "country_code": "BE",
    }))
    _read(await db_client.get(f"{_ALLOCATIONS}/1"), 404)
    assert _read(await db_client.get(
        f"{_ALLOCATIONS}/1", params={"edition_version": "nl-2026-v1"},
    )) == audit


async def test_empty_catalogue_availability_and_another_edition(
    db_client: AsyncClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    unauthenticated = await db_client.get(_WORKSHEET)
    assert unauthenticated.status_code == 401
    await _full_auth(db_client)
    seeds = await _setup_company(db_client)
    empty = _read(await db_client.get(_WORKSHEET))
    assert empty["availability"] == "supported" and empty["sources"] == []
    assert empty["accounting_basis"] == "empty" and empty["currency"] == "EUR"
    assert [row["id"] for row in empty["rows"]] == _ROW_IDS
    for row in empty["rows"]:
        assert row["explanation_key"] == f"incomeTax.rows.{row['id']}"
        assert row["label"] and row["parent_total"] and row["citation"]["section"]
        assert "/fisin/fisin2026/" in row["citation"]["url"]
        assert row["label_kind"] in {"official", "worksheet_detail"}
    assert _rows(empty)["sales"]["amount"] == "0.00"
    assert _rows(empty)["purchases"]["amount"] is None
    assert empty["profit_loss"]["profit"] == "0.00"
    subtotal = _rows(empty)["entrepreneur_deductions"]
    assert subtotal["input_mode"] == "derived" and subtotal["parent_total"] == "fiscal_profit_total"
    assert not subtotal["can_edit_supplement"]
    reliefs = [
        ("research_development_deduction", "Aftrek voor speur- en ontwikkelingswerk"),
        ("self_employed_deduction", "Zelfstandigenaftrek"),
        ("starter_deduction", "Startersaftrek"),
        ("disability_starter_deduction", "Startersaftrek bij arbeidsongeschiktheid"),
        ("partner_assistance_deduction", "Meewerkaftrek"),
        ("cessation_deduction", "Stakingsaftrek"),
    ]
    for section, (row_id, label) in enumerate(reliefs, start=3):
        row = _rows(empty)[row_id]
        assert row["parent_total"] == "entrepreneur_deductions" and row["label"] == label
        assert row["section"] == "fiscal" and row["sign"] == "deduct"
        assert row["citation"]["section"] == f"8.1, 8.{section}"
        assert row["label_kind"] == "official" and row["applicability"] == "requires_assessment"
        assert row["input_mode"] == "evidence_or_applicability"
        assert row["input_status"] == "needs_input" and not row["can_edit_supplement"]
    _read(await db_client.get(f"{_ALLOCATIONS}/2147483648"), 422)
    rate = seeds["rates"]["Zero (0%)"]["id"]
    customer = await _create_customer(db_client)
    await _issue_sale(db_client, customer, rate, "2026-12-31")
    await _issue_sale(db_client, customer, rate, "2027-01-02")

    for country, year, availability, years in [
        (None, 2026, "missing_country", []), ("BE", 2026, "unsupported_country", []),
        ("NL", 2027, "unavailable_year", [2026]),
    ]:
        profile = _read(await db_client.put("/api/v1/company", json={
            "name": "Filing availability", "base_currency": "EUR", "country_code": country,
        }))
        assert profile["country_code"] == country
        result = _read(await db_client.get(f"/api/v1/reports/income-tax/{year}"))
        assert result["availability"] == availability
        assert result["availability_key"] == f"incomeTax.availability.{availability}"
        assert result["country_code"] == country and result["available_years"] == years
        assert result["rows"] == result["sources"] == []
        assert result["edition"] is result["allocation_version"] is result["basis_version"] is None
        assert result["profit_loss"]["revenue"] == "120.00"

    foreign_sales = income_tax_catalogue.NL_2026.rows[0].model_copy(update={
        "id": "be_sales", "label": "Chiffre d’affaires témoin",
        "explanation_key": "incomeTax.rows.be_sales", "parent_total": "be_profit",
    })
    foreign_result = income_tax_catalogue.NL_2026.rows[_ROW_IDS.index("book_profit")].model_copy(
        update={
            "id": "be_profit", "label": "Résultat comptable témoin",
            "explanation_key": "incomeTax.rows.be_profit",
        },
    )
    belgian_test_edition = income_tax_catalogue.Edition(
        identity=IncomeTaxEdition(country_code="BE", year=2026, version="be-2026-test-v1"),
        rows=(foreign_sales, foreign_result), automatic_rows={"invoice": "be_sales"},
        required_rows={}, book_profit_row_id="be_profit",
    )
    monkeypatch.setattr(income_tax_catalogue, "EDITION_REGISTRY", (
        *income_tax_catalogue.EDITION_REGISTRY, belgian_test_edition,
    ))
    _read(await db_client.put("/api/v1/company", json={
        "name": "Filing availability", "base_currency": "EUR", "country_code": "BE",
    }))
    alternate = _read(await db_client.get(_WORKSHEET))
    assert alternate["availability"] == "supported"
    assert alternate["edition"] == {
        "country_code": "BE", "year": 2026, "version": "be-2026-test-v1",
    }
    assert [(row["id"], row["label"], row["amount"]) for row in alternate["rows"]] == [
        ("be_sales", "Chiffre d’affaires témoin", "120.00"),
        ("be_profit", "Résultat comptable témoin", "120.00"),
    ]
    assert alternate["sources"][0]["splits"] == [{"row_id": "be_sales", "amount": "120.00"}]


async def test_credit_chains_external_sales_and_mileage_share_the_report_basis(
    db_client: AsyncClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _freeze_accounting_clock(monkeypatch)
    storage = MemoryStorage()
    monkeypatch.setattr(external_sales_api, "get_storage", lambda: storage)
    await _full_auth(db_client)
    seeds = await _setup_company(db_client)
    pre_quote = await _additional_formal_quote(db_client, seeds)
    pre_advance = await _issued_advance(db_client, pre_quote["id"], "50")
    pre_credit = await _issue_full_credit(db_client, pre_advance["id"], invoice_date="2026-03-01")
    pre_final = await _issued_final(db_client, pre_quote["id"], invoice_date="2026-04-01")

    post_quote = await _additional_formal_quote(db_client, seeds)
    post_advance = await _issued_advance(db_client, post_quote["id"], "50")
    post_final = await _issued_final(db_client, post_quote["id"], invoice_date="2026-04-01")
    post_credit = await _issue_full_credit(db_client, post_advance["id"], invoice_date="2026-05-01")

    platform = _read(await db_client.post(
        "/api/v1/external-sales-sources", json={"name": "Synthetic source", "kind": "PLATFORM"},
    ), 201)
    sale_body = {
        "source_id": platform["id"], "original_number": "SYNTHETIC-EXT-2026",
        "document_date": "2026-06-07", "tax_summaries": [{
            "treatment_id": seeds["treatments"]["NL_DOMESTIC"]["id"],
            "rate_id": seeds["rates"]["Zero (0%)"]["id"],
            "net_amount": "25.005", "vat_amount": "0",
        }],
    }
    sale = _read(await db_client.post("/api/v1/external-sales", json=sale_body), 201)
    pending_sale = _read(await db_client.post(
        "/api/v1/external-sales", json={**sale_body, "original_number": "PENDING-SYNTHETIC"},
    ), 201)
    sale_url = f"/api/v1/external-sales/{sale['id']}"
    upload = _read(await db_client.post(f"{sale_url}/files", files=[(
        "files", ("original.pdf", b"%PDF-1.7\nsynthetic held evidence", "application/pdf"),
    )]))
    calculation = _read(await db_client.post(
        f"{sale_url}/calculate", json={"expected_version": upload["version"]},
    ))
    _read(await db_client.post(
        f"{sale_url}/confirm", json={"expected_version": calculation["expected_version"]},
    ))
    trip = await _create_trip(db_client)
    report = _read(await db_client.get(_WORKSHEET))
    source_by_document = _sources(report)
    assert set(source_by_document) == {
        pre_final["id"], post_final["id"], post_credit["id"], sale["id"], trip["expense_id"],
    }
    assert {pre_advance["id"], pre_credit["id"], pending_sale["id"]}.isdisjoint(source_by_document)
    credit = source_by_document[post_credit["id"]]
    assert credit["amount"] == "-50.00" and credit["kind"] == "invoice_credit"
    assert credit["related_document_id"] == post_advance["id"]
    assert source_by_document[sale["id"]]["amount"] == "25.01"
    mileage = source_by_document[trip["expense_id"]]
    assert mileage["kind"] == "mileage" and mileage["related_document_id"] == trip["id"]
    assert mileage["splits"] == [{"row_id": "other_operating_costs", "amount": "6.25"}]
    assert report["profit_loss"]["profit"] == "168.76"
    _assert_m10(report, _read(await db_client.get(_M10)))

    move_credit = _command(report, credit, [{"row_id": "other_operating_income", "amount": "-50"}])
    preview = _read(await db_client.post(f"{_ALLOCATIONS}/preview", json=move_credit))
    assert preview["profit_loss"] == report["profit_loss"]
    assert _rows(preview)["sales"]["allocation_delta"] == "50.00"
    assert _rows(preview)["other_operating_income"]["amount"] == "-50.00"


async def test_concurrent_save_basis_refresh_and_runtime_isolation(
    db_client: AsyncClient,
    runtime_session_maker: async_sessionmaker[AsyncSession],
    admin_session_maker: async_sessionmaker[AsyncSession],
) -> None:
    await _full_auth(db_client)
    seeds = await _setup_company(db_client)
    purchase_fields = await _purchases(db_client, seeds["rates"]["Zero (0%)"]["id"])
    bill = await _create_expense(db_client, **purchase_fields, net_amount="30.00")
    worksheet = _read(await db_client.get(_WORKSHEET))
    source = _sources(worksheet)[bill["id"]]
    split = _command(worksheet, source, [{"row_id": "purchases", "amount": "30"}])
    results = await asyncio.gather(
        db_client.put(_ALLOCATIONS, json=split), db_client.put(_ALLOCATIONS, json=split),
    )
    assert sorted(result.status_code for result in results) == [200, 409]
    winner = next(result.json() for result in results if result.status_code == 200)
    conflict = next(result.json()["detail"] for result in results if result.status_code == 409)
    assert conflict["code"] == "version_conflict" and conflict["current_version"] == 1
    original_audit = _read(await db_client.get(f"{_ALLOCATIONS}/1"))

    ready_to_save = _command(winner, source, [{"row_id": "other_operating_costs", "amount": "30"}])
    _read(await db_client.post(f"{_ALLOCATIONS}/preview", json=ready_to_save))
    _read(await db_client.put(f"/api/v1/expenses/{bill['id']}", json={
        **purchase_fields, "expense_date": bill["expense_date"], "net_amount": "40.00",
    }))
    basis_error = _read(await db_client.put(_ALLOCATIONS, json=ready_to_save), 409)["detail"]
    assert basis_error["code"] == "basis_conflict" and basis_error["current_version"] == 1
    changed = _read(await db_client.get(_WORKSHEET))
    assert changed["basis_version"] == basis_error["current_basis"]
    corrected_source = _sources(changed)[bill["id"]]
    assert corrected_source["allocation_mode"] == "unassigned"
    assert corrected_source["can_restore_automatic"] is True
    assert corrected_source["amount"] == changed["profit_loss"]["unassigned_expenses"] == "40.00"
    assert _read(await db_client.get(f"{_ALLOCATIONS}/1")) == original_audit
    reset = _command(changed, corrected_source, None)
    reset_preview = _read(await db_client.post(f"{_ALLOCATIONS}/preview", json=reset))
    assert _sources(reset_preview)[bill["id"]]["can_restore_automatic"] is False
    reset_saved = _read(await db_client.put(_ALLOCATIONS, json=reset))
    assert reset_saved == {**reset_preview, "allocation_version": 2}
    assert _filing(_read(await db_client.get(_WORKSHEET))) == reset_saved
    reset_change, = _read(await db_client.get(f"{_ALLOCATIONS}/2"))["changes"]
    assert reset_change["previous_mode"] == "unassigned"
    assert reset_change["previous_can_restore_automatic"] is True
    assert reset_change["source"] == _sources(reset_saved)[bill["id"]]

    async with admin_session_maker() as admin:
        other = Company(name="Other isolated company", base_currency="EUR", country_code="NL")
        admin.add(other)
        await admin.flush()
        other_id = other.id
        await admin.commit()

    async with runtime_session_maker() as runtime:
        query = select(IncomeTaxAllocationRevisionRecord.version)
        assert (await runtime.scalars(query)).all() == []
        await set_rls_company(runtime, other_id)
        assert (await runtime.scalars(query)).all() == []
        await set_rls_company(runtime, uuid.UUID(seeds["company_id"]))
        assert sorted((await runtime.scalars(query)).all()) == [1, 2]
        with pytest.raises(DBAPIError):
            await runtime.execute(text(
                "UPDATE income_tax_allocation_revision SET reason = 'edited'"
            ))


async def test_supplements_preview_and_save_with_source_allocations(
    db_client: AsyncClient,
) -> None:
    await _full_auth(db_client)
    seeds = await _setup_company(db_client)
    zero_rate = seeds["rates"]["Zero (0%)"]["id"]
    sale = await _issue_sale(db_client, await _create_customer(db_client), zero_rate, "2026-03-01")
    purchase_fields = await _purchases(db_client, zero_rate)
    bill = await _create_expense(db_client, **purchase_fields, net_amount="30.00")
    initial = _read(await db_client.get(_WORKSHEET))
    native = _read(await db_client.get(_M10))
    bill_source = _sources(initial)[bill["id"]]
    command = _command(initial, bill_source, [{"row_id": "purchases", "amount": "30"}])
    assert _rows(initial)["stock_change"]["input_status"] == "needs_input"
    not_applicable = {"kind": "not_applicable", "source_reference": "2026 payroll review"}
    command["supplement_edits"] = [
        _supplement("financial_income", "12", "Statement, interest entry 418"),
        _supplement("stock_change", "-7", "Inventory statement, year-end movement"),
        _supplement("other_operating_costs", "-2", "Receipt 2026-A, cost reversal"),
        _supplement("financial_costs", "0", "Statement, confirmed fees total"),
        {"row_id": "personnel", "decision": not_applicable},
    ]
    for invalid, code in [
        ([_supplement("bank", "10", "Balance in statement")], "invalid_supplement"),
        ([_supplement("sme_exemption", "10", "Check tax calculation")], "invalid_supplement"),
        (
            [{"row_id": "purchases", "decision": not_applicable}],
            "not_applicable_with_native_amount",
        ),
        ([_supplement("financial_income", "12", sale["invoice_number"])], "duplicate_evidence"),
        ([
            _supplement("other_operating_income", "12", "Statement   item 1"),
            _supplement("financial_income", "12", "statement item 1"),
        ], "duplicate_evidence"),
    ]:
        error = _read(await db_client.put(
            _ALLOCATIONS, json={**command, "supplement_edits": invalid},
        ), 400)
        assert {issue["code"] for issue in error["detail"]["issues"]} == {code}
    assert _read(await db_client.get(_WORKSHEET)) == initial

    preview = _read(await db_client.post(f"{_ALLOCATIONS}/preview", json=command))
    rows = _rows(preview)
    assert rows["purchases"]["allocation_delta"] == "30.00"
    assert rows["purchases"]["supplemental_delta"] is None
    assert rows["financial_income"]["system_amount"] == "0.00"
    assert rows["financial_income"]["supplemental_delta"] == "12.00"
    assert rows["stock_change"]["amount"] == "-7.00"
    assert rows["financial_costs"]["input_status"] == "confirmed_zero"
    assert rows["financial_costs"]["amount"] == "0.00"
    assert rows["personnel"]["input_status"] == "not_applicable"
    assert rows["personnel"]["amount"] is None
    totals = preview["profit_loss"]
    assert totals["supplemental_revenue"] == "5.00"
    assert totals["supplemental_expenses"] == "-2.00"
    assert totals["supplemental_profit_delta"] == "7.00"
    assert totals["profit"] == rows["book_profit"]["system_amount"] == "90.00"
    assert totals["period_result"] == rows["book_profit"]["amount"] == "97.00"
    assert _read(await db_client.get(_WORKSHEET)) == initial
    saved = _read(await db_client.put(_ALLOCATIONS, json=command))
    assert saved == {**preview, "allocation_version": 1}
    assert _filing(_read(await db_client.get(_WORKSHEET))) == saved
    assert _read(await db_client.get(_M10)) == native
    first_audit = _read(await db_client.get(f"{_ALLOCATIONS}/1"))
    decisions = {item["row_id"]: item for item in first_audit["supplement_changes"]}
    assert decisions["financial_income"] == {
        "row_id": "financial_income", "previous_decision": None,
        "decision": rows["financial_income"]["supplement"],
    }

    later_bill = await _create_expense(
        db_client, **purchase_fields, net_amount="8.00", reference="Receipt 2026-A, cost reversal",
    )
    changed = _read(await db_client.get(_WORKSHEET))
    stale = _rows(changed)["other_operating_costs"]
    assert stale["supplement_needs_review"] and stale["supplement"] is not None
    assert stale["supplemental_delta"] is None
    staff_source = _sources(changed)[later_bill["id"]]
    second = _command(changed, staff_source, [{"row_id": "personnel", "amount": "8.00"}])
    second["supplement_edits"] = [{"row_id": "stock_change", "decision": None}]
    changed = _read(await db_client.put(_ALLOCATIONS, json=second))
    staff = _rows(changed)["personnel"]
    assert staff["input_status"] == "calculated" and staff["supplement_needs_review"]
    assert staff["amount"] == "8.00"
    assert _rows(changed)["stock_change"]["input_status"] == "needs_input"
    second_audit = _read(await db_client.get(f"{_ALLOCATIONS}/2"))
    change, = second_audit["supplement_changes"]
    assert change["previous_decision"] == rows["stock_change"]["supplement"]
    assert change["decision"] is None
    assert _read(await db_client.get(f"{_ALLOCATIONS}/1")) == first_audit


async def test_same_edition_version_keeps_country_specific_history(
    db_client: AsyncClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _full_auth(db_client)
    seeds = await _setup_company(db_client)
    rate = seeds["rates"]["Zero (0%)"]["id"]
    sale = await _issue_sale(db_client, await _create_customer(db_client), rate, "2026-04-01")
    nl = _read(await db_client.get(_WORKSHEET))
    source = _sources(nl)[sale["id"]]
    nl_command = _command(nl, source, [{"row_id": "financial_income", "amount": "120"}])
    nl_command["supplement_edits"] = [_supplement("stock_change", "5", "NL inventory evidence")]
    saved_nl = _read(await db_client.put(_ALLOCATIONS, json=nl_command))
    audit_nl = _read(await db_client.get(f"{_ALLOCATIONS}/1"))

    catalogue = income_tax_catalogue.NL_2026
    alternate = income_tax_catalogue.Edition(
        identity=IncomeTaxEdition(country_code="BE", year=2026, version=catalogue.identity.version),
        rows=catalogue.rows,
        automatic_rows=catalogue.automatic_rows,
        required_rows=catalogue.required_rows,
        book_profit_row_id=catalogue.book_profit_row_id,
    )
    monkeypatch.setattr(income_tax_catalogue, "EDITION_REGISTRY", (catalogue, alternate))
    _read(await db_client.put("/api/v1/company", json={
        "name": "Shared edition token", "base_currency": "EUR", "country_code": "BE",
    }))
    be = _read(await db_client.get(_WORKSHEET))
    assert be["edition"] == {**nl["edition"], "country_code": "BE"}
    assert be["allocation_version"] == 0 and be["basis_version"] != nl["basis_version"]
    assert _rows(be)["stock_change"]["supplement"] is None
    assert _sources(be)[sale["id"]]["allocation_mode"] == "automatic"
    url = f"{_ALLOCATIONS}/1"
    _read(await db_client.get(url), 404)
    selector = {"edition_version": catalogue.identity.version}
    assert _read(await db_client.get(url, params=selector), 409)["detail"]["code"] == (
        "ambiguous_edition"
    )
    assert _read(await db_client.get(url, params={**selector, "country_code": "NL"})) == audit_nl

    be_command = _command(be, source, [{"row_id": "other_operating_income", "amount": "120"}])
    be_command["supplement_edits"] = [_supplement("stock_change", "8", "BE inventory evidence")]
    saved_be = _read(await db_client.put(_ALLOCATIONS, json=be_command))
    assert saved_be["allocation_version"] == saved_nl["allocation_version"] == 1
    assert _rows(saved_be)["stock_change"]["amount"] == "8.00"
    assert _read(await db_client.get(url))["edition"]["country_code"] == "BE"
    assert _read(await db_client.get(url, params={**selector, "country_code": "NL"})) == audit_nl
    _read(await db_client.put("/api/v1/company", json={
        "name": "Shared edition token", "base_currency": "EUR", "country_code": "NL",
    }))
    assert _filing(_read(await db_client.get(_WORKSHEET))) == saved_nl


async def test_currency_basis_tracks_recognized_document_snapshots(db_client: AsyncClient) -> None:
    await _full_auth(db_client)
    seeds = await _setup_company(db_client)
    rate = seeds["rates"]["Zero (0%)"]["id"]
    customer = await _create_customer(db_client)
    await _issue_sale(db_client, customer, rate, "2026-04-01")
    initial = _read(await db_client.get(_WORKSHEET))
    assert initial["currency"] == "EUR" and initial["accounting_basis"] == "supported"
    assert initial["sources"][0]["currency"] == "EUR"
    _read(await db_client.put("/api/v1/company", json={
        "name": "Currency changed", "base_currency": "USD", "country_code": "NL",
    }))
    assert _read(await db_client.get(_WORKSHEET)) == initial

    fields = await _purchases(db_client, rate)
    usd_bill = await _create_expense(db_client, **fields, net_amount="30.00")
    assert usd_bill["currency"] == "USD"
    mixed = _read(await db_client.get(_WORKSHEET))
    assert mixed["currency"] is None and mixed["accounting_basis"] == "mixed_currency"
    assert mixed["profit_loss"] is mixed["basis_version"] is mixed["allocation_version"] is None
    assert mixed["sources"] == mixed["rows"] == []
    command = {
        "expected_version": 0, "expected_basis": initial["basis_version"], "reason": "Evidence",
        "supplement_edits": [_supplement("financial_income", "5", "Statement entry")],
    }
    for verb, path in [(db_client.post, f"{_ALLOCATIONS}/preview"), (db_client.put, _ALLOCATIONS)]:
        conflict = _read(await verb(path, json=command), 409)["detail"]
        assert conflict["code"] == "accounting_basis_unavailable"
    assert _read(await db_client.get(_M10))["profit"] == "90.00"
    _read(await db_client.get(f"{_ALLOCATIONS}/1"), 404)


async def test_single_unsupported_currency_keeps_generic_amounts(db_client: AsyncClient) -> None:
    await _full_auth(db_client)
    seeds = await _setup_company(db_client)
    _read(await db_client.put("/api/v1/company", json={
        "name": "USD books", "base_currency": "USD", "country_code": "NL",
    }))
    rate = seeds["rates"]["Zero (0%)"]["id"]
    await _issue_sale(db_client, await _create_customer(db_client), rate, "2026-04-01")
    result = _read(await db_client.get(_WORKSHEET))
    assert result["accounting_basis"] == "unsupported_currency" and result["currency"] == "USD"
    assert result["availability"] == "supported"
    assert result["allocation_version"] is result["basis_version"] is None
    assert result["sources"] == result["rows"] == []
    assert result["profit_loss"]["period_result"] is None
    assert result["profit_loss"]["supplemental_profit_delta"] is None
    _assert_m10(result, _read(await db_client.get(_M10)))

    _read(await db_client.put("/api/v1/company", json={
        "name": "USD books", "base_currency": "USD", "country_code": "US",
    }))
    no_edition = _read(await db_client.get(_WORKSHEET))
    assert no_edition["availability"] == "unsupported_country" and no_edition["edition"] is None
    assert no_edition["accounting_basis"] == "unsupported_currency"
    assert no_edition["currency"] == "USD" and no_edition["profit_loss"] == result["profit_loss"]
    empty_no_edition = _read(await db_client.get("/api/v1/reports/income-tax/2027"))
    assert empty_no_edition["accounting_basis"] == "empty" and empty_no_edition["currency"] == "EUR"
    assert empty_no_edition["profit_loss"]["profit"] == "0.00"


@pytest.mark.parametrize("document_currency", ["USD", "EUR"])
async def test_selected_edition_defines_accounting_currency(
    db_client: AsyncClient, monkeypatch: pytest.MonkeyPatch, document_currency: str,
) -> None:
    await _full_auth(db_client)
    seeds = await _setup_company(db_client)
    test_edition = replace(
        income_tax_catalogue.NL_2026,
        identity=IncomeTaxEdition(country_code="US", year=2026, version="us-2026-test-v1"),
        accounting_currency="USD",
    )
    monkeypatch.setattr(income_tax_catalogue, "EDITION_REGISTRY", (
        *income_tax_catalogue.EDITION_REGISTRY, test_edition,
    ))
    _read(await db_client.put("/api/v1/company", json={
        "name": "Synthetic US books", "base_currency": document_currency, "country_code": "US",
    }))
    empty = _read(await db_client.get(_WORKSHEET))
    assert empty["edition"] == test_edition.identity.model_dump()
    assert empty["accounting_basis"] == "empty" and empty["currency"] == "USD"
    assert empty["sources"] == [] and _rows(empty)["sales"]["amount"] == "0.00"
    assert empty["allocation_version"] == 0 and empty["basis_version"]

    rate = seeds["rates"]["Zero (0%)"]["id"]
    sale = await _issue_sale(db_client, await _create_customer(db_client), rate, "2026-04-01")
    assert sale["currency"] == document_currency
    _read(await db_client.put("/api/v1/company", json={
        "name": "Synthetic US books",
        "base_currency": "EUR" if document_currency == "USD" else "USD",
        "country_code": "US",
    }))
    result = _read(await db_client.get(_WORKSHEET))
    assert result["availability"] == "supported" and result["edition"] == empty["edition"]
    assert result["currency"] == document_currency
    _assert_m10(result, _read(await db_client.get(_M10)))
    if document_currency == "USD":
        assert result["accounting_basis"] == "supported"
        assert result["allocation_version"] == 0
        assert result["basis_version"] != empty["basis_version"]
        source = _sources(result)[sale["id"]]
        assert source["currency"] == "USD" and source["amount"] == "120.00"
        assert source["splits"] == [{"row_id": "sales", "amount": "120.00"}]
        assert _rows(result)["book_profit"]["amount"] == "120.00"
        assert result["profit_loss"]["period_result"] == "120.00"
    else:
        assert result["accounting_basis"] == "unsupported_currency"
        assert result["allocation_version"] is result["basis_version"] is None
        assert result["sources"] == result["rows"] == []
        assert result["profit_loss"]["profit"] == "120.00"
        assert result["profit_loss"]["period_result"] is None
