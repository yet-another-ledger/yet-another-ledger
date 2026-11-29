"""ISO 13616 registration formats for bank account identities."""

import re

# SWIFT IBAN Registry, Release 103 (September 2026), section 2.
# https://www.swift.com/sites/default/files/files/iban-registry_4.pdf
# Patterns cover the BBAN after the country code and check digits.
_BBAN_PATTERNS = {
    "AD": r"[0-9]{8}[A-Z0-9]{12}",
    "AE": r"[0-9]{19}",
    "AL": r"[0-9]{8}[A-Z0-9]{16}",
    "AT": r"[0-9]{16}",
    "AZ": r"[A-Z]{4}[A-Z0-9]{20}",
    "BA": r"[0-9]{16}",
    "BE": r"[0-9]{12}",
    "BG": r"[A-Z]{4}[0-9]{6}[A-Z0-9]{8}",
    "BH": r"[A-Z]{4}[A-Z0-9]{14}",
    "BI": r"[0-9]{23}",
    "BR": r"[A-Z0-9]{8}[0-9]{15}[A-Z0-9]{2}",
    "BY": r"[A-Z0-9]{4}[0-9]{4}[A-Z0-9]{16}",
    "CH": r"[0-9]{5}[A-Z0-9]{12}",
    "CR": r"[0-9]{18}",
    "CY": r"[0-9]{8}[A-Z0-9]{16}",
    "CZ": r"[0-9]{20}",
    "DE": r"[0-9]{18}",
    "DJ": r"[0-9]{23}",
    "DK": r"[0-9]{14}",
    "DO": r"[A-Z0-9]{4}[0-9]{20}",
    "EE": r"[0-9]{16}",
    "EG": r"[0-9]{25}",
    "ES": r"[0-9]{20}",
    "FI": r"[0-9]{14}",
    "FK": r"[A-Z]{2}[0-9]{12}",
    "FO": r"[0-9]{14}",
    "FR": r"[0-9]{10}[A-Z0-9]{11}[0-9]{2}",
    "GB": r"[A-Z]{4}[0-9]{14}",
    "GE": r"[A-Z]{2}[0-9]{16}",
    "GI": r"[A-Z]{4}[A-Z0-9]{15}",
    "GL": r"[0-9]{14}",
    "GR": r"[0-9]{7}[A-Z0-9]{16}",
    "GT": r"[A-Z0-9]{24}",
    "HN": r"[A-Z]{4}[0-9]{20}",
    "HR": r"[0-9]{17}",
    "HU": r"[0-9]{24}",
    "IE": r"[A-Z]{4}[0-9]{14}",
    "IL": r"[0-9]{19}",
    "IQ": r"[A-Z]{4}[0-9]{15}",
    "IS": r"[0-9]{22}",
    "IT": r"[A-Z][0-9]{10}[A-Z0-9]{12}",
    "JO": r"[A-Z]{4}[0-9]{4}[A-Z0-9]{18}",
    "KW": r"[A-Z]{4}[A-Z0-9]{22}",
    "KZ": r"[0-9]{3}[A-Z0-9]{13}",
    "LB": r"[0-9]{4}[A-Z0-9]{20}",
    "LC": r"[A-Z]{4}[A-Z0-9]{24}",
    "LI": r"[0-9]{5}[A-Z0-9]{12}",
    "LT": r"[0-9]{16}",
    "LU": r"[0-9]{3}[A-Z0-9]{13}",
    "LV": r"[A-Z]{4}[A-Z0-9]{13}",
    "LY": r"[0-9]{21}",
    "MC": r"[0-9]{10}[A-Z0-9]{11}[0-9]{2}",
    "MD": r"[A-Z0-9]{20}",
    "ME": r"[0-9]{18}",
    "MK": r"[0-9]{3}[A-Z0-9]{10}[0-9]{2}",
    "MN": r"[0-9]{16}",
    "MR": r"[0-9]{23}",
    "MT": r"[A-Z]{4}[0-9]{5}[A-Z0-9]{18}",
    "MU": r"[A-Z]{4}[0-9]{19}[A-Z]{3}",
    "NI": r"[A-Z]{4}[0-9]{20}",
    "NL": r"[A-Z]{4}[0-9]{10}",
    "NO": r"[0-9]{11}",
    "OM": r"[0-9]{3}[A-Z0-9]{16}",
    "PK": r"[A-Z]{4}[A-Z0-9]{16}",
    "PL": r"[0-9]{24}",
    "PS": r"[A-Z]{4}[A-Z0-9]{21}",
    "PT": r"[0-9]{21}",
    "QA": r"[A-Z]{4}[A-Z0-9]{21}",
    "RO": r"[A-Z]{4}[A-Z0-9]{16}",
    "RS": r"[0-9]{18}",
    "RU": r"[0-9]{14}[A-Z0-9]{15}",
    "SA": r"[0-9]{2}[A-Z0-9]{18}",
    "SC": r"[A-Z]{4}[0-9]{20}[A-Z]{3}",
    "SD": r"[0-9]{14}",
    "SE": r"[0-9]{20}",
    "SI": r"[0-9]{15}",
    "SK": r"[0-9]{20}",
    "SM": r"[A-Z][0-9]{10}[A-Z0-9]{12}",
    "SO": r"[0-9]{19}",
    "ST": r"[0-9]{21}",
    "SV": r"[A-Z]{4}[0-9]{20}",
    "TL": r"[0-9]{19}",
    "TN": r"[0-9]{20}",
    "TR": r"[0-9]{6}[A-Z0-9]{16}",
    "UA": r"[0-9]{6}[A-Z0-9]{19}",
    "VA": r"[0-9]{18}",
    "VG": r"[A-Z]{4}[0-9]{16}",
    "XK": r"[0-9]{16}",
    "YE": r"[A-Z]{4}[0-9]{4}[A-Z0-9]{18}",
}


def normalize_iban(value: str) -> str:
    compact = "".join(value.split())
    if not re.fullmatch(r"[A-Za-z]{2}[0-9]{2}[A-Za-z0-9]{11,30}", compact):
        raise ValueError("Enter a valid IBAN.")
    iban = compact.upper()
    country, check_digits, bban = iban[:2], iban[2:4], iban[4:]
    pattern = _BBAN_PATTERNS.get(country)
    if pattern is None or not re.fullmatch(pattern, bban):
        raise ValueError("Enter an IBAN with a valid country format.")

    rearranged = bban + country + "00"
    digits = "".join(str(ord(char) - 55) if char.isalpha() else char for char in rearranged)
    if int(check_digits) != 98 - int(digits) % 97:
        raise ValueError("Enter an IBAN with a valid checksum.")
    return iban
