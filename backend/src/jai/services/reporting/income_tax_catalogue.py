"""Income-tax edition registration and the NL 2026 worksheet catalogue."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from jai.schemas.income_tax import (
    IncomeTaxAvailability,
    IncomeTaxCitation,
    IncomeTaxEdition,
    IncomeTaxInputMode,
    IncomeTaxRowDefinition,
    IncomeTaxRowSection,
    IncomeTaxRowSign,
    IncomeTaxSourceKind,
)

_NL_2026_GUIDANCE = "https://www.belastingdienst.nl/wps/wcm/connect/fisin/fisin2026/"
_ANNUAL = _NL_2026_GUIDANCE + "winst_en_verliesrekening_en_balans"
_PROFIT = _NL_2026_GUIDANCE + "winst_uit_onderneming"
_DEDUCTIONS = _NL_2026_GUIDANCE + "ondernemersaftrek_en_investeringsaftrek"


@dataclass(frozen=True, slots=True)
class Edition:
    identity: IncomeTaxEdition
    rows: tuple[IncomeTaxRowDefinition, ...]
    # Recognized sources without a proven classification remain available for review.
    automatic_rows: dict[IncomeTaxSourceKind, str]
    # Some source kinds have a single accounting destination within an edition.
    required_rows: dict[IncomeTaxSourceKind, str]
    book_profit_row_id: str | None = None
    accounting_currency: str = "EUR"


@dataclass(frozen=True, slots=True)
class EditionResolution:
    country_code: str | None
    status: IncomeTaxAvailability
    available_years: tuple[int, ...] = ()
    edition: Edition | None = None


def _row(
    id_: str,
    label: str,
    section: IncomeTaxRowSection,
    sign: IncomeTaxRowSign,
    mode: IncomeTaxInputMode,
    parent: str,
    url: str,
    reference: str,
    *,
    verified: bool = False,
    always: bool = False,
) -> IncomeTaxRowDefinition:
    applicability: Literal["always", "when_relevant", "requires_assessment"] = (
        "always" if always else "requires_assessment" if section == "fiscal" else "when_relevant"
    )
    return IncomeTaxRowDefinition(
        id=id_,
        label=label,
        section=section,
        label_kind="official" if verified else "worksheet_detail",
        explanation_key=f"incomeTax.rows.{id_}",
        applicability=applicability,
        citation=IncomeTaxCitation(url=url, section=reference),
        sign=sign,
        input_mode=mode,
        parent_total=parent,
    )


def _pnl(
    id_: str,
    label: str,
    sign: IncomeTaxRowSign,
    reference: str,
    *,
    verified: bool = False,
    always: bool = False,
    mode: IncomeTaxInputMode = "allocation",
) -> IncomeTaxRowDefinition:
    return _row(
        id_, label, "profit_loss", sign, mode, "book_profit", _ANNUAL, reference,
        verified=verified, always=always,
    )


def _asset(
    id_: str,
    label: str,
    reference: str,
    *,
    derived: bool = False,
    verified: bool = False,
) -> IncomeTaxRowDefinition:
    mode: IncomeTaxInputMode = "derived_or_evidence" if derived else "evidence_or_applicability"
    return _row(
        id_, label, "assets", "balance", mode, "assets_total", _ANNUAL, reference,
        verified=verified,
    )


def _liability(
    id_: str,
    label: str,
    reference: str,
    *,
    parent: str = "liabilities_equity_total",
    verified: bool = False,
) -> IncomeTaxRowDefinition:
    return _row(
        id_, label, "liabilities_equity", "balance", "evidence_or_applicability",
        parent, _ANNUAL, reference, verified=verified,
    )


def _equity(
    id_: str,
    label: str,
    sign: IncomeTaxRowSign,
    mode: IncomeTaxInputMode,
    parent: str,
    url: str,
    reference: str,
    *,
    verified: bool = False,
) -> IncomeTaxRowDefinition:
    return _row(
        id_, label, "equity_reconciliation", sign, mode, parent, url, reference,
        verified=verified, always=True,
    )


def _fiscal(
    id_: str,
    label: str,
    sign: IncomeTaxRowSign,
    url: str,
    reference: str,
    *,
    parent: str = "fiscal_profit_total",
    verified: bool = False,
    mode: IncomeTaxInputMode = "evidence_or_applicability",
) -> IncomeTaxRowDefinition:
    return _row(
        id_, label, "fiscal", sign, mode, parent, url, reference, verified=verified,
    )


def _entrepreneur_relief(id_: str, label: str, section: str) -> IncomeTaxRowDefinition:
    return _fiscal(
        id_, label, "deduct", _DEDUCTIONS, f"8.1, {section}",
        parent="entrepreneur_deductions", verified=True,
    )


NL_2026 = Edition(
    identity=IncomeTaxEdition(country_code="NL", year=2026, version="nl-2026-v1"),
    accounting_currency="EUR",
    rows=(
        _pnl("sales", "Omzet", "add", "7.1", always=True),
        _pnl(
            "stock_change", "Voorraadmutatie", "add", "7.3, 7.6.2",
            mode="evidence_or_applicability",
        ),
        _pnl("other_operating_income", "Overige bedrijfsopbrengsten", "add", "7.1"),
        _pnl("financial_income", "Financiële opbrengsten", "add", "7.1"),
        _pnl("extraordinary_income", "Buitengewone baten", "add", "7.1"),
        _pnl("purchases", "Inkopen", "deduct", "7.5, 7.6.2"),
        _pnl("subcontracting", "Uitbesteed werk", "deduct", "7.5"),
        _pnl("personnel", "Personeelskosten", "deduct", "7.2, 7.5"),
        _pnl("depreciation", "Afschrijvingen", "deduct", "7.4", verified=True),
        _pnl("other_operating_costs", "Overige bedrijfskosten", "deduct", "7.5"),
        _pnl("financial_costs", "Financiële kosten", "deduct", "7.5"),
        _pnl("extraordinary_costs", "Buitengewone lasten", "deduct", "7.1"),
        _asset("intangibles", "Immateriële vaste activa", "7.6", verified=True),
        _asset("equipment", "Materiële vaste activa", "7.6.1", derived=True, verified=True),
        _asset("financial_assets", "Financiële vaste activa", "7.6", verified=True),
        _asset("inventory", "Voorraden", "7.6.2", verified=True),
        _asset("work_in_progress", "Onderhanden werk", "7.3, 7.6.2", verified=True),
        _asset("trade_debtors", "Handelsdebiteuren", "7.6", derived=True),
        _asset("vat_receivable", "Te ontvangen omzetbelasting", "7.6"),
        _asset("other_receivables", "Overige vorderingen", "7.6"),
        _asset("securities", "Effecten", "7.6", verified=True),
        _asset("bank", "Banktegoeden", "7.6", derived=True),
        _asset("cash", "Kasgeld", "7.6"),
        _asset("psp_in_transit", "Tegoeden bij betaaldienstverleners", "7.6"),
        _liability("capital", "Eigen vermogen", "7.7.1", parent="equity_total", verified=True),
        _liability("reserves", "Reserves", "7.7.1, 7.7.2", parent="equity_total"),
        _liability("provisions", "Voorzieningen", "7.7.3", verified=True),
        _liability("long_term_debt", "Langlopende schulden", "7.7", verified=True),
        _liability("trade_creditors", "Handelscrediteuren", "7.7"),
        _liability("vat_payable", "Te betalen omzetbelasting", "7.7"),
        _liability("other_current_debt", "Overige kortlopende schulden", "7.7"),
        _equity(
            "owner_contributions", "Privéstortingen", "deduct", "derived_or_evidence",
            "equity_result", _PROFIT, "6.4.2", verified=True,
        ),
        _equity(
            "owner_drawings", "Privéonttrekkingen", "add", "derived_or_evidence",
            "equity_result", _PROFIT, "6.4.1", verified=True,
        ),
        _equity(
            "equity_result", "Resultaat volgens vermogensvergelijking", "signed", "derived",
            "equity_reconciliation", _PROFIT, "6.4",
        ),
        _equity(
            "book_profit", "Boekwinst volgens winst-en-verliesrekening", "signed", "derived",
            "equity_reconciliation", _ANNUAL, "7.1",
        ),
        _fiscal("private_use", "Correctie privégebruik", "add", _PROFIT, "6.4.1"),
        _fiscal("disallowed_costs", "Correctie niet-aftrekbare kosten", "add", _ANNUAL, "7.5"),
        _fiscal("reserve_adjustment", "Mutaties fiscale reserves", "signed", _ANNUAL, "7.7.1"),
        _fiscal(
            "investment_deduction", "Investeringsaftrek", "deduct", _DEDUCTIONS, "8.2",
            verified=True,
        ),
        _fiscal(
            "investment_recapture", "Desinvesteringsbijtelling", "add", _DEDUCTIONS, "8.2",
            verified=True,
        ),
        _fiscal(
            "entrepreneur_deductions", "Ondernemersaftrek", "deduct", _DEDUCTIONS, "8.1, 8.3–8.9",
            verified=True, mode="derived",
        ),
        _entrepreneur_relief(
            "research_development_deduction", "Aftrek voor speur- en ontwikkelingswerk", "8.3",
        ),
        _entrepreneur_relief("self_employed_deduction", "Zelfstandigenaftrek", "8.4"),
        _entrepreneur_relief("starter_deduction", "Startersaftrek", "8.5"),
        _entrepreneur_relief(
            "disability_starter_deduction", "Startersaftrek bij arbeidsongeschiktheid", "8.6",
        ),
        _entrepreneur_relief("partner_assistance_deduction", "Meewerkaftrek", "8.7"),
        _entrepreneur_relief("cessation_deduction", "Stakingsaftrek", "8.8"),
        _fiscal(
            "sme_exemption", "Mkb-winstvrijstelling", "signed", _DEDUCTIONS, "8.10", verified=True,
        ),
    ),
    book_profit_row_id="book_profit",
    automatic_rows={
        "invoice": "sales",
        "invoice_credit": "sales",
        "external_sale": "sales",
        "mileage": "other_operating_costs",
        "fixed_asset_depreciation": "depreciation",
    },
    required_rows={
        "mileage": "other_operating_costs",
        "fixed_asset_depreciation": "depreciation",
    },
)

EDITION_REGISTRY: tuple[Edition, ...] = (NL_2026,)


def countries_with_edition_version(year: int, version: str) -> set[str]:
    return {
        edition.identity.country_code
        for edition in EDITION_REGISTRY
        if edition.identity.year == year and edition.identity.version == version
    }


def resolve_edition(country_code: str | None, year: int) -> EditionResolution:
    country = country_code.strip().upper() if country_code else None
    if not country:
        return EditionResolution(None, "missing_country")
    country_editions = tuple(ed for ed in EDITION_REGISTRY if ed.identity.country_code == country)
    if not country_editions:
        return EditionResolution(country, "unsupported_country")
    available_years = tuple(sorted({ed.identity.year for ed in country_editions}))
    for edition in country_editions:
        if edition.identity.year == year:
            return EditionResolution(country, "supported", available_years, edition)
    return EditionResolution(country, "unavailable_year", available_years)
