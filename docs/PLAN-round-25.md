# Round 25 — the working criteria

*The agreement for the round. Your five answers of 14 Nov are folded in below, and WP1 is built.*

The brief: close every gap on the status list **except LC / landed cost**, including a depreciation
module of its own where **each asset carries its own method and rate, set when the asset is opened**,
and land is never depreciated.

This document is the contract for that work. Each work package states what changes, what the person
using it will see, and what has to be true before it is called done. Anything not written here is
not in the round.

---

## 0. The rules that hold for every package

These are not negotiable inside a package; they are how the system already behaves and they must
still be true at the end.

1. **Role-gated.** Every new button and every new route carries `@require_permission(...)` and the
   template hides what the person may not do. A reader gets **403**, not a hidden page.
2. **Every transaction can go back.** Draft → Posted → Reset to draft, on every document, for anyone
   with the post right. Reset undoes what posting did, and says so in one sentence before doing it.
3. **The diary.** Every state change writes an `audit.note`, so the Activity card is never blank and
   the "Posted by" column has an answer.
4. **One money format.** `|money` (`1,234.56`). Data attributes stay bare for JavaScript.
5. **One shape.** Documents wear the card layout: party card, document card, lines with totals under
   them, rail carrying the money and the actions. `_EveryDocument` must keep passing, and every new
   screen joins that list.
6. **No data loss.** Schema changes are additive (`CREATE TABLE IF NOT EXISTS`, `ALTER TABLE ADD
   COLUMN`). Existing rows are migrated forward with a sensible default, and the migration is
   idempotent.
7. **Prove it.** Each package lands with tests (unit + page-level), a live check against the demo
   company (HTTP codes and the rendered facts, since there is no browser here), a `PROJECT.md`
   section, and its own commit.
8. **One module at a time**, in the order below, so a failure in one does not hide another.

---

## WP1 — Draft → Post for customer receipts  ✅ **built**

**Why.** A receipt hit the ledger the moment it was saved. A typo became accounting.

**Schema.** `customer_receipts` gains `status` (`Draft` default), `posted_at`, `posted_by`.
Existing rows are migrated to `Posted` with their existing entry, so nothing already in the books
changes state or value.

**Behaviour.**
- Saving creates the journal entry as **Draft** and records the allocations, but **moves no invoice
  balance and no customer balance**.
- **Post** posts the journal and applies the allocations; invoice paid/outstanding figures and the
  journal move together in one transaction.
- **Reset to draft** takes its own matches off (the invoices it settled owe what they owed again, and
  their paid/outstanding figures are rewritten), puts the entry back to draft, and **keeps the plan**,
  so posting it again settles the same invoices.
- **Delete** is offered only while the receipt is a draft; a posted receipt must be reset first, and
  the route refuses it as well as the menu hiding it.
- The voucher number is still given at save and never changes.
- The plan is **checked as the draft is saved**, by the same rules posting uses, so a draft can never
  carry a match that posting would refuse.

**What the person sees.** The receipt screen shows a Draft/Posted pill and says nothing has moved; a
draft's page shows *"Invoices this draft will settle"* as a plan, and once posted the same card shows
the real matches. The gear menu — the one place every document's actions come from
(`core/docmenu.py`) — offers *Post this receipt* while it is a draft, *Reset to draft* once it is
posted, and *Delete this draft* only while it is a draft. The register gains a **Status** column and a
Draft/Posted filter, the customer card marks a draft beside its other receipts, and a draft voucher
prints with **DRAFT — NOT POSTED** across it. The customer's outstanding does not move until posting.

**Done when.** Tests prove: a draft receipt leaves the invoice untouched; posting moves it; reset
reverses it exactly; deleting a draft removes it; a posted receipt cannot be deleted; the viewer sees
no Post/Reset and gets 403 on the routes; an audit row is written for each transition.

---

## WP2 — Draft → Post for vendor payments  ✅ **built**

**Why.** `vendor_payments.status` exists, defaults to `Draft`, and is written straight to `Paid` on
save: the column is decoration, and the same typo problem applies to money going out.

**Schema.** Nothing new except `posted_at` / `posted_by` for symmetry.

**Behaviour.** Exactly WP1, mirrored: save as Draft (journal draft, allocations recorded but not
applied), Post posts and allocates, Reset reverses, Delete only while draft. The cheque-number
uniqueness check runs **at post**, so a draft that is never used cannot block a cheque number.

**Done when.** The mirrored tests of WP1 pass, plus: a bill is only marked paid after the payment is
posted; resetting a payment puts the bill back to what it owed.

---

## WP3 — The depreciation module *(the one you specified)*  ✅ **built**

### The idea

An asset is an **account in the Chart of Accounts**, and it carries its own depreciation rule from the
moment it is opened. Two lathes bought in the same year may be depreciated over 10 and 15 years; land
is never depreciated at all. One rate for the whole company is exactly what this must not be.

### What an asset account carries (new columns on `chart_of_accounts`)

| Field | Meaning | Default |
|---|---|---|
| `is_fixed_asset` | “This account is an asset we depreciate” — turns the block on in the form | off |
| `depreciable` | off for **land** (and anything else that does not wear out) | on |
| `depreciation_method` | `None` · `Straight line` · `Reducing balance` · `Units of production` | straight line |
| `depreciation_life_years` | life, if the rule is expressed in years | — |
| `depreciation_rate` | annual %, if the rule is expressed as a rate | derived from life |
| `depreciation_total_units` | expected output over the asset's life (units of production only) — bags, tons, kilometres, hours | — |
| `depreciation_units_used` | output booked so far, kept by the run | 0 |
| `residual_value` | scrap value the book value must not go below | 0.00 |
| `depreciation_start_date` | when the clock starts | the asset's first cost date |
| `depreciation_expense_account_id` | where the charge goes | company default `Depreciation Expense` (`59xx`, created on first use) |
| `accumulated_depreciation_account_id` | the contra-asset it builds up in | created per asset as `<code>-AD` |

**Units of production needs a number each run.** The preview asks for this period's output per
asset (pre-filled with last period's, or 0), and 0 means nothing is charged — an idle machine is not a
cost of this month.

**Land, explicitly.** The form offers *Land — never depreciated* as a one-click setting: it sets
`depreciable = false`, forces the method to `None`, and the asset register shows it with “Not
depreciated” instead of a monthly charge. It cannot be given a run by accident, and a test says so.

**Opening an asset directly (not only through a bill).** The account form takes an optional opening
**cost**, **opening date** and **accumulated to date**, so assets brought forward when the company
starts using the system are depreciated sensibly from the right book value instead of from zero.

### The arithmetic (one place, `accounting/depreciation.py`)

- cost = everything debited to the asset account (posted) − anything credited (disposals)
- accumulated = everything already charged against it
- book value = cost − accumulated
- **Straight line**: charge for a month = (cost − residual) ÷ life in months (or (cost − residual) ×
  rate ÷ 12). **Reducing balance**: charge = book value × rate ÷ 12. **Units of production**: charge =
  (cost − residual) × units this period ÷ total expected units — the machine that ran 4,000 of its
  100,000 bags this month is charged for 4,000, not for the calendar. All three are capped so that
  accumulated never exceeds cost − residual, and a fully depreciated asset charges 0.
- Month of acquisition: **pro-rated by days** (1–15 counts half a month is *not* used; it is days in
  service ÷ days in the month), so a machine bought on the 28th is not charged a full month.

### Runs

- `depreciation_runs` (period `2026-11`, start, end, status Draft/Posted, journal, total, who/when)
  and `depreciation_run_lines` (per asset: opening book value, charge, accumulated after, closing
  book value).
- **Preview before posting.** “Run depreciation for November 2026” first *shows* the schedule — every
  asset, its charge, its closing book value — and only then offers *Post*. Nothing is written to the
  ledger until the schedule has been looked at.
- Posting writes **one balanced journal**: Dr Depreciation Expense per asset, Cr Accumulated
  Depreciation per asset, each line labelled with the asset's name.
- One run per month per company (refused with a clear message otherwise). A posted run can be
  **reset to draft**, which reverses the journal and the accumulated figures with it.
- An asset whose start date is after the period, or which is land, or already at residual, simply
  does not appear in the run (the preview lists it as “nothing to charge, and why”).

### Screens

- **Chart of accounts → New/Edit account**: when the type is *Asset*, a “Fixed asset and
  depreciation” block appears with the fields above and the Land shortcut.
- **Assets register** `/accounting/assets`: every fixed asset with cost, accumulated, book value,
  method, rate/life and this month's charge; land shown as not depreciated.
- **Asset page** `/accounting/assets/<id>`: what it cost, what has been charged against it, every run
  that touched it, and its journal entries.
- **Depreciation runs** `/accounting/depreciation`: the list of runs and the preview/post screen;
  each run opens as a document in the standard shape (schedule card + rail with the total and the
  actions).

**Done when.** Tests prove: straight line and reducing balance produce the exact expected charges
over a mocked series of months; five years of straight line never passes cost − residual; land is
never charged and cannot be run; a mid-month purchase is pro-rated; one run per month; posting
balances and reset reverses; the register's book value equals cost − what the ledger holds; viewer
gets 403. Live: run a month on the demo company, post it, see the journal.

---

## WP4 — Tax-inclusive prices

**Why.** In the market, the price on the paper is often the price *with* tax. Today the system always
adds the rate on top, so a 1,180 bag at 18% is recorded as 1,392.40.

**Behaviour (your answer: whole document, not per line).** The document carries one switch,
**“Prices include tax”**. When it is on, every line's typed total is split: base = total ÷ (1 + rate),
tax = total − base, and the line total stays exactly what was typed. The document total, the tax
breakdown by rate, the journal (revenue at the base) and the print all follow the split. The switch is
remembered on the document, inherited by credit notes, and shown on the print so the paper says which
way the price was written. It is one answer per document — a mixed document is not offered, which also
removes the "which lines were inclusive?" question at audit time.

**Done when.** 1,180.00 incl. 18% gives base 1,000.00 + tax 180.00; the GL posts 1,000 revenue and
180 tax; the total stays 1,180.00; prints say the prices include tax; the switch survives reset to
draft and is copied by a credit note.

---

## WP5 — Retention and advance payments

**Retention (money held back by the customer / by us).**
- A sales invoice or vendor bill can carry a **retention percentage** (and shows the amount).
- Posting puts the retained part into **Retention Receivable (1170)** on the sales side and
  **Retention Payable (2150)** on the purchase side; what the customer owes is net of it, and the
  ageing follows what is actually due.
- The rail shows “Retention held 10% — 12,000.00” with a **Release retention** action, which writes
  the entry that moves it back into the receivable/payable and records who released it.

**Advances.**
- A receipt (money in) or payment (money out) can be marked **as an advance** — deliberately not
  matched to anything yet.
- Party cards show **Advance available**; the “match a receipt” picker on an invoice and the “pay
  which bills” picker on a bill both offer advances first.
- Ageing and statements show advances in their own line, not as overdue debt.

**Done when.** A 10% retention on a 120,000 invoice posts 12,000 to 1170 and leaves 108,000 due;
releasing it moves it back and the customer's balance returns to 120,000; an advance receipt appears
on the customer card and settles a later invoice without being counted twice.

---

## WP6 — The screens still outside the shape

- **Customer card** and **vendor card**: rebuilt as the same two-column document — an identity/tax
  card, a money rail (outstanding, overdue, advance available, credit limit), and tabs for the
  documents, the ledger and the notes.
- **Bank transfers**: a detail page (today a transfer writes a journal you can never open), in the
  same shape, with its journal link and a reset/delete while it is still a draft.
- **New/edit forms**: one header for all of them (new receipt, payment, batch payment, both credit
  notes, product, vendor — the ones that still start with a bare card).
- **The rest of the list**: product stock, own-cheques report, bank transfers list, and the admin
  screens (clients, users, plans, roles) get the page header and the money filter.
- **A test that keeps it that way**: every template under `templates/` carries a page header and
  routes its money through `|money` (with the print templates and the JS-bearing data attributes
  listed as the exceptions, by name).

**Done when.** That test passes for every screen, and a walk of 20+ URLs on the demo answers 200.

---

## WP7 — Housekeeping

- The four stray scripts at the repo root (`test_auth.py`, `test_integration.py`,
  `test_intelligence.py`, `test_money.py`) move under `tests/legacy/` so nobody mistakes them for the
  suite.
- A **schema log**: `ensure_all_schemas` records each schema step it applied in a `schema_migrations`
  table (name, applied at). It is a record, not a rollback engine — but it means the next person can
  see what has run on a database.

---

## What is *not* in this round

- **LC / landed cost** — excluded by your instruction. The import bill form stays as it is.
- **A headless browser.** There is none in this sandbox, so visual checks remain “render the page,
  read the HTML, check the facts”. If a screen *looks* wrong, tell me and I will fix it blind but
  precisely.
- **Multi-currency, e-invoicing / FBR integration, payroll, bank reconciliation** — never raised, so
  not assumed.

---

## Order and reporting

WP1 → WP2 → WP3 → WP4 → WP5 → WP6 → WP7. Each is committed on its own with its tests and its
`PROJECT.md` section; if something turns out to be larger than described here, I will say so before
building it rather than quietly widening the round. At the end: the whole suite green, a walk of the
demo, and one accept line with the build string.

## The five decisions, answered

| Question | Your answer | Where it lands |
|---|---|---|
| Depreciation methods | **Straight line, reducing balance and units of production** | WP3 — third method above |
| Month of purchase | **Pro-rated by days** in service | WP3 — the arithmetic above |
| Accumulated depreciation | **One per asset, created automatically** (`<code>-AD`) | WP3 — the columns above |
| Retention | **Both sides** — 1170 receivable, 2150 payable | WP5 — as written |
| Tax-inclusive | **Whole document only** | WP4 — rewritten above |
