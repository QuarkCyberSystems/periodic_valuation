# Copyright (c) 2026, Quark Cyber Systems
# License: GNU General Public License v3. See license.txt

"""Client ticket TSK-2026-01165 point 5 (01/12/2026): a Purchase Invoice price
difference on a standard-cost item is booked on the LC route (the variance
pool) and showed the reason "landed_cost". It is an invoice difference; this
relabels the rows written before. The reason is a label only - amounts, flags,
GL and balances are unchanged."""

import frappe


def execute():
	names = frappe.get_all("Inventory Valuation Event", filters={
		"std_trans": "LC", "source_doctype": "Purchase Invoice", "reason_code": "landed_cost"}, pluck="name")
	if names:
		frappe.db.sql("""UPDATE `tabInventory Valuation Event` SET reason_code = 'invoice_diff'
			WHERE name IN %(names)s""", {"names": tuple(names)})
	print(f"TSK-2026-01165: {len(names)} standard-cost invoice differences relabelled invoice_diff")
