"""
accounting/depreciation.py

The depreciation rules, kept apart from the screens so they can be read and
checked on their own - and so the month-by-month arithmetic can be proven
without a database.

**An asset is an account.** Each fixed asset in the Chart of Accounts carries
its own rule: its method, its life or rate, its scrap value and when the clock
starts. Two machines bought in the same week may be depreciated over 10 and 15
years, and land is never depreciated at all - which is exactly why the rule
cannot live on the company.

THE THREE METHODS (the owner's answer of 14 Nov 2026)
    Straight line       (cost - residual) spread evenly over the life.
    Reducing balance    a fixed percentage of what is still on the books.
    Units of production (cost - residual) x this period's output / expected
                        output - a machine that ran 4,000 of its 100,000 bags
                        is charged for 4,000 bags, not for the calendar.

WHAT THE FIGURES ARE READ FROM
    cost         the account's opening cost plus everything posted to it
                 (debits less credits, so a disposal reduces it)
    accumulated  its opening accumulated figure plus everything posted to its
                 accumulated-depreciation account - which is where this module's
                 own posting writes, so nothing is counted twice
    book value   cost - accumulated, and never below the residual

Month of purchase: pro-rated by **days in service**, so a machine bought on the
28th is charged for the days it was actually there (the owner's answer).
"""

from calendar import monthrange
from datetime import date
from decimal import Decimal

from core.money import money_round, to_decimal

METHOD_STRAIGHT_LINE = "Straight line"
METHOD_REDUCING_BALANCE = "Reducing balance"
METHOD_UNITS_OF_PRODUCTION = "Units of production"

METHODS = [METHOD_STRAIGHT_LINE, METHOD_REDUCING_BALANCE, METHOD_UNITS_OF_PRODUCTION]

# What each method needs before it can charge anything. The asset form asks for
# exactly these and nothing else.
NEEDS_LIFE = (METHOD_STRAIGHT_LINE,)
NEEDS_RATE = (METHOD_REDUCING_BALANCE,)
NEEDS_UNITS = (METHOD_UNITS_OF_PRODUCTION,)

JOURNAL_NAME = "Depreciation"
EXPENSE_ACCOUNT_NAME = "Depreciation Expense"
ACCUMULATED_SUFFIX = "-AD"


def normalise_method(value):
    """The method asked for, or None. Anything unrecognised is refused, not guessed."""
    if value is None:
        return None
    text = str(value).strip().lower()
    if not text or text in ("none", "no", "not depreciated", "land"):
        return None
    for method in METHODS:
        if method.lower() == text:
            return method
    if text in ("straight-line", "sl", "straight"):
        return METHOD_STRAIGHT_LINE
    if text in ("reducing-balance", "rb", "declining", "diminishing"):
        return METHOD_REDUCING_BALANCE
    if text in ("uop", "units", "production", "units-of-production"):
        return METHOD_UNITS_OF_PRODUCTION
    raise ValueError(f"'{value}' is not a depreciation method this system knows.")


def days_in_service(start_date, period_start, period_end):
    """How many days of this period the asset was in service.

    A machine bought on the 28th of a 30-day month is charged for 3 days. An
    asset bought before the period started is charged for the whole period; one
    bought after it ends is not charged at all.
    """
    if not start_date or not period_start or not period_end:
        return 0
    first = max(start_date, period_start)
    if first > period_end:
        return 0
    return (period_end - first).days + 1


def days_in(period_start, period_end):
    """The length of the period itself, in days (never zero)."""
    if not period_start or not period_end:
        return 30
    return max((period_end - period_start).days + 1, 1)


def month_period(year, month):
    """The first and last day of a month, given a year and a month number."""
    last = monthrange(year, month)[1]
    return date(year, month, 1), date(year, month, last)


def charge_for_period(method, *, cost, accumulated, residual=0, life_years=None,
                      rate=None, units=0, total_units=None,
                      period_days=30, days_in_period=30):
    """What one asset is charged for one period, and the figures around it.

    Returns a dict the screen can draw without doing any arithmetic of its own:

        cost, accumulated, book_value_before, charge, accumulated_after,
        book_value_after, method, note

    Every method is capped so that accumulated can never pass cost less the
    residual, and an asset already at its residual is charged nothing.
    """
    cost = money_round(to_decimal(cost or 0))
    accumulated = money_round(to_decimal(accumulated or 0))
    residual = money_round(to_decimal(residual or 0))
    base = money_round(cost - residual)
    book_before = money_round(cost - accumulated)
    remaining = money_round(base - accumulated)

    result = {
        "method": method,
        "cost": cost,
        "accumulated": accumulated,
        "book_value_before": book_before,
        "residual": residual,
        "charge": money_round(0),
        "accumulated_after": accumulated,
        "book_value_after": book_before,
        "note": None,
    }
    if method is None:
        result["note"] = "Not depreciated."
        return result
    if base <= 0:
        result["note"] = "Nothing to depreciate: the cost is not above the residual value."
        return result
    if remaining <= 0:
        result["note"] = "Already down to its residual value."
        return result

    if method == METHOD_UNITS_OF_PRODUCTION:
        total_units = to_decimal(total_units or 0)
        units = to_decimal(units or 0)
        if total_units <= 0:
            result["note"] = ("This asset has no expected output set, so units of production "
                              "cannot charge it yet.")
            return result
        if units <= 0:
            result["note"] = "No output was entered for this period, so nothing is charged."
            return result
        raw = base * units / total_units
    elif method == METHOD_REDUCING_BALANCE:
        rate = to_decimal(rate or 0)
        if rate <= 0:
            result["note"] = "This asset has no rate set."
            return result
        # A yearly percentage of what the books still carry - the book value
        # before this period's charge - taken a twelfth at a time, and pro-rated
        # by the days the asset was actually in service.
        raw = money_round(cost - accumulated) * rate / Decimal("100") / Decimal("12") \
            * Decimal(period_days) / Decimal(days_in_period)
    else:                                   # straight line
        life_years = to_decimal(life_years or 0)
        if life_years <= 0:
            result["note"] = "This asset has no life set."
            return result
        months = life_years * Decimal("12")
        raw = base / months * Decimal(period_days) / Decimal(days_in_period) * 1

    charge = money_round(raw)
    if charge > remaining:
        charge = remaining
    if charge <= 0:
        result["note"] = "Too small to charge this period."
        return result

    result["charge"] = charge
    result["accumulated_after"] = money_round(accumulated + charge)
    result["book_value_after"] = money_round(cost - result["accumulated_after"])
    return result


def _plain(value):
    """A decimal as a person writes it: 10, not 1E+1; 12.5, not 12.500."""
    text = f"{to_decimal(value):.10f}".rstrip("0").rstrip(".")
    return text or "0"


def describe_rule(account):
    """One sentence saying how an asset is depreciated, for its register row."""
    method = account.get("depreciation_method")
    if not account.get("is_fixed_asset"):
        return "Not a fixed asset."
    if not account.get("depreciable") or not method:
        return "Not depreciated."
    if method == METHOD_STRAIGHT_LINE:
        life = to_decimal(account.get("depreciation_life_years") or 0)
        return f"Straight line over {_plain(life)} years"
    if method == METHOD_REDUCING_BALANCE:
        rate = to_decimal(account.get("depreciation_rate") or 0)
        return f"Reducing balance at {_plain(rate)}% a year"
    if method == METHOD_UNITS_OF_PRODUCTION:
        total = to_decimal(account.get("depreciation_total_units") or 0)
        return f"Units of production over {_plain(total)} units"
    return "Not depreciated."


# ---------------------------------------------------------------------------
# What the ledger says about one asset
#
# The figures are read from the books, not kept in a second place: cost is what
# the asset account holds, accumulated is what its own accumulation account
# holds. That means resetting a run needs no arithmetic to undo - the journal is
# the record, and these two reads follow it.
# ---------------------------------------------------------------------------
def asset_figures(cursor, organization_id, account_id):
    """(cost, accumulated) for one asset account, opening figures included."""
    cursor.execute("""
        SELECT COALESCE(opening_cost, 0),
               COALESCE(opening_accumulated, 0),
               accumulated_depreciation_account_id
        FROM chart_of_accounts
        WHERE account_id = %s AND organization_id = %s
    """, (account_id, organization_id))
    row = cursor.fetchone()
    if not row:
        raise ValueError("That asset is not one of this company's accounts.")
    opening_cost, opening_accumulated, accumulated_account_id = row

    cursor.execute("""
        SELECT COALESCE(SUM(line.debit - line.credit), 0)
        FROM journal_lines line
        JOIN journal_headers entry ON entry.journal_header_id = line.journal_header_id
        WHERE entry.organization_id = %s AND line.account_id = %s AND entry.status = 'Posted'
    """, (organization_id, account_id))
    cost = money_round(to_decimal(opening_cost or 0) + to_decimal(cursor.fetchone()[0] or 0))

    accumulated = money_round(to_decimal(opening_accumulated or 0))
    if accumulated_account_id:
        cursor.execute("""
            SELECT COALESCE(SUM(line.credit - line.debit), 0)
            FROM journal_lines line
            JOIN journal_headers entry ON entry.journal_header_id = line.journal_header_id
            WHERE entry.organization_id = %s AND line.account_id = %s AND entry.status = 'Posted'
        """, (organization_id, accumulated_account_id))
        accumulated = money_round(accumulated + to_decimal(cursor.fetchone()[0] or 0))
    return cost, accumulated


def fixed_assets(cursor, organization_id):
    """Every fixed asset of the company, with what the books say about it."""
    cursor.execute("""
        SELECT account_id, code, name, account_type, is_active,
               COALESCE(depreciable, TRUE), depreciation_method, depreciation_life_years,
               depreciation_rate, depreciation_total_units, COALESCE(depreciation_units_used, 0),
               COALESCE(residual_value, 0), depreciation_start_date,
               depreciation_expense_account_id, accumulated_depreciation_account_id,
               COALESCE(opening_cost, 0), COALESCE(opening_accumulated, 0), opening_date
        FROM chart_of_accounts
        WHERE organization_id = %s AND is_fixed_asset = TRUE
        ORDER BY code
    """, (organization_id,))
    assets = []
    for row in cursor.fetchall():
        asset = {
            "account_id": row[0], "code": row[1], "name": row[2], "account_type": row[3],
            "is_active": row[4], "depreciable": row[5], "depreciation_method": row[6],
            "depreciation_life_years": row[7], "depreciation_rate": row[8],
            "depreciation_total_units": row[9], "depreciation_units_used": row[10],
            "residual_value": row[11], "depreciation_start_date": row[12],
            "is_fixed_asset": True,
            "depreciation_expense_account_id": row[13],
            "accumulated_depreciation_account_id": row[14],
            "opening_cost": row[15], "opening_accumulated": row[16], "opening_date": row[17],
        }
        cost, accumulated = asset_figures(cursor, organization_id, row[0])
        asset["cost"] = cost
        asset["accumulated"] = accumulated
        asset["book_value"] = money_round(cost - accumulated)
        asset["rule_text"] = describe_rule(asset)
        assets.append(asset)
    return assets


def ensure_accumulated_account(cursor, organization_id, account_id):
    """Give an asset its own accumulated-depreciation account, `<code>-AD`.

    Created the first time it is needed, named after the asset, and never
    duplicated: the asset keeps the id it was given. A contra-asset sits on the
    Asset side with a credit balance, which is what an accumulated depreciation
    account is.
    """
    cursor.execute("""
        SELECT code, name, accumulated_depreciation_account_id
        FROM chart_of_accounts WHERE account_id = %s AND organization_id = %s
    """, (account_id, organization_id))
    row = cursor.fetchone()
    if not row:
        raise ValueError("That asset is not one of this company's accounts.")
    code, name, existing = row
    if existing:
        return existing
    wanted_code = f"{code}{ACCUMULATED_SUFFIX}"
    cursor.execute("SELECT account_id FROM chart_of_accounts WHERE organization_id = %s AND code = %s",
                   (organization_id, wanted_code))
    found = cursor.fetchone()
    if found:
        accumulated_id = found[0]
    else:
        cursor.execute("""
            INSERT INTO chart_of_accounts (organization_id, code, name, account_type, is_active)
            VALUES (%s, %s, %s, 'Asset', TRUE) RETURNING account_id
        """, (organization_id, wanted_code, f"Accumulated depreciation - {name}"))
        accumulated_id = cursor.fetchone()[0]
    cursor.execute("UPDATE chart_of_accounts SET accumulated_depreciation_account_id = %s "
                   "WHERE account_id = %s", (accumulated_id, account_id))
    return accumulated_id


def ensure_expense_account(cursor, organization_id):
    """The company's Depreciation Expense account, created on first use."""
    cursor.execute("""
        SELECT account_id FROM chart_of_accounts
        WHERE organization_id = %s AND name = %s ORDER BY code LIMIT 1
    """, (organization_id, EXPENSE_ACCOUNT_NAME))
    found = cursor.fetchone()
    if found:
        return found[0]
    cursor.execute("SELECT COALESCE(MAX(CODE::int), 5900) + 1 FROM chart_of_accounts "
                   "WHERE organization_id = %s AND code ~ '^[0-9]+$' AND code::int BETWEEN 5900 AND 5999",
                   (organization_id,))
    code = cursor.fetchone()[0] or 5901
    cursor.execute("""
        INSERT INTO chart_of_accounts (organization_id, code, name, account_type, is_active)
        VALUES (%s, %s, %s, 'Expense', TRUE) RETURNING account_id
    """, (organization_id, str(code), EXPENSE_ACCOUNT_NAME))
    return cursor.fetchone()[0]


def period_for_month(year, month):
    """The period a run covers, from a year and a month typed on the screen."""
    try:
        year, month = int(year), int(month)
    except (TypeError, ValueError):
        raise ValueError("Choose the month the run covers.")
    if not (2000 <= year <= 2100) or not (1 <= month <= 12):
        raise ValueError("That is not a month this system can run.")
    return month_period(year, month)


# ---------------------------------------------------------------------------
# The run itself: what to charge, then posting it, then taking it back
# ---------------------------------------------------------------------------
def plan_run(cursor, organization_id, period_start, period_end, units_by_asset=None):
    """What a run for this period would charge, without writing anything.

    Every fixed asset that is depreciable and was in service gets a line; the
    ones that charge nothing are listed too, with the reason - an asset that
    silently does not appear is worse than one that says why.
    """
    units_by_asset = units_by_asset or {}
    period_days = days_in(period_start, period_end)
    lines = []
    for asset in fixed_assets(cursor, organization_id):
        if not asset["depreciable"] or not asset["depreciation_method"]:
            continue
        service = days_in_service(asset["depreciation_start_date"], period_start, period_end)
        if asset["depreciation_start_date"] and service <= 0:
            lines.append({**asset, "charge": money_round(0), "units": to_decimal(0),
                          "accumulated_after": asset["accumulated"],
                          "book_value_after": asset["book_value"],
                          "note": "Not in service yet in this period.",
                          "days_in_service": 0})
            continue
        units = to_decimal(units_by_asset.get(asset["account_id"], 0) or 0)
        figures = charge_for_period(
            asset["depreciation_method"],
            cost=asset["cost"], accumulated=asset["accumulated"],
            residual=asset["residual_value"],
            life_years=asset["depreciation_life_years"], rate=asset["depreciation_rate"],
            units=units, total_units=asset["depreciation_total_units"],
            period_days=service or period_days, days_in_period=period_days,
        )
        lines.append({**asset, **figures, "units": units, "days_in_service": service or period_days})
    return lines


def create_run(cursor, organization_id, period_start, period_end, note=None,
               units_by_asset=None):
    """Write a DRAFT run and its lines from what plan_run() says. Nothing is posted."""
    lines = plan_run(cursor, organization_id, period_start, period_end,
                     units_by_asset=units_by_asset)
    chargeable = [line for line in lines if line["charge"] > 0]
    if not chargeable:
        raise ValueError("There is nothing to charge for that month: no asset has a rule that "
                         "produces a charge.")
    cursor.execute("""
        SELECT run_id FROM depreciation_runs
        WHERE organization_id = %s AND period_start = %s
    """, (organization_id, period_start))
    if cursor.fetchone():
        raise ValueError("A depreciation run for that month already exists. Open it, or delete it "
                         "first if it has not been posted.")
    total = money_round(sum((line["charge"] for line in chargeable), to_decimal(0)))
    exception = ensure_expense_account(cursor, organization_id)
    cursor.execute("""
        INSERT INTO depreciation_runs
            (organization_id, period_start, period_end, status, total, note, expense_account_id)
        VALUES (%s, %s, %s, 'Draft', %s, %s, %s) RETURNING run_id
    """, (organization_id, period_start, period_end, total, note, exception))
    run_id = cursor.fetchone()[0]
    for line in chargeable:
        accumulated_id = ensure_accumulated_account(cursor, organization_id, line["account_id"])
        expense_id = line["depreciation_expense_account_id"] or exception
        cursor.execute("""
            INSERT INTO depreciation_run_lines
                (run_id, account_id, accumulated_account_id, expense_account_id, method, units,
                 opening_book_value, charge, accumulated_after, closing_book_value)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """, (run_id, line["account_id"], accumulated_id, expense_id, line["depreciation_method"],
              line["units"], line["book_value_before"], line["charge"],
              line["accumulated_after"], line["book_value_after"]))
    return run_id, total


def post_run(cursor, organization_id, run_id, user_id=None):
    """Post a draft run: one balanced entry, charges and accumulations together."""
    from accounting.services import create_journal_entry, post_journal_entry

    cursor.execute("""
        SELECT status, journal_header_id, total, period_start, period_end
        FROM depreciation_runs
        WHERE run_id = %s AND organization_id = %s FOR UPDATE
    """, (run_id, organization_id))
    row = cursor.fetchone()
    if not row:
        raise ValueError("That run is not one of this company's.")
    status, journal_header_id, total, period_start, period_end = row
    if (status or "").lower() != "draft":
        raise ValueError("That run is already posted.")

    cursor.execute("""
        SELECT line.account_id, asset.name, line.expense_account_id, line.accumulated_account_id,
               line.charge, line.units
        FROM depreciation_run_lines line
        JOIN chart_of_accounts asset ON asset.account_id = line.account_id
        WHERE line.run_id = %s ORDER BY line.line_id
    """, (run_id,))
    lines = cursor.fetchall()
    if not lines:
        raise ValueError("That run has no lines to post.")

    journal_lines = []
    for account_id, asset_name, expense_id, accumulated_id, charge, units in lines:
        journal_lines.append({"account_id": expense_id, "partner_name": None,
                              "label": f"Depreciation - {asset_name}", "debit": charge, "credit": 0})
        journal_lines.append({"account_id": accumulated_id, "partner_name": None,
                              "label": f"Accumulated depreciation - {asset_name}",
                              "debit": 0, "credit": charge})

    label = f"Depreciation {period_start:%Y-%m}"
    header_id = create_journal_entry(
        cursor, organization_id=organization_id, reference=label,
        accounting_date=period_end, journal_name=JOURNAL_NAME,
        lines=journal_lines, source_type="DepreciationRun", source_id=run_id,
        auto_post=False,
    )
    post_journal_entry(cursor, header_id)
    cursor.execute("""
        UPDATE depreciation_runs
        SET status = 'Posted', journal_header_id = %s, posted_at = CURRENT_TIMESTAMP, posted_by = %s
        WHERE run_id = %s
    """, (header_id, user_id, run_id))

    # Units of production keeps its own count of what the asset has produced, so
    # the next run knows where it stands (the money itself comes from the books).
    for account_id, _name, _expense, _accumulated, _charge, units in lines:
        if units and to_decimal(units) > 0:
            cursor.execute("""
                UPDATE chart_of_accounts
                SET depreciation_units_used = COALESCE(depreciation_units_used, 0) + %s
                WHERE account_id = %s
            """, (to_decimal(units), account_id))
    return header_id


def reset_run_to_draft(cursor, organization_id, run_id):
    """Take a posted run back to a draft: its entry stops counting, and with it
    the accumulation that run wrote."""
    from accounting.services import set_linked_entry_to_draft

    cursor.execute("""
        SELECT status, journal_header_id FROM depreciation_runs
        WHERE run_id = %s AND organization_id = %s FOR UPDATE
    """, (run_id, organization_id))
    row = cursor.fetchone()
    if not row:
        raise ValueError("That run is not one of this company's.")
    status, journal_header_id = row
    if (status or "").lower() == "draft":
        raise ValueError("That run is already a draft.")

    cursor.execute("SELECT account_id, units FROM depreciation_run_lines WHERE run_id = %s", (run_id,))
    lines = cursor.fetchall()
    if journal_header_id:
        set_linked_entry_to_draft(cursor, organization_id, journal_header_id)
    cursor.execute("""
        UPDATE depreciation_runs SET status = 'Draft', posted_at = NULL, posted_by = NULL
        WHERE run_id = %s
    """, (run_id,))
    for account_id, units in lines:
        if units and to_decimal(units) > 0:
            cursor.execute("""
                UPDATE chart_of_accounts
                SET depreciation_units_used = GREATEST(COALESCE(depreciation_units_used, 0) - %s, 0)
                WHERE account_id = %s
            """, (to_decimal(units), account_id))
    return True


def delete_run(cursor, organization_id, run_id):
    """Delete a draft run. A posted one must be reset first."""
    cursor.execute("SELECT status FROM depreciation_runs WHERE run_id = %s AND organization_id = %s",
                   (run_id, organization_id))
    row = cursor.fetchone()
    if not row:
        raise ValueError("That run is not one of this company's.")
    if (row[0] or "").lower() != "draft":
        raise ValueError("That run is posted. Reset it to a draft before deleting it.")
    cursor.execute("DELETE FROM depreciation_run_lines WHERE run_id = %s", (run_id,))
    cursor.execute("DELETE FROM depreciation_runs WHERE run_id = %s", (run_id,))
    return True
