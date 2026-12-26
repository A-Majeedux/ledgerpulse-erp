"""
sales/schema.py

Sales module master data, direct Sales Invoices, and line items.
Includes:
  - products: Lightweight product catalog (Name, Unit, default Revenue Account)
  - sales_tax_rates: Separate Sales Tax list (independent of WHT rates per Abdul's rule)
  - sales_invoices: Header for customer sales invoices
  - sales_invoice_lines: Line items capturing quantity, rate, discount %, sales tax, and line total
  - Account 2200: "Output Tax Payable" auto-seeded per organization
"""

UOM_CHOICES = ["Units", "Kg", "Gm", "Ltr", "ML", "Bag", "Carton", "Box"]


def _target_company(cursor):
    """The company that products and tax rates without one should belong to.

    ZYRO's own workspace ("ZYRO Head Office") is never chosen while a real
    company exists: business data does not belong there. Among real companies,
    the one with the most customers wins (that is where the trading happens),
    and the oldest company breaks a tie.
    """
    cursor.execute("""
        SELECT company.organization_id, company.name
        FROM organizations company
        ORDER BY (SELECT COUNT(*) FROM customers customer
                  WHERE customer.organization_id = company.organization_id) DESC,
                 COALESCE(company.is_zyro, FALSE) ASC,
                 company.organization_id ASC
        LIMIT 1
    """)
    return cursor.fetchone()


def attach_master_data_to_a_company(cursor):
    """Give every product and every tax rate a company, where the company was lost.

    A products table from an earlier version has no company on its rows at all
    (his own database did not even have the column). Without this, his products
    exist but no screen shows them, because every screen asks for the products
    of the company you are working in.

    How the company is found, in order:
      1. the company of the product's own default revenue account, when it has one;
      2. otherwise the company described in _target_company(), and a line is
         printed saying how many rows were attached and where, so that it is
         never done silently.

    A row that already has a company is never touched. Returns
    (products_attached, tax_rates_attached).
    """
    cursor.execute("""
        UPDATE products product
        SET organization_id = account.organization_id
        FROM chart_of_accounts account
        WHERE account.account_id = product.default_account_id
          AND product.organization_id IS NULL
    """)
    attached_products = cursor.rowcount or 0

    target = _target_company(cursor)
    if target is None:                       # a database with no company at all yet
        return attached_products, 0
    target_id, target_name = target

    cursor.execute("UPDATE products SET organization_id = %s WHERE organization_id IS NULL", (target_id,))
    guessed_products = cursor.rowcount or 0
    attached_products += guessed_products

    cursor.execute("UPDATE sales_tax_rates SET organization_id = %s WHERE organization_id IS NULL", (target_id,))
    attached_rates = cursor.rowcount or 0

    if guessed_products or attached_rates:
        print(f"[sales schema] {guessed_products} product(s) and {attached_rates} tax rate(s) had no "
              f"company; they were given to {target_name} (ID {target_id}). Nothing else about them was changed.")
    return attached_products, attached_rates


def ensure_schema(cursor):
    # -----------------------------------------------------------------
    # 1. Product Master
    # -----------------------------------------------------------------
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS products (
            product_id SERIAL PRIMARY KEY,
            organization_id INTEGER NOT NULL REFERENCES organizations(organization_id),
            name VARCHAR(150) NOT NULL,
            unit VARCHAR(20) NOT NULL DEFAULT 'Units',
            sales_price NUMERIC(15, 2) DEFAULT 0,
            on_hand NUMERIC(15, 3) DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    cursor.execute("ALTER TABLE products ADD COLUMN IF NOT EXISTS default_account_id INTEGER REFERENCES chart_of_accounts(account_id)")
    cursor.execute("ALTER TABLE products ADD COLUMN IF NOT EXISTS is_active BOOLEAN DEFAULT TRUE")
    # The landed unit cost of the last posted purchase of this product (goods +
    # its share of the LC charges). A figure kept for reference - it does not
    # change On hand or any posting.
    cursor.execute("ALTER TABLE products ADD COLUMN IF NOT EXISTS last_landed_cost NUMERIC(15, 2)")
    # When On hand falls to this figure the product says so on its card and in
    # the "running low" list. Zero (the default) means nobody is watching it.
    cursor.execute("ALTER TABLE products ADD COLUMN IF NOT EXISTS reorder_level NUMERIC(15, 3) DEFAULT 0")

    # --- Bills of materials and assembly (Round 25, WP4) -------------------
    # A product with a recipe can be built: the recipe says what one build of
    # `output_quantity` finished units needs, and an assembly order is the
    # document that consumes the parts and produces the goods. One recipe per
    # product, because two recipes for the same bag would make the assembly
    # screen a question rather than a document.
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS bom_headers (
            bom_id SERIAL PRIMARY KEY,
            organization_id INTEGER NOT NULL REFERENCES organizations(organization_id) ON DELETE CASCADE,
            product_id INTEGER NOT NULL REFERENCES products(product_id) ON DELETE CASCADE,
            name VARCHAR(150),
            output_quantity NUMERIC(15, 3) NOT NULL DEFAULT 1,
            is_active BOOLEAN DEFAULT TRUE,
            notes TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (organization_id, product_id)
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS bom_components (
            component_id SERIAL PRIMARY KEY,
            bom_id INTEGER NOT NULL REFERENCES bom_headers(bom_id) ON DELETE CASCADE,
            product_id INTEGER NOT NULL REFERENCES products(product_id) ON DELETE CASCADE,
            quantity NUMERIC(15, 3) NOT NULL,
            line_order INTEGER NOT NULL DEFAULT 0,
            UNIQUE (bom_id, product_id)
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS assembly_orders (
            assembly_order_id SERIAL PRIMARY KEY,
            organization_id INTEGER NOT NULL REFERENCES organizations(organization_id) ON DELETE CASCADE,
            reference VARCHAR(40),
            product_id INTEGER NOT NULL REFERENCES products(product_id),
            bom_id INTEGER REFERENCES bom_headers(bom_id),
            quantity NUMERIC(15, 3) NOT NULL,
            order_date DATE NOT NULL,
            status VARCHAR(20) NOT NULL DEFAULT 'Draft',
            total_cost NUMERIC(15, 2) NOT NULL DEFAULT 0,
            notes TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            posted_at TIMESTAMP,
            -- Who posted it, kept as a plain id: the Sales schema has to open on a
            -- database made before this existed, without needing the user table.
            posted_by INTEGER
        )
    """)
    # What the order consumed and what it produced, frozen as it was when it was
    # posted: the recipe can be edited afterwards without rewriting history.
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS assembly_order_lines (
            line_id SERIAL PRIMARY KEY,
            assembly_order_id INTEGER NOT NULL REFERENCES assembly_orders(assembly_order_id) ON DELETE CASCADE,
            product_id INTEGER NOT NULL REFERENCES products(product_id),
            kind VARCHAR(12) NOT NULL,
            quantity NUMERIC(15, 3) NOT NULL,
            unit_cost NUMERIC(15, 4) NOT NULL DEFAULT 0,
            value NUMERIC(15, 2) NOT NULL DEFAULT 0,
            line_order INTEGER NOT NULL DEFAULT 0
        )
    """)

    # What moved, and why. `products.on_hand` is the sum of these rows - it is
    # never a figure typed in - and every row names the document that caused it,
    # so a stock page can say where the number came from (core/stock.py).
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS stock_movements (
            stock_movement_id SERIAL PRIMARY KEY,
            organization_id INTEGER NOT NULL REFERENCES organizations(organization_id),
            product_id INTEGER NOT NULL REFERENCES products(product_id),
            movement_date DATE NOT NULL,
            quantity NUMERIC(15, 3) NOT NULL,
            unit_cost NUMERIC(15, 4) DEFAULT 0,
            value NUMERIC(15, 2) DEFAULT 0,
            source_type VARCHAR(20) NOT NULL,
            source_id INTEGER,
            reference VARCHAR(120),
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    # A company that goes, and a product that goes, take their stock history with
    # them: it is their own paper and nothing else refers to it.
    for constraint, target in (
        ("stock_movements_product_id_fkey",
         "FOREIGN KEY (product_id) REFERENCES products(product_id) ON DELETE CASCADE"),
        ("stock_movements_organization_id_fkey",
         "FOREIGN KEY (organization_id) REFERENCES organizations(organization_id) ON DELETE CASCADE"),
    ):
        cursor.execute("ALTER TABLE stock_movements DROP CONSTRAINT IF EXISTS " + constraint)
        cursor.execute("ALTER TABLE stock_movements ADD CONSTRAINT " + constraint + " " + target)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_stock_movements_product "
                   "ON stock_movements (organization_id, product_id)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_stock_movements_source "
                   "ON stock_movements (organization_id, source_type, source_id)")
    # A products table left over from an earlier version may be missing even
    # the columns written above - CREATE TABLE IF NOT EXISTS never touches a
    # table that already exists, which is how his own products table ended up
    # with no company on it and the invoice screen refused to open. Every line
    # below is a no-op on a table that already has the column.
    cursor.execute("ALTER TABLE products ADD COLUMN IF NOT EXISTS organization_id INTEGER REFERENCES organizations(organization_id)")
    cursor.execute("ALTER TABLE products ADD COLUMN IF NOT EXISTS name VARCHAR(150) NOT NULL DEFAULT ''")
    cursor.execute("ALTER TABLE products ADD COLUMN IF NOT EXISTS unit VARCHAR(20) NOT NULL DEFAULT 'Units'")
    cursor.execute("ALTER TABLE products ADD COLUMN IF NOT EXISTS created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP")
    # The two figures his own products screen shows on every card: the price
    # the product sells at, and how much of it is on hand. They are his to
    # keep on the product itself until a stock ledger exists; nothing else
    # reads them, so an untouched product behaves exactly as before.
    cursor.execute("ALTER TABLE products ADD COLUMN IF NOT EXISTS sales_price NUMERIC(15, 2) DEFAULT 0")
    cursor.execute("ALTER TABLE products ADD COLUMN IF NOT EXISTS on_hand NUMERIC(15, 3) DEFAULT 0")

    # -----------------------------------------------------------------
    # 2. Sales Tax Rates Master (separate from WHT tax_rates)
    # -----------------------------------------------------------------
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS sales_tax_rates (
            sales_tax_rate_id SERIAL PRIMARY KEY,
            organization_id INTEGER NOT NULL REFERENCES organizations(organization_id),
            label VARCHAR(100) NOT NULL,
            rate_percent NUMERIC(5, 2) NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    cursor.execute("ALTER TABLE sales_tax_rates ADD COLUMN IF NOT EXISTS is_active BOOLEAN DEFAULT TRUE")
    # The same defensive columns as products, for the same reason.
    cursor.execute("ALTER TABLE sales_tax_rates ADD COLUMN IF NOT EXISTS organization_id INTEGER REFERENCES organizations(organization_id)")
    cursor.execute("ALTER TABLE sales_tax_rates ADD COLUMN IF NOT EXISTS label VARCHAR(100) NOT NULL DEFAULT ''")
    cursor.execute("ALTER TABLE sales_tax_rates ADD COLUMN IF NOT EXISTS rate_percent NUMERIC(5, 2) NOT NULL DEFAULT 0")
    cursor.execute("ALTER TABLE sales_tax_rates ADD COLUMN IF NOT EXISTS created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP")

    attach_master_data_to_a_company(cursor)

    # Seed common Pakistan Sales Tax rates if empty
    cursor.execute("SELECT DISTINCT organization_id FROM organizations")
    for (org_id,) in cursor.fetchall():
        cursor.execute("SELECT COUNT(*) FROM sales_tax_rates WHERE organization_id = %s", (org_id,))
        if cursor.fetchone()[0] == 0:
            for label, rate in [
                ("Sales Tax 18%", 18.0),
                ("Sales Tax 15%", 15.0),
                ("Reduced Rate 10%", 10.0),
                ("Zero Rated 0%", 0.0),
                ("Exempt", 0.0),
            ]:
                cursor.execute("""
                    INSERT INTO sales_tax_rates (organization_id, label, rate_percent)
                    VALUES (%s, %s, %s)
                """, (org_id, label, rate))

    # -----------------------------------------------------------------
    # 3. Sales Invoices
    # -----------------------------------------------------------------
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS sales_invoices (
            sales_invoice_id SERIAL PRIMARY KEY,
            organization_id INTEGER NOT NULL REFERENCES organizations(organization_id),
            customer_id INTEGER NOT NULL REFERENCES customers(customer_id),
            invoice_date DATE NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    cursor.execute("ALTER TABLE sales_invoices ADD COLUMN IF NOT EXISTS due_date DATE")
    cursor.execute("ALTER TABLE sales_invoices ADD COLUMN IF NOT EXISTS payment_terms VARCHAR(50)")
    cursor.execute("ALTER TABLE sales_invoices ADD COLUMN IF NOT EXISTS journal_name VARCHAR(100) DEFAULT 'Customer Invoices'")
    cursor.execute("ALTER TABLE sales_invoices ADD COLUMN IF NOT EXISTS status VARCHAR(20) NOT NULL DEFAULT 'Draft'")
    cursor.execute("ALTER TABLE sales_invoices ADD COLUMN IF NOT EXISTS journal_header_id INTEGER REFERENCES journal_headers(journal_header_id)")
    # --- the printed number of the invoice (sales/services.py) -------------
    # His own screen numbers invoices INV/2026/01749; ZYRO does the same. A
    # number is given when the invoice is saved and never changes after that.
    cursor.execute("ALTER TABLE sales_invoices ADD COLUMN IF NOT EXISTS invoice_no VARCHAR(30)")
    # The two boxes his invoice screen has and ZYRO had no place for.
    cursor.execute("ALTER TABLE sales_invoices ADD COLUMN IF NOT EXISTS lc_reference VARCHAR(100)")
    cursor.execute("ALTER TABLE sales_invoices ADD COLUMN IF NOT EXISTS delivery_date DATE")
    # What the invoice still owes, and how much of it the customer receipts
    # have been applied to (customers/services.py). Kept on the invoice so a
    # list can show what is left without adding up every allocation.
    cursor.execute("ALTER TABLE sales_invoices ADD COLUMN IF NOT EXISTS amount_due NUMERIC(15, 2)")
    cursor.execute("ALTER TABLE sales_invoices ADD COLUMN IF NOT EXISTS paid_amount NUMERIC(15, 2) DEFAULT 0")

    # Retention (Round 25, WP5): a customer holding part of an invoice until they
    # accept the goods. `retention_amount` is what the percentage comes to on the
    # document's total; `retention_held` is what is *still* held - it is what the
    # release puts back, and the only figure the due/ageing figures subtract.
    cursor.execute("ALTER TABLE sales_invoices ADD COLUMN IF NOT EXISTS retention_percent NUMERIC(6, 3) DEFAULT 0")
    cursor.execute("ALTER TABLE sales_invoices ADD COLUMN IF NOT EXISTS retention_amount NUMERIC(15, 2) DEFAULT 0")
    cursor.execute("ALTER TABLE sales_invoices ADD COLUMN IF NOT EXISTS retention_held NUMERIC(15, 2) DEFAULT 0")
    cursor.execute("ALTER TABLE sales_invoices ADD COLUMN IF NOT EXISTS retention_released_at TIMESTAMP")
    cursor.execute("ALTER TABLE sales_invoices ADD COLUMN IF NOT EXISTS retention_released_by INTEGER")
    cursor.execute("ALTER TABLE sales_invoices ADD COLUMN IF NOT EXISTS retention_release_header_id INTEGER "
                   "REFERENCES journal_headers(journal_header_id)")
    # Two invoices of one company can never carry the same number. Invoices
    # made before numbering existed have none yet, and many "none"s are fine.
    cursor.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS sales_invoices_number_per_organization
        ON sales_invoices (organization_id, invoice_no)
        WHERE invoice_no IS NOT NULL
    """)

    # Which invoices a receipt knocked off (customers/services.py). The same
    # idea as vendor_payment_allocations on the purchase side: one receipt may
    # settle several invoices, one invoice may be settled by several receipts,
    # and what is left on each invoice is then a real figure rather than a
    # guess. Nothing is posted from here - the receipt's own journal entry has
    # already credited Trade Receivables with the whole amount.
    #
    # It lives in this file rather than customers/schema.py because it points
    # at both sales_invoices and customer_receipts, and this file runs after
    # both of them exist (app.py creates the schemas in dependency order).
    # Both tables it points at must already exist: this file is also run on
    # its own, against a database that has only the sales tables in it.
    cursor.execute("""
        SELECT to_regclass('public.customer_receipts') IS NOT NULL
           AND to_regclass('public.sales_invoices') IS NOT NULL
    """)
    if cursor.fetchone()[0]:
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS customer_receipt_allocations (
                allocation_id SERIAL PRIMARY KEY,
                customer_receipt_id INTEGER NOT NULL REFERENCES customer_receipts(customer_receipt_id) ON DELETE CASCADE,
                sales_invoice_id INTEGER NOT NULL REFERENCES sales_invoices(sales_invoice_id) ON DELETE CASCADE,
                allocated_amount NUMERIC(14, 2) NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS customer_receipt_allocations_invoice
            ON customer_receipt_allocations (sales_invoice_id)
        """)

    # -----------------------------------------------------------------
    # 4. Sales Invoice Lines
    # -----------------------------------------------------------------
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS sales_invoice_lines (
            sales_invoice_line_id SERIAL PRIMARY KEY,
            sales_invoice_id INTEGER NOT NULL REFERENCES sales_invoices(sales_invoice_id),
            line_order INTEGER NOT NULL DEFAULT 0
        )
    """)
    cursor.execute("ALTER TABLE sales_invoice_lines ADD COLUMN IF NOT EXISTS product_id INTEGER REFERENCES products(product_id)")
    cursor.execute("ALTER TABLE sales_invoice_lines ADD COLUMN IF NOT EXISTS label VARCHAR(255)")
    cursor.execute("ALTER TABLE sales_invoice_lines ADD COLUMN IF NOT EXISTS account_id INTEGER REFERENCES chart_of_accounts(account_id)")
    cursor.execute("ALTER TABLE sales_invoice_lines ADD COLUMN IF NOT EXISTS unit VARCHAR(20) DEFAULT 'Units'")
    cursor.execute("ALTER TABLE sales_invoice_lines ADD COLUMN IF NOT EXISTS quantity NUMERIC(14, 2) DEFAULT 1")
    cursor.execute("ALTER TABLE sales_invoice_lines ADD COLUMN IF NOT EXISTS rate NUMERIC(14, 2) DEFAULT 0")
    cursor.execute("ALTER TABLE sales_invoice_lines ADD COLUMN IF NOT EXISTS discount_percent NUMERIC(5, 2) DEFAULT 0")
    cursor.execute("ALTER TABLE sales_invoice_lines ADD COLUMN IF NOT EXISTS discount_amount NUMERIC(14, 2) DEFAULT 0")
    cursor.execute("ALTER TABLE sales_invoice_lines ADD COLUMN IF NOT EXISTS sales_tax_rate_id INTEGER REFERENCES sales_tax_rates(sales_tax_rate_id)")
    cursor.execute("ALTER TABLE sales_invoice_lines ADD COLUMN IF NOT EXISTS tax_amount NUMERIC(14, 2) DEFAULT 0")
    cursor.execute("ALTER TABLE sales_invoice_lines ADD COLUMN IF NOT EXISTS total NUMERIC(14, 2) NOT NULL DEFAULT 0")

    # A number for the invoices made before numbering existed - once, oldest
    # first, per company per year (sales/services.py).
    from sales.services import number_missing_invoices
    number_missing_invoices(cursor)

    # -----------------------------------------------------------------
    # 5. Output Tax Payable Account
    # -----------------------------------------------------------------
    cursor.execute("SELECT DISTINCT organization_id FROM organizations")
    for (org_id,) in cursor.fetchall():
        cursor.execute(
            "SELECT 1 FROM chart_of_accounts WHERE organization_id = %s AND code = %s",
            (org_id, "2200")
        )
        if cursor.fetchone() is None:
            cursor.execute("""
                INSERT INTO chart_of_accounts
                    (organization_id, code, name, account_type, allow_reconciliation)
                VALUES (%s, '2200', 'Output Tax Payable', 'Liability', FALSE)
            """, (org_id,))

    # -----------------------------------------------------------------
    # 6. Customer Credit Notes (sales returns and adjustments)
    #
    # What a vendor bill has had all along, on the other side: the customer sends
    # goods back, or is given an allowance, and the company owes him less. It is
    # a document of its own - numbered, posted, reset - not a negative invoice,
    # because it has to be shown to the customer and argued over separately.
    # -----------------------------------------------------------------
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS customer_credit_notes (
            customer_credit_note_id SERIAL PRIMARY KEY,
            organization_id INTEGER NOT NULL REFERENCES organizations(organization_id) ON DELETE CASCADE,
            customer_id INTEGER NOT NULL REFERENCES customers(customer_id) ON DELETE CASCADE,
            credit_note_no VARCHAR(40),
            note_date DATE NOT NULL,
            accounting_date DATE,
            reason VARCHAR(30) NOT NULL DEFAULT 'Return',
            sales_invoice_id INTEGER REFERENCES sales_invoices(sales_invoice_id) ON DELETE SET NULL,
            journal_name VARCHAR(60) DEFAULT 'Customer Credit Notes',
            status VARCHAR(12) NOT NULL DEFAULT 'Draft',
            subtotal NUMERIC(15, 2) NOT NULL DEFAULT 0,
            tax_total NUMERIC(15, 2) NOT NULL DEFAULT 0,
            total NUMERIC(15, 2) NOT NULL DEFAULT 0,
            restock BOOLEAN NOT NULL DEFAULT TRUE,
            journal_header_id INTEGER REFERENCES journal_headers(journal_header_id) ON DELETE SET NULL,
            notes TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS customer_credit_note_lines (
            customer_credit_note_line_id SERIAL PRIMARY KEY,
            customer_credit_note_id INTEGER NOT NULL
                REFERENCES customer_credit_notes(customer_credit_note_id) ON DELETE CASCADE,
            product_id INTEGER REFERENCES products(product_id) ON DELETE SET NULL,
            account_id INTEGER REFERENCES chart_of_accounts(account_id) ON DELETE SET NULL,
            label VARCHAR(255),
            unit VARCHAR(20) DEFAULT 'Units',
            quantity NUMERIC(14, 3) NOT NULL DEFAULT 0,
            rate NUMERIC(14, 4) NOT NULL DEFAULT 0,
            sales_tax_rate_id INTEGER REFERENCES sales_tax_rates(sales_tax_rate_id) ON DELETE SET NULL,
            tax_amount NUMERIC(15, 2) NOT NULL DEFAULT 0,
            total NUMERIC(15, 2) NOT NULL DEFAULT 0,
            unit_cost NUMERIC(15, 4) NOT NULL DEFAULT 0,
            line_order INTEGER NOT NULL DEFAULT 0
        )
    """)
