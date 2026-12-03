# Copyright (c) 2026, Quark Cyber Systems
# License: GNU General Public License v3. See license.txt

"""Client ticket TSK-2026-01165 point 6 (03/12/2026): September would not
close on badiav16 - "Stock balance (Bin) disagrees with the valuation ledger
(IPB)" for two Periodic Moving Average items. Their stock ledger and period
balance agreed (110 and 6,455); the Bin of one warehouse did not (10 against
140, 100 against 6,600).

Cause: a backdated receipt that mixed a kernel item with core items queued
core's item-and-warehouse Repost Item Valuation for every item on it. The
repost walk skips kernel rows, and its closing write set the kernel item's
Bin to the quantity before the repost date. qcs_platform's walk now leaves a
kernel item's Bin alone.

This re-derives each warehouse's Bin from its own stock-ledger rows for every
scope the Bin gate flags, only where the stock ledger agrees with the period
balance - so the result satisfies the gate; any other scope is reported and
left alone. Value and rate follow the kernel's own Bin write (update_bin).
Prints what it changed."""

import frappe
from frappe.utils import flt


def execute():
	from periodic_valuation.shared.integrity import check_bin_ipb_drift

	fixed = skipped = 0
	for d in check_bin_ipb_drift():
		item, company = d["item_code"], d["company"]
		include_wh = frappe.get_cached_value("Item", item, "valuation_includes_warehouse")
		latest = frappe.get_all("Inventory Period Balance",
			filters={"company": company, "item_code": item,
				"warehouse": d["warehouse"] if include_wh else ""},
			fields=["closing_qty", "closing_value", "moving_avg_price"],
			order_by="period_year desc, period_month desc", limit=1)
		if not latest:
			continue
		ipb = latest[0]
		conds, params = ["l.item_code = %(item)s", "l.is_cancelled = 0", "w.company = %(company)s"], {
			"item": item, "company": company}
		if include_wh:
			conds.append("l.warehouse = %(warehouse)s")
			params["warehouse"] = d["warehouse"]
		per_wh = dict(frappe.db.sql(f"""select l.warehouse, sum(l.actual_qty) from `tabStock Ledger Entry` l
			join `tabWarehouse` w on w.name = l.warehouse where {" and ".join(conds)} group by l.warehouse""", params))
		ledger_total = flt(sum(flt(q) for q in per_wh.values()), 6)
		if abs(ledger_total - flt(ipb.closing_qty)) > 0.001:
			skipped += 1
			print(f"TSK-2026-01165 point 6: Bin left as it is for {item} ({d['warehouse']}): the stock ledger holds "
				f"{ledger_total}, the period balance {flt(ipb.closing_qty)}")
			continue
		rate = flt(ipb.moving_avg_price)
		for warehouse, qty in per_wh.items():
			qty = flt(qty, 6)
			bin_name = frappe.db.get_value("Bin", {"item_code": item, "warehouse": warehouse})
			before = flt(frappe.db.get_value("Bin", bin_name, "actual_qty")) if bin_name else 0.0
			if bin_name and abs(before - qty) <= 0.001:
				continue
			if not bin_name:
				from erpnext.stock.utils import get_or_make_bin

				bin_name = get_or_make_bin(item, warehouse)
			frappe.db.set_value("Bin", bin_name, {
				"actual_qty": qty,
				"valuation_rate": rate,
				"stock_value": flt(ipb.closing_value) if include_wh else flt(qty * rate, 2),
			}, update_modified=True)
			fixed += 1
			print(f"TSK-2026-01165 point 6: Bin of {item} in {warehouse}: {before} -> {qty} (from its stock ledger)")
	print(f"TSK-2026-01165 point 6: {fixed} Bins re-derived from the stock ledger, {skipped} scopes left for review")
