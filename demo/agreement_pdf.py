"""Renewal agreement draft as a PDF, with no third-party dependency (text only, built-in Helvetica / Courier).

``render(state, drafted_payload)`` returns the bytes of a PDF for a case that has an agreement draft.
"""

from __future__ import annotations

from datetime import date

PAGE_W, PAGE_H, MARGIN = 595, 842, 56          # A4 in points
BODY = 10.5


def _esc(text: str) -> str:
    data = text.encode("cp1252", "replace").decode("cp1252")
    return data.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _wrap(text: str, size: float, width: float, mono: bool = False) -> list[str]:
    per_char = size * (0.6 if mono else 0.5)         # a slightly generous average glyph width
    limit = max(int(width / per_char), 10)
    out: list[str] = []
    for para in text.split("\n"):
        line = ""
        for word in para.split(" "):
            if len(line) + len(word) + (1 if line else 0) > limit:
                if line:
                    out.append(line)
                line = word
            else:
                line = f"{line} {word}" if line else word
        out.append(line)
    return out


class _Doc:
    def __init__(self) -> None:
        self.pages: list[list[str]] = []
        self.y = 0.0
        self._new_page()

    def _new_page(self) -> None:
        self.pages.append([])
        self.y = PAGE_H - MARGIN
        # footer
        self.pages[-1].append(self._text("F1", 8, MARGIN, 30, "DRAFT - for review. Sample data from the demo; "
                                         "not a signed or binding agreement.", grey=True))

    @staticmethod
    def _text(font: str, size: float, x: float, y: float, text: str, grey: bool = False) -> str:
        colour = "0.45 g" if grey else "0 g"
        return f"BT {colour} /{font} {size} Tf {x:.1f} {y:.1f} Td ({_esc(text)}) Tj ET"

    def line(self, text: str, *, font: str = "F1", size: float = BODY, indent: float = 0, gap: float = 4) -> None:
        mono = font == "F3"
        for part in _wrap(text, size, PAGE_W - 2 * MARGIN - indent, mono):
            if self.y < MARGIN + 20:
                self._new_page()
            self.pages[-1].append(self._text(font, size, MARGIN + indent, self.y, part))
            self.y -= size + gap

    def space(self, pts: float) -> None:
        self.y -= pts

    def rule(self) -> None:
        if self.y < MARGIN + 20:
            self._new_page()
        self.pages[-1].append(f"0.75 G 0.5 w {MARGIN} {self.y + 4:.1f} m {PAGE_W - MARGIN} {self.y + 4:.1f} l S")
        self.y -= 8

    def heading(self, text: str) -> None:
        self.space(8)
        self.line(text, font="F2", size=12, gap=5)

    def bytes(self) -> bytes:
        objs: list[bytes] = []

        def add(b: str | bytes) -> int:
            objs.append(b.encode("latin-1") if isinstance(b, str) else b)
            return len(objs)

        add("<< /Type /Catalog /Pages 2 0 R >>")                      # 1
        add("")                                                      # 2 (filled in below)
        add("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")        # 3 F1
        add("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>")   # 4 F2
        add("<< /Type /Font /Subtype /Type1 /BaseFont /Courier /Encoding /WinAnsiEncoding >>")          # 5 F3
        kids = []
        for content in self.pages:
            stream = "\n".join(content).encode("latin-1")
            cid = add(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
            pid = add(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {PAGE_W} {PAGE_H}] "
                      f"/Resources << /Font << /F1 3 0 R /F2 4 0 R /F3 5 0 R >> >> /Contents {cid} 0 R >>")
            kids.append(f"{pid} 0 R")
        objs[1] = f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(kids)} >>".encode("latin-1")

        out = bytearray(b"%PDF-1.4\n")
        offsets = []
        for i, body in enumerate(objs, start=1):
            offsets.append(len(out))
            out += f"{i} 0 obj\n".encode() + body + b"\nendobj\n"
        xref = len(out)
        out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
        for off in offsets:
            out += f"{off:010d} 00000 n \n".encode()
        out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
        return bytes(out)


def _party(d: dict) -> str:
    bits = [d.get("legal_entity_name"), d.get("legal_entity_id") and f"Legal entity {d['legal_entity_id']}",
            d.get("billing_account_id") and f"Billing account {d['billing_account_id']}",
            d.get("contact_id") and f"Contact {d['contact_id']}"]
    return ", ".join(b for b in bits if b) or "-"


def render(state, drafted: dict) -> bytes:
    case, q, meta = state.case, state.quote, state.case.metadata
    entity = meta.get("entity_resolution") or {}
    bill_to, ship_to = meta.get("bill_to") or {}, meta.get("ship_to") or {}
    terms = drafted.get("terms") or {}
    agreement_id = drafted.get("agreement_id") or state.agreement_draft_id or "-"

    d = _Doc()
    d.line("Google Workspace Renewal Agreement (Order Form)", font="F2", size=18, gap=8)
    d.line(f"DRAFT   Agreement {agreement_id}   Prepared {date.today():%d %B %Y}", size=9.5)
    d.rule()

    d.heading("Customer and parties")
    d.line(f"Customer: {case.customer_name or case.domain}  ({case.domain})")
    d.line(f"Legal entity: {entity.get('legal_entity_name') or '-'}")
    d.line(f"Bill-to: {_party(bill_to)}")
    d.line(f"Ship-to: {_party(ship_to)}")
    d.line(f"Signer: {meta.get('signer_id') or '-'}"
           + (f"  ({entity['contact_name']})" if entity.get("contact_name") and entity.get("contact_id") == meta.get("signer_id") else ""))
    d.line(f"Sales specialist: {case.sales_specialist_email or '-'}")

    d.heading("Term and references")
    d.line(f"Contract type: {terms.get('contract_type') or 'standard renewal'}"
           f"   Term reset: {'yes' if terms.get('term_reset') else 'no'}")
    if q:
        d.line(f"Term: {q.term_months} months   Billing: {q.billing_frequency}"
               + (f"   {q.start_date:%d %b %Y} to {q.end_date:%d %b %Y}" if q.start_date and q.end_date else ""))
        d.line(f"Opportunity: {case.opportunity_id or '-'}   Quote: {case.quote_id or q.quote_id or '(shadow mode: none)'}")

    if q and q.lines:
        d.heading("Products and pricing (per user per month)")
        d.line(f"{'SKU':<10}{'Seats':>7}{'List':>9}{'Disc %':>8}{'Net':>9}", font="F3", size=9, gap=3)
        d.rule()
        for ln in q.lines:
            ramps = ln.ramps or []
            if len(ramps) > 1:
                for r in ramps:
                    d.line(f"{ln.sku_id:<10}{r.quantity:>7}{ln.list_price:>9.2f}{r.discount:>8.1f}{r.net_price:>9.2f}   year {r.year}",
                           font="F3", size=9, gap=3)
            else:
                d.line(f"{ln.sku_id:<10}{ln.quantity:>7}{ln.list_price:>9.2f}{ln.discount:>8.1f}{ln.net_price:>9.2f}",
                       font="F3", size=9, gap=3)
            d.line(ln.sku_name, size=8.5, indent=6, gap=3)
        d.rule()
        d.line(f"First-year total: {q.total_value:,.2f}", font="F2")

    d.heading("Standard terms")
    for t in ("The Customer renews the Google Workspace subscription above for the stated term at the prices shown.",
              "Seat counts may be increased during the term at the net price shown; reductions apply at the next renewal.",
              "Fees are invoiced to the bill-to party on the stated billing frequency.",
              "This draft has not been agreed with the customer. It becomes an order only once confirmed and signed."):
        d.line("- " + t, indent=8)
    if terms.get("clause_options"):
        d.line("Clause options under review: " + ", ".join(terms["clause_options"]))

    if drafted.get("cover_note"):
        d.heading("Cover note for the sales specialist")
        d.line(drafted["cover_note"], size=10)

    d.heading("Signatures")
    d.space(14)
    d.line("For the Customer: ______________________   Date: ____________")
    d.space(10)
    d.line("For Google:       ______________________   Date: ____________")
    return d.bytes()
