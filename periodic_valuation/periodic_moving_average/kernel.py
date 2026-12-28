# Copyright (c) 2026, Quark Cyber Systems
# License: GNU General Public License v3. See license.txt

"""Periodic Moving Average posting kernel.

Flow per posting (single DB transaction with the voucher):
Normalize -> Validate (period open) -> Lock (IPB prev->current) -> Compute ->
Write (SME + IVE + IPB + SLE-compatible row + GL).

This kernel is the behavioral spec. The pure-Python simulator in
periodic_valuation.periodic_moving_average.reference reproduces the approved
sample-entries workbook and covers the receipt, issue, return, revaluation and
negative-stock paths; it does not carry transfers, the Stock Reconciliation
decomposition, or the rules ruled after it was written, so where the two
differ this file governs.
"""

import copy

import frappe
from frappe import _
from frappe.utils import flt, getdate, now_datetime

from periodic_valuation.shared.accounts import get_inventory_account, get_offset_account
from periodic_valuation.shared.immutable import KERNEL_FLAG
from periodic_valuation.shared.periods import assert_posting_allowed, get_open_period, get_period
from periodic_valuation.shared.settings import get_pma_setting, get_return_valuation

R = 6  # internal precision


def r6(x):
	return flt(x, R)


def r2(x):
	return flt(x, 2)


# --------------------------------------------------------------------- state
class ScopeState:
	"""Loads, locks and mutates the Inventory Period Balance rows for one
	valuation scope (company, item [, warehouse])."""

	def __init__(self, company, item_code, warehouse):
		self.company = company
		self.item_code = item_code
		self.include_warehouse = frappe.get_cached_value(
			"Item", item_code, "valuation_includes_warehouse"
		)
		self.warehouse = warehouse if self.include_warehouse else ""
		self.physical_warehouse = warehouse

	def _filters(self, year, month):
		return {
			"company": self.company,
			"item_code": self.item_code,
			"warehouse": self.warehouse or "",
			"period_year": year,
			"period_month": month,
		}

	def load(self, period, lock=True):
		"""Fetch the IPB row for an Inventory Period; row-lock it. A scope
		missing its row - a new item, or one not yet carried into an open
		month - first gets every open month's row (ensure_open_rows)."""
		filters = self._filters(period.period_year, period.period_month)
		name = frappe.db.get_value("Inventory Period Balance", filters, for_update=lock)
		if not name:
			self.ensure_open_rows(period)
			name = frappe.db.get_value("Inventory Period Balance", filters, for_update=lock)
		return frappe.get_doc("Inventory Period Balance", name)

	def ensure_open_rows(self, period=None):
		"""DR-68: a scope has a balance in every open month, from the moment
		it exists - the design's "opening FIXED at creation" needs the row to
		be there before anything posts into it. Rows are created oldest month
		first, each seeded from the scope's latest closing before it (zero for
		a new item), so a later posting into an earlier month always finds the
		later rows and appends to their Carryover. `period` (any state) is
		included. Returns the months created."""
		months = {(p.period_year, p.period_month): p for p in frappe.get_all("Inventory Period",
			filters={"company": self.company, "status": ("in", ("OPEN", "PREV_OPEN_UNSETTLED"))},
			fields=["name", "period_year", "period_month"])}
		if period is not None:
			months[(period.period_year, period.period_month)] = period
		created = []
		for key in sorted(months):
			if frappe.db.exists("Inventory Period Balance", self._filters(*key)):
				continue
			self._create_row(months[key])
			created.append(key)
		return created

	def _create_row(self, period):
		filters = self._filters(period.period_year, period.period_month)
		prev = self._previous_closing(period)
		frappe.flags[KERNEL_FLAG] = True
		try:
			doc = frappe.get_doc(
				{
					"doctype": "Inventory Period Balance",
					**filters,
					"opening_qty": prev["qty"],
					"opening_value": prev["value"],
					"closing_qty": prev["qty"],
					"closing_value": prev["value"],
					"moving_avg_price": prev["map"],
					"total_received_since_zero": prev["counter"],
					"is_negative": 1 if flt(prev["qty"]) < 0 else 0,
					"frozen_map": seeded_frozen_map(prev["qty"], prev["map"], prev["frozen_map"]),
				}
			).insert(ignore_permissions=True)
		finally:
			frappe.flags[KERNEL_FLAG] = False
		if frappe.get_cached_value("Item", self.item_code, "valuation_method") == "Periodic Standard Cost":
			from periodic_valuation.periodic_standard_cost.kernel import _stamp_standard_cost

			_stamp_standard_cost(self, doc.name, period)
		return doc.name

	def _previous_closing(self, period):
		# the latest row BEFORE `period`: a later month's row may already exist
		# (rows are created on a scope's first posting in a month), so the
		# period bound belongs in the query - filtering a limit-1 latest row
		# seeded a backdated month's missing row at zero
		row = frappe.db.sql(
			"""
			select closing_qty, closing_value, moving_avg_price,
				total_received_since_zero, is_negative, frozen_map
			from `tabInventory Period Balance`
			where company = %(company)s and item_code = %(item_code)s and warehouse = %(warehouse)s
				and (period_year < %(year)s or (period_year = %(year)s and period_month < %(month)s))
			order by period_year desc, period_month desc
			limit 1
			""",
			{
				"company": self.company, "item_code": self.item_code, "warehouse": self.warehouse or "",
				"year": period.period_year, "month": period.period_month,
			},
			as_dict=True,
		)
		if not row:
			return {"qty": 0, "value": 0, "map": 0, "counter": 0, "is_negative": 0, "frozen_map": 0}
		x = row[0]
		return {
			"qty": x.closing_qty, "value": x.closing_value, "map": x.moving_avg_price,
			"counter": x.total_received_since_zero, "is_negative": x.is_negative,
			"frozen_map": x.frozen_map,
		}

	def save(self, ipb, caused_by=None, movement_event=None, source=None):
		before = None
		if get_pma_setting(self.company, "enable_period_balance_audit_log"):
			before = frappe.get_doc("Inventory Period Balance", ipb.name).as_dict()
		frappe.flags[KERNEL_FLAG] = True
		try:
			ipb._kernel_allowed_update = True
			ipb.save(ignore_permissions=True)
			if before is not None:
				self._snapshot(before, ipb.as_dict(), caused_by, movement_event, source)
		finally:
			frappe.flags[KERNEL_FLAG] = False

	def _snapshot(self, before, after, caused_by, movement_event, source):
		group = frappe.generate_hash(length=12)
		bucket_fields = [
			"company", "item_code", "warehouse", "period_year", "period_month",
			"opening_qty", "opening_value", "carryover_qty", "carryover_value",
			"receipt_qty", "receipt_value", "issue_qty", "issue_value",
			"adjust_qty", "adjust_value", "reval_value", "prd_value",
			"closing_qty", "closing_value", "moving_avg_price",
			"total_received_since_zero", "is_negative", "frozen_map",
		]
		for image, data in (("Before", before), ("After", after)):
			frappe.get_doc(
				{
					"doctype": "Inventory Period Balance Snapshot",
					"snapshot_event_group": group,
					"image": image,
					"caused_by_event_id": caused_by,
					"movement_event_id": movement_event,
					"source_doctype": source and source[0],
					"source_docname": source and source[1],
					**{f: data.get(f) for f in bucket_fields},
				}
			).insert(ignore_permissions=True)


def recompute_closing(ipb):
	# reversed_from_previous: a standard-cost item's issues of an earlier
	# period that came back in this one (DR-74); 0 on a moving-average row
	ipb.closing_qty = r6(
		flt(ipb.opening_qty) + flt(ipb.carryover_qty) + flt(ipb.receipt_qty)
		- flt(ipb.issue_qty) + flt(ipb.adjust_qty) + flt(ipb.get("reversed_from_previous_qty"))
	)
	ipb.closing_value = r6(
		flt(ipb.opening_value) + flt(ipb.carryover_value) + flt(ipb.receipt_value)
		- flt(ipb.issue_value) + flt(ipb.adjust_value) + flt(ipb.reval_value) + flt(ipb.prd_value)
		+ flt(ipb.get("reversed_from_previous_value"))
	)
	if flt(ipb.closing_qty) > 0:
		ipb.moving_avg_price = r6(flt(ipb.closing_value) / flt(ipb.closing_qty))


# ------------------------------------------------------------------- writers
SYSTEM_REASONS = {"prd_split", "rounding_cleanup", "settlement", "settlement_reverse", "settlement_carry",
	"stranded_sweep", "carry_revaluation"}


def _derive_intent(reason):
	if reason == "cancellation":
		return "EXACT_REVERSAL_WITH_REFERENCE"
	if reason == "return_with_ref":
		return "RETURN_WITH_REFERENCE"
	if reason in SYSTEM_REASONS:
		return "SYSTEM_GENERATED"
	return "NEW_CURRENT_STD_MOVEMENT"


def _receipt_fx(controller):
	"""FX traceability (DR-28 m1): stamp the document conversion rate on receipt
	events, so the receipt-rate basis of a later IFRS split is recorded on the
	event itself. The invoice-difference path still reads the rate from the
	receipt when it posts; this stamp is the audit record of it."""
	rate = flt(controller.get("conversion_rate"))
	return rate if rate and rate != 1 else None


def _derive_expense_portion(reason, movement_type, value_delta, prd_amount):
	"""Signed P&L side of an event (positive = net debit to P&L).

	Derived from the same double-entry the GL legs follow: events whose offset
	is a P&L account mirror the inventory move; events offset to the balance
	sheet (GR/IR) carry no P&L side; negative-stock receipts put exactly the
	PRD component into P&L.
	"""
	if reason in ("receipt", "receipt_neg", "receipt_cross_zero"):
		return prd_amount                      # plain receipt: 0 (GR/IR)
	if reason in ("issue", "count_diff", "revaluation", "rounding_cleanup", "prd_split", "carry_revaluation"):
		return -flt(value_delta)               # offset account is P&L
	if reason in ("return_with_ref", "return_no_ref"):
		# sales return credits COGS; purchase return offsets GR/IR
		return -flt(value_delta) if movement_type == "return_in" else 0
	return 0                                   # transfers, settlement family


def write_events(scope, ipb, *, source, posting_date, movement_type, reason, qty_delta,
		value_delta, map_before, prd_amount=0, inventory_portion=None, expense_portion=None,
		fx_variance=0, reference_event=None, reversal_of=None, movement_reversal_of=None,
		caused_by=None, affects_map=0, stock_uom=None, exchange_rate_at_receipt=None):
	"""Insert the SME (when qty moves) + IVE pair; returns (sme_name, ive_name)."""
	# Every event row carries its inventory / P&L decomposition (client
	# approval comment 2, 2026-08-18: "populated in each relevant transaction,
	# not only in the LC transaction"). The two columns were designed as the
	# late-cost split's audit fields and stayed 0/0 on every other row, so a
	# finance reader saw "no split recorded" on issues, counts and
	# cancellations. inventory_portion is definitionally the event's net
	# inventory effect; expense_portion is derived from the event's own GL
	# shape unless the caller computed (LC/invoice-diff) or mirrored
	# (cancellation) a specific value. Display-only - no GL or balance change.
	if inventory_portion is None:
		inventory_portion = value_delta
	if expense_portion is None:
		expense_portion = _derive_expense_portion(reason, movement_type, value_delta, prd_amount)
	d = getdate(posting_date)
	frappe.flags[KERNEL_FLAG] = True
	try:
		sme_name = None
		if movement_type:
			sme = frappe.get_doc(
				{
					"doctype": "Stock Movement Event",
					"company": scope.company,
					"item_code": scope.item_code,
					"warehouse": scope.physical_warehouse,
					"period_year": d.year,
					"period_month": d.month,
					"posting_date": posting_date,
					"entry_date": now_datetime(),
					"source_doctype": source[0],
					"source_docname": source[1],
					"source_detail_name": source[2] if len(source) > 2 else None,
					"movement_type": movement_type,
					"qty_delta": qty_delta,
					"stock_uom": stock_uom,
					"reversal_of": movement_reversal_of if movement_type == "cancellation" else None,
				}
			).insert(ignore_permissions=True)
			sme_name = sme.name

		ive = frappe.get_doc(
			{
				"doctype": "Inventory Valuation Event",
				"company": scope.company,
				"item_code": scope.item_code,
				"warehouse": scope.physical_warehouse,
				"period_year": d.year,
				"period_month": d.month,
				"posting_date": posting_date,
				"entry_date": now_datetime(),
				"source_doctype": source[0],
				"source_docname": source[1],
				"source_detail_name": source[2] if len(source) > 2 else None,
				"reason_code": reason,
				"posting_intent": _derive_intent(reason),
				"qty_basis": abs(qty_delta) if qty_delta else 0,
				"value_delta": r2(value_delta),
				"inventory_portion": r2(inventory_portion),
				"expense_portion": r2(expense_portion),
				"prd_amount": r2(prd_amount),
				"fx_variance": r2(fx_variance),
				"exchange_rate_at_receipt": exchange_rate_at_receipt,
				"affects_map": affects_map,
				"map_before": map_before,
				"map_after": ipb.moving_avg_price,
				"map_frozen": ipb.is_negative,
				"movement_event_id": sme_name,
				"reference_receipt_event": reference_event,
				"reversal_of": reversal_of if reason == "cancellation" else None,
				"caused_by_event_id": caused_by,
			}
		).insert(ignore_permissions=True)
	finally:
		frappe.flags[KERNEL_FLAG] = False
	return sme_name, ive.name


def write_sle(controller, sle_dict, scope, ipb, value_delta, bin_absolute=None):
	"""SLE-compatible row so Bin, reports and reconciliations keep working."""
	args = dict(sle_dict)
	args.update(
		{
			"doctype": "Stock Ledger Entry",
			"posted_via_valuation_kernel": 1,
			"actual_qty": sle_dict.get("actual_qty"),
			"incoming_rate": sle_dict.get("incoming_rate") or 0,
			"valuation_rate": flt(ipb.moving_avg_price),
			"qty_after_transaction": flt(ipb.closing_qty),
			"stock_value": flt(ipb.closing_value),
			"stock_value_difference": r2(value_delta),
			"stock_queue": "[]",
		}
	)
	sle = frappe.get_doc(args)
	sle.flags.ignore_permissions = True
	sle.allow_negative_stock = True
	sle.via_landed_cost_voucher = False
	sle.insert()
	sle.submit()
	update_bin(scope, ipb, sle_dict.get("actual_qty") or 0, absolute=bin_absolute)
	return sle.name


def ensure_physical_warehouse(scope):
	"""Company-scope callers (SCV boundary restate, settlement absorb) hold no
	physical warehouse, so their value-only SLE mirror had nowhere to land.
	When the item's whole stock-ledger history sits in ONE warehouse - the
	normal single-store case - resolve it; otherwise leave the scope as-is
	and write through write_scope_value_sle, which shares the value over the
	warehouses."""
	if scope.physical_warehouse:
		return scope
	whs = frappe.get_all("Stock Ledger Entry",
		filters={"company": scope.company, "item_code": scope.item_code, "is_cancelled": 0},
		pluck="warehouse", distinct=True)
	if len(whs) == 1:
		scope.physical_warehouse = whs[0]
	return scope


def write_value_sle(scope, ipb, *, source, posting_date, value_delta, qty_delta=0.0,
		stock_uom=None):
	"""Zero-quantity SLE carrying a value-only movement (DR-02).

	Value events - invoice difference, landed cost, revaluation, count difference,
	FX - move inventory value without a receipt or issue. They already write the
	IVE, the IPB, the GL and the Bin, but without an SLE the ~30 core consumers
	that read the Stock Ledger (Stock Balance, Stock Ledger, Stock Analytics,
	Gross Profit, valuation-rate lookups) never see the value and under-report
	inventory by exactly the event amount.

	Mirrors core's own zero-qty convention (Landed Cost Voucher, Stock
	Reconciliation). Flagged `posted_via_valuation_kernel` so `process_sle()`
	early-exits and core never recomputes what the kernel already decided.
	"""
	if not scope.physical_warehouse:
		return None          # nothing to post against when no warehouse was supplied
	if not flt(value_delta) and not flt(qty_delta):
		return None

	voucher_type, voucher_no, voucher_detail_no = source
	args = {
		"doctype": "Stock Ledger Entry",
		"item_code": scope.item_code,
		"warehouse": scope.physical_warehouse,
		"company": scope.company,
		"posting_date": posting_date,
		"posting_time": frappe.utils.nowtime(),
		"voucher_type": voucher_type,
		"voucher_no": voucher_no,
		"voucher_detail_no": voucher_detail_no,
		"stock_uom": stock_uom or frappe.get_cached_value("Item", scope.item_code, "stock_uom"),
		"posted_via_valuation_kernel": 1,
		"is_adjustment_entry": 1,
		"actual_qty": flt(qty_delta),
		"incoming_rate": 0,
		"valuation_rate": flt(ipb.moving_avg_price),
		"qty_after_transaction": flt(ipb.closing_qty),
		"stock_value": flt(ipb.closing_value),
		"stock_value_difference": r2(value_delta),
		"stock_queue": "[]",
	}
	sle = frappe.get_doc(args)
	sle.flags.ignore_permissions = True
	sle.allow_negative_stock = True
	sle.via_landed_cost_voucher = False
	sle.insert()
	sle.submit()
	return sle.name


def write_scope_value_sle(scope, ipb, *, source, posting_date, value_delta, stock_uom=None, shares_as_of=None):
	"""write_value_sle for a value event of a whole valuation scope - a
	standard-cost revaluation or a settlement leg. A company-scope item whose
	stock sits in several warehouses has no one warehouse to carry the row, so
	the value is shared over the warehouses by the quantity each holds at the
	end of the posting date's month (or `shares_as_of`): each warehouse's value
	moves by its own units times the change, as its stock is valued - a
	revaluation dated on day 1 covers the month's receipts too. The totals
	are exact; the split is how core's per-warehouse reports show the item.
	Before, the row was skipped and the stock ledger fell
	behind the valuation ledger for good (client ticket TSK-2026-01150,
	09/12/2026: MH S74 held stock in two warehouses; its cost changes never
	reached the stock ledger and September could not close). Returns the
	rows written."""
	scope = ensure_physical_warehouse(scope)
	if scope.physical_warehouse or scope.include_warehouse:
		name = write_value_sle(scope, ipb, source=source, posting_date=posting_date,
			value_delta=value_delta, stock_uom=stock_uom)
		return [name] if name else []
	written = []
	as_of = shares_as_of or frappe.utils.get_last_day(posting_date)
	for warehouse, share in warehouse_value_shares(scope.company, scope.item_code, as_of, value_delta):
		part = copy.copy(scope)
		part.physical_warehouse = warehouse
		name = write_value_sle(part, ipb, source=source, posting_date=posting_date,
			value_delta=share, stock_uom=stock_uom)
		if name:
			written.append(name)
	return written


def warehouse_value_shares(company, item_code, day, amount):
	"""[(warehouse, share)] of `amount` by the quantity each warehouse holds
	of the item at the end of `day`; the rounding remainder goes to the
	warehouse holding the most. When the quantities net to zero (everything
	received was issued) there is no proportion: the whole amount goes to the
	warehouse of the latest movement, so a revaluation's paired in and out
	legs land together and net there."""
	amount = r2(amount)
	if not amount:
		return []
	held = {
		r.warehouse: flt(r.qty, 6)
		for r in frappe.db.sql("""SELECT warehouse, SUM(actual_qty) AS qty FROM `tabStock Ledger Entry`
			WHERE company = %s AND item_code = %s AND is_cancelled = 0 AND posting_date <= %s
			GROUP BY warehouse""", (company, item_code, getdate(day)), as_dict=True)
		if flt(r.qty, 6)
	}
	total = flt(sum(held.values()), 6)
	if held and abs(total) > 1e-6:
		largest = max(held, key=lambda w: (abs(held[w]), w))
		shares, rest = [], amount
		for warehouse in sorted(held):
			if warehouse != largest:
				share = r2(amount * held[warehouse] / total)
				shares.append((warehouse, share))
				rest = r2(rest - share)
		shares.append((largest, rest))
		return [(w, x) for w, x in shares if x]
	latest = frappe.db.sql("""SELECT warehouse FROM `tabStock Ledger Entry`
		WHERE company = %s AND item_code = %s AND is_cancelled = 0
		ORDER BY posting_date <= %s DESC, posting_date DESC, posting_time DESC, creation DESC
		LIMIT 1""", (company, item_code, getdate(day)))
	return [(latest[0][0], amount)] if latest else []


def _sync_bin_to_ledger(scope, qty_delta):
	"""Shift the Bin by qty_delta and refresh its value/rate from the LATEST
	IPB (so a backdated value event still reflects the current balance). Used
	by value-only postings (count / revaluation / landed cost / invoice-diff),
	which otherwise never touch the Bin and cause Bin<->IPB drift."""
	from erpnext.stock.utils import get_or_make_bin

	if not scope.physical_warehouse:
		return
	latest = frappe.get_all(
		"Inventory Period Balance",
		filters={"company": scope.company, "item_code": scope.item_code,
			"warehouse": scope.warehouse or ""},
		fields=["closing_value", "moving_avg_price"],
		order_by="period_year desc, period_month desc", limit=1,
	)
	if not latest:
		return
	bin_name = get_or_make_bin(scope.item_code, scope.physical_warehouse)
	new_qty = flt(frappe.db.get_value("Bin", bin_name, "actual_qty")) + flt(qty_delta)
	frappe.db.set_value("Bin", bin_name, {
		"actual_qty": new_qty,
		"valuation_rate": flt(latest[0].moving_avg_price),
		"stock_value": flt(latest[0].closing_value) if scope.include_warehouse
			else flt(new_qty * flt(latest[0].moving_avg_price), 2),
	}, update_modified=True)


def update_bin(scope, ipb, qty_delta, absolute=None):
	from erpnext.stock.utils import get_or_make_bin

	if not scope.physical_warehouse:
		return
	bin_name = get_or_make_bin(scope.item_code, scope.physical_warehouse)
	# `absolute` is the counted physical quantity for this warehouse - used by
	# Stock Reconciliation to SET the Bin (correcting any prior Bin<->IPB drift)
	# rather than applying a delta. Every other posting shifts the Bin by the
	# movement quantity, keeping the shadow row in step with the ledger.
	if absolute is not None:
		qty = flt(absolute)
	else:
		qty = flt(frappe.db.get_value("Bin", bin_name, "actual_qty")) + flt(qty_delta)
	values = {
		"actual_qty": qty,
		"valuation_rate": flt(ipb.moving_avg_price),
		# per-warehouse scope: bin value is exact; company scope: approximate
		# the shelf value at scope MAP (design: Bin reads from IPB)
		"stock_value": flt(ipb.closing_value) if scope.include_warehouse else flt(qty * flt(ipb.moving_avg_price), 2),
	}
	frappe.db.set_value("Bin", bin_name, values, update_modified=True)


def post_gl(controller, posting_date, legs, ive_name, remarks=None):
	"""legs: (account, signed_amount, against[, attribution]) - positive Dr,
	negative Cr. Posted on `controller`'s voucher; each leg carries the
	voucher row's attribution (PA-028, shared.event_gl)."""
	from periodic_valuation.shared.event_gl import post_event_gl

	post_event_gl(
		ive_name, legs, posting_date=posting_date, controller=controller,
		voucher=(controller.doctype, controller.name), company=controller.company,
		remarks=remarks or _("PMA valuation event {0}").format(ive_name),
	)


# ----------------------------------------------------------------- main entry
def post_via_pma_kernel(controller, sl_entries):
	"""Entry point for the fork's routing dispatch."""
	if controller.docstatus == 2:
		frappe.throw(
			_("Direct cancellation is blocked for Periodic Moving Average items. Use Create Cancellation."),
			title=_("Immutable Ledger"),
		)

	company = controller.company
	if controller.doctype == "Subcontracting Receipt":
		frappe.throw(
			_("Subcontracting is not supported for Periodic Moving Average items in this release."),
			title=_("Not Supported"),
		)
	if controller.doctype == "Stock Entry" and controller.get("add_to_transit"):
		frappe.throw(
			_("Stock-in-transit is not supported for periodic-valuation items in this release."),
			title=_("Not Supported"),
		)

	is_cancellation = bool(controller.get("is_cancellation"))
	is_return = bool(controller.get("is_return"))

	_guard_rejected_qty(controller)

	# DR-17 idempotency: a re-entered voucher must not double-post
	from periodic_valuation.shared.routing import rows_to_post

	# deterministic lock order: sort by scope key then posting date
	entries = sorted(
		rows_to_post(controller, sl_entries),
		key=lambda s: (s.get("item_code"), s.get("warehouse") or "", str(s.get("posting_date"))),
	)
	if not entries:
		return

	if controller.doctype == "Stock Reconciliation":
		for sle in entries:
			scope = ScopeState(company, sle.get("item_code"), sle.get("warehouse"))
			period = assert_posting_allowed(company, sle.get("posting_date"))
			_post_reconciliation(controller, scope, period, sle)
		return

	_stamp_document_intent(controller, is_cancellation, is_return)
	transfer_pairs, entries = _pair_transfers(controller, entries)
	for out_sle, in_sle in transfer_pairs:
		_post_transfer(controller, out_sle, in_sle)

	for sle in entries:
		scope = ScopeState(company, sle.get("item_code"), sle.get("warehouse"))
		posting_date = sle.get("posting_date")
		period = assert_posting_allowed(company, posting_date)
		open_period = get_open_period(company)

		if _is_backdated(period, open_period):
			_post_backdated(controller, scope, period, open_period, sle, is_return)
		else:
			_post_current(controller, scope, period, sle, is_cancellation, is_return)


def _is_backdated(period, open_period):
	"""A posting into the PREV_OPEN_UNSETTLED month while a later month is open:
	it books in its own month and carries into the open one."""
	return not (period.status == "OPEN" or not open_period or period.name == open_period.name)


def _guard_rejected_qty(controller):
	"""Rejected-warehouse receipts are unsupported for kernel items in this
	release: a zero-rate rejected receipt entering a company-level scope would
	dilute MAP. Quality-inspection stock is treated as regular stock (signed
	plan scope declaration)."""
	kernel_map = frappe.get_hooks("valuation_kernels")
	from erpnext.stock.utils import get_valuation_method

	for row in controller.get("items") or []:
		if (
			flt(row.get("rejected_qty"))
			and row.get("item_code")
			and get_valuation_method(row.item_code, controller.get("company")) in kernel_map
		):
			frappe.throw(
				_(
					"Row {0}: rejected quantity is not supported for periodic-valuation item {1} in this "
					"release. Receive the full quantity and post a return or count for rejects."
				).format(row.idx, row.item_code),
				title=_("Rejected Qty Not Supported"),
			)


def _post_reconciliation(controller, scope, period, sle):
	"""Stock Reconciliation = the cutover / correction lever (signed plan).

	SR rows carry ABSOLUTE targets (qty_after_transaction, valuation_rate),
	not deltas. The kernel decomposes them into up to two immutable events:
	a quantity adjustment at the target rate (count_gain / count_loss) and a
	residual revaluation so closing value lands exactly on qty x rate.
	Offset account: the reconciliation's expense/difference account.
	"""
	ipb = scope.load(period)
	source = (controller.doctype, controller.name, sle.get("voucher_detail_no"))
	posting_date = sle.get("posting_date")
	map_before = flt(ipb.moving_avg_price)

	current_qty = flt(ipb.closing_qty)
	current_value = flt(ipb.closing_value)
	# A reconciliation row targets ONE warehouse's PHYSICAL quantity. For a
	# company-scope item with stock in several warehouses, comparing the target
	# against the SCOPE total posted garbage: setting a warehouse holding 60 to
	# a counted 55 (with 40 elsewhere) read as a -45 adjustment for a real loss
	# of 5 (client approval comment 1, 2026-08-18). Valuation of the delta
	# stays at the scope rate - quantity is physical, value is scope.
	from periodic_valuation.periodic_moving_average.api import get_physical_qty

	physical_qty = get_physical_qty(scope.item_code, scope.physical_warehouse, posting_date)
	target_qty = flt(sle.get("qty_after_transaction")) if sle.get("qty_after_transaction") is not None else physical_qty
	has_rate = sle.get("valuation_rate") not in (None, "")
	rate = flt(sle.get("valuation_rate")) if has_rate else (map_before or 0)
	# Core SR auto-fills valuation_rate from the prefill on every row, so
	# has_rate alone cannot mean "the user wants a re-price" - only a rate that
	# DIFFERS from the scope's current rate does. The prefill rate equals the
	# scope rate by construction, so an untouched row reconciles quantity only.
	scope_rate = flt(ipb.frozen_map) if ipb.is_negative else map_before
	reprice = has_rate and abs(flt(rate) - scope_rate) > 1e-4
	scope_spans_other_warehouses = abs(flt(current_qty) - flt(physical_qty)) > 1e-6
	if reprice and scope_spans_other_warehouses:
		# a rate re-prices the WHOLE valuation scope; forcing scope value to
		# one warehouse's qty x rate while other warehouses hold stock would
		# corrupt the shared MAP. Value corrections on a multi-warehouse
		# company scope go through Stock Revaluation (scope-level by design).
		frappe.throw(
			_(
				"Row for {0}: a valuation rate cannot be set here - the item is valued at "
				"company scope and other warehouses hold {1} of its {2} on hand. Reconcile "
				"the quantity only, and use Stock Revaluation for value corrections."
			).format(scope.item_code, flt(current_qty - physical_qty), flt(current_qty)),
			title=_("Scope-Level Value"),
		)
	target_value = r2(target_qty * rate) if reprice else r2(current_value + (target_qty - physical_qty) * rate)

	qty_delta = r6(target_qty - physical_qty)
	offset = _reconciliation_offset_account(controller, sle)
	inventory_account = get_inventory_account(scope.company, scope.item_code, scope.physical_warehouse)
	total_delta = 0.0
	last_ive = None

	if qty_delta:
		# A count difference is valued at the CURRENT period MAP (frozen MAP
		# while negative) and never moves MAP - the rate change, if any, is
		# entirely the revaluation residual below. Valuing the count at the
		# TARGET rate overstated the count leg and understated the
		# revaluation by qty x (target - MAP), and moved MAP on a count
		# event, which the design forbids (client meeting 2026-08-12,
		# MAT-RECO-2026-00010: 500 x 1,000 posted where 500 x 996 belongs).
		count_rate = flt(ipb.frozen_map) if ipb.is_negative else map_before
		qty_value = r2(qty_delta * count_rate)
		ipb.adjust_qty = r6(flt(ipb.adjust_qty) + qty_delta)
		ipb.adjust_value = r6(flt(ipb.adjust_value) + qty_value)
		recompute_closing(ipb)
		if not ipb.is_negative and flt(ipb.closing_qty) > 0:
			ipb.moving_avg_price = map_before  # count never moves MAP
		sme, last_ive = write_events(
			scope, ipb, source=source, posting_date=posting_date,
			movement_type="count_gain" if qty_delta > 0 else "count_loss",
			reason="count_diff", qty_delta=qty_delta, value_delta=qty_value,
			map_before=map_before, affects_map=0,
			stock_uom=sle.get("stock_uom"),
		)
		post_gl(
			controller, posting_date,
			[(inventory_account, qty_value, offset), (offset, -qty_value, inventory_account)],
			last_ive,
		)
		total_delta += qty_value

	residual = r2(target_value - flt(ipb.closing_value))
	if residual:
		if flt(ipb.closing_qty) <= 0:
			frappe.throw(
				_("Row for {0}: cannot set a valuation rate on zero/negative stock.").format(scope.item_code)
			)
		ipb.reval_value = r6(flt(ipb.reval_value) + residual)
		recompute_closing(ipb)
		__, last_ive = write_events(
			scope, ipb, source=source, posting_date=posting_date,
			movement_type=None, reason="revaluation", qty_delta=0,
			value_delta=residual, map_before=map_before, affects_map=1,
		)
		post_gl(
			controller, posting_date,
			[(inventory_account, residual, offset), (offset, -residual, inventory_account)],
			last_ive,
		)
		total_delta += residual

	if reprice and flt(ipb.closing_qty) > 0:
		ipb.moving_avg_price = rate
	_freeze_check(ipb)
	scope.save(ipb, caused_by=last_ive, source=source)

	# Backdated reconciliation: every LATER period's carryover must absorb the
	# same qty/value delta, exactly as receipts, issues and value events do -
	# otherwise the next period's opening no longer chains from this period's
	# closing and period close refuses (client meeting 2026-08-12; MH #9:
	# July closed 3,000/2,988,930 while August still carried 1,490/1,370,800).
	_cascade_value_carryover(
		scope, period, qty_delta=qty_delta, value_delta=total_delta, source=source,
	)

	sle_row = dict(sle)
	sle_row["actual_qty"] = qty_delta
	# a reconciliation SETS the counted physical quantity for this warehouse,
	# so the Bin is written to the absolute target (not shifted by the delta) -
	# this is the lever that erases any prior Bin<->IPB drift.
	write_sle(controller, sle_row, scope, ipb, total_delta, bin_absolute=target_qty)
	maybe_rounding_cleanup(controller, scope, ipb, source, posting_date, qty_scale=qty_delta)


def _reconciliation_offset_account(controller, sle):
	detail = sle.get("voucher_detail_no")
	for row in controller.get("items") or []:
		if row.name == detail and row.get("expense_account"):
			return row.get("expense_account")
	return controller.get("expense_account") or frappe.get_cached_value(
		"Company", controller.company, "stock_adjustment_account"
	)


def _stamp_document_intent(controller, is_cancellation, is_return):
	"""Visible, immutable classification on the source document - derived from
	the action taken (Create Cancellation / Return / plain), never user-picked."""
	intent = (
		"EXACT_REVERSAL_WITH_REFERENCE" if is_cancellation
		else "RETURN_WITH_REFERENCE" if (is_return and controller.get("return_against"))
		else "NEW_CURRENT_STD_MOVEMENT"
	)
	if controller.meta.has_field("posting_intent") and controller.get("posting_intent") != intent:
		frappe.db.set_value(controller.doctype, controller.name, "posting_intent", intent,
			update_modified=False)


def _pair_transfers(controller, entries):
	"""Detect two-leg transfers (same voucher row, one negative + one positive
	SLE) and split them from the normal flow."""
	if controller.doctype != "Stock Entry" or controller.get("is_cancellation"):
		return [], entries

	by_detail = {}
	for sle in entries:
		by_detail.setdefault(sle.get("voucher_detail_no"), []).append(sle)

	pairs, singles = [], []
	for group in by_detail.values():
		if len(group) == 2 and flt(group[0].get("actual_qty")) * flt(group[1].get("actual_qty")) < 0:
			out_sle = min(group, key=lambda s: flt(s.get("actual_qty")))
			in_sle = max(group, key=lambda s: flt(s.get("actual_qty")))
			pairs.append((out_sle, in_sle))
		else:
			singles.extend(group)
	return pairs, singles


def _post_transfer(controller, out_sle, in_sle):
	"""Warehouse transfer of a kernel item.

	Company-scope items (valuation_includes_warehouse OFF): physical-only -
	movement events on both legs, one value-neutral IVE, no GL (signed plan).
	Warehouse-scope items (ON): issue at the source scope's MAP, receipt into
	the destination scope at that unit cost; GL moves value between the two
	inventory accounts. Dated in the previous open month, each leg also carries
	into the open month by the backdated issue/receipt rules (MAP-Warehouse-001):
	the out-leg as a DR-46 issue carry, the in-leg as a receipt carry.
	"""
	company = controller.company
	item_code = out_sle.get("item_code")
	qty = flt(in_sle.get("actual_qty"))
	posting_date = out_sle.get("posting_date")
	period = assert_posting_allowed(company, posting_date)
	source = (controller.doctype, controller.name, out_sle.get("voucher_detail_no"))
	include_wh = frappe.get_cached_value("Item", item_code, "valuation_includes_warehouse")
	open_period = get_open_period(company)
	backdated = _is_backdated(period, open_period)

	if not include_wh:
		scope = ScopeState(company, item_code, out_sle.get("warehouse"))
		ipb = scope.load(period)
		# nothing to carry, but the SLE and Bin show the open month
		ipb_now = scope.load(open_period) if backdated else ipb
		map_before = flt(ipb.moving_avg_price)
		# quantity is scope-neutral; record both physical legs for audit
		for sle, movement in ((out_sle, "transfer_out"), (in_sle, "transfer_in")):
			scope.physical_warehouse = sle.get("warehouse")
			sme, ive = write_events(
				scope, ipb, source=source, posting_date=posting_date,
				movement_type=movement, reason="transfer",
				qty_delta=flt(sle.get("actual_qty")), value_delta=0,
				map_before=map_before, stock_uom=sle.get("stock_uom"),
			)
			write_sle(controller, sle, scope, ipb_now, 0)
		scope.save(ipb, caused_by=ive, movement_event=sme, source=source)
		return

	# warehouse-scope: two independent scopes, value moves at source MAP
	out_scope = ScopeState(company, item_code, out_sle.get("warehouse"))
	in_scope = ScopeState(company, item_code, in_sle.get("warehouse"))
	# lock order: previous then current, as _post_backdated
	ipb_out = out_scope.load(period)
	ipb_in = in_scope.load(period)
	cur_out = out_scope.load(open_period) if backdated else None
	cur_in = in_scope.load(open_period) if backdated else None
	out_account = get_inventory_account(company, item_code, out_sle.get("warehouse"))
	in_account = get_inventory_account(company, item_code, in_sle.get("warehouse"))

	rate = flt(ipb_out.frozen_map) if ipb_out.is_negative else flt(ipb_out.moving_avg_price)
	value = r2(qty * rate)

	map_before_out = flt(ipb_out.moving_avg_price)
	ipb_out.issue_qty = r6(flt(ipb_out.issue_qty) + qty)
	ipb_out.issue_value = r6(flt(ipb_out.issue_value) + value)
	recompute_closing(ipb_out)
	_pin_map(ipb_out, map_before_out)  # the outbound leg is an issue at source MAP
	_freeze_check(ipb_out)
	sme_out, ive_out = write_events(
		out_scope, ipb_out, source=source, posting_date=posting_date,
		movement_type="transfer_out", reason="transfer", qty_delta=-qty,
		value_delta=-value, map_before=map_before_out, stock_uom=out_sle.get("stock_uom"),
	)
	out_scope.save(ipb_out, caused_by=ive_out, movement_event=sme_out, source=source)
	if backdated:
		# the prior month's zero-qty cleanup moves its closing value, so it
		# runs before the carry and the carry includes it
		value_before = flt(ipb_out.closing_value)
		maybe_rounding_cleanup(controller, out_scope, ipb_out, source, posting_date, qty_scale=qty)
		carried = r6(value + value_before - flt(ipb_out.closing_value))
		absorb_out = _carry_issue_into_open(controller, out_scope, cur_out, open_period, -qty, carried,
			ive_out, out_account, source)
		write_sle(controller, out_sle, out_scope, cur_out, -value + absorb_out)
	else:
		write_sle(controller, out_sle, out_scope, ipb_out, -value)

	map_before_in = flt(ipb_in.moving_avg_price)
	in_was_negative = bool(ipb_in.is_negative)
	result = _apply_receipt(ipb_in, qty, rate)
	sme_in, ive_in = write_events(
		in_scope, ipb_in, source=source, posting_date=posting_date,
		movement_type="transfer_in", reason="transfer", qty_delta=qty,
		value_delta=result["net_to_inventory"], map_before=map_before_in,
		prd_amount=result["prd"], affects_map=1, stock_uom=in_sle.get("stock_uom"),
	)
	in_scope.save(ipb_in, caused_by=ive_in, movement_event=sme_in, source=source)
	# the in-leg is a receipt at the source's unit cost: into negative stock
	# it carries a price difference like any other receipt (DR-60)
	post_gl(controller, posting_date, _receipt_legs(in_scope, result, in_account, out_account), ive_in)
	if backdated:
		absorb_in = _carry_receipt_into_open(controller, in_scope, cur_in, open_period, qty, rate, result,
			in_was_negative, ive_in, in_account, source)
		write_sle(controller, in_sle, in_scope, cur_in, result["net_to_inventory"] + absorb_in)
	else:
		write_sle(controller, in_sle, in_scope, ipb_in, result["net_to_inventory"])

	if not backdated:
		maybe_rounding_cleanup(controller, out_scope, ipb_out, source, posting_date, qty_scale=qty)


def _classify(controller, sle, is_cancellation, is_return):
	qty = flt(sle.get("actual_qty"))
	if is_cancellation:
		return "cancellation"
	if is_return:
		return "return_in" if qty > 0 else "return_out"
	return "receipt" if qty > 0 else "issue"


def _post_current(controller, scope, period, sle, is_cancellation, is_return):
	ipb = scope.load(period)
	kind = _classify(controller, sle, is_cancellation, is_return)
	qty = flt(sle.get("actual_qty"))
	source = (controller.doctype, controller.name, sle.get("voucher_detail_no"))
	posting_date = sle.get("posting_date")
	map_before = flt(ipb.moving_avg_price)

	inventory_account = get_inventory_account(scope.company, scope.item_code, scope.physical_warehouse)
	srbnb = frappe.get_cached_value("Company", scope.company, "stock_received_but_not_billed")
	expense = _voucher_expense_account(controller, sle) or srbnb

	if kind == "receipt":
		rate = flt(sle.get("incoming_rate"))
		if controller.doctype == "Stock Entry":
			# SE receipts offset the row/item expense chain, not GR/IR
			srbnb = _voucher_expense_account(controller, sle) or srbnb
		result = _apply_receipt(ipb, qty, rate)
		sme, ive = write_events(
			scope, ipb, source=source, posting_date=posting_date,
			movement_type="receipt", reason=result["reason"], qty_delta=qty,
			value_delta=result["net_to_inventory"], map_before=map_before,
			prd_amount=result["prd"], affects_map=1, stock_uom=sle.get("stock_uom"),
			exchange_rate_at_receipt=_receipt_fx(controller),
		)
		legs = _receipt_legs(scope, result, inventory_account, srbnb)
		scope.save(ipb, caused_by=ive, movement_event=sme, source=source)
		write_sle(controller, sle, scope, ipb, result["net_to_inventory"])
		post_gl(controller, posting_date, legs, ive)

	elif kind == "issue":
		rate = flt(ipb.frozen_map) if ipb.is_negative else flt(ipb.moving_avg_price)
		if not get_pma_setting(scope.company, "negative_stock_allowed") and flt(ipb.closing_qty) + qty < 0:
			frappe.throw(
				_("Insufficient stock for {0}: negative stock is not allowed.").format(scope.item_code),
				title=_("Negative Stock Blocked"),
			)
		issue_value = r2(-qty * rate)  # qty is negative
		ipb.issue_qty = r6(flt(ipb.issue_qty) - qty)
		ipb.issue_value = r6(flt(ipb.issue_value) + issue_value)
		recompute_closing(ipb)
		_pin_map(ipb, map_before)  # an issue never moves the MAP
		_freeze_check(ipb)
		sme, ive = write_events(
			scope, ipb, source=source, posting_date=posting_date,
			movement_type="issue", reason="issue", qty_delta=qty,
			value_delta=-issue_value, map_before=map_before, stock_uom=sle.get("stock_uom"),
		)
		scope.save(ipb, caused_by=ive, movement_event=sme, source=source)
		write_sle(controller, sle, scope, ipb, -issue_value)
		post_gl(
			controller, posting_date,
			[(expense, issue_value, inventory_account), (inventory_account, -issue_value, expense)],
			ive,
		)

	elif kind in ("return_in", "return_out"):
		value, ive = _book_return(controller, scope, ipb, sle, source, posting_date, inventory_account, srbnb, expense)
		write_sle(controller, sle, scope, ipb, value)

	elif kind == "cancellation":
		_post_cancellation(controller, scope, period, ipb, sle, source, inventory_account, expense)

	maybe_rounding_cleanup(controller, scope, ipb, source, posting_date, qty_scale=qty)


def _book_return(controller, scope, ipb, sle, source, posting_date, inventory_account, srbnb, expense):
	"""A return's own booking on `ipb` - the period it is dated in - with its
	events and GL; returns (value, event). The SLE is the caller's: a
	current-period return writes it on the same period, a backdated one
	(meeting 19/10/2026) on the open period it carries into."""
	qty = flt(sle.get("actual_qty"))
	map_before = flt(ipb.moving_avg_price)
	policy = get_return_valuation(scope.company, controller.doctype)
	# Whether the return is valued at the ORIGINAL cost is decided by the
	# policy, not by whether the original event row could be located:
	# _original_rate falls back to the return row's own rate (copied from the
	# original document) when the event lookup misses, and that is still a
	# with-reference valuation. The MAP rule below keys on this, so it must
	# not be conflated with `reference_event` being found.
	valued_at_reference = policy == "With Reference" and bool(controller.get("return_against"))
	prd = 0.0
	if valued_at_reference:
		rate, reference_event, prd_per_unit = _original_rate(controller, sle)
		# a receipt into negative stock (or one crossing zero) put only the
		# frozen-MAP share into inventory and its price difference to PRD
		# (MAP-002, DR-60); the return reverses it unit for unit: the offset at
		# the original rate, inventory at the receipt's inventory rate, the
		# price difference back out of PRD (client ticket TSK-2026-00994)
		prd = r2(qty * prd_per_unit) if qty < 0 else 0.0
	else:
		rate, reference_event = (flt(ipb.frozen_map) if ipb.is_negative else flt(ipb.moving_avg_price)), None
	gross = r2(qty * rate)  # signed with qty; the offset (GR/IR or expense)
	value = r2(gross - prd)  # the inventory effect
	# Net returns against their ORIGIN bucket (WA-0003-01 item 6, "same
	# behaviour STD"): a purchase return reverses a receipt, so it nets
	# down the In/receipt side; a sales return reverses an issue, so it
	# nets down the Out/issue side. This mirrors STD's PR in_flag / SR
	# out_flag. Closing qty/value, MAP and GL are unchanged - only the
	# period-balance In/Out breakdown differs (previously returns were
	# bucketed by physical direction, inflating the wrong side).
	if qty > 0:
		# sales return (goods in) -> reduce net issues (Out)
		ipb.issue_qty = r6(flt(ipb.issue_qty) - qty)
		ipb.issue_value = r6(flt(ipb.issue_value) - value)
	else:
		# purchase return (goods out) -> reduce net receipts (In). The receipt
		# bucket carried the GROSS value of a receipt into negative stock, its
		# price difference in the PRD bucket - mirror both (as a cancellation)
		ipb.receipt_qty = r6(flt(ipb.receipt_qty) + qty)
		ipb.receipt_value = r6(flt(ipb.receipt_value) + gross)
		if prd:
			ipb.prd_value = r6(flt(ipb.prd_value) - prd)
		# ...and the since-zero counter, which measures the SAME receipts
		# (WA-0003-01 item 7). Once a purchase return nets down the receipt
		# bucket, leaving the counter untouched makes the Period Balance
		# contradict itself: receipt_qty says 800 received while
		# total_received_since_zero says 1,000 for the same movements, so
		# the audited receiving history would include goods that went back
		# to the supplier. Floored at zero - a return can
		# never imply negative receipts. A SALES return is deliberately not
		# counted here: it reverses an issue, so it never entered this
		# counter in the first place.
		ipb.total_received_since_zero = r6(
			max(0.0, flt(ipb.total_received_since_zero) + qty)
		)
	recompute_closing(ipb)
	if not valued_at_reference:
		# valued at the current MAP, so it cannot move it (signed plan,
		# Return without Reference); a return
		# at the original cost re-blends like a receipt and does move it
		_pin_map(ipb, map_before)
	_freeze_check(ipb)
	reason = "return_with_ref" if reference_event else "return_no_ref"
	movement = "return_in" if qty > 0 else "return_out"
	offset = expense if movement == "return_in" else srbnb
	sme, ive = write_events(
		scope, ipb, source=source, posting_date=posting_date,
		movement_type=movement, reason=reason, qty_delta=qty, value_delta=value,
		map_before=map_before, reference_event=reference_event, prd_amount=prd,
		affects_map=1 if reference_event else 0, stock_uom=sle.get("stock_uom"),
	)
	scope.save(ipb, caused_by=ive, movement_event=sme, source=source)
	legs = [(inventory_account, value, offset)]
	if prd:
		prd_account = get_offset_account(scope.company, scope.item_code, scope.physical_warehouse, "prd")
		legs.append((prd_account, prd, offset))
	legs.append((offset, -gross, inventory_account))
	post_gl(controller, posting_date, legs, ive)
	return value, ive


def _receipt_legs(scope, result, inventory_account, offset_account):
	"""GL legs of a receipt: inventory at the net amount, the price difference
	of a receipt into negative stock to PRD, the offset at the gross amount -
	one entry, inventory never moved twice (MAP-002, DR-60). The offset is
	GR/IR for a purchase and the source inventory for a warehouse transfer;
	legs on the same account are combined, so a transfer between warehouses
	sharing one inventory account posts only its price difference."""
	legs = [(inventory_account, result["net_to_inventory"], offset_account)]
	if result["prd"]:
		prd_account = get_offset_account(scope.company, scope.item_code, scope.physical_warehouse, "prd")
		legs.append((prd_account, result["prd"], offset_account))
	legs.append((offset_account, -result["receipt_value"], inventory_account))
	combined = {}
	for account, amount, __ in legs:
		combined[account] = r2(combined.get(account, 0.0) + amount)
	return [
		(account, amount, ", ".join(a for a, x in combined.items() if x * amount < 0))
		for account, amount in combined.items()
	]


def _apply_receipt(ipb, qty, rate):
	"""Receipt math on the IPB row - mirrors reference kernel receipt()."""
	receipt_value = r2(qty * rate)
	closing = flt(ipb.closing_qty)

	if closing >= 0:
		ipb.receipt_qty = r6(flt(ipb.receipt_qty) + qty)
		ipb.receipt_value = r6(flt(ipb.receipt_value) + receipt_value)
		ipb.total_received_since_zero = r6(flt(ipb.total_received_since_zero) + qty)
		recompute_closing(ipb)
		return {"reason": "receipt", "receipt_value": receipt_value, "net_to_inventory": receipt_value, "prd": 0}

	frozen = flt(ipb.frozen_map)
	if closing + qty <= 0:
		prd = r2((rate - frozen) * qty)
		net = r2(receipt_value - prd)  # = qty x frozen; exact against the one GL entry
		ipb.receipt_qty = r6(flt(ipb.receipt_qty) + qty)
		ipb.receipt_value = r6(flt(ipb.receipt_value) + receipt_value)
		ipb.prd_value = r6(flt(ipb.prd_value) - prd)
		ipb.total_received_since_zero = r6(flt(ipb.total_received_since_zero) + qty)
		recompute_closing(ipb)
		# Landing exactly on zero ends the negative excursion: clear the frozen
		# state and reset the since-zero counter. MAP is deliberately NOT touched
		# - it stays at the previous (frozen) value until a real crossing receipt
		# re-prices the pool (WA-0003-01 item 22).
		_freeze_check(ipb)
		return {"reason": "receipt_neg", "receipt_value": receipt_value, "net_to_inventory": net, "prd": prd}

	clearing = r6(-closing)
	excess = r6(qty - clearing)
	prd = r2((rate - frozen) * clearing)
	net = r2(receipt_value - prd)  # = clearing x frozen + excess x rate
	ipb.receipt_qty = r6(flt(ipb.receipt_qty) + qty)
	ipb.receipt_value = r6(flt(ipb.receipt_value) + receipt_value)
	ipb.prd_value = r6(flt(ipb.prd_value) - prd)
	ipb.total_received_since_zero = excess  # fresh cycle
	ipb.is_negative = 0
	ipb.frozen_map = 0
	recompute_closing(ipb)
	ipb.moving_avg_price = rate  # RESET to the crossing receipt's price
	return {"reason": "receipt_cross_zero", "receipt_value": receipt_value, "net_to_inventory": net, "prd": prd}


def _cascade_value_carryover(scope, period, *, qty_delta, value_delta, source):
	"""Propagate a backdated value/count adjustment into every later period's
	carryover buckets so the materialized balance chain stays consistent
	(WA-0003-01 item 8). No-op when the event is in the latest period."""
	if not (flt(qty_delta) or flt(value_delta)):
		return
	later = frappe.get_all(
		"Inventory Period Balance",
		filters={"company": scope.company, "item_code": scope.item_code,
			"warehouse": scope.warehouse or ""},
		fields=["name", "period_year", "period_month"],
	)
	later = sorted(
		(x for x in later
			if (x.period_year, x.period_month) > (period.period_year, period.period_month)),
		key=lambda x: (x.period_year, x.period_month),
	)
	for row in later:
		ipb = frappe.get_doc("Inventory Period Balance", row.name)
		ipb.carryover_qty = r6(flt(ipb.carryover_qty) + flt(qty_delta))
		ipb.carryover_value = r6(flt(ipb.carryover_value) + flt(value_delta))
		recompute_closing(ipb)
		_freeze_check(ipb)
		scope.save(ipb, source=source)


def _guard_positive_value(ipb, item_code, reason):
	"""Block a value-only posting that would drive inventory value negative
	while positive stock remains - that produces a negative moving average,
	which is never valid (WA-0003-01 item 14). Genuine negative *stock* (qty
	< 0 with frozen MAP) is a separate, supported case and is not caught here.
	"""
	if flt(ipb.closing_qty) > 0 and flt(ipb.closing_value) < 0:
		frappe.throw(
			_(
				"This {0} would make {1}'s inventory value negative ({2}) while "
				"{3} units are still in stock, producing a negative moving average. "
				"Posting is blocked - correct the cost or quantity first."
			).format(
				reason.replace("_", " "), item_code,
				flt(ipb.closing_value, 2), flt(ipb.closing_qty),
			),
			title=_("Negative Valuation Blocked"),
		)


def _pin_map(ipb, map_before):
	"""Hold the MAP for an event the design says never moves it.

	`recompute_closing` derives MAP = closing_value / closing_qty, but
	closing_value is carried at GL precision (the issue leg is rounded to 2dp so
	it equals the posted amount). Re-deriving the MAP from that rounded figure
	nudges it: an issue of 20 against a MAP of 13.333333 leaves 13.333308, and 7
	of 11 issue quantities moved a MAP that the signed plan fixes as unchanged
	on issues and on returns without reference. The drift accumulates over
	every issue and makes the MAP
	irreproducible from the documented formula.

	Counts and reconciliations already pin the MAP this way; issues and
	returns-without-reference now follow the same rule.
	"""
	if flt(ipb.closing_qty) > 0:
		ipb.moving_avg_price = r6(map_before)


def seeded_frozen_map(closing_qty, moving_avg_price, frozen_map):
	"""Frozen MAP of a balance seeded from an earlier closing, by the same
	rule _freeze_check applies after every posting (DR-61): negative - the
	frozen MAP it carries; at zero - the retained MAP (display); positive -
	0. An older row written before DR-61 may hold 0 at zero quantity; the
	seed does not copy that forward."""
	if flt(closing_qty) < 0:
		return flt(frozen_map)
	if flt(closing_qty) == 0:
		return flt(moving_avg_price)
	return 0.0


def _freeze_check(ipb):
	if flt(ipb.closing_qty) < 0 and not ipb.is_negative:
		ipb.is_negative = 1
		ipb.frozen_map = flt(ipb.moving_avg_price)
		# the quantity just went through zero on its way down: nothing has been
		# received since (DR-70, client tickets STD-022 / TSK-2026-00981, MH
		# #63 showed 15 at -15). Receipts while negative add from here; a
		# crossing receipt restarts at its excess (_apply_receipt)
		ipb.total_received_since_zero = 0
	elif flt(ipb.closing_qty) >= 0:
		ipb.is_negative = 0
		ipb.frozen_map = 0
	if flt(ipb.closing_qty) == 0:
		ipb.total_received_since_zero = 0
		# a scope at zero keeps its MAP, and Frozen MAP shows it (MAP-003, DR-61);
		# pricing reads frozen_map only while is_negative, so this is display
		ipb.frozen_map = flt(ipb.moving_avg_price)


def maybe_rounding_cleanup(controller, scope, ipb, source, posting_date, qty_scale=0):
	"""Mandatory zero-qty cleanup (signed plan): when closing_qty hits 0 with a
	residual value within tolerance, clear it to Stock Rounding Adjustment. The
	MAP is retained (see below). Called from the receipt, issue, transfer and
	reconciliation paths.

	Residuals LARGER than that are deliberately not swept here: they are real
	amounts, not rounding, and the Apr-22 rule forbids writing anything off
	automatically. `period_close.assert_no_stranded_value` refuses to close the
	period while one exists, so it is surfaced instead of buried.
	"""
	if flt(ipb.closing_qty) != 0:
		return
	# WA-0003-01 #17: measure the residual at FULL stored precision (r6). The
	# earlier r2() here rounded sub-cent residuals (e.g. -0.0015 left by an
	# r6 issue at a repeating-decimal MAP) to 0.00, so they were never
	# cleaned; the next receipt then blended against the leftover and the
	# fresh MAP came out 399.9995 instead of the receipt price 400 (client's
	# IPB co9dsrrq3p). GL legs are only posted when the residual is
	# representable at GL precision - a sub-cent cleanup is value-side only
	# (the IVE keeps the audit trail; a 0.00 GL row is meaningless).
	residual = r6(flt(ipb.closing_value))
	tolerance = flt(get_pma_setting(scope.company, "rounding_tolerance")) or 0.01
	# The arithmetic residual scales with the movement: an r6 MAP multiplied by
	# a quantity can only be wrong by qty x 5e-7, so a 3,000,000-unit issue
	# legitimately leaves up to 1.50 of pure rounding. Measuring that against a
	# flat 0.01 would classify ordinary bulk movements as stranded value and
	# refuse every month-end close - cement quantities are in tonnes and kg.
	limit = max(tolerance, abs(flt(qty_scale)) * 5e-7)
	map_before = flt(ipb.moving_avg_price)
	# The MAP is RETAINED at zero quantity (client behaviour review 2026-08-18,
	# MAT-STE-2026-00150; ruled 2026-08-18). It is the SAP material-master
	# behaviour, and zeroing it was not cosmetic: frozen_map is captured FROM
	# the MAP, so an issue taken from an exactly-zero balance froze at 0 and
	# left stock at no cost at all - 100 in, 100 out, then 50 more out booked
	# ZERO COGS, while the same 150 issued in one movement booked 1,500. The
	# next receipt is unaffected either way (value is 0, so it re-prices to its
	# own rate). Supersedes plan §725's "MAP -> 0" and the workbook's
	# Zero Qty Reset sheet on this point. The since-zero counter is still reset
	# here: it is a per-cycle receiving history kept for audit, and no longer
	# drives any value split (DR-32).
	if residual and abs(residual) <= limit:
		ipb.reval_value = r6(flt(ipb.reval_value) - residual)
		recompute_closing(ipb)
		__, ive = write_events(
			scope, ipb, source=source, posting_date=posting_date,
			movement_type=None, reason="rounding_cleanup", qty_delta=0,
			value_delta=-residual, map_before=map_before,
		)
		scope.save(ipb, caused_by=ive, source=source)
		gl_residual = r2(residual)
		if gl_residual:
			inventory_account = get_inventory_account(scope.company, scope.item_code, scope.physical_warehouse)
			rounding_account = get_offset_account(
				scope.company, scope.item_code, scope.physical_warehouse, "rounding_cleanup"
			)
			post_gl(
				controller, posting_date,
				[(rounding_account, gl_residual, inventory_account), (inventory_account, -gl_residual, rounding_account)],
				ive,
			)


def _voucher_expense_account(controller, sle):
	from periodic_valuation.shared.accounts import voucher_expense_account

	return voucher_expense_account(controller, sle)


def _original_rate(controller, sle):
	"""(rate, valuation event, price difference per unit) of the original
	document row a return references. The rate is the original document's -
	for a receipt, what the supplier charged per unit: the inventory value plus
	the price difference a receipt into negative stock (or one crossing zero)
	sent to PRD (MAP-002, DR-60). Read from the row's own movement event, not
	a system row of the same document row (a backdate's prd_split)."""
	detail = sle.get("voucher_detail_no")
	original_detail = None
	for row in controller.get("items") or []:
		if row.name == detail:
			original_detail = (
				row.get("purchase_receipt_item") or row.get("dn_detail")
				or row.get("delivery_note_item") or row.get("purchase_invoice_item")
				or row.get("sales_invoice_item")
			)
			break
	ive = None
	if original_detail:
		rows = frappe.get_all(
			"Inventory Valuation Event",
			filters={"source_detail_name": original_detail, "is_cancelled": 0,
				"reason_code": ("in", ("receipt", "receipt_neg", "receipt_cross_zero", "issue", "transfer"))},
			fields=["name", "value_delta", "qty_basis", "prd_amount"],
			order_by="creation asc", limit=1,
		)
		ive = rows[0] if rows else None
	if ive and flt(ive.qty_basis):
		qty = flt(ive.qty_basis)
		prd_per_unit = flt(ive.prd_amount) / qty
		return abs(flt(ive.value_delta) / qty) + prd_per_unit, ive.name, prd_per_unit
	# fallback: the return row's own rate (copied from the original document)
	return flt(sle.get("incoming_rate")) or flt(sle.get("outgoing_rate")), None, 0.0


def _post_cancellation(controller, scope, period, ipb, sle, source, inventory_account, expense, backdated=False):
	"""Dated mirror of the original document's events; original stays intact.

	`backdated` (DR-75): the Cancellation of a Material Issue dated in the
	previous open period - booked here on that period's balance, then carried
	into the open period by the caller, which also writes the SLE; returns
	(mirrored qty, mirrored value, the mirror's event)."""
	original = controller.get("cancellation_against")
	if not original:
		frappe.throw(_("Cancellation document must reference the original via Cancellation Against."))
	# Match the original event(s) by item within the original document. We do
	# NOT filter by source_detail_name: on a copied Cancellation document the
	# item rows are new, and a return's `purchase_receipt_item` points at the
	# grand-original receipt, not the return's own event - so a detail-name
	# filter wrongly finds nothing (WA-0003-01 item 9). Instead we take the
	# original doc's events for this item, drop any already reversed by a live
	# cancellation, and pair the line to one by matching quantity. A
	# warehouse-scope item also pairs by warehouse: a transfer's two legs share
	# item and quantity, and by quantity alone the destination line took the
	# source's event and reversed its value into the wrong warehouse.
	candidates = frappe.get_all(
		"Inventory Valuation Event",
		filters={"source_doctype": controller.doctype, "source_docname": original,
			"item_code": scope.item_code, "is_cancelled": 0,
			**({"warehouse": scope.physical_warehouse} if scope.include_warehouse else {})},
		fields=["name", "value_delta", "qty_basis", "reason_code", "prd_amount",
			"inventory_portion", "expense_portion", "movement_event_id", "source_detail_name", "warehouse"],
		order_by="creation",
	)
	# the original's row this row takes back, paired as the quantity check
	# pairs it (cancellation.original_rows); its events first, the item's
	# others only when it has none here
	from periodic_valuation.periodic_moving_average.cancellation import (
		note_taken,
		original_row_of,
		row_value,
		taken_of,
		taken_state,
	)

	theirs = original_row_of(controller, sle.get("voucher_detail_no"))
	candidates = [e for e in candidates if e.source_detail_name == theirs] or candidates
	# an event may have been taken back in part by an earlier Cancellation:
	# what is left of it is what is still to reverse (a value-only event is
	# reversed whole, once). The original's ledger is read once per document
	# (cancellation.taken_state) and moved on as its rows post.
	state = taken_state(controller)
	unreversed = []
	for e in candidates:
		e.taken = taken_of(controller, e.name)
		e.left = flt(flt(e.qty_basis) * (1 - e.taken.share), 6)
		if e.taken.share < 1 - 1e-9:
			unreversed.append(e)
	if not unreversed:
		if candidates:
			frappe.throw(
				_("{0} is already reversed.").format(original),
				title=_("Double Reversal Blocked"),
			)
		frappe.throw(_("No valuation events found for {0} to cancel.").format(original))

	posting_date = sle.get("posting_date")
	map_before = flt(ipb.moving_avg_price)
	want = abs(flt(sle.get("actual_qty")))
	# the event of this leg's warehouse (a company-scope transfer's two legs
	# are events of one row: paired by quantity alone, a Cancellation whose
	# target warehouse sorts before its source took the out-leg's event on
	# the target's row and moved the stock a second time the same way); then
	# one this Cancellation has not drawn on; then the one whose remaining
	# quantity is this row's, else one that still holds it
	drawn = state.drawn
	orig = min(unreversed, key=lambda e: ((e.warehouse or "") != (sle.get("warehouse") or ""), e.name in drawn,
		flt(e.left - want, 6) != 0, flt(e.left - want, 6) < 0, unreversed.index(e)))
	if flt(orig.qty_basis) and flt(want - orig.left, 6) > 0:
		# the document's own check (cancellation.validate_cancellation_quantities)
		# refuses this at save; a kernel never takes back more than is left
		frappe.throw(
			_("{0} has {1} of {2} left to take back; this Cancellation row takes back {3}.").format(
				original, orig.left, scope.item_code, want),
			title=_("More Than the Original"),
		)
	# the mirror moves the cancelled quantity the opposite way to the
	# ORIGINAL movement - read from that movement, never from the shape of
	# the cancellation document: a copied Stock Entry carries the original's
	# sign, a return-shaped receipt cancellation (STD-014) the reversed one,
	# an un-return (DR-72) the reversed one again
	qty = _mirror_qty(orig, want, sle)
	if backdated:
		_assert_backdated_issue_cancellation(controller, orig)

	# A Create Cancellation is only eligible while the original's period is
	# still OPEN or PREV_OPEN_UNSETTLED. Once the period is closed it stays
	# closed (DR-21) - there is no settlement to reverse in Moving Average, so
	# the correction is a fresh current-period entry, not a reach-back.
	orig_period = frappe.db.get_value(
		"Inventory Valuation Event", orig.name, ["period_year", "period_month"], as_dict=True
	)
	orig_period_status = frappe.db.get_value(
		"Inventory Period",
		{"company": scope.company, "period_year": orig_period.period_year,
			"period_month": orig_period.period_month},
		"status",
	)
	if orig_period_status not in ("OPEN", "PREV_OPEN_UNSETTLED"):
		frappe.throw(
			_(
				"The original posting's period {0}-{1:02d} is {2}, so it can no longer be cancelled "
				"- a closed period is not reopened. To correct its effect, post a new entry (e.g. "
				"Stock Count or Stock Reconciliation) in the current open period; it is valued at "
				"the current moving average."
			).format(orig_period.period_year, orig_period.period_month, orig_period_status or _("closed")),
			title=_("Cancellation Not Eligible"),
		)

	# A Cancellation draft carries the original's quantities, but the user can
	# edit them down before submitting, so the reversal may cover only part of
	# the original event. The ledger value is pro-rated on that share - and the
	# mirrored GL below has to be pro-rated by the SAME share. Mirroring the
	# original's full GL amounts against a pro-rated ledger value left inventory
	# overstated by the difference, permanently, with nothing to point at: on the
	# client's bench a 60%-quantity cancellation of a 5,000 issue wrote 3,000 to
	# the ledger and 5,000 to GL, and the resulting 2,000 gap made the
	# reconciliation gate unpassable (MAT-STE-2026-00023).
	share = (abs(qty) / flt(orig.qty_basis)) if flt(orig.qty_basis) else 1.0
	# a further Cancellation of the same event takes the next part: each
	# amount is the rounded total up to and including this part less the
	# rounded total before it, so the parts add up to the whole (`before`
	# is 0 for the first, which leaves its figures as they always were)
	# shares from quantities: this part's `upto` is the next part's `before`
	# to the last digit
	q = flt(orig.qty_basis)
	before = orig.taken.mirrored_qty / q if q else 0.0
	upto = flt(orig.taken.mirrored_qty + abs(qty), 6) / q if q and before else share

	def part(amount, places=R):
		return flt(flt(amount) * upto, places) - flt(flt(amount) * before, places)

	# the balance moves at full precision, which keeps the moving average where
	# it was; a later part's event and stock ledger row carry its GL's cent
	# figure (below), so events, stock ledger and GL add up alike
	# (period_close.assert_event_gl_identity)

	value = part(-flt(orig.value_delta))
	# a receiving row of an entry carrying Additional Costs: a part takes the
	# value its own row shows (basic and its share of the costs, the figure
	# core posts the costs' legs from), so the row's account nets to its basic
	# part; the part that leaves nothing of the row takes what is left of the
	# event (cancellation.row_value)
	worth = row_value(controller, sle.get("voucher_detail_no")) if q and (before or share < 1) else None
	moved = part(orig.value_delta)
	if worth is not None:
		vd = flt(orig.value_delta)
		moved = flt(vd + orig.taken.mirrored_value, 2) if flt(upto, 9) >= 1 else (worth if vd > 0 else -worth)
		value = -moved
	orig_qty = -qty  # the cancelled share of the original's SIGNED quantity

	# A backdated original also posted a day-1 leg in the period it carried
	# into (prd_split under DR-35/DR-46, the earlier revaluation leg under
	# DR-36), linked to it by caused_by_event_id and sitting in the adjust
	# bucket. It is part of the same posting and unwinds with it, scaled by
	# the same share - otherwise the reversal leaves the price-difference
	# leg behind with no transaction to explain it. Collected here, before
	# the value floor below, because the floor has to see the whole mirror.
	# Taken back in parts, the companions go in the same parts as the event
	# they belong to: a companion already reversed counts only when every
	# reversal of it is the part an earlier Cancellation of this original took.
	earlier = set(frappe.get_all(controller.doctype, filters={"cancellation_against": original,
		"is_cancellation": 1, "docstatus": 1, "name": ("!=", controller.name)}, pluck="name")) if before else set()
	companions = [
		c for c in frappe.get_all(
			"Inventory Valuation Event",
			filters={"caused_by_event_id": orig.name, "item_code": scope.item_code, "is_cancelled": 0},
			fields=["name", "value_delta", "prd_amount", "expense_portion"],
			order_by="creation",
		)
		if c.name not in drawn and all(m in earlier for m in state.reversed_by.get(c.name, ()))
	]
	if backdated and companions:
		# a backdated original left its day-1 legs in the open period; they
		# unwind there, with a cancellation posted in the open period
		frappe.throw(
			_("{0} was itself posted into a previous period and carried into the current one; its "
			  "cancellation posts in the current period.").format(original),
			title=_("Cancellation Date"),
		)
	companion_value = 0.0
	for c in companions:
		c.mirror = part(-flt(c.value_delta))
		# a later part's event, GL and stock ledger row carry the cent of the
		# rounded total up to it less the one before it (W11 review M-1)
		c.event_value = part(-flt(c.value_delta), 2) if before else c.mirror
		companion_value = r6(companion_value + c.mirror)

	# A cancellation nets the bucket the ORIGINAL event filled - it is never
	# re-classified by its physical direction (OI-5 bucket mapping, confirmed
	# by the client in the 2026-08-18 behaviour review, MAT-PRE-2026-00375:
	# "Purchase return and Sales return same behavior ... Netting the OUT/IN";
	# recorded as DR-31). Bucketing by direction painted a different period
	# than the equivalent return: cancelling a 1,500 receipt left In at 1,500
	# AND pushed Out up by 1,500, so the balance read "received 2,000, issued
	# 2,000" where the truth was 500/500 - and left the since-zero counter
	# carrying cancelled goods, overstating the audited receiving history with
	# stock that was never kept (the same defect returns had, WA-0003-01
	# item 7). A cancellation shrinks the receipt statistics; it is not a
	# goods issue.
	# Closing qty/value, MAP, GL, SLE and the immutable events are unchanged -
	# every branch below moves closing_value by exactly `value`, matching the
	# scaled GL mirror; gross movement stays visible in the Stock Movement
	# Event log.
	RETURN_REASONS = ("return_with_ref", "return_no_ref")
	# DR-44: a reversal is exact on quantity and reference, but its inventory
	# value leg is FLOORED at the value the scope actually carries. Issues in
	# between consumed part of the cancelled receipt's value at the blended
	# MAP, so an exact value mirror would drive the scope's value negative -
	# stranded value the period-close gate refuses and the Apr-22 rule forbids
	# writing off. The shortfall posts to PRD (the Cost Adjustment tree's
	# account for value beyond zero, DR-34), mirroring the over-blended
	# consumption already booked. Additive reversals (issue cancellations)
	# stay exact: they cannot strand.
	is_receipt_family = orig.reason_code in ("receipt", "receipt_neg", "receipt_cross_zero") or (
		orig.reason_code in RETURN_REASONS and orig_qty < 0
	)
	prd_floor = 0.0
	# the floor guards the STRANDING case only (resulting qty stays >= 0 while
	# value would go negative). A cancellation that takes the quantity itself
	# negative is a legitimate negative-stock excursion (OI-5): its value
	# follows the frozen-MAP machinery exactly and must not be floored.
	# The floor measures the WHOLE mirror - the paired event plus its day-1
	# companion - against what the scope carries: a C1-shaped original (prior
	# PRD reversed into inventory on day 1) unwinds subtractively on both
	# legs, and flooring only the first left positive stock at negative value.
	total_mirror = r6(value + companion_value)
	if is_receipt_family and total_mirror < 0 and flt(ipb.closing_qty) + qty >= 0:
		available = max(flt(ipb.closing_value), 0.0)
		if r6(available + total_mirror) < 0:
			prd_floor = r2(available + total_mirror)  # negative: the part inventory cannot cover
			value = r6(value - prd_floor)
	if is_receipt_family:
		# the original filled (or, for a purchase return, netted) the In side:
		# take the cancelled share back out of it. receipt_value carried the
		# GROSS receipt value for negative-stock receipts, with the PRD offset
		# in prd_value - mirror both so the breakdown reverses exactly.
		prd_share = part(orig.prd_amount)
		bucket_value = r6(moved + prd_share)
		ipb.receipt_qty = r6(flt(ipb.receipt_qty) - orig_qty)
		ipb.receipt_value = r6(flt(ipb.receipt_value) - bucket_value)
		if prd_share:
			ipb.prd_value = r6(flt(ipb.prd_value) + prd_share)
		if prd_floor:
			# the receipt bucket still shrinks by the gross cancelled value;
			# the uncovered part sits in the PRD bucket so the movement table
			# mirrors the PRD GL leg (same convention as receipt_neg)
			ipb.prd_value = r6(flt(ipb.prd_value) - prd_floor)
		# the counter measures the same receipts the bucket does (WA-0003-01
		# item 7): net it with the bucket, floored - a cancellation can never
		# imply negative receipts. (For a cancelled purchase return orig_qty is
		# negative, so this re-adds what the return had netted off.)
		ipb.total_received_since_zero = r6(
			max(0.0, flt(ipb.total_received_since_zero) - orig_qty)
		)
	elif orig.reason_code == "issue" or orig.reason_code in RETURN_REASONS:
		# the original filled (or, for a sales return, netted) the Out side
		ipb.issue_qty = r6(flt(ipb.issue_qty) + orig_qty)
		ipb.issue_value = r6(flt(ipb.issue_value) + moved)
	elif qty > 0:
		# transfers and other reasons keep the physical-direction fallback:
		# their forward legs either touch no In/Out bucket (company-scope
		# transfer) or a leg-specific one, and a mirrored pair nets to zero
		ipb.receipt_qty = r6(flt(ipb.receipt_qty) + qty)
		ipb.receipt_value = r6(flt(ipb.receipt_value) + value)
	elif qty < 0:
		ipb.issue_qty = r6(flt(ipb.issue_qty) - qty)
		ipb.issue_value = r6(flt(ipb.issue_value) - value)
	else:
		ipb.reval_value = r6(flt(ipb.reval_value) + value)

	for c in companions:
		ipb.adjust_value = r6(flt(ipb.adjust_value) + c.mirror)
	recompute_closing(ipb)
	_freeze_check(ipb)
	_guard_positive_value(ipb, scope.item_code, "cancellation")

	event_value = r2(-moved - prd_floor) if worth is not None else (
		r2(part(-flt(orig.value_delta), 2) - prd_floor) if before else value)
	# a part's stock ledger row is the sum of its events' cent figures, each
	# its GL's: rounding the sum of their full-precision values lost a cent
	# where a companion came with the movement (W11 review M-1); a whole
	# Cancellation posts as always
	sle_value = r2(r2(event_value) + sum(r2(c.event_value) for c in companions)) if (before or share < 1) \
		else r6(value + companion_value)
	orig_sme = frappe.db.get_value("Inventory Valuation Event", orig.name, "movement_event_id")
	sme, ive = write_events(
		scope, ipb, source=source, posting_date=posting_date,
		movement_type="cancellation", reason="cancellation", qty_delta=qty,
		value_delta=event_value, map_before=map_before, reversal_of=orig.name,
		movement_reversal_of=orig_sme, stock_uom=sle.get("stock_uom"),
		# the mirror's P&L side is the original's, reversed and scaled - the
		# derivation cannot know it (reason is just "cancellation")
		expense_portion=part(-flt(orig.expense_portion), 2),
		prd_amount=r2(prd_floor),
	)
	companion_ives = []
	for c in companions:
		__, c_ive = write_events(
			scope, ipb, source=source, posting_date=posting_date,
			movement_type=None, reason="cancellation", qty_delta=0,
			value_delta=c.event_value,
			map_before=map_before, reversal_of=c.name, caused_by=ive,
			expense_portion=part(-flt(c.expense_portion), 2),
			prd_amount=part(-flt(c.prd_amount), 2),
		)
		companion_ives.append((c, c_ive))
	scope.save(ipb, caused_by=ive, movement_event=sme, source=source)
	note_taken(controller, orig.name, abs(qty), q, value=event_value)
	for c in companions:
		note_taken(controller, c.name, 0, 0)
	if not backdated:
		mirrored_sle = dict(sle)
		mirrored_sle["actual_qty"] = qty
		write_sle(controller, mirrored_sle, scope, ipb, sle_value)
	# the mirrors reverse what the original posted - its attribution with it,
	# each leg on the cancellation row being posted
	from periodic_valuation.shared.event_gl import mirror_legs

	row = source[2] if len(source) > 2 else None  # the cancellation row being posted
	for c, c_ive in companion_ives:
		post_gl(controller, posting_date, mirror_legs(c.name, share, inventory_account, controller, row,
			before=before, upto=upto), c_ive)
	# mirror the original event's GL with swapped sides on the cancellation date,
	# scaled to the share of the original this cancellation actually reverses
	legs = mirror_legs(orig.name, share, inventory_account, controller, row, before=before, upto=upto)
	if worth is not None:
		legs = restate_leg(legs, inventory_account, -moved)
	if prd_floor:
		# cap the inventory credit at the covered value; the shortfall credits
		# PRD (DR-44), on the same row. The offset side keeps the original's
		# full amount.
		legs = floor_inventory_leg(legs, inventory_account, prd_floor,
			get_offset_account(scope.company, scope.item_code, scope.physical_warehouse, "prd"))
	post_gl(controller, posting_date, legs, ive)
	return qty, r6(value + companion_value), ive, sle_value


def restate_leg(legs, account, amount):
	"""`legs` with `account`'s leg at `amount`, the difference taken off the
	largest leg on the other side (a part valued by its own row,
	cancellation.row_value: a cent at most)."""
	legs = [list(leg) for leg in legs]
	mine = [leg for leg in legs if leg[0] == account]
	if not mine:
		return [tuple(leg) for leg in legs]
	delta = r2(amount - sum(flt(leg[1]) for leg in mine))
	if delta:
		mine[0][1] = r2(flt(mine[0][1]) + delta)
		other = max((leg for leg in legs if leg[0] != account and flt(leg[1]) * amount < 0), key=lambda leg: abs(flt(leg[1])),
			default=None)
		if other is not None:
			other[1] = r2(flt(other[1]) - delta)
	return [tuple(leg) for leg in legs]


def _assert_backdated_issue_cancellation(controller, orig):
	"""DR-75 (Vivek, 29/10/2026; TSK-2026-01005): a Cancellation may be dated
	in the previous open period only for a Material Issue (a capitalization's
	or repair's issue reversed with it); every other Cancellation posts in
	the current period (DR-71). Never before the original: the Cancellation
	document's own date rule (cancellation.py)."""
	if controller.doctype != "Stock Entry" or orig.reason_code != "issue":
		frappe.throw(
			_("Backdated cancellations into a previous period are not supported; post into the current period."),
		)


def _mirror_qty(orig_event, want, sle):
	"""`want` units in the direction opposite to the original event's
	movement; a value-only original (no movement event) mirrors the row's
	own quantity reversed, as a copied document carries it."""
	moved = 0.0
	if orig_event.get("movement_event_id"):
		moved = flt(frappe.db.get_value("Stock Movement Event", orig_event.movement_event_id, "qty_delta"))
	if not moved:
		return -flt(sle.get("actual_qty"))
	return -want if moved > 0 else want


def floor_inventory_leg(legs, inventory_account, floor, prd_account):
	"""DR-44: take `floor` (negative - the part inventory cannot cover) off
	the mirror's inventory leg and credit it to PRD, with that leg's
	attribution. Legs are (account, amount, against, attribution)."""
	legs = list(legs)
	for i, (acct, amt, against, attribution) in enumerate(legs):
		if acct == inventory_account:
			legs[i] = (acct, r2(amt - floor), against, attribution)
			legs.append((prd_account, r2(floor), inventory_account, attribution))
			return legs
	legs.append((prd_account, r2(floor), inventory_account))
	return legs


# ------------------------------------------------------------ backdated flow
def _post_backdated(controller, scope, prior_period, open_period, sle, is_return):
	"""Backdated posting into the PREV_OPEN_UNSETTLED period.

	Receipt into positive prior: plain math in prior + carryover to current.
	Receipt into negative prior: PRD math (Case A/B) in prior + carryover +
	cross-period absorb in the current period (C1/C2). Issues: valued at the
	prior period's MAP, carried as booked, the current MAP re-derives (DR-46);
	a current period that is or becomes negative re-prices the deficit at its
	frozen MAP and a positive one is floored at zero value, difference to PRD.
	Returns (DR-71): booked in the prior period as a return there is, carried
	like the issue (purchase return) or receipt (sales return) they move.
	A Material Issue's Cancellation (DR-75): booked in the prior period as the
	issue's mirror, carried like a receipt; every other Cancellation posts in
	the current period.
	"""
	qty = flt(sle.get("actual_qty"))

	# lock order: previous then current
	ipb_prior = scope.load(prior_period)
	ipb_cur = scope.load(open_period)
	source = (controller.doctype, controller.name, sle.get("voucher_detail_no"))
	posting_date = sle.get("posting_date")
	map_before_prior = flt(ipb_prior.moving_avg_price)
	inventory_account = get_inventory_account(scope.company, scope.item_code, scope.physical_warehouse)
	srbnb = frappe.get_cached_value("Company", scope.company, "stock_received_but_not_billed")

	if controller.get("is_cancellation"):
		# DR-75: only a Material Issue's Cancellation reaches back (checked in
		# _post_cancellation): booked in the previous period as the issue's
		# exact mirror, netting its Out bucket there, then carried into the
		# open period like a backdated sales return (DR-71 / DR-35)
		prior_was_negative = bool(ipb_prior.is_negative)
		expense = _voucher_expense_account(controller, sle) or srbnb
		back_qty, value, ive, sle_value = _post_cancellation(controller, scope, prior_period, ipb_prior, sle, source,
			inventory_account, expense, backdated=True)
		absorb = _carry_receipt_into_open(controller, scope, ipb_cur, open_period, back_qty,
			r6(value / back_qty) if back_qty else 0,
			{"net_to_inventory": value, "receipt_value": value, "prd": 0}, prior_was_negative, ive,
			inventory_account, source)
		mirrored_sle = dict(sle)
		mirrored_sle["actual_qty"] = back_qty
		write_sle(controller, mirrored_sle, scope, ipb_cur, r6(sle_value + absorb))
		return

	if is_return:
		# a backdated return (client meeting 19/10/2026: "permitted as long as
		# the period is not closed"): booked in its own month as a return of
		# that month is (valued per the return policy, its origin bucket
		# netted), then carried into the open month - a purchase return like a
		# backdated issue, a sales return like a backdated receipt (DR-46 /
		# DR-35 absorb rules)
		prior_was_negative = bool(ipb_prior.is_negative)
		expense = _voucher_expense_account(controller, sle) or srbnb
		value, ive = _book_return(controller, scope, ipb_prior, sle, source, posting_date, inventory_account,
			srbnb, expense)
		if qty < 0:
			absorb = _carry_issue_into_open(controller, scope, ipb_cur, open_period, qty, -value, ive,
				inventory_account, source)
		else:
			absorb = _carry_receipt_into_open(controller, scope, ipb_cur, open_period, qty, r6(value / qty),
				{"net_to_inventory": value, "receipt_value": value, "prd": 0}, prior_was_negative, ive,
				inventory_account, source)
		write_sle(controller, sle, scope, ipb_cur, value + absorb)
		return

	if qty <= 0:
		# backdated issue at the prior period's MAP
		rate = flt(ipb_prior.frozen_map) if ipb_prior.is_negative else flt(ipb_prior.moving_avg_price)
		issue_value = r2(-qty * rate)
		ipb_prior.issue_qty = r6(flt(ipb_prior.issue_qty) - qty)
		ipb_prior.issue_value = r6(flt(ipb_prior.issue_value) + issue_value)
		recompute_closing(ipb_prior)
		_pin_map(ipb_prior, map_before_prior)  # an issue never moves the MAP
		_freeze_check(ipb_prior)
		sme, ive = write_events(
			scope, ipb_prior, source=source, posting_date=posting_date,
			movement_type="issue", reason="issue", qty_delta=qty,
			value_delta=-issue_value, map_before=map_before_prior, stock_uom=sle.get("stock_uom"),
		)
		scope.save(ipb_prior, caused_by=ive, movement_event=sme, source=source)
		expense = _voucher_expense_account(controller, sle) or srbnb
		post_gl(
			controller, posting_date,
			[(expense, issue_value, inventory_account), (inventory_account, -issue_value, expense)],
			ive,
		)

		absorb = _carry_issue_into_open(controller, scope, ipb_cur, open_period, qty, issue_value,
			ive, inventory_account, source)
		write_sle(controller, sle, scope, ipb_cur, -issue_value + absorb)
		return

	rate = flt(sle.get("incoming_rate"))
	prior_was_negative = bool(ipb_prior.is_negative)
	result = _apply_receipt(ipb_prior, qty, rate)
	sme, ive = write_events(
		scope, ipb_prior, source=source, posting_date=posting_date,
		movement_type="receipt", reason=result["reason"], qty_delta=qty,
		value_delta=result["net_to_inventory"], map_before=map_before_prior,
		prd_amount=result["prd"], affects_map=1, stock_uom=sle.get("stock_uom"),
		exchange_rate_at_receipt=_receipt_fx(controller),
	)
	scope.save(ipb_prior, caused_by=ive, movement_event=sme, source=source)

	post_gl(controller, posting_date, _receipt_legs(scope, result, inventory_account, srbnb), ive)

	absorb = _carry_receipt_into_open(controller, scope, ipb_cur, open_period, qty, rate, result,
		prior_was_negative, ive, inventory_account, source)
	write_sle(controller, sle, scope, ipb_cur, result["net_to_inventory"] + absorb)


def _carry_issue_into_open(controller, scope, ipb_cur, open_period, qty, issue_value, ive,
		inventory_account, source):
	"""Carry a backdated outflow (qty < 0, booked in the prior period at
	issue_value) into the open period; saves ipb_cur and returns the day-1
	absorb the current period's stock state required."""
	# The carry flows into the current period at the value the prior period
	# booked, and the current MAP re-derives from the carried value (signed
	# plan: carryover_value is the sum of backdated value deltas; MAP-001,
	# client 10 Sep 2026, DR-46 - supersedes DR-36's correcting leg). The
	# MAP moves because the two months carry different prices, not because
	# the issue was valued at anything but a MAP.
	map_before_cur = flt(ipb_cur.moving_avg_price)
	ipb_cur.carryover_qty = r6(flt(ipb_cur.carryover_qty) + qty)
	ipb_cur.carryover_value = r6(flt(ipb_cur.carryover_value) - issue_value)
	recompute_closing(ipb_cur)
	# A current period that is, or becomes, negative (landing on zero
	# included) is re-priced: the negative-stock model values the deficit
	# at the frozen MAP (the MAP at the moment of crossing, or the existing
	# frozen MAP), and the difference against the carried value is a price
	# difference in the current period, offset to the PRD account - the
	# same convention as the receipt cases. A positive period whose value
	# the carry has driven below zero is floored at zero (DR-34: inventory
	# value goes down to exactly zero and no further), the rest to PRD.
	absorb = 0.0
	cur_qty, cur_value = flt(ipb_cur.closing_qty), flt(ipb_cur.closing_value)
	if cur_qty <= 0:
		target_rate = flt(ipb_cur.frozen_map) if ipb_cur.is_negative else map_before_cur
		absorb = r2(cur_qty * target_rate - cur_value)
	elif cur_value < 0:
		absorb = r2(-cur_value)
	if absorb:
		ipb_cur.adjust_value = r6(flt(ipb_cur.adjust_value) + absorb)
		recompute_closing(ipb_cur)
	_freeze_check(ipb_cur)
	absorb_ive = None
	if absorb:
		absorb_ive = _post_day1_absorb(
			controller, scope, ipb_cur, open_period, absorb, ive, map_before_cur,
			inventory_account, source,
		)
	scope.save(ipb_cur, caused_by=absorb_ive or ive, source=source)
	return absorb


def _carry_receipt_into_open(controller, scope, ipb_cur, open_period, qty, rate, result,
		prior_was_negative, ive, inventory_account, source):
	"""Carry a backdated inflow (booked in the prior period by _apply_receipt as
	`result`) into the open period; saves ipb_cur and returns the day-1 absorb
	the current period's stock state required."""
	# carryover into the open period
	ipb_cur.carryover_qty = r6(flt(ipb_cur.carryover_qty) + qty)
	ipb_cur.carryover_value = r6(flt(ipb_cur.carryover_value) + result["net_to_inventory"])

	# The current period's "should-have" inventory effect of this receipt,
	# measured against the CURRENT period's stock state (MAP Rule, 31 Aug 2026:
	# universal forward cascade). Whatever the prior period booked to inventory
	# is corrected here and the difference is a price difference in the
	# current period:
	#   current negative before the carry -> deficit at the current frozen MAP,
	#     excess at the receipt rate (C2, and the client's Special Cases #1/#2
	#     where the prior period was positive);
	#   current positive, prior negative   -> the full receipt value (C1);
	#   both positive                      -> nothing to correct.
	absorb = 0.0
	cur_qty_before = flt(ipb_cur.closing_qty)
	if cur_qty_before < 0:
		clearing_c = min(qty, -cur_qty_before)
		excess_c = r6(qty - clearing_c)
		should_have = r6(clearing_c * flt(ipb_cur.frozen_map) + excess_c * rate)
		absorb = r2(should_have - result["net_to_inventory"])
	elif prior_was_negative:
		absorb = r2(result["receipt_value"] - result["net_to_inventory"])

	# Strictly ABOVE zero is a crossing; landing exactly on zero is not. This has
	# to mirror _apply_receipt's `closing + qty <= 0` boundary - when the two
	# disagree, a backdated receipt that lands the current period on exactly zero
	# re-prices MAP to its own rate instead of keeping the frozen MAP
	# (WA-0003-01 item 22). _freeze_check below still clears the frozen state.
	crossed_current_zero = ipb_cur.is_negative and flt(ipb_cur.closing_qty) + qty > 0
	if crossed_current_zero:
		# Fresh cycle on zero-crossing (signed rule; mirrors _apply_receipt):
		# only the excess above the deficit counts as "received since zero".
		ipb_cur.total_received_since_zero = r6(qty + flt(ipb_cur.closing_qty))
	else:
		ipb_cur.total_received_since_zero = r6(flt(ipb_cur.total_received_since_zero) + qty)

	if absorb:
		ipb_cur.adjust_value = r6(flt(ipb_cur.adjust_value) + absorb)
	recompute_closing(ipb_cur)
	if crossed_current_zero:
		ipb_cur.is_negative = 0
		ipb_cur.frozen_map = 0
		ipb_cur.moving_avg_price = rate
	_freeze_check(ipb_cur)

	absorb_ive = None
	if absorb:
		absorb_ive = _post_day1_absorb(
			controller, scope, ipb_cur, open_period, absorb, ive, flt(ipb_cur.moving_avg_price),
			inventory_account, source,
		)

	scope.save(ipb_cur, caused_by=absorb_ive or ive, source=source)
	return absorb


def _post_day1_absorb(controller, scope, ipb_cur, open_period, absorb, ive, map_before,
		inventory_account, source):
	"""The current-period leg of a backdated posting's carry, dated day 1 of the
	open period: the difference between what the prior period booked and what
	the current period's stock state says the carry is worth (DR-35 receipts,
	DR-46 issues). The offset is the price-difference account - the same
	account the prior-period leg used: price vs frozen MAP is one economic
	thing wherever it lands (client convention, 1 Sep 2026). The event is
	linked to the posting's own event so a cancellation unwinds both."""
	first_of_open = f"{open_period.period_year}-{open_period.period_month:02d}-01"
	__, absorb_ive = write_events(
		scope, ipb_cur, source=source, posting_date=first_of_open,
		movement_type=None, reason="prd_split", qty_delta=0, value_delta=absorb,
		prd_amount=r2(-absorb), map_before=map_before, caused_by=ive,
	)
	prd_account = get_offset_account(scope.company, scope.item_code, scope.physical_warehouse, "prd")
	post_gl(
		controller, first_of_open,
		[(inventory_account, absorb, prd_account), (prd_account, -absorb, inventory_account)],
		absorb_ive,
	)
	return absorb_ive


# ------------------------------------------------------- value-only postings
def post_value_event(company, item_code, warehouse, *, source, posting_date, reason,
		value_delta, offset_account, qty_delta=0.0, movement_type=None,
		expense_portion=None, fx_variance=0.0, offset_is_credit=True, caused_by=None):
	"""Shared writer for MR21 revaluation / stock count / LCV / invoice-diff
	events posted by the transaction-layer doctypes."""
	scope = ScopeState(company, item_code, warehouse)
	period = assert_posting_allowed(company, posting_date)
	ipb = scope.load(period)
	map_before = flt(ipb.moving_avg_price)
	inventory_account = get_inventory_account(company, item_code, warehouse)

	# Cost Adjustment tree (client, 23 Aug 2026): a cost adjustment may take the
	# inventory value down to exactly zero and no further - anything beyond that
	# is a price difference, not negative inventory. Split here so the posting
	# succeeds with the right accounts instead of being refused.
	#
	# The excess carries its OWN account, the PRD one the tree names for this
	# branch - not the price-difference account the coverage remainder uses.
	# Folding the two together sent both to whatever price_difference resolved
	# to, which no configuration could separate, and split one economic idea
	# across two accounts: every other "value the stock cannot carry" leg
	# (negative-stock receipts, the day-1 cross-period absorb, the DR-44
	# reversal floor) already posts to PRD.
	prd_excess = 0.0
	if reason in ("landed_cost", "invoice_diff", "fx_adjust", "revaluation") and flt(value_delta) < 0 \
			and flt(ipb.closing_qty) > 0 and flt(ipb.closing_value) + flt(value_delta) < 0:
		prd_excess = r2(flt(ipb.closing_value) + flt(value_delta))   # negative: the part below zero
		value_delta = r2(-flt(ipb.closing_value))
	if reason == "revaluation":
		if flt(ipb.closing_qty) <= 0:
			frappe.throw(_("Revaluation requires positive on-hand quantity for {0}.").format(item_code))
		ipb.reval_value = r6(flt(ipb.reval_value) + value_delta)
	elif reason == "count_diff":
		rate = flt(ipb.frozen_map) if ipb.is_negative else flt(ipb.moving_avg_price)
		value_delta = r2(qty_delta * rate)
		ipb.adjust_qty = r6(flt(ipb.adjust_qty) + qty_delta)
		ipb.adjust_value = r6(flt(ipb.adjust_value) + value_delta)
	elif reason in ("landed_cost", "invoice_diff", "fx_adjust", "carry_revaluation"):
		ipb.reval_value = r6(flt(ipb.reval_value) + value_delta)
	else:
		frappe.throw(_("Unsupported value event {0}").format(reason))

	recompute_closing(ipb)
	if reason == "count_diff":
		# count difference never moves MAP
		ipb.moving_avg_price = map_before if not ipb.is_negative else ipb.moving_avg_price
	_guard_positive_value(ipb, item_code, reason)
	_freeze_check(ipb)

	sme, ive = write_events(
		scope, ipb, source=source, posting_date=posting_date,
		movement_type=movement_type, reason=reason, qty_delta=qty_delta,
		value_delta=value_delta, map_before=map_before,
		expense_portion=expense_portion, fx_variance=fx_variance,
		prd_amount=prd_excess,
		affects_map=0 if reason == "count_diff" else 1,
		caused_by=caused_by,
	)
	scope.save(ipb, caused_by=ive, movement_event=sme, source=source)

	# Cost Adjustment tree, "in next period" (client v5, DR-53): judged on the
	# next period's state BEFORE the carry reaches it
	next_split = _next_period_split(scope, period, value_delta) if reason in COST_ADJUSTMENTS else None

	# Backdated value event (e.g. a Stock Count dated in the previous period):
	# the event lands in its own period correctly, but every LATER period's
	# carryover must absorb the same qty/value delta or the current balance
	# and MAP go stale (WA-0003-01 item 8). No extra GL - carryover is a pure
	# balance-propagation bucket, as in the backdated receipt/issue path.
	_cascade_value_carryover(
		scope, period,
		qty_delta=qty_delta if reason == "count_diff" else 0.0,
		value_delta=value_delta,
		source=source,
	)

	# Keep the Bin (physical shadow) in step with the ledger. A Stock Count
	# moves quantity; revaluation / landed cost / invoice-diff move only value.
	# Without this the Bin drifts from the IPB and Stock Balance disagrees with
	# the valuation ledger (surfaced by shared.integrity.check_bin_ipb_drift).
	_sync_bin_to_ledger(scope, qty_delta if reason == "count_diff" else 0.0)

	# ...and keep the Stock Ledger in step too (DR-02). The Bin alone is not
	# enough: Stock Balance and the other core reports sum SLE
	# stock_value_difference, so without this row they under-report inventory
	# value by exactly this event's amount.
	write_value_sle(
		scope, ipb, source=source, posting_date=posting_date,
		value_delta=value_delta,
		qty_delta=qty_delta if reason == "count_diff" else 0.0,
	)

	legs = [(inventory_account, value_delta, offset_account)]
	total_offset = value_delta + (expense_portion or 0) + (fx_variance or 0) + prd_excess
	if expense_portion:
		price_diff = get_offset_account(company, item_code, warehouse, "price_difference")
		legs.append((price_diff, expense_portion, offset_account))
	if prd_excess:
		prd_account = get_offset_account(company, item_code, warehouse, "prd")
		legs.append((prd_account, prd_excess, offset_account))
	if fx_variance:
		fx_account = get_offset_account(company, item_code, warehouse, "fx_gain_loss")
		legs.append((fx_account, fx_variance, offset_account))
	legs.append((offset_account, -total_offset, inventory_account))

	# a value event posts on its source document, with that row's attribution
	# (PA-028) - a landed cost the receipt row's it lands on
	from periodic_valuation.shared.event_gl import post_event_gl

	post_event_gl(ive, legs, posting_date=posting_date, company=company,
		voucher=(source[0], source[1]), remarks=_("PMA valuation event {0}").format(ive))
	if next_split:
		_post_carry_revaluation(company, item_code, warehouse, source, ive, *next_split)
	return ive


# late costs the Cost Adjustment tree governs (DR-33 / DR-34; MR21 included)
COST_ADJUSTMENTS = ("landed_cost", "invoice_diff", "fx_adjust", "revaluation")


def _next_period_split(scope, period, carried):
	"""Cost Adjustment tree, "in next period" (client v5, 06/10/2026; DR-53).
	A cost adjustment dated in the previous period carries its inventory
	portion into the next period's balance (_cascade_value_carryover). Only
	the inventory portion travels - the expense and PRD legs stay where they
	posted - and the next period keeps it only as far as its own stock can:

	- no stock there (quantity zero or negative, value negative): the whole
	  carried amount goes to revaluation and the period keeps its value -
	  negative stock carries its frozen MAP and absorbs no late cost, as the
	  tree's "closing qty <= 0" branch sends a same-period adjustment to
	  expense;
	- stock there, but the carry would take the value below zero: inventory
	  lands on zero and the part below it goes to revaluation (the DR-34
	  floor, measured in the next period);
	- otherwise the carry stays in inventory.

	Returns (next period, amount to revaluation) - the amount in the carry's
	own sign - or None when nothing is revalued."""
	if not flt(carried):
		return None
	later = frappe.get_all(
		"Inventory Period Balance",
		filters={"company": scope.company, "item_code": scope.item_code,
			"warehouse": scope.warehouse or ""},
		fields=["name", "period_year", "period_month", "closing_qty", "closing_value"],
	)
	later = sorted(
		(x for x in later if (x.period_year, x.period_month) > (period.period_year, period.period_month)),
		key=lambda x: (x.period_year, x.period_month),
	)
	if not later:
		return None
	nxt = later[0]
	before_qty, before_value = flt(nxt.closing_qty), flt(nxt.closing_value)
	if before_qty <= 0:
		reval = flt(carried)
	elif before_value + flt(carried) < 0:
		reval = before_value + flt(carried)
	else:
		return None
	reval = r2(reval)
	if not reval:
		return None
	return get_period(scope.company, f"{nxt.period_year}-{nxt.period_month:02d}-01"), reval


def _post_carry_revaluation(company, item_code, warehouse, source, carried_event, next_period, reval):
	# carried_event: the name of the carried cost-adjustment event (write_events returns names)
	"""Book the next period's revaluation leg of a carried cost adjustment:
	inventory gives back `reval` against the revaluation account, dated day 1
	of the next period (as the other current-period legs of a backdated
	posting, DR-35). Linked to the carried event (caused_by) and posted under
	the same source document, so its exact reversal travels with it."""
	from frappe.utils import get_first_day

	account = get_offset_account(company, item_code, warehouse, "revaluation")
	if not account:
		frappe.throw(
			_("No revaluation account resolvable for {0}: set one on Periodic Moving Average Settings "
				"or the item's defaults.").format(item_code),
			title=_("Missing Account"),
		)
	post_value_event(
		company, item_code, warehouse,
		source=source,
		posting_date=get_first_day(f"{next_period.period_year}-{next_period.period_month:02d}-01"),
		reason="carry_revaluation",
		value_delta=-reval,
		offset_account=account,
		caused_by=carried_event,
	)


def reverse_carry_revaluation(orig, *, source, posting_date):
	"""Exact reversal of a carry_revaluation event (cancellation of the cost
	adjustment that carried it): mirror its GL, give its value back to the
	period it posted in - or the reversal's own, if later - and carry that
	forward, as every other mirror in the reversal paths. Never re-derived
	from today's state."""
	from periodic_valuation.shared.event_gl import mirror_legs, post_event_gl

	day = max(getdate(posting_date), getdate(orig.posting_date))
	period = assert_posting_allowed(orig.company, day)
	removal = -flt(orig.value_delta)
	frappe.flags[KERNEL_FLAG] = True
	try:
		mirror = frappe.get_doc({
			"doctype": "Inventory Valuation Event",
			"company": orig.company, "item_code": orig.item_code, "warehouse": orig.warehouse,
			"period_year": day.year, "period_month": day.month, "posting_date": day,
			"entry_date": frappe.utils.now_datetime(),
			"source_doctype": source[0], "source_docname": source[1],
			"source_detail_name": orig.source_detail_name,
			"reason_code": "cancellation", "qty_basis": 0,
			"value_delta": removal, "inventory_portion": removal,
			"reversal_of": orig.name, "caused_by_event_id": orig.caused_by_event_id,
		}).insert(ignore_permissions=True)
	finally:
		frappe.flags[KERNEL_FLAG] = False
	post_event_gl(mirror.name, mirror_legs(orig.name, 1.0, "", source), posting_date=day,
		voucher=(source[0], source[1]), company=orig.company,
		remarks=_("Exact reversal of {0}").format(orig.name))
	scope = ScopeState(orig.company, orig.item_code, orig.warehouse)
	ipb = scope.load(period)
	ipb.reval_value = r6(flt(ipb.reval_value) + removal)
	recompute_closing(ipb)
	scope.save(ipb, source=source[:2])
	_cascade_value_carryover(scope, period, qty_delta=0.0, value_delta=removal, source=source[:2])
	write_value_sle(scope, ipb, source=(source[0], source[1], orig.source_detail_name),
		posting_date=day, value_delta=removal)
	return mirror


def get_coverage_ratio(company, item_code, warehouse, basis_qty, as_of=None):
	"""Inventory share of a value-only late cost = STOCK COVERAGE, clamped
	[0, 1]: the scope's on-hand quantity against the quantity the charge
	applies to - the invoiced quantity for a purchase-invoice difference, the
	receipt row's quantity for a landed cost charge (DR-32).

	Fully covered -> the whole difference capitalises; partially covered ->
	proportional; each document is judged ON ITS OWN against on-hand as of its
	posting period, so two invoices billing the same receipt each check
	coverage independently. This replaces the earlier pool ratio
	(closing_qty / total_received_since_zero), whose denominator carried the
	whole receiving history and therefore charged a documentless share of
	every late cost to price difference once a scope had cycled through
	stock. The since-zero counter stays on the balance for audit but no longer
	drives valuation. On-hand resolves as of the posting period, not the
	latest one - a backdated invoice or landed cost must not read a future
	state (WA-0003-01 item 8 rule).
	"""
	if flt(basis_qty) <= 0:
		return 0.0
	scope = ScopeState(company, item_code, warehouse)
	rows = frappe.get_all(
		"Inventory Period Balance",
		filters={"company": company, "item_code": item_code, "warehouse": scope.warehouse or ""},
		fields=["closing_qty", "total_received_since_zero", "period_year", "period_month"],
		order_by="period_year desc, period_month desc",
		limit=60,
	)
	if as_of:
		d = getdate(as_of)
		rows = [r for r in rows if (r.period_year, r.period_month) <= (d.year, d.month)]
	on_hand = flt(rows[0].closing_qty) if rows else 0.0
	if on_hand <= 0:
		return 0.0
	# Cost Adjustment tree (client, 23 Aug 2026; confirmed 1 Sep): on hand covers
	# the adjusted quantity -> all to inventory; otherwise the inventory share is
	# on hand over TOTAL RECEIVED SINCE THE LAST ZERO (the pool ratio), not over
	# the adjusted quantity. Equal counts as covered.
	if on_hand >= flt(basis_qty):
		return 1.0
	since_zero = flt(rows[0].total_received_since_zero)
	if since_zero <= 0:
		return 1.0
	return min(max(on_hand / since_zero, 0.0), 1.0)
