import secrets
from datetime import date
from flask import Blueprint, render_template, request, redirect, url_for, flash, abort, jsonify
from core.db import get_conn
from core import audit
from core.context import current_organization_id, require_organization
from core.docmenu import build_menu
from core.searchbar import read_search, search_filters, and_clauses, describe, suggest
from auth.services import require_permission, current_user_id
from accounting.schema import ACCOUNT_TYPES
from accounting.services import (create_journal_entry, delete_draft_journal_entry,
                               duplicate_journal_entry, post_journal_entry,
                               replace_journal_entry, reset_journal_entry_to_draft,
                               UnbalancedEntryError)
from accounting.intelligence import suggest_account_for_entry
from core.money import to_decimal

bp = Blueprint("accounting", __name__, url_prefix="/accounting")


# ---------------------------------------------------------------------
# Chart of Accounts
# ---------------------------------------------------------------------

@bp.route("/chart-of-accounts")
@require_organization
@require_permission("accounting.view")
def chart_of_accounts_list():
    org_id = current_organization_id()
    conn = get_conn()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT account_id, code, name, account_type, allow_reconciliation, is_active,
               COALESCE(is_fixed_asset, FALSE), COALESCE(depreciable, TRUE),
               depreciation_method
        FROM chart_of_accounts
        WHERE organization_id = %s
        ORDER BY code
    """, (org_id,))
    accounts = cursor.fetchall()
    cursor.close()
    conn.close()
    return render_template(
        "accounting/chart_of_accounts.html",
        accounts=accounts,
        account_types=ACCOUNT_TYPES,
    )


@bp.route("/chart-of-accounts/new", methods=["GET", "POST"])
@require_organization
@require_permission("accounting.create")
def new_account():
    """Open an account - and, if it is a fixed asset, say how it is written down.

    The rule is asked here rather than on some later screen because this is the
    moment the asset enters the books: the owner's instruction of 14 Nov 2026 was
    that a depreciation method and rate belong to the asset, chosen as it is
    opened, not one rate for every asset in the company.
    """
    org_id = current_organization_id()
    if request.method == "POST":
        conn = get_conn()
        cursor = conn.cursor()
        try:
            rule = _asset_rule_from_form(request.form)
            cursor.execute("""
                INSERT INTO chart_of_accounts
                    (organization_id, code, name, account_type, allow_reconciliation,
                     is_active)
                VALUES (%s, %s, %s, %s, %s, %s)
                RETURNING account_id
            """, (
                org_id,
                request.form["code"].strip(),
                request.form["name"].strip(),
                request.form["account_type"],
                "allow_reconciliation" in request.form,
                True,
            ))
            account_id = cursor.fetchone()[0]
            _write_asset_rule(cursor, org_id, account_id, rule)
            conn.commit()
        except ValueError as error:
            conn.rollback()
            cursor.close()
            conn.close()
            return _render_account_form(org_id, error=str(error), form=request.form)
        except Exception as error:
            conn.rollback()
            cursor.close()
            conn.close()
            return _render_account_form(org_id, error=_friendly(error), form=request.form)
        cursor.close()
        conn.close()
        if rule["is_fixed_asset"]:
            flash("Account opened. Its depreciation rule is saved with it.", "success")
        else:
            flash("Account opened.", "success")
        return redirect(url_for("accounting.chart_of_accounts_list"))
    return _render_account_form(org_id)


# ---------------------------------------------------------------------
# Journal Entries
# ---------------------------------------------------------------------

@bp.route("/journal-entries")
@require_organization
@require_permission("accounting.view")
def journal_entries_list():
    org_id = current_organization_id()
    conn = get_conn()
    cursor = conn.cursor()
    # The search bar. Partner, label and expense head live on the entry's lines,
    # so those facets are asked with an EXISTS over the lines rather than a join -
    # a join would repeat the entry once per matching line.
    search = read_search(request)
    clauses, params = search_filters(
        search,
        text_columns=["jh.reference", "jh.journal_name"],
        status_column="jh.status",
        date_column="jh.accounting_date",
    )
    if search.partner:
        clauses.append("EXISTS (SELECT 1 FROM journal_lines pl WHERE pl.journal_header_id = "
                       "jh.journal_header_id AND COALESCE(pl.partner_name, '') ILIKE %s)")
        params.append("%" + search.partner + "%")
    if search.account:
        clauses.append("EXISTS (SELECT 1 FROM journal_lines al WHERE al.journal_header_id = "
                       "jh.journal_header_id AND al.account_id::text = %s)")
        params.append(search.account)
    if search.q:
        pattern = "%" + search.q + "%"
        clauses.append("EXISTS (SELECT 1 FROM journal_lines ql WHERE ql.journal_header_id = "
                       "jh.journal_header_id AND (COALESCE(ql.label, '') ILIKE %s "
                       "OR COALESCE(ql.partner_name, '') ILIKE %s))")
        params.extend([pattern, pattern])
    accounts = _filter_accounts(cursor, org_id)
    search.description = describe(search, accounts)
    cursor.execute("""
        SELECT
            jh.journal_header_id, jh.reference, jh.accounting_date,
            jh.journal_name, jh.status,
            COALESCE(SUM(jl.debit), 0) AS total
        FROM journal_headers jh
        LEFT JOIN journal_lines jl ON jl.journal_header_id = jh.journal_header_id
        WHERE jh.organization_id = %s
    """ + and_clauses(clauses) + """
        GROUP BY jh.journal_header_id
        ORDER BY jh.accounting_date DESC, jh.journal_header_id DESC
    """, [org_id] + params)
    entries = cursor.fetchall()
    suggestions = {
        "q": suggest(cursor, [
            ("SELECT reference FROM journal_headers WHERE organization_id = %s AND reference IS NOT NULL "
             "ORDER BY journal_header_id DESC LIMIT 40", (org_id,)),
            ("SELECT DISTINCT jl.partner_name FROM journal_lines jl "
             "JOIN journal_headers jh ON jh.journal_header_id = jl.journal_header_id "
             "WHERE jh.organization_id = %s AND jl.partner_name IS NOT NULL LIMIT 40", (org_id,)),
            ("SELECT DISTINCT jl.label FROM journal_lines jl "
             "JOIN journal_headers jh ON jh.journal_header_id = jl.journal_header_id "
             "WHERE jh.organization_id = %s AND jl.label IS NOT NULL LIMIT 40", (org_id,)),
        ]),
        "partner": suggest(cursor, [
            ("SELECT DISTINCT jl.partner_name FROM journal_lines jl "
             "JOIN journal_headers jh ON jh.journal_header_id = jl.journal_header_id "
             "WHERE jh.organization_id = %s AND jl.partner_name IS NOT NULL ORDER BY 1 LIMIT 60", (org_id,)),
        ]),
    }
    cursor.close()
    conn.close()
    return render_template("accounting/journal_entries_list.html", entries=entries,
                           search=search, accounts=accounts, suggestions=suggestions)


def _filter_accounts(cursor, org_id):
    """The accounts a list may be filtered to: (id, 'code · name')."""
    cursor.execute("""
        SELECT account_id, code || ' · ' || name FROM chart_of_accounts
        WHERE organization_id = %s AND is_active = TRUE ORDER BY code
    """, (org_id,))
    return cursor.fetchall()


@bp.route("/journal-entries/new", methods=["GET", "POST"])
@require_organization
@require_permission("accounting.create")
def new_journal_entry():
    org_id = current_organization_id()
    conn = get_conn()
    cursor = conn.cursor()

    if request.method == "POST":
        account_ids = request.form.getlist("account_id[]")
        partner_names = request.form.getlist("partner_name[]")
        labels = request.form.getlist("label[]")
        debits = request.form.getlist("debit[]")
        credits = request.form.getlist("credit[]")

        lines = []
        for i in range(len(account_ids)):
            if not account_ids[i]:
                continue  # skip blank rows left over from the dynamic grid
            lines.append({
                "account_id": int(account_ids[i]),
                "partner_name": partner_names[i].strip() or None,
                "label": labels[i].strip() or None,
                "debit": to_decimal(debits[i] or 0),
                "credit": to_decimal(credits[i] or 0),
            })

        try:
            journal_header_id = create_journal_entry(
                cursor,
                organization_id=org_id,
                reference=request.form.get("reference", "").strip() or None,
                accounting_date=request.form["accounting_date"],
                journal_name=request.form.get("journal_name", "Miscellaneous Operations").strip(),
                lines=lines,
                source_type="Manual",
                auto_post=False,
            )
            conn.commit()
        except UnbalancedEntryError as error:
            conn.rollback()
            cursor.close()
            conn.close()
            return render_template(
                "accounting/new_journal_entry.html",
                accounts=_get_accounts(org_id),
                error=str(error),
                form=request.form,
            )

        cursor.close()
        conn.close()
        return redirect(url_for("accounting.journal_entry_detail", journal_header_id=journal_header_id))

    accounts = _get_accounts(org_id)
    cursor.close()
    conn.close()
    return render_template(
        "accounting/new_journal_entry.html",
        accounts=accounts,
        error=None,
        form=None,
        today=date.today().isoformat(),
    )


@bp.route("/journal-entries/<int:journal_header_id>")
@require_organization
@require_permission("accounting.view")
def journal_entry_detail(journal_header_id):
    org_id = current_organization_id()
    conn = get_conn()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT journal_header_id, reference, accounting_date, journal_name, status, source_type, source_id
        FROM journal_headers WHERE journal_header_id = %s AND organization_id = %s
    """, (journal_header_id, org_id))
    header = cursor.fetchone()
    if not header:
        cursor.close()
        conn.close()
        abort(404)

    cursor.execute("""
        SELECT coa.code, coa.name, jl.partner_name, jl.label, jl.debit, jl.credit
        FROM journal_lines jl
        JOIN chart_of_accounts coa ON coa.account_id = jl.account_id
        WHERE jl.journal_header_id = %s
        ORDER BY jl.line_order
    """, (journal_header_id,))
    lines = cursor.fetchall()
    cursor.close()
    conn.close()

    total_debit = sum(float(line[4]) for line in lines)
    total_credit = sum(float(line[5]) for line in lines)

    return render_template(
        "accounting/journal_entry_detail.html",
        history=audit.history(org_id, "JournalEntry", journal_header_id),
        header=header,
        lines=lines,
        total_debit=total_debit,
        total_credit=total_credit,
        menu=build_menu("journal_entry", journal_header_id, status=header[4],
                        user_id=current_user_id(), organization_id=org_id),
        trail=_journal_trail(journal_header_id, header),
    )


def _journal_trail(journal_header_id, header):
    """Where this entry came from: the document that wrote it, if any.

    A sales invoice, a receipt, a bill and a payment all record themselves on
    their journal entry (source_type / source_id), so the entry can lead back to
    the paper instead of making the reader hunt for it in a list.
    """
    source_type, source_id = (header[5] or "Manual"), header[6]
    chips = []
    if source_type == "SalesInvoice" and source_id:
        chips.append({"icon": "i-invoice", "label": "Sales invoice", "meta": "the document behind this entry",
                      "url": url_for("sales.sales_invoice_detail", sales_invoice_id=source_id)})
    elif source_type == "CustomerReceipt" and source_id:
        chips.append({"icon": "i-receipt", "label": "Customer receipt", "meta": "the document behind this entry",
                      "url": url_for("customers.customer_receipt_detail", customer_receipt_id=source_id)})
    elif source_type == "VendorBill" and source_id:
        chips.append({"icon": "i-bill", "label": "Vendor bill", "meta": "the document behind this entry",
                      "url": url_for("vendors.vendor_bill_detail", vendor_bill_id=source_id)})
    elif source_type == "VendorPayment" and source_id:
        chips.append({"icon": "i-payment", "label": "Vendor payment", "meta": "the document behind this entry",
                      "url": url_for("vendors.vendor_payment_detail", vendor_payment_id=source_id)})
    elif source_type == "VendorCreditNote" and source_id:
        chips.append({"icon": "i-credit-note", "label": "Vendor credit note", "meta": "the document behind this entry",
                      "url": url_for("vendors.vendor_credit_note_detail", vendor_credit_note_id=source_id)})
    else:
        chips.append({"icon": "i-journal", "label": "Written by hand", "meta": "no document behind it"})
    chips.append({"icon": "i-accounts", "label": "Journal entries", "meta": "all of them",
                  "url": url_for("accounting.journal_entries_list")})
    return chips


@bp.route("/journal-entries/<int:journal_header_id>/edit", methods=["GET", "POST"])
@require_organization
@require_permission("accounting.create")
def edit_journal_entry(journal_header_id):
    """Correct a draft entry, in the same form that writes a new one.

    The entry keeps its identity - its number, its source, anything pointing at
    it - and only its date, wording and lines change.
    """
    org_id = current_organization_id()
    conn = get_conn()
    cursor = conn.cursor()
    try:
        accounts = _get_accounts(org_id)
        cursor.execute("""
            SELECT journal_header_id, reference, accounting_date, journal_name, status, source_id
            FROM journal_headers WHERE journal_header_id = %s AND organization_id = %s
        """, (journal_header_id, org_id))
        header = cursor.fetchone()
        if not header:
            abort(404)

        def refusal(message):
            flash(message, "error")
            return redirect(url_for("accounting.journal_entry_detail",
                                    journal_header_id=journal_header_id))

        if (header[4] or "").lower() != "draft":
            return refusal("That entry is posted. Reset it to a draft before changing it.")
        if header[5] is not None:
            return refusal("This entry belongs to a document - correct the document instead.")

        if request.method == "POST":
            account_ids = request.form.getlist("account_id[]")
            partner_names = request.form.getlist("partner_name[]")
            labels = request.form.getlist("label[]")
            debits = request.form.getlist("debit[]")
            credits = request.form.getlist("credit[]")
            lines = []
            for index, account_id in enumerate(account_ids):
                if not account_id:
                    continue
                lines.append({
                    "account_id": int(account_id),
                    "partner_name": partner_names[index].strip() or None,
                    "label": labels[index].strip() or None,
                    "debit": to_decimal(debits[index] or 0),
                    "credit": to_decimal(credits[index] or 0),
                })
            try:
                replace_journal_entry(
                    cursor, org_id, journal_header_id,
                    reference=request.form.get("reference", "").strip() or None,
                    accounting_date=request.form["accounting_date"],
                    journal_name=request.form.get("journal_name", "Miscellaneous Operations").strip(),
                    lines=lines)
                conn.commit()
            except (UnbalancedEntryError, ValueError) as error:
                conn.rollback()
                return render_template(
                    "accounting/new_journal_entry.html", accounts=accounts,
                    draft=_draft_from_form(request.form, journal_header_id),
                    draft_lines=_lines_from_form(request.form),
                    error=str(error), today=date.today().isoformat())
            flash("The entry is corrected. Post it when you are ready.", "success")
            return redirect(url_for("accounting.journal_entry_detail",
                                    journal_header_id=journal_header_id))

        cursor.execute("""
            SELECT account_id, partner_name, label, debit, credit
            FROM journal_lines WHERE journal_header_id = %s
            ORDER BY line_order, journal_line_id
        """, (journal_header_id,))
        # as text: the numbers go straight into the page's JavaScript
        draft_lines = [{"account_id": row[0], "partner_name": row[1] or "", "label": row[2] or "",
                        "debit": str(row[3] or 0), "credit": str(row[4] or 0)}
                       for row in cursor.fetchall()]
        draft = {"id": journal_header_id, "reference": header[1] or "",
                 "accounting_date": header[2].isoformat() if header[2] else "",
                 "journal_name": header[3] or ""}
        return render_template(
            "accounting/new_journal_entry.html", accounts=accounts,
            draft=draft, draft_lines=draft_lines, error=None, today=date.today().isoformat())
    finally:
        cursor.close()
        conn.close()


def _draft_from_form(form, journal_header_id):
    return {"id": journal_header_id,
            "reference": (form.get("reference") or "").strip(),
            "accounting_date": form.get("accounting_date") or "",
            "journal_name": (form.get("journal_name") or "").strip()}


def _lines_from_form(form):
    account_ids = form.getlist("account_id[]")
    partner_names = form.getlist("partner_name[]")
    labels = form.getlist("label[]")
    debits = form.getlist("debit[]")
    credits = form.getlist("credit[]")
    rows = []
    for index, account_id in enumerate(account_ids):
        if not account_id:
            continue
        rows.append({"account_id": int(account_id),
                     "partner_name": partner_names[index] if index < len(partner_names) else "",
                     "label": labels[index] if index < len(labels) else "",
                     "debit": debits[index] if index < len(debits) else 0,
                     "credit": credits[index] if index < len(credits) else 0})
    return rows


@bp.route("/journal-entries/<int:journal_header_id>/reset-to-draft", methods=["POST"])
@require_organization
@require_permission("accounting.post")
def reset_journal_entry_route(journal_header_id):
    """Take a posted entry back to a draft so it can be corrected.

    An entry that belongs to an invoice, a bill or a receipt is refused here -
    it is reset from that document's own page, so the two never disagree.
    """
    org_id = current_organization_id()
    conn = get_conn()
    cursor = conn.cursor()
    try:
        reference = reset_journal_entry_to_draft(cursor, org_id, journal_header_id)
        audit.ensure_schema(cursor)
        audit.note(cursor, org_id, "JournalEntry", journal_header_id, "Reset",
                   f"{reference or 'The entry'} went back to a draft")
        conn.commit()
    except ValueError as error:
        conn.rollback()
        flash(str(error), "error")
    else:
        flash(f"{reference or 'The entry'} is a draft again. Correct it, then post it.", "success")
    finally:
        cursor.close()
        conn.close()
    return redirect(url_for("accounting.journal_entry_detail", journal_header_id=journal_header_id))


@bp.route("/journal-entries/<int:journal_header_id>/duplicate", methods=["POST"])
@require_organization
@require_permission("accounting.create")
def duplicate_journal_entry_route(journal_header_id):
    org_id = current_organization_id()
    conn = get_conn()
    cursor = conn.cursor()
    try:
        new_id = duplicate_journal_entry(cursor, org_id, journal_header_id)
        audit.ensure_schema(cursor)
        audit.note(cursor, org_id, "JournalEntry", new_id, "Created",
                   "Copied from another entry")
        conn.commit()
    except ValueError as error:
        conn.rollback()
        abort(400, description=str(error))
    finally:
        cursor.close()
        conn.close()
    flash("A copy of the entry is saved as a draft - change what you need, then post it.", "success")
    return redirect(url_for("accounting.journal_entry_detail", journal_header_id=new_id))


@bp.route("/journal-entries/<int:journal_header_id>/delete", methods=["POST"])
@require_organization
@require_permission("accounting.create")
def delete_journal_entry_route(journal_header_id):
    org_id = current_organization_id()
    conn = get_conn()
    cursor = conn.cursor()
    try:
        audit.ensure_schema(cursor)
        audit.note(cursor, org_id, "JournalEntry", journal_header_id, "Deleted",
                   "The draft entry was deleted")
        reference = delete_draft_journal_entry(cursor, org_id, journal_header_id)
        conn.commit()
    except ValueError as error:
        conn.rollback()
        cursor.close()
        conn.close()
        flash(str(error), "error")
        return redirect(url_for("accounting.journal_entry_detail", journal_header_id=journal_header_id))
    cursor.close()
    conn.close()
    flash(f"{reference or 'The draft entry'} was deleted.", "success")
    return redirect(url_for("accounting.journal_entries_list"))


@bp.route("/journal-entries/<int:journal_header_id>/post", methods=["POST"])
@require_organization
@require_permission("accounting.post")
def post_journal_entry_route(journal_header_id):
    org_id = current_organization_id()
    conn = get_conn()
    cursor = conn.cursor()
    cursor.execute(
        "SELECT 1 FROM journal_headers WHERE journal_header_id = %s AND organization_id = %s",
        (journal_header_id, org_id)
    )
    if not cursor.fetchone():
        cursor.close()
        conn.close()
        abort(404)
    try:
        post_journal_entry(cursor, journal_header_id)
        audit.ensure_schema(cursor)
        audit.note(cursor, org_id, "JournalEntry", journal_header_id, "Posted",
                   "The entry was posted")
        conn.commit()
    except UnbalancedEntryError:
        conn.rollback()
    cursor.close()
    conn.close()
    return redirect(url_for("accounting.journal_entry_detail", journal_header_id=journal_header_id))


def _get_accounts(org_id):
    conn = get_conn()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT account_id, code, name FROM chart_of_accounts
        WHERE organization_id = %s AND is_active = TRUE
        ORDER BY code
    """, (org_id,))
    accounts = cursor.fetchall()
    cursor.close()
    conn.close()
    return accounts


@bp.route("/intelligence/suggest", methods=["GET"])
@require_organization
@require_permission("accounting.view")
def intelligence_suggest():
    org_id = current_organization_id()
    query_text = request.args.get("q", "")
    partner_name = request.args.get("partner", "")
    
    conn = get_conn()
    cursor = conn.cursor()
    try:
        suggestions = suggest_account_for_entry(cursor, org_id, query_text, partner_name)
    finally:
        cursor.close()
        conn.close()
        
    return jsonify({"success": True, "suggestions": suggestions})


@bp.route("/bank-transfers")
@require_organization
@require_permission("accounting.view")
def bank_transfers_list():
    org_id = current_organization_id()
    conn = get_conn()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT bt.bank_transfer_id, bt.transfer_date, bt.amount, bt.currency, bt.memo,
               sa.name as source_name, da.name as dest_name, bt.journal_header_id
        FROM bank_transfers bt
        JOIN chart_of_accounts sa ON sa.account_id = bt.source_account_id
        JOIN chart_of_accounts da ON da.account_id = bt.destination_account_id
        WHERE bt.organization_id = %s
        ORDER BY bt.transfer_date DESC, bt.bank_transfer_id DESC
    """, (org_id,))
    transfers = cursor.fetchall()
    cursor.close()
    conn.close()
    return render_template("accounting/bank_transfers_list.html", transfers=transfers)


@bp.route("/bank-transfers/new", methods=["GET", "POST"])
@require_organization
@require_permission("accounting.create")
def new_bank_transfer():
    org_id = current_organization_id()
    conn = get_conn()
    cursor = conn.cursor()

    if request.method == "POST":
        source_account_id = int(request.form["source_account_id"])
        destination_account_id = int(request.form["destination_account_id"])
        amount = to_decimal(request.form["amount"])
        transfer_date = request.form["transfer_date"]
        memo = request.form.get("memo", "").strip()

        cursor.execute("SELECT name FROM chart_of_accounts WHERE account_id = %s AND organization_id = %s", (source_account_id, org_id))
        src_row = cursor.fetchone()
        cursor.execute("SELECT name FROM chart_of_accounts WHERE account_id = %s AND organization_id = %s", (destination_account_id, org_id))
        dst_row = cursor.fetchone()

        if not src_row or not dst_row or source_account_id == destination_account_id or amount <= 0:
            conn.rollback()
            cursor.close()
            conn.close()
            abort(400, description="Invalid bank transfer parameters.")

        source_name = src_row[0]
        dest_name = dst_row[0]

        try:
            je_lines = [
                {"account_id": destination_account_id, "partner_name": None, "label": f"Bank Transfer from {source_name}", "debit": amount, "credit": 0},
                {"account_id": source_account_id, "partner_name": None, "label": f"Bank Transfer to {dest_name}", "debit": 0, "credit": amount},
            ]
            reference = f"TRF-{date.today().strftime('%Y%m%d')}-{secrets.token_hex(2).upper()}"
            journal_header_id = create_journal_entry(
                cursor,
                organization_id=org_id,
                reference=reference,
                accounting_date=transfer_date,
                journal_name="Bank Internal Transfers",
                lines=je_lines,
                source_type="BankTransfer",
                auto_post=True,
            )

            cursor.execute("""
                INSERT INTO bank_transfers
                    (organization_id, transfer_date, amount, source_account_id, destination_account_id, memo, journal_header_id)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                RETURNING bank_transfer_id
            """, (org_id, transfer_date, amount, source_account_id, destination_account_id, memo, journal_header_id))
            conn.commit()
        except Exception as e:
            conn.rollback()
            cursor.close()
            conn.close()
            return render_template("accounting/new_bank_transfer.html", accounts=_get_accounts(org_id), error=str(e), today=date.today().isoformat())

        cursor.close()
        conn.close()
        return redirect(url_for("accounting.bank_transfers_list"))

    accounts = _get_accounts(org_id)
    cursor.close()
    conn.close()
    return render_template("accounting/new_bank_transfer.html", accounts=accounts, error=None, today=date.today().isoformat())



# ---------------------------------------------------------------------
# Fixed assets and depreciation (Round 25, WP3)
#
# An asset is an account in the Chart of Accounts that carries its own rule.
# These screens are the two halves of that: the register of what the company
# owns and how each one is being written down, and the monthly run that does the
# writing down - decided as a draft, then posted as one entry.
# ---------------------------------------------------------------------

ASSET_FIELDS = ("is_fixed_asset", "depreciable", "depreciation_method",
                "depreciation_life_years", "depreciation_rate", "depreciation_total_units",
                "residual_value", "depreciation_start_date", "depreciation_expense_account_id")


def _asset_rule_from_form(form):
    """Read the depreciation rule off the asset form, refusing what cannot work.

    The rule is checked here rather than in the template because a rule that
    cannot produce a charge is worse than no rule: the month would pass quietly
    with nothing written down. Land is the exception the owner named - it is an
    asset with `depreciable` switched off, and it needs no rule at all.
    """
    from accounting.depreciation import (normalise_method, NEEDS_LIFE, NEEDS_RATE,
                                         NEEDS_UNITS)

    def ticked(name):
        """A tick box, whether the browser left it out or a test sent it empty."""
        value = form.get(name)
        return value is not None and str(value).strip().lower() not in ("", "0", "false", "off")

    is_asset = ticked("is_fixed_asset")
    rule = {"is_fixed_asset": is_asset}
    if not is_asset:
        # Not an asset: clear any rule that was there before, so an account
        # cannot keep depreciating after it stops being an asset.
        rule.update({"depreciable": True, "depreciation_method": None,
                     "depreciation_life_years": None, "depreciation_rate": None,
                     "depreciation_total_units": None, "residual_value": 0,
                     "depreciation_start_date": None,
                     "depreciation_expense_account_id": None})
        return rule

    depreciable = ticked("depreciable")
    rule["depreciable"] = depreciable
    if not depreciable:
        rule.update({"depreciation_method": None, "depreciation_life_years": None,
                     "depreciation_rate": None, "depreciation_total_units": None,
                     "residual_value": 0, "depreciation_start_date": None,
                     "depreciation_expense_account_id": None})
        return rule

    method = normalise_method(form.get("depreciation_method"))
    if not method:
        raise ValueError("Choose how this asset is written down, or untick "
                         "'Depreciated' if it is not (land is not).")
    life = form.get("depreciation_life_years", "").strip()
    rate = form.get("depreciation_rate", "").strip()
    total_units = form.get("depreciation_total_units", "").strip()
    if method in NEEDS_LIFE and not life:
        raise ValueError("Straight line needs the number of years the asset will be used.")
    if method in NEEDS_RATE and not rate:
        raise ValueError("Reducing balance needs a yearly percentage.")
    if method in NEEDS_UNITS and not total_units:
        raise ValueError("Units of production needs the output the asset is expected to give, "
                         "in total.")
    start = form.get("depreciation_start_date", "").strip() or None
    if not start:
        raise ValueError("Say the date depreciation starts - normally the day the asset was "
                         "put to use, because the first month is charged for the days it was "
                         "actually there.")
    rule.update({
        "depreciation_method": method,
        "depreciation_life_years": to_decimal(life) if life else None,
        "depreciation_rate": to_decimal(rate) if rate else None,
        "depreciation_total_units": to_decimal(total_units) if total_units else None,
        "residual_value": to_decimal(form.get("residual_value", "").strip() or 0),
        "depreciation_start_date": start,
        "depreciation_expense_account_id": (int(form["depreciation_expense_account_id"])
                                            if form.get("depreciation_expense_account_id")
                                            else None),
    })
    return rule


def _write_asset_rule(cursor, organization_id, account_id, rule):
    """Store the rule, and give the asset the accumulation account it needs."""
    from accounting.depreciation import ensure_accumulated_account

    cursor.execute("""
        UPDATE chart_of_accounts
        SET is_fixed_asset = %s, depreciable = %s, depreciation_method = %s,
            depreciation_life_years = %s, depreciation_rate = %s,
            depreciation_total_units = %s, residual_value = %s,
            depreciation_start_date = %s, depreciation_expense_account_id = %s
        WHERE account_id = %s AND organization_id = %s
    """, (rule["is_fixed_asset"], rule["depreciable"], rule["depreciation_method"],
          rule["depreciation_life_years"], rule["depreciation_rate"],
          rule["depreciation_total_units"], rule["residual_value"],
          rule["depreciation_start_date"], rule["depreciation_expense_account_id"],
          account_id, organization_id))
    if rule["is_fixed_asset"] and rule["depreciable"]:
        ensure_accumulated_account(cursor, organization_id, account_id)


def _asset_form_context(cursor, organization_id):
    """The accounts the asset form can offer for expense and accumulation."""
    cursor.execute("""
        SELECT account_id, code, name FROM chart_of_accounts
        WHERE organization_id = %s AND account_type = 'Expense' AND is_active IS NOT FALSE
        ORDER BY code
    """, (organization_id,))
    return {"expense_accounts": cursor.fetchall()}


@bp.route("/assets")
@require_organization
@require_permission("accounting.view")
def assets_list():
    """The fixed asset register: what is owned, what it cost, what is left."""
    from accounting.depreciation import fixed_assets
    from core.money import money_round

    org_id = current_organization_id()
    conn = get_conn()
    cursor = conn.cursor()
    assets = fixed_assets(cursor, org_id)
    totals = {
        "cost": money_round(sum((a["cost"] for a in assets), to_decimal(0))),
        "accumulated": money_round(sum((a["accumulated"] for a in assets), to_decimal(0))),
        "book_value": money_round(sum((a["book_value"] for a in assets), to_decimal(0))),
        "depreciable": [a for a in assets if a["depreciable"] and a["depreciation_method"]],
    }
    cursor.execute("""
        SELECT account_id, code, name FROM chart_of_accounts
        WHERE organization_id = %s AND account_type = 'Asset' AND is_active IS NOT FALSE
          AND COALESCE(is_fixed_asset, FALSE) = FALSE
        ORDER BY code
    """, (org_id,))
    candidates = cursor.fetchall()
    cursor.close()
    conn.close()
    return render_template("accounting/assets_list.html", assets=assets, totals=totals,
                           candidates=candidates)


@bp.route("/assets/<int:account_id>")
@require_organization
@require_permission("accounting.view")
def asset_detail(account_id):
    """One asset: its rule, what the books say, and every charge it has had."""
    from accounting.depreciation import asset_figures, describe_rule

    org_id = current_organization_id()
    conn = get_conn()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT account_id, code, name, account_type, is_active, COALESCE(depreciable, TRUE),
               depreciation_method, depreciation_life_years, depreciation_rate,
               depreciation_total_units, COALESCE(depreciation_units_used, 0),
               COALESCE(residual_value, 0), depreciation_start_date,
               depreciation_expense_account_id, accumulated_depreciation_account_id,
               COALESCE(opening_cost, 0), COALESCE(opening_accumulated, 0), opening_date,
               COALESCE(is_fixed_asset, FALSE)
        FROM chart_of_accounts WHERE account_id = %s AND organization_id = %s
    """, (account_id, org_id))
    row = cursor.fetchone()
    if not row:
        cursor.close()
        conn.close()
        abort(404)
    keys = ("account_id", "code", "name", "account_type", "is_active", "depreciable",
            "depreciation_method", "depreciation_life_years", "depreciation_rate",
            "depreciation_total_units", "depreciation_units_used", "residual_value",
            "depreciation_start_date", "depreciation_expense_account_id",
            "accumulated_depreciation_account_id", "opening_cost", "opening_accumulated",
            "opening_date", "is_fixed_asset")
    asset = dict(zip(keys, row))
    if not asset["is_fixed_asset"]:
        cursor.close()
        conn.close()
        flash("That account is not set up as a fixed asset. Edit it in the Chart of Accounts "
              "and tick 'Fixed asset' first.", "warning")
        return redirect(url_for("accounting.chart_of_accounts_list"))
    asset["cost"], asset["accumulated"] = asset_figures(cursor, org_id, account_id)
    from core.money import money_round
    asset["book_value"] = money_round(asset["cost"] - asset["accumulated"])
    asset["rule_text"] = describe_rule(asset)
    cursor.execute("""
        SELECT run.run_id, run.period_start, run.period_end, run.status, line.charge,
               line.accumulated_after, line.closing_book_value, line.method, line.units,
               line.opening_book_value
        FROM depreciation_run_lines line
        JOIN depreciation_runs run ON run.run_id = line.run_id
        WHERE line.account_id = %s AND run.organization_id = %s
        ORDER BY run.period_start DESC, run.run_id DESC
    """, (account_id, org_id))
    charges = cursor.fetchall()
    cursor.execute("""
        SELECT entry.journal_header_id, entry.accounting_date, entry.reference, entry.status,
               COALESCE(SUM(line.debit - line.credit), 0)
        FROM journal_headers entry
        JOIN journal_lines line ON line.journal_header_id = entry.journal_header_id
        WHERE entry.organization_id = %s AND line.account_id = %s
        GROUP BY entry.journal_header_id
        ORDER BY entry.accounting_date DESC, entry.journal_header_id DESC
        LIMIT 20
    """, (org_id, account_id))
    entries = cursor.fetchall()
    context = _asset_form_context(cursor, org_id)
    cursor.close()
    conn.close()
    return render_template("accounting/asset_detail.html", asset=asset, charges=charges,
                           entries=entries, **context)


@bp.route("/chart-of-accounts/<int:account_id>/edit", methods=["GET", "POST"])
@require_organization
@require_permission("accounting.create")
def edit_account(account_id):
    """Edit an account - and, for a fixed asset, the rule it is written down by."""
    org_id = current_organization_id()
    conn = get_conn()
    cursor = conn.cursor()
    if request.method == "POST":
        try:
            rule = _asset_rule_from_form(request.form)
            cursor.execute("""
                UPDATE chart_of_accounts
                SET code = %s, name = %s, account_type = %s, allow_reconciliation = %s,
                    is_active = %s
                WHERE account_id = %s AND organization_id = %s
            """, (request.form["code"].strip(), request.form["name"].strip(),
                  request.form["account_type"],
                  "allow_reconciliation" in request.form,
                  "is_active" in request.form,
                  account_id, org_id))
            if not cursor.rowcount:
                raise ValueError("That account is not one of this company's.")
            _write_asset_rule(cursor, org_id, account_id, rule)
            conn.commit()
        except ValueError as error:
            conn.rollback()
            cursor.close()
            conn.close()
            return _render_account_form(org_id, error=str(error), form=request.form,
                                        account_id=account_id)
        except Exception as error:                  # psycopg2 unique code, etc.
            conn.rollback()
            cursor.close()
            conn.close()
            return _render_account_form(org_id, error=_friendly(error), form=request.form,
                                        account_id=account_id)
        cursor.close()
        conn.close()
        flash("Account updated.", "success")
        return redirect(url_for("accounting.chart_of_accounts_list"))
    cursor.execute("""
        SELECT account_id, code, name, account_type, allow_reconciliation, is_active,
               COALESCE(is_fixed_asset, FALSE), COALESCE(depreciable, TRUE),
               depreciation_method, depreciation_life_years, depreciation_rate,
               depreciation_total_units, COALESCE(residual_value, 0),
               depreciation_start_date, depreciation_expense_account_id
        FROM chart_of_accounts WHERE account_id = %s AND organization_id = %s
    """, (account_id, org_id))
    row = cursor.fetchone()
    if not row:
        cursor.close()
        conn.close()
        abort(404)
    keys = ("account_id", "code", "name", "account_type", "allow_reconciliation", "is_active",
            "is_fixed_asset", "depreciable", "depreciation_method", "depreciation_life_years",
            "depreciation_rate", "depreciation_total_units", "residual_value",
            "depreciation_start_date", "depreciation_expense_account_id")
    account = dict(zip(keys, row))
    cursor.close()
    conn.close()
    return _render_account_form(org_id, account=account)


def _friendly(error):
    text = str(error)
    if "duplicate key" in text or "unique" in text.lower():
        return "This company already has an account with that code."
    return text


def _render_account_form(org_id, error=None, account=None, form=None, account_id=None):
    """Draw the account form, whether it is new, being edited, or refused.

    New and edit share a template on purpose: an asset's rule is written the same
    way when the account is opened and when it is corrected, and a second copy of
    fourteen fields would drift.
    """
    from accounting.depreciation import METHODS

    conn = get_conn()
    cursor = conn.cursor()
    context = _asset_form_context(cursor, org_id)
    cursor.close()
    conn.close()
    return render_template(
        "accounting/account_form.html",
        account=account, form=form or {}, error=error, account_id=account_id,
        account_types=ACCOUNT_TYPES, methods=METHODS, **context,
    )


# ---------------------------------------------------------------------
# Depreciation runs
# ---------------------------------------------------------------------

def _month_bounds(month_text):
    """'2026-11' -> (1 Nov 2026, 30 Nov 2026); anything else is refused."""
    from accounting.depreciation import period_for_month

    text = (month_text or "").strip()
    if len(text) == 7 and text[4] == "-":
        return period_for_month(text[:4], text[5:])
    raise ValueError("Choose the month the run covers.")


@bp.route("/depreciation")
@require_organization
@require_permission("accounting.view")
def depreciation_runs_list():
    """Every month the company has written its assets down - and the months it has not."""
    from accounting.depreciation import fixed_assets

    org_id = current_organization_id()
    conn = get_conn()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT run.run_id, run.period_start, run.period_end, run.status, run.total,
               run.journal_header_id, COUNT(line.line_id)
        FROM depreciation_runs run
        LEFT JOIN depreciation_run_lines line ON line.run_id = run.run_id
        WHERE run.organization_id = %s
        GROUP BY run.run_id
        ORDER BY run.period_start DESC, run.run_id DESC
    """, (org_id,))
    runs = cursor.fetchall()
    assets = fixed_assets(cursor, org_id)
    chargeable = [asset for asset in assets if asset["depreciable"] and asset["depreciation_method"]]
    cursor.close()
    conn.close()
    return render_template("accounting/depreciation_runs.html", runs=runs,
                           assets=assets, chargeable=chargeable, today=date.today())


@bp.route("/depreciation/new", methods=["GET", "POST"])
@require_organization
@require_permission("accounting.create")
def new_depreciation_run():
    """Decide a month's charge as a draft.

    One screen, one form, two buttons: **Preview** recalculates from the month and
    the output entered (nothing is written), **Save as a draft** writes exactly
    what the preview is showing. Output matters for units of production, where
    this month's usage is the whole charge - so it is asked on the same screen,
    per asset, and 0 means the machine sat still and costs nothing this month.
    """
    from accounting.depreciation import create_run, plan_run

    org_id = current_organization_id()
    month_text = request.values.get("month") or date.today().strftime("%Y-%m")
    units_by_asset = {}
    for key, value in request.form.items():
        if key.startswith("units_") and str(value).strip():
            try:
                units_by_asset[int(key.split("_", 1)[1])] = to_decimal(value)
            except (ValueError, ArithmeticError):
                pass
    note = request.form.get("note", "").strip()
    conn = get_conn()
    cursor = conn.cursor()
    try:
        period_start, period_end = _month_bounds(month_text)
    except ValueError as error:
        cursor.close()
        conn.close()
        return render_template("accounting/new_depreciation_run.html", error=str(error),
                               month=month_text, lines=[], period=None, note=note,
                               units=units_by_asset)

    if request.method == "POST" and request.form.get("action") == "save":
        try:
            run_id, _total = create_run(cursor, org_id, period_start, period_end,
                                        note=note or None, units_by_asset=units_by_asset)
            conn.commit()
        except ValueError as error:
            conn.rollback()
            lines = plan_run(cursor, org_id, period_start, period_end,
                             units_by_asset=units_by_asset)
            cursor.close()
            conn.close()
            return render_template("accounting/new_depreciation_run.html", error=str(error),
                                   month=month_text, lines=lines,
                                   period=(period_start, period_end), note=note,
                                   units=units_by_asset)
        cursor.close()
        conn.close()
        flash(f"The charge for {period_start:%B %Y} is saved as a draft. Nothing is in the books "
              f"until you post it.", "success")
        return redirect(url_for("accounting.depreciation_run_detail", run_id=run_id))

    lines = plan_run(cursor, org_id, period_start, period_end, units_by_asset=units_by_asset)
    cursor.close()
    conn.close()
    return render_template("accounting/new_depreciation_run.html", error=None,
                           month=month_text, lines=lines, period=(period_start, period_end),
                           note=note, units=units_by_asset)


@bp.route("/depreciation/<int:run_id>")
@require_organization
@require_permission("accounting.view")
def depreciation_run_detail(run_id):
    """One month's charge: what each asset gave up, and the menu for the run."""
    org_id = current_organization_id()
    conn = get_conn()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT run_id, period_start, period_end, status, total, journal_header_id, note,
               created_at, posted_at, posted_by
        FROM depreciation_runs WHERE run_id = %s AND organization_id = %s
    """, (run_id, org_id))
    row = cursor.fetchone()
    if not row:
        cursor.close()
        conn.close()
        abort(404)
    keys = ("run_id", "period_start", "period_end", "status", "total", "journal_header_id",
            "note", "created_at", "posted_at", "posted_by")
    run = dict(zip(keys, row))
    cursor.execute("""
        SELECT line.line_id, line.account_id, asset.code, asset.name, line.method, line.units,
               line.opening_book_value, line.charge, line.accumulated_after,
               line.closing_book_value, expense.code, expense.name
        FROM depreciation_run_lines line
        JOIN chart_of_accounts asset ON asset.account_id = line.account_id
        LEFT JOIN chart_of_accounts expense ON expense.account_id = line.expense_account_id
        WHERE line.run_id = %s ORDER BY asset.code
    """, (run_id,))
    lines = cursor.fetchall()
    cursor.close()
    conn.close()
    menu = build_menu("depreciation_run", run_id, status=run["status"],
                      user_id=current_user_id(), organization_id=org_id)
    return render_template("accounting/depreciation_run_detail.html", run=run, lines=lines,
                           menu=menu)


@bp.route("/depreciation/<int:run_id>/post", methods=["POST"])
@require_organization
@require_permission("accounting.post")
def post_depreciation_run(run_id):
    """Put the month into the books: one entry, charges against accumulations."""
    from accounting.depreciation import post_run

    org_id = current_organization_id()
    conn = get_conn()
    cursor = conn.cursor()
    try:
        post_run(cursor, org_id, run_id, user_id=current_user_id())
        conn.commit()
    except ValueError as error:
        conn.rollback()
        cursor.close()
        conn.close()
        flash(str(error), "warning")
        return redirect(url_for("accounting.depreciation_run_detail", run_id=run_id))
    cursor.close()
    conn.close()
    flash("The depreciation run is posted. Its entry is in the books and each asset's "
          "accumulated depreciation has moved.", "success")
    return redirect(url_for("accounting.depreciation_run_detail", run_id=run_id))


@bp.route("/depreciation/<int:run_id>/reset-to-draft", methods=["POST"])
@require_organization
@require_permission("accounting.post")
def reset_depreciation_run(run_id):
    """Take a posted month back out of the books, to correct it."""
    from accounting.depreciation import reset_run_to_draft

    org_id = current_organization_id()
    conn = get_conn()
    cursor = conn.cursor()
    try:
        reset_run_to_draft(cursor, org_id, run_id)
        conn.commit()
    except ValueError as error:
        conn.rollback()
        cursor.close()
        conn.close()
        flash(str(error), "warning")
        return redirect(url_for("accounting.depreciation_run_detail", run_id=run_id))
    cursor.close()
    conn.close()
    flash("The run is a draft again. Its entry has stopped counting, so the assets are back to "
          "where they were before it, and you can delete or rebuild it.", "success")
    return redirect(url_for("accounting.depreciation_run_detail", run_id=run_id))


@bp.route("/depreciation/<int:run_id>/delete", methods=["POST"])
@require_organization
@require_permission("accounting.create")
def delete_depreciation_run(run_id):
    """Throw a draft month away. A posted one must be reset first."""
    from accounting.depreciation import delete_run

    org_id = current_organization_id()
    conn = get_conn()
    cursor = conn.cursor()
    try:
        delete_run(cursor, org_id, run_id)
        conn.commit()
    except ValueError as error:
        conn.rollback()
        cursor.close()
        conn.close()
        flash(str(error), "warning")
        return redirect(url_for("accounting.depreciation_run_detail", run_id=run_id))
    cursor.close()
    conn.close()
    flash("The draft run is deleted. Nothing had been posted, so nothing changed in the books.",
          "success")
    return redirect(url_for("accounting.depreciation_runs_list"))
