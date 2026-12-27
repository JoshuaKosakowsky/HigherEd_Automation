"""Check-face evidence and suggested marks in normalized, displayed page coordinates."""

from __future__ import annotations

from dataclasses import dataclass, field
import re


@dataclass(frozen=True)
class Box:
    left: float
    top: float
    right: float
    bottom: float

    def padded(self, x: float, above: float, below: float) -> Box:
        return Box(max(0, self.left - x), max(0, self.top - above),
                   min(1, self.right + x), min(1, self.bottom + below))


@dataclass(frozen=True)
class Line:
    text: str
    box: Box


@dataclass(frozen=True)
class Mark:
    page: int
    kind: str
    box: Box


@dataclass
class Finding:
    status: str = "Unrelated"
    marks: list[Mark] = field(default_factory=list)
    issuer: str = ""
    number: str = ""


NEEDS_REVIEW = "Needs Review"
MICR_SYMBOLS = "⑆⑇⑈⑉"
NUMBER_LABEL = re.compile(r"\b(?:check|cheque)\s*(?:number|no\.?|#)?\s*[:#]?\s*(\d{2,12})\b", re.I)
PAYEE_LABEL = re.compile(r"\bpay\s+to(?:\s+the)?\s+order(?:\s+of)?\b", re.I)
# These broader patterns apply only after the page has qualified for review.
SERIAL_LABEL = re.compile(
    r"(?:(?:check|cheque|chk|ck)\.?\s*(?:number|num|nbr|no\.?)?|no\.?|#)\s*[:#-]?\s*([0-9]{2,12})?", re.I,
)
OTHER_NUMBER = re.compile(r"\b(?:invoice|account|acct|routing|date|amount|zip|voucher|reference)\b", re.I)
MAKER_LABEL = re.compile(
    r"(?:maker|drawer|issuer|payor|payer|issued by|drawn by)(?: name)?(?:(?:\s*[:-]\s*|\s+)(.*))?", re.I,
)
ORGANIZATION = re.compile(
    r"\b(?:incorporated|inc|llc|llp|pllc|ltd|limited|corp(?:oration)?|co|company|association|foundation|"
    r"university|college|school district|services|enterprises|group|associates|city of|county of|state of)\b", re.I,
)
ADDRESS = re.compile(r"^(?:p\.?\s*o\.?\s*box\b|[0-9]+\s+\S+.*\s+\S+)", re.I)
NON_MAKER = re.compile(
    r"\b(?:banks?|banking|credit union|fdic|payee|pay to|payable|accounts?|acct|routing|check|cheque|"
    r"invoice|remittance|voucher|date|amount|signature|void|dollars|memo|phone|fax|bill to|remit to|"
    r"payment advice|do not cash|for deposit only)\b|,\s*CO$|[0-9]{4}|[⑆⑇⑈⑉<>:\"/\\|?*@$]", re.I,
)


def maker_key(name: str) -> str:
    """Match a repeat reading conservatively, keeping legal suffixes and spelling."""
    name = " ".join(name.split())
    key = " ".join(name.casefold().replace(".", "").replace(",", " ").split())
    if (NON_MAKER.search(name) or ADDRESS.match(name) or ORGANIZATION.fullmatch(key)
            or sum(c.isdigit() for c in key) >= 4 or sum(c.isalpha() for c in key) < 3):
        return ""
    return key


def _routing(group: str) -> bool:
    if len(group) != 9 or len(set(group)) == 1:
        return False
    return sum(int(digit) * weight for digit, weight in zip(group, (3, 7, 1) * 3)) % 10 == 0


def _micr_strength(text: str) -> int:
    groups = re.findall(r"[0-9]+", text)
    digits = sum(map(len, groups))
    symbols = sum(text.count(symbol) for symbol in MICR_SYMBOLS)
    if symbols >= 2 and digits >= 8:
        return 2
    # OCR can drop or substitute E-13B separators. A routing checksum alone
    # would also match numbers printed on remittance instructions.
    if re.search(r"[a-zA-Z]{3}|[$%/]", text):
        return 0
    if digits >= 14 and any(_routing(group) for group in groups) and len(groups) >= 2:
        return 2
    return int((symbols > 0 and digits >= 6) or
               (digits >= 14 and (len(groups) >= 2 or digits >= 18)))


def _numeric_rows(lines: list[Line]) -> list[Line]:
    """Join OCR fragments of one printed band using their baseline and proximity."""
    fragments = [line for line in lines if re.search(r"[0-9⑆⑇⑈⑉]", line.text)
                 and not re.search(r"[a-zA-Z]{3}", line.text)]
    rows: list[list[Line]] = []
    for line in sorted(fragments, key=lambda item: item.box.left):
        for row in rows:
            last = row[-1].box
            overlap = min(last.bottom, line.box.bottom) - max(last.top, line.box.top)
            if (overlap > .5 * min(last.bottom - last.top, line.box.bottom - line.box.top)
                    and line.box.left - last.right <= .10):
                row.append(line)
                break
        else:
            rows.append([line])
    return [Line(" ".join(part.text for part in row),
                 Box(min(p.box.left for p in row), min(p.box.top for p in row),
                     max(p.box.right for p in row), max(p.box.bottom for p in row))) for row in rows]


def _beside_or_below(label: Box, value: Box) -> bool:
    """OCR may return the field label and its value as separate boxes."""
    height = label.bottom - label.top
    same_row = label.top <= (value.top + value.bottom) / 2 <= label.bottom
    aligned = value.left < label.right and value.right > label.left
    return ((same_row and -.01 <= value.left - label.right <= .08)
            or (aligned and 0 <= value.top - label.bottom <= 1.5 * height))


def _printed_number(header: list[Line], left: float, band_text: str, has_payee: bool) -> Line | None:
    # MICR layouts vary. Compare whole tokens against a separately printed
    # serial, never copy a bank field or a substring of a merged digit run.
    groups = re.findall(r"[0-9]+", band_text)
    serial = ""
    if len(groups) == 3 and sum(map(_routing, groups)) == 1:
        if _routing(groups[0]):
            serial = groups.pop().lstrip("0")
        elif _routing(groups[1]):
            serial = groups.pop(0).lstrip("0")
    elif len(groups) == 2 and len(groups[0]) >= 15 and _routing(groups[0][:9]):
        # OCR can merge routing and account while leaving the serial separate.
        serial = groups.pop().lstrip("0")
        groups.append(groups[0][9:])
    excluded = {group.lstrip("0") for group in groups}
    other_labels = [line.box for line in header if OTHER_NUMBER.search(line.text)]

    def plausible(value: Line) -> bool:
        digits = value.text.lstrip("0")
        return (bool(digits) and not _routing(value.text) and digits not in excluded
                and not any(_beside_or_below(box, value.box) for box in other_labels))

    numbers = [line for line in header if re.fullmatch(r"[0-9]{2,12}", line.text) and plausible(line)]
    labeled = {}
    for line in header:
        match = SERIAL_LABEL.fullmatch(line.text)
        if not match:
            continue
        if match[1]:
            value = Line(match[1], line.box)
            if plausible(value):
                labeled[value.text] = value
        else:
            for value in numbers:
                if _beside_or_below(line.box, value.box):
                    labeled[value.text] = value
    if len(labeled) == 1:
        return next(iter(labeled.values()))
    candidates = labeled or {v.text: v for v in numbers if v.box.left >= left + .25 and len(v.text) >= 3}
    matches = [value for value in candidates.values() if value.text.lstrip("0") == serial]
    if len(matches) == 1:
        return matches[0]
    if has_payee and len(candidates) == 1 and not serial:
        return next(iter(candidates.values()))
    return None


def _maker(header: list[Line], left: float, number: Line | None, has_payee: bool) -> str:
    names = {}
    explicit = {}
    addresses = [line.box for line in header if ADDRESS.match(line.text)]
    labels = [line.box for line in header if (match := MAKER_LABEL.fullmatch(line.text)) and not match[1]]
    suffixes = [line for line in header if ORGANIZATION.fullmatch(line.text.replace(".", ""))]
    for line in header:
        label = MAKER_LABEL.fullmatch(line.text)
        if line in suffixes or (label and not label[1]):
            continue
        text = (label[1] if label else line.text).strip()
        # A logo and its legal suffix can be separate OCR regions.
        adjacent = [part.text for part in suffixes if 0 <= part.box.left - line.box.right <= .04
                    and line.box.top <= (part.box.top + part.box.bottom) / 2 <= line.box.bottom]
        if len(adjacent) == 1:
            text += " " + adjacent[0]
        if NON_MAKER.search(text) or ADDRESS.match(text) or not re.search(r"[a-zA-Z]{2}", text):
            continue
        key = text.casefold().replace(".", "")
        if ORGANIZATION.fullmatch(key):
            continue
        if label or any(_beside_or_below(box, line.box) for box in labels):
            explicit[key] = text
            continue
        if abs(line.box.left - left) > .18:
            continue
        # Without a payee boundary, stay near the printed serial to avoid the recipient.
        height = line.box.bottom - line.box.top
        if not has_payee and (not number or abs(line.box.top - number.box.top) > 2 * height):
            continue
        above_address = any(
            abs(address.left - line.box.left) < .05 and 0 < address.top - line.box.top <= 2.5 * height
            for address in addresses
        )
        if ORGANIZATION.search(key) or above_address:
            names[key] = text
    choices = explicit or names
    return next(iter(choices.values())) if len(choices) == 1 else ""


def _suggest_fields(finding: Finding, lines: list[Line], rows: list[Line], band: Box | None) -> None:
    # Measure the header relative to the check, which can be anywhere on a
    # full sheet. Nothing on the MICR baseline belongs in a filename.
    above = [line for line in lines if not band or line.box.bottom <= band.top]
    payee = max((line.box for line in above if re.search(r"\bpay\s+to\b", line.text, re.I)),
                key=lambda box: box.top, default=None)
    if payee:
        depth = band.top - payee.top if band else .30
        header = [line for line in above if payee.top - depth <= line.box.top and line.box.bottom <= payee.top]
        left = payee.left
    elif band:
        header = [line for line in above if band.top - line.box.top <= 24 * (band.bottom - band.top)]
        left = band.left
    else:
        header, left = above, 0.
    header = [Line(" ".join(line.text.split()), line.box) for line in header]
    band_text = " ".join(row.text for row in rows if band and row.box.top < band.bottom and band.top < row.box.bottom)
    number = _printed_number(header, left, band_text, payee is not None)
    if number:
        finding.number = number.text
    finding.issuer = _maker(header, left, number, payee is not None)


def inspect_page(page: int, lines: list[Line], printed_bands: tuple[Box, ...] = ()) -> Finding:
    if not lines and not printed_bands:
        return Finding(NEEDS_REVIEW)
    rows = _numeric_rows(lines)
    bands = [(line, _micr_strength(line.text)) for line in rows]
    payees = [line for line in lines if PAYEE_LABEL.search(line.text)]
    signatures = [line for line in lines if re.search(r"\b(?:authorized signature|signature of issuer)\b", line.text, re.I)]
    labels = any(NUMBER_LABEL.search(line.text) for line in lines)
    strong_bands = printed_bands or tuple(line.box for line, score in bands if score == 2)
    candidates = [line.box for line, score in bands if score]
    for printed in printed_bands:
        # Use the union if visual and optical evidence found the same band.
        overlaps = [b for b in candidates if b.top < printed.bottom and printed.top < b.bottom
                    and b.left < printed.right and printed.left < b.right]
        for box in overlaps:
            candidates.remove(box)
        group = [printed, *overlaps]
        candidates.append(Box(min(b.left for b in group), min(b.top for b in group),
                              max(b.right for b in group), max(b.bottom for b in group)))
    if not (candidates or payees or (labels and signatures)):
        return Finding()
    # Optical readers sometimes join the routing and account fields into one
    # run of digits. Independent check-face labels corroborate that weaker band.
    corroborated = candidates and payees and (labels or signatures)
    finding = Finding("Check" if strong_bands or corroborated else NEEDS_REVIEW)
    if len(printed_bands) > 1 or (len(payees) > 1 and len(candidates) > 1):
        finding.status = "Multiple check pages"
    for band in candidates:
        height = band.bottom - band.top
        finding.marks.append(Mark(page, "MICR", band.padded(.025, height * .45, height * .45)))
    for label in signatures:
        box = label.box
        height = box.bottom - box.top
        finding.marks.append(Mark(page, "Signature", box.padded(.05, max(.045, 2.3 * height), height * .5)))
    anchors = strong_bands or candidates
    if finding.status != "Multiple check pages" and len(anchors) <= 1:
        _suggest_fields(finding, lines, rows, anchors[0] if anchors else None)
    return finding


def combine_pages(pages: list[Finding]) -> Finding:
    candidates = [p for p in pages if p.status != "Unrelated"]
    if not candidates:
        return Finding()
    strong = [p for p in candidates if p.status == "Check"]
    primary = (strong or candidates)[0]
    result = Finding(primary.status, [m for p in candidates for m in p.marks],
                     primary.issuer, primary.number)
    if len(strong) > 1 or any(p.status == "Multiple check pages" for p in candidates):
        result.status = "Multiple check pages"
    return result
