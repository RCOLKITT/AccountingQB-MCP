"""Regression tests for a CPA's batch of five findings on class-tracked
Canadian (GST/PST) books. Fictionalized — no real company/realm/vendor data.

Covered here (server-side, offline):
  1. qb_reclassify_transaction can recode a JournalEntry line (JE lines are
     JournalEntryLineDetail, which the recoder used to reject outright).
  2. JournalEntry writes strip the server-managed tax fields so QBO doesn't
     reject the update with a tax-recalc error on CA/global-tax books.
  4. qb_account_transactions keeps EVERY line when one transaction hits an
     account more than once — with an explicit tie-out: printed total ==
     sum of every account-touching line (the bug dropped all but the last).
  5. qb_general_ledger surfaces the money columns (Debit/Credit/Balance) even
     when QBO returns them with a blank ColTitle, so balances can be tied.
"""

import asyncio

import accountingqb.server as s


# --- Bug 1 + 2: recode a JournalEntry line, strip JE tax-recalc fields ------


def test_reclassify_journalentry_line_swaps_only_accountref(monkeypatch):
    je = {
        "Id": "9001",
        "SyncToken": "2",
        "TxnDate": "2026-11-05",
        "Line": [
            {
                "Amount": 100.0,
                "DetailType": "JournalEntryLineDetail",
                "JournalEntryLineDetail": {
                    "PostingType": "Debit",
                    "AccountRef": {"value": "11", "name": "Ask My Accountant"},
                },
            },
            {
                "Amount": 100.0,
                "DetailType": "JournalEntryLineDetail",
                "JournalEntryLineDetail": {
                    "PostingType": "Credit",
                    "AccountRef": {"value": "22", "name": "Chequing"},
                },
            },
            {
                "Amount": 250.0,
                "DetailType": "JournalEntryLineDetail",
                "JournalEntryLineDetail": {
                    "PostingType": "Debit",
                    "AccountRef": {"value": "33", "name": "Suspense"},
                    "TaxCodeRef": {"value": "4"},
                },
            },
        ],
        # Server-managed tax fields QBO rejects when echoed back on a CA JE.
        "TxnTaxDetail": {"TotalTax": 0, "TaxLine": []},
        "GlobalTaxCalculation": "NotApplicable",
    }
    posted = {}

    async def fake_read(entity, entity_id):
        return {"JournalEntry": je}

    async def fake_request(method, endpoint, **kw):
        posted["body"] = kw["json_body"]
        return {"JournalEntry": {"Id": "9001", "SyncToken": "3"}}

    monkeypatch.setattr(s, "qb_read", fake_read)
    monkeypatch.setattr(s, "qb_request", fake_request)

    target = {"Id": "77", "Name": "Repairs & maintenance"}
    out = asyncio.run(
        s._reclassify_core("JournalEntry", "9001", target, line_number=3)
    )

    assert "Reclassified" in out and "Repairs & maintenance" in out
    body = posted["body"]
    line3 = body["Line"][2]["JournalEntryLineDetail"]
    # Only the account moved; posting side + per-line tax code preserved.
    assert line3["AccountRef"] == {"value": "77", "name": "Repairs & maintenance"}
    assert line3["PostingType"] == "Debit"
    assert line3["TaxCodeRef"] == {"value": "4"}
    # Untouched lines keep their own accounts.
    assert body["Line"][0]["JournalEntryLineDetail"]["AccountRef"]["value"] == "11"
    # Bug 2: the tax-recalc landmines are stripped before POST.
    assert "TxnTaxDetail" not in body
    assert "GlobalTaxCalculation" not in body


def test_prepare_journalentry_write_strips_tax_fields_only_for_je():
    je = {
        "Id": "1",
        "TxnTaxDetail": {"TotalTax": 0},
        "GlobalTaxCalculation": "NotApplicable",
        "Line": [],
    }
    out = s._prepare_journalentry_write("JournalEntry", je)
    assert "TxnTaxDetail" not in out and "GlobalTaxCalculation" not in out

    # Bills (which DO need TxnTaxDetail on CA books) are left untouched.
    bill = {"TxnTaxDetail": {"TotalTax": 0}, "GlobalTaxCalculation": "TaxExcluded"}
    out2 = s._prepare_journalentry_write("Bill", dict(bill))
    assert out2["TxnTaxDetail"] == {"TotalTax": 0}
    assert out2["GlobalTaxCalculation"] == "TaxExcluded"


def test_update_transaction_on_je_strips_tax_recalc_fields(monkeypatch):
    je = {
        "JournalEntry": {
            "Id": "9001",
            "SyncToken": "2",
            "Line": [
                {
                    "Amount": 10.0,
                    "DetailType": "JournalEntryLineDetail",
                    "JournalEntryLineDetail": {
                        "PostingType": "Debit",
                        "AccountRef": {"value": "1", "name": "A"},
                    },
                }
            ],
            "TxnTaxDetail": {"TotalTax": 0},
            "GlobalTaxCalculation": "NotApplicable",
        }
    }
    posted = {}

    async def fake_read(entity, entity_id):
        return je

    async def fake_request(method, endpoint, **kw):
        posted["body"] = kw["json_body"]
        return {"JournalEntry": {"Id": "9001", "SyncToken": "3"}}

    monkeypatch.setattr(s, "qb_read", fake_read)
    monkeypatch.setattr(s, "qb_request", fake_request)

    out = asyncio.run(
        s.qb_update_transaction("JournalEntry", "9001", '{"PrivateNote": "recode"}')
    )
    assert "updated" in out.lower()
    assert "TxnTaxDetail" not in posted["body"]
    assert "GlobalTaxCalculation" not in posted["body"]
    assert posted["body"]["PrivateNote"] == "recode"


# --- Bug 4: duplicate same-account lines + tie-out to the printed total -----


def _je_line(amount, acct_id, acct_name, posting, cls=None):
    jed = {"PostingType": posting, "AccountRef": {"value": acct_id, "name": acct_name}}
    if cls:
        jed["ClassRef"] = {"value": "9", "name": cls}
    return {
        "Amount": amount,
        "DetailType": "JournalEntryLineDetail",
        "JournalEntryLineDetail": jed,
    }


def test_account_transactions_keeps_duplicate_lines_and_ties_to_total(monkeypatch):
    acct = {
        "Id": "500",
        "Name": "Software & Subscriptions",
        "AccountType": "Expense",
        "AccountSubType": "",
        "Active": True,
        "CurrentBalance": 0.0,
    }
    # One JE debits the SAME account on TWO lines (distinct classes prove both
    # rows are emitted); a credit balances it. A second JE adds one more line.
    je_two = {
        "Id": "9002",
        "TxnDate": "2026-03-10",
        "TotalAmt": 600.0,
        "Line": [
            _je_line(120.0, "500", "Software & Subscriptions", "Debit", "Field Ops"),
            _je_line(480.0, "500", "Software & Subscriptions", "Debit", "Admin"),
            _je_line(600.0, "22", "Chequing", "Credit"),
        ],
    }
    je_one = {
        "Id": "9003",
        "TxnDate": "2026-04-02",
        "TotalAmt": 75.0,
        "Line": [_je_line(75.0, "500", "Software & Subscriptions", "Debit")],
    }

    async def fake_resolve(name, **kw):
        return acct, None

    async def fake_query_all(query, **kw):
        if "FROM JournalEntry" in query:
            return {"QueryResponse": {"JournalEntry": [je_two, je_one]}}
        return {"QueryResponse": {}}

    monkeypatch.setattr(s, "_resolve_account", fake_resolve)
    monkeypatch.setattr(s, "qb_query_all", fake_query_all)

    out = asyncio.run(
        s.qb_account_transactions(
            "Software & Subscriptions", "2026-01-01", "2026-12-31"
        )
    )
    # Both duplicate lines present (the bug kept only the last → "Admin" only).
    assert "Field Ops" in out and "Admin" in out
    # Three account-touching line-rows across the two JEs (was 2).
    assert "**Transactions Found:** 3" in out
    # Tie-out: printed total == 120 + 480 + 75, so it reconciles to the P&L.
    assert "**Total:** $675.00" in out


# --- Bug 5: GL money columns render even with blank ColTitles ---------------


def _gl_col(key, title=None, ctype="String"):
    c = {"ColType": ctype, "MetaData": [{"Name": "ColKey", "Value": key}]}
    if title is not None:
        c["ColTitle"] = title
    return c


def _gl_report_blank_money_titles():
    # CA-edition GL: money columns come back with a BLANK title — only the
    # MetaData ColKey names them. Before the fix they rendered as "—" (or the
    # whole report fell back to the summary parser and dropped them).
    return {
        "Header": {"StartPeriod": "2026-01-01", "EndPeriod": "2026-12-31"},
        "Columns": {
            "Column": [
                _gl_col("tx_date", "Date", "Date"),
                _gl_col("txn_type", "Transaction Type"),
                _gl_col("doc_num", "Num"),
                _gl_col("name", "Name"),
                _gl_col("klass_name", "Class"),
                _gl_col("memo", "Memo"),
                _gl_col("split_acc", "Split"),
                _gl_col("debt_amt", ctype="Money"),  # blank title
                _gl_col("credit_amt", ctype="Money"),  # blank title
                _gl_col("rbal_nat_amount", ctype="Money"),  # blank title
            ]
        },
        "Rows": {
            "Row": [
                {
                    "ColData": [
                        {"value": "2026-03-10"},
                        {"value": "Journal Entry"},
                        {"value": "501"},
                        {"value": ""},
                        {"value": "Field Ops"},
                        {"value": ""},
                        {"value": "Chequing"},
                        {"value": "120.00"},
                        {"value": ""},
                        {"value": "120.00"},
                    ]
                }
            ]
        },
    }


def test_general_ledger_surfaces_money_columns_with_blank_titles(monkeypatch):
    captured = {}

    async def fake_request(method, endpoint, **kw):
        assert "GeneralLedger" in endpoint
        captured["cols"] = (kw.get("params", {}) or {}).get("columns", "")
        return _gl_report_blank_money_titles()

    monkeypatch.setattr(s, "qb_request", fake_request)
    out = asyncio.run(s.qb_general_ledger("2026-01-01", "2026-12-31"))

    # Debit/Credit are REQUESTED (CA books return these rather than a signed amount).
    assert "debt_amt" in captured["cols"] and "credit_amt" in captured["cols"]
    # ...and render with real headers despite QBO leaving the titles blank.
    assert "Debit" in out and "Credit" in out and "Balance" in out
    # ...and the money VALUE is present, so a balance can actually be tied.
    assert "120.00" in out
