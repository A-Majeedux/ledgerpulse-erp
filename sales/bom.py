"""
sales/bom.py

Bills of materials and assembly - what a product is made of, whether there is
enough of it on the shelf, and the document that actually builds it.

WHY THIS EXISTS
    Stock could already go in (a purchase bill) and out (a sales invoice), but a
    product that is *made* had no paper: the parts left the shelf nowhere and the
    finished good appeared from nothing, so its cost was whatever someone typed.
    A recipe and an assembly order give both halves a document.

THE RECIPE (`bom_headers` + `bom_components`)
    One recipe per product - `/output_quantity` finished units need these
    components. One rather than several on purpose: with two recipes the
    assembly screen would have to ask which one, and a small factory has an
    answer that does not change every week.

WHAT A BUILD COSTS
    The parts, at what they have cost us on average (the same figure the sales
    invoice uses when goods leave), divided by what the build produces. That is
    the finished good's unit cost, and it becomes an in-movement, so the next
    build and the next sale are priced from it in turn.

WHAT A BUILD DOES TO THE BOOKS
    Movements only, and deliberately so: parts leave at cost and the finished
    good arrives at that same cost, so the *value* in Stock on Hand does not
    change - only which product is holding it. A journal entry that debited and
    credited 1200 for the same amount would be noise, and posting one would make
    the stock account's turnover unreadable. The test that proves this reads the
    stock account before and after and finds it identical to the cent.

DRAFT UNTIL POSTED
    An order moves nothing until it is posted and can be reset afterwards, the
    same rule as every other document here - `core.stock.undo_document` takes
    its movements away when it goes back to a draft.
"""
import math
from decimal import Decimal, ROUND_HALF_UP

from core import stock
from core.money import money_round, to_decimal

COMPONENT = "Component"
FINISHED = "Finished"


class BomError(ValueError):
    """Something the person at the screen has to fix, said in their words."""


def _qty(value):
    """A quantity to three places - stock is counted finer than money is."""
    return to_decimal(value).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)


# ---------------------------------------------------------------------------
# The recipe
# ---------------------------------------------------------------------------
def get_bom(cursor, organization_id, bom_id):
    """One recipe, with the finished product's name and unit."""
    cursor.execute("""
        SELECT bom.bom_id, bom.product_id, bom.name, bom.output_quantity, bom.is_active,
               bom.notes, product.name, product.unit
        FROM bom_headers bom
        JOIN products product ON product.product_id = bom.product_id
        WHERE bom.bom_id = %s AND bom.organization_id = %s
    """, (bom_id, organization_id))
    row = cursor.fetchone()
    if not row:
        raise BomError("That recipe is not one of this company's.")
    return {
        "bom_id": row[0], "product_id": row[1], "name": row[2],
        "output_quantity": to_decimal(row[3]), "is_active": row[4], "notes": row[5],
        "product_name": row[6], "product_unit": row[7],
    }


def components_of(cursor, organization_id, bom_id):
    """The parts of one recipe, with what they cost and what is on the shelf."""
    cursor.execute("""
        SELECT component.product_id, product.name, product.unit, component.quantity,
               COALESCE(product.on_hand, 0)
        FROM bom_components component
        JOIN products product ON product.product_id = component.product_id
        WHERE component.bom_id = %s AND product.organization_id = %s
        ORDER BY component.line_order, component.component_id
    """, (bom_id, organization_id))
    out = []
    for product_id, name, unit, quantity, on_hand in cursor.fetchall():
        quantity = to_decimal(quantity)
        out.append({
            "product_id": product_id,
            "name": name,
            "unit": unit,
            "per_build": quantity,
            "on_hand": to_decimal(on_hand),
            "unit_cost": stock.average_cost(cursor, organization_id, product_id),
        })
    return out


def recipe_cost(cursor, organization_id, bom_id):
    """What one build of the recipe costs, and what a finished unit costs.

    `per_build` is the price of making `output_quantity` units; dividing by the
    output gives the cost that goes onto each finished unit.
    """
    bom = get_bom(cursor, organization_id, bom_id)
    components = components_of(cursor, organization_id, bom_id)
    per_build = money_round(sum((to_decimal(c["per_build"]) * to_decimal(c["unit_cost"])
                                 for c in components), to_decimal(0)))
    output = to_decimal(bom["output_quantity"])
    unit = money_round(per_build / output) if output else to_decimal(0)
    return {"per_build": per_build, "unit": unit, "components": components, "bom": bom}


def shortage(cursor, organization_id, bom_id, builds=1):
    """What is missing to make `builds` builds, part by part.

    An empty list means the shelf can do it. The shortage is measured against
    what is on hand *now*, so a build already planned for the same parts is not
    silently counted twice by this page - two builds scheduled for the same day
    is a decision for the person, and posting the first one moves the numbers.
    """
    builds = to_decimal(builds)
    recipe = recipe_cost(cursor, organization_id, bom_id)
    short = []
    for component in recipe["components"]:
        needed = _qty(to_decimal(component["per_build"]) * builds)
        if needed > to_decimal(component["on_hand"]):
            short.append({**component, "needed": needed,
                          "missing": _qty(needed - to_decimal(component["on_hand"]))})
    return short


def buildable(cursor, organization_id, bom_id):
    """How many whole builds the shelf can support right now."""
    recipe = recipe_cost(cursor, organization_id, bom_id)
    limits = []
    for component in recipe["components"]:
        per_build = to_decimal(component["per_build"])
        if per_build <= 0:
            continue
        limits.append(math.floor(to_decimal(component["on_hand"]) / per_build))
    if not limits:
        return 0
    return int(min(limits))


def boms(cursor, organization_id):
    """Every recipe of the company, with its cost and its parts."""
    cursor.execute("""
        SELECT bom.bom_id, bom.product_id, product.name, product.unit, bom.output_quantity,
               bom.is_active, COUNT(component.component_id)
        FROM bom_headers bom
        JOIN products product ON product.product_id = bom.product_id
        LEFT JOIN bom_components component ON component.bom_id = bom.bom_id
        WHERE bom.organization_id = %s
        GROUP BY bom.bom_id, product.name, product.unit
        ORDER BY product.name
    """, (organization_id,))
    out = []
    for bom_id, product_id, name, unit, output_quantity, is_active, parts in cursor.fetchall():
        recipe = recipe_cost(cursor, organization_id, bom_id)
        out.append({
            "bom_id": bom_id, "product_id": product_id, "name": name, "unit": unit,
            "output_quantity": to_decimal(output_quantity), "is_active": is_active,
            "parts": parts, "cost": recipe["per_build"], "unit_cost": recipe["unit"],
            "buildable": buildable(cursor, organization_id, bom_id),
        })
    return out


def save_bom(cursor, organization_id, product_id, output_quantity, components, name=None,
             notes=None):
    """Write (or replace) the recipe for one product.

    `components` is [(product_id, quantity), ...]. Refused, in words:
      * a build that produces nothing;
      * a recipe with no parts;
      * a product inside itself, which is a recipe that can never run;
      * the same part named twice, which would double-count it silently.
    """
    output_quantity = to_decimal(output_quantity)
    if output_quantity <= 0:
        raise BomError("A recipe has to produce at least one unit.")
    if not product_id:
        raise BomError("Choose the product this recipe makes.")
    cleaned = []
    for component_id, quantity in components:
        quantity = to_decimal(quantity)
        if not component_id or quantity <= 0:
            continue
        cleaned.append((int(component_id), quantity))
    if not cleaned:
        raise BomError("A recipe needs at least one component with a quantity.")
    if any(component_id == int(product_id) for component_id, _ in cleaned):
        raise BomError("A product cannot be made of itself.")
    ids = [component_id for component_id, _ in cleaned]
    if len(ids) != len(set(ids)):
        raise BomError("The same component is named twice - add the quantities together instead.")

    cursor.execute("SELECT bom_id FROM bom_headers WHERE organization_id = %s AND product_id = %s",
                   (organization_id, product_id))
    found = cursor.fetchone()
    if found:
        bom_id = found[0]
        cursor.execute("""
            UPDATE bom_headers SET output_quantity = %s, name = %s, notes = %s, is_active = TRUE
            WHERE bom_id = %s
        """, (output_quantity, name, notes, bom_id))
        cursor.execute("DELETE FROM bom_components WHERE bom_id = %s", (bom_id,))
    else:
        cursor.execute("""
            INSERT INTO bom_headers (organization_id, product_id, name, output_quantity, notes)
            VALUES (%s, %s, %s, %s, %s) RETURNING bom_id
        """, (organization_id, product_id, name, output_quantity, notes))
        bom_id = cursor.fetchone()[0]
    for order, (component_id, quantity) in enumerate(cleaned):
        cursor.execute("""
            INSERT INTO bom_components (bom_id, product_id, quantity, line_order)
            VALUES (%s, %s, %s, %s)
        """, (bom_id, component_id, quantity, order))
    return bom_id


# ---------------------------------------------------------------------------
# The assembly order
# ---------------------------------------------------------------------------
def create_order(cursor, organization_id, bom_id, quantity, order_date, notes=None, user_id=None):
    """A draft build: what it will consume and produce, and nothing moved yet."""
    recipe = recipe_cost(cursor, organization_id, bom_id)
    quantity = to_decimal(quantity)
    if quantity <= 0:
        raise BomError("Say how many you are building.")
    bom = recipe["bom"]
    if not bom["is_active"]:
        raise BomError("That recipe is switched off. Switch it back on before building.")

    # The parts are worked out from the recipe at the ratio it was written in:
    # making twice the recipe's output needs twice its parts.
    ratio = quantity / to_decimal(bom["output_quantity"])
    lines = []
    for component in recipe["components"]:
        needed = _qty(to_decimal(component["per_build"]) * ratio)
        lines.append((component["product_id"], COMPONENT, needed,
                      to_decimal(component["unit_cost"])))

    cursor.execute("""
        INSERT INTO assembly_orders
            (organization_id, product_id, bom_id, quantity, order_date, status, notes, total_cost)
        VALUES (%s, %s, %s, %s, %s, 'Draft', %s, 0) RETURNING assembly_order_id
    """, (organization_id, bom["product_id"], bom_id, quantity, order_date, notes))
    order_id = cursor.fetchone()[0]
    cursor.execute("UPDATE assembly_orders SET reference = %s WHERE assembly_order_id = %s",
                   (f"MO-{order_id:05d}", order_id))

    cost = money_round(sum((quantity_ * unit for _product, _kind, quantity_, unit in lines),
                           to_decimal(0)))
    unit_cost = money_round(cost / quantity) if quantity else to_decimal(0)
    lines.append((bom["product_id"], FINISHED, quantity, unit_cost))
    for order, (product_id, kind, quantity_, unit_cost_) in enumerate(lines):
        cursor.execute("""
            INSERT INTO assembly_order_lines
                (assembly_order_id, product_id, kind, quantity, unit_cost, value, line_order)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
        """, (order_id, product_id, kind, quantity_, unit_cost_,
              money_round(quantity_ * unit_cost_), order))
    return order_id


def order_lines(cursor, organization_id, order_id):
    """What the order says it will consume and produce, with product names."""
    cursor.execute("""
        SELECT line.product_id, product.name, product.unit, line.kind, line.quantity,
               line.unit_cost, line.value
        FROM assembly_order_lines line
        JOIN products product ON product.product_id = line.product_id
        JOIN assembly_orders orders ON orders.assembly_order_id = line.assembly_order_id
        WHERE line.assembly_order_id = %s AND orders.organization_id = %s
        ORDER BY line.line_order
    """, (order_id, organization_id))
    return [{"product_id": row[0], "name": row[1], "unit": row[2], "kind": row[3],
             "quantity": to_decimal(row[4]), "unit_cost": to_decimal(row[5]),
             "value": to_decimal(row[6])} for row in cursor.fetchall()]


def post_order(cursor, organization_id, order_id, user_id=None):
    """Build it: parts out at cost, the finished good in at what they cost.

    The costs are taken **now**, not when the order was drafted - the average
    cost may have moved while the order waited, and the build has to be worth
    what the parts were worth on the day it happened. The order's own lines are
    rewritten to the figures used, so the document and the ledger agree.
    """
    cursor.execute("""
        SELECT status, product_id, quantity, order_date, reference
        FROM assembly_orders
        WHERE assembly_order_id = %s AND organization_id = %s FOR UPDATE
    """, (order_id, organization_id))
    row = cursor.fetchone()
    if not row:
        raise BomError("That assembly order is not one of this company's.")
    status, product_id, quantity, order_date, reference = row
    if (status or "").lower() != "draft":
        raise BomError("That build is already posted.")
    quantity = to_decimal(quantity)

    lines = [line for line in order_lines(cursor, organization_id, order_id)
             if line["kind"] == COMPONENT]
    if not lines:
        raise BomError("That build has nothing to consume.")

    total = to_decimal(0)
    for line in lines:
        unit_cost = stock.average_cost(cursor, organization_id, line["product_id"])
        value = money_round(to_decimal(line["quantity"]) * unit_cost)
        total += value
        cursor.execute("""
            UPDATE assembly_order_lines SET unit_cost = %s, value = %s
            WHERE assembly_order_id = %s AND product_id = %s AND kind = %s
        """, (unit_cost, value, order_id, line["product_id"], COMPONENT))
        stock.record(cursor, organization_id, line["product_id"], -to_decimal(line["quantity"]),
                     unit_cost, source_type="AssemblyOrder", source_id=order_id,
                     reference=reference, movement_date=order_date)

    finished_unit = money_round(total / quantity) if quantity else to_decimal(0)
    finished_value = money_round(finished_unit * quantity)
    cursor.execute("""
        UPDATE assembly_order_lines SET unit_cost = %s, value = %s
        WHERE assembly_order_id = %s AND product_id = %s AND kind = %s
    """, (finished_unit, finished_value, order_id, product_id, FINISHED))
    stock.record(cursor, organization_id, product_id, quantity, finished_unit,
                 source_type="AssemblyOrder", source_id=order_id,
                 reference=reference, movement_date=order_date)

    cursor.execute("""
        UPDATE assembly_orders
        SET status = 'Posted', total_cost = %s, posted_at = CURRENT_TIMESTAMP, posted_by = %s
        WHERE assembly_order_id = %s
    """, (finished_value, user_id, order_id))
    return {"total": finished_value, "unit_cost": finished_unit}


def reset_to_draft(cursor, organization_id, order_id):
    """Take a posted build out of stock again, parts back and goods gone."""
    cursor.execute("""
        SELECT status FROM assembly_orders
        WHERE assembly_order_id = %s AND organization_id = %s FOR UPDATE
    """, (order_id, organization_id))
    row = cursor.fetchone()
    if not row:
        raise BomError("That assembly order is not one of this company's.")
    if (row[0] or "").lower() == "draft":
        raise BomError("That build is already a draft.")
    stock.undo_document(cursor, organization_id, "AssemblyOrder", order_id)
    cursor.execute("""
        UPDATE assembly_orders SET status = 'Draft', posted_at = NULL, posted_by = NULL
        WHERE assembly_order_id = %s
    """, (order_id,))
    return True


def delete_order(cursor, organization_id, order_id):
    """Throw a draft build away. A posted one must be reset first."""
    cursor.execute("""
        SELECT status FROM assembly_orders
        WHERE assembly_order_id = %s AND organization_id = %s
    """, (order_id, organization_id))
    row = cursor.fetchone()
    if not row:
        raise BomError("That assembly order is not one of this company's.")
    if (row[0] or "").lower() != "draft":
        raise BomError("That build is posted. Reset it to a draft before deleting it.")
    cursor.execute("DELETE FROM assembly_order_lines WHERE assembly_order_id = %s", (order_id,))
    cursor.execute("DELETE FROM assembly_orders WHERE assembly_order_id = %s", (order_id,))
    return True
