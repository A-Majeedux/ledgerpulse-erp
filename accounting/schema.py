"""
accounting/schema.py

The foundation every other segment posts into: the Chart of Accounts, and
Journal Entries (headers + lines) as the single source of truth for every
financial transaction in the system - whether created directly here or
generated behind the scenes by Sales, Vendors, Assets, etc. once those
segments exist.
"""

ACCOUNT_TYPES = ["Asset", "Liability", "Equity", "Revenue", "Expense"]


#: The accounts a company can record something against on its first day: cash,
#: the bank, its debtors and creditors, its capital, its sales, its cost of
#: goods and its expenses. A company may add, rename or remove any of them.
STARTER_ACCOUNTS = [
    ("1000", "Cash in Hand", "Asset"),
    ("1010", "Bank Account", "Asset"),
    ("1100", "Trade Receivables", "Asset"),
    ("2000", "Trade Creditors", "Liability"),
    ("3000", "Owner's Equity", "Equity"),
    ("3100", "Retained Earnings", "Equity"),
    ("4000", "Sales Revenue", "Revenue"),
    ("5000", "Cost of Goods Sold", "Expense"),
    ("6000", "General Expenses", "Expense"),
]


def seed_default_accounts(cursor, organization_id):
    """Give one company its starter chart, unless it already has accounts.

    Called when the company is created, and again at every start for companies
    made before this existed - so no organization is ever left with books it
    cannot post to.
    """
    cursor.execute(
        "SELECT COUNT(*) FROM chart_of_accounts WHERE organization_id = %s",
        (organization_id,)
    )
    if cursor.fetchone()[0]:
        return
    for code, name, account_type in STARTER_ACCOUNTS:
        reconcilable = name in ("Trade Receivables", "Trade Creditors")
        cursor.execute("""
            INSERT INTO chart_of_accounts
                (organization_id, code, name, account_type, allow_reconciliation)
            VALUES (%s, %s, %s, %s, %s)
        """, (organization_id, code, name, account_type, reconcilable))


def ensure_schema(cursor):
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS chart_of_accounts (
            account_id SERIAL PRIMARY KEY,
            organization_id INTEGER NOT NULL REFERENCES organizations(organization_id),
            code VARCHAR(20) NOT NULL,
            name VARCHAR(150) NOT NULL,
            account_type VARCHAR(20) NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (organization_id, code)
        )
    """)
    cursor.execute("ALTER TABLE chart_of_accounts ADD COLUMN IF NOT EXISTS allow_reconciliation BOOLEAN DEFAULT FALSE")
    cursor.execute("ALTER TABLE chart_of_accounts ADD COLUMN IF NOT EXISTS tags VARCHAR(255)")
    cursor.execute("ALTER TABLE chart_of_accounts ADD COLUMN IF NOT EXISTS is_active BOOLEAN DEFAULT TRUE")

    # --- Fixed assets (Round 25, WP3) -------------------------------------
    # An asset is an account that carries its own depreciation rule. Land is an
    # asset with `depreciable` false, which is the whole reason the rule cannot
    # sit on the company: two assets bought the same day are not the same bet.
    cursor.execute("ALTER TABLE chart_of_accounts ADD COLUMN IF NOT EXISTS is_fixed_asset BOOLEAN DEFAULT FALSE")
    cursor.execute("ALTER TABLE chart_of_accounts ADD COLUMN IF NOT EXISTS depreciable BOOLEAN DEFAULT TRUE")
    cursor.execute("ALTER TABLE chart_of_accounts ADD COLUMN IF NOT EXISTS depreciation_method VARCHAR(30)")
    cursor.execute("ALTER TABLE chart_of_accounts ADD COLUMN IF NOT EXISTS depreciation_life_years NUMERIC(6, 2)")
    cursor.execute("ALTER TABLE chart_of_accounts ADD COLUMN IF NOT EXISTS depreciation_rate NUMERIC(6, 3)")
    cursor.execute("ALTER TABLE chart_of_accounts ADD COLUMN IF NOT EXISTS depreciation_total_units NUMERIC(14, 2)")
    cursor.execute("ALTER TABLE chart_of_accounts ADD COLUMN IF NOT EXISTS depreciation_units_used NUMERIC(14, 2) DEFAULT 0")
    cursor.execute("ALTER TABLE chart_of_accounts ADD COLUMN IF NOT EXISTS residual_value NUMERIC(14, 2) DEFAULT 0")
    cursor.execute("ALTER TABLE chart_of_accounts ADD COLUMN IF NOT EXISTS depreciation_start_date DATE")
    cursor.execute("ALTER TABLE chart_of_accounts ADD COLUMN IF NOT EXISTS depreciation_expense_account_id INTEGER "
                   "REFERENCES chart_of_accounts(account_id)")
    cursor.execute("ALTER TABLE chart_of_accounts ADD COLUMN IF NOT EXISTS accumulated_depreciation_account_id "
                   "INTEGER REFERENCES chart_of_accounts(account_id)")
    cursor.execute("ALTER TABLE chart_of_accounts ADD COLUMN IF NOT EXISTS opening_cost NUMERIC(14, 2) DEFAULT 0")
    cursor.execute("ALTER TABLE chart_of_accounts ADD COLUMN IF NOT EXISTS opening_accumulated NUMERIC(14, 2) DEFAULT 0")
    cursor.execute("ALTER TABLE chart_of_accounts ADD COLUMN IF NOT EXISTS opening_date DATE")

    # One depreciation run a month, decided together then posted together: the
    # owner's rule that the month is the unit of charge.
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS depreciation_runs (
            run_id SERIAL PRIMARY KEY,
            organization_id INTEGER NOT NULL REFERENCES organizations(organization_id) ON DELETE CASCADE,
            period_start DATE NOT NULL,
            period_end DATE NOT NULL,
            status VARCHAR(20) NOT NULL DEFAULT 'Draft',
            journal_header_id INTEGER REFERENCES journal_headers(journal_header_id),
            expense_account_id INTEGER REFERENCES chart_of_accounts(account_id),
            total NUMERIC(14, 2) NOT NULL DEFAULT 0,
            note TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            posted_at TIMESTAMP,
            posted_by INTEGER REFERENCES users(user_id)
        )
    """)
    cursor.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_depreciation_run_month "
                   "ON depreciation_runs (organization_id, period_start)")
    # What each asset was charged, kept on the run so its voucher can be read
    # years later without replaying the books.
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS depreciation_run_lines (
            line_id SERIAL PRIMARY KEY,
            run_id INTEGER NOT NULL REFERENCES depreciation_runs(run_id) ON DELETE CASCADE,
            account_id INTEGER NOT NULL REFERENCES chart_of_accounts(account_id),
            accumulated_account_id INTEGER REFERENCES chart_of_accounts(account_id),
            expense_account_id INTEGER REFERENCES chart_of_accounts(account_id),
            method VARCHAR(30),
            units NUMERIC(14, 2) DEFAULT 0,
            opening_book_value NUMERIC(14, 2) NOT NULL DEFAULT 0,
            charge NUMERIC(14, 2) NOT NULL DEFAULT 0,
            accumulated_after NUMERIC(14, 2) NOT NULL DEFAULT 0,
            closing_book_value NUMERIC(14, 2) NOT NULL DEFAULT 0
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS journal_headers (
            journal_header_id SERIAL PRIMARY KEY,
            organization_id INTEGER NOT NULL REFERENCES organizations(organization_id),
            accounting_date DATE NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    cursor.execute("ALTER TABLE journal_headers ADD COLUMN IF NOT EXISTS reference VARCHAR(100)")
    cursor.execute("ALTER TABLE journal_headers ADD COLUMN IF NOT EXISTS journal_name VARCHAR(100) DEFAULT 'Miscellaneous Operations'")
    cursor.execute("ALTER TABLE journal_headers ADD COLUMN IF NOT EXISTS status VARCHAR(20) NOT NULL DEFAULT 'Draft'")
    cursor.execute("ALTER TABLE journal_headers ADD COLUMN IF NOT EXISTS source_type VARCHAR(50) DEFAULT 'Manual'")
    cursor.execute("ALTER TABLE journal_headers ADD COLUMN IF NOT EXISTS source_id INTEGER")
    cursor.execute("ALTER TABLE journal_headers ADD COLUMN IF NOT EXISTS posted_at TIMESTAMP")

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS journal_lines (
            journal_line_id SERIAL PRIMARY KEY,
            journal_header_id INTEGER NOT NULL REFERENCES journal_headers(journal_header_id),
            account_id INTEGER NOT NULL REFERENCES chart_of_accounts(account_id),
            debit NUMERIC(14, 2) NOT NULL DEFAULT 0,
            credit NUMERIC(14, 2) NOT NULL DEFAULT 0
        )
    """)
    cursor.execute("ALTER TABLE journal_lines ADD COLUMN IF NOT EXISTS partner_name VARCHAR(150)")
    cursor.execute("ALTER TABLE journal_lines ADD COLUMN IF NOT EXISTS label VARCHAR(255)")
    cursor.execute("ALTER TABLE journal_lines ADD COLUMN IF NOT EXISTS line_order INTEGER NOT NULL DEFAULT 0")

    # A blank Chart of Accounts is useless, so seed a minimal starter set
    # per organization the first time - just enough to record something.
    # This never overwrites accounts a user already created/edited.
    cursor.execute("SELECT DISTINCT organization_id FROM organizations")
    for (org_id,) in cursor.fetchall():
        seed_default_accounts(cursor, org_id)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS bank_transfers (
            bank_transfer_id SERIAL PRIMARY KEY,
            organization_id INTEGER NOT NULL REFERENCES organizations(organization_id) ON DELETE CASCADE,
            transfer_date DATE NOT NULL,
            currency VARCHAR(10) DEFAULT 'PKR',
            amount NUMERIC(14, 2) NOT NULL,
            source_account_id INTEGER NOT NULL REFERENCES chart_of_accounts(account_id),
            destination_account_id INTEGER NOT NULL REFERENCES chart_of_accounts(account_id),
            memo TEXT,
            journal_header_id INTEGER REFERENCES journal_headers(journal_header_id),
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS user_dashboard_preferences (
            user_id INTEGER REFERENCES users(user_id) ON DELETE CASCADE,
            organization_id INTEGER REFERENCES organizations(organization_id) ON DELETE CASCADE,
            layout_data TEXT,
            PRIMARY KEY (user_id, organization_id)
        )
    """)
