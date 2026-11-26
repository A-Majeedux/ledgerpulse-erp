"""Build a demo company from nothing: books, parties, goods and a few documents.

A fresh database has the tables and the starter chart of accounts and nothing
else, which makes the screens hard to look at. This script fills one company
with just enough to be real:

  * the first platform administrator (login below),
  * one company - Noor Agri Traders (Pvt) Ltd - with its NTN, STRN and addresses,
  * six customers and three vendors, with the tax numbers and phone numbers a
    Pakistani trading company actually keeps,
  * three products on the shelf, a sales tax rate, and
  * sales invoices (two posted, one draft), a posted vendor bill and a draft
    one, a customer receipt matched to an invoice, a vendor payment matched to
    the bill, a batch payment over two vendors and a vendor credit note.

Everything is written through the application's own forms, so the journals,
stock movements, numbering and audit trail are the ones the program makes -
not rows typed straight into the tables.

    DATABASE_URL=postgresql://... python scripts/seed_demo.py

It is additive and safe to run twice: it stops if the demo company exists.
"""
import os
import sys

from decimal import Decimal as D

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import auth.services as auth_services

auth_services.validate_csrf = lambda: None      # a script has no browser session

import app as flask_app
import psycopg2

APP = flask_app.app
APP.config["WTF_CSRF_ENABLED"] = False

DSN = os.environ["DATABASE_URL"]
COMPANY = "Noor Agri Traders (Pvt) Ltd"
PLATFORM_EMAIL = "admin@zyro.local"       # the platform administrator (not the demo login)
PLATFORM_PASSWORD = "admin2026"
ADMIN_EMAIL = "demo@zyro.local"           # the company's own admin - the demo login
ADMIN_PASSWORD = "demo2026"
VIEWER_EMAIL = "viewer@zyro.local"
VIEWER_PASSWORD = "viewer2026"


def conn():
    return psycopg2.connect(DSN)


def q(sql, params=()):
    """Run a statement; return its rows when it has any, [] when it has none."""
    c = conn()
    cur = c.cursor()
    try:
        cur.execute(sql, params)
        rows = cur.fetchall() if cur.description else []
    finally:
        c.commit()
        cur.close()
        c.close()
    return rows


def already_seeded():
    rows = q("SELECT organization_id FROM organizations WHERE name = %s", (COMPANY,))
    return bool(rows)


def money(value):
    return D(str(value)).quantize(D("0.01"))


def main():
    if already_seeded():
        print("The demo company already exists - nothing to do.")
        return 0

    client = APP.test_client()

    # --- 1. the first administrator -------------------------------------
    users = q("SELECT COUNT(*) FROM users")[0][0]
    if users == 0:
        r = client.post("/auth/setup", data={
            "name": "Platform Admin", "email": PLATFORM_EMAIL, "password": PLATFORM_PASSWORD,
            "organization_name": "ZYRO Head Office",
        })
        assert r.status_code in (302, 303), ("setup", r.status_code, r.data[:300])
        print("platform administrator created:", PLATFORM_EMAIL)
    else:
        r = client.post("/auth/login", data={"email": PLATFORM_EMAIL, "password": PLATFORM_PASSWORD})
        assert r.status_code in (302, 303), ("login", r.status_code, r.data[:300])
        print("logged in as:", PLATFORM_EMAIL)

    # --- 2. the company --------------------------------------------------
    r = client.post("/organizations/new", data={
        "name": COMPANY,
        "currency": "PKR",
        "nature_of_business": "Trading",
        "ntn": "3847291-6",
        "strn": "17-00-9902-118-53",
        "head_office_address": "12-KM Multan Road, Lahore",
        "warehouse_address": "Plot 44, Sundar Industrial Estate, Lahore",
        "fiscal_year_start_month": "7",
        "address": "12-KM Multan Road",
        "city": "Lahore",
        "country": "Pakistan",
        "accent_colour": "#0F766E",
        "default_bill_terms": "Net 30",
    })
    assert r.status_code in (302, 303), ("org", r.status_code, r.data[:300])
    org_id = q("SELECT organization_id FROM organizations WHERE name = %s", (COMPANY,))[0][0]
    print("company created: %s (org %s)" % (COMPANY, org_id))

    # The starter chart of accounts comes with the company; add the few accounts
    # this trade needs on top of it (stock, tax, WHT).
    from accounting.schema import seed_default_accounts
    c0 = conn(); cur0 = c0.cursor()
    seed_default_accounts(cur0, org_id)
    c0.commit(); cur0.close(); c0.close()

    accounts = {code: acc_id for acc_id, code in
                q("SELECT account_id, code FROM chart_of_accounts WHERE organization_id = %s", (org_id,))}
    extra = [
        ("1200", "Stock on Hand", "Asset"),
        ("2200", "Sales Tax Payable", "Liability"),
        ("2100", "Trade Creditors", "Liability"),
        ("1530", "Withholding Tax Receivable", "Asset"),
    ]
    for code, name, kind in extra:
        if code not in accounts:
            q("""INSERT INTO chart_of_accounts (organization_id, code, name, account_type, allow_reconciliation)
                 VALUES (%s, %s, %s, %s, %s)""",
              (org_id, code, name, kind, name in ("Trade Receivables", "Trade Creditors")))
    accounts = {code: acc_id for acc_id, code in
                q("SELECT account_id, code FROM chart_of_accounts WHERE organization_id = %s", (org_id,))}

    # --- 3. parties ------------------------------------------------------
    customers = [
        ("Al-Noor Agri Traders", "C-0001", "1234567-8", "17-00-1122-334-55", "0300-1234567",
         "alnoor@agri.example", "Shahdra Market", "Lahore", "Punjab", "2500000", "0500-9876543"),
        ("Gulf Agro Chemicals", "C-0002", "7654321-0", "17-00-2233-445-66", "0321-4567890",
         "gulf@chem.example", "Sector I-9 Industrial Area", "Islamabad", "Islamabad", "1500000", None),
        ("Rana Fertilizers", "C-0003", "4567890-1", "17-00-3344-556-77", "0333-7654321",
         "rana@fert.example", "Jail Road", "Faisalabad", "Punjab", "800000", None),
        ("Sialkot Seeds", "C-0004", "8901234-5", "17-00-4455-667-88", "0345-1112222",
         "sales@sialkotseeds.example", "Paris Road", "Sialkot", "Punjab", "600000", None),
        ("Multan Cotton Co", "C-0005", "2345678-9", "17-00-5566-778-99", "0301-3334444",
         "info@multancotton.example", "Bosan Road", "Multan", "Punjab", "1200000", None),
        ("Faisalabad Farms", "C-0006", "3456789-0", "17-00-6677-889-00", "0302-5556666",
         "farms@ff.example", "Sargodha Road", "Faisalabad", "Punjab", "500000", None),
    ]
    for index, (name, _no, ntn, strn, phone, email, street, city, province, limit, cnic) in enumerate(customers, start=1):
        q("""INSERT INTO customers (organization_id, name, customer_no, ntn, strn, phone, email,
                                    address, city, province, credit_limit, cnic, is_active)
             VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, TRUE)""",
          (org_id, name, index, ntn, strn, phone, email, street, city, province, limit, cnic))

    vendors = [
        ("Fauji Fertilizer Company", "0705106-2", "17-00-7788-990-11", "042-111-345-678",
         "sales@fauji.example", "93-Harley Street", "Rawalpindi"),
        ("Syngenta Pakistan Ltd", "1928374-6", "17-00-8899-001-22", "021-3456-7890",
         "info@syngenta.example", "9th Floor, Ocean Tower", "Karachi"),
        ("Ali Akbar Traders", "4488011-3", "17-00-9900-112-33", "0300-7778888",
         "aliakbar@traders.example", "Akbari Mandi", "Lahore"),
    ]
    for name, ntn, strn, phone, email, street, city in vendors:
        q("""INSERT INTO vendors (organization_id, name, ntn, strn, phone, email, address, city, is_active)
             VALUES (%s, %s, %s, %s, %s, %s, %s, %s, TRUE)""",
          (org_id, name, ntn, strn, phone, email, street, city))

    # --- 4. goods and the tax that goes on them --------------------------
    q("""INSERT INTO sales_tax_rates (organization_id, label, rate_percent, is_active)
         VALUES (%s, 'Sales Tax 18%%', 18.00, TRUE)""", (org_id,))
    tax_id = q("SELECT sales_tax_rate_id FROM sales_tax_rates WHERE organization_id = %s", (org_id,))[0][0]

    products = [
        ("Pymetrozine 50% WDG", "Bag", "3200.00", 320, "2600.00"),
        ("Urea 50kg", "Bag", "2400.00", 1207, "1900.00"),
        ("DAP 50kg", "Bag", "4850.00", 480, "4100.00"),
    ]
    for name, unit, price, on_hand, cost in products:
        q("""INSERT INTO products (organization_id, name, unit, sales_price, on_hand,
                                   last_landed_cost, default_account_id, is_active)
             VALUES (%s, %s, %s, %s, %s, %s, %s, TRUE)""",
          (org_id, name, unit, price, on_hand, cost, accounts["4000"]))
    stock_account = accounts["1200"]

    customer_ids = dict(q("SELECT name, customer_id FROM customers WHERE organization_id = %s", (org_id,)))
    vendor_ids = dict(q("SELECT name, vendor_id FROM vendors WHERE organization_id = %s", (org_id,)))
    product_ids = dict(q("SELECT name, product_id FROM products WHERE organization_id = %s", (org_id,)))

    # Opening stock: the stock module takes the figures the products carry and
    # writes them down as the Opening movement, so nothing is counted twice.
    from core import stock as stock_mod
    c = conn()
    cur = c.cursor()
    for name, unit, price, on_hand, cost in products:
        stock_mod.ensure_opening(cur, org_id, product_ids[name])
    c.commit()
    cur.close()
    c.close()
    print("opening stock recorded for %d products" % len(products))

    def make_invoice(customer, lines, invoice_date, due_date, post=True):
        form = {
            "customer_id": str(customer_ids[customer]),
            "invoice_date": invoice_date,
            "due_date": due_date,
            "payment_terms": "Net 30",
            "journal_name": "Customer Invoices",
            "product_id[]": [str(product_ids[pname]) for pname, *_ in lines],
            "label[]": [label for pname, label, *_ in lines],
            "account_id[]": [str(accounts["4000"]) for _ in lines],
            "unit[]": [unit for pname, label, unit, *_ in lines],
            "quantity[]": [str(qty) for pname, label, unit, qty, *_ in lines],
            "rate[]": [str(rate) for pname, label, unit, qty, rate, *_ in lines],
            "discount_percent[]": [str(disc) for pname, label, unit, qty, rate, disc, *_ in lines],
            "sales_tax_rate_id[]": [str(tax_id) for _ in lines],
        }
        r = client.post("/sales/invoices/new", data=form)
        assert r.status_code in (302, 303), ("invoice", r.status_code, r.data[:500])
        invoice_id = int(r.headers["Location"].rstrip("/").split("/")[-1])
        if post:
            r = client.post("/sales/invoices/%d/post" % invoice_id, data={})
            assert r.status_code in (302, 303), ("post invoice", r.status_code, r.data[:500])
        return invoice_id

    inv_a = make_invoice("Al-Noor Agri Traders",
                         [("Pymetrozine 50% WDG", "Pymetrozine 50% WDG", "Bag", 20, 3200, 0)],
                         "2026-11-04", "2026-12-04")
    inv_b = make_invoice("Gulf Agro Chemicals",
                         [("Urea 50kg", "Urea 50kg", "Bag", 200, 2400, 2),
                          ("DAP 50kg", "DAP 50kg", "Bag", 40, 4850, 0)],
                         "2026-11-09", "2026-12-09")
    inv_c = make_invoice("Rana Fertilizers",
                         [("DAP 50kg", "DAP 50kg", "Bag", 15, 4850, 0)],
                         "2026-11-13", "2026-12-13", post=False)
    print("invoices:", inv_a, inv_b, "(draft %s)" % inv_c)

    # --- 5. a bill from a vendor, posted --------------------------------
    bill_form = {
        "vendor_id": str(vendor_ids["Syngenta Pakistan Ltd"]),
        "bill_number": "SYN-2026-118",
        "bill_date": "2026-11-06",
        "due_date": "2026-12-06",
        "payment_terms": "Net 30",
        "journal_name": "Vendor Bills",
        "line_kind[]": ["Stock"],
        "account_id[]": [str(stock_account)],
        "label[]": ["Pymetrozine 50% WDG - arrived"],
        "unit[]": ["Bag"],
        "quantity[]": ["150"],
        "rate[]": ["2600.00"],
        "tax_rate_id[]": [""],
        "discount_percent[]": ["0"],
        "total[]": ["390000.00"],
        "asset_life[]": [""],
        "product_id[]": [str(product_ids["Pymetrozine 50% WDG"])],
    }
    r = client.post("/vendors/bills/new", data=bill_form)
    assert r.status_code in (302, 303), ("bill", r.status_code, r.data[:600])
    bill_id = int(r.headers["Location"].rstrip("/").split("/")[-1])
    r = client.post("/vendors/bills/%d/post" % bill_id, data={})
    assert r.status_code in (302, 303), ("post bill", r.status_code, r.data[:400])
    print("vendor bill:", bill_id)

    # --- 6. a receipt matched to the first invoice ----------------------
    invoice_total = q("""SELECT COALESCE(SUM(total), 0) FROM sales_invoice_lines
                          WHERE sales_invoice_id = %s""", (inv_a,))[0][0]
    part = money(invoice_total) / 2
    receipt_form = {
        "customer_id": str(customer_ids["Al-Noor Agri Traders"]),
        "amount": "%.2f" % part,
        "receipt_date": "2026-11-10",
        "memo": "Part payment against INV/2026/00001",
        "payment_method": "Bank Transfer",
        "deposit_to_account_id": str(accounts["1010"]),
        "payment_type": "Customer Payment",
        "journal_name": "Customer Receipts",
        "invoice_id[]": [str(inv_a)],
        "alloc_amount[]": ["%.2f" % part],
    }
    r = client.post("/customers/receipts/new", data=receipt_form)
    assert r.status_code in (302, 303), ("receipt", r.status_code, r.data[:400])
    print("customer receipt:", r.headers["Location"])

    # --- 7. the purchases side: a payment, a batch and a credit note ----
    bill_due = money(q("SELECT COALESCE(amount_due, 0) FROM vendor_bills WHERE vendor_bill_id = %s",
                       (bill_id,))[0][0])

    r = client.post("/vendors/payments/new", data={
        "vendor_id": str(vendor_ids["Syngenta Pakistan Ltd"]),
        "paid_from_account_id": str(accounts["1010"]),
        "amount": "%.2f" % bill_due,
        "payment_date": "2026-11-12",
        "memo": "Settled against the bill",
        "payment_method": "Bank Transfer",
        "bill_id[]": [str(bill_id)],
        "alloc_amount[]": ["%.2f" % bill_due],
    })
    assert r.status_code in (302, 303), ("payment", r.status_code, r.data[:400])
    print("vendor payment:", r.headers["Location"])

    r = client.post("/vendors/batch-payments/new", data={
        "paid_from_account_id": str(accounts["1010"]),
        "payment_date": "2026-11-12",
        "vendor_id[]": [str(vendor_ids["Fauji Fertilizer Company"]), str(vendor_ids["Ali Akbar Traders"])],
        "amount[]": ["12000.00", "8000.00"],
        "memo[]": ["First instalment", "Part payment"],
    })
    assert r.status_code in (302, 303), ("batch", r.status_code, r.data[:400])
    print("batch payment:", r.headers["Location"])

    r = client.post("/vendors/credit-notes/new", data={
        "vendor_id": str(vendor_ids["Fauji Fertilizer Company"]),
        "credit_date": "2026-11-13",
        "label[]": ["Bags returned to the vendor"],
        "account_id[]": [str(accounts["5000"])],
        "quantity[]": ["1"],
        "rate[]": ["3500.00"],
        "total[]": ["3500.00"],
    })
    assert r.status_code in (302, 303), ("vendor credit note", r.status_code, r.data[:400])
    print("vendor credit note:", r.headers["Location"])

    # --- 8. the people who sign in --------------------------------------
    # The demo login is the company's own administrator, not the platform
    # administrator: signing in lands straight in the company's books rather
    # than in the head office that owns the platform.
    from auth.services import hash_password

    def add_member(name, email, password, role_name):
        q("""INSERT INTO users (name, email, password_hash, is_active)
             VALUES (%s, %s, %s, TRUE) ON CONFLICT (email) DO NOTHING""",
          (name, email, hash_password(password)))
        user_id = q("SELECT user_id FROM users WHERE email = %s", (email,))[0][0]
        role = q("SELECT role_id FROM roles WHERE name = %s LIMIT 1", (role_name,))
        if role:
            q("""INSERT INTO organization_memberships (organization_id, user_id, role_id)
                 VALUES (%s, %s, %s) ON CONFLICT (organization_id, user_id) DO NOTHING""",
              (org_id, user_id, role[0][0]))
        print("%s created: %s" % (role_name.lower(), email))

    add_member("Demo Admin", ADMIN_EMAIL, ADMIN_PASSWORD, "Admin")
    add_member("Read Only", VIEWER_EMAIL, VIEWER_PASSWORD, "Viewer")

    print("\nDemo company ready: %s (org %s)" % (COMPANY, org_id))
    print("  sign in as %s / %s   (company admin - lands in the company)" % (ADMIN_EMAIL, ADMIN_PASSWORD))
    print("  sign in as %s / %s  (read only)" % (VIEWER_EMAIL, VIEWER_PASSWORD))
    print("  platform admin: %s / %s (not the demo login)" % (PLATFORM_EMAIL, PLATFORM_PASSWORD))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
