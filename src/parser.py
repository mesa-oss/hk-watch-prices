"""WhatsApp export parser for HK watch market price lists.

Reads a WhatsApp `_chat.txt` export and emits one dict per watch listing.

Each input message is split into individual lines; each line is tested against
a set of heuristics to decide whether it represents a price listing. Lines we
can't confidently parse are surfaced in `unparsed_lines()` so they can be sent
to an LLM fallback (see llm_extract.py).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, asdict
from datetime import datetime
from pathlib import Path
from typing import Iterator


MESSAGE_HEADER = re.compile(
    r"^‎?\[(\d{2}/\d{2}/\d{4}),?\s(\d{2}:\d{2}:\d{2})\]\s([^:]+):\s?(.*)$"  # FR or EN export
)

WTB_KEYWORDS = (
    "looking for", "looking to buy", "looking", "wtb", "[wtb]",
    "want to buy", "want to purchase", "would like to buy",
    "wanted", "in search of", "iso ", "chasing", "requesting",
    "anyone selling", "anyone has", "anyone got",
    "who has", "who is selling", "who's got",
    "need ",  # trailing space avoids "needs a polish"
    "search for", "searching", "best offer",
    "需要",              # Chinese
    "recherche", "cerco", "busco", "suche",   # FR, IT, ES, DE
)

# A photo post ends with this marker on the caption's own line, so it says
# nothing about whether the message holds a listing. Strip it, don't skip.
_MEDIA_MARKER = re.compile(r"[ \t]*(?:image|vidéo|audio|sticker) absente?[ \t]*$", re.I | re.M)

SYSTEM_HINTS = (
    "messages sont chiffrés", "en attente de ce message", "messages éphémères",
    "a ajouté", "a supprimé", "a créé ce groupe", "a utilisé un lien",
    "vous avez rejoint", "a changé",
)

CONDITION_PATTERNS = [
    (re.compile(r"\b(brand[- ]?new|unworn|unused)\b", re.I), "new"),
    (re.compile(r"\b(new|n(?:ew)?[\s/]?stock|✨new|💓new|🆕)\b", re.I), "new"),
    (re.compile(r"\b(used|usd|like new|fullset.*used|secondhand|2nd hand|pre[- ]?owned)\b", re.I), "used"),
    (re.compile(r"\bnaked\b", re.I), "used"),
]

# Price patterns. Order matters: try most specific first.
# Match things like: HKD415K, HKD:236K, HKD 192000, 900000HKD, 115000USDT,
# $113,000, 1.95mil, 1.2M, 098k, hkd2.5m
PRICE_RE = re.compile(
    r"""
    (?P<currency1>HKD|USDT|USD|\$)?\s*:?\s*
    (?P<amount>\d[\d,\.]*)
    \s*
    (?P<suffix>k|K|m|M|mil|MIL)?
    \s*
    (?P<currency2>HKD|USDT|USD|hkd|usdt|usd)?
    """,
    re.VERBOSE,
)

# References we want to extract. These cover most major brands by reference shape.
# We try the strictest first, fall back to looser patterns.
REFERENCE_PATTERNS = [
    # Vacheron Constantin: 4520V/210A-B128, 7930v/210t-h074, 4307V/220G-236C, 44600V/200R-B979
    re.compile(r"\b(\d{4,5}[A-Z]/\d{3,4}[A-Z0-9]-[A-Z]?\d{3}[A-Z]?)\b", re.I),
    re.compile(r"\b(\d{4,5}[A-Z]/\d{3,4}[A-Z0-9])\b", re.I),
    # VC with slash but no letter prefix: 43175/000R-9687
    re.compile(r"\b(\d{4,5}/\d{3,4}[A-Z]?-\d{3,4}[A-Z]?)\b", re.I),
    # AP dot refs: 26240ST.OO.1320ST.05, 15407ST.OO.1220ST.01
    re.compile(r"\b(\d{4,5}[A-Z]{2}\.[A-Z0-9]{2,4}\.[A-Z0-9]{4,8}\.\d{2})\b", re.I),
    # Patek slashed: 5160/500G, 5167/1A, 5712/1A, 5990/1R, 7118/1200R, 5719/10G
    re.compile(r"\b(\d{4}/\d{1,4}[A-Z]{1,3}(?:-\d{3})?)\b", re.I),
    # Breguet hyphenated: 3661B-1954-55A, 5817BR-12-9V8, 7027BR-G9-9V6
    re.compile(r"\b(\d{4}[A-Z]{1,2}-\d{1,4}-\d{1,3}[A-Z0-9]{0,3})\b", re.I),
    # AP, Patek, VC short: 26240ST, 5167R, 5711P, 15400OR, 77450BC, 89000
    re.compile(r"\b(\d{4,5}[A-Z]{1,3}(?:-\d{3,4})?)\b", re.I),
    # Cartier HPI / Vacheron VCARO etc
    re.compile(r"\b(HPI\d{5})\b", re.I),
    re.compile(r"\b(VCARO\d{5,6})\b", re.I),
    re.compile(r"\b(G0A\d{4,6})\b", re.I),
    # AP/RM with hyphen suffix: RM030-01, 116503-0001
    re.compile(r"\b(\d{6}-\d{4})\b"),
    # Omega 234.30.41.21.01.001 (must come before Lange 3.3 pattern)
    re.compile(r"\b(\d{3}\.\d{2}\.\d{2}\.\d{2}\.\d{2}\.\d{3})\b"),
    # A. Lange: 101.027, 405.035, 232.026 (negative-lookahead so it doesn't eat Omega's prefix)
    re.compile(r"\b(\d{3}\.\d{3})(?!\d|\.)"),
    # Rolex VINTAGE 4-digit: 5513, 1680, 6263, 6239, 1675, 1655, 6538,
    # 3135, etc. Bare 4 digits with no letter suffix. Require the word
    # "Rolex" nearby so we don't grab random 4-digit numbers as refs.
    # Year-shape rejects (19xx/20xx) still applied via extract_reference.
    re.compile(r"\bRolex\s+(\d{4})\b(?!\d|[A-Za-z/])", re.I),
    re.compile(r"\bRolex\s+(\d{5})\b(?![A-Za-z0-9])", re.I),
    re.compile(r"\bCartier\s+(\d{4})\b(?![A-Za-z0-9])", re.I),
    # Rolex: 126234, 126503, 116503, 336938, 277200, 116505-0001
    # An optional 'm' catalogue prefix is dropped: m126334-0014 → 126334-0014
    re.compile(r"\b[mM]?(1\d{5}[A-Z]{0,5}(?:-\d{4})?)\b", re.I),
    re.compile(r"\b[mM]?(2\d{5}[A-Z]{0,5}(?:-\d{4})?)\b", re.I),
    re.compile(r"\b[mM]?(3\d{5}[A-Z]{0,5}(?:-\d{4})?)\b", re.I),
    # Richard Mille: RM055, RM 030, RM30-01, RM65-01, RM72-01
    re.compile(r"\b(RM\s?\d{2,3}(?:[- ]\d{2})?)\b", re.I),
    # Cartier WJTA0037 / W4PN0016 / W6920097 / WB520003 / W2020033
    re.compile(r"\b(W(?=[A-Z]*\d)[A-Z0-9]{6,8})\b"),
    # Cartier internal numeric: 31030425001004 (14 digits)
    re.compile(r"\b(\d{14})\b"),
    # Hermès short: H6951, H5696
    re.compile(r"\b(H\d{4,5})\b"),
    # Hublot 909.QDW.1120.RX
    re.compile(r"\b(\d{3}\.[A-Z]{2,3}\.\d{4}\.[A-Z]{2,3}(?:\.[A-Z0-9]+)?)\b"),
    # IWC IW503203
    re.compile(r"\b(IW\d{5,6})\b", re.I),
    # Panerai Pam00914
    re.compile(r"\b(Pam\d{5})\b", re.I),
    # Patek/AP/etc generic 4 digit (must have a letter or slash nearby — avoid grabbing prices)
    re.compile(r"\b(\d{4})(?=[A-Za-z/])"),
    # Jaeger-LeCoultre Q-refs: Q3958420, Q9008180
    re.compile(r"\b(Q\d{7})\b", re.I),
    # Fallback: whatever follows an explicit 'Ref:' label, if it holds a digit
    # (FB posts: 'Ref: 413252J', 'Ref: 676210R.ZZ.DO80CA.01').
    re.compile(r"\bRef(?:erence)?\.?\s*(?:No\.?|#)?\s*:?\s*([A-Z0-9](?:[A-Z0-9./-]*[A-Z0-9])?)", re.I),
]

# A ref picked up by the 'Ref:' fallback must contain a digit and be 4+ chars.
_LABELLED_REF_IDX = len(REFERENCE_PATTERNS) - 1

# Year-made hints. Be STRICT — hyphens count as alphanumeric so ref-internal
# digits (e.g. "1954" in "3661B-1954-55A") aren't grabbed. But allow an
# optional `y`/`Y`/`year` shorthand suffix (dealers often write `2021y`).
YEAR_RE = re.compile(
    r"(?<![\w/\-])(19[89]\d|20[0-3]\d)"
    r"(?:yrs?|years?|y|used|new|unworn)?"
    r"(?![\w/\-])",
    re.I,
)
N_DATE_RE = re.compile(r"\bN\s?(\d{1,2})[\.\/](\d{2,4})\b", re.I)  # N5/26 or N1.2026
N_PLAIN_RE = re.compile(r"\bN(\d{1,2})\b(?![\.\/])", re.I)  # N5 (month only, current year)
MONTH_NAME_RE = re.compile(
    r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*[-\s]+(\d{4})\b",
    re.I,
)
MONTH_YEAR_RE = re.compile(r"(?<![\w/\-])(\d{1,2})/(\d{4})(?![\w/\-])")  # 1/2026, 12/2024
SHORT_YEAR_MONTH_RE = re.compile(r"(?<![\w/\-])(\d{2})/(\d{1,2})(?![\w/\-])")  # 25/3 = Mar 2025

MONTH_MAP = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}

# Dial colors. Allow multi-word phrases. Listed longest-first so longer
# matches win (e.g. "ice blue" before "blue", "rose gold" before "rose").
COLOR_PHRASES = [
    "salmon pink", "baby pink", "hot pink", "light pink", "dark pink",
    "ice blue", "ice white", "iceblue",
    "rose gold", "yellow gold", "white gold", "champ gold", "champagne",
    "midnight blue", "navy blue", "dark blue", "light blue", "royal blue",
    "racing green", "olive green", "dark green", "light green", "khaki green",
    "tiffany blue", "tiffany",
    "panda", "reverse panda",
    "smoked grey", "fume", "fumé",
    "two tone", "two-tone",
    "diamond pave", "pave", "pavé", "full diamond", "rainbow",
    "salmon", "olive", "khaki", "burgundy", "wine", "tropical", "patina",
    "aventurine", "meteorite", "mother of pearl", "mop",
    "white", "black", "blue", "green", "grey", "gray", "silver", "gold",
    "yellow", "pink", "champ", "brown", "purple", "red", "orange", "ivory",
    "platinum", "steel", "rose", "sky", "diamond", "ceramic", "chocolate",
    "choco", "turquoise", "cream", "anthracite", "bronze", "copper",
    "rg", "wg", "yg", "pt", "rosegold",
]

# Brand inference from reference patterns
_HEADER_BRANDS = {
    "PP": "Patek Philippe", "PATEK": "Patek Philippe",
    "AP": "Audemars Piguet", "RO": "Rolex", "ROLEX": "Rolex",
    "VC": "Vacheron Constantin", "JLC": "Jaeger-LeCoultre",
    "RM": "Richard Mille", "CARTIER": "Cartier", "OMEGA": "Omega",
    "TUDOR": "Tudor", "IWC": "IWC", "HUBLOT": "Hublot", "PANERAI": "Panerai",
    "LANGE": "A. Lange & Söhne", "ALS": "A. Lange & Söhne", "BREGUET": "Breguet",
}


def infer_brand(reference: str, message_context: str = "") -> str | None:
    ref = reference.upper()
    ctx = message_context.upper()

    # Strong reference-shape hints first (unambiguous brands)
    if ref.startswith("RM"):
        return "Richard Mille"
    if ref.startswith("IW"):
        return "IWC"
    if ref.startswith("PAM"):
        return "Panerai"
    # Cartier W-prefix: W2020033, W4PN0016 (digit-in-middle), WSPN0013,
    # WGSA0031, WJTA0037. Broader than the strict letters-only variant.
    if re.match(r"^W[A-Z0-9]{2,3}\d{3,5}$", ref):
        return "Cartier"
    if re.match(r"^\d{3}\.\d{3}$", ref):
        return "A. Lange & Söhne"
    if re.match(r"^\d{3}\.\d{2}\.\d{2}", ref):
        return "Omega"
    if re.match(r"^\d{4,5}[A-Z]/", ref):
        return "Vacheron Constantin"
    # AP dot-notation
    if "." in ref and re.match(r"^\d{4,5}[A-Z]{2}\.", ref):
        return "Audemars Piguet"
    # AP shorthand: 26240OR, 15510ST, 77450BC, 16202BA — distinctive 5-digit + 2 letters
    # (must come before context hints, since one message can mix brands)
    if re.match(
        r"^(?:152|154|155|157|158|162|167|172|252|258|259|260|261|262|263|264|265|266|267|268|269|274|275|276|277|484|664|774|775)\d{2}[A-Z]{2}",
        ref,
    ):
        return "Audemars Piguet"
    # Rolex 6-digit (unambiguous)
    if re.match(r"^[123]\d{5}[A-Z]{0,5}(?:-\d{4})?$", ref):
        return "Rolex"
    if re.match(r"^Q\d{7}$", ref):
        return "Jaeger-LeCoultre"
    if re.match(r"^\d{4}-\d{4}$", ref):
        return "H. Moser"  # 6500-1201, 3200-1217, 1202-1200
    # Older 5-digit Rolex with a bezel code: 16610LV, 16613LB, 16710BLRO
    if re.match(r"^1\d{4}(?:LN|LV|LB|BLRO|BLNR|CHNR|GRNR|VTNR|TBR|RBR)$", ref):
        return "Rolex"

    # A short brand code alone on the message's first line (FB dealers: 'PP',
    # 'Ro', 'Ap', 'JlC' above 'Ref: ...').
    first = next((ln.strip() for ln in message_context.splitlines() if ln.strip()), "")
    header = _HEADER_BRANDS.get(first.upper().strip(" .:-"))
    if header:
        return header

    # Message-context hints (group headers like "PP", "AP", "VC", etc.)
    # Highest signal first; tested in order.
    brand_hints = [
        ("👑", "Patek Philippe"),   # Miss uses crown for PP
        ("🛡️", "Vacheron Constantin"),  # Miss uses shield for VC
        ("🛰️", "Audemars Piguet"),     # Miss uses satellite for AP
        ("🏕️", "Audemars Piguet"),     # AP new stock variant
        ("VC USED STOCK", "Vacheron Constantin"),
        ("VC NEW STOCK", "Vacheron Constantin"),
        ("PP USED STOCK", "Patek Philippe"),
        ("PP NEW STOCK", "Patek Philippe"),
        ("AP STOCK", "Audemars Piguet"),
        ("AP USED", "Audemars Piguet"),
        ("AP NEW", "Audemars Piguet"),
        ("VACHERON", "Vacheron Constantin"),
        ("PATEK", "Patek Philippe"),
        ("AUDEMARS", "Audemars Piguet"),
        ("ROLEX", "Rolex"),
        ("HUBLOT", "Hublot"),
        ("RICHARD MILLE", "Richard Mille"),
        ("CARTIER", "Cartier"),
        ("A. LANGE", "A. Lange & Söhne"),
        ("LANGE", "A. Lange & Söhne"),
        ("OMEGA", "Omega"),
        ("IWC", "IWC"),
        ("BREGUET", "Breguet"),
        ("PANERAI", "Panerai"),
        ("MOSER", "H. Moser"),
        ("HMC ", "H. Moser"),
        ("PARMIGIANI", "Parmigiani"),
        ("ROGER DUBUIS", "Roger Dubuis"),
        ("TAG HEUER", "Tag Heuer"),
        ("TUDOR", "Tudor"),
        ("BVLGARI", "Bvlgari"),
        ("JAEGER", "Jaeger-LeCoultre"),
        ("REVERSO", "Jaeger-LeCoultre"),
        # Model names imply the brand — dealers often write only the
        # model + ref ("Daytona 116500", "Nautilus 5711") without the
        # brand word. Longer/more-specific patterns first.
        ("ROYAL OAK OFFSHORE", "Audemars Piguet"),
        ("ROYAL OAK", "Audemars Piguet"),
        ("CODE 11.59", "Audemars Piguet"),
        ("NAUTILUS", "Patek Philippe"),
        ("AQUANAUT", "Patek Philippe"),
        ("CALATRAVA", "Patek Philippe"),
        ("GONDOLO", "Patek Philippe"),
        ("DAYTONA", "Rolex"),
        ("DATEJUST", "Rolex"),
        ("DAY-DATE", "Rolex"),
        ("DAY DATE", "Rolex"),
        ("SUBMARINER", "Rolex"),
        ("GMT-MASTER", "Rolex"),
        ("GMT MASTER", "Rolex"),
        ("SKY-DWELLER", "Rolex"),
        ("SKY DWELLER", "Rolex"),
        ("YACHT-MASTER", "Rolex"),
        ("YACHT MASTER", "Rolex"),
        ("SEA-DWELLER", "Rolex"),
        ("SEA DWELLER", "Rolex"),
        ("DEEPSEA", "Rolex"),
        ("EXPLORER", "Rolex"),
        ("MILGAUSS", "Rolex"),
        ("CELLINI", "Rolex"),
        ("AIR-KING", "Rolex"),
        ("OYSTER PERPETUAL", "Rolex"),
        ("OVERSEAS", "Vacheron Constantin"),
        ("PATRIMONY", "Vacheron Constantin"),
        ("TRADITIONNELLE", "Vacheron Constantin"),
        ("FIFTYSIX", "Vacheron Constantin"),
        ("SPEEDMASTER", "Omega"),
        ("SEAMASTER", "Omega"),
        ("CONSTELLATION", "Omega"),
        ("AQUA TERRA", "Omega"),
        ("BIG BANG", "Hublot"),
        ("CLASSIC FUSION", "Hublot"),
        ("PORTUGIESER", "IWC"),
        ("PORTOFINO", "IWC"),
        ("INGENIEUR", "IWC"),
        ("LUMINOR", "Panerai"),
        ("RADIOMIR", "Panerai"),
        ("SUBMERSIBLE", "Panerai"),
        ("BLACK BAY", "Tudor"),
        ("PELAGOS", "Tudor"),
        ("SANTOS", "Cartier"),
        ("TANK ", "Cartier"),  # trailing space to not match "STANK" etc.
        ("BALLON BLEU", "Cartier"),
        ("PANTHERE", "Cartier"),
        ("PANTHER", "Cartier"),
        ("PASHA", "Cartier"),
        ("LANGE 1", "A. Lange & Söhne"),
        ("DATOGRAPH", "A. Lange & Söhne"),
        ("ZEITWERK", "A. Lange & Söhne"),
        ("ODYSSEUS", "A. Lange & Söhne"),
        ("SAXONIA", "A. Lange & Söhne"),
    ]
    for hint, brand in brand_hints:
        if hint in ctx:
            return brand

    # Fall back to reference shape
    if re.match(r"^[123]\d{5}", ref):
        return "Rolex"
    # Patek: 4-digit
    if re.match(r"^[45-7]\d{3}", ref):
        return "Patek Philippe"
    return None


@dataclass
class Listing:
    posted_at: str  # ISO datetime
    seller: str
    brand: str | None
    reference: str
    dial_color: str | None
    year_made: int | None
    month_made: int | None  # for "N5/26" style; otherwise None
    condition: str | None  # 'new', 'used', 'unworn'
    price_hkd: int | None
    price_usdt: int | None
    full_set: bool | None
    raw_line: str           # original line (with emojis) for verification
    raw_message: str = ""
    source_file: str = ""
    confidence: str = "regex"  # 'regex' or 'llm'
    clean_line: str = ""    # emoji-stripped, normalized for display
    dial_details: str | None = None  # diamond / roman / pavé / etc.
    metal: str | None = None    # decoded from Rolex 6th digit (Steel, RG, ...)
    nickname: str | None = None  # YML → Pikachu, PN → Paul Newman
    price_eur: int | None = None    # EUR price (Reuven EU market)
    seller_phone: str | None = None  # phone number if seller is unnamed


def format_month(year: int | None, month: int | None) -> str:
    """Display year/month as 'N6/26', 'N1/26', or just '2024'.

    The 'N' prefix indicates a sale-month indicator (typical dealer notation
    for 'new delivered in MM/YY'). When only a year is known, returns the
    plain year.
    """
    if month and year:
        return f"N{month}/{str(year)[-2:]}"
    if year:
        return str(year)
    if month:
        return f"N{month}"
    return ""


def parse_price(text: str) -> tuple[int | None, int | None]:
    """Return (hkd, usdt) from a chunk of text. Either may be None."""
    text = text.replace(",", "").replace(" ", "")
    hkd = None
    usdt = None

    # Walk every numeric match, attach to currency context
    # Look for patterns like 900000HKD, HKD:236K, 115000USDT, $113000, 1.95mil
    matches = list(re.finditer(
        r"(?P<cur1>HKD|USDT|USD|\$)?\s*:?\s*"
        r"(?P<amt>\d+(?:\.\d+)?)\s*"
        r"(?P<suf>k|m|mil)?"
        r"\s*(?P<cur2>HKD|USDT|USD|hkd|usdt|usd)?",
        text, re.I,
    ))
    for m in matches:
        amt_str = m.group("amt")
        if not amt_str:
            continue
        try:
            amt = float(amt_str)
        except ValueError:
            continue
        suf = (m.group("suf") or "").lower()
        if suf == "k":
            amt *= 1_000
        elif suf in ("m", "mil"):
            amt *= 1_000_000
        # Skip lone tiny numbers that are years or sizes
        if amt < 1000:
            continue
        cur = (m.group("cur1") or m.group("cur2") or "").upper().replace("$", "USD")
        if cur == "USDT":
            usdt = int(amt)
        elif cur == "USD":
            # Treat $ in HK lists as HKD if no other HKD context; else USD ≈ USDT
            usdt = int(amt) if usdt is None else usdt
        else:
            # Default to HKD if no currency given (this is an HK price list)
            hkd = int(amt) if hkd is None else hkd
    return hkd, usdt


def _extract_eur(line: str) -> int | None:
    """Extract a EUR price from the line, respecting European number format.

    In EU pricing conventions the '.' and "'" and non-breaking space are
    THOUSANDS separators, not decimals:
        12.500€   → 12500
        12'500€   → 12500  (Swiss style)
        1.950€    → 1950
        12,500€   → 12500  (some sellers use comma-thousands too)

    This is opposite to the HKD `1.82m` convention where '.' is decimal
    (1.82 million). Only EUR-marked amounts run through this parser.
    """
    # 1) k/m suffix forms first — unambiguous once you see the k or m.
    # "€10.3k" → 10300, "€1.5m" → 1500000.
    for pat in [
        re.compile(r"€\s*(\d+(?:[\.,]\d+)?)\s*([kKmM]|mil)\b"),
        re.compile(r"(\d+(?:[\.,]\d+)?)\s*([kKmM]|mil)\s*€"),
        re.compile(r"EUR\s*(\d+(?:[\.,]\d+)?)\s*([kKmM]|mil)\b", re.I),
        re.compile(r"(\d+(?:\.\d+)?)\s*([kKmM]|mil)\s*(?:EUR|EURO|EUROS)\b", re.I),
    ]:
        m = pat.search(line)
        if m:
            try:
                amt = float(m.group(1).replace(",", "."))
            except ValueError:
                continue
            suf = m.group(2).lower()
            amt *= 1_000 if suf == "k" else 1_000_000
            if 500 <= amt <= 20_000_000:
                return int(amt)

    # 1b) Decimal shorthand meaning thousands: '€24.5' = 24,500€.
    # Some EU dealers omit the 'k' when the amount is a decimal under 100.
    # Only fires when NO k/m suffix follows (those are handled above) and
    # the decimal has 1-2 whole-number digits (larger values are literal).
    for pat in [
        re.compile(r"€\s*(\d{1,2}\.\d{1,3})(?![\dkKmM])"),
        re.compile(r"(\d{1,2}\.\d{1,3})\s*€(?!\s*[kKmM])"),
        re.compile(r"EUR\s*(\d{1,2}\.\d{1,3})\b(?!\s*[kKmM])", re.I),
        re.compile(r"(\d{1,2}\.\d{1,3})\s*(?:EUR|EURO|EUROS)\b(?!\s*[kKmM])", re.I),
        re.compile(r"€\s*(\d{1,2})(?![\d.,kKmM])"),
        re.compile(r"(?<!\d)(\d{1,2})\s*€(?![kKmM])"),
        re.compile(r"EUR\s+(\d{1,2})\b(?![\d.,kKmM])", re.I),
        re.compile(r"(?<!\d)(\d{1,2})\s+(?:EUR|EURO|EUROS)\b(?![kKmM])", re.I),
        # Comma-as-decimal (EU convention): €24,5 = 24,500. Restricted
        # to 1-2 digits after the comma so we don't collide with the
        # English thousands separator handled by the existing patterns.
        re.compile(r"€\s*(\d{1,2},\d{1,2})(?![\dkKmM])"),
        re.compile(r"(\d{1,2},\d{1,2})\s*€(?!\s*[kKmM])"),
        re.compile(r"EUR\s*(\d{1,2},\d{1,2})\b(?!\s*[kKmM])", re.I),
        re.compile(r"(\d{1,2},\d{1,2})\s*(?:EUR|EURO|EUROS)\b(?!\s*[kKmM])", re.I),
    ]:
        m = pat.search(line)
        if m:
            try:
                amt = float(m.group(1).replace(",", ".")) * 1_000
            except ValueError:
                continue
            if 500 <= amt <= 20_000_000:
                return int(amt)

    # 2) European thousands-separator formats (no k/m suffix)
    pats = [
        re.compile(r"(\d{1,3}(?:[\.,\'’ \s]\d{3})+)\s*€"),
        re.compile(r"€\s*(\d{1,3}(?:[\.,\'’ \s]\d{3})+)"),
        re.compile(r"(\d{4,7})\s*€"),
        re.compile(r"€\s*(\d{4,7})"),
        re.compile(r"\b(?:EUR|EURO|EUROS)\s*:?\s*(\d[\d\.,\'’ \s]*)", re.I),
        re.compile(r"(\d[\d\.,\'’ \s]*)\s*(?:EUR|EURO|EUROS)\b", re.I),
    ]
    for pat in pats:
        for m in pat.finditer(line):
            digits = re.sub(r"[^\d]", "", m.group(1))
            if not digits or len(digits) < 3:
                continue
            amt = int(digits)
            # Reject values that look like a year (1900-2039) — those are
            # almost always a mismatched capture from a listing's model year.
            if 1900 <= amt <= 2039:
                continue
            if 500 <= amt <= 20_000_000:
                return amt
    return None


RMB_TO_HKD = 1.09
AED_TO_HKD = 2.124  # both pegged to USD: 7.8 / 3.6725

# One price token: optional currency-before marker, a number in any of the
# dealer formats, an optional multiplier suffix. Currency-after is checked
# separately (_POST_MARKER) so a marker between two numbers can be claimed
# by either side.
_PRICE_TOKEN = re.compile(
    r"(?:(?P<pre>HK\$|HKD|HK|US\$|U\$|USDT|USTD|UDST|USDR|USD|RMB|CNY|AED|\$|¥|💰)"
    r"(?P<presep>\s*[:：～~=]?\s*\$?\s*)"
    r"|(?<![0-9])(?<![0-9]\.))"
    r"(?P<num>(?:\d{1,3}|(?<![0-9],)(?!19\d\d|20[0-3]\d)\d{4})(?:,\d{3})+(?!\d)(?:\.\d+)?"
    # ^ 2,450,000 / 680,000 / 1280,000 — but never '2023,345K' (year, price)
    r"|\d{1,3}(?:,\d{2,3}){2,}"                      # 1,26,000 / 5,870,00 (malformed → dropped)
    r"|\d{1,3}(?:\.\d{3}){2,}"                      # 1.250.000
    r"|\d{1,3}(?:[  ]\d{3})+(?=\s*(?:hkd|usdt|usd|u\b))"  # 680 000 hkd
    r"|\d+\.\d+"                                     # 1.55 / 410.000
    r"|\d{1,3},\d{1,2}(?!\d)"                        # 1,82m / 11,3k / 197,5k (comma decimal)
    r"|\d{1,3}\. \d(?=k)"                             # '204. 5k' = 204.5k
    r"|\d+)"
    # 'm' must not be 'mm'/'May'; 'k' must not be 'kg'. A following u/hkd/usd
    # is fine, and so is a month marker like '126kN6'.
    r"(?:\s?(?P<suf>million|mio|mil|kk|k|m|万|萬)"
    r"(?!(?!hkd|usd|ust|u(?![a-z])|[a-z]\d)[a-z])"
    r"|(?P<sufw>w)(?![a-z&/]))?",  # 179W = 萬, but only glued, never 'W&P'
    re.I,
)
_POST_MARKER = re.compile(
    r"(?P<sep>\s*)(?:\$\s*(?=USD))?(?:(?P<post>HK\$|US\$|U\$|HKD|USDT|USTD|UDST|USDR|USD|RMB|CNY|AED|HK"
    r"|元|人民币|人民幣)|(?P<postu>U)(?![a-z]))",
    re.I,
)
_MULT = {"k": 1e3, "kk": 1e3, "m": 1e6, "mil": 1e6, "mio": 1e6, "million": 1e6,
         "w": 1e4, "万": 1e4, "萬": 1e4}
_GOLD_AFTER = re.compile(
    r"\s*(?:k?t\b|ct\b|gold|white|rose|yellow|pink|red\b|everose|sedna|king|honey"
    r"|wg|rg|yg|pg|solid|/)", re.I)
_GOLD_BEFORE = re.compile(r"(?:gold|white|rose|yellow|pink|solid)\s*$", re.I)
_HKD_WORD = re.compile(r"HKD|HK\$", re.I)


def _currency(marker: str | None) -> str | None:
    if not marker:
        return None
    mk = marker.upper()
    if mk in ("HKD", "HK$", "HK"):
        return "HKD"
    if mk in ("USDT", "USTD", "UDST", "USDR", "U"):
        return "USDT"
    if mk in ("USD", "US$", "U$"):
        return "USD"
    if mk in ("RMB", "CNY", "¥", "元", "人民币", "人民幣"):
        return "RMB"
    if mk == "AED":
        return "AED"
    return "$"  # '$' or '💰' — HKD in HK lists, USD in US/WDG lists


def _to_amount(num: str, suf: str, cur: str | None, *, dollar_is_usd: bool,
               gold_context: bool = False) -> int | None:
    """Turn one price token into an integer amount, or None if it isn't one.

    Separator rules (from real HK dealer data):
      2,450,000 / 1.250.000 / 680 000   → thousands separators
      1,82m / 2,5m                       → comma is a decimal point
      410.000 HKD, 139.000 USDT          → dot = thousands (2+ leading digits,
                                            or any USDT amount: '9.800Usdt')
      HKD 1.830 / HKD3.147               → 1 leading digit = millions
      HKD 1.94 / 2.32 HKD                → millions with the 'm' left off
    """
    usd_like = cur in ("USDT", "USD") or (cur in ("$", None) and dollar_is_usd)
    s = num.replace("\u00a0", " ")
    if re.fullmatch(r"\d{1,3}\. \d", s):
        s = s.replace(" ", "")
    if suf == "k" and re.fullmatch(r"\d{5,}", s):
        suf = ""  # 'HKD 51000k' / '421000k usdt' — the k is a typo
    if re.fullmatch(r"\d,\d{3}", s) and suf in ("m", "mil", "mio", "million"):
        val = float(s.replace(",", "."))  # 'HKD 1,960M' = 1.96M, not 1.96 billion
    elif re.fullmatch(r"\d{1,4}(?:,\d{3})+\.\d{3}", s) and not suf:
        val = float(s.replace(",", "").replace(".", ""))  # 'HKD 1,360.000'
    elif re.fullmatch(r"\d{1,4}(?:,\d{3})+(?:\.\d+)?", s):
        val = float(s.replace(",", ""))
    elif s.count(",") >= 2:
        return None  # '1,26,000' / '5,870,00': can't tell 126k from 1.26M
    elif re.fullmatch(r"\d{1,3}(?:\.\d{3}){2,}", s):
        val = float(s.replace(".", ""))
    elif " " in s:
        val = float(s.replace(" ", ""))
    elif "." in s or "," in s:
        whole, frac = re.split(r"[.,]", s)
        if suf == "k" and "." in s and len(frac) == 3 and len(whole) == 1:
            val = float(whole + frac)  # '1.465k hkd' = 1,465k, not 1,465
        elif suf:
            val = float(f"{whole}.{frac}")
        elif cur is None:
            return None  # bare decimal with no suffix: a ref like 235.032
        elif len(frac) == 3 and "." in s:
            if usd_like or len(whole) >= 2:
                val = float(whole + frac)
            else:
                val = float(s) * 1e6
        elif len(frac) <= 2 and not usd_like and len(whole) == 1:
            val = float(f"{whole}.{frac}") * 1e6  # 'HKD 2.33' / '$1,4HKD'
        else:
            return None
    else:
        val = float(s)
        if not suf and 1900 <= val <= 2039:
            return None  # model year next to a currency word

    if suf:
        if cur is None and suf == "k" and gold_context and s in ("9", "14", "18", "22", "24"):
            return None  # '18k gold', 'Yellow Gold 18k'
        if cur is None and suf == "m" and "." not in s and "," not in s and val >= 30:
            return None  # '300m' water resistance
        val *= _MULT[suf]

    if val < 1000:
        return None
    if val > (8_000_000 if usd_like else 60_000_000):
        return None
    return int(round(val))


def extract_price(line: str, *, dollar_is_usd: bool = False) -> tuple[int | None, int | None, int | None, str]:
    """Extract price and return (hkd, usdt, eur, matched_chunk).

    Currency routing:
      - Explicit 'HKD' keyword → price_hkd
      - Explicit 'USDT' keyword → price_usdt
      - '€' / 'EUR' → price_eur (handled in _extract_eur)
      - '$' → depends on `dollar_is_usd`:
          False (default, HK convention): '$' means HKD
          True  (US markets):             '$' means USD, stored in price_usdt

    HKD and USDT use the '1.82m'-as-decimal convention (Asian dealer style).
    EUR uses European thousands-separator convention (see _extract_eur).
    """
    eur = _extract_eur(line)
    hkd = None
    usdt = None
    hkd_weak = None  # from a bare '$'/'💰' marker; explicit HKD wins over it
    usdt_weak = None
    aed = None  # already in HKD; an explicit HKD price on the same line wins
    bare_suffixed: list[int] = []
    consumed_marker_end = -1  # end index of a post-marker already used

    pos = 0
    while True:
        m = _PRICE_TOKEN.search(line, pos)
        if not m:
            break
        pos = m.end()
        num = m.group("num")
        suf = (m.group("suf") or m.group("sufw") or "").lower()
        pre_raw, pre_sep = m.group("pre"), m.group("presep") or ""
        # What sits right before the number decides how much proof we need
        # that it's a price and not a date/ref fragment:
        #   letter  'n1.26', 'Rm33', 'N4'  → needs a currency marker
        #   dash    '5124G-001', '-162,000 HKD' → needs a currency marker
        #   'd/'    '2025/10', 'N6/152k'   → needs a k/m suffix
        before = line[:m.start("num")] if not pre_raw else ""
        after_year = bool(re.search(r"\d{2,4}\s?(?:y|yr|year)$", before, re.I))
        glued_to_letter = bool(before) and before[-1].isalpha() and not after_year
        after_dash = before.endswith("-")
        after_digit_slash = bool(re.search(r"\d/$", before))
        lead = re.match(r"\d+", num).end()
        # 'N6,205K', 'N2,126K', 'N8/26,550K', 'n1.26': a month/date glued to
        # the price. Drop the date digits and rescan from the separator.
        month_glued = (((glued_to_letter and before[-1] in "nN") or after_dash)
                       and lead <= 2 and num[lead:lead + 1] in (",", ".", " ", "\u00a0"))
        # ^ also '2020-12,330K' / '2026-8,268K': the month after a dash
        if month_glued or (after_digit_slash and (not suf or lead < len(num))):
            if lead < len(num):
                pos = m.start("num") + lead
            continue
        pre = _currency(pre_raw)
        pre_glued = bool(pre) and not re.search(r"\s", pre_sep)
        pre_weak = pre in ("$",)
        # A pre-marker already used as the previous number's post-marker
        # (e.g. '830000 HKD 105800 USDT') does not belong to this number.
        if pre and m.start("pre") < consumed_marker_end:
            pre, pre_weak = None, False

        post_m = _POST_MARKER.match(line, m.end())
        post_raw = (post_m.group("post") or post_m.group("postu")) if post_m else None
        post = _currency(post_raw)
        post_glued = bool(post_m) and post_m.group("sep") == ""
        # Bare 'U' only means USDT after a k/m amount ('419k u', '25.5ku');
        # '4000U/000R' is a Vacheron reference.
        if post_m and post_m.group("postu") and (
                line[post_m.end():post_m.end() + 1] == "/"
                or not (suf or re.fullmatch(r"\d{5,}", num.replace(",", "")))):
            post = None  # '4000U/000R' is a ref; '$405000U' / '419k u' are USDT
        # A post-marker spaced from us but glued to the NEXT number belongs to
        # that number: '1.26 HKD99k' → HKD goes with 99k.
        if post and not post_glued and re.match(r"\$?\d", line[post_m.end():]):
            post = None
        if post and not suf and re.fullmatch(r"\d{1,2}[.,]\d{1,2}", num) \
                and re.match(r"\s*\$?\d", line[post_m.end():]):
            post = None
        if (glued_to_letter or after_dash) and not post:
            if lead < len(num):
                pos = m.start("num") + lead
            continue

        # Resolve currency for this number.
        if pre and post and pre != post and not pre_weak:
            if post_glued and not pre_glued:
                cur = post
            else:
                cur = pre
        elif post and (not pre or pre_weak or pre == post):
            cur = post
        else:
            cur = pre  # may be '$' (weak) or None (bare)

        gold = bool(_GOLD_AFTER.match(line, m.end())
                    or _GOLD_BEFORE.search(line[max(0, m.start() - 14):m.start()]))
        amt = _to_amount(num, suf, cur, dollar_is_usd=dollar_is_usd, gold_context=gold)
        if amt is None:
            continue
        if cur and post and cur == post:
            consumed_marker_end = post_m.end()

        if cur is None:
            if suf:
                bare_suffixed.append(amt)
            continue
        if cur == "$":
            if dollar_is_usd:
                usdt_weak = usdt_weak if usdt_weak is not None else amt
            else:
                hkd_weak = hkd_weak if hkd_weak is not None else amt
        elif cur == "HKD":
            hkd = hkd if hkd is not None else amt
        elif cur in ("USDT", "USD"):
            usdt = usdt if usdt is not None else amt
        elif cur == "RMB":
            hkd = hkd if hkd is not None else int(round(amt * RMB_TO_HKD))
        elif cur == "AED":
            aed = aed if aed is not None else int(round(amt * AED_TO_HKD))

    if hkd is None:
        hkd = aed if aed is not None else hkd_weak
    if usdt is None:
        usdt = usdt_weak

    # Fallback 0: US dealer idiom '40,500 + label', '21,000 + shipping',
    # '14.8k plus lbl' — the number before '+ label' is the asking price.
    if hkd is None and usdt is None and eur is None:
        m = _PLUS_LABEL.search(line)
        if m:
            amt = int(round(float(m.group(1).replace(",", "")) * (1000 if m.group(2) else 1)))
            if 1000 <= amt <= 50_000_000:
                hkd = amt

    # Fallback 1: a bare `<num>k` / `<num>m` / `<num>w` with no currency word —
    # HKD by default in HK price lists ("ref Black 2024 720k"). Skipped when
    # EUR was captured so '€10.3k' isn't counted twice.
    if hkd is None and usdt is None and eur is None:
        for amt in bare_suffixed:
            if amt >= 5000:
                hkd = amt
                break

    # Fallback 1b: a number right after a 'Price:' / 'Asking:' label, wherever
    # it sits ('• Price: 17700✈️ • Serial: G93 • Links: 11 links').
    if hkd is None and usdt is None and eur is None:
        m = _LABELLED_PRICE.search(line)
        if m:
            amt = int(float(m.group(1).replace(",", "")) * (1000 if m.group(2) else 1))
            if 1000 <= amt <= 50_000_000:
                hkd = amt

    # Fallback 2: a 5-7 digit integer near the end of the line (likely an
    # un-suffixed HKD price like "168000 HKD" or "150,000")
    if hkd is None and usdt is None and eur is None:
        # Search ONLY in the second half of the line — refs are at the start
        half = max(len(line) // 2, 1)
        for m in re.finditer(r"\b(\d{5,7})\b(?![.,]\d)", line):
            if m.end() <= half:
                continue  # don't slice the line: '5164G 1190000' must stay whole
            amt = int(m.group(1))
            # In US posts an unmarked '126713' next to the ref is the ref again.
            if dollar_is_usd and re.fullmatch(r"[123]\d{5}", m.group(1)):
                continue
            if 5000 <= amt <= 50_000_000:
                hkd = amt
                break
    # A bare amount in a US-dollar market is dollars, not HKD.
    if dollar_is_usd and hkd is not None and usdt is None and not _HKD_WORD.search(line):
        hkd, usdt = None, hkd
    return hkd, usdt, eur, line


_PLUS_LABEL = re.compile(
    r"(?<![\d.,])(?<!\d\.\s)(\d{1,3}(?:,\d{3})+|\d{4,7}|\d{1,4}(?:\.\d+)?(?=\s?[kK]\b))\s?([kK]\b)?"
    r"[\s*]*(?:\+|plus|&|and)[\s*]*(?:label|lbl|lab\b|shipping|ship|🏷|✈|🚢|🚀)",
    re.I,
)
_LABELLED_PRICE = re.compile(
    r"\b(?:price|asking(?:\s+price)?)\s*[:：=]?\s*"
    r"(\d{1,3}(?:,\d{3})+|\d{4,8}|\d{1,4}(?:\.\d+)?(?=\s?[kK]\b))\s?([kK]\b)?",
    re.I,
)


def extract_condition(line: str) -> tuple[str | None, bool | None]:
    """Return (condition, full_set)."""
    full_set = None
    lo = line.lower()
    if "full set" in lo or "fullset" in lo:
        full_set = True
    if "naked" in lo or "watch only" in lo or "watch+paper" in lo:
        full_set = False
    for pat, cond in CONDITION_PATTERNS:
        if pat.search(line):
            return cond, full_set
    return None, full_set


def extract_year_month(line: str) -> tuple[int | None, int | None]:
    """Extract year-made and month from the listing line.

    Handles (in order of precedence):
      - N5/26, n1.2026   → new + month + year
      - Jan-2026, Feb 2024 → month name + year
      - 1/2026, 12/2024  → month/year
      - 25/3, 24/11      → year/month (yy/mm)
      - 2024, 2024y      → bare year (only if not adjacent to hyphens/letters)

    Critically: ref-internal digits like the "1954" in "3661B-1954-55A" are
    NOT treated as years thanks to strict word-boundary lookarounds.
    """
    # 1. N5/26 form (new + month + year)
    m = N_DATE_RE.search(line)
    if m:
        month = int(m.group(1))
        ystr = m.group(2)
        year = int(ystr) + 2000 if len(ystr) == 2 else int(ystr)
        if 1 <= month <= 12 and 1990 <= year <= 2040:
            return year, month

    # 2. Month-name form: Jan-2026, Feb 2024
    m = MONTH_NAME_RE.search(line)
    if m:
        month = MONTH_MAP[m.group(1).lower()[:3]]
        year = int(m.group(2))
        return year, month

    # 3. month/year form: 1/2026, 12/2024 (where the 4-digit side is the year)
    m = MONTH_YEAR_RE.search(line)
    if m:
        month = int(m.group(1))
        year = int(m.group(2))
        if 1 <= month <= 12 and 1990 <= year <= 2040:
            return year, month

    # 4. short yy/mm form: 25/3, 24/11 → Mar 2025, Nov 2024
    m = SHORT_YEAR_MONTH_RE.search(line)
    if m:
        yy = int(m.group(1))
        mm = int(m.group(2))
        if yy <= 35 and 1 <= mm <= 12:
            return 2000 + yy, mm

    # 5. Bare 4-digit year — strict: not adjacent to digits/letters/hyphens
    m = YEAR_RE.search(line)
    if m:
        return int(m.group(1)), None

    # 6. Bare 'N5' / 'n12' standalone — month-only notation common in dealer
    # lists ("Newly arrived in month 5", year implied). We record month but
    # leave year null since it's not explicit.
    m = N_PLAIN_RE.search(line)
    if m:
        mm = int(m.group(1))
        if 1 <= mm <= 12:
            return None, mm

    return None, None


def extract_color(line: str) -> str | None:
    """Find the dial color or material descriptor.

    Tries multi-word phrases first ("ice blue", "rose gold") so we don't
    truncate compound colors. Returns the matched phrase as-cased.
    """
    lo = line.lower()
    best: tuple[int, str] | None = None  # (position, phrase)
    for phrase in COLOR_PHRASES:
        # Word-boundary match. For phrases with spaces, the boundary is at
        # the phrase edges; the inner space is literal.
        m = re.search(rf"\b{re.escape(phrase)}\b", lo)
        if m:
            pos = m.start()
            # Prefer the LEFTMOST match. Among ties, longer phrase wins
            # (because COLOR_PHRASES is ordered longest-first within each
            # color family, the first match at the leftmost position will be
            # the longest valid one).
            if best is None or pos < best[0]:
                best = (pos, phrase)
    if best is None:
        return None
    # Title-case for display ("Ice Blue", "Rose Gold")
    return " ".join(w.capitalize() for w in best[1].split())


# Unicode emoji / pictograph ranges. Used to clean raw lines for display.
_EMOJI_RE = re.compile(
    "[" "\U0001F300-\U0001F6FF"  # symbols & pictographs, transport
        "\U0001F700-\U0001F77F"
        "\U0001F780-\U0001F7FF"
        "\U0001F800-\U0001F8FF"
        "\U0001F900-\U0001F9FF"  # supplemental symbols
        "\U0001FA00-\U0001FA6F"
        "\U0001FA70-\U0001FAFF"
        "\U00002600-\U000027BF"  # misc symbols & dingbats
        "\U0001F1E0-\U0001F1FF"  # flags
        "\U0000FE0F"             # variation selector
        "‍"                 # ZWJ
        "]+", flags=re.UNICODE,
)


# Distinguishing dial / case features beyond color. Two refs with the same
# color but different details (e.g. "5167R Black" vs "5167R Black diamond
# bezel") are meaningfully different watches; we record those features in a
# separate column so they don't pollute the color cell.
#
# Order matters: longer/more-specific phrases first so e.g. "full pave" beats
# "pave".
DETAIL_PATTERNS = [
    # Diamond / pavé variants — these dominate value differences
    (re.compile(r"\bfull[- ]?pav[eé]\b|\bfully[- ]?pav[eé]d?\b", re.I), "Full Pavé"),
    (re.compile(r"\bfactory[- ]?diamond\b|\bfactory[- ]?pav[eé]\b", re.I), "Factory Diamond"),
    (re.compile(r"\baftermarket[- ]?diamond\b|\baftermarket[- ]?pav[eé]\b", re.I), "Aftermarket Diamond"),
    (re.compile(r"\bdiamond[- ]?bezel\b|\bdiamond[- ]?dial\b", re.I), "Diamond"),
    (re.compile(r"\bpav[eé]d?\b|\bpave\b", re.I), "Pavé"),
    (re.compile(r"\bfull[- ]?diamond\b|\biced[- ]?out\b", re.I), "Full Diamond"),
    (re.compile(r"💎|\bdiamonds?\b", re.I), "Diamond"),
    (re.compile(r"\brainbow\b|🌈", re.I), "Rainbow"),
    # Indices vs Roman numerals — distinct dial layouts
    (re.compile(r"\broman\b|\brom\b(?!an)", re.I), "Roman"),
    (re.compile(r"\bbaguette\b|\bbag\b(?![a-z])", re.I), "Baguette"),
    (re.compile(r"\bindic(?:es|ies)\b|\bindex\b|\bbar[- ]?markers?\b|\bhour[- ]?markers?\b",
                re.I), "Indices"),
    # Limited / boutique / special editions
    (re.compile(r"\blimited\b|\bltd\b\s?\d+|\bbespoke\b|\bunique\s?pieces?\b", re.I), "Limited"),
    (re.compile(r"\bboutique\b", re.I), "Boutique"),
    (re.compile(r"\btiffany[- ]?stamped?\b", re.I), "Tiffany-stamped"),
    # Movement / case material highlights (only when notable)
    (re.compile(r"\bskeleton\b", re.I), "Skeleton"),
    (re.compile(r"\btourbillon\b", re.I), "Tourbillon"),
]


def extract_dial_details(line: str) -> str | None:
    """Return a short, comma-separated string of distinguishing features.

    Examples: 'Diamond', 'Pavé, Roman', 'Full Diamond, Limited'.
    Returns None when nothing notable is found.

    Patterns are applied longest-first; matched text is masked out before
    the next pattern, so 'Full Pavé' won't also fire the bare 'Pavé' rule.
    """
    masked = line
    found: list[str] = []
    for pat, label in DETAIL_PATTERNS:
        if pat.search(masked) and label not in found:
            found.append(label)
            masked = pat.sub(" ", masked)
    return ", ".join(found) if found else None


# ---------------------------------------------------------------------------
# Rolex legend (user-provided knowledge)
# ---------------------------------------------------------------------------
# The 6th (last) digit of a modern Rolex reference encodes the case metal.
# Only valid when reference begins with the Rolex 6-digit pattern.
ROLEX_METAL_MAP = {
    "0": "Steel",
    "1": "2T Rose Gold",
    "2": "Steel & Platinum",
    "3": "2T Yellow Gold",
    "4": "Steel & WG Bezel",
    "5": "Rose Gold",
    "6": "Platinum",
    "7": "Titanium",
    "8": "Yellow Gold",
    "9": "White Gold",
}

# Dial / bezel feature codes that some dealers append to the reference.
# Rolex-specific — for Patek/AP/VC the same letter often means a metal
# (e.g. Patek G = white gold), so we only apply this when the brand is Rolex.
# Order matters: longest first so 'NG' matches before 'G'.
ROLEX_DIAL_CODES = [
    ("TBR", "Trapeze Brilliant Bezel"),
    ("RBR", "Round Brilliant Bezel"),
    ("NG", "MOP + 10 Diamonds"),
    ("VI", "Diamonds at 6"),
    ("A",  "Baguette Indexes"),
    ("G",  "10 Diamonds"),
]

# Dealer nicknames → canonical names. Recognized in the raw line so a
# search for 'Pikachu' or 'Paul Newman' surfaces YML/PN abbreviations.
NICKNAMES = {
    "YML": "Pikachu",
    "PN": "Paul Newman",
}


def decode_rolex_ref(reference: str, brand: str | None) -> tuple[str | None, str | None]:
    """Decode (metal, dial_feature) from a Rolex reference.

    Returns (None, None) when reference is not Rolex or doesn't follow the
    6-digit + optional suffix pattern. The metal comes from the 6th digit;
    the dial feature comes from any A/G/Ng/Vi/RBR/TBR suffix.
    """
    if brand != "Rolex" or not reference:
        return None, None
    m = re.match(r"^(\d{6})([A-Z]{1,3})?$", reference.upper())
    if not m:
        return None, None
    digits, suffix = m.group(1), (m.group(2) or "")
    metal = ROLEX_METAL_MAP.get(digits[-1])
    dial_feature = None
    if suffix:
        for code, label in ROLEX_DIAL_CODES:
            if suffix == code:
                dial_feature = label
                break
    return metal, dial_feature


def extract_nickname(line: str) -> str | None:
    """Return the canonical nickname when an abbreviation appears in the line.

    e.g. 'YML green' → 'Pikachu'. Match is whole-word, case-sensitive (YML is
    distinctive enough that lowercase 'yml' is rare and we don't want to
    accidentally fire on common letter sequences in random words).
    """
    for code, name in NICKNAMES.items():
        if re.search(rf"\b{re.escape(code)}\b", line):
            return name
    return None


def strip_emojis(text: str) -> str:
    """Remove emojis and clean up whitespace for human-readable display."""
    cleaned = _EMOJI_RE.sub("", text)
    # Collapse repeated whitespace, strip stray punctuation residue
    cleaned = re.sub(r"[ \t]+", " ", cleaned).strip()
    return cleaned


_PRICE_MARKER_RE = re.compile(
    r"(?:HKD|USDT|USD|\$|💰|prix|price|\bprice\b)",
    re.I,
)


def _find_price_region_start(line: str) -> int:
    """Return the index where the price portion of the line starts.

    Refs live before the price; anything after the price marker is treated
    as price noise and ignored during reference extraction.
    """
    m = _PRICE_MARKER_RE.search(line)
    return m.start() if m else len(line)


_MOVEMENT_BEFORE = re.compile(r"\b(?:movement|calibre|caliber|cal\.?|kaliber|in-house)\s*(?:no\.?|number|#)?\s*:?\s*$", re.I)


def extract_reference(line: str) -> str | None:
    """Find the most specific reference, preferring matches BEFORE the price.

    The user noted that the reference is almost always at the start of the
    line; anything that looks like a reference but sits after `HKD`, `USDT`,
    `$`, etc. is much more likely to be a price typo (e.g. `868000hkd`
    matched as `8680`) and is rejected.
    """
    # Strip leading emojis/symbols. Also collapse year-suffix "2022y" → "2022 "
    # so it doesn't get captured as reference "2022Y".
    clean = re.sub(r"^[^\w\d]+", "", line)
    clean = re.sub(r"\b((?:19|20)\d{2})[Yy]\b", r"\1 ", clean)
    clean = re.sub(r"\b(?:19|20)\d0'?s\b", " ", clean, flags=re.I)  # 'Circa: 1970s'
    price_start = _find_price_region_start(clean)

    best: tuple[int, int, str] | None = None  # (pattern_priority, position, ref)
    fallback: tuple[int, int, str] | None = None
    for pat_idx, pat in enumerate(REFERENCE_PATTERNS):
        for m in pat.finditer(clean):
            ref = m.group(1).upper()
            pos = m.start()
            if pat_idx == _LABELLED_REF_IDX:
                # Last resort only: used when no other pattern found a ref.
                if len(ref) < 4 or not re.search(r"\d", ref):
                    continue
                if fallback is None or pos < fallback[0]:
                    fallback = (pos, pat_idx, ref)
                continue
            # Skip refs that appear inside the price region
            if pos >= price_start:
                continue
            # A movement number ('Movement: 2455/2', 'calibre 3235') is not a ref
            if _MOVEMENT_BEFORE.search(clean[max(0, pos - 25):pos]):
                continue
            # Reject pure 4-digit years (1990–2030)
            if re.fullmatch(r"(?:19[89]\d|20[0-3]\d)", ref):
                continue
            # Reject a year glued to a condition word ('2026new', '2023yr')
            if re.fullmatch(r"(?:19[89]\d|20[0-3]\d)(?:NEW|USED|N|YR|S)", ref):
                continue
            # Reject leading-zero numerics
            if re.fullmatch(r"\d{5,7}", ref) and ref.startswith("0"):
                continue
            # Reject digit+currency-code combos ('39750EUR', '868KHKD') —
            # these are prices with a glued-on currency word, not refs.
            if re.fullmatch(r"\d+(?:EUR|USD|USDT|HKD|K|M|MIL)", ref):
                continue
            # Prefer the leftmost ref overall; ties broken by pattern priority
            # (earlier patterns are more specific).
            cand = (pos, pat_idx, ref)
            if best is None:
                best = cand
            else:
                # Strict "leftmost wins"; only on equal position prefer specific pattern
                if cand[0] < best[0] or (cand[0] == best[0] and cand[1] < best[1]):
                    best = cand
    if best is None:
        best = fallback
    return best[2] if best else None


_MARKET_TALK = re.compile(r"\b(?:are|is)\s+going\s+(?:over|for|at|above)\b|\bgoing rate\b", re.I)


def is_listing_line(line: str) -> bool:
    """Heuristic: does this line look like a price listing?"""
    if not line.strip():
        return False
    if _MARKET_TALK.search(line):
        return False
    lo = line.lower()
    # Skip WTB
    for kw in WTB_KEYWORDS:
        if kw in lo:
            return False
    # Must have a price-ish thing (3+ consecutive digits anywhere)
    if not re.search(r"\d{3,7}", line):
        return False
    # Must have something currency-like or a reference shape
    has_currency = bool(
        re.search(r"(?:hkd|usdt|usd|eur)\b|\$|€|💰|\bk\b|\bm\b|mil", line, re.I)
    )
    has_ref = bool(extract_reference(line))
    return has_currency or has_ref


# Seller field that is *only* a phone number (WhatsApp displays the phone
# when the sender isn't in your contacts). Detect these so we can split
# 'seller' into a display name vs a phone number cleanly.
# Handles Unicode LRE/PDF marks that WhatsApp wraps around phone strings.
_PHONE_ONLY_RE = re.compile(
    r"^[\+‪‫⁦-⁩\s]*\+?\d[\d\s\-\(\)]{6,}\s*[‬⁩]?$"
)
_INVISIBLES_RE = re.compile(r"[‪-‮⁦-⁩]")


def extract_seller_phone(seller: str | None) -> str | None:
    """If the seller string is purely a phone number, return the normalized
    phone (invisible bidi marks stripped, whitespace collapsed). Return
    None when the seller is a name."""
    if not seller:
        return None
    stripped = _INVISIBLES_RE.sub("", seller).strip()
    if not stripped:
        return None
    if _PHONE_ONLY_RE.match(stripped):
        # Collapse internal whitespace
        return re.sub(r"\s+", " ", stripped).strip()
    return None


_RETAIL_PRICE = re.compile(
    r"\b(?:MSRP|RRP|retail(?!\s*ready)(?:\s+price)?|boutique\s+price)\b[^\d\n]{0,15}[\d][\d,\.]*\s*[kK]?",
    re.I,
)


def parse_line(line: str, posted_at: str, seller: str, message_context: str, source_file: str, *, dollar_is_usd: bool = False) -> Listing | None:
    # Strip WhatsApp strikethrough (~text~) and HK$ → HKD
    line = line.replace("~", "").replace("HK$", "HKD ")
    if not is_listing_line(line):
        return None
    ref = extract_reference(line)
    if not ref:
        return None
    # Mask the reference out of the line before price extraction so the
    # bare-number fallback can't mistake the ref for a price. Fixes cases
    # like 'Rolex 124060' where 124060 was captured as HKD 124,060.
    line_for_price = re.sub(re.escape(ref), " " * len(ref), line, flags=re.IGNORECASE)
    # 'MSRP is 20600 … take it for 12900': blank the retail figure.
    line_for_price = _RETAIL_PRICE.sub(lambda m: " " * len(m.group(0)), line_for_price)
    # 'Serial: 5.7M' is a serial range, not 5.7 million
    line_for_price = re.sub(r"\bserial\s*(?:no\.?|number)?\s*[:#]\s*[\w.]+", lambda m: " " * len(m.group(0)),
                            line_for_price, flags=re.I)
    hkd, usdt, eur, _ = extract_price(line_for_price, dollar_is_usd=dollar_is_usd)
    if hkd is None and usdt is None and eur is None:
        return None
    condition, full_set = extract_condition(line)
    # Condition fallback from context (e.g., "VC New Stock" header above)
    if condition is None:
        ctx_lo = message_context.lower()
        if "new stock" in ctx_lo or "✨new" in ctx_lo or "new patek" in ctx_lo:
            condition = "new"
        elif "used stock" in ctx_lo or "used full set" in ctx_lo:
            condition = "used"
    year, month = extract_year_month(line)
    color = extract_color(line)
    details = extract_dial_details(line)
    brand = infer_brand(ref, message_context)
    metal, dial_feature = decode_rolex_ref(ref, brand)
    # If the Rolex suffix unlocks a distinguishing dial feature, fold it
    # into dial_details so it shows up in the Dial column.
    if dial_feature:
        if details:
            if dial_feature not in details:
                details = f"{details}, {dial_feature}"
        else:
            details = dial_feature
    nickname = extract_nickname(line)
    seller_phone = extract_seller_phone(seller)

    return Listing(
        posted_at=posted_at,
        seller=seller,
        brand=brand,
        reference=ref,
        dial_color=color,
        year_made=year,
        month_made=month,
        condition=condition,
        price_hkd=hkd,
        price_usdt=usdt,
        full_set=full_set,
        raw_line=line.strip(),
        # The full message isn't shown anywhere and was half the DB size;
        # the original is still in the export file.
        raw_message="",
        source_file=source_file,
        confidence="regex",
        clean_line=strip_emojis(line),
        dial_details=details,
        metal=metal,
        nickname=nickname,
        price_eur=eur,
        seller_phone=seller_phone,
    )


def iter_messages(text: str) -> Iterator[tuple[str, str, str]]:
    """Yield (posted_at_iso, seller, body) per WhatsApp message."""
    current_dt = None
    current_seller = None
    current_body: list[str] = []

    for raw in text.splitlines():
        m = MESSAGE_HEADER.match(raw)
        if m:
            if current_dt is not None:
                yield current_dt, current_seller, "\n".join(current_body)
            date_s, time_s, seller, msg = m.groups()
            try:
                dt = datetime.strptime(f"{date_s} {time_s}", "%d/%m/%Y %H:%M:%S")
                current_dt = dt.isoformat()
            except ValueError:
                current_dt = None
            current_seller = seller.strip().lstrip("~ ").strip()
            current_body = [msg]
        else:
            if current_dt is not None:
                current_body.append(raw)
    if current_dt is not None:
        yield current_dt, current_seller, "\n".join(current_body)


def is_system_message(body: str) -> bool:
    lo = body.lower()
    return any(h in lo for h in SYSTEM_HINTS)


@dataclass
class ParseResult:
    listings: list[Listing] = field(default_factory=list)
    unparsed: list[dict] = field(default_factory=list)  # candidate lines we couldn't parse

    def summary(self) -> str:
        return (
            f"listings={len(self.listings)} "
            f"unparsed_candidates={len(self.unparsed)}"
        )


# Some dealers break copy-paste with invisible characters inside their prices
# ('HKD 71\ufeff9K', 'hkd5\u180e60k', 'US\u2060D') and use styled letters
# ('𝙿𝙰𝚃𝙴𝙺'). Strip the invisibles and fold styled/fullwidth text to plain.
_INVISIBLE = re.compile("[\u00ad\u034f\u180e\u200b-\u200f\u202a-\u202e\u2060-\u2064\ufeff]")


# A run of 2+ keycap digits is a number ('1️⃣7️⃣7️⃣0️⃣0️⃣', '4️⃣7️⃣,5️⃣9️⃣0️⃣'); a lone
# keycap is a list bullet ('1️⃣ 127236 …') and is left alone.
_KEYCAP_DIGIT = "[0-9]\ufe0f?\u20e3"
_KEYCAP_RUN = re.compile(f"{_KEYCAP_DIGIT}(?:[,.]?{_KEYCAP_DIGIT})+")
_KEYCAP = re.compile("([0-9])\ufe0f?\u20e3")


_BOLD_IN_NUMBER = re.compile(r"(?<=\d)\*+(?=[\d,.])|(?<=[\d,.])\*+(?=\d)")


def clean_text(text: str) -> str:
    import unicodedata
    text = _KEYCAP_RUN.sub(lambda m: _KEYCAP.sub(r"\1", m.group(0)), text)
    text = text.replace("\U0001F4B2", "$")  # 💲 heavy dollar sign = '$'
    text = _BOLD_IN_NUMBER.sub("", text)    # '21**,**000' → '21,000'

    return _INVISIBLE.sub("", unicodedata.normalize("NFKC", text))


# ---------------------------------------------------------------------------
# Safety net for US Facebook posts (one watch per post). Used only when the
# regular passes found nothing in a post, so no priced deal is dropped.
# ---------------------------------------------------------------------------
_FB_NUM = r"(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d{4,7}|\d{1,3}(?:[.,]\d{1,3})?)\s?([kK]\b)?"
_FB_TAIL = r"(?:\s*(?:USD|\$))?[\s*]*(?:\+|plus|and|&|➕)[\s*]*(?:a\s+)?(?:label|lbl|lab\b|l\b|shipping|ship\b|🏷|✈|🚀|🚢|📦)"
_FB_PRICE_RULES = [
    # 1. '13.5 + 🏷️', '34,5 USD + label', '360+Shipping', '$12.5 PLUS LABEL'
    (re.compile(r"(?<![\d.,/])\$?\s?" + _FB_NUM + _FB_TAIL, re.I), True),
    # 2. 'PRICE VIA WIRE 38,950', 'Offered at 32,750', 'Asking 39,500', 'Price: 53k'
    (re.compile(r"\b(?:price|asking|offered at|available at|now|selling)\b[^\d\n]{0,15}?\$?\s?" + _FB_NUM, re.I), True),
    # 3. '38,950 SHIPPED', '33500 SHIPPED OBO', '22.5 #rwb' at a line end
    (re.compile(r"(?<![\d.,/])\$?" + _FB_NUM + r"\s*(?:shipped|obo|firm|\+\s*✈|delivered|#(?:rwb|mda|tmc)\b)", re.I), True),
    # 4. '$27,200', '27,200$', '67,997 USD', '💰21.5'
    (re.compile(r"(?:\$|💰)\s?" + _FB_NUM, re.I), False),
    (re.compile(r"(?<![\d.,/])" + _FB_NUM + r"\s?(?:\$|USD\b)", re.I), False),
]


def _fb_amount(num: str, k: str | None, scale_small: bool) -> int | None:
    if re.fullmatch(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?", num):
        val = float(num.replace(",", ""))
    else:
        val = float(num.replace(",", "."))  # '34,5' = 34.5 (European decimal)
    if k:
        val *= 1000
    elif val < 1000 and (scale_small or "." in num or "," in num):
        val *= 1000  # US dealers drop the k: '13.5 + label' = 13,500
    val = int(round(val))
    return val if 1000 <= val <= 5_000_000 else None


def parse_fb_post(body: str, posted_at: str, seller: str, source_file: str) -> Listing | None:
    text = _RETAIL_PRICE.sub(" ", body)
    text = re.sub(r"\b(?:CC|credit card|card fee|cc fee)[^\n]{0,25}?\d+(?:\.\d+)?\s?%", " ", text, flags=re.I)
    text = re.sub(r"\badd\s+\$?\d+[^\n]{0,30}", " ", text, flags=re.I)  # 'add $85 for ship'
    price = None
    for rx, scale_small in _FB_PRICE_RULES:
        for m in rx.finditer(text):
            # skip years, dates and sizes
            if re.fullmatch(r"(?:19|20)\d{2}", m.group(1)):
                continue
            price = _fb_amount(m.group(1), m.group(2), scale_small)
            if price:
                break
        if price:
            break
    if not price:
        return None
    lines = [ln.strip() for ln in body.splitlines() if ln.strip()]
    ref = None
    for ln in lines:
        ref = extract_reference(ln)
        if ref:
            break
    if not ref:
        head = "\n".join(lines[:4])
        m = re.search(r"\b(?:ref\.?|reference)\s*[:#]?\s*([1-9]\d{4})\b", body, re.I) \
            or re.search(r"(?<![\d$.,])\b(\d{4}-\d{4})\b", head) \
            or re.search(r"(?<![\d$.,])\b([1-9]\d{4})\b(?![.,]\d)(?!\s*(?:\+|plus|usd|\$))", head, re.I)
        ref = m.group(1) if m else ""
    if ref.isdigit():  # '126500 / 126500LN' → keep the fuller form
        m = re.search(rf"\b{ref}([A-Z]{{2,5}})\b", body.upper())
        if m and not m.group(1).startswith(("MM", "USD", "K")):
            ref += m.group(1)
    title = next((ln for ln in lines if not re.fullmatch(r"(?:#\w+\s*)+", ln)), "")
    one = " ".join(lines)
    year, month = extract_year_month(one)
    condition, full_set = extract_condition(one)
    brand = infer_brand(ref, body) if ref else infer_brand("", body)
    # 5-digit Rolex refs fall through to the 4-digit Patek guess: undo it
    if brand == "Patek Philippe" and re.fullmatch(r"[1-9]\d{4}", ref or "") \
            and not re.search(r"patek|\bPP\b|nautilus|aquanaut|calatrava", body, re.I):
        brand = None
    if brand is None and re.search(r"\b(?:RLX|R[0o]L[3e]X|RX)\b|president|\b1908\b|day-?date|d@y-?d@te", body, re.I):
        brand = "Rolex"
    if brand is None and re.fullmatch(r"1[4-9]\d{3}|[67]\d{4}", ref or ""):
        brand = "Rolex"  # 16713, 16520, 69178, 18239
    if brand is None and re.search(r"\bAP\b|AyeePee|Ay Pea|R[0o]{2}\b", body):
        brand = "Audemars Piguet"
    metal, _ = decode_rolex_ref(ref, brand) if ref else (None, None)
    return Listing(
        posted_at=posted_at, seller=seller, brand=brand, reference=ref,
        dial_color=extract_color(title), year_made=year, month_made=month,
        condition=condition, price_hkd=None, price_usdt=price, full_set=full_set,
        raw_line=one[:1500], raw_message="", source_file=source_file,
        confidence="fb", clean_line=strip_emojis(one)[:600],
        dial_details=extract_dial_details(title), metal=metal,
        nickname=extract_nickname(one), price_eur=None, seller_phone=None,
    )


# US dealers write card dates month-first: 'Fresh 12/17', 'Dated 12/23',
# '6/26 date', 'Box and Papers 11/26', '11/2026'. (HK writes yy/mm.)
_US_MM_YY = re.compile(r"(?<![\d/.$])(0?[1-9]|1[0-2])\s?/\s?((?:19|20)\d{2}|\d{2})(?![\d/%])")
_US_YEAR = re.compile(r"(?<![\d$.,#/-])(19[5-9]\d|20[0-2]\d)(?:s\b)?(?![\d,.%])")


def _us_card_date(text: str) -> tuple[int | None, int | None]:
    for m in _US_MM_YY.finditer(text):
        yy = m.group(2)
        year = int(yy) if len(yy) == 4 else 2000 + int(yy)
        if 2000 <= year <= 2026:
            return year, int(m.group(1))
    return None, None


def _us_fill_dates(listings: list, body: str) -> None:
    """Fill missing year/month on US posts from the whole post, not just the
    price line. Only when the post is about one watch, so a date can't be
    pinned on the wrong piece of a stock list."""
    if len(listings) != 1:
        return
    l = listings[0]
    text = " ".join(body.split())
    # not the watch's date: shop founding year, warranty end, service date
    text = re.sub(r"\b(?:since|est\.?|established|founded|in business)\s+(?:in\s+)?\d{4}"
                  r"|\b(?:warranty|guarantee|valid)\s+(?:through|until|till|to|thru|expires?)\s+(?:\w+\s+)?\d{4}"
                  r"|\b(?:service[d]?|rsc)\s*\(?\s*(?:in\s+|on\s+|card\s+)?(?:\w+\s+)?\d{4}\)?",
                  " ", text, flags=re.I)
    text = re.sub(r"\b\d{4}\s+(?:rsc|service|serviced)\b|\bservice\s+(?:card\s+|paper\s+)?(?:from|dated|in)\s+\d{4}|\b(?:discontinued|launched|introduced|released)\b[^.]{0,20}?\d{4}",
                  " ", text, flags=re.I)
    # a year the first pass read from one of those masked phrases is wrong
    if l.year_made is not None and str(l.year_made) not in text \
            and f"/{str(l.year_made)[2:]}" not in text:
        l.year_made, l.month_made = None, None
    if l.year_made is not None and l.year_made > 2026:
        l.year_made, l.month_made = None, None  # a future date is a warranty end
    m = re.search(r"\bYear\s*[:\-]\s*((?:19|20)\d{2})\b", text, re.I)
    if m:  # 'Year: 2006/2007' is the seller's own answer: it wins
        if l.year_made != int(m.group(1)):
            l.year_made, l.month_made = int(m.group(1)), None
    if l.year_made is None:
        y, m = _us_card_date(text)
        if y is None:
            y2, m2 = extract_year_month(text)
            if y2 and 1950 <= y2 <= 2026:
                y, m = y2, m2
        if y is None:
            ym = _US_YEAR.search(text)
            if ym:
                y = int(ym.group(1))
        if y is not None:
            l.year_made, l.month_made = y, m
    elif l.month_made is None:
        y, m = _us_card_date(text)
        if y == l.year_made:
            l.month_made = m


_NOT_FOR_SALE = re.compile(
    r"ref(?:erence)?\.? ?checks?\b|check on myself|vouch|\bwtb\b|looking for|\biso\b|"
    r"auction|no reserve|top \d bids|\bsold\b|\$old\b|\bbids?\b",
    re.I,
)


def parse_export(path: Path, *, dollar_is_usd: bool = False, since: str | None = None) -> ParseResult:
    """since: ISO date/datetime; messages posted before it are skipped
    (exports always contain the whole chat history)."""
    text = clean_text(path.read_text(encoding="utf-8"))
    result = ParseResult()
    source_file = path.name

    for posted_at, seller, body in iter_messages(text):
        if since and posted_at < since:
            continue
        before = len(result.listings)
        _parse_one_message(result, posted_at, seller, body, source_file, dollar_is_usd)
        if dollar_is_usd and len(result.listings) == before and not _NOT_FOR_SALE.search(body):
            fb = parse_fb_post(_MEDIA_MARKER.sub("", body), posted_at, seller or "", source_file)
            if fb:
                result.listings.append(fb)
        if dollar_is_usd:
            _us_fill_dates(result.listings[before:], body)
            for l in result.listings[before:]:
                # older 5-digit Rolex (16710, 16520, 69178) have no shape rule
                if l.brand is None and re.fullmatch(r"1[4-9]\d{3}|[67]\d{4}|1665|1601|1675|5513", l.reference or ""):
                    l.brand = "Rolex"
    return result


def _parse_one_message(result: "ParseResult", posted_at: str, seller: str, body: str,
                       source_file: str, dollar_is_usd: bool) -> None:
    if True:
        body = _MEDIA_MARKER.sub("", body)
        if is_system_message(body):
            return
        if not body.strip():
            return
        # Skip pure WTB messages (the whole message starts with looking-for)
        first_line_lo = body.strip().splitlines()[0].lower() if body.strip() else ""
        if any(kw in first_line_lo for kw in ("looking for", "wtb", "[wtb]", "looking")):
            return
        # ---- Whole-message pre-pass ----
        # WhatsApp Web-scraped messages (WDG format) put the ref and price
        # on separate lines with blank lines and junk (SKU, URL, "104 Ko")
        # in between. If the whole message body contains EXACTLY one
        # meaningful reference and one price, treat it as a single listing.
        # Dense multi-listing dealer messages (HK stock lists) skip this
        # and fall through to line-by-line parsing.
        def _is_junk(ln: str) -> bool:
            """Skip WhatsApp Web scrape artifacts that would otherwise
            confuse reference/price extraction."""
            s = ln.strip()
            if not s:
                return True
            if re.match(r"^\d{1,3}\s?Ko\s*$", s):        # "104 Ko" file size
                return True
            if re.match(r"^SKU\s*:", s, re.I):           # "SKU: 16341"
                return True
            if s.startswith("http"):                     # URL (may embed fake refs)
                return True
            if re.match(r"^\d{1,2}:\d{2}\s*$", s):       # dangling send-time
                return True
            return False

        keep_lines = [ln.strip() for ln in body.splitlines() if not _is_junk(ln)]

        # Count unique refs in the cleaned body only
        all_refs = set()
        for ln in keep_lines:
            r = extract_reference(ln)
            if r:
                all_refs.add(r.upper())
        if dollar_is_usd and len(all_refs) > 1:
            # One watch written two ways in a post ('126719BLRO' … 'Reference:
            # 126719 BLRO'): a bare-digit ref that starts a fuller ref is the same.
            all_refs = {r for r in all_refs
                        if not (r.isdigit() and any(o != r and o.startswith(r) for o in all_refs))}
        if len(all_refs) == 1:
            combined = " ".join(keep_lines)
            # WTB check on the FULL body — the first-line filter above only
            # catches messages starting with the keyword. Some WTB posts have
            # a photo caption / greeting first and the "wtb"/"looking" further
            # down.
            combined_lo = combined.lower()
            if any(kw in combined_lo for kw in WTB_KEYWORDS):
                return
            listing = parse_line(combined, posted_at, seller or "", body, source_file, dollar_is_usd=dollar_is_usd)
            if listing:
                listing.raw_line = combined
                result.listings.append(listing)
                return

        # ---- Line-by-line pass (dense dealer stock lists) ----
        lines = [ln.strip() for ln in body.splitlines()]
        pending_ref_line: str | None = None  # a line that has a ref but no price
        for line in lines:
            if not line:
                # NOTE: don't reset pending — blank lines inside a single
                # message body are common in WhatsApp Web scrapes.
                continue
            listing = parse_line(line, posted_at, seller or "", body, source_file, dollar_is_usd=dollar_is_usd)
            if listing:
                result.listings.append(listing)
                pending_ref_line = None
                continue

            # Maybe this is a ref-only line (no price) — remember for pairing
            ref = extract_reference(line)
            hkd, usdt, eur, _ = extract_price(line, dollar_is_usd=dollar_is_usd)
            has_price_marker = bool(
                re.search(r"(?:hkd|usdt|usd|eur|💰|€)", line, re.I) or "$" in line
            )
            if ref and not (hkd or usdt or eur) and not has_price_marker \
                    and not any(kw in line.lower() for kw in WTB_KEYWORDS):
                pending_ref_line = line
                continue

            # Maybe this is a price-only line and we have a pending ref above
            if pending_ref_line and (hkd or usdt or eur or has_price_marker) and not ref:
                combined = f"{pending_ref_line} {line}"
                listing = parse_line(combined, posted_at, seller or "", body, source_file, dollar_is_usd=dollar_is_usd)
                if listing:
                    listing.raw_line = combined
                    result.listings.append(listing)
                    pending_ref_line = None
                    continue

            # Otherwise: candidate for LLM fallback
            if has_price_marker and re.search(r"\d{3,}", line) \
                    and not any(kw in line.lower() for kw in WTB_KEYWORDS):
                result.unparsed.append({
                    "posted_at": posted_at,
                    "seller": seller,
                    "line": line,
                    "message_context": body[:500],
                    "source_file": source_file,
                })


if __name__ == "__main__":
    import argparse
    import json
    ap = argparse.ArgumentParser()
    ap.add_argument("export", type=Path)
    ap.add_argument("--show-unparsed", action="store_true")
    ap.add_argument("--limit", type=int, default=20)
    args = ap.parse_args()

    res = parse_export(args.export)
    print(res.summary())
    print("\nSample listings:")
    for l in res.listings[: args.limit]:
        print(json.dumps(asdict(l), ensure_ascii=False))
    if args.show_unparsed:
        print("\nUnparsed candidates (first 30):")
        for u in res.unparsed[:30]:
            print(u["line"])
