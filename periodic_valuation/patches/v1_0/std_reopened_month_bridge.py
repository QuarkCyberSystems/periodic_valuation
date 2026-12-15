# Copyright (c) 2026, Quark Cyber Systems
# License: GNU General Public License v3. See license.txt

"""Client ticket TSK-2026-01165 point 7 (02/12/2026): a movement entered into
the previous open month after that month's settlement was reversed posted
plain with no bridge into the current period, so the current period carried
its units at the old standard (badiav16: MH S71, 5 units received 09/09 at
1,200, October at 1,000 - October held 14,000 for 13 units).

This posts the missing bridge for each such movement, as a fresh entry now
posts it (kernel._reopened_late_entry): qty x (current standard - the
movement's standard), dated by the Revaluation Posting Date option, with its
GL, balance restatement and stock-ledger value row. A movement already
cancelled, or one that has a bridge, is skipped; nothing is posted when the
standard is unchanged. Prints what it posted."""

import frappe
from frappe.utils import flt, getdate

PLAIN = ("Rec", "Iss", "PR", "SR")
BRIDGES = ("REC (BD) - Rev", "Issue (BD) - Rev", "REC (BY) - Rev", "Issue (BY) - Rev", "Return - Rev")


def execute():
	from periodic_valuation.periodic_standard_cost.engine import StdEngine
	from periodic_valuation.periodic_standard_cost.kernel import _post_companion_if_needed
	from periodic_valuation.periodic_standard_cost.previous_period_returns import bridge_backdated_return
	from periodic_valuation.shared.periods import current_period_day

	posted = failed = 0
	std_companies = set(frappe.get_all("Periodic Standard Cost Settings", pluck="company"))
	periods = frappe.get_all("Inventory Period", filters={"status": "PREV_OPEN_UNSETTLED"},
		fields=["company", "period_year", "period_month"])
	for period in periods:
		if period.company not in std_companies:
			continue
		events = frappe.get_all("Inventory Valuation Event", filters={
			"company": period.company, "period_year": period.period_year, "period_month": period.period_month,
			"std_trans": ("in", PLAIN), "is_cancelled": 0, "reversal_of": ("is", "not set")},
			fields=["name", "item_code", "warehouse", "std_trans", "qty_adj", "standard_cost", "posting_date",
				"source_doctype", "source_docname", "source_detail_name", "creation"], order_by="creation asc")
		today = current_period_day(period.company)
		for e in events:
			engine = StdEngine(period.company, e.item_code, e.warehouse)
			scope = engine._scope_filters()
			# entered after a reversal of its month's settlement: the reopened path
			if not frappe.db.exists("Inventory Valuation Event", {**scope, "std_trans": "Sett - Reverse",
					"period_year": period.period_year, "period_month": period.period_month,
					"creation": ("<", e.creation)}):
				continue
			if frappe.db.exists("Inventory Valuation Event", {"reversal_of": e.name, "is_cancelled": 0}):
				continue
			if frappe.db.exists("Inventory Valuation Event", {"source_doctype": e.source_doctype,
					"source_docname": e.source_docname, "source_detail_name": e.source_detail_name,
					"item_code": e.item_code, "std_trans": ("in", BRIDGES), "is_cancelled": 0}):
				continue
			sle = frappe._dict(posting_date=e.posting_date,
				stock_uom=frappe.db.get_value("Item", e.item_code, "stock_uom"))
			source = (e.source_doctype, e.source_docname, e.source_detail_name)
			before = frappe.db.count("Inventory Valuation Event", {"source_docname": e.source_docname})
			frappe.db.savepoint("std_reopened_bridge_row")
			try:
				if e.std_trans in ("Rec", "Iss"):
					_post_companion_if_needed(engine, None, sle, e.std_trans, abs(flt(e.qty_adj)),
						flt(e.standard_cost), source, today, reopened=True)
				else:
					bridge_backdated_return(engine, sle, flt(e.qty_adj), flt(e.standard_cost), source, today,
						skip_zero=True)
			except Exception as exc:
				frappe.db.rollback(save_point="std_reopened_bridge_row")
				frappe.clear_last_message()
				failed += 1
				print(f"TSK-2026-01165 point 7: FAILED to bridge {e.item_code} {e.source_docname}: {exc}")
				continue
			if frappe.db.count("Inventory Valuation Event", {"source_docname": e.source_docname}) > before:
				posted += 1
				print(f"TSK-2026-01165 point 7: bridged {e.item_code} {e.std_trans} {e.source_docname} "
					f"({flt(e.qty_adj)} at {flt(e.standard_cost)}, dated {getdate(e.posting_date)})")
	print(f"TSK-2026-01165 point 7: {posted} late entries into reopened months bridged, {failed} failed")
