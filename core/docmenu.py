"""
core/docmenu.py

The little gear menu on a transaction page - Duplicate, Delete, and whatever
else the document allows - and the rule for who may see each item.

Why it lives here:
  * the same menu appears on every transaction (invoice, receipt, bill, journal
    entry), so the wording and the web address of each action are written once;
  * an action is shown only when the person looking at the page may use it, so
    the menu is decided on the server and a hidden button cannot be called by
    typing its address either - every action route carries the same
    require_permission() as the menu item;
  * a rule that cannot be met (a posted invoice cannot be deleted) is shown
    greyed out **with the reason**, rather than silently disappearing, so the
    person knows why the action is not there.

Nothing here touches the database. It only says what the menu should contain;
`permissions` are the codes in the permissions table (sales.create,
sales.post, vendors.create, vendors.post, accounting.create, accounting.post).
"""
from auth.services import has_permission, is_platform_admin


def _may(user_id, organization_id, permission):
    """Is this person allowed this permission? No permission asked means yes."""
    if not permission:
        return True
    if not user_id or not organization_id:
        return False
    if is_platform_admin():
        return True
    return has_permission(user_id, organization_id, permission)


# ---------------------------------------------------------------------------
# What each kind of transaction can do
#
#   url          where the action posts to ("{id}" is the document's own id)
#   post         True: it is a form button (POST); False: it is a link
#   draft_only   True: only while the document is a draft
#   blocked_by   a key in `extra` that, when true, stops it with `blocked_note`
#   confirm      asked before the form is sent
# ---------------------------------------------------------------------------
ACTIONS = {
    "sales_invoice": [
        {"key": "print", "label": "Print / PDF invoice", "icon": "i-print",
         "url": "/sales/invoices/{id}/print", "post": False},
        {"key": "edit", "label": "Edit this draft", "icon": "i-edit",
         "url": "/sales/invoices/{id}/edit", "post": False, "permission": "sales.create",
         "draft_only": True,
         "blocked_note": "A posted invoice is corrected by resetting it to a draft first."},
        {"key": "release_retention", "label": "Release retention", "icon": "i-check",
         "url": "/sales/invoices/{id}/release-retention", "post": True, "permission": "sales.post",
         "posted_only": True, "blocked_by": "no_retention_held",
         "blocked_note": "There is no retention being held on this invoice.",
         "draft_blocked_note": "Only a posted invoice has retention to release.",
         "confirm": "Release the retention on this invoice? It moves back into what the customer "
                    "owes, and from then on it ages like any other debt."},
        {"key": "reset", "label": "Reset to draft (to correct it)", "icon": "i-arrow-up",
         "url": "/sales/invoices/{id}/reset-to-draft", "post": True, "permission": "sales.post",
         "posted_only": True,
         "confirm": "Reset this invoice to a draft? It stops counting in the books until it is posted "
                    "again, and you can then correct it.",
         "blocked_note": "Only a posted invoice can be reset."},
        {"key": "duplicate", "label": "Duplicate as a new draft", "icon": "i-refresh",
         "url": "/sales/invoices/{id}/duplicate", "post": True, "permission": "sales.create"},
        {"key": "delete", "label": "Delete this draft", "icon": "i-trash",
         "url": "/sales/invoices/{id}/delete", "post": True, "permission": "sales.create",
         "draft_only": True, "tone": "danger",
         "confirm": "Delete this draft invoice? Its lines and its draft journal entry go with it.",
         "blocked_note": "A posted invoice cannot be deleted - the books already carry it."},
    ],
    "customer_receipt": [
        # Printing is not a change to the document, so it asks for no permission
        # beyond being able to see the page it is on.
        {"key": "print", "label": "Print / PDF voucher", "icon": "i-print",
         "url": "/customers/receipts/{id}/print", "post": False},
        {"key": "duplicate", "label": "Copy to a new receipt", "icon": "i-refresh",
         "url": "/customers/receipts/new?from={id}", "post": False, "permission": "sales.create"},
        {"key": "post", "label": "Post this receipt", "icon": "i-check",
         "url": "/customers/receipts/{id}/post", "post": True, "permission": "sales.post",
         "draft_only": True,
         "confirm": "Post this receipt? Its entry goes into the books and the invoices it names are "
                    "settled by it.",
         "blocked_note": "This receipt is already posted."},
        {"key": "reset", "label": "Reset to draft (to correct it)", "icon": "i-arrow-up",
         "url": "/customers/receipts/{id}/reset-to-draft", "post": True, "permission": "sales.post",
         "posted_only": True,
         "confirm": "Reset this receipt to a draft? Its entry stops counting in the books and the "
                    "invoices it settled owe what they owed again.",
         "blocked_note": "Only a posted receipt can be reset."},
        {"key": "delete", "label": "Delete this draft", "icon": "i-trash",
         "url": "/customers/receipts/{id}/delete", "post": True, "permission": "sales.post",
         "draft_only": True, "tone": "danger",
         "blocked_note": "A posted receipt cannot be deleted - reset it to a draft first.",
         "confirm": "Delete this draft receipt? Its draft journal entry goes with it, and no money "
                    "was ever in the books. This cannot be undone."},
    ],
    "journal_entry": [
        {"key": "edit", "label": "Edit this draft", "icon": "i-edit",
         "url": "/accounting/journal-entries/{id}/edit", "post": False,
         "permission": "accounting.create", "draft_only": True,
         "blocked_note": "A posted entry is corrected by resetting it to a draft first."},
        {"key": "reset", "label": "Reset to draft (to correct it)", "icon": "i-arrow-up",
         "url": "/accounting/journal-entries/{id}/reset-to-draft", "post": True,
         "permission": "accounting.post", "posted_only": True,
         "confirm": "Reset this entry to a draft? It stops counting in the books until it is posted again.",
         "blocked_note": "Only a posted entry can be reset."},
        {"key": "duplicate", "label": "Duplicate as a new draft", "icon": "i-refresh",
         "url": "/accounting/journal-entries/{id}/duplicate", "post": True,
         "permission": "accounting.create"},
        {"key": "delete", "label": "Delete this draft", "icon": "i-trash",
         "url": "/accounting/journal-entries/{id}/delete", "post": True,
         "permission": "accounting.create", "draft_only": True, "tone": "danger",
         "confirm": "Delete this draft journal entry?",
         "blocked_note": "A posted entry cannot be deleted - post a reversing entry instead."},
    ],
    "vendor_bill": [
        {"key": "print", "label": "Print / PDF bill", "icon": "i-print",
         "url": "/vendors/bills/{id}/print", "post": False},
        {"key": "print_journal", "label": "Print its journal entry", "icon": "i-journal",
         "url": "/vendors/bills/{id}/journal-print", "post": False},
        {"key": "pay", "label": "Pay this bill", "icon": "i-payment",
         "url": "/vendors/payments/new?bill_id={id}", "post": False, "permission": "vendors.post",
         "posted_only": True,
         "blocked_note": "Only a posted bill can be paid - post it first."},
        {"key": "edit", "label": "Edit this draft", "icon": "i-edit",
         "url": "/vendors/bills/{id}/edit", "post": False, "permission": "vendors.create",
         "draft_only": True,
         "blocked_note": "A posted bill is corrected by resetting it to a draft first."},
        {"key": "release_retention", "label": "Release retention", "icon": "i-check",
         "url": "/vendors/bills/{id}/release-retention", "post": True,
         "permission": "vendors.post", "posted_only": True,
         "blocked_by": "no_retention_held",
         "blocked_note": "There is no retention being held on this bill.",
         "draft_blocked_note": "Only a posted bill has retention to release.",
         "confirm": "Release the retention on this bill? What we kept back becomes an ordinary "
                    "payable to the supplier."},
        {"key": "reset", "label": "Reset to draft (to correct it)", "icon": "i-arrow-up",
         "url": "/vendors/bills/{id}/reset-to-draft", "post": True, "permission": "vendors.post",
         "posted_only": True,
         "confirm": "Reset this bill to a draft? It stops counting in the books until it is posted "
                    "again, and you can then correct it.",
         "blocked_note": "Only a posted bill can be reset."},
        {"key": "duplicate", "label": "Duplicate as a new draft", "icon": "i-refresh",
         "url": "/vendors/bills/{id}/duplicate", "post": True, "permission": "vendors.create"},
        {"key": "delete", "label": "Delete this draft", "icon": "i-trash",
         "url": "/vendors/bills/{id}/delete", "post": True, "permission": "vendors.create",
         "draft_only": True, "tone": "danger",
         "confirm": "Delete this draft bill? Its lines, its landed costs and its draft journal entry go with it.",
         "blocked_note": "A posted bill cannot be deleted - the books already carry it."},
    ],
    "vendor_payment": [
        {"key": "print", "label": "Print / PDF voucher", "icon": "i-print",
         "url": "/vendors/payments/{id}/print", "post": False},
        {"key": "print_journal", "label": "Print its journal entry", "icon": "i-journal",
         "url": "/vendors/payments/{id}/journal-print", "post": False},
        {"key": "post", "label": "Post this payment", "icon": "i-check",
         "url": "/vendors/payments/{id}/post", "post": True, "permission": "vendors.post",
         "draft_only": True,
         "confirm": "Post this payment? Its entry goes into the books and the bills it names are "
                    "settled by it.",
         "blocked_note": "This payment is already posted."},
        {"key": "reset", "label": "Reset to draft (to correct it)", "icon": "i-arrow-up",
         "url": "/vendors/payments/{id}/reset-to-draft", "post": True,
         "permission": "vendors.post", "posted_only": True,
         "confirm": "Reset this payment to a draft? Its entry stops counting in the books and the "
                    "bills it settled owe what they owed again.",
         "blocked_note": "Only a posted payment can be reset."},
        {"key": "delete", "label": "Delete this draft", "icon": "i-trash",
         "url": "/vendors/payments/{id}/delete", "post": True, "permission": "vendors.post",
         "draft_only": True, "tone": "danger",
         "blocked_note": "A posted payment cannot be deleted - reset it to a draft first.",
         "confirm": "Delete this draft payment? Its draft journal entry goes with it, and no money "
                    "was ever in the books."},
    ],
    # A build: the parts leave the shelf and the finished goods arrive when it
    # is posted, and resetting puts both back.
    "assembly_order": [
        {"key": "post", "label": "Post this build", "icon": "i-check",
         "url": "/sales/assembly-orders/{id}/post", "post": True, "permission": "sales.post",
         "draft_only": True,
         "confirm": "Post this build? Its components leave stock at their cost and the finished "
                    "goods come in at what those components were worth.",
         "blocked_note": "This build is already posted."},
        {"key": "reset", "label": "Reset to draft (to correct it)", "icon": "i-arrow-up",
         "url": "/sales/assembly-orders/{id}/reset-to-draft", "post": True,
         "permission": "sales.post", "posted_only": True,
         "confirm": "Reset this build to a draft? The components go back on the shelf and the "
                    "finished goods leave stock again.",
         "blocked_note": "Only a posted build can be reset."},
        {"key": "delete", "label": "Delete this draft", "icon": "i-trash",
         "url": "/sales/assembly-orders/{id}/delete", "post": True, "permission": "sales.create",
         "draft_only": True, "tone": "danger",
         "blocked_note": "A posted build cannot be deleted - reset it to a draft first.",
         "confirm": "Delete this draft build? Nothing moved, so nothing changes in stock."},
    ],
    # A month's depreciation. The charge is decided as a draft - every asset's
    # own rule is already known - and only posting it puts the month in the books.
    "depreciation_run": [
        {"key": "post", "label": "Post this month", "icon": "i-check",
         "url": "/accounting/depreciation/{id}/post", "post": True,
         "permission": "accounting.post", "draft_only": True,
         "confirm": "Post this depreciation run? One entry goes into the books: each asset is "
                    "charged to Depreciation Expense and its accumulated depreciation rises by "
                    "the same amount.",
         "blocked_note": "This run is already posted."},
        {"key": "reset", "label": "Reset to draft (to correct it)", "icon": "i-arrow-up",
         "url": "/accounting/depreciation/{id}/reset-to-draft", "post": True,
         "permission": "accounting.post", "posted_only": True,
         "confirm": "Reset this run to a draft? Its entry stops counting, so every asset goes "
                    "back to the book value it had before the run.",
         "blocked_note": "Only a posted run can be reset."},
        {"key": "delete", "label": "Delete this draft", "icon": "i-trash",
         "url": "/accounting/depreciation/{id}/delete", "post": True,
         "permission": "accounting.create", "draft_only": True, "tone": "danger",
         "blocked_note": "A posted run cannot be deleted - reset it to a draft first.",
         "confirm": "Delete this draft run? Nothing was in the books, so nothing changes."},
    ],
}


def build_menu(kind, document_id, status=None, user_id=None, organization_id=None, extra=None):
    """The items of the gear menu for one document, in the order they are shown.

    Each item is a dict the template can draw without knowing anything about the
    document. An item that the rule forbids comes back with `allowed` False and
    a `note` saying why; an item the person has no permission for does not come
    back at all.
    """
    extra = extra or {}
    items = []
    for action in ACTIONS.get(kind, []):
        if not _may(user_id, organization_id, action.get("permission")):
            continue
        item = {
            "key": action["key"],
            "label": action["label"],
            "icon": action["icon"],
            "url": action["url"].format(id=document_id),
            "post": action.get("post", False),
            "confirm": action.get("confirm"),
            "tone": action.get("tone"),
            "note": None,
            "allowed": True,
        }
        if action.get("draft_only") and (status or "").lower() != "draft":
            item["allowed"] = False
            item["note"] = action.get("blocked_note") or "Only a draft can be changed this way."
        if action.get("posted_only") and (status or "").lower() == "draft":
            item["allowed"] = False
            # An action can be blocked for two different reasons (a draft, or
            # nothing to release); `draft_blocked_note` says which one this is.
            item["note"] = (action.get("draft_blocked_note") or action.get("blocked_note")
                            or "Only a posted document can be reset.")
        if action.get("blocked_by") and extra.get(action["blocked_by"]):
            item["allowed"] = False
            item["note"] = action.get("blocked_note") or "This cannot be deleted."
        items.append(item)
    return items


def has_any(items):
    """Is there anything in this menu at all? (The gear is not drawn if not.)"""
    return bool(items)
