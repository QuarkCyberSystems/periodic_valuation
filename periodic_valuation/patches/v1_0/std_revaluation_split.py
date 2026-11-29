# Copyright (c) 2026, Quark Cyber Systems
# License: GNU General Public License v3. See license.txt

"""Client ticket TSK-2026-01155 (29/11/2026): a standard-cost Inventory Period
Balance shows Reval Value split into beginning balance, receipt, issue and
other revaluation (and their YTD sums). This fills the new fields on the rows
written before. Display fields only - no ledger or balance value moves."""

import frappe


def execute():
	from periodic_valuation.periodic_standard_cost.engine import StdEngine

	rows = frappe.db.sql(
		"""SELECT b.company, b.item_code, b.warehouse, b.period_year, b.period_month
		FROM `tabInventory Period Balance` b JOIN `tabItem` i ON i.name = b.item_code
		WHERE i.valuation_method = 'Periodic Standard Cost'
		ORDER BY b.company, b.item_code, b.warehouse, b.period_year, b.period_month""",
		as_dict=True,
	)
	for r in rows:
		StdEngine(r.company, r.item_code, r.warehouse or None).refresh_ipb_pools(r.period_year, r.period_month)
	print(f"TSK-2026-01155: revaluation split filled on {len(rows)} standard-cost period balance rows")
