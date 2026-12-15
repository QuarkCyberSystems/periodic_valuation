# Copyright (c) 2026, Quark Cyber Systems
# License: GNU General Public License v3. See license.txt

"""Client ticket TSK-2026-01165 point 6 (03/12/2026): September would not
close on badiav16 - "Stock Ledger value disagrees with the valuation ledger
(IPB)" for eight Periodic Standard Cost items (S02-S07, MH #01,
STD-SMOKE-0814).

Cause: their September settlements were run on 08/09/2026, while September
was the OPEN month and October had no period yet. A settlement mirrors its
two stock legs into the stock ledger (DR-02): the settlement on the month's
last day and its carry (Sett - Rev) back on the next month's day 1. With no
October period the day-1 row was skipped, so the stock ledger has carried the
settlement's ending-stock share ever since, while the valuation ledger and
the GL took it back on 01/10. DR-69 (2) has since refused settling the OPEN
month, so no new case arises.

For each standard-cost scope the value gate flags, this writes that missing
row - the previous month's live settlement's carry, on its own date, against
the settlement - only when it is exactly the difference the gate reports and
its date is in an open period; any other drift is reported and left alone.
Prints what it wrote."""

import frappe
from frappe.utils import add_months, flt, get_first_day, getdate


def execute():
	from periodic_valuation.periodic_moving_average.kernel import ScopeState, ensure_physical_warehouse, write_value_sle
	from periodic_valuation.shared.integrity import check_sle_ipb_value_drift
	from periodic_valuation.shared.periods import POSTING_ALLOWED_STATES, get_period

	written = skipped = 0
	for d in check_sle_ipb_value_drift():
		item, company = d["item_code"], d["company"]
		if frappe.get_cached_value("Item", item, "valuation_method") != "Periodic Standard Cost":
			continue
		include_wh = frappe.get_cached_value("Item", item, "valuation_includes_warehouse")
		warehouse = d["warehouse"] if include_wh else ""
		latest = frappe.get_all("Inventory Period Balance",
			filters={"company": company, "item_code": item, "warehouse": warehouse},
			fields=["period_year", "period_month", "closing_qty", "closing_value", "moving_avg_price"],
			order_by="period_year desc, period_month desc", limit=1)[0]
		day1 = getdate(f"{latest.period_year}-{latest.period_month:02d}-01")
		prev = add_months(day1, -1)
		catch_up = flt(flt(d["ipb_value"]) - flt(d["sle_value"]), 2)
		sett = frappe.db.get_value("Inventory Period Settlement", {"company": company, "item_code": item,
			"warehouse": warehouse, "period_year": prev.year, "period_month": prev.month, "cancelled": 0},
			["name", "sett_rev_event"], as_dict=True)
		carry = sett and sett.sett_rev_event and frappe.db.get_value("Inventory Valuation Event", sett.sett_rev_event,
			["posting_date", "value_delta", "is_cancelled"], as_dict=True)
		period = carry and get_period(company, carry.posting_date)
		missing = carry and not frappe.db.exists("Stock Ledger Entry", {"voucher_type": "Inventory Period Settlement",
			"voucher_no": sett.name, "posting_date": carry.posting_date, "item_code": item, "is_cancelled": 0})
		if not (carry and not carry.is_cancelled and getdate(carry.posting_date) == get_first_day(day1)
				and period and period.status in POSTING_ALLOWED_STATES and missing
				and abs(flt(carry.value_delta) - catch_up) <= 0.01):
			skipped += 1
			print(f"TSK-2026-01165 point 6: {item} ({d['warehouse']}) left for review - the stock ledger is "
				f"{flt(d['sle_value'], 2)} against {flt(d['ipb_value'], 2)} and that is not a missing settlement carry")
			continue
		scope = ensure_physical_warehouse(ScopeState(company, item, d["warehouse"] if include_wh else None))
		if not scope.physical_warehouse:
			skipped += 1
			print(f"TSK-2026-01165 point 6: {item} left for review - its stock ledger spans several warehouses")
			continue
		write_value_sle(scope, latest, source=("Inventory Period Settlement", sett.name, None),
			posting_date=carry.posting_date, value_delta=flt(carry.value_delta))
		written += 1
		print(f"TSK-2026-01165 point 6: {item} - stock-ledger row of {sett.name}'s carry, "
			f"{flt(carry.value_delta, 2)} on {carry.posting_date}")
	print(f"TSK-2026-01165 point 6: {written} settlement carries written to the stock ledger, {skipped} left for review")
