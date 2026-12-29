# Copyright (c) 2026, Quark Cyber Systems
# License: GNU General Public License v3. See license.txt

"""Purchase Invoice price differences for PMA items (doc_event on_submit).

When a PI bills a routed Purchase Receipt at a different price, the receipt's
SLEs are never touched (core's adjust-incoming-rate/repost flow is disabled
for routed items). Instead the difference posts as a current-dated
``invoice_diff`` valuation event:

- functional currency: the whole difference splits by STOCK COVERAGE (DR-32:
  on-hand vs the invoiced quantity; inventory portion -> Stock In Hand + MAP
  recalc; rest -> Price Difference).
- foreign currency (IFRS): the price component is measured at the RECEIPT
  exchange rate and splits by the same coverage ratio; the residual FX movement goes to
  Exchange Gain/Loss and never touches inventory.

The GL offset is Stock Received But Not Billed: the kernel credited SRBNB at
receipt value, the PI debits it at billed value - this event clears exactly
the residue.
"""

import frappe
from frappe import _
from frappe.utils import flt

from qcs_platform.core.reversal import is_cancellation

from periodic_valuation.periodic_moving_average.kernel import get_coverage_ratio, post_value_event


def on_purchase_invoice_submit(doc, method=None):
	"""on_submit, and before_gl_preview of a saved draft: both after the
	document's validate, the platform's save guard included, so the pair on
	it is a mirror's and is read (`is_cancellation`), not tested again."""
	cancels = is_cancellation(doc)
	if cancels and not doc.get("update_stock"):
		_reverse_invoice_diff(doc)
		return
	if doc.get("is_return") or doc.get("update_stock") or cancels:
		return
	kernel_map = frappe.get_hooks("valuation_kernels")
	if not kernel_map:
		return

	from erpnext.stock.utils import get_valuation_method

	company_currency = frappe.get_cached_value("Company", doc.company, "default_currency")
	srbnb = frappe.get_cached_value("Company", doc.company, "stock_received_but_not_billed")

	for item in doc.items:
		if not (item.purchase_receipt and item.pr_detail):
			continue
		method = get_valuation_method(item.item_code, doc.company)
		if method not in kernel_map:
			continue

		pr_row = frappe.db.get_value(
			"Purchase Receipt Item",
			item.pr_detail,
			["net_rate", "base_net_rate", "warehouse"],
			as_dict=True,
		)
		if not pr_row:
			continue

		if method == "Periodic Standard Cost":
			from periodic_valuation.periodic_standard_cost.kernel import on_purchase_invoice_submit_std

			on_purchase_invoice_submit_std(doc, item, pr_row)
			continue

		qty = flt(item.qty)
		base_diff = flt((flt(item.base_net_rate) - flt(pr_row.base_net_rate)) * qty, 2)
		if not base_diff:
			continue

		fx_variance = 0.0
		inventory_component = base_diff
		if doc.currency != company_currency:
			receipt_fx = flt(
				frappe.db.get_value("Purchase Receipt", item.purchase_receipt, "conversion_rate")
			)
			unit_diff_foreign = flt(item.net_rate) - flt(pr_row.net_rate)
			inventory_component = flt(unit_diff_foreign * qty * receipt_fx, 2)
			fx_variance = flt(base_diff - inventory_component, 2)

		# DR-32: split by coverage of the INVOICED quantity - on hand >= invoiced
		# means none of these goods have left, so the whole difference capitalises
		invoiced_qty = flt(item.stock_qty) or flt(item.qty)
		ratio = get_coverage_ratio(
			doc.company, item.item_code, pr_row.warehouse, invoiced_qty, as_of=doc.posting_date
		)
		inventory_portion = flt(inventory_component * ratio, 2)
		expense_portion = flt(inventory_component - inventory_portion, 2)

		post_value_event(
			doc.company,
			item.item_code,
			pr_row.warehouse,
			source=("Purchase Invoice", doc.name, item.name),
			posting_date=doc.posting_date,
			reason="invoice_diff" if not fx_variance else "fx_adjust",
			value_delta=inventory_portion,
			expense_portion=expense_portion,
			fx_variance=fx_variance,
			offset_account=srbnb,
		)


def preview_invoice_diff(doc, method=None):
	"""`before_gl_preview` (client, 06/10/2026: the draft invoice's ledger
	preview showed a simulation, not the final GL). ERPNext's draft
	Accounting Ledger preview runs only the invoice's own make_gl_entries and
	then rolls the transaction back; the invoice difference posts from
	on_submit, so the preview left out every leg this module adds - the
	Stock In Hand / Price Difference / PRD / FX split and a backdated
	invoice's next-period revaluation (DR-53). Post it here, inside the
	preview's transaction: every leg posts under this invoice's number, so the
	preview reads it back with the rest, and the preview's rollback discards
	it with everything else."""
	if doc.docstatus != 0 or doc.is_new():
		return
	on_purchase_invoice_submit(doc)


def _reverse_invoice_diff(doc):
	"""Cancellation PI: mirror the original PI's invoice-diff events."""
	original = doc.cancellation_against
	if not frappe.db.exists("Inventory Valuation Event",
			{"source_doctype": "Purchase Invoice", "source_docname": original,
			 "is_cancelled": 0}):
		return  # original PI produced no valuation events - nothing to reverse

	_reverse_source_events(doc, original)


def _reverse_source_events(doc, original, source_doctype="Purchase Invoice"):
	"""Mirror every standing valuation event `original` (a `source_doctype`)
	produced, on the reversing document `doc`."""
	from periodic_valuation.periodic_moving_average.kernel import (
		ScopeState,
		_cascade_value_carryover,
		floor_inventory_leg,
		r2,
		recompute_closing,
		reverse_carry_revaluation,
	)
	from periodic_valuation.shared.accounts import get_offset_account
	from periodic_valuation.shared.event_gl import mirror_legs, post_event_gl
	from periodic_valuation.periodic_standard_cost.engine import refresh_event_pools
	from periodic_valuation.shared.immutable import KERNEL_FLAG
	from periodic_valuation.shared.periods import assert_posting_allowed

	originals = frappe.get_all("Inventory Valuation Event",
		filters={"source_doctype": source_doctype, "source_docname": original,
			"is_cancelled": 0}, fields=["*"])
	# the next-period revaluation legs (DR-53) reverse after the events that
	# carried them, so each primary mirror reads the state it left
	originals.sort(key=lambda o: o.reason_code == "carry_revaluation")
	for orig in originals:
		if frappe.db.exists("Inventory Valuation Event",
				{"reversal_of": orig.name, "is_cancelled": 0}):
			frappe.throw(_("{0} is already reversed.").format(orig.name),
				title=_("Double Reversal Blocked"))
		if orig.reason_code == "carry_revaluation":
			reverse_carry_revaluation(orig, source=(doc.doctype, doc.name),
				posting_date=doc.posting_date)
			continue
		# DR-44 floor: never remove more value than the scope still carries;
		# the uncovered share (consumed at the blended MAP since the original
		# posted) credits PRD instead of stranding negative inventory.
		removal = -flt(orig.value_delta)
		prd_excess = 0.0
		# a Moving Average invoice difference; a standard-cost one (std_trans
		# set, labelled invoice_diff since TSK-2026-01165) is mirrored exactly
		map_diff = orig.reason_code in ("invoice_diff", "fx_adjust") and not orig.std_trans
		if map_diff and removal < 0:
			scope_wh = orig.warehouse if frappe.get_cached_value(
				"Item", orig.item_code, "valuation_includes_warehouse") else ""
			row = frappe.get_all("Inventory Period Balance",
				filters={"company": orig.company, "item_code": orig.item_code,
					"warehouse": scope_wh or ""},
				fields=["closing_value", "closing_qty"],
				order_by="period_year desc, period_month desc", limit=1)
			available = max(flt(row[0].closing_value) if row else 0.0, 0.0)
			scope_qty = flt(row[0].closing_qty) if row else 0.0
			# floor only the stranding case: a negative-qty excursion carries
			# its value through the frozen-MAP machinery and stays exact
			if scope_qty >= 0 and flt(available + removal, 2) < 0:
				prd_excess = flt(available + removal, 2)  # negative
				removal = flt(-available, 2)
		frappe.flags[KERNEL_FLAG] = True
		try:
			mirror = frappe.get_doc({
				"doctype": "Inventory Valuation Event",
				"company": orig.company, "item_code": orig.item_code,
				"warehouse": orig.warehouse,
				"period_year": frappe.utils.getdate(doc.posting_date).year,
				"period_month": frappe.utils.getdate(doc.posting_date).month,
				"posting_date": doc.posting_date,
				"entry_date": frappe.utils.now_datetime(),
				"source_doctype": doc.doctype, "source_docname": doc.name,
				"source_detail_name": orig.source_detail_name,
				"reason_code": "cancellation", "std_trans": orig.std_trans,
				"qty_basis": 0,
				"value_delta": removal if map_diff else -flt(orig.value_delta),
				"prd_amount": prd_excess,
				"inventory_portion": removal if map_diff else -flt(orig.inventory_portion),
				"expense_portion": -flt(orig.expense_portion),
				"fx_variance": -flt(orig.fx_variance),
				"total_sc": -flt(orig.total_sc or 0), "total_ac": -flt(orig.total_ac or 0),
				"in_flag": orig.in_flag, "out_flag": orig.out_flag,
				"ppv_with_sett": orig.ppv_with_sett,
				"ppv_without_sett": orig.ppv_without_sett, "rev_flag": orig.rev_flag,
				"reversal_of": orig.name,
			}).insert(ignore_permissions=True)
		finally:
			frappe.flags[KERNEL_FLAG] = False

		# reverse what the original posted, attribution included, each leg
		# on the row of this document that undoes it (PA-028)
		legs = mirror_legs(orig.name, 1.0, "", doc)
		if prd_excess:
			from periodic_valuation.shared.accounts import get_inventory_account
			legs = floor_inventory_leg(legs, get_inventory_account(doc.company, orig.item_code, orig.warehouse),
				prd_excess, get_offset_account(doc.company, orig.item_code, orig.warehouse, "prd"))
		post_event_gl(mirror.name, legs, posting_date=doc.posting_date, voucher=(doc.doctype, doc.name),
			company=doc.company, remarks=_("Exact reversal of {0}").format(orig.name))
		refresh_event_pools(mirror)

		if flt(orig.value_delta) and map_diff:
			period = assert_posting_allowed(doc.company, doc.posting_date)
			scope = ScopeState(doc.company, orig.item_code, orig.warehouse)
			ipb = scope.load(period)
			ipb.reval_value = r2(flt(ipb.reval_value) + removal)
			recompute_closing(ipb)
			scope.save(ipb, source=(doc.doctype, doc.name))
			# ...and push the same delta through every LATER period's carryover,
			# exactly as the forward posting does. Without this the reversal
			# lands only in its own period: the original invoice-diff cascaded
			# forward, its reversal did not, and every later period stayed
			# overstated by the reversed amount - GL and the Period Balance
			# then disagree permanently (WA-0003-01 item 20 follow-up; found
			# replaying the client's MH #7 chain, where a reversed 100,000
			# invoice difference left the next period 100,000 high).
			_cascade_value_carryover(
				scope, period,
				qty_delta=0.0,
				value_delta=removal,
				source=(doc.doctype, doc.name),
			)
			# ...and mirror the original's stock-ledger row (DR-02), or core stock
			# reports keep the reversed amount forever
			from periodic_valuation.periodic_moving_average.kernel import write_value_sle
			write_value_sle(scope, ipb, source=(doc.doctype, doc.name, orig.source_detail_name),
				posting_date=doc.posting_date, value_delta=removal)

	_correct_settled_shares(doc, originals)


def _correct_settled_shares(doc, originals):
	"""DR-79 (2): a standard-cost value document (an invoice price difference,
	a landed cost) of a settled month, reversed in a later one, had its value
	shared by that month's settlement between consumption and ending stock.
	The consumption share is worked out again without it, as for a movement
	(StdEngine.correct_settled_consumption), item by item."""
	from periodic_valuation.periodic_standard_cost.engine import StdEngine

	scopes = {}
	for orig in originals:
		if orig.std_trans and orig.reason_code != "carry_revaluation":
			scopes.setdefault((orig.item_code, orig.warehouse or ""), []).append(orig)
	for (item, warehouse), rows in scopes.items():
		engine = StdEngine(doc.company, item, warehouse)
		if any(engine.is_period_locked(r.period_year, r.period_month) for r in rows):
			engine.correct_settled_consumption(rows, (doc.doctype, doc.name, rows[0].source_detail_name), doc.posting_date)
