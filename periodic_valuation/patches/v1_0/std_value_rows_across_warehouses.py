# Copyright (c) 2026, Quark Cyber Systems
# License: GNU General Public License v3. See license.txt

"""Client ticket TSK-2026-01150 (reopened 07/12/2026): September could not
close on badiav16 - "Stock Ledger value disagrees with the valuation ledger
(IPB)" for MH S74, an item valued at company level whose stock sat in two
warehouses.

Cause: a standard-cost revaluation (and a settlement leg) of a company-scope
item mirrors its value into the stock ledger in a warehouse; when the item's
stock ledger spanned several warehouses there was none to choose and the row
was skipped. The valuation ledger and the GL took the value, the stock ledger
never did. Such rows are now shared over the warehouses by the quantity each
holds (write_scope_value_sle).

For each company-scope standard-cost item the value gate flags whose stock
ledger spans several warehouses, this writes the missing rows - every
value-only event of the item with no stock-ledger row for its document on its
date, on that date, shared the same way - only when together they are exactly
the difference the gate reports; any other drift is reported and left alone.
Prints what it wrote."""

import frappe
from frappe.utils import flt, getdate


def execute():
	from periodic_valuation.periodic_moving_average.kernel import (
		ScopeState,
		ensure_physical_warehouse,
		write_scope_value_sle,
	)
	from periodic_valuation.shared.integrity import check_sle_ipb_value_drift

	written = skipped = 0
	for d in check_sle_ipb_value_drift():
		item, company = d["item_code"], d["company"]
		if frappe.get_cached_value("Item", item, "valuation_method") != "Periodic Standard Cost" \
				or frappe.get_cached_value("Item", item, "valuation_includes_warehouse"):
			continue
		scope = ensure_physical_warehouse(ScopeState(company, item, None))
		if scope.physical_warehouse:
			continue   # one warehouse: not this case (align_stock_ledger_value)
		catch_up = flt(flt(d["ipb_value"]) - flt(d["sle_value"]), 2)
		groups = frappe.db.sql("""SELECT source_doctype, source_docname, posting_date,
				SUM(value_delta) AS amount
			FROM `tabInventory Valuation Event`
			WHERE company = %s AND item_code = %s AND is_cancelled = 0
				AND COALESCE(std_trans, '') != '' AND COALESCE(qty_adj, 0) = 0
			GROUP BY source_doctype, source_docname, posting_date
			ORDER BY posting_date, source_docname""", (company, item), as_dict=True)
		missing = [g for g in groups if flt(g.amount, 2) and not frappe.db.exists("Stock Ledger Entry", {
			"company": company, "item_code": item, "voucher_no": g.source_docname,
			"posting_date": g.posting_date, "is_cancelled": 0})]
		if not missing or abs(flt(sum(flt(g.amount) for g in missing), 2) - catch_up) > 0.01:
			skipped += 1
			print(f"TSK-2026-01150: {item} left for review - the stock ledger is {flt(d['sle_value'], 2)} "
				f"against {flt(d['ipb_value'], 2)} and that is not its missing value rows")
			continue
		for g in missing:
			day = getdate(g.posting_date)
			ipb = frappe.db.get_value("Inventory Period Balance", {"company": company, "item_code": item,
				"warehouse": "", "period_year": day.year, "period_month": day.month},
				["closing_qty", "closing_value", "moving_avg_price"], as_dict=True) or frappe._dict()
			rows = write_scope_value_sle(scope, ipb, source=(g.source_doctype, g.source_docname, None),
				posting_date=day, value_delta=flt(g.amount, 2))
			written += len(rows)
			print(f"TSK-2026-01150: {item} - {g.source_docname} {flt(g.amount, 2)} on {day} "
				f"written to the stock ledger in {len(rows)} warehouse row(s)")
	print(f"TSK-2026-01150: {written} value rows written to the stock ledger, {skipped} items left for review")
