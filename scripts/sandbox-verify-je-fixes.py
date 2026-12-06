#!/usr/bin/env python3
"""Verify the v3.34.0 CPA-batch fixes against a REAL Intuit SANDBOX company.

Complements the offline tie-out tests (tests/test_je_recode_and_reports.py) by
exercising the same fixes end-to-end through real QuickBooks behavior — the
shapes a CPA reported on class-tracked books:

  Bug 4  qb_account_transactions keeps EVERY line when one JE hits an account
         twice — with a tie-out: the printed total == the sum of both lines.
  Bug 1  qb_reclassify_transaction recodes a single JournalEntry line's account.
  Bug 2  qb_update_transaction edits an existing JE without a tax-recalc error
         (reproduces fully only on a CA sandbox; on a US sandbox it confirms the
         edit path still works — the CA tax landmine needs GST/PST books).
  Bug 5  qb_general_ledger surfaces the money columns (Debit/Credit/Balance).

ISOLATION: Development app keys + a sandbox realm with disposable sample data.
No production connector, DB, or customer realm. Every JE it creates is deleted
in a finally block. Writes touch only the throwaway sandbox company.

Runs against a realm PER JURISDICTION (US + CA) so GST/PST behaviour gets the
same continuous coverage as US — the moat is being correct in both.

Env (skips cleanly when absent):
  QB_ENVIRONMENT=sandbox                 — REQUIRED; refuses otherwise
  QB_CLIENT_ID / QB_CLIENT_SECRET        — the Intuit app's DEVELOPMENT keys
  SANDBOX_US_REALM_ID / SANDBOX_US_REFRESH_TOKEN  — US sandbox company
  SANDBOX_CA_REALM_ID / SANDBOX_CA_REFRESH_TOKEN  — CA sandbox company (GST/PST)
  (legacy SANDBOX_REALM_ID / SANDBOX_REFRESH_TOKEN are accepted as the US realm)

Exit 0 = all fixes verified (or not configured) · 1 = a fix did not hold.
"""

import asyncio
import json
import os
import pathlib
import re
import sys
from datetime import date, datetime, timedelta, timezone

if os.environ.get("QB_ENVIRONMENT") != "sandbox":
    print("sandbox-verify: QB_ENVIRONMENT != sandbox — refusing to run")
    sys.exit(0)


# Permanent US + CA fixture: a realm per jurisdiction, so GST/PST behavior (the
# bug-2 tax class) gets continuous coverage alongside US. Shared Development app
# keys; each sandbox has its own realm + refresh token. Falls back to the legacy
# single-realm names (treated as US) so the earlier convention still works.
def _realms() -> list:
    # (region, realm, refresh_token, access_token). A refresh token is the norm
    # (standing canary); a ready access token is accepted for a one-off run.
    out = []
    for region in ("US", "CA"):
        realm = os.environ.get(f"SANDBOX_{region}_REALM_ID", "")
        refresh = os.environ.get(f"SANDBOX_{region}_REFRESH_TOKEN", "")
        access = os.environ.get(f"SANDBOX_{region}_ACCESS_TOKEN", "")
        if realm and (refresh or access):
            out.append((region, realm, refresh, access))
    if not out:
        realm = os.environ.get("SANDBOX_REALM_ID", "")
        refresh = os.environ.get("SANDBOX_REFRESH_TOKEN", "")
        if realm and refresh:
            out.append(("US", realm, refresh, ""))
    return out


REALMS = _realms()
if not (
    REALMS and os.environ.get("QB_CLIENT_ID") and os.environ.get("QB_CLIENT_SECRET")
):
    print("sandbox-verify: sandbox credentials not configured — skipping")
    sys.exit(0)

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "mcpb/src"))

import accountingqb.server as s  # noqa: E402  (env must be set before import)
from accountingqb.context import QBContext, set_ctx  # noqa: E402

MEMO = "v3.34 fix check — auto-deleted"


def _id(text: str) -> str:
    m = re.search(r"- ID: (\d+)", text) or re.search(r"#(\d+)", text)
    return m.group(1) if m else ""


def _total(reg_text: str):
    # The register prints "**Total:** $1,720.00" — parse it so the tie-out is a
    # delta (robust to accounts that already carry sample transactions).
    m = re.search(r"\*\*Total:\*\* \$([\d,]+\.\d\d)", reg_text)
    return float(m.group(1).replace(",", "")) if m else None


async def run_realm(region: str, realm: str, refresh: str, access: str) -> list:
    print(f"\n=== {region} sandbox (realm …{realm[-4:]}) ===")
    # Intuit rotates the refresh token on each use, so a weekly canary must
    # persist the rotated value between runs (via actions/cache in CI). The env
    # secret is only the bootstrap; a cached rotation wins.
    token_file = os.environ.get(f"SANDBOX_{region}_TOKEN_FILE", "")
    if token_file and pathlib.Path(token_file).exists():
        rotated = pathlib.Path(token_file).read_text().strip()
        if rotated:
            refresh = rotated
            print("   using rotated refresh token from cache")
    ctx = QBContext(refresh_token=refresh, realm_id=realm, persist_tokens=False)
    if access:
        # One-off run with a ready access token: hand it over with a near-future
        # expiry so the server uses it directly instead of refreshing.
        ctx.access_token = access
        ctx.token_expiry = datetime.now(timezone.utc) + timedelta(minutes=30)
    set_ctx(ctx)
    failures: list[str] = []
    created: list[str] = []

    def check(label: str, ok: bool, evidence: str = "") -> None:
        print(f"{'✅' if ok else '❌'} [{region}] {label}")
        if not ok:
            failures.append(f"[{region}] {label}\n    evidence: {evidence[:400]}")

    try:
        info = await s.qb_company_info()
        detected = "CA" if "Business Number" in info else "US"
        check("baseline: sandbox reachable", "Company" in info, info)
        if detected != region:
            print(
                f"   ⚠️ edition looks like {detected} but configured as {region}"
                " — check the realm/token mapping"
            )
        country = region

        # Two posting accounts from the sample chart: an expense (target of the
        # duplicate lines) and any second account to balance the entry.
        accts = (
            (await s.qb_query_all("SELECT * FROM Account WHERE Active = true"))
            .get("QueryResponse", {})
            .get("Account", [])
        )
        expense = next(
            (a for a in accts if (a.get("AccountType") or "") == "Expense"), None
        )
        # Balance against a Bank account — never AP/AR, which QBO requires an
        # Entity (vendor/customer) on in a JE line (error 6000 otherwise).
        _needs_entity = {"Accounts Payable", "Accounts Receivable"}
        other = next(
            (a for a in accts if (a.get("AccountType") or "") == "Bank"), None
        ) or next(
            (
                a
                for a in accts
                if a.get("Id") != (expense or {}).get("Id")
                and (a.get("AccountType") or "") not in _needs_entity
                and (a.get("AccountType") or "") != "Expense"
            ),
            None,
        )
        alt_expense = next(
            (
                a
                for a in accts
                if (a.get("AccountType") or "") == "Expense"
                and a.get("Id") != (expense or {}).get("Id")
            ),
            other,
        )
        if not (expense and other):
            check(
                "setup: expense + balancing account available", False, str(accts)[:300]
            )
            return failures
        acct_name = expense["Name"]

        # Account total BEFORE (sample accounts may already carry transactions),
        # so the tie-out is a delta that both lines must sum into.
        before = _total(
            await s.qb_account_transactions(acct_name, "2000-01-01", "2100-12-31")
        )

        # --- Bug 4: one JE, TWO debit lines to the SAME account + a balancing credit
        je = await s.qb_create_journal_entry(
            date.today().isoformat(),
            json.dumps(
                [
                    {
                        "account_name": acct_name,
                        "amount": 120.0,
                        "type": "Debit",
                        "description": MEMO,
                    },
                    {
                        "account_name": acct_name,
                        "amount": 480.0,
                        "type": "Debit",
                        "description": MEMO,
                    },
                    {
                        "account_name": other["Name"],
                        "amount": 600.0,
                        "type": "Credit",
                        "description": MEMO,
                    },
                ]
            ),
        )
        check(
            "bug4 setup: JE with two same-account lines created",
            "Journal entry created" in je or "created" in je.lower(),
            je,
        )
        je_id = _id(je)
        if je_id:
            created.append(je_id)

        reg = await s.qb_account_transactions(acct_name, "2000-01-01", "2100-12-31")
        both_lines = "120.00" in reg and "480.00" in reg
        after = _total(reg)
        # Tie-out: the account total must rise by EXACTLY 600 (both lines). If
        # the bug were present one line would be dropped and the delta would be
        # 480 or 120, not 600.
        delta_ok = (
            before is not None
            and after is not None
            and abs((after - before) - 600.0) < 0.01
        )
        check("bug4: BOTH duplicate lines present in the register", both_lines, reg)
        check(
            "bug4: account total rises by EXACTLY 120 + 480 = 600 (ties out)",
            delta_ok,
            f"before={before} after={after} delta={None if (before is None or after is None) else round(after - before, 2)}",
        )

        # --- Bug 5: GL shows the money columns
        gl = await s.qb_general_ledger(
            "2000-01-01", "2100-12-31", account_name=acct_name
        )
        money_cols = any(c in gl for c in ("Debit", "Credit", "Amount", "Balance"))
        has_value = "120.00" in gl or "480.00" in gl or "600.00" in gl
        check("bug5: GL surfaces money column header(s)", money_cols, gl[:500])
        check("bug5: GL shows a money VALUE (balances can tie)", has_value, gl[:500])

        # --- Bug 1: recode line 1 of the JE to a different account
        if je_id:
            rc = await s.qb_reclassify_transaction(
                "JournalEntry", je_id, alt_expense["Name"], line_number=1
            )
            check(
                "bug1: JE line recoded to a new account",
                "Reclassified" in rc and alt_expense["Name"] in rc,
                rc,
            )

        # --- Bug 2: edit the JE (memo) without a tax-recalc error
        if je_id:
            upd = await s.qb_update_transaction(
                "JournalEntry", je_id, json.dumps({"PrivateNote": MEMO + " (edited)"})
            )
            no_tax_error = "6000" not in upd and "calculating tax" not in upd.lower()
            check(
                f"bug2: JE edit succeeded with no tax-recalc error ({country} sandbox)",
                "updated" in upd.lower() and no_tax_error,
                upd,
            )
    finally:
        for jid in created:
            try:
                await s.qb_delete_transaction("JournalEntry", jid)  # cleanup
                print(f"   cleaned up JE #{jid}")
            except Exception as e:  # best-effort
                print(f"   ⚠️ could not delete JE #{jid}: {e}")
        # Persist the (now-rotated) refresh token for the next run.
        if token_file and not access and ctx.refresh_token:
            try:
                pathlib.Path(token_file).parent.mkdir(parents=True, exist_ok=True)
                pathlib.Path(token_file).write_text(ctx.refresh_token)
            except Exception:  # best-effort; a stale env token still bootstraps
                pass

    return failures


async def main() -> int:
    all_failures: list[str] = []
    for region, realm, refresh, access in REALMS:
        try:
            all_failures.extend(await run_realm(region, realm, refresh, access))
        except Exception as e:  # a whole-realm failure shouldn't hide the others
            all_failures.append(f"[{region}] run crashed: {e}")
    return _report(all_failures, [r[0] for r in REALMS])


def _report(failures: list[str], regions: list) -> int:
    print()
    if failures:
        print(f"❌ {len(failures)} check(s) did not hold:")
        for f in failures:
            print(f"  - {f}")
        return 1
    print(
        "✅ all v3.34.0 CPA-batch fixes verified against the "
        f"{'+'.join(regions)} sandbox(es)"
    )
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
