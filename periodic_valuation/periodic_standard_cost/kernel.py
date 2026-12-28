# Copyright (c) 2026, Quark Cyber Systems
# License: GNU General Public License v3. See license.txt

"""Periodic Standard Cost posting kernel - voucher routing layer.

Maps routed vouchers onto STD posting intents, drives StdEngine for the
event log + GL, and maintains the SLE-compatible rows / Bin / Inventory
Period Balance so reports and the reconciliation gate keep working (DR-02).

Intent classification:
- Purchase Receipt            -> Rec           (is_return -> PR)
- Delivery Note / SI stock    -> Iss           (is_return -> SR)
- Stock Entry receipt/issue   -> Rec / Iss
- Stock Entry transfer        -> TR (company scope) / Iss + Rec at each
                                 warehouse's standard (warehouse scope)
- backdated cross-month       -> REC (BD) / Issue (BD) + companion (Rule B)
- backdated cross-FY          -> REC (BY) / Issue (BY) + companion
- Landed Cost Voucher         -> LC            (via the shared LCV hook)
- Purchase Invoice difference -> LC-shaped PPV event
- Stock Count                 -> SC+ / SC-
"""

import frappe
from frappe import _
from frappe.utils import flt, getdate

from periodic_valuation.periodic_standard_cost.engine import (
	StdEngine,
	backdate_entry_date,
	get_active_standard_cost,
	get_std_setting,
	r2,
	transfer_target,
)
from periodic_valuation.shared.immutable import KERNEL_FLAG
from periodic_valuation.shared.periods import assert_posting_allowed, current_period_day, is_backdate_period


def post_via_std_kernel(controller, sl_entries):
	if controller.docstatus == 2:
		frappe.throw(
			_("Direct cancellation is blocked for Periodic Standard Cost items. Use Create Cancellation."),
			title=_("Immutable Ledger"),
		)
	if controller.doctype == "Subcontracting Receipt":
		frappe.throw(
			_("Subcontracting is not supported for Periodic Standard Cost items in this release."),
			title=_("Not Supported"),
		)
	is_return = bool(controller.get("is_return"))
	is_cancellation = bool(controller.get("is_cancellation"))

	# DR-17 idempotency: a re-entered voucher must not double-post
	from periodic_valuation.shared.routing import rows_to_post

	sl_entries = rows_to_post(controller, sl_entries)
	if not sl_entries:
		return

	from periodic_valuation.periodic_moving_average.kernel import _stamp_document_intent

	_stamp_document_intent(controller, is_cancellation, is_return)

	if controller.doctype == "Stock Reconciliation":
		for sle in sl_entries:
			_post_opening_std(controller, sle)
		return

	# the sort is stable and must stay so: within a warehouse it keeps core's
	# order, which for a transfer's Cancellation is stock coming back (its
	# source rows) before stock going out, so _block_negative_warehouse meets
	# the document's net effect on the warehouse
	entries = sorted(
		sl_entries,
		key=lambda s: (s.get("item_code"), s.get("warehouse") or "", str(s.get("posting_date"))),
	)
	# a warehouse transfer's two legs (one row, one negative and one positive
	# stock-ledger row) post together (client ticket TSK-2026-01165 point 4;
	# client design 5.8, plan "Transfer between valuation areas")
	from periodic_valuation.periodic_moving_average.kernel import _pair_transfers

	pairs, entries = _pair_transfers(controller, entries)
	for out_sle, in_sle in pairs:
		_post_transfer_std(controller, out_sle, in_sle)
	for sle in entries:
		_post_entry(controller, sle, is_return)


def _post_entry(controller, sle, is_return):
	company = controller.company
	item_code = sle.get("item_code")
	posting_date = getdate(sle.get("posting_date"))
	period = assert_posting_allowed(company, posting_date)
	engine = StdEngine(company, item_code, sle.get("warehouse"))

	if controller.get("is_cancellation"):
		_post_cancellation_std(controller, engine, sle, period)
		return

	# the current period is the OPEN Inventory Period, not the calendar month (DR-64)
	today = current_period_day(company)
	cross_month, cross_fy = _backdate_class(engine, posting_date, today, period)
	reopened = _reopened_late_entry(period, cross_month)

	scv = get_active_standard_cost(company, item_code, sle.get("warehouse"), posting_date)
	sc = flt(scv.standard_cost)
	qty = flt(sle.get("actual_qty"))
	companion = None
	source = (controller.doctype, controller.name, sle.get("voucher_detail_no"))

	if qty > 0 and not is_return:
		trans = "REC (BY)" if (cross_month and cross_fy) else ("REC (BD)" if cross_month else "Rec")
		ac = flt(sle.get("incoming_rate"))
		# DR-28 m1 parity with MAP: a foreign-currency receipt stamps its exchange
		# rate so the invoice-difference FX split never needs a runtime join
		fx_rate = flt(controller.get("conversion_rate"))
		engine.post(trans=trans, posting_date=posting_date, qty=qty, sc=sc, ac=ac,
			source=source, cost_version=scv.name,
			exchange_rate_at_receipt=fx_rate if fx_rate and fx_rate != 1 else None,
			offset_account=_row_offset_account(controller, sle))
		value = r2(qty * sc)
		companion = (trans, qty)
	elif qty < 0 and not is_return:
		_block_negative_stock(engine, -qty, on=posting_date)
		trans = "Issue (BY)" if (cross_month and cross_fy) else ("Issue (BD)" if cross_month else "Iss")
		engine.post(trans=trans, posting_date=posting_date, qty=-qty, sc=sc,
			source=source, cost_version=scv.name, offset_account=_row_offset_account(controller, sle))
		value = r2(qty * sc)
		companion = (trans, -qty)
	elif is_return and qty < 0:
		_block_negative_stock(engine, -qty, on=posting_date)
		# purchase return (PR intent): stock leg at SC; AC = the returned row's
		# actual rate (sle.incoming_rate is 0 for outgoing returns), so the
		# PPV pool gives back the original variance (workbook PR row)
		ac = flt(sle.get("incoming_rate"))
		if not ac:
			row = next((x for x in controller.get("items") or []
				if x.name == sle.get("voucher_detail_no")), None)
			ac = flt(row.base_net_rate) if row else 0.0
		trans = "PR"
		engine.post(trans=trans, posting_date=posting_date, qty=-qty, sc=sc, ac=ac,
			source=source, cost_version=scv.name)
		value = r2(qty * sc)
	else:
		# a return of an issue of an earlier period (DR-74): SR - Future - In,
		# expense reversed at the issue's own cost, the difference to the
		# Revaluation Reserve
		from periodic_valuation.periodic_standard_cost.previous_period_returns import (
			earlier_period,
			post_previous_period_return,
			referenced_issue,
		)

		orig = referenced_issue(controller, sle, engine)
		if orig and earlier_period(engine, orig, posting_date):
			post_previous_period_return(controller, engine, sle, period, orig, qty, posting_date, source)
			return
		# sales return (SR intent): new movement at posting-date STD (phase-1
		# rule) - within the issue's period, or naming no issue
		trans = "SR"
		engine.post(trans=trans, posting_date=posting_date, qty=qty, sc=sc, ac=sc,
			source=source, cost_version=scv.name)
		value = r2(qty * sc)

	_write_sle_and_state(controller, engine, sle, period, qty, sc, value, scv_name=scv.name,
		bucket=bucket_of(trans))
	if companion:
		# the bridge into the current period posts after the movement's own
		# balance is written, so a later month's row it may open is seeded
		# from a closing that already holds the movement (STD-015)
		_post_companion_if_needed(engine, controller, sle, companion[0], companion[1], sc, source, today,
			reopened=reopened)
	elif is_return and (cross_month or reopened):
		# DR-73: a backdated return is bridged into the current period, as a
		# backdated receipt or issue is
		from periodic_valuation.periodic_standard_cost.previous_period_returns import bridge_backdated_return

		bridge_backdated_return(engine, sle, qty, sc, source, today, skip_zero=reopened)
	if not cross_month:
		_bridge_release_switch(engine, posting_date, qty, sc, source, today)


def _post_transfer_std(controller, out_sle, in_sle):
	"""Warehouse transfer of a standard-cost item (client design 5.8; plan
	"Transfer between valuation areas"; test case 29).

	Company scope (Valuation Includes Warehouse off): one valuation scope, so
	the move is physical - a TR event on each leg (zero flags: no settlement
	quantity, no variance), the stock ledger moves the value between the two
	warehouses at the standard, and the inventory GL moves only when the two
	warehouses use different inventory accounts.

	Warehouse scope (on): two scopes, two legs. The source issues at its
	standard and the target receives at its own standard with the source
	standard as its actual cost, both against the Stock Transfer Clearing
	Account; the difference q x (source - target standard) is the transfer
	variance, in the target's PPV pool and settled with it. Each leg follows
	its scope's rules as an issue / a receipt does: Block Negative Stock on
	the source, the backdate label and current-period bridge, the release
	switch bridge."""
	company = controller.company
	item_code = out_sle.get("item_code")
	qty = flt(in_sle.get("actual_qty"))
	posting_date = getdate(out_sle.get("posting_date"))
	period = assert_posting_allowed(company, posting_date)
	source = (controller.doctype, controller.name, out_sle.get("voucher_detail_no"))
	today = current_period_day(company)
	out_wh, in_wh = out_sle.get("warehouse"), in_sle.get("warehouse")
	eng_out = StdEngine(company, item_code, out_wh)
	eng_in = StdEngine(company, item_code, in_wh)
	scv_out = _transfer_standard(eng_out, out_wh, posting_date)
	sc_out = flt(scv_out.standard_cost)
	transfer = {"reason_code": "transfer"}

	if not eng_out.include_warehouse:
		from periodic_valuation.shared.accounts import get_inventory_account

		clearing = None
		if get_inventory_account(company, item_code, out_wh) != get_inventory_account(company, item_code, in_wh):
			clearing = _transfer_clearing_account(company)
		for eng, sle, sign in ((eng_out, out_sle, -1), (eng_in, in_sle, 1)):
			eng.post(trans="TR", posting_date=posting_date, qty=qty, sc=sc_out, source=source,
				cost_version=scv_out.name, qty_adj_override=sign * qty, post_gl=bool(clearing),
				offset_account=clearing, extra=transfer)
			_write_sle_and_state(controller, eng, sle, period, sign * qty, sc_out, r2(sign * qty * sc_out),
				scv_name=scv_out.name, bucket="transfer")
		return

	clearing = _transfer_clearing_account(company)
	_block_negative_stock(eng_out, qty, on=posting_date)
	scv_in = _transfer_standard(eng_in, in_wh, posting_date)
	sc_in = flt(scv_in.standard_cost)
	legs = (
		(eng_out, out_sle, -qty, sc_out, None, scv_out, ("Issue (BY)", "Issue (BD)", "Iss"), in_wh),
		(eng_in, in_sle, qty, sc_in, sc_out, scv_in, ("REC (BY)", "REC (BD)", "Rec"), None),
	)
	for eng, sle, signed, sc, ac, scv, names, moved_to in legs:
		cross_month, cross_fy = _backdate_class(eng, posting_date, today, period)
		reopened = _reopened_late_entry(period, cross_month)
		trans = names[0] if (cross_month and cross_fy) else (names[1] if cross_month else names[2])
		eng.post(trans=trans, posting_date=posting_date, qty=qty, sc=sc, ac=ac, source=source,
			cost_version=scv.name, offset_account=clearing, extra=transfer)
		_write_sle_and_state(controller, eng, sle, period, signed, sc, r2(signed * sc), scv_name=scv.name,
			bucket=bucket_of(trans))
		if cross_month or reopened:
			_post_companion_if_needed(eng, controller, sle, trans, qty, sc, source, today, reopened=reopened,
				moved_to=moved_to)
		else:
			_bridge_release_switch(eng, posting_date, signed, sc, source, today)


def _transfer_standard(engine, warehouse, day):
	"""The leg's released standard; for an item valued per warehouse the
	refusal names the warehouse that has none."""
	try:
		return get_active_standard_cost(engine.company, engine.item_code, warehouse, day)
	except frappe.ValidationError:
		if not engine.include_warehouse:
			raise
		frappe.clear_last_message()
		frappe.throw(
			_("{0} has no released standard cost for warehouse {1} on {2}. Release one for that warehouse "
				"before transferring.").format(engine.item_code, warehouse, day),
			title=_("No Standard Cost"),
		)


def _transfer_clearing_account(company):
	account = get_std_setting(company, "transfer_clearing_account")
	if not account:
		frappe.throw(
			_("Set the Stock Transfer Clearing Account in Periodic Standard Cost Settings for {0} to transfer "
				"standard-cost items between warehouses with different inventory accounts or standards.").format(company),
			title=_("Missing Configuration"),
		)
	return account


def post_moved_revaluation(engine, target_wh, *, trans, posting_date, amount, source, sc, ac=None,
		cost_version=None, ref="", entry_date=None):
	"""DR-77: the revaluation of units that left `engine`'s warehouse by
	transfer to `target_wh` - a standard change at the source after they
	left, or the current-period bridge of a backdated transfer - is transfer
	variance of the target, not consumption. The source row is the one an
	issue posts (`trans`, same amount, same pools and balance effect) but
	against the Stock Transfer Clearing Account instead of COGS Adjustment;
	the target receives the opposite amount on the variance route (LC row,
	reason transfer: Dr/Cr Purchase Price Variance against the clearing
	account, in its PPV pool and settled with it), so the clearing account
	nets to zero as it does on the transfer itself. Client design 5.8: the
	target's variance is q x (source standard - target standard), and the
	source standard the moved units carry is the revalued one. A target
	month already settled takes it in the current period."""
	clearing = _transfer_clearing_account(engine.company)
	transfer = {"reason_code": "transfer"}
	engine.post(trans=trans, posting_date=posting_date, source=source, ref=ref, sc=sc, ac=ac,
		t_sc_override=amount, cost_version=cost_version, entry_date=entry_date, offset_account=clearing,
		extra=transfer)
	target = StdEngine(engine.company, engine.item_code, target_wh)
	on = getdate(posting_date)
	if target.is_period_locked(on.year, on.month):
		on = backdate_entry_date(engine.company, current_period_day(engine.company))
	scv = get_active_standard_cost(engine.company, engine.item_code, target_wh, on)
	target.post(trans="LC", posting_date=on, source=source, ref=ref, t_sc_override=0, t_ac_override=-r2(amount),
		cost_version=scv.name, offset_account=clearing, extra=transfer)


def _post_opening_std(controller, sle):
	"""Beg producer (M12): Stock Reconciliation is the go-live opening lever
	for a scope with NO valuation history. Per the workbook's Beg row: qty at
	the active standard cost, opening variance (AC - SC) into both PPV pools,
	offset FY Carry Forward (DR-06). All later corrections stay blocked -
	Stock Count moves quantity, a cost version release moves value."""
	company = controller.company
	item_code = sle.get("item_code")
	posting_date = getdate(sle.get("posting_date"))
	period = assert_posting_allowed(company, posting_date)
	engine = StdEngine(company, item_code, sle.get("warehouse"))

	if engine.has_history():
		frappe.throw(
			_(
				"Stock Reconciliation for Periodic Standard Cost items is limited to the opening "
				"entry of a scope with no valuation history. Use Stock Count (quantity) or "
				"release a new cost version (value) for corrections."
			),
			title=_("Not Supported"),
		)

	target_qty = flt(
		sle.get("qty_after_transaction")
		if sle.get("qty_after_transaction") is not None
		else sle.get("actual_qty")
	)
	if target_qty <= 0:
		frappe.throw(_("Opening quantity must be positive for {0}.").format(item_code))

	scv = get_active_standard_cost(company, item_code, sle.get("warehouse"), posting_date)
	sc = flt(scv.standard_cost)
	ac = flt(sle.get("valuation_rate")) if sle.get("valuation_rate") not in (None, "") else sc
	source = (controller.doctype, controller.name, sle.get("voucher_detail_no"))
	engine.post(trans="Beg", posting_date=posting_date, qty=target_qty, sc=sc, ac=ac,
		source=source, cost_version=scv.name)
	_write_sle_and_state(controller, engine, sle, period, target_qty, sc, r2(target_qty * sc), scv_name=scv.name,
		bucket="receipt")


def _post_cancellation_std(controller, engine, sle, period):
	"""Exact reversal with reference for a same-doctype Cancellation document."""
	original = controller.get("cancellation_against")
	if not original:
		frappe.throw(_("Cancellation document must reference the original via Cancellation Against."))
	detail = sle.get("voucher_detail_no")
	# the original's row this row takes back, paired as the quantity check
	# pairs it (cancellation.original_rows): by its link, else the row at its
	# own place
	from periodic_valuation.periodic_moving_average.cancellation import note_taken, original_row_of, row_value, taken_of

	orig_detail = original_row_of(controller, detail)
	row = next((x for x in controller.get("items") or [] if x.name == detail), None)
	if not orig_detail:
		orig_detail = row and (
			row.get("purchase_receipt_item") or row.get("dn_detail") or row.get("delivery_note_item")
		)
	positional = controller.doctype == "Stock Entry" and not orig_detail
	if positional or (orig_detail and not frappe.db.exists(
			"Stock Entry Detail" if controller.doctype == "Stock Entry" else controller.doctype + " Item",
			{"name": orig_detail, "parent": original})):
		# a Stock Entry's Cancellation rows carry no link to the original's rows
		# (a two-row entry reversed both rows on its first row and refused the
		# second, "already reversed" - TSK-2026-01165 testing); like an
		# un-return (DR-72), below, its own row is the one at the same position
		# an un-return (DR-72) is the return's copy: its row link names the
		# GRAND-original's row, not the return's; the return's own row is the
		# one at the same position (copy_doc keeps the order)
		rows = controller.get("items") or []
		position = next((i for i, x in enumerate(rows) if x.name == detail), None)
		child = "Stock Entry Detail" if controller.doctype == "Stock Entry" else controller.doctype + " Item"
		originals_rows = frappe.get_all(child, filters={"parent": original}, pluck="name", order_by="idx")
		orig_detail = originals_rows[position] if position is not None and position < len(originals_rows) else None
	filters = {
		"source_doctype": controller.doctype, "source_docname": original,
		"item_code": engine.item_code, "is_cancelled": 0,
		"std_trans": ("!=", ""),
	}
	if orig_detail:
		filters["source_detail_name"] = orig_detail
	rows = frappe.get_all("Inventory Valuation Event", filters=filters, fields=["name", "warehouse", "reason_code"])
	# a transfer's two legs share the row: each leg of the Cancellation
	# reverses the events of its own warehouse (TSK-2026-01165 point 4)
	if any(r.reason_code == "transfer" for r in rows):
		rows = [r for r in rows if r.warehouse == sle.get("warehouse")]
	originals = [r.name for r in rows]
	if not originals:
		frappe.throw(_("No STD valuation events found for {0} to reverse.").format(original))

	source = (controller.doctype, controller.name, detail)
	cd = getdate(sle.get("posting_date"))
	orig_rows = [frappe.get_doc("Inventory Valuation Event", n) for n in originals]
	primaries = [r for r in orig_rows if bucket_of(r.std_trans)]
	others = [r for r in orig_rows if not bucket_of(r.std_trans)]

	# The part of the row this Cancellation takes back (D-123 amendment: an
	# entry of no order can still be cancelled in part; W11 F4: a row edited
	# to 3 of an issue of 4 used to post the whole 4). `share` of every event
	# of the row is reversed, after `before` of it went in earlier
	# Cancellations; a whole row is share 1, before 0, and posts as always.
	whole = max((abs(flt(r.qty_adj)) for r in primaries), default=0.0)
	want = abs(flt(sle.get("actual_qty")))
	primary = max(primaries, key=lambda r: abs(flt(r.qty_adj))) if whole else None
	taken = taken_of(controller, primary.name) if primary else None
	# shares from quantities: this part's `upto` is the next part's `before`
	# to the last digit
	before = taken.mirrored_qty / whole if taken else 0.0
	share, upto = 1.0, 1.0
	# anything taken back before - an exact part, or an SR - Future part of an
	# issue of an earlier period - makes this a part (W11 review S-2)
	if whole and want and (taken.share or flt(want - whole, 6) != 0):
		share = want / whole
		upto = flt(taken.mirrored_qty + want, 6) / whole if before else share
		if flt(want - whole * (1 - taken.share), 6) > 0:
			# the document's own check (cancellation.validate_cancellation_quantities)
			# refuses this at save; the kernel never takes back more than is left
			frappe.throw(_("{0} has {1} of {2} left to take back; this Cancellation row takes back {3}.").format(
				original, flt(whole * (1 - taken.share), 6), engine.item_code, want), title=_("More Than the Original"))

	from periodic_valuation.periodic_moving_average.kernel import (
		ScopeState,
		recompute_closing,
		write_sle,
		write_value_sle,
	)
	from periodic_valuation.shared.periods import get_period

	from periodic_valuation.periodic_standard_cost.previous_period_returns import (
		ISSUE_PRIMARIES,
		earlier_period,
		post_previous_period_return,
		uncount_reversed_later,
	)

	# DR-74: an issue of an earlier period reversed in a later one comes back
	# as SR - Future (inventory at today's standard, the expense at the
	# issue's own cost) - not as a mirror netting this period's issues. Its
	# backdate bridge, if it had one, stays: it is part of what the issue
	# cost, and SR - Future reverses that cost in full
	# (a transfer's out-leg is not consumption: it is reversed exactly, with
	# its other leg, below)
	if len(primaries) == 1 and primaries[0].std_trans in ISSUE_PRIMARIES \
			and primaries[0].reason_code != "transfer" and earlier_period(engine, primaries[0], cd):
		orig = primaries[0]
		# linked to the issue by reference, not as an exact reversal (it is
		# priced at today's standard); a further Cancellation of the document
		# takes back at most what is left (validate_cancellation_quantities)
		post_previous_period_return(controller, engine, sle, period, orig,
			abs(flt(orig.qty_adj)) if share == 1 else want, cd, source)
		note_taken(controller, orig.name, want if share != 1 else whole, whole, mirrored=False)
		return

	# a cancellation that takes quantity out - a receipt's, a sales return's -
	# is held to the same negative-stock block as an issue (DR-10)
	out_qty = sum(flt(r.qty_adj) for r in orig_rows) * share
	if out_qty > 0:
		if primaries and primaries[0].std_trans == "TR":
			# a company-scope transfer does not change the scope's quantity:
			# its cancellation takes stock out of the target WAREHOUSE
			_block_negative_warehouse(engine, sle.get("warehouse"), out_qty, cd)
		else:
			_block_negative_stock(engine, out_qty, on=cd)

	# 1. exact reversal. The movement posts on the cancellation's own date
	# (STD-014; Apr-22 decision 8) at the ORIGINAL standard cost. The rows
	# that bridged a backdated original into a later month (its "- Rev"
	# companions) are reversed where they were posted - their own date while
	# that period is open (reverse_event's rule) - so the later month gives
	# back exactly what it received (STD-017)
	# a receiving row of an entry carrying Additional Costs: a part's actual
	# cost is what its own row shows (cancellation.row_value), the part that
	# leaves nothing of the row what is left of it; stock stays at standard
	worth = row_value(controller, detail) if whole and (taken.share or share < 1) else None
	mirror, primary_mirrors = None, []
	for r in primaries:
		actual = None
		if worth is not None and bucket_of(r.std_trans) == "receipt" and flt(r.total_ac):
			actual = flt(flt(r.total_ac) + taken_of(controller, r.name).mirrored_ac, 2) if flt(upto, 9) >= 1 \
				else (worth if flt(r.total_ac) > 0 else -worth)
		mirror = engine.reverse_event(r.name, source=source, posting_date=cd, correct_settled=False,
			share=share, before=before, upto=upto, actual=actual)
		primary_mirrors.append(mirror)
	# ...but a cancellation dated in a later month than the companion's takes
	# the units out in its own month: the companion's month still holds them
	# at the standard the companion brought them to
	earlier = lambda r: (int(r.period_year), int(r.period_month)) < (cd.year, cd.month)
	other_mirrors = [engine.reverse_event(r.name, source=source, posting_date=cd if earlier(r) else None,
		correct_settled=False, share=share, before=before, upto=upto) for r in others]
	engine.correct_settled_consumption(orig_rows, source, cd, share=share, before=before, upto=upto)
	mirror = mirror or (other_mirrors[0] if other_mirrors else None)
	for r, m in zip(primaries, primary_mirrors):
		note_taken(controller, r.name, want if share != 1 else abs(flt(r.qty_adj)), abs(flt(r.qty_adj)),
			value=flt(m.get("value_delta")), ac=flt(m.total_ac))

	qty = -sum(flt(r.qty_adj) for r in orig_rows) if share == 1 else sum(flt(m.qty_adj) for m in primary_mirrors)
	mirror_period = get_period(engine.company, mirror.posting_date) or period
	same = lambda m: (getdate(m.posting_date).year, getdate(m.posting_date).month) == \
		(mirror_period.period_year, mirror_period.period_month)
	# value booked with the movement: the movement itself and any reversed
	# companion that lands in the same month (as before); a companion that
	# lands in a later month restates that month's balance there
	# (other_mirrors are the reversing events - already negated - so they are
	# added: subtracting them left a cancelled backdated receipt's bridge in
	# the balance, qty 0 with value, found in TSK-2026-01165 testing)
	value = (-sum(flt(r.total_sc) for r in primaries) if share == 1 else sum(flt(m.total_sc) for m in primary_mirrors)) \
		+ sum(flt(m.total_sc) for m in other_mirrors if same(m)) if primaries else -sum(flt(r.total_sc) for r in orig_rows)

	scope = ScopeState(engine.company, engine.item_code, sle.get("warehouse"))
	ipb = scope.load(mirror_period)
	# a cancellation nets the bucket its ORIGINAL filled (DR-31, as MAP):
	# cancelling an issue reduces Issues, cancelling a purchase return puts
	# Receipts back (client ticket STD-013, 08/10/2026)
	primary = primaries[0].std_trans if primaries else None
	if qty:
		_book_bucket(ipb, bucket_of(primary), qty, value)
	else:
		ipb.reval_value = r2(flt(ipb.reval_value) + value)
	recompute_closing(ipb)
	scope.save(ipb, source=(controller.doctype, controller.name))
	engine.refresh_ipb_pools(ipb.period_year, ipb.period_month)  # STD-013: pools stay current
	# a movement dated in an earlier month carries into every later month's
	# balance (Carryover), as any backdated posting does (STD-015 / STD-017)
	_cascade_backdated_ipb(scope, mirror_period, qty, value, source=(controller.doctype, controller.name))
	mirrored = dict(sle)
	mirrored["actual_qty"] = qty
	mirrored["posting_date"] = mirror.posting_date
	if qty:
		write_sle(controller, mirrored, scope, ipb, value)
	elif value:
		write_value_sle(scope, ipb, source=source, posting_date=mirror.posting_date,
			value_delta=value, stock_uom=sle.get("stock_uom"))
	for m in other_mirrors:
		if not same(m) and flt(m.total_sc):
			book_revaluation(engine, getdate(m.posting_date), flt(m.total_sc), source, stock_uom=sle.get("stock_uom"))

	if primaries and primaries[0].std_trans in PREVIOUS_RETURN_FAMILY:
		uncount_reversed_later(engine, primaries[0], primaries[0].qty_adj if share == 1 else -qty)
	bridge_cancelled_before_switch(engine, orig_rows, source, current_period_day(engine.company), share=share,
		before=before, upto=upto)
	if qty and primaries and primaries[0].std_trans != "TR":
		_revalue_returned_quantity(engine, sle, source, primaries[0], qty, cd, mirror_period,
			prior=(-1 if flt(primaries[0].qty_adj) > 0 else 1) * taken.mirrored_qty if taken else 0.0)


def _revalue_returned_quantity(engine, sle, source, orig, qty, cd, mirror_period, prior=0.0):
	"""Client ticket STD-017 (12/10/2026; DR-66): after the exact reversal at
	the original standard cost, the books stand where they would had the
	document never been posted.

	In the cancellation's month, and for a cancellation dated in the previous
	open month (a Backdate Transaction, DR-64) then in the current one:

	1. the cost changes booked since charged an issued quantity to
	   consumption (REV out, COGS Adjustment - or the target's transfer
	   variance, DR-77): what each charged it is taken back from there;
	2. what is still missing for this cancellation's stock effect, up to that
	   month, to be quantity x the standard in force at the month's end goes to
	   the Revaluation Reserve.

	Step 2 is measured against what this cancellation has already posted - the
	reversal, the reversed bridges and companions, a release switch's
	give-back - so nothing is given back twice whichever of them it has. It
	used to add up the standards' differences case by case, and each kind of
	bridge it did not name came back twice or not at all.

	`prior`: what earlier Cancellations of the same row took back (signed as
	`qty`). Each figure of this part is then the whole's own expression on
	the figures so far - the cost changes at (prior + qty) units; quantity so
	far x standard less the stock effect so far, rounded once - less the same
	figure before this part, so the parts come to the cent of one whole
	Cancellation, at a half-cent tie too (W11 conformance R275: 7 x 10.335 =
	72.345 taken back 1 + 2 + 4 left a cent on the Reserve when each part
	rounded quantity x standard before taking its stock effect off)."""
	from periodic_valuation.shared.periods import get_period

	company, today = engine.company, current_period_day(engine.company)
	stock_uom = sle.get("stock_uom")
	issue_family = bucket_of(orig.std_trans) == "issue"
	# a transfer out-leg's share of a cost change went to its target's
	# transfer variance (DR-77): it comes back from there
	moved_to = transfer_target(orig) if issue_family and orig.reason_code == "transfer" else None
	charged = _charged_to_consumption(engine, orig) if issue_family else {}

	def priced(rate):
		if not prior:
			return qty * rate
		return r2((prior + qty) * rate) - r2(prior * rate)

	# the rows of the earlier parts: what they posted to the stock value, and
	# how much of it was this step's own give-back
	earlier = {(m.source_docname, m.source_detail_name) for m in frappe.get_all("Inventory Valuation Event",
		filters={"reversal_of": orig.name, "is_cancelled": 0, "source_docname": ("!=", source[1])},
		fields=["source_docname", "source_detail_name"])} if prior else set()
	posted = frappe.get_all("Inventory Valuation Event", filters={**engine._scope_filters(), "is_cancelled": 0,
		"source_docname": ("in", sorted({d for d, _r in earlier}))}, fields=["source_docname", "source_detail_name",
		"total_sc", "std_trans", "reversal_of", "period_year", "period_month"]) if earlier else []

	def before(month, label):
		mine = [r for r in posted if (r.source_docname, r.source_detail_name) in earlier
			and (int(r.period_year), int(r.period_month)) <= month]
		return (flt(sum(flt(r.total_sc) for r in mine), 2),
			flt(sum(flt(r.total_sc) for r in mine if r.std_trans == label and not r.reversal_of), 2))

	def post(trans, day, amount, to_target=None):
		amount = r2(amount)
		if not amount:
			return
		version = get_active_standard_cost(company, engine.item_code, engine.physical_warehouse, day)
		values = dict(trans=trans, posting_date=day, source=source, ref=source[1], sc=flt(version.standard_cost),
			ac=flt(orig.standard_cost), cost_version=version.name)
		if to_target:
			post_moved_revaluation(engine, to_target, amount=amount, **values)
		else:
			engine.post(t_sc_override=amount, **values)
		book_revaluation(engine, day, amount, source, stock_uom=stock_uom)

	stages = [(mirror_period, cd, "Rev Reverse")]
	if is_backdate_period(mirror_period):
		on = backdate_entry_date(company, today)
		current = get_period(company, on)
		if current:
			stages.append((current, on, "REC (BD) - Rev"))
	done = (0, 0)
	for period, day, label in stages:
		month = (int(period.period_year), int(period.period_month))
		post("REV out Reverse", day, priced(sum(v for m, v in charged.items() if done < m <= month)), to_target=moved_to)
		# a month's standard is the one in force at its end; the current month's,
		# the one in force today (a release switch changed it inside the month)
		at = today if month == (today.year, today.month) else frappe.utils.get_last_day(f"{month[0]}-{month[1]:02d}-01")
		standard = flt(get_active_standard_cost(company, engine.item_code, engine.physical_warehouse, at).standard_cost)
		if not prior:
			post(label, day, qty * standard - _stock_effect(engine, source, month))
		else:
			effect, given = before(month, label)
			# the stock effect so far is a sum of cents: rounded to them, the
			# last part meets the whole's own figures to the last digit
			so_far = flt(effect - given + _stock_effect(engine, source, month), 2)
			post(label, day, r2((prior + qty) * standard - so_far) - given)
		done = month


def _charged_to_consumption(engine, issue):
	"""{(year, month): amount a unit} each cost change booked since charged the
	units of `issue` to consumption for (its REV out row): the changes that
	revalued a period the issue is in - its month for an MTD item, every month
	of its fiscal year from its own on for a YTD item."""
	own = (int(issue.period_year), int(issue.period_month))
	return {month: change for month, change in engine.cost_changes_since(issue).items()
		if month == own or (engine.view == "YTD" and month[0] == own[0])}


def _stock_effect(engine, source, month):
	"""What the document row `source` has posted to the scope's stock value, up
	to and including `month`."""
	return flt(sum(flt(e.total_sc) for e in frappe.get_all("Inventory Valuation Event", filters={
		**engine._scope_filters(), "source_doctype": source[0], "source_docname": source[1],
		"source_detail_name": source[2], "is_cancelled": 0},
		fields=["total_sc", "period_year", "period_month"])
		if (int(e.period_year), int(e.period_month)) <= month), 2)


def _stamp_standard_cost(scope, ipb_name, period):
	"""A new standard-cost row shows the standard in force at its month's
	start. Read-only: the resolver, never the pricing lookup, which may post
	a pending boundary revaluation."""
	from periodic_valuation.periodic_standard_cost.engine import resolve_version

	day1 = getdate(f"{period.period_year}-{period.period_month:02d}-01")
	filters = {"company": scope.company, "item_code": scope.item_code, "status": "RELEASED"}
	if scope.include_warehouse:
		filters["warehouse"] = scope.physical_warehouse
	scv = resolve_version(frappe.get_all("Item Standard Cost Version", filters=filters,
		fields=["name", "standard_cost", "valid_from_year", "valid_from_month", "price_from_year",
			"price_from_month", "switch_on_release", "effective_from", "effective_to", "released_on"]), day1)
	if not scv:
		return
	sc = flt(scv.standard_cost)
	qty = flt(frappe.db.get_value("Inventory Period Balance", ipb_name, "closing_qty"))
	frappe.db.set_value("Inventory Period Balance", ipb_name, {"period_standard_cost": sc,
		"moving_avg_price": sc, "active_cost_version": scv.name,
		"closing_reference_value": r2(qty * sc)}, update_modified=False)


def split_opening_at_period_open(scope, ipb_name, period):
	"""Client ticket STD-015 (reopened 12/10/2026): Opening is fixed when the
	Inventory Period opens. An item's row for the month can appear later (at
	its first posting there); what earlier months received after the period
	opened is then Carryover, not Opening. The total is unchanged."""
	if not period:
		return
	_stamp_standard_cost(scope, ipb_name, period)
	if not period.get("creation"):
		return
	filters = {"company": scope.company, "item_code": scope.item_code, "is_cancelled": 0,
		"std_trans": ("!=", ""), "creation": (">", period.creation)}
	if scope.include_warehouse:
		filters["warehouse"] = scope.physical_warehouse
	carry_qty = carry_value = 0.0
	for e in frappe.get_all("Inventory Valuation Event", filters=filters,
			fields=["period_year", "period_month", "qty_adj", "total_sc"]):
		if (e.period_year, e.period_month) < (period.period_year, period.period_month):
			carry_qty += flt(e.qty_adj)
			carry_value += flt(e.total_sc)
	if not carry_qty and not carry_value:
		return
	row = frappe.db.get_value("Inventory Period Balance", ipb_name,
		["opening_qty", "opening_value", "carryover_qty", "carryover_value"], as_dict=True)
	frappe.db.set_value("Inventory Period Balance", ipb_name, {
		"opening_qty": flt(row.opening_qty) - carry_qty,
		"opening_value": r2(flt(row.opening_value) - carry_value),
		"carryover_qty": flt(row.carryover_qty) + carry_qty,
		"carryover_value": r2(flt(row.carryover_value) + carry_value),
	}, update_modified=False)


# Stock Entry purposes that make stock of other stock (DR-80): a repack, a
# disassembly, and the production entries of a Work Order ERPNext costs itself
ROW_ACCOUNT_PURPOSES = ("Repack", "Disassemble", "Manufacture", "Material Consumption for Manufacture")


def _row_offset_account(controller, sle):
	"""The account a standard-cost issue or receipt offsets stock against
	where it is not the client STD design's default (§5.3: an issue against
	Cost of Goods Sold, a receipt against Stock Received But Not Billed).
	None leaves the default.

	It is the account on the document's row, by the lookup the moving
	average kernel uses (shared.accounts.voucher_expense_account), for a
	Stock Entry
	- raised by an Asset Capitalization or an Asset Repair: the account the
	  asset side's journal clears, for the issue and for the receipt that
	  returns the materials on a reversal (TSK-2026-00902, Vivek 12/10/2026,
	  the narrow version);
	- of a purpose in ROW_ACCOUNT_PURPOSES, both sides (DR-80, Vivek
	  22/12/2026, extending TSK-2026-00902), each on its own row's account
	  and cost centre, as ERPNext's own posting does. Where the rows share
	  one account it takes what went in and gives what came out and nets to
	  zero over the entry; rows on two accounts (ERPNext fills each with its
	  item's default when none is typed) keep the issue on one and the
	  receipt on the other. What ERPNext leaves stays: a disassembly's
	  difference between the product and its parts.

	A Material Issue, a Material Receipt, a transfer and every other
	document keep the default, as signed. A Cancellation never asks: it
	reverses what the rows it undoes posted, account by account (the exact
	reversal mirrors their GL; SR - Future, DR-74, reads the issue's account
	from it), so an entry keeps the accounts it was posted with."""
	if controller.doctype != "Stock Entry" or not (
			controller.get("asset_capitalization") or controller.get("asset_repair")
			or controller.get("purpose") in ROW_ACCOUNT_PURPOSES):
		return None
	from periodic_valuation.shared.accounts import voucher_expense_account

	return voucher_expense_account(controller, sle)


def _backdate_class(engine, posting_date, today, period):
	"""DR-09 label rules (m11): decide whether a backdated posting carries a
	(BD)/(BY) label or posts plain.

	- Post-reopen late entries post PLAIN: the target period was settled and
	  Sett-Reversed (V2.03 base #23). The label only: the month is still the
	  previous open period, so a standard change since is bridged into the
	  current period (_reopened_late_entry).
	- (BY) exists only inside the prior-FY soft-close window: the immediately
	  previous fiscal year, before its December is live-settled. Outside the
	  window the backdate is refused (post a current-dated correction).

	A Backdate Transaction is one dated in a PREV_OPEN_UNSETTLED period, not
	simply in an earlier calendar month (client 08/10/2026, DR-64); `today`
	is the current period's day (shared.periods.current_period_day).
	"""
	cross_month = is_backdate_period(period)
	if not cross_month:
		return False, False

	# reopened period: a cancelled settlement exists and no live one
	reopened = not engine.is_period_locked(posting_date.year, posting_date.month) \
		and frappe.db.exists("Inventory Period Settlement", {
			"company": engine.company, "item_code": engine.item_code,
			"warehouse": engine.warehouse or "",
			"period_year": posting_date.year, "period_month": posting_date.month,
			"cancelled": 1,
		})
	if reopened:
		return False, False

	cross_fy = posting_date.year != today.year
	if cross_fy:
		if posting_date.year != today.year - 1 or engine.is_period_locked(today.year - 1, 12):
			frappe.throw(
				_(
					"Backdating into {0} is outside the prior-year soft-close window "
					"((BY) covers only the previous fiscal year before its December is "
					"settled). Post a current-dated correction instead."
				).format(posting_date),
				title=_("Backdate Window Closed"),
			)
	return cross_month, cross_fy


def _reopened_late_entry(period, cross_month):
	"""A late entry into a reopened month (Sett-Reversed, no live
	settlement): _backdate_class labels it plain, yet the month is still the
	previous open period (DR-64).

	The re-settlement does not absorb a change of standard between that month
	and the current one: it settles the variance, not the standard. Without a
	bridge the current period carried the units at the old standard (client
	ticket TSK-2026-01165 point 7, 02/12/2026: MH S71, 5 units received 09/09
	at 1,200 after September's settlement was reversed; October held 14,000
	for 13 units at a 1,000 standard). So it is bridged like a backdate; only
	the label stays plain (DR-76)."""
	return not cross_month and is_backdate_period(period)


def _post_companion_if_needed(engine, controller, sle, trans, qty, sc_original, source, today, reopened=False,
		moved_to=None):
	"""Cross-month/FY backdate companion: bridges qty x (current SC - original SC)
	in the current period (audit-only when the SC is unchanged).

	`reopened`: the plain primary of a late entry into a reopened month
	(_reopened_late_entry). Its bridge carries the backdate companion's label
	and posts only when the standard changed - with none to bridge the plain
	posting stands alone, as in the workbook (V2.03 base #23).

	`moved_to`: a transfer out-leg's target warehouse. Its same-year bridge
	is the target's transfer variance, not COGS Adjustment (DR-77). The
	cross-year bridge (Issue (BY) - Rev) only takes back the Revaluation
	Reserve credit the new year's revaluation gave units already gone, as
	an issue's does: it stays."""
	if reopened:
		cross_fy = getdate(sle.get("posting_date")).year != today.year
		trans = {"Rec": "REC (BY)" if cross_fy else "REC (BD)",
			"Iss": "Issue (BY)" if cross_fy else "Issue (BD)"}.get(trans)
	if trans not in ("REC (BD)", "Issue (BD)", "REC (BY)", "Issue (BY)"):
		return
	current = get_active_standard_cost(
		engine.company, engine.item_code, engine.physical_warehouse, today
	)
	delta = flt(current.standard_cost) - flt(sc_original)
	companion_value = r2(qty * delta)
	if trans.startswith("Issue"):
		companion_value = -companion_value
	if reopened and not companion_value:
		return
	# zero-delta companions still post (simulators' zero-bridging rows): the
	# audit chain must show the bridge was evaluated, not skipped. Dated by
	# the Revaluation Posting Date option (STD-004, DR-59)
	on = backdate_entry_date(engine.company, today)
	if moved_to and trans == "Issue (BD)" and companion_value:
		post_moved_revaluation(engine, moved_to, trans="Issue (BD) - Rev", posting_date=on,
			amount=companion_value, source=source, sc=current.standard_cost, cost_version=current.name,
			ref=source[1])
	else:
		engine.post(
			trans=f"{trans} - Rev", posting_date=on, qty=qty,
			sc=current.standard_cost, source=source, ref=source[1],
			t_sc_override=companion_value, cost_version=current.name,
		)
	if companion_value:
		# the companion's stock leg must land in today's balance too, or the
		# GL == movement-table identity breaks at period close; and it is
		# mirrored into the stock ledger (DR-02) - without it core stock
		# reports drifted by exactly this amount (UAT: ABC Item - STD YTD
		# Test - MH S03, 20,000)
		book_revaluation(engine, on, companion_value, source, stock_uom=sle.get("stock_uom"))


def _bridge_release_switch(engine, posting_date, qty, sc_posted, source, today, before=0.0):
	"""DR-50 (amended 05/10/2026), late entries: a movement dated before a
	cost switch that happened at release keeps the cost in force on its date,
	but the release revalued the stock on hand without it. Bridge the
	difference into today - qty x (current - posted cost), Stock In Hand
	against the Standard Cost Revaluation Reserve - as a Rev Rel row of the
	version now in force, so the settlement treats it as part of that
	release's revaluation. Same-month only: a cross-month backdate carries
	its own (BD)/(BY) companion. A cancellation reverses the bridge with the
	rest of the document's events. A late entry into a reopened month posts
	plain and is bridged like a backdate when the standard changed
	(_reopened_late_entry)."""
	if not qty or posting_date >= today or (posting_date.year, posting_date.month) != (today.year, today.month):
		return
	current = get_active_standard_cost(engine.company, engine.item_code, engine.physical_warehouse, today)
	if not current.switch_on_release:
		return
	# `before`: the quantity of the same issue taken back before, in parts
	# (an SR - Future part): the bridge so far, less the bridge before it
	change = flt(current.standard_cost) - flt(sc_posted)
	amount = r2((before + qty) * change) - r2(before * change) if before else r2(qty * change)
	if not amount:
		return
	engine.post(trans="Rev Rel", posting_date=today, source=source, ref=source[1],
		sc=current.standard_cost, ac=sc_posted, t_sc_override=amount, cost_version=current.name)
	book_revaluation(engine, today, amount, source)


def bridge_cancelled_before_switch(engine, originals, source, today, share=1.0, before=0.0, upto=None):
	"""Cancellation counterpart of _bridge_release_switch: the reversal goes
	out at the original cost, but when the original movement was on the books
	at a release switch since then, that release revalued it - give the
	revaluation back with the movement (qty x (current - original cost), less
	what its backdate companion had already bridged) as a row of that release,
	so its settlement shares the rest. A late entry carried its own bridge,
	which is reversed instead. A Cancellation that takes back `share` of the
	rows after earlier ones took `before` gives back that part."""
	current = get_active_standard_cost(engine.company, engine.item_code, engine.physical_warehouse, today)
	if not current.switch_on_release or any(r.std_trans == "Rev Rel" for r in originals):
		return
	switched = switched_at(current.name)
	moved = [r for r in originals if flt(r.qty_adj) and r.creation < switched]
	if not moved:
		return
	bridged = sum(flt(r.total_sc) for r in originals if r.std_trans.endswith(" - Rev"))
	whole = bridged - sum(flt(r.qty_adj) * (flt(current.standard_cost) - flt(r.standard_cost)) for r in moved)
	upto = before + share if upto is None else upto
	amount = r2(whole) if share == 1 and not before else r2(whole * upto) - r2(whole * before)
	if not amount:
		return
	engine.post(trans="Rev Rel", posting_date=today, source=source, ref=source[1],
		sc=current.standard_cost, ac=moved[0].standard_cost, t_sc_override=amount, cost_version=current.name)
	book_revaluation(engine, today, amount, source)


def switched_at(version):
	"""When a release switch took effect on the books: the creation of the
	version's first Rev Rel event - its release, or its re-stamp for a
	version released under the old period-end rule (which revalued the
	stock on hand at the re-stamp, movements entered since its release
	included)."""
	first = frappe.get_all("Inventory Valuation Event",
		filters={"cost_version": version, "std_trans": "Rev Rel", "source_docname": version},
		fields=["creation"], order_by="creation asc", limit=1)
	return first[0].creation if first else frappe.db.get_value("Item Standard Cost Version", version, "released_on")


def book_revaluation(engine, day, amount, source, standard_cost=None, stock_uom=None):
	"""Carry a value-only standard-cost revaluation into the period balance
	(and every later balance row already open) and the stock ledger (DR-02).
	`standard_cost` restates the balance's active cost when the revaluation
	switches it. The one path for revaluations, release switches, their
	bridges and the backdate companions."""
	from periodic_valuation.periodic_moving_average.kernel import (
		ScopeState,
		recompute_closing,
		write_scope_value_sle,
	)
	from periodic_valuation.shared.periods import get_period

	period = get_period(engine.company, day)
	if not period:
		return
	scope = ScopeState(engine.company, engine.item_code, engine.physical_warehouse)
	ipb = scope.load(period)
	ipb.reval_value = flt(ipb.reval_value) + amount
	recompute_closing(ipb)
	if standard_cost:
		ipb.moving_avg_price = flt(standard_cost)
		ipb.period_standard_cost = flt(standard_cost)
	if flt(ipb.period_standard_cost):
		ipb.closing_reference_value = r2(flt(ipb.closing_qty) * flt(ipb.period_standard_cost))
	scope.save(ipb, source=source[:2])
	engine.refresh_ipb_pools(ipb.period_year, ipb.period_month)  # STD-013: pools stay current
	if not amount:
		return
	_cascade_backdated_ipb(scope, period, 0, amount, source=source[:2])
	write_scope_value_sle(scope, ipb,
		source=(source[0], source[1], source[2] if len(source) > 2 else None),
		posting_date=day, value_delta=amount, stock_uom=stock_uom)


def _block_negative_stock(engine, qty_out, on=None):
	"""DR-10 / STD design premise #7: a standard-cost posting may not take the
	scope's quantity below zero while Block Negative Stock is on - every
	posting that takes quantity out, not issues only (client ticket
	TSK-2026-01151, 24/11/2026: MH S51 returned 100 to the supplier with 50
	on hand and went to -50; settlement splits by closing / input quantity,
	which a negative closing makes meaningless)."""
	if _negative_stock_blocked(engine.company):
		_assert_stock_available(engine, qty_out, on=on)


def _negative_stock_blocked(company):
	block_setting = get_std_setting(company, "block_negative_stock_std")
	return bool(flt(1 if block_setting is None else block_setting))


def _block_negative_warehouse(engine, warehouse, qty_out, on):
	"""Cancelling a company-scope transfer gives the moved quantity back out
	of the target warehouse. With Block Negative Stock on, it is refused when
	that would leave the warehouse below zero at the end of the month it is
	dated in or of any later month holding movements (Vivek, 15/12/2026).

	The scope's own closing cannot answer this: the transfer never changed
	it. Asked with it, the two legs were reversed in warehouse-name order and
	the same cancellation was refused in one direction and posted in the
	other, leaving the target at -6. Only the cancellation is held to the
	warehouse; a company-scope issue or transfer is still held to the scope."""
	if not _negative_stock_blocked(engine.company):
		return
	moved = {(int(r.y), int(r.m)): flt(r.qty) for r in frappe.db.sql("""SELECT YEAR(posting_date) AS y,
			MONTH(posting_date) AS m, SUM(actual_qty) AS qty FROM `tabStock Ledger Entry`
		WHERE company = %s AND item_code = %s AND warehouse = %s AND is_cancelled = 0
		GROUP BY YEAR(posting_date), MONTH(posting_date)""", (engine.company, engine.item_code, warehouse), as_dict=True)}
	dated = (getdate(on).year, getdate(on).month)
	for y, m in [dated] + sorted(p for p in moved if p > dated):
		held = flt(sum(q for p, q in moved.items() if p <= (y, m)), 6)
		if flt(held - qty_out, 6) < 0:
			frappe.throw(
				_("{0} holds {1} of {2} at the end of {3}-{4:02d}, less than the {5} this transfer moved in, so "
					"cancelling it would leave the warehouse below zero: negative stock is blocked for Periodic "
					"Standard Cost items. Bring the stock back to that warehouse first.").format(
					warehouse, frappe.bold(held), engine.item_code, y, m, frappe.bold(flt(qty_out))),
				title=_("Negative Stock Blocked"),
			)


def _assert_stock_available(engine, qty_needed, on=None):
	"""DR-10: the outflow is blocked if it would take any month's closing
	quantity below zero - the month it is dated in and every later month
	that already holds movements, since it lowers each of their closings
	(a backdated return or issue can empty an earlier month even while the
	latest month has stock: design-conformance R054). Without a date, the
	latest month's closing, as before."""
	periods = engine._periods_present()
	if on is None:
		months = periods[-1:]
	else:
		dated = (getdate(on).year, getdate(on).month)
		months = [dated] + [p for p in periods if p > dated]
	for y, m in months:
		if engine.end_qty_mtd(y, m) - qty_needed < 0:
			frappe.throw(
				_("Insufficient stock for {0} in {1}-{2:02d}: negative stock is blocked for Periodic Standard Cost "
					"items, and this posting would take that month's closing quantity below zero. Date it in a month "
					"whose stock covers it, or post the missing receipt first.").format(
					engine.item_code, y, m
				),
				title=_("Negative Stock Blocked"),
			)
	if not months and qty_needed > 0:
		frappe.throw(
			_("Insufficient stock for {0}: negative stock is blocked for Periodic Standard Cost items.").format(
				engine.item_code
			),
			title=_("Negative Stock Blocked"),
		)


RECEIPT_FAMILY = ("Beg", "Rec", "REC (BD)", "REC (BY)", "PR")
ISSUE_FAMILY = ("Iss", "Issue (BD)", "Issue (BY)", "SR")
PREVIOUS_RETURN_FAMILY = ("SR - Future",)


def bucket_of(trans):
	"""The period balance bucket a movement belongs to, by its transaction -
	not by the direction of its quantity (client ticket STD-013, 08/10/2026:
	"the purchase return should affect the receipt value and cancelling the
	issue should affect the issue value, like in MAP" - DR-31): a purchase
	return nets Receipts, a sales return nets Issues. An issue of an earlier
	period reversed or returned in this one is neither: Reversed From
	Previous Periods (DR-74)."""
	if trans in RECEIPT_FAMILY:
		return "receipt"
	if trans in ISSUE_FAMILY:
		return "issue"
	if trans in PREVIOUS_RETURN_FAMILY:
		return "previous_return"
	if trans == "TR":
		return "transfer"
	return None


def _book_bucket(ipb, bucket, qty, value):
	"""qty / value are the signed stock movement (+ in, - out)."""
	if bucket == "transfer":
		return  # a company-scope transfer moves stock between warehouses, not in or out of the scope
	if bucket == "previous_return":
		ipb.reversed_from_previous_qty = flt(ipb.reversed_from_previous_qty) + qty
		ipb.reversed_from_previous_value = r2(flt(ipb.reversed_from_previous_value) + value)
		return
	if bucket == "receipt" or (bucket is None and qty > 0):
		ipb.receipt_qty = flt(ipb.receipt_qty) + qty
		ipb.receipt_value = r2(flt(ipb.receipt_value) + value)
	else:
		ipb.issue_qty = flt(ipb.issue_qty) - qty
		ipb.issue_value = r2(flt(ipb.issue_value) - value)


def _write_sle_and_state(controller, engine, sle, period, qty, sc, value, scv_name=None, bucket=None):
	"""SLE-compatible row + Bin + Inventory Period Balance at standard cost."""
	from periodic_valuation.periodic_moving_average.kernel import ScopeState, recompute_closing, write_sle

	scope = ScopeState(engine.company, engine.item_code, sle.get("warehouse"))
	ipb = scope.load(period)
	_book_bucket(ipb, bucket, qty, value)
	recompute_closing(ipb)
	ipb.moving_avg_price = sc  # for STD scopes this column carries the active SC
	ipb.period_standard_cost = sc
	ipb.resolved_settlement_view = engine.view
	ipb.active_cost_version = scv_name
	ipb.closing_reference_value = r2(flt(ipb.closing_qty) * flt(sc))
	scope.save(ipb, source=(controller.doctype, controller.name))
	engine.refresh_ipb_pools(ipb.period_year, ipb.period_month)  # STD-013: pools stay current
	_cascade_backdated_ipb(scope, period, qty, value, source=(controller.doctype, controller.name))
	# stamp the quantity this posting actually moved: a Stock Reconciliation's
	# routed row carries an ABSOLUTE target with actual_qty unset, so passing it
	# verbatim wrote the opening Beg SLE with quantity 0 - the scope held stock
	# the Stock Ledger never saw (surfaced by the physical-warehouse fix)
	sle_row = dict(sle)
	sle_row["actual_qty"] = qty
	write_sle(controller, sle_row, scope, ipb, value)


def std_scopes(company, *, item_code=None, warehouse=None, item_group=None, period_year=None):
	"""The one enumerator of standard-cost scopes (DR-47 / D-035): every
	(item, warehouse) pair that carries a live standard-cost event row for the
	company, optionally narrowed to one item (+ warehouse), one item group and
	its sub-groups, or one fiscal year. The Settlement Run, the freeze gate and
	the Year End Close all read this list, so they can never disagree about
	which scopes the engine acts on.

	`warehouse` is the physical stamp on the events; callers build a
	`StdEngine` per row, which resolves the valuation scope (company-scope
	items collapse onto warehouse '')."""
	conditions, params = "", [company]
	if item_code:
		conditions += " AND ive.item_code = %s"
		params.append(item_code)
		if warehouse:
			conditions += " AND ive.warehouse = %s"
			params.append(warehouse)
	if item_group:
		from frappe.utils.nestedset import get_descendants_of

		groups = [item_group] + list(get_descendants_of("Item Group", item_group))
		conditions += " AND i.item_group IN %s"
		params.append(tuple(groups))
	if period_year:
		conditions += " AND ive.period_year = %s"
		params.append(period_year)
	return frappe.db.sql(
		f"""SELECT DISTINCT ive.item_code, ive.warehouse
		FROM `tabInventory Valuation Event` ive
		JOIN `tabItem` i ON i.name = ive.item_code
		WHERE ive.company = %s AND ive.is_cancelled = 0
			AND COALESCE(ive.std_trans, '') != ''
			AND i.valuation_method = 'Periodic Standard Cost'{conditions}
		ORDER BY ive.item_code, ive.warehouse""",
		tuple(params), as_dict=True,
	)


def _cascade_backdated_ipb(scope, period, qty, value, source):
	"""A backdated posting lands in ITS period's balance row; every later
	period's closing must shift by the same delta or the materialized chain
	goes stale. The shift goes to Carryover - the opening is fixed when the
	period is created and never modified (client ticket STD-015, 08/10/2026;
	as MAP)."""
	from periodic_valuation.periodic_moving_average.kernel import recompute_closing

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
		ipb.carryover_qty = flt(ipb.carryover_qty) + qty
		ipb.carryover_value = r2(flt(ipb.carryover_value) + value)
		recompute_closing(ipb)
		if flt(ipb.period_standard_cost):
			ipb.closing_reference_value = r2(flt(ipb.closing_qty) * flt(ipb.period_standard_cost))
		scope.save(ipb, source=source)


# ------------------------------------------------------------ value events
def post_std_value_event(company, item_code, warehouse, *, trans, amount, source,
		posting_date, offset_account=None):
	"""LC / invoice-diff / count events from transaction-layer documents."""
	engine = StdEngine(company, item_code, warehouse)
	assert_posting_allowed(company, posting_date)
	scv = get_active_standard_cost(company, item_code, warehouse, posting_date)
	if trans == "LC":
		return engine.post(trans="LC", posting_date=posting_date, source=source,
			t_sc_override=0, t_ac_override=r2(amount), cost_version=scv.name)
	frappe.throw(_("Unsupported STD value event {0}").format(trans))


def handle_std_landed_cost(lcv, routed_rows):
	"""Called from the shared LCV handler for STD items: charge -> PPV pool."""
	total_charges = sum(flt(t.base_amount or t.amount) for t in lcv.get("taxes") or [])
	for row in routed_rows:
		amount = flt(row.applicable_charges)
		if not amount:
			continue
		warehouse = frappe.db.get_value(
			row.receipt_document_type + " Item", row.purchase_receipt_item, "warehouse"
		) if row.get("purchase_receipt_item") else None
		for tax in lcv.get("taxes") or []:
			share = flt(tax.base_amount or tax.amount) / total_charges if total_charges else 0
			if not share:
				continue
			engine = StdEngine(lcv.company, row.item_code, warehouse)
			scv = get_active_standard_cost(lcv.company, row.item_code, warehouse, lcv.posting_date)
			ive = engine.post(trans="LC", posting_date=lcv.posting_date,
				source=("Landed Cost Voucher", lcv.name, row.name),
				t_sc_override=0, t_ac_override=r2(amount * share), cost_version=scv.name,
				post_gl=False)
			engine._post_gl(ive, "LC", 0, r2(amount * share),
				offset_override=tax.expense_account)
	return True


def on_purchase_invoice_submit_std(doc, item, pr_row):
	"""PI price difference for an STD item -> PPV pool (invoice diff)."""
	qty = flt(item.qty)
	base_diff = r2((flt(item.base_net_rate) - flt(pr_row.base_net_rate)) * qty)
	if not base_diff:
		return
	# IFRS decomposition (plan, FX handling): only the price movement measured at
	# the RECEIPT's exchange rate enters the variance pool; the exchange movement
	# between receipt and invoice is FX gain/loss, never inventory or PPV (DR-39,
	# mirroring the Moving Average rule DR-14)
	price_component, fx_variance, receipt_fx = base_diff, 0.0, None
	company_currency = frappe.get_cached_value("Company", doc.company, "default_currency")
	if doc.currency and doc.currency != company_currency:
		receipt_fx = flt(frappe.db.get_value("Purchase Receipt", item.purchase_receipt, "conversion_rate")) or None
		if receipt_fx:
			unit_diff_foreign = flt(item.net_rate) - flt(pr_row.net_rate)
			price_component = r2(unit_diff_foreign * qty * receipt_fx)
			fx_variance = r2(base_diff - price_component)
	engine = StdEngine(doc.company, item.item_code, pr_row.warehouse)
	scv = get_active_standard_cost(doc.company, item.item_code, pr_row.warehouse, doc.posting_date)
	srbnb = frappe.get_cached_value("Company", doc.company, "stock_received_but_not_billed")
	# booked on the LC route (the variance pool), but it is an invoice price
	# difference, not a landed cost (client ticket TSK-2026-01165 point 5)
	ive = engine.post(trans="LC", posting_date=doc.posting_date,
		source=("Purchase Invoice", doc.name, item.name),
		t_sc_override=0, t_ac_override=price_component, cost_version=scv.name, post_gl=False,
		exchange_rate_at_receipt=receipt_fx, fx_variance=fx_variance,
		extra={"reason_code": "invoice_diff"})
	engine._post_gl(ive, "LC", 0, price_component, offset_override=srbnb, fx_variance=fx_variance)


def post_actual_cost_adjustment(company, item_code, warehouse, *, source, posting_date, amount, offset_account):
	"""An actual-cost movement on an STD item from another module's document
	(the LC route, as an invoice price difference): it enters the variance
	pool, inventory stays at standard; the GL offset is `offset_account`.
	Returns the Inventory Valuation Event."""
	engine = StdEngine(company, item_code, warehouse)
	scv = get_active_standard_cost(company, item_code, warehouse, posting_date)
	ive = engine.post(trans="LC", posting_date=posting_date, source=source, t_sc_override=0, t_ac_override=r2(amount),
		cost_version=scv.name, post_gl=False)
	engine._post_gl(ive, "LC", 0, r2(amount), offset_override=offset_account)
	return ive.name if hasattr(ive, "name") else ive
