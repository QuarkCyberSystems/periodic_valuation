"""What a Cancellation takes back (W11 F2, F3, F4 and the chief review of
23/12/2026; D-123 amendment; DR-74). Run:
env/bin/python run_suite.py <site> periodic_valuation.tests.verify_cancellation_quantities.run

A Cancellation is the exact mirror of its original, but for the D-123
amendment: a Stock Entry of no Work Order may be taken back in part.

F3  a row takes back at most what of its original row is still unreversed,
    refused at save (before anything posts) with the row, the original and
    what is left named - both methods: Stock Entry, Delivery Note, Purchase
    Receipt, Sales and Purchase Invoice, the Cancellation of a return. What is
    left is read from the events earlier Cancellations posted: the UAT history
    of MAT-STE-2026-00023 (row 300 of an issue of 500, its value reversed in
    full; read on both UAT sites 23/12/2026) and a standard cost Cancellation
    that reversed the whole issue while its row says 3 leave nothing.
S-3 every other document is taken back whole or refused at save, in words
    that say how a part is taken back (a return, a credit or debit note). A
    Stock Entry carrying Additional Costs is taken back in parts like any
    other, by several Cancellations (D-127): each part takes its rows' events
    at its share so far less the share before it, never what its own row
    shows; each cost's total comes back to the cent (the platform's share of
    it). A part that stays leaves the books where a control stands (the same
    history entered for what stays, or the event's own share): a Repack after
    the raw item's average moved, a Repack part of uneven rows (both
    methods), a Manufacture of no order, a receipt into negative stock, a
    second half after a floored first (B-1, M-3 of the review of 28/12).
    The registration requires the platform's `cancelled_costs_in_parts`
    (S-3); verify_costs_in_parts_fuzz counts the accounts over 40 random
    receipts a method.
    A Stock Entry's row is the
    original's row in its own place (the platform and project_accounting read
    it by idx); renumbered into another's place it is refused.
R4-S3 every Cancellation sits where its original was posted, on all six
    doctypes, every row, stock or not: a real Cancellation draft of a
    receipt, a delivery, a sales or purchase invoice (update stock, and a
    service invoice) or a subcontracting receipt posted before its project
    enforced, with a row's cost centre, warehouse or project (C3: to a
    project that does not enforce) or the header's cost centre, project or
    supplier warehouse (where raw materials are consumed from it) changed
    through the API, is refused at save and at submit and posts nothing; the
    real one keeps every row where its original row sits (project_accounting
    keeps each) and nets its original to nothing on every account and cost
    centre. The fields held include every field project_accounting keeps a
    Cancellation's row by. The header's set warehouses are not held (core
    posts nothing from them): a draft made before this rule, its set
    warehouse cleared by core's return maker, still submits. A document
    taken back whole is its original at its figures too, an item-less row
    included: a credit or debit note at half its rate carrying the pair is
    refused. An invoice's Cancellation moves stock as its original did: a
    sales or purchase invoice's with Update Stock switched off through the
    API is refused at save and at submit. A Landed Cost Voucher's or an
    Item Cost Adjustment's Cancellation is its original's exact copy: one
    with a charge, a receipt, an amount or a cost centre changed is refused
    at save.
F4  a standard cost Stock Entry Cancellation takes back its row's quantity: 3
    of an issue of 4 in the issue's month, in a later month (settled and not),
    a second takes the last 1, a third is refused; with part of an issue back
    as SR - Future, more than is left is refused by the kernel too (S-2).
    Parts post what one whole Cancellation posts, by account, stock ledger,
    balance and Bin: a receipt of a settled month, a company-scope transfer, a
    year-to-date issue, an issue and a receipt whose cost changed since (today
    and backdated); moving average: a backdated issue with its day-1
    companion, an issue cancelled in its own previous month (DR-75), thirds to
    the cent in GL, events and stock ledger (M-1). The further draft is built
    from the original's rows and keeps each row's own rate (S-1, M-2).
    Parts at a half-cent tie end where the whole ends under every rounding
    method a site can have: 7 x 10.335 taken back 1 + 2 + 4 after the
    standard changed today, and under a legacy release switch; 2.5 x 10.33.
    The moving average kernel refuses more than is left itself with the save
    check off; a row no kernel posted answers from the Cancellations' rows.
S-8 a receipt with a rejected quantity is refused in words that say so.
F2  DR-74 recovers at the issue's unrounded cost (handoff A46): 1,155 / 9 =
    128.3333 a unit, 2 of 5 returned recover 256.67 and 385.00 stays - by a
    Cancellation of the issue of 2, and by a sale returned +2, +1 and -1,
    settled before the returns or after them (Rev Fut-Re). An issue taken
    back in parts is priced on the quantity back so far: the issue of 3 in
    thirds gives 128.33, 128.34, 128.33 and leaves 256.67 consumed. A return
    posted before the fix at a cent-rounded cost gets one Rev Fut-Re of the
    difference at its next sync, and nothing at the one after. Plain
    referenced returns 1 + 1 + 1 are priced so too (R307): 128.33, 128.34,
    128.33, and their two bridges at a standard change of 0.334 a unit - the
    backdate bridge of an SR - Future dated in the previous open month
    (Return - Rev) and the release-switch bridge of one dated before a cost
    switched on its release today (Rev Rel) - are 0.33, 0.34, 0.33, one
    return of 3's 1.00, not 3 x 0.33.
A whole Cancellation posts what it always posted (its figures are checked
here; the existing cancellation suites hold the rest).

A Subcontracting Receipt is here at save only, of an item core values: the
kernels refuse a Subcontracting Receipt of a periodic-valuation item for
both methods ("not supported in this release"), so no such Cancellation can
post.

Every case rolls back to its own savepoint; run on a throwaway site.
"""

import contextlib
import traceback

import frappe
from frappe.utils import add_days, add_months, flt, get_first_day, getdate, nowdate

from periodic_valuation.periodic_moving_average.cancellation import can_take_back, make_cancellation
from periodic_valuation.tests import uat_std_pack as pack

CHECKS = []
SP = "cq_case"


def check(label, ok, detail=""):
	CHECKS.append((label, bool(ok)))
	print(("PASS " if ok else "FAIL ") + label + (f" - {detail}" if detail and not ok else ""))


def run():
	del CHECKS[:]
	try:
		_run()
	except Exception:
		traceback.print_exc()
		raise
	failed = [c for c in CHECKS if not c[1]]
	print(f"\n{len(CHECKS) - len(failed)}/{len(CHECKS)} checks passed")
	if failed:
		raise Exception("Cancellation quantity failures: " + "; ".join(c[0] for c in failed))


# ------------------------------------------------------------------ helpers
def _case(fn, *args):
	frappe.db.savepoint(SP)
	try:
		fn(*args)
	except Exception:
		traceback.print_exc()
		check(f"{fn.__name__}: ran to the end", False, frappe.get_traceback()[-400:])
	finally:
		frappe.db.rollback(save_point=SP)
		frappe.local.message_log = []


def _refused(fn, *texts):
	"""(refused with every text, message). A refused step leaves nothing, as a
	request's rollback does."""
	frappe.db.savepoint("cq_refused")
	try:
		fn()
	except frappe.ValidationError as exc:
		frappe.db.rollback(save_point="cq_refused")
		frappe.local.message_log = []
		msg = str(exc)
		return all(t in msg for t in texts), msg[:400]
	return False, "accepted"


def _make(doctype, name):
	return frappe.get_doc(doctype, make_cancellation(doctype, name))


def _set_qty(doc, qty, index=0):
	"""The row's quantity, its sign kept (a return-shaped Cancellation carries
	it negative)."""
	row = doc.items[index]
	sign = -1 if flt(row.qty) < 0 else 1
	row.qty = sign * qty
	if row.meta.has_field("received_qty"):
		row.received_qty = sign * qty
	return doc


def _save_submit(doc, posting_date=None):
	if posting_date:
		doc.posting_date = str(posting_date)
		doc.set_posting_time = 1
	doc.save(ignore_permissions=True)
	doc.submit()
	return doc


def _sle(voucher):
	return [(flt(r[0], 6), flt(r[1], 2)) for r in frappe.db.sql("""SELECT actual_qty, stock_value_difference
		FROM `tabStock Ledger Entry` WHERE voucher_no = %s AND is_cancelled = 0 ORDER BY creation""", voucher)]


def _ives(voucher):
	return frappe.get_all("Inventory Valuation Event", filters={"source_docname": voucher, "is_cancelled": 0},
		fields=["name", "qty_basis", "value_delta", "reversal_of", "std_trans", "qty_adj", "total_sc", "total_ac",
			"actual_cost", "reference_receipt_event", "movement_event_id"], order_by="creation")


def _gl(*vouchers):
	out = {}
	for r in frappe.db.sql("""SELECT account, SUM(debit - credit) FROM `tabGL Entry` WHERE voucher_no IN %s
			AND is_cancelled = 0 GROUP BY account""", (vouchers,)):
		if flt(r[1], 2):
			out[r[0]] = flt(r[1], 2)
	return out


def _posted(voucher):
	return (frappe.db.count("Stock Ledger Entry", {"voucher_no": voucher, "is_cancelled": 0})
		+ frappe.db.count("Inventory Valuation Event", {"source_docname": voucher})
		+ frappe.db.count("GL Entry", {"voucher_no": voucher, "is_cancelled": 0}))


def _bin(item, wh):
	return flt(frappe.db.get_value("Bin", {"item_code": item, "warehouse": wh}, "actual_qty"))


def _offered(doc):
	from periodic_valuation.platform import ValuationLedgerAdapter

	return bool(ValuationLedgerAdapter()._offers_cancellation(frappe.get_doc(doc.doctype, doc.name)))


def _hand_made(original, qty):
	"""A Cancellation typed by hand (not by make_cancellation): the original's
	copy flagged as its Cancellation, its row set to `qty`."""
	c = frappe.copy_doc(original)
	c.is_cancellation = 1
	c.cancellation_against = original.name
	c.posting_date = nowdate()
	c.set_posting_time = 1
	return _set_qty(c, qty)


def _expense_of(issue, env):
	"""The account an issue was expensed to: its GL leg that is not stock."""
	return next(acct for acct in _gl(issue.name) if acct != env.a.stock)


def _se(company, purpose, item, qty, wh, posting_date=None, **row):
	wh_field = "s_warehouse" if purpose == "Material Issue" else "t_warehouse"
	doc = frappe.get_doc({"doctype": "Stock Entry", "company": company, "stock_entry_type": purpose,
		"posting_date": str(posting_date or nowdate()), "set_posting_time": 1,
		"items": [{"item_code": item, "qty": qty, wh_field: wh, **row}]})
	doc.insert(ignore_permissions=True)
	doc.submit()
	return doc


def _return_of(doctype, original, qty, posting_date=None):
	from erpnext.controllers.sales_and_purchase_return import make_return_doc

	ret = make_return_doc(doctype, original.name)
	for r in ret.items:
		r.qty = -qty
		if r.meta.has_field("received_qty"):
			r.received_qty = -qty
	ret.posting_date = str(posting_date or nowdate())
	ret.set_posting_time = 1
	ret.insert(ignore_permissions=True)
	ret = frappe.get_doc(doctype, ret.name)
	ret.submit()
	return ret


# ===================================================================== main
def _run():
	_moving_average()
	_standard_cost()
	_previous_period_returns()


# ------------------------------------------------------- moving average
def _moving_average():
	from periodic_valuation.tests.smoke_edges import make_item
	from periodic_valuation.tests.smoke_kernel import ensure_masters, get_company

	wh = ensure_masters()
	company = get_company()
	frappe.db.commit()  # the masters only; every case rolls back
	env = frappe._dict(company=company, wh=wh, item=make_item)
	_case(_map_partial_in_step, env)
	_case(_map_stock_entry, env)
	_case(_map_thirds, env)
	_case(_map_two_rows, env)
	_case(_map_rate_of_own_row, env)
	_case(_map_transfer_parts, env)
	_case(_map_delivery, env)
	_case(_map_receipt, env)
	_case(_map_invoices, env)
	_case(_requires_costs_feature, env)
	_case(_requires_pair_guard_and_current_hooks, env)
	_case(_map_costs_in_parts, env)
	_case(_map_costs_stay_repack, env)
	_case(_map_costs_stay_manufacture, env)
	_case(_map_costs_stay_negative, env)
	_case(_map_costs_stay_floor, env)
	_case(_map_un_return, env)
	_case(_map_uat_history, env)
	_case(_map_backdated_parts, env)
	_case(_map_previous_month_parts, env)
	_case(_map_core_row, env)
	_case(_map_kernel_refuses, env)
	_case(_map_not_a_mirror, env)
	_case(_holds_what_project_accounting_keeps, env)
	_case(_rows_in_place, env)
	_case(_maker_places_rows, env)
	_case(_pre_change_drafts, env)
	_case(_figures_mirror, env)
	_case(_moves_stock_as_original, env)
	_case(_withholding, env)
	_case(_subcontracting_rows_in_place, env)
	_case(_landed_cost_copy, env)
	_case(_cost_adjustment_copy, env)


def _map_pr(env, item, qty, rate):
	from periodic_valuation.tests.smoke_edges import make_pr

	return make_pr(item, env.wh, qty, rate)


def _map_partial_in_step(env):
	"""(2): today's moving average Cancellation in part keeps the quantity's
	sign, the value, the stock ledger and the GL in step."""
	from periodic_valuation.shared.accounts import get_inventory_account

	it = env.item("_CQ-MAP-STEP")
	_map_pr(env, it, 600, 10)
	issue = _se(env.company, "Material Issue", it, 500, env.wh)
	expense = issue.items[0].expense_account
	stock = get_inventory_account(env.company, it, env.wh)
	c = _save_submit(_set_qty(_make("Stock Entry", issue.name), 300))
	ev = _ives(c.name)
	sme = frappe.db.get_value("Stock Movement Event", ev[0].movement_event_id, "qty_delta") if ev else None
	check("MAP part: a Cancellation of 300 of an issue of 500 at 10 posts stock ledger +300 / +3,000",
		_sle(c.name) == [(300, 3000)], _sle(c.name))
	check("MAP part: its event takes back 300, value +3,000, of the issue's event; movement +300",
		len(ev) == 1 and flt(ev[0].qty_basis) == 300 and flt(ev[0].value_delta) == 3000
		and ev[0].reversal_of == _ives(issue.name)[0].name and flt(sme) == 300, (ev, sme))
	check("MAP part: GL stock +3,000 / the issue's account -3,000",
		_gl(c.name) == {stock: 3000, expense: -3000}, _gl(c.name))
	check("MAP part: the Bin holds 100 + 300 = 400", _bin(it, env.wh) == 400, _bin(it, env.wh))


def _map_stock_entry(env):
	"""F3 and the parts of a Stock Entry, moving average."""
	from periodic_valuation.shared.accounts import get_inventory_account

	it = env.item("_CQ-MAP-SE")
	_map_pr(env, it, 20, 10)
	issue = _se(env.company, "Material Issue", it, 4, env.wh)
	expense = issue.items[0].expense_account
	stock = get_inventory_account(env.company, it, env.wh)
	c = _make("Stock Entry", issue.name)
	ok, msg = _refused(lambda: _set_qty(c, 6).save(ignore_permissions=True), "takes back at most what is left")
	check("MAP F3: a Cancellation row of 6 of an issue of 4 is refused at save", ok, msg)
	check("MAP F3: the refusal names the row, the issue and what is left",
		"Row 1" in msg and issue.name in msg and "<strong>4</strong>" in msg and "<strong>6</strong>" in msg, msg)
	check("MAP F3: nothing posted, the Bin still 16", _posted(c.name) == 0 and _bin(it, env.wh) == 16,
		(_posted(c.name), _bin(it, env.wh)))

	c.reload()
	_save_submit(_set_qty(c, 3))
	check("MAP part 1: 3 back - stock ledger +3 / +30, GL stock +30 / expense -30",
		_sle(c.name) == [(3, 30)] and _gl(c.name) == {stock: 30, expense: -30}, (_sle(c.name), _gl(c.name)))
	check("MAP part 1: the rest of the issue can still be cancelled (offered)",
		can_take_back("Stock Entry", issue.name) and _offered(issue))
	c2 = _make("Stock Entry", issue.name)
	check("MAP part 2: the next Cancellation offers what is left, 1", [flt(r.qty) for r in c2.items] == [1],
		[flt(r.qty) for r in c2.items])
	ok, msg = _refused(lambda: _set_qty(c2, 2).save(ignore_permissions=True), "takes back at most what is left")
	check("MAP part 2: 2 is refused - 1 left, 3 taken back by the first",
		ok and "<strong>1</strong>" in msg and c.name in msg, msg)
	c2.reload()
	_save_submit(c2)
	check("MAP part 2: the last 1 back - +1 / +10",
		_sle(c2.name) == [(1, 10)] and _gl(c2.name) == {stock: 10, expense: -10}, (_sle(c2.name), _gl(c2.name)))
	check("MAP parts: the issue and its two Cancellations net to nothing on stock and expense, Bin 20",
		_gl(issue.name, c.name, c2.name) == {} and _bin(it, env.wh) == 20, (_gl(issue.name, c.name, c2.name),
			_bin(it, env.wh)))
	check("MAP parts: nothing is left to offer", not can_take_back("Stock Entry", issue.name) and not _offered(issue))
	ok, msg = _refused(lambda: _make("Stock Entry", issue.name), "nothing left to cancel")
	check("MAP parts: a third Cancellation is refused by Create Cancellation", ok, msg)
	ok, msg = _refused(lambda: _hand_made(issue, 1).insert(ignore_permissions=True), "takes back at most what is left",
		"<strong>0</strong>")
	check("MAP parts: a third typed by hand is refused at save - 0 left", ok, msg)


def _map_thirds(env):
	"""Three Cancellations of a third each add up to the issue to the cent."""
	from periodic_valuation.shared.accounts import get_inventory_account

	it = env.item("_CQ-MAP-THIRDS")
	_map_pr(env, it, 3, 3)
	_map_pr(env, it, 3, 3.67)
	issue = _se(env.company, "Material Issue", it, 3, env.wh)
	stock = get_inventory_account(env.company, it, env.wh)
	whole = -_gl(issue.name)[stock]
	parts = []
	for _n in range(3):
		parts.append(_save_submit(_set_qty(_make("Stock Entry", issue.name), 1)).name)
	legs = [_gl(p).get(stock, 0) for p in parts]
	events = [flt(_ives(p)[0].value_delta) for p in parts]
	sles = [_sle(p)[0][1] for p in parts]
	check(f"MAP thirds: three thirds of {whole} add up to it on GL, on the events and in the stock ledger",
		flt(sum(legs), 2) == whole and flt(sum(events), 2) == whole
		and all(abs(x - whole / 3) < 0.01 for x in legs) and legs == events == sles, (whole, legs, events, sles))
	check("MAP thirds: the issue and its three Cancellations net to nothing in GL and stock ledger",
		_gl(issue.name, *parts) == {} and flt(sum(v for n in (issue.name, *parts) for _q, v in _sle(n)), 2) == 0,
		(_gl(issue.name, *parts), [_sle(n) for n in (issue.name, *parts)]))


def _map_two_rows(env):
	"""A Cancellation row is the original's row in its own place (the
	platform's Additional Costs share and project_accounting's reversal
	lines read it by idx): one that leaves out the first of two rows of one
	item takes back the second; renumbered into the first's place it is
	refused. And the further draft is built from the original's rows (W11
	review S-1): rows 4 and 6, the first taken whole with 2 of the second,
	leave 4 of the second, which Create Cancellation offers and posts."""
	def entry(qtys):
		it = env.item("_CQ-MAP-ROWS")
		_map_pr(env, it, 20, 10)
		doc = frappe.get_doc({"doctype": "Stock Entry", "company": env.company, "stock_entry_type": "Material Issue",
			"posting_date": nowdate(), "set_posting_time": 1,
			"items": [{"item_code": it, "qty": q, "s_warehouse": env.wh} for q in qtys]})
		doc.insert(ignore_permissions=True)
		doc.submit()
		return it, doc

	it, issue = entry((1, 2))
	c = _make("Stock Entry", issue.name)
	c.items = [c.items[1]]
	renumbered = frappe.copy_doc(c)
	renumbered.is_cancellation, renumbered.cancellation_against = 1, issue.name
	renumbered.items[0].idx = 1
	ok, msg = _refused(lambda: renumbered.insert(ignore_permissions=True), "row 1 of")
	check("MAP rows: the second row renumbered into the first's place is refused at save", ok, msg)
	_save_submit(c)
	second = _ives(c.name)
	check("MAP rows: a Cancellation of the second row only (in its place) takes back that row's 2",
		_sle(c.name) == [(2, 20)] and len(second) == 1
		and frappe.db.get_value("Inventory Valuation Event", second[0].reversal_of, "source_detail_name")
		== issue.items[1].name, (_sle(c.name), second))
	c2 = _make("Stock Entry", issue.name)
	check("MAP rows: the next Cancellation offers the first row, 1, in its place",
		[(r.idx, flt(r.qty)) for r in c2.items] == [(1, 1)], [(r.idx, flt(r.qty)) for r in c2.items])
	_save_submit(c2)
	ok, msg = _refused(lambda: _make("Stock Entry", issue.name), "nothing left to cancel")
	check("MAP rows: then nothing is left, the issue nets to nothing",
		ok and _gl(issue.name, c.name, c2.name) == {} and _bin(it, env.wh) == 20, msg)

	frappe.db.rollback(save_point=SP)
	frappe.db.savepoint(SP)
	# two rows of one item and quantity on two accounts: the second, put in
	# the first's place, has the first's quantity but not its account
	it = env.item("_CQ-MAP-ROWS")
	_map_pr(env, it, 20, 10)
	other = frappe.get_cached_value("Company", env.company, "default_expense_account")
	issue = frappe.get_doc({"doctype": "Stock Entry", "company": env.company, "stock_entry_type": "Material Issue",
		"posting_date": nowdate(), "set_posting_time": 1,
		"items": [{"item_code": it, "qty": 2, "s_warehouse": env.wh},
			{"item_code": it, "qty": 2, "s_warehouse": env.wh, "expense_account": other}]})
	issue.insert(ignore_permissions=True)
	issue.submit()
	c = _make("Stock Entry", issue.name)
	c.items = [c.items[1]]
	c.items[0].idx = 1
	ok, msg = _refused(lambda: c.save(ignore_permissions=True), "is not row 1 of")
	check("MAP rows: the second of two equal rows on another account, put in the first's place, is refused at save",
		ok and _posted(c.name) == 0, msg)

	frappe.db.rollback(save_point=SP)
	frappe.db.savepoint(SP)
	it, issue = entry((4, 6))
	c = _make("Stock Entry", issue.name)
	c.items[1].qty = 2
	_save_submit(c)
	c2 = _make("Stock Entry", issue.name)
	check("MAP rows S-1: after row 1 whole and 2 of row 2, the next draft holds row 2's 4, in its place",
		[(r.idx, flt(r.qty)) for r in c2.items] == [(2, 4)], [(r.idx, flt(r.qty)) for r in c2.items])
	_save_submit(c2)
	check("MAP rows S-1: it posts, and the issue nets to nothing", _gl(issue.name, c.name, c2.name) == {}
		and _bin(it, env.wh) == 20, _gl(issue.name, c.name, c2.name))


def _map_rate_of_own_row(env):
	"""A further Cancellation shows each row's own original rate (W11 review
	M-2, overrides/reversal_rate.py): receipt rows of one item at 10 and 20,
	the first taken back whole with 1 of the second; the next draft holds the
	second row and shows 20, not the first row's 10."""
	it = env.item("_CQ-MAP-RATE")
	rec = frappe.get_doc({"doctype": "Stock Entry", "company": env.company, "stock_entry_type": "Material Receipt",
		"posting_date": nowdate(), "set_posting_time": 1,
		"items": [{"item_code": it, "qty": q, "t_warehouse": env.wh, "basic_rate": r} for q, r in ((2, 10), (3, 20))]})
	rec.insert(ignore_permissions=True)
	rec.submit()
	c = _make("Stock Entry", rec.name)
	c.items[1].qty = 1
	_save_submit(c)
	c2 = _make("Stock Entry", rec.name)
	check("MAP own rate: the further draft's row is row 2 at its rate 20",
		[(r.idx, flt(r.qty), flt(r.basic_rate)) for r in c2.items] == [(2, 2, 20)],
		[(r.idx, flt(r.qty), flt(r.basic_rate)) for r in c2.items])
	_save_submit(c2)
	check("MAP own rate: it takes back 2 at 20 (40)", _sle(c2.name) == [(-2, -40)], _sle(c2.name))


def _map_transfer_parts(env):
	"""A company-scope transfer taken back in two parts: each part moves both
	legs back, each leg from its own event."""
	from periodic_valuation.tests.smoke_edges import make_transfer

	abbr = frappe.db.get_value("Company", env.company, "abbr")
	w2 = f"_CQ Stores 2 - {abbr}"
	if not frappe.db.exists("Warehouse", w2):
		frappe.get_doc({"doctype": "Warehouse", "warehouse_name": "_CQ Stores 2", "company": env.company}).insert(
			ignore_permissions=True)
	it = env.item("_CQ-MAP-TRF")
	_map_pr(env, it, 10, 10)
	whole = make_transfer(it, 3, env.wh, w2)
	c0 = _save_submit(_make("Stock Entry", whole.name))
	check("MAP transfer whole: its Cancellation moves the 3 back, even with the target's name first (10 / 0)",
		(_bin(it, env.wh), _bin(it, w2)) == (10, 0) and sorted(_sle(c0.name)) == [(-3, 0), (3, 0)],
		(_bin(it, env.wh), _bin(it, w2), frappe.db.sql("""SELECT warehouse, actual_qty FROM `tabStock Ledger Entry`
			WHERE voucher_no = %s""", c0.name)))
	t = make_transfer(it, 3, env.wh, w2)
	c = _save_submit(_set_qty(_make("Stock Entry", t.name), 2))
	check("MAP transfer part 1: 2 of 3 back - 9 / 1 in the two warehouses",
		(_bin(it, env.wh), _bin(it, w2)) == (9, 1), (_bin(it, env.wh), _bin(it, w2)))
	c2 = _make("Stock Entry", t.name)
	check("MAP transfer part 2: the next Cancellation offers 1", [flt(r.qty) for r in c2.items] == [1],
		[flt(r.qty) for r in c2.items])
	_save_submit(c2)
	check("MAP transfer part 2: all back - 10 / 0, each leg's event taken back whole",
		(_bin(it, env.wh), _bin(it, w2)) == (10, 0) and not can_take_back("Stock Entry", t.name),
		(_bin(it, env.wh), _bin(it, w2)))


def _map_delivery(env):
	from periodic_valuation.tests.smoke_edges import make_dn

	it = env.item("_CQ-MAP-DN")
	_map_pr(env, it, 20, 10)
	dn = make_dn(it, env.wh, 4)
	c = _make("Delivery Note", dn.name)
	ok, msg = _refused(lambda: _set_qty(c, 6).save(ignore_permissions=True))
	check("MAP F3 DN: a Cancellation of 6 of a delivery of 4 is refused at save, nothing posted",
		ok and _posted(c.name) == 0 and _bin(it, env.wh) == 16, msg)
	c.reload()
	ok, msg = _refused(lambda: _set_qty(c, 3).save(ignore_permissions=True), "taken back whole", "Sales Return")
	check("MAP DN: 3 of 4 is refused at save - a delivery is taken back whole; a part is a Sales Return", ok, msg)
	c.reload()
	_save_submit(c)
	check("MAP DN: the whole 4 back at 10", _sle(c.name) == [(4, 40)], _sle(c.name))
	ok, msg = _refused(lambda: _make("Delivery Note", dn.name), "already exists")
	check("MAP DN: a second is refused", ok and _bin(it, env.wh) == 20, msg)


def _map_receipt(env):
	it = env.item("_CQ-MAP-PR")
	_map_pr(env, it, 10, 10)
	pr = _map_pr(env, it, 4, 10)
	c = _make("Purchase Receipt", pr.name)
	ok, msg = _refused(lambda: _set_qty(c, 6).save(ignore_permissions=True))
	check("MAP F3 PR: a Cancellation of 6 of a receipt of 4 is refused at save, nothing posted",
		ok and _posted(c.name) == 0 and _bin(it, env.wh) == 14, msg)
	c.reload()
	ok, msg = _refused(lambda: _set_qty(c, 3).save(ignore_permissions=True), "taken back whole", "Purchase Return")
	check("MAP PR: 3 of 4 is refused at save - a receipt is taken back whole; a part is a Purchase Return", ok, msg)
	c.reload()
	_save_submit(c)
	check("MAP PR: the whole 4 out at 10, the Bin back to 10", _sle(c.name) == [(-4, -40)] and _bin(it, env.wh) == 10,
		_sle(c.name))


def _map_invoices(env):
	"""Invoices are taken back whole: a part is a credit or debit note (W11
	review S-3, X-1: an invoice's price difference is reversed whole). The
	Cancellation of an invoice's return above the return is refused (M-2)."""
	it = env.item("_CQ-MAP-INV")
	_map_pr(env, it, 20, 10)
	si = _invoice("Sales Invoice", env, it, 5)
	c = _make("Sales Invoice", si.name)
	ok, msg = _refused(lambda: _set_qty(c, 3).save(ignore_permissions=True), "taken back whole", "Credit Note")
	check("MAP SI: a Cancellation of 3 of a sales invoice of 5 (update stock) is refused at save", ok, msg)
	ret = _return_of("Sales Invoice", si, 2)
	u = _make("Sales Invoice", ret.name)
	ok, msg = _refused(lambda: _set_qty(u, 3).save(ignore_permissions=True), "takes back at most what is left",
		"<strong>2</strong>")
	check("MAP SI: the Cancellation of its return of 2 edited to 3 is refused at save - 2 of its 2 left", ok, msg)
	check("MAP SI: nothing posted by either", _posted(c.name) == 0 and _posted(u.name) == 0)
	pi = _invoice("Purchase Invoice", env, it, 5, rate=12)
	d = _make("Purchase Invoice", pi.name)
	ok, msg = _refused(lambda: _set_qty(d, 2).save(ignore_permissions=True), "taken back whole", "Debit Note")
	check("MAP PI: a Cancellation of 2 of a purchase invoice of 5 (update stock) is refused at save", ok, msg)
	d.reload()
	_save_submit(d)
	check("MAP PI: the whole 5 back out", _sle(d.name) == [(-5, -60)], _sle(d.name))


def _invoice(doctype, env, it, qty, rate=25):
	party = {"Sales Invoice": {"customer": "_SMK Customer"}, "Purchase Invoice": {"supplier": "_SMK Supplier"}}[doctype]
	doc = frappe.get_doc({"doctype": doctype, "company": env.company, **party, "update_stock": 1,
		"posting_date": nowdate(), "set_posting_time": 1,
		"items": [{"item_code": it, "qty": qty, "rate": rate, "warehouse": env.wh}]})
	doc.insert(ignore_permissions=True)
	doc.submit()
	return doc


def _expense_account(company, title):
	name = frappe.db.get_value("Account", {"account_name": title, "company": company})
	if name:
		return name
	parent = frappe.db.get_value("Account", {"company": company, "root_type": "Expense", "is_group": 1,
		"parent_account": ("is", "set")})
	return frappe.get_doc({"doctype": "Account", "account_name": title, "company": company,
		"parent_account": parent}).insert(ignore_permissions=True).name


def _costs_in_parts(label, company, wh, items, when=None):
	"""A Material Receipt of two items with freight and a fee, taken back 1 +
	2 + 3 of its first row, then the rest: each part takes its row's event
	at the share taken back so far less the share before it (never the
	figure its own row shows), its stock leg is its stock ledger row; the
	parts end where one whole Cancellation ends on every account, the stock
	ledger, the balances and the Bins; each cost comes back to the cent."""
	def build():
		first, second = items()
		freight, fee = _expense_account(company, "_CQ Freight"), _expense_account(company, "_CQ Fee")
		rec = frappe.get_doc({"doctype": "Stock Entry", "company": company, "stock_entry_type": "Material Receipt",
			"posting_date": str(when or nowdate()), "set_posting_time": 1,
			"items": [{"item_code": first, "qty": 7, "t_warehouse": wh, "basic_rate": 11.11},
				{"item_code": second, "qty": 3, "t_warehouse": wh, "basic_rate": 9.99}],
			# 66.67 and 10.00: each part rounded on its own would give back
			# 66.66 and 9.99 over the four parts
			"additional_costs": [{"expense_account": freight, "description": "freight", "amount": 66.67},
				{"expense_account": fee, "description": "fee", "amount": 10}]})
		rec.insert(ignore_permissions=True)
		rec.submit()
		return (first, second), rec, (freight, fee)

	def book(its, names):
		out = _book(its[0], names)
		out["balances"] = {it: _book(it, names)["balances"] for it in its}
		out["bins"] = {it: _book(it, names)["bins"] for it in its}
		return out

	frappe.db.savepoint("cq_costs")
	its, rec, accounts = build()
	whole = _save_submit(_make("Stock Entry", rec.name))
	want = book(its, [whole.name])
	frappe.db.rollback(save_point="cq_costs")
	its, rec, accounts = build()
	first = next(r for r in rec.items if r.idx == 1)
	value = flt(frappe.db.sql("""SELECT SUM(stock_value_difference) FROM `tabStock Ledger Entry` WHERE voucher_no = %s
		AND voucher_detail_no = %s AND is_cancelled = 0""", (rec.name, first.name))[0][0])
	names = []
	for q in (1, 2, 3):
		c = _make("Stock Entry", rec.name)
		c.items = [r for r in c.items if r.idx == 1]
		c.items[0].qty = q
		names.append(_save_submit(c).name)
	rest = _make("Stock Entry", rec.name)
	check(f"{label}: after 1 + 2 + 3 of the first row, the rest is 1 of it and the 3 of the second",
		[(r.idx, flt(r.qty)) for r in rest.items] == [(1, 1), (2, 3)], [(r.idx, flt(r.qty)) for r in rest.items])
	names.append(_save_submit(rest).name)
	got = book(its, names)
	check(f"{label}: the parts end where one whole Cancellation ends, on every account, stock ledger, balance and Bin",
		got == want, (got, want))
	given = [-flt(frappe.db.get_value("Stock Entry", n, "total_additional_costs")) for n in names]
	check(f"{label}: the parts give back the 76.67 of costs to the cent ({given})", flt(sum(given), 2) == 76.67, given)
	check(f"{label}: nothing is left on the freight and fee accounts",
		all(not _gl(rec.name, *names).get(a) for a in accounts), _gl(rec.name, *names))
	stock = _accounts_of_stock(company)
	legs = [(flt(sum(v for a, v in _gl(n).items() if a in stock), 2), flt(sum(v for _q, v in _sle(n)), 2)) for n in names]
	check(f"{label}: each part's stock leg is its stock ledger row", all(g == s_ for g, s_ in legs), legs)
	# the first three parts take the first row's event 1, 2 and 3 of 7 at a
	# time: the rounded figure so far less the one before
	share = [flt(-(flt(value * u / 7, 2) - flt(value * b / 7, 2)), 2) for b, u in ((0, 1), (1, 3), (3, 6))]
	check(f"{label}: 1, 2 and 3 of the first row take its event at the share so far ({share})",
		[g for g, _s in legs[:3]] == share, (legs[:3], share))
	frappe.db.rollback(save_point="cq_costs")


def _accounts_of_stock(company):
	return set(frappe.get_all("Account", filters={"company": company, "account_type": "Stock", "is_group": 0}, pluck="name"))


def _requires_costs_feature(env):
	"""A part of an entry with costs needs the platform's share of each cost:
	the registration requires the feature by name (a platform without it is
	refused at migrate) and it is healthy here."""
	from qcs_platform import core_patches

	from periodic_valuation.platform import REQUIRES

	bad = core_patches.unhealthy_capabilities(["cancelled_costs_in_parts"])
	check("the registration requires the platform's cancelled_costs_in_parts, healthy on this site",
		"cancelled_costs_in_parts" in REQUIRES and not bad, (REQUIRES, bad))


def _requires_pair_guard_and_current_hooks(env):
	"""The registration requires the platform's pair guard and its hook
	check (a platform without them is refused at migrate), both healthy
	here. The guard is served as a "*" before_validate row on all eight
	doctypes this app reverses by document, and this app serves no
	before_insert or before_validate row of its own there (nor does the
	Item Cost Adjustment controller define one): every reader of the pair in
	this app runs at validate or later, after the guard, and reads
	is_cancellation. With the hook cache older than the code - this app's
	validate rows not served - a posting of a periodic-valuation item is
	refused, saying to clear the cache (round-4 review R4-S1)."""
	from qcs_platform import core_patches
	from qcs_platform.core.reversal import GUARD

	from periodic_valuation import hooks as own
	from periodic_valuation.periodic_valuation.doctype.item_cost_adjustment.item_cost_adjustment import ItemCostAdjustment
	from periodic_valuation.platform import GOVERNED, NOT_REVERSIBLE, REQUIRES

	names = ["cancellation_pair_guard", "hooks_current"]
	bad = core_patches.unhealthy_capabilities(names)
	check("the registration requires cancellation_pair_guard and hooks_current, healthy on this site",
		all(n in REQUIRES for n in names) and not bad, (REQUIRES, bad))
	served = frappe.get_doc_hooks()
	reversed_here = [dt for dt in GOVERNED if dt not in NOT_REVERSIBLE]
	check("the pair guard is a \"*\" before_validate row, run before every validate row of every doctype",
		GUARD in served.get("*", {}).get("before_validate", []), served.get("*", {}).get("before_validate"))
	early = {dt: [ev for ev in ("before_insert", "before_validate") if ev in (own.doc_events.get(dt) or {})]
		for dt in reversed_here}
	check("this app declares no before_insert or before_validate row on the doctypes it reverses by document",
		not any(early.values()), early)
	check("the Item Cost Adjustment controller defines no before_insert or before_validate",
		not any(hasattr(ItemCostAdjustment, m) and m in ItemCostAdjustment.__dict__ for m in ("before_insert", "before_validate")))

	real_get_hooks = frappe.get_hooks

	def stale(hook=None, *args, **kwargs):
		got = real_get_hooks(hook, *args, **kwargs)
		if hook != "doc_events":
			return got
		served = {k: dict(v) for k, v in got.items()}
		served["Purchase Receipt"] = {ev: [h for h in ([rows] if isinstance(rows, str) else rows)
			if not h.startswith("periodic_valuation.")] for ev, rows in served.get("Purchase Receipt", {}).items()}
		return served

	it = env.item("_CQ-MAP-HOOKS")
	frappe.get_hooks = stale
	try:
		missing = core_patches.unhealthy_capabilities(["hooks_current"])
		ok, msg = _refused(lambda: _map_pr(env, it, 2, 10), "clear-cache")
	finally:
		frappe.get_hooks = real_get_hooks
	check("with this app's receipt rows not served, hooks_current reads unhealthy and names the rows",
		bool(missing) and "validate_cancellation_quantities" in str(missing), missing)
	check("...and a receipt of a periodic-valuation item is refused, saying to clear the cache", ok, msg)
	check("...and with the rows served again it posts", bool(_map_pr(env, it, 2, 10).name))


def _map_costs_in_parts(env):
	_costs_in_parts("MAP costs in parts", env.company, env.wh,
		lambda: (env.item("_CQ-MAP-COST-A"), env.item("_CQ-MAP-COST-B")))


# --------------------------- a part of an entry with costs, and what stays
# A part exists to leave the rest standing: these read the books after a part
# that stays, against a control - the same history entered for the quantity
# that stays, or the original's own event at the part's share - for the
# shapes where a part's row does not show the part's value: a Repack or
# Manufacture (core prices the product from the part's raw rows), a receipt
# into negative stock (its event is not its row) and a part after a floored
# one (DR-44: the floor took less than the event's share).
def _entry(company, purpose, rows, freight, posting_date=None):
	doc = frappe.get_doc({"doctype": "Stock Entry", "company": company, "stock_entry_type": purpose,
		"posting_date": str(posting_date or nowdate()), "set_posting_time": 1, "items": rows,
		"additional_costs": [{"expense_account": _expense_account(company, "_CQ Freight"), "description": "freight",
			"amount": freight}] if freight else []})
	doc.insert(ignore_permissions=True)
	doc.submit()
	return doc


def _part(original, plan):
	"""A Cancellation of `original` of {row idx: quantity}, the other rows left out."""
	c = _make("Stock Entry", original.name)
	c.items = [r for r in c.items if plan.get(r.idx)]
	for r in c.items:
		r.qty = plan[r.idx]
	return _save_submit(c)


def _repack(company, wh, raw, fin, raw_qty, fin_qty, freight, purpose="Repack"):
	return _entry(company, purpose, [{"item_code": raw, "qty": raw_qty, "s_warehouse": wh},
		{"item_code": fin, "qty": fin_qty, "t_warehouse": wh, "is_finished_item": 1}], freight)


def _stands(items):
	"""Where each item stands: its latest balance row per warehouse, its Bins."""
	out = {}
	for it in items:
		rows = frappe.get_all("Inventory Period Balance", filters={"item_code": it},
			fields=["warehouse", "period_year", "period_month", "closing_qty", "closing_value"],
			order_by="period_year, period_month")
		latest = {r.warehouse: (flt(r.closing_qty, 6), flt(r.closing_value, 2)) for r in rows}
		out[it] = {"balance": latest, "bins": {b.warehouse: flt(b.actual_qty, 6) for b in frappe.get_all("Bin",
			filters={"item_code": it}, fields=["warehouse", "actual_qty"])}}
	return out


def _stand(item):
	"""The item's latest balance, every scope of it together: (quantity, value)."""
	rows = _stands([item])[item]["balance"].values()
	return (flt(sum(q for q, _v in rows), 6), flt(sum(v for _q, v in rows), 2))


def _apart(got, want, path=""):
	"""Where two readings differ by more than a cent."""
	if isinstance(want, dict) or isinstance(got, dict):
		got, want = got or {}, want or {}
		return [d for k in sorted(set(got) | set(want), key=str) for d in _apart(got.get(k), want.get(k), f"{path}/{k}")]
	if isinstance(want, tuple) or isinstance(got, tuple):
		got, want = got or (0, 0), want or (0, 0)
		return [d for i, (g, w) in enumerate(zip(got, want)) for d in _apart(g, w, f"{path}[{i}]")]
	return [] if abs(flt(got) - flt(want)) <= 0.011 else [(path, got, want)]


def _against_control(label, control, parted, claim="the books after the part stand where the control stands"):
	"""`control()` and `parted()` each enter a history and return (vouchers,
	items): the net GL of the vouchers by account and where each item stands
	agree to the cent."""
	frappe.db.savepoint("cq_control")
	names, items = control()
	want = {"gl": _gl(*names), **_stands(items)}
	frappe.db.rollback(save_point="cq_control")
	names, items = parted()
	got = {"gl": _gl(*names), **_stands(items)}
	frappe.db.rollback(save_point="cq_control")
	diff = _apart(got, want)
	check(f"{label}: {claim}", not diff, diff)


def _row_leg(voucher, item):
	return flt(frappe.db.sql("""SELECT SUM(stock_value_difference) FROM `tabStock Ledger Entry` WHERE voucher_no = %s
		AND item_code = %s AND is_cancelled = 0""", (voucher, item))[0][0], 2)


def _map_costs_stay_repack(env):
	"""A Repack of no order, 6 of raw at 10 into 3 of product with 50.00 of
	freight (the product 110.00), the raw item received at 30 since; 2 of raw
	and 1 of product taken back leave what a Repack of 4 into 2 with 33.33
	leaves (the product 2 at 73.33). Then 1 of raw and 1 of product of the same
	Repack, nothing moved: the product goes at its own 36.67, not at the 26.67
	core prices its row at from the one raw row."""
	def history(raw_qty, fin_qty, freight, plan=None, moved=True):
		raw, fin = env.item("_CQ-MAP-RAW"), env.item("_CQ-MAP-FIN")
		_map_pr(env, raw, 20, 10)
		rep = _repack(env.company, env.wh, raw, fin, raw_qty, fin_qty, freight)
		if moved:
			_map_pr(env, raw, 20, 30)
		names = [rep.name] + ([_part(rep, plan).name] if plan else [])
		return names, [raw, fin]

	_against_control("MAP Repack with freight, the raw average moved, 2 of 6 and 1 of 3 taken back",
		lambda: history(4, 2, 33.33), lambda: history(6, 3, 50, {1: 2, 2: 1}))
	(rep_name, part_name), (raw, fin) = history(6, 3, 50, {1: 1, 2: 1}, moved=False)
	legs = (_row_leg(part_name, raw), _row_leg(part_name, fin))
	check(f"MAP Repack with freight, 1 of raw and 1 of product: each at its share of its own event {legs}",
		legs == (10.0, -36.67), legs)
	stands = _stand(fin)
	check(f"MAP Repack with freight, 1 of raw and 1 of product: the product stands 2 at 73.33 {stands}",
		stands == (2.0, 73.33), stands)
	row = next(r for r in frappe.get_doc("Stock Entry", part_name).items if r.item_code == fin)
	shown = (flt(row.basic_amount), flt(row.additional_cost, 2), flt(row.amount), flt(row.valuation_rate, 2))
	check(f"MAP Repack with freight, 1 of raw and 1 of product: the Cancellation's product row shows what it posts "
		f"(basic, costs, amount, rate {shown})", shown == (20.0, 16.67, 36.67, 36.67), shown)


def _map_costs_stay_manufacture(env):
	"""A Manufacture entry of no Work Order (core accepts it) carries the
	Repack's shape: the raw item received at 30 since, 2 of 6 raw and 1 of 3
	product taken back leave what an entry of 4 into 2 with 33.33 of freight
	leaves."""
	def history(raw_qty, fin_qty, freight, plan=None):
		raw, fin = env.item("_CQ-MAP-RAW"), env.item("_CQ-MAP-FIN")
		_map_pr(env, raw, 20, 10)
		doc = _repack(env.company, env.wh, raw, fin, raw_qty, fin_qty, freight, purpose="Manufacture")
		_map_pr(env, raw, 20, 30)
		return [doc.name] + ([_part(doc, plan).name] if plan else []), [raw, fin]

	_against_control("MAP Manufacture of no order with freight, the raw average moved, 2 of 6 and 1 of 3 taken back",
		lambda: history(4, 2, 33.33), lambda: history(6, 3, 50, {1: 2, 2: 1}))


def _map_costs_stay_negative(env):
	"""A receipt of 4 at 100 with 40.00 of freight into stock of -10 (its event
	is what it adds to the balance, not its row's 440.00): 1 of it taken back
	takes a quarter of the event, the other 3 can still be taken back, and the
	two parts end where one whole Cancellation ends."""
	def history():
		it = env.item("_CQ-MAP-NEG")
		_map_pr(env, it, 5, 10)
		_se(env.company, "Material Issue", it, 15, env.wh)
		return it, _entry(env.company, "Material Receipt", [{"item_code": it, "qty": 4, "t_warehouse": env.wh,
			"basic_rate": 100}], 40)

	frappe.db.savepoint("cq_neg")
	it, rec = history()
	event = _row_leg(rec.name, it)
	before = _stand(it)
	part = _part(rec, {1: 1})
	after = _stand(it)
	leg = _row_leg(part.name, it)
	check(f"MAP receipt into negative stock with freight: 1 of 4 takes a quarter of what it added, {event} ({leg})",
		not _apart(leg, -event / 4), (leg, event))
	check(f"MAP receipt into negative stock with freight: the balance moves by that quarter {before} -> {after}",
		not _apart(after, (before[0] - 1, before[1] - event / 4)), (before, after))
	rest = _make("Stock Entry", rec.name)
	check("MAP receipt into negative stock with freight: the next Cancellation offers the 3 left",
		[flt(r.qty) for r in rest.items] == [3], [flt(r.qty) for r in rest.items])
	frappe.db.rollback(save_point="cq_neg")

	def control():
		it, rec = history()
		return [rec.name, _save_submit(_make("Stock Entry", rec.name)).name], [it]

	def parted():
		it, rec = history()
		return [rec.name, _part(rec, {1: 1}).name, _part(rec, {1: 3}).name], [it]

	_against_control("MAP receipt into negative stock with freight, 1 then 3 of 4", control, parted,
		"the two parts end where one whole Cancellation ends")


def _map_costs_stay_floor(env):
	"""A receipt of 10 at 100 with 100.00 of freight, taken back in halves:
	the first meets the value floor (DR-44: 444.00 from stock, the rest to
	the price difference), the second, after a receipt, takes its own share
	of the event, 550.00 - not what the floor left of it - and posts nothing
	to the price difference: the balance ends 8 at 5.00."""
	it = env.item("_CQ-MAP-FLOOR")
	_map_pr(env, it, 10, 1)
	rec = _entry(env.company, "Material Receipt", [{"item_code": it, "qty": 10, "t_warehouse": env.wh,
		"basic_rate": 100}], 100)
	_se(env.company, "Material Issue", it, 12, env.wh)
	first = _part(rec, {1: 5})
	floored = [flt(e.get("prd_amount")) for e in frappe.get_all("Inventory Valuation Event",
		filters={"source_docname": first.name, "is_cancelled": 0}, fields=["prd_amount"])]
	check(f"MAP floored half: the first half met the value floor {floored}", any(floored), floored)
	_map_pr(env, it, 10, 55.5)
	second = _part(rec, {1: 5})
	prd = [flt(e.get("prd_amount")) for e in frappe.get_all("Inventory Valuation Event",
		filters={"source_docname": second.name, "is_cancelled": 0}, fields=["prd_amount"])]
	leg = _row_leg(second.name, it)
	check(f"MAP floored half: the second half takes its share of the event, 550.00 ({leg}), nothing to the price difference",
		leg == -550.0 and not any(prd), (leg, prd))
	stands = _stand(it)
	check(f"MAP floored half: the balance ends 8 at 5.00 {stands}", stands == (8.0, 5.0), stands)


def _map_un_return(env):
	"""The Cancellation of a return is the return's copy (DR-72): core does
	not measure its positive rows, so the quantity check is the only one."""
	from periodic_valuation.tests.smoke_edges import make_dn

	it = env.item("_CQ-MAP-UNRET")
	_map_pr(env, it, 20, 10)
	dn = make_dn(it, env.wh, 6)
	ret = _return_of("Delivery Note", dn, 4)
	c = _make("Delivery Note", ret.name)
	ok, msg = _refused(lambda: _set_qty(c, 6).save(ignore_permissions=True), "takes back at most what is left", ret.name)
	check("MAP F3 un-return: the Cancellation of a return of 4 edited to 6 is refused at save", ok, msg)
	check("MAP F3 un-return: nothing posted, the Bin still 18", _posted(c.name) == 0 and _bin(it, env.wh) == 18,
		(_posted(c.name), _bin(it, env.wh)))
	c.reload()
	ok, msg = _refused(lambda: _set_qty(c, 2).save(ignore_permissions=True), "a return is taken back whole")
	check("MAP un-return: 2 of a return of 4 is refused at save - a return is taken back whole", ok, msg)


def _map_uat_history(env):
	"""MAT-STE-2026-00023 on UAT (15/07/2026): its row reads 300 of an issue
	of 500 at 10, its stock ledger row -300 / +3,000, and its event and GL
	reversed the whole 5,000 (read on both UAT sites 23/12/2026: the mirror
	IVE-2026-000077, qty_basis 300, value +5,000, reversal of
	IVE-2026-000067 of row 1 of MAT-STE-2026-00019). Today's code cannot post that (_map_partial_in_step),
	so it is made here: a whole Cancellation, then its rows written back to
	the UAT figures. Nothing of the issue is left to take back."""
	it = env.item("_CQ-MAP-UAT23")
	_map_pr(env, it, 600, 10)
	issue = _se(env.company, "Material Issue", it, 500, env.wh)
	c = _save_submit(_make("Stock Entry", issue.name))
	row = c.items[0]
	frappe.db.set_value("Stock Entry Detail", row.name, {"qty": 300, "transfer_qty": 300}, update_modified=False)
	frappe.db.sql("""UPDATE `tabStock Ledger Entry` SET actual_qty = -300, stock_value_difference = 3000
		WHERE voucher_no = %s""", c.name)
	mirror = _ives(c.name)[0]
	frappe.db.set_value("Inventory Valuation Event", mirror.name, "qty_basis", 300, update_modified=False)
	frappe.db.set_value("Stock Movement Event", mirror.movement_event_id, "qty_delta", -300, update_modified=False)
	shape = (frappe.db.get_value("Stock Entry Detail", row.name, "qty"), _sle(c.name),
		flt(frappe.db.get_value("Inventory Valuation Event", mirror.name, "value_delta")), _gl(c.name))
	check("UAT 00023 shape: row 300, stock ledger -300 / +3,000, event +5,000, GL 5,000 both ways",
		shape[0] == 300 and shape[1] == [(-300, 3000)] and shape[2] == 5000 and sorted(shape[3].values()) == [-5000, 5000],
		shape)
	check("UAT 00023 shape: the issue's event names its row, as UAT's does",
		frappe.db.get_value("Inventory Valuation Event", mirror.reversal_of, "source_detail_name") == issue.items[0].name)
	check("UAT 00023 shape: nothing is left to offer", not can_take_back("Stock Entry", issue.name))
	ok, msg = _refused(lambda: _make("Stock Entry", issue.name), "nothing left to cancel")
	check("UAT 00023 shape: a further Cancellation is refused by Create Cancellation", ok, msg)
	ok, msg = _refused(lambda: _hand_made(issue, 200).insert(ignore_permissions=True), "takes back at most what is left",
		"<strong>0</strong>")
	check("UAT 00023 shape: a further Cancellation of 200 typed by hand is refused at save - 0 of 500 left", ok, msg)


# ------------------------------------------- parts against one whole
def _book(item, names):
	"""What Cancellations `names` posted, and where the item stands: GL by
	account, stock ledger by warehouse, every balance row's closing, Bins."""
	gl = {}
	for n in names:
		for acct, v in _gl(n).items():
			gl[acct] = flt(gl.get(acct, 0) + v, 2)
	sle = {}
	for r in frappe.db.sql("""SELECT warehouse, SUM(actual_qty), SUM(stock_value_difference) FROM `tabStock Ledger Entry`
			WHERE voucher_no IN %s AND is_cancelled = 0 GROUP BY warehouse""", (tuple(names),)):
		sle[r[0]] = (flt(r[1], 6), flt(r[2], 2))
	ipb = {(r.period_year, r.period_month, r.warehouse): (flt(r.closing_qty, 6), flt(r.closing_value, 2))
		for r in frappe.get_all("Inventory Period Balance", filters={"item_code": item},
			fields=["period_year", "period_month", "warehouse", "closing_qty", "closing_value"])}
	bins = {b.warehouse: flt(b.actual_qty, 6) for b in frappe.get_all("Bin", filters={"item_code": item},
		fields=["warehouse", "actual_qty"])}
	return {"gl": {k: v for k, v in gl.items() if v}, "sle": sle, "balances": ipb, "bins": bins}


def _parts_vs_whole(label, build, parts, when=None, after=None):
	"""Take a Stock Entry back whole, roll back, take it back in `parts`
	(quantities of its row): the parts post what the whole posts, by
	account, stock ledger, balance and Bin, and nothing is left after.
	`after(names)` checks more on the parts; both runs are rolled back."""
	frappe.db.savepoint("cq_whole")
	item, doc = build()
	whole = _save_submit(_make("Stock Entry", doc.name), posting_date=when)
	want = _book(item, [whole.name])
	frappe.db.rollback(save_point="cq_whole")
	item, doc = build()
	names = [_save_submit(_set_qty(_make("Stock Entry", doc.name), q), posting_date=when).name for q in parts]
	got = _book(item, names)
	check(f"{label}: {' + '.join(map(str, parts))} post what one whole Cancellation posts", got == want, (got, want))
	check(f"{label}: nothing is left after the last part", not can_take_back("Stock Entry", doc.name))
	if after:
		after(names)
	frappe.db.rollback(save_point="cq_whole")


def _map_previous_period(env):
	prev = add_months(get_first_day(nowdate()), -1)
	name = frappe.db.get_value("Inventory Period", {"company": env.company, "period_year": prev.year,
		"period_month": prev.month})
	if name:
		frappe.db.set_value("Inventory Period", name, "status", "PREV_OPEN_UNSETTLED", update_modified=False)
	else:
		frappe.get_doc({"doctype": "Inventory Period", "company": env.company, "start_date": prev,
			"status": "PREV_OPEN_UNSETTLED"}).insert(ignore_permissions=True)
	return prev


def _map_backdated_parts(env):
	"""S-7: a moving average issue entered into the previous month and
	carried into the open one with its day-1 companion, taken back 1 + 2 + 3
	(M-1: the stock ledger of the later parts carries the cent its event and
	GL carry)."""
	def build():
		# the open month is emptied at its own average (15.025), so the issue
		# of 6 carried into it at the previous month's 10.01 is re-priced
		# there on day 1: a companion of -30.09, a sixth of which is no cent
		prev = _map_previous_period(env)
		it = env.item("_CQ-MAP-BD")
		_map_pr_on(env, it, 10, 10.01, add_days(prev, 1))
		_map_pr_on(env, it, 10, 20.04, getdate(nowdate()))
		_se(env.company, "Material Issue", it, 20, env.wh)
		return it, _se(env.company, "Material Issue", it, 6, env.wh, posting_date=add_days(prev, 5))

	frappe.db.savepoint("cq_bd")
	it, issue = build()
	companions = frappe.db.count("Inventory Valuation Event", {"caused_by_event_id": _ives(issue.name)[0].name})
	frappe.db.rollback(save_point="cq_bd")
	check("MAP backdated: the issue carried into the open month with a day-1 companion", companions > 0, companions)
	_parts_vs_whole("MAP backdated issue with its companion", build, (1, 2, 3))


def _map_pr_on(env, item, qty, rate, day):
	from periodic_valuation.tests.smoke_edges import make_pr

	return make_pr(item, env.wh, qty, rate, posting_date=str(day))


def _map_previous_month_parts(env):
	"""S-7: an issue of the previous month cancelled there (DR-75) in three
	parts of 1."""
	def build():
		prev = _map_previous_period(env)
		it = env.item("_CQ-MAP-PM")
		_map_pr_on(env, it, 10, 10.01, add_days(prev, 2))
		issue = _se(env.company, "Material Issue", it, 3, env.wh, posting_date=add_days(prev, 3))
		_map_pr_on(env, it, 10, 20.03, getdate(nowdate()))
		return it, issue

	_parts_vs_whole("MAP issue cancelled in its own previous month", build, (1, 1, 1),
		when=add_days(_map_previous_period(env), 6))


def _map_core_row(env):
	"""R251: a row no kernel posts (an item core values) answers what is left
	from the rows of the submitted Cancellations."""
	code = "_CQ-FIFO"
	if not frappe.db.exists("Item", code):
		frappe.get_doc({"doctype": "Item", "item_code": code, "item_name": code,
			"item_group": frappe.get_all("Item Group", filters={"is_group": 0}, limit=1, pluck="name")[0],
			"stock_uom": "Nos", "is_stock_item": 1, "valuation_method": "FIFO"}).insert(ignore_permissions=True)
	rec = _se(env.company, "Material Receipt", code, 4, env.wh, basic_rate=10)
	check("core row: the receipt of an item core values posts no valuation event", not _ives(rec.name))
	ok, msg = _refused(lambda: _hand_made(rec, 6).insert(ignore_permissions=True), "takes back at most what is left",
		"<strong>4</strong>")
	check("core row: 6 of its 4 is refused at save - 4 left", ok, msg)
	c = _hand_made(rec, 3)
	c.insert(ignore_permissions=True)
	c.submit()
	ok, msg = _refused(lambda: _hand_made(rec, 2).insert(ignore_permissions=True), "takes back at most what is left",
		"<strong>1</strong>")
	check("core row: after 3, 2 is refused at save - 1 left, read from the Cancellation's row", ok, msg)
	nxt = _make("Stock Entry", rec.name)
	check("core row: the next Cancellation offers the 1 left", [flt(r.qty) for r in nxt.items] == [1],
		[flt(r.qty) for r in nxt.items])


def _map_kernel_refuses(env):
	"""R280: with the save check off, the moving average kernel refuses more
	than is left itself; nothing posts."""
	from periodic_valuation.periodic_moving_average import cancellation as canc

	it = env.item("_CQ-MAP-KERNEL")
	_map_pr(env, it, 20, 10)
	issue = _se(env.company, "Material Issue", it, 4, env.wh)
	was = canc.validate_cancellation_quantities
	canc.validate_cancellation_quantities = lambda doc, method=None: None
	try:
		c = _hand_made(issue, 6)
		c.insert(ignore_permissions=True)
		ok, msg = _refused(lambda: c.submit(), "left to take back")
	finally:
		canc.validate_cancellation_quantities = was
	check("MAP kernel: 6 of an issue of 4 with the save check off is refused at submit, the Bin still 16",
		ok and _bin(it, env.wh) == 16, (msg, _bin(it, env.wh)))


def _map_not_a_mirror(env):
	"""R3-S3: a document carrying the reversal pair that is not its
	original's Cancellation is refused at save - by the platform's pair
	guard since feature cancellation_pair_guard, in the words this app used
	to refuse it in - before the kernel would post the original's mirror: a
	new receipt of +3
	naming a receipt of 3 (it would have put stock -3 on a document saying 3
	received), a new issue naming an issue, and an issue marked a
	Cancellation that names nothing."""
	from periodic_valuation.tests.smoke_edges import make_pr

	it = env.item("_CQ-MAP-MIRROR")
	rec = make_pr(it, env.wh, 3, 10)
	fake = frappe.copy_doc(rec)
	fake.is_cancellation, fake.cancellation_against = 1, rec.name
	ok, msg = _refused(lambda: fake.insert(ignore_permissions=True), "is not", "Cancellation", "its return")
	check("not a mirror: a new receipt of +3 naming a receipt of 3 is refused at save - it is not its return", ok, msg)
	issue = _se(env.company, "Material Issue", it, 1, env.wh)
	other = frappe.get_doc({"doctype": "Stock Entry", "company": env.company, "stock_entry_type": "Material Issue",
		"posting_date": nowdate(), "set_posting_time": 1, "is_cancellation": 1, "cancellation_against": rec.name,
		"items": [{"item_code": it, "qty": 1, "s_warehouse": env.wh}]})
	ok, msg = _refused(lambda: other.insert(ignore_permissions=True), "Could not find", "Cancellation Against")
	if not ok:
		ok, msg = _refused(lambda: other.insert(ignore_permissions=True), "is not", "Cancellation")
	check("not a mirror: an issue naming a receipt (another doctype) is refused at save", ok, msg)
	half = frappe.get_doc({"doctype": "Stock Entry", "company": env.company, "stock_entry_type": "Material Issue",
		"posting_date": nowdate(), "set_posting_time": 1, "is_cancellation": 1,
		"items": [{"item_code": it, "qty": 1, "s_warehouse": env.wh}]})
	ok, msg = _refused(lambda: half.insert(ignore_permissions=True), "does not say both")
	check("not a mirror: an issue marked a Cancellation that names nothing is refused at save", ok, msg)
	real = _make("Stock Entry", issue.name)
	real.insert(ignore_permissions=True)
	check("not a mirror: the issue's own Cancellation saves", bool(real.name))
	check("not a mirror: nothing posted by the refused ones, the Bin at 2", _bin(it, env.wh) == 2, _bin(it, env.wh))


# ------------------------------------------ where the original was posted
# R4-S3 of the round-4 review: a real Cancellation draft of a receipt, a
# delivery or an invoice with one routing field of a row changed through the
# API was put on the project's routing and posted there (a service invoice
# ending -100.00 on the project's cost centre and +100.00 on Main; a receipt's
# 3 taken out of the project warehouse, where they never were). Its rows must
# sit where their original rows sit, on all six doctypes, every row, stock or
# not; the header too. A Landed Cost Voucher's or an Item Cost Adjustment's
# Cancellation is its original's exact copy.
def _pa():
	return "project_accounting" in frappe.get_installed_apps()


def _label_of(doctype, fieldname):
	return frappe.get_meta(doctype).get_label(fieldname)


def _routing_env(env):
	"""A second cost centre and warehouse, a service item; with
	project_accounting, a project that does not enforce while the originals
	post and does after (`_enforce`), and one that never enforces (C3)."""
	abbr = frappe.get_cached_value("Company", env.company, "abbr")
	root = frappe.db.get_value("Cost Center", {"company": env.company, "is_group": 1}, "name")

	def centre(name):
		return frappe.db.get_value("Cost Center", f"{name} - {abbr}") or frappe.get_doc({"doctype": "Cost Center",
			"cost_center_name": name, "company": env.company, "parent_cost_center": root}).insert(
			ignore_permissions=True).name

	def store(name):
		return _warehouse(env, name)

	r = frappe._dict(main=frappe.get_cached_value("Company", env.company, "cost_center"), other=centre("_CQ Other CC"),
		wh2=store("_CQ Stores 2"), service="_CQ-SERVICE",
		expense=frappe.get_cached_value("Company", env.company, "default_expense_account"),
		income=frappe.get_cached_value("Company", env.company, "default_income_account"))
	if not frappe.db.exists("Item", r.service):
		frappe.get_doc({"doctype": "Item", "item_code": r.service, "item_name": r.service, "is_stock_item": 0,
			"item_group": frappe.get_all("Item Group", filters={"is_group": 0}, limit=1, pluck="name")[0],
			"stock_uom": "Nos"}).insert(ignore_permissions=True)
	r.row = {}
	if _pa():
		r.project_cc, r.project_wh = centre("_CQ Project CC"), store("_CQ Project WH")
		n = frappe.db.count("Project Accounting", {"project_name": ("like", "_CQ-ROUTE-%")})

		def project(**more):
			return frappe.get_doc({"doctype": "Project Accounting", "project_name": f"_CQ-ROUTE-{n + 1 + len(more):03d}",
				"company": env.company, "project_type": "Capex", "use_wbs": 0, "main_project_cost_center": r.project_cc,
				"project_warehouse": r.project_wh, **more}).insert(ignore_permissions=True).submit().name

		r.project = project()
		r.free = project(remarks="never enforces")
		r.row = {"project_accounting": r.project}
	return r


def _warehouse(env, name):
	"""A warehouse of the company, made if missing. Core caches the warehouses'
	accounts for the process (frappe.flags.warehouse_account_map): a new one
	clears it, or a posting into it reads as one with no account."""
	abbr = frappe.get_cached_value("Company", env.company, "abbr")
	have = frappe.db.get_value("Warehouse", f"{name} - {abbr}")
	if have:
		return have
	frappe.flags.pop("warehouse_account_map", None)
	return frappe.get_doc({"doctype": "Warehouse", "warehouse_name": name, "company": env.company}).insert(
		ignore_permissions=True).name


def _enforce(r):
	"""The project begins to enforce its cost centre and warehouse, after its
	first postings (its fields are fixed once submitted)."""
	if not _pa():
		return
	frappe.db.set_value("Project Accounting", r.project, {"enforce_project_cost_center": 1,
		"enforce_project_warehouse": 1}, update_modified=False)
	frappe.clear_document_cache("Project Accounting", r.project)


def _kept_by_project_accounting(doc):
	"""How many of `doc`'s rows project_accounting leaves where they are (None
	without it)."""
	if not _pa():
		return None
	from project_accounting.settlement.policy import kept_rows

	return len(kept_rows(doc))


def _net_by_centre(*names):
	out = {}
	for g in frappe.get_all("GL Entry", filters={"voucher_no": ("in", names), "is_cancelled": 0},
			fields=["account", "cost_center", "debit", "credit"]):
		key = (g.account, g.cost_center)
		out[key] = flt(out.get(key, 0) + flt(g.debit) - flt(g.credit), 2)
	return {k: v for k, v in out.items() if v}


def _moved(label, original, edit, *texts):
	"""A real Cancellation draft of `original` with `edit` made through the
	API is refused at save and at submit (frappe.client.submit), naming
	`texts`; nothing posts."""
	frappe.db.savepoint("cq_moved")
	try:
		c = _make(original.doctype, original.name)
		edit(c)
		ok, msg = _refused(lambda: c.save(ignore_permissions=True), *texts)
		check(f"{label}: refused at save, naming {', '.join(texts)}", ok, msg)
		c = frappe.get_doc(original.doctype, c.name)
		edit(c)
		ok2, msg2 = _refused(lambda: c.submit(), *texts)
		check(f"{label}: refused at submit too, nothing posted", ok2 and _posted(c.name) == 0
			and frappe.db.get_value(original.doctype, c.name, "docstatus") == 0, msg2)
	finally:
		frappe.db.rollback(save_point="cq_moved")


def _row_edit(**values):
	def edit(c):
		for k, v in values.items():
			c.items[0].set(k, v)
	return edit


def _head_edit(**values):
	def edit(c):
		for k, v in values.items():
			c.set(k, v)
	return edit


def _holds_what_project_accounting_keeps(env):
	"""The fields a Cancellation's row and header are held to include every
	routing field project_accounting keeps a Cancellation's row by
	(settlement/policy.py ROUTING, HEADER_ROUTING), the WBS and the project
	among them, on every doctype: a row this app accepts is one that app
	keeps, and that app never keeps a row this app would let move."""
	if not _pa():
		print("SKIP without project_accounting: what it keeps")
		return
	from project_accounting.settlement.policy import HEADER_ROUTING, ROUTING

	from periodic_valuation.periodic_moving_average import cancellation as canc

	for parent in canc.QUANTITY_DOCTYPES:
		child = frappe.get_meta(parent).get_field("items").options
		row, head = frappe.get_doc({"doctype": child}), frappe.get_doc({"doctype": parent})
		kept = {f for f in ROUTING if row.meta.has_field(f)}
		head_kept = {f for f in HEADER_ROUTING if head.meta.has_field(f)}
		check(f"{parent}: its rows are held to every field project_accounting keeps them by ({sorted(kept)})",
			kept <= set(canc._row_place(row)), sorted(kept - set(canc._row_place(row))))
		check(f"{parent}: its header is held to every field project_accounting keeps it by ({sorted(head_kept)})",
			head_kept <= set(canc._header_place(head)), sorted(head_kept - set(canc._header_place(head))))


def _rows_in_place(env):
	"""R4-S3 on Purchase Receipt, Delivery Note, Sales and Purchase Invoice
	(update stock, and a service invoice of no stock): the originals posted
	on Main and the stores, a project that enforces since (with
	project_accounting). Each real Cancellation saves with every row where
	its original row sits (and project_accounting keeps each); one routing
	field changed off the desk - a row's cost centre, warehouse, project
	(C3: to one that does not enforce), the header's cost centre or project -
	is refused at save and at submit and posts nothing; the real one then
	posts where its original was posted, netting it to nothing on every
	account and cost centre."""
	r = _routing_env(env)
	it = env.item("_CQ-MAP-ROUTE")
	_map_pr(env, it, 40, 10)
	row = {"cost_center": r.main, **r.row}
	party = {"Purchase Receipt": {"supplier": "_SMK Supplier"}, "Purchase Invoice": {"supplier": "_SMK Supplier"},
		"Delivery Note": {"customer": "_SMK Customer"}, "Sales Invoice": {"customer": "_SMK Customer"}}

	def post(doctype, stock=True, **more):
		account = {} if stock else ({"expense_account": r.expense} if doctype == "Purchase Invoice"
			else {"income_account": r.income})
		line = {"item_code": it, "qty": 3, "rate": 10, "warehouse": env.wh} if stock else {
			"item_code": r.service, "qty": 2, "rate": 50}
		doc = frappe.get_doc({"doctype": doctype, "company": env.company, **party[doctype], "posting_date": nowdate(),
			"set_posting_time": 1, **more, "items": [{**line, **account, **row}]})
		doc.insert(ignore_permissions=True)
		doc.submit()
		return doc

	originals = [("receipt", post("Purchase Receipt")), ("delivery", post("Delivery Note")),
		("sales invoice", post("Sales Invoice", update_stock=1)), ("purchase invoice", post("Purchase Invoice", update_stock=1)),
		("service purchase invoice", post("Purchase Invoice", stock=False)),
		("service sales invoice", post("Sales Invoice", stock=False))]
	_enforce(r)
	project = frappe.get_doc({"doctype": "Project", "project_name": "_CQ-ROUTE-PROJECT", "company": env.company}).insert(
		ignore_permissions=True).name
	for what, original in originals:
		child = original.items[0].doctype
		stock = bool(frappe.get_cached_value("Item", original.items[0].item_code, "is_stock_item"))
		frappe.db.savepoint("cq_real")
		real = _make(original.doctype, original.name)
		mine = [(x.cost_center, x.get("warehouse"), x.get("project_accounting")) for x in real.items]
		theirs = [(x.cost_center, x.get("warehouse"), x.get("project_accounting")) for x in original.items]
		check(f"{what}: its real Cancellation saves, each row where its original row sits", mine == theirs, (mine, theirs))
		kept = _kept_by_project_accounting(real)
		check(f"{what}: project_accounting keeps every row of it", kept in (None, len(real.items)), kept)
		frappe.db.rollback(save_point="cq_real")

		cc = _label_of(child, "cost_center")
		_moved(f"{what}: a row's cost centre changed off the desk", original, _row_edit(cost_center=r.other), cc)
		if stock:
			_moved(f"{what}: a row's warehouse changed off the desk", original, _row_edit(warehouse=r.wh2),
				_label_of(child, "warehouse"))
		_moved(f"{what}: a row's project changed off the desk", original, _row_edit(project=project),
			_label_of(child, "project"))
		if _pa():
			_moved(f"{what}: C3, its project changed to one that does not enforce", original,
				_row_edit(project_accounting=r.free), _label_of(child, "project_accounting"))
		if frappe.get_meta(original.doctype).has_field("cost_center"):
			_moved(f"{what}: the header's cost centre changed off the desk", original, _head_edit(cost_center=r.other),
				"is not where", _label_of(original.doctype, "cost_center"))
		_moved(f"{what}: the header's project changed off the desk", original, _head_edit(project=project),
			"is not where", _label_of(original.doctype, "project"))

		c = _save_submit(_make(original.doctype, original.name))
		check(f"{what}: the real Cancellation posts where it was posted, the pair netting to nothing on every account "
			"and cost centre", _net_by_centre(original.name, c.name) == {} and _posted(c.name) > 0,
			_net_by_centre(original.name, c.name))
		if stock:
			sle = [(x.warehouse, flt(x.actual_qty)) for x in frappe.get_all("Stock Ledger Entry",
				filters={"voucher_no": c.name, "is_cancelled": 0}, fields=["warehouse", "actual_qty"])]
			check(f"{what}: ...its stock back through the warehouse it moved through", {w for w, _q in sle} == {env.wh},
				sle)


def _maker_places_rows(env):
	"""Create Cancellation builds a receipt's, delivery's or invoice's
	Cancellation with core's return maker, which does not copy a delivery
	row's cost centre; the maker puts it back, so the real Cancellation of
	each - its row on a cost centre of its own, a set warehouse on its
	header (which core's maker clears, and which is not held: nothing posts
	from it) - saves where its original sits, submits, and nets its original
	to nothing on every account and cost centre."""
	r = _routing_env(env)
	it = env.item("_CQ-MAP-PLACE")
	_map_pr(env, it, 20, 10)
	party = {"Purchase Receipt": {"supplier": "_SMK Supplier"}, "Purchase Invoice": {"supplier": "_SMK Supplier"},
		"Delivery Note": {"customer": "_SMK Customer"}, "Sales Invoice": {"customer": "_SMK Customer"}}
	for doctype, more in (("Delivery Note", {}), ("Purchase Receipt", {}), ("Sales Invoice", {"update_stock": 1}),
			("Purchase Invoice", {"update_stock": 1})):
		doc = frappe.get_doc({"doctype": doctype, "company": env.company, **party[doctype], "posting_date": nowdate(),
			"set_posting_time": 1, "set_warehouse": env.wh, **more,
			"items": [{"item_code": it, "qty": 2, "rate": 10, "warehouse": env.wh, "cost_center": r.other}]})
		doc.insert(ignore_permissions=True)
		doc.submit()
		c = _make(doctype, doc.name)
		check(f"{doctype}: its real Cancellation keeps the row's own cost centre and saves",
			c.items[0].cost_center == r.other and bool(c.name), (c.items[0].cost_center, c.get("set_warehouse")))
		_save_submit(c)
		check(f"{doctype}: ...and posts there, netting its original to nothing on every account and cost centre",
			_net_by_centre(doc.name, c.name) == {}, _net_by_centre(doc.name, c.name))


def _pre_change_drafts(env):
	"""A Cancellation draft made before this rule, as c43e5bd's Create
	Cancellation made it - core's return of the original with the pair set,
	no field put back: a receipt's, with its header's set warehouse cleared
	by core's maker, still saves and submits (the set warehouse is not held:
	core posts nothing from it) and nets its original to nothing; a
	delivery's, whose row core's maker left on the company's cost centre
	where the delivery's row sat on another, is refused naming the cost
	centre - a real mismatch, which the user makes again."""
	from erpnext.controllers.sales_and_purchase_return import make_return_doc

	r = _routing_env(env)
	it = env.item("_CQ-MAP-OLDDRAFT")
	_map_pr(env, it, 20, 10)

	def old_draft(original):
		c = make_return_doc(original.doctype, original.name)
		c.update({"is_cancellation": 1, "cancellation_against": original.name, "posting_date": nowdate(),
			"set_posting_time": 1})
		return c

	pr = frappe.get_doc({"doctype": "Purchase Receipt", "company": env.company, "supplier": "_SMK Supplier",
		"posting_date": nowdate(), "set_posting_time": 1, "set_warehouse": env.wh,
		"items": [{"item_code": it, "qty": 2, "rate": 10, "warehouse": env.wh, "cost_center": r.main}]})
	pr.insert(ignore_permissions=True)
	pr.submit()
	c = old_draft(pr)
	check("pre-change receipt draft: core's maker cleared its set warehouse",
		pr.set_warehouse and not c.get("set_warehouse"), (pr.set_warehouse, c.get("set_warehouse")))
	c.insert(ignore_permissions=True)
	c.submit()
	check("pre-change receipt draft: it saves and submits, netting the receipt to nothing",
		c.docstatus == 1 and _net_by_centre(pr.name, c.name) == {}, _net_by_centre(pr.name, c.name))

	dn = frappe.get_doc({"doctype": "Delivery Note", "company": env.company, "customer": "_SMK Customer",
		"posting_date": nowdate(), "set_posting_time": 1,
		"items": [{"item_code": it, "qty": 2, "rate": 10, "warehouse": env.wh, "cost_center": r.other}]})
	dn.insert(ignore_permissions=True)
	dn.submit()
	ok, msg = _refused(lambda: old_draft(dn).insert(ignore_permissions=True), "taken back as it was posted",
		_label_of(dn.items[0].doctype, "cost_center"))
	check("pre-change delivery draft, its row left on the company's cost centre: refused, naming the cost centre",
		ok, msg)


def _figures_mirror(env):
	"""A document taken back whole is its original's mirror at its figures
	too, on every row, an item-less row included: a credit note built by
	core's return maker against an invoice of 60.00 on an item-less row, its
	rate halved and the pair in the body, sent through frappe.client.insert
	as submitted, was accepted and posted -30.00 as the invoice's
	Cancellation (platform 6b06be7, c43e5bd). It is refused at save and
	posts nothing; so is a debit note of an item-less purchase invoice
	likewise, and a real draft given a charge row off the desk. The real
	whole Cancellation from the maker posts and nets its invoice to
	nothing."""
	from erpnext.controllers.sales_and_purchase_return import make_return_doc
	from frappe.client import insert

	r = _routing_env(env)

	def invoice(doctype):
		party = {"customer": "_SMK Customer"} if doctype == "Sales Invoice" else {"supplier": "_SMK Supplier"}
		account = {"income_account": r.income} if doctype == "Sales Invoice" else {"expense_account": r.expense}
		doc = frappe.get_doc({"doctype": doctype, "company": env.company, **party, "posting_date": nowdate(),
			"set_posting_time": 1, "items": [{"item_name": "_CQ billing line", "description": "_CQ billing line",
			"qty": 1, "rate": 60, "uom": "Nos", "conversion_factor": 1, "cost_center": r.main, **account, **r.row}]})
		doc.insert(ignore_permissions=True)
		doc.submit()
		return doc

	for doctype, note in (("Sales Invoice", "credit note"), ("Purchase Invoice", "debit note")):
		inv = invoice(doctype)
		check(f"{doctype}: the original is 60.00 on a row with no item", flt(inv.grand_total) == 60
			and not inv.items[0].item_code, (inv.grand_total, inv.items[0].item_code))
		forged = make_return_doc(doctype, inv.name)
		for row in forged.items:
			row.rate = flt(row.rate) / 2
		forged.update({"is_cancellation": 1, "cancellation_against": inv.name, "docstatus": 1,
			"posting_date": nowdate(), "set_posting_time": 1})
		body = forged.as_dict()
		ok, msg = _refused(lambda: insert(body), "taken back as it was posted", _label_of(inv.items[0].doctype, "rate"),
			_label_of(inv.items[0].doctype, "amount"), _label_of(doctype, "grand_total"))
		check(f"{doctype}: a {note} of it at half its rate, the pair in the body, sent submitted through "
			"frappe.client.insert, is refused at save, naming the rate, the amount and the grand total", ok, msg)
		check(f"{doctype}: ...and nothing is posted against it", not frappe.db.exists(doctype,
			{"cancellation_against": inv.name}) and not frappe.db.exists("GL Entry", {"against_voucher": inv.name,
			"voucher_no": ("!=", inv.name), "is_cancelled": 0}))

		def charge(c):
			c.append("taxes", {"charge_type": "Actual", "account_head": r.expense, "description": "_CQ charge",
				"tax_amount": -5, "cost_center": r.main, **({"category": "Total", "add_deduct_tax": "Add"}
					if doctype == "Purchase Invoice" else {})})
		_moved(f"{doctype}: a real draft given a charge row off the desk", inv, charge, "taken back as it was posted",
			"rows where")
		c = _save_submit(_make(doctype, inv.name))
		check(f"{doctype}: the real whole Cancellation from the maker posts -60.00 and nets the invoice to nothing",
			flt(c.grand_total) == -60 and _net_by_centre(inv.name, c.name) == {}, (c.grand_total,
				_net_by_centre(inv.name, c.name)))


def _moves_stock_as_original(env):
	"""An invoice's Cancellation moves stock as its original did (Update
	Stock): a sales invoice of 5 at 12.00 with Update Stock, its
	Cancellation from the maker with Update Stock switched off through the
	API, was saved, submitted and posted the money back without the stock
	(the pair left the stock account -50.00 and the cost of goods sold
	+50.00 standing, the Bin at 15; platform 4d2a563, de442ee). It is
	refused at save and at submit, and sent submitted through
	frappe.client.insert, naming Update Stock, and posts nothing; a purchase
	invoice's likewise. The real Cancellation of each puts the stock back
	and nets its invoice to nothing."""
	from frappe.client import insert

	it = env.item("_CQ-MAP-UPDSTOCK")
	_map_pr(env, it, 20, 10)
	for doctype, back in (("Sales Invoice", (5, 50)), ("Purchase Invoice", (-5, -60))):
		inv = _invoice(doctype, env, it, 5, rate=12)
		bin_before = _bin(it, env.wh)
		check(f"{doctype}: the original of 5 at 12.00 moved stock", inv.update_stock == 1 and _sle(inv.name)
			and abs(_sle(inv.name)[0][0]) == 5, _sle(inv.name))
		label = _label_of(doctype, "update_stock")
		_moved(f"{doctype}: its real Cancellation with {label} switched off through the API", inv,
			_head_edit(update_stock=0), "taken back as it was posted", "does not move stock", label)

		def sent_submitted():
			c = _make(doctype, inv.name)
			body = c.as_dict()
			frappe.delete_doc(doctype, c.name, force=1, ignore_permissions=True)
			body.pop("name", None)
			body.update(update_stock=0, docstatus=1)
			return insert(body)

		ok, msg = _refused(sent_submitted, "taken back as it was posted", label)
		check(f"{doctype}: ...and sent submitted through frappe.client.insert, refused naming {label}", ok, msg)
		check(f"{doctype}: ...nothing posted against it, the Bin unchanged", not frappe.db.exists(doctype,
			{"cancellation_against": inv.name, "docstatus": 1}) and _bin(it, env.wh) == bin_before, _bin(it, env.wh))
		c = _save_submit(_make(doctype, inv.name))
		check(f"{doctype}: the real Cancellation moves the stock back {back} and nets the invoice to nothing",
			c.update_stock == 1 and _sle(c.name) == [back] and _gl(inv.name, c.name) == {}, (_sle(c.name),
				_gl(inv.name, c.name)))
	check("the Bin is back at the 20 received", _bin(it, env.wh) == 20, _bin(it, env.wh))


def _withholding(env):
	"""A purchase invoice carrying treasury_management's withholding is
	cancelled by Create Cancellation: core recomputes the withholding row on
	the return its maker builds, and Treasury's validate takes a
	payment-mode one off the note again, after this app's validate rows. Held
	at validate, the mirror check refused the real Cancellation of a
	payment-mode invoice ("... has 1 rows where ... has 0"); held at
	before_save and before_submit, after every validate row, it passes. The
	real Cancellation of a payment-mode and of an invoice-mode invoice of
	100.00 saves, submits at minus its invoice and nets it to nothing; one
	given charge rows off the desk is still refused, by this app's check
	(the charges net to nothing, so Treasury's refusal of a partial note
	does not speak first). Run where treasury_management is installed."""
	if "treasury_management" not in frappe.get_installed_apps():
		check("withholding: not run here (treasury_management is not installed)", True)
		return
	from treasury_management import dimension
	from treasury_management.tests import smoke_stage3 as s3
	from treasury_management.tests import smoke_stage5 as s5

	def clear():
		s3._clear_caches()
		frappe.cache().delete_value("treasury_managed_main_banks")
		frappe.cache().delete_value(dimension.WHT_CACHE)

	frappe.db.savepoint("cq_wht")
	try:
		frappe.db.delete("Treasury Settings", {"company": s3._company()})
		clear()
		e = s5._env()
		clear()
		modes = {"PAYMENT": s5._category(e, "CQ PAYMENT", "PAYMENT"), "INVOICE": s5._category(e, "CQ INVOICE", "INVOICE")}
		s5._roles(e, *modes.values())
		for mode, category in modes.items():
			pi = frappe.get_doc("Purchase Invoice", s5._pi(e, 100, category).name)
			withheld = sum(flt(t.tax_amount) for t in pi.taxes)
			check(f"{mode}-mode withholding: the invoice of 100.00 posts {flt(pi.grand_total, 2)} with "
				f"{len(pi.taxes)} withholding row(s)", flt(pi.grand_total, 2) == (100 if mode == "PAYMENT" else 90)
				and len(pi.taxes) == (0 if mode == "PAYMENT" else 1), (pi.grand_total, withheld))

			def charges(c):
				# two that net to nothing: the note stays whole, so Treasury's own
				# check of a partial note does not speak, and this app's does
				for amount in (-5, 5):
					c.append("taxes", {"charge_type": "Actual", "account_head": e.expense, "description": "_CQ charge",
						"tax_amount": amount, "cost_center": e.cost_center, "category": "Total", "add_deduct_tax": "Add"})

			_moved(f"{mode}-mode withholding: a real draft given two charge rows off the desk that net to nothing", pi,
				charges, "taken back as it was posted", "rows where")
			ok, c = True, None
			try:
				c = _save_submit(_make("Purchase Invoice", pi.name))
			except frappe.ValidationError as exc:
				ok, c = False, str(exc)[:300]
				frappe.local.message_log = []
			check(f"{mode}-mode withholding: Create Cancellation's Cancellation saves and submits at minus its invoice, "
				"the same withholding rows, and nets the invoice to nothing", ok and flt(c.grand_total, 2)
				== -flt(pi.grand_total, 2) and len(c.taxes) == len(pi.taxes) and _gl(pi.name, c.name) == {},
				c if not ok else (c.grand_total, [(t.account_head, t.tax_amount) for t in c.taxes], _gl(pi.name, c.name)))
	finally:
		frappe.db.rollback(save_point="cq_wht")
		clear()


def _subcontracting_rows_in_place(env):
	"""R4-S3 on a Subcontracting Receipt, at save (an item core values: the
	kernels refuse a subcontracting receipt of a periodic-valuation item):
	its Cancellation, a copy, saves; a row's cost centre, warehouse or
	project, or the header's supplier warehouse, changed off the desk is
	refused."""
	r = _routing_env(env)
	scr = _subcontracting_receipt(env, r)
	if scr is None:
		return
	child = scr.items[0].doctype
	frappe.db.savepoint("cq_real")
	real = _make("Subcontracting Receipt", scr.name)
	check("subcontracting receipt: its real Cancellation saves, each row where its original row sits",
		[(x.cost_center, x.warehouse) for x in real.items] == [(x.cost_center, x.warehouse) for x in scr.items],
		[(x.cost_center, x.warehouse) for x in real.items])
	frappe.db.rollback(save_point="cq_real")
	_moved("subcontracting receipt: a row's cost centre changed off the desk", scr, _row_edit(cost_center=r.other),
		_label_of(child, "cost_center"))
	_moved("subcontracting receipt: a row's warehouse changed off the desk", scr, _row_edit(warehouse=r.wh2),
		_label_of(child, "warehouse"))
	if _pa():
		_moved("subcontracting receipt: C3, its project changed", scr, _row_edit(project_accounting=r.free),
			_label_of(child, "project_accounting"))
	_moved("subcontracting receipt: the header's supplier warehouse changed off the desk", scr,
		_head_edit(supplier_warehouse=r.wh2), "is not where", _label_of("Subcontracting Receipt", "supplier_warehouse"))


def _subcontracting_receipt(env, r):
	"""A Subcontracting Receipt of 2 of a finished good core values (FIFO),
	its raw material backflushed from the supplier's warehouse."""
	from erpnext.buying.doctype.purchase_order.purchase_order import make_subcontracting_order
	from erpnext.subcontracting.doctype.subcontracting_order.subcontracting_order import make_subcontracting_receipt

	group = frappe.get_all("Item Group", filters={"is_group": 0}, limit=1, pluck="name")[0]

	def item(code, **more):
		if not frappe.db.exists("Item", code):
			frappe.get_doc({"doctype": "Item", "item_code": code, "item_name": code, "item_group": group,
				"stock_uom": "Nos", "valuation_method": "FIFO", **more}).insert(ignore_permissions=True)
		return code

	rm = item("_CQ-SC-RM", is_stock_item=1)
	fg = item("_CQ-SC-FG", is_stock_item=1, is_sub_contracted_item=1)
	svc = item("_CQ-SC-SVC", is_stock_item=0)
	supplier_wh = _warehouse(env, "_CQ Supplier WH")
	_se(env.company, "Material Receipt", rm, 10, supplier_wh, basic_rate=5)
	# the second warehouse holds the raw material too, so core prices a
	# supplier's warehouse moved there and only the place check speaks
	_se(env.company, "Material Receipt", rm, 10, r.wh2, basic_rate=5)
	bom = frappe.db.get_value("BOM", {"item": fg, "is_active": 1, "is_default": 1, "docstatus": 1})
	if not bom:
		b = frappe.get_doc({"doctype": "BOM", "item": fg, "company": env.company, "quantity": 1, "is_active": 1,
			"is_default": 1, "rm_cost_as_per": "Valuation Rate", "items": [{"item_code": rm, "qty": 2}]})
		b.insert(ignore_permissions=True)
		b.submit()
		bom = b.name
	if not frappe.db.exists("Subcontracting BOM", {"finished_good": fg, "is_active": 1}):
		frappe.get_doc({"doctype": "Subcontracting BOM", "finished_good": fg, "finished_good_qty": 1, "finished_good_bom": bom,
			"service_item": svc, "service_item_qty": 1, "is_active": 1}).insert(ignore_permissions=True)
	po = frappe.get_doc({"doctype": "Purchase Order", "company": env.company, "supplier": "_SMK Supplier",
		"is_subcontracted": 1, "supplier_warehouse": supplier_wh, "schedule_date": nowdate(), "transaction_date": nowdate(),
		"items": [{"item_code": svc, "qty": 2, "rate": 10, "fg_item": fg, "fg_item_qty": 2, "warehouse": env.wh,
			"schedule_date": nowdate()}]})
	po.insert(ignore_permissions=True)
	po.submit()
	sco = make_subcontracting_order(po.name)
	sco.supplier_warehouse = supplier_wh
	for x in sco.items:
		x.warehouse = env.wh
	sco.insert(ignore_permissions=True)
	sco.submit()
	scr = make_subcontracting_receipt(sco.name)
	scr.posting_date, scr.set_posting_time = nowdate(), 1
	for x in scr.items:
		x.warehouse, x.cost_center = env.wh, r.main
		x.update(r.row)
	scr.insert(ignore_permissions=True)
	scr.submit()
	return scr


def _landed_cost_copy(env):
	"""A Landed Cost Voucher's Cancellation mirrors the original's events
	whatever its own rows say, so it is the original's exact copy: one with a
	charge's amount, a receipt row, an item's charge or cost centre changed
	off the desk, or a receipt added, is refused at save and posts nothing;
	the real one posts the mirror."""
	r = _routing_env(env)
	it = env.item("_CQ-MAP-LCV")
	pr = _map_pr(env, it, 10, 10)
	pr2 = _map_pr(env, it, 5, 10)
	freight = _expense_account(env.company, "_CQ Freight")
	lcv = frappe.get_doc({"doctype": "Landed Cost Voucher", "company": env.company, "posting_date": nowdate(),
		"distribute_charges_based_on": "Qty",
		"purchase_receipts": [{"receipt_document_type": "Purchase Receipt", "receipt_document": pr.name}],
		"taxes": [{"description": "freight", "expense_account": freight, "amount": 30}]})
	lcv.insert(ignore_permissions=True)
	lcv.submit()
	frappe.db.savepoint("cq_real")
	check("landed cost: its real Cancellation saves", bool(_make("Landed Cost Voucher", lcv.name).name))
	frappe.db.rollback(save_point="cq_real")
	half = frappe.copy_doc(lcv)
	half.is_cancellation = 1
	ok, msg = _refused(lambda: half.insert(ignore_permissions=True), "does not say both")
	check("landed cost: a voucher marked a Cancellation that names nothing is refused at save", ok, msg)

	def charge(c):
		c.taxes[0].amount = 20
	_moved("landed cost: a charge's amount changed off the desk", lcv, charge, "not a copy",
		_label_of("Landed Cost Taxes and Charges", "amount"))

	def item_charge(c):
		c.items[0].cost_center = r.other
	_moved("landed cost: an item row's cost centre changed off the desk", lcv, item_charge, "not a copy",
		_label_of("Landed Cost Item", "cost_center"))

	def receipt(c):
		c.append("purchase_receipts", {"receipt_document_type": "Purchase Receipt", "receipt_document": pr2.name})
		c.set("items", [])
	_moved("landed cost: a receipt added off the desk", lcv, receipt, "not a copy")
	c = _save_submit(_make("Landed Cost Voucher", lcv.name))
	check("landed cost: the real Cancellation posts the mirror, the pair netting to nothing",
		_net_by_centre(lcv.name, c.name) == {} and _posted(c.name) > 0, _net_by_centre(lcv.name, c.name))


def _cost_adjustment_copy(env):
	"""An Item Cost Adjustment's Cancellation, likewise: its amount, item or
	cost centre changed off the desk is refused at save; the real one posts
	the mirror."""
	from periodic_valuation.tests.smoke_item_cost_adjustment import PATH, StubSource, _account, source

	r = _routing_env(env)
	it = env.item("_CQ-MAP-ICA")
	_map_pr(env, it, 10, 10)
	account = _account(env.company)
	stub = StubSource(env.company, account, r.main)
	stub.add("K-CQ", it, 40.0, env.wh)
	with source(stub):
		line = next(x for x in frappe.get_attr(f"{PATH}.get_pending")(env.company)["lines"] if x["handover_key"] == "K-CQ")
		ica = frappe.get_doc({"doctype": "Item Cost Adjustment", "company": env.company, "posting_date": nowdate(),
			"items": [{**line, "basis_qty": 10}]})
		ica.insert(ignore_permissions=True)
		ica.submit()
		child = "Item Cost Adjustment Item"
		_moved("cost adjustment: a row's amount changed off the desk", ica, _row_edit(amount=10), "not a copy",
			_label_of(child, "amount"))
		_moved("cost adjustment: a row's cost centre changed off the desk", ica, _row_edit(cost_center=r.other),
			"not a copy", _label_of(child, "cost_center"))
		_moved("cost adjustment: a row's warehouse changed off the desk", ica, _row_edit(warehouse=r.wh2), "not a copy",
			_label_of(child, "warehouse"))
		c = _save_submit(_make("Item Cost Adjustment", ica.name))
		check("cost adjustment: the real Cancellation posts the mirror and releases the take",
			_net_by_centre(ica.name, c.name) == {} and stub.released == [ica.name], (_net_by_centre(ica.name, c.name),
				stub.released))


# ------------------------------------------------------- standard cost
def _std_setup():
	today = getdate(nowdate())
	cur = get_first_day(today)
	prev = add_months(cur, -1)
	pack.freeze_open_periods()
	pp = pack.make_period(prev.year, prev.month, "PREV_OPEN_UNSETTLED")
	pack.make_period(cur.year, cur.month, "OPEN")
	frappe.db.set_value("Periodic Standard Cost Settings", {"company": pack.COMPANY},
		"revaluation_posting_date", "First day of the period")
	return frappe._dict(today=today, cur=cur, prev=prev, pp=pp)


def _standard_cost():
	wh, _wh2 = pack.ensure_company()
	frappe.db.commit()
	a = _accounts()
	env = frappe._dict(wh=wh, a=a)
	for case in (_std_stock_entry_same_month, _std_issue_later_month, _std_issue_later_month_settled,
			_std_receipt_later_settled, _std_sr_then_whole, _std_thirds, _std_delivery, _std_receipt,
			_std_rejected_receipt, _std_un_return, _std_whole_unchanged, _std_old_whole_history,
			_std_transfer_parts, _std_ytd_parts, _std_cost_changed_parts, _std_costs_in_parts, _std_costs_stay_repack,
			_std_ties):
		_case(case, env)


def _accounts():
	from periodic_valuation.periodic_standard_cost.engine import get_std_setting

	a = pack.acct()
	return frappe._dict(stock=a.stock, cogs=frappe.get_cached_value("Company", pack.COMPANY, "default_expense_account"),
		cogs_adj=get_std_setting(pack.COMPANY, "cogs_adjustment_account"),
		reserve=get_std_setting(pack.COMPANY, "std_reval_reserve_account"),
		ppv=get_std_setting(pack.COMPANY, "ppv_account"))


def _std_item(code, p, sc=10, month=None):
	it = pack.std_item(code)
	month = month or p.prev
	pack.scv_release(it, month.year, month.month, sc)
	return it


def _std_stock_entry_same_month(env):
	p = _std_setup()
	it = _std_item("_CQ-STD-SE", p)
	pack.make_pr(it, env.wh, 10, 12, posting_date=str(p.cur))
	issue = _se(pack.COMPANY, "Material Issue", it, 4, env.wh, posting_date=add_days(p.cur, 1))
	expense = _expense_of(issue, env)
	c = _make("Stock Entry", issue.name)
	ok, msg = _refused(lambda: _set_qty(c, 6).save(ignore_permissions=True), "takes back at most what is left", issue.name)
	check("STD F3: a Cancellation row of 6 of an issue of 4 is refused at save, nothing posted",
		ok and _posted(c.name) == 0 and _bin(it, env.wh) == 6, msg)
	c.reload()
	_save_submit(_set_qty(c, 3))
	ev = [e for e in _ives(c.name) if e.std_trans == "Iss"]
	check("STD F4 same month: 3 of 4 back - the issue's event reversed by 3 (30), stock ledger +3 / +30",
		[(flt(e.qty_adj), flt(e.total_sc)) for e in ev] == [(3, 30)] and _sle(c.name) == [(3, 30)], (ev, _sle(c.name)))
	check("STD F4 same month: GL stock +30 / the issue's account -30",
		_gl(c.name) == {env.a.stock: 30, expense: -30}, _gl(c.name))
	row = pack.ipb(it, p.cur.year, p.cur.month)
	check("STD F4 same month: 1 stays issued - closing 9 at 90", (flt(row.closing_qty), flt(row.closing_value)) == (9, 90),
		row)
	c2 = _make("Stock Entry", issue.name)
	check("STD F4 same month: the next Cancellation offers 1", [flt(r.qty) for r in c2.items] == [1],
		[flt(r.qty) for r in c2.items])
	_save_submit(c2)
	check("STD F4 same month: the last 1 back, the issue nets to nothing",
		_sle(c2.name) == [(1, 10)] and _gl(issue.name, c.name, c2.name) == {}, _gl(issue.name, c.name, c2.name))
	ok, msg = _refused(lambda: _make("Stock Entry", issue.name), "nothing left to cancel")
	check("STD F4 same month: a third is refused", ok, msg)
	ok, msg = _refused(lambda: _hand_made(issue, 1).insert(ignore_permissions=True), "takes back at most what is left")
	check("STD F4 same month: a third typed by hand is refused at save", ok, msg)


def _std_issue_later_month(env, settle=False):
	p = _std_setup()
	it = _std_item("_CQ-STD-LATER" + ("-S" if settle else ""), p)
	pack.make_pr(it, env.wh, 10, 12, posting_date=str(add_days(p.prev, 2)))
	issue = _se(pack.COMPANY, "Material Issue", it, 4, env.wh, posting_date=add_days(p.prev, 4))
	label = "settled" if settle else "not settled"
	unit = 10
	if settle:
		from periodic_valuation.periodic_standard_cost.engine import StdEngine

		sett = StdEngine(pack.COMPANY, it).close_period(year=p.prev.year, month=p.prev.month, sc=10,
			source=("Inventory Period", p.pp))
		check("STD F4 later, settled: the issue's month settled - 20 of variance, 8 to the 4 issued",
			flt(sett.variance) == 20 and flt(sett.out_var) == 8, (sett.variance, sett.out_var))
		unit = 12
	c = _save_submit(_set_qty(_make("Stock Entry", issue.name), 3), posting_date=p.today)
	sr = [e for e in _ives(c.name) if e.std_trans == "SR - Future"]
	check(f"STD F4 later, {label}: 3 of 4 come back as SR - Future of 3 at {unit} a unit ({3 * unit})",
		[(flt(e.qty_adj), flt(e.total_ac)) for e in sr] == [(3, 3 * unit)] and _sle(c.name) == [(3, 30)],
		(sr, _sle(c.name)))
	row = pack.ipb(it, p.prev.year, p.prev.month)
	check(f"STD F4 later, {label}: the issue's month counts 3 reversed in a later period",
		flt(frappe.db.get_value("Inventory Period Balance", {"company": pack.COMPANY, "item_code": it,
			"period_year": p.prev.year, "period_month": p.prev.month}, "reversed_in_later_qty")) == 3, row)
	c2 = _make("Stock Entry", issue.name)
	check(f"STD F4 later, {label}: the next Cancellation offers 1", [flt(r.qty) for r in c2.items] == [1],
		[flt(r.qty) for r in c2.items])
	_save_submit(c2, posting_date=p.today)
	sr2 = [e for e in _ives(c2.name) if e.std_trans == "SR - Future"]
	check(f"STD F4 later, {label}: the last 1 as SR - Future of 1 ({unit})",
		[(flt(e.qty_adj), flt(e.total_ac)) for e in sr2] == [(1, unit)], sr2)
	expense = _expense_of(issue, env)
	net = _gl(issue.name, c.name, c2.name)
	consumed = flt(net.get(expense, 0) + net.get(env.a.cogs_adj, 0), 2)
	settled_share = flt(frappe.db.sql("""SELECT COALESCE(SUM(g.debit - g.credit), 0) FROM `tabGL Entry` g
		JOIN `tabInventory Valuation Event` e ON e.name = g.valuation_event_id WHERE e.item_code = %s
		AND e.source_doctype = 'Inventory Period' AND g.account = %s AND g.is_cancelled = 0""",
		(it, env.a.cogs_adj))[0][0], 2) if settle else 0
	check(f"STD F4 later, {label}: what the issue cost is all taken back (expense + COGS Adjustment net 0)",
		flt(consumed + settled_share, 2) == 0, (net, settled_share))
	ok, msg = _refused(lambda: _make("Stock Entry", issue.name), "nothing left to cancel")
	check(f"STD F4 later, {label}: a third is refused", ok, msg)


def _std_issue_later_month_settled(env):
	_std_issue_later_month(env, settle=True)


def _std_receipt_later_settled(env):
	"""A receipt of a settled month taken back in two parts in the next one
	posts what one whole Cancellation posts (exact reversal, the settled
	share's correction). A Stock Entry: a Purchase Receipt is taken back
	whole."""
	from periodic_valuation.periodic_standard_cost.engine import StdEngine

	def build():
		p = _std_setup()
		it = _std_item("_CQ-STD-RCPT", p)
		pack.make_pr(it, env.wh, 10, 10, posting_date=str(add_days(p.prev, 1)))
		rec = _se(pack.COMPANY, "Material Receipt", it, 10, env.wh, posting_date=add_days(p.prev, 2), basic_rate=12)
		_se(pack.COMPANY, "Material Issue", it, 4, env.wh, posting_date=add_days(p.prev, 4))
		StdEngine(pack.COMPANY, it).close_period(year=p.prev.year, month=p.prev.month, sc=10,
			source=("Inventory Period", p.pp))
		return it, rec

	def corrected(names):
		lc = [flt(e.total_ac) for n in names for e in _ives(n) if e.std_trans == "LC"]
		check("STD F4 receipt, later settled: the settled share is corrected in parts", len(lc) >= 1 and any(lc), lc)

	_parts_vs_whole("STD F4 receipt of a settled month, taken back in the next", build, (4, 6),
		when=getdate(nowdate()), after=corrected)


def _std_sr_then_whole(env):
	"""W11 review S-2: part of an issue came back as SR - Future; a
	Cancellation asking for the whole quantity is refused at save, and by
	the kernel itself when the save check is not run."""
	p = _std_setup()
	it = _std_item("_CQ-STD-S2", p)
	pack.make_pr(it, env.wh, 10, 10, posting_date=str(add_days(p.prev, 1)))
	issue = _se(pack.COMPANY, "Material Issue", it, 5, env.wh, posting_date=add_days(p.prev, 3))
	_save_submit(_set_qty(_make("Stock Entry", issue.name), 2), posting_date=p.today)
	ok, msg = _refused(lambda: _hand_made(issue, 5).insert(ignore_permissions=True), "takes back at most what is left",
		"<strong>3</strong>")
	check("STD S-2: 5 of an issue of 5 after 2 came back is refused at save - 3 left", ok, msg)
	from periodic_valuation.periodic_moving_average import cancellation as canc

	check_was = canc.validate_cancellation_quantities
	canc.validate_cancellation_quantities = lambda doc, method=None: None
	try:
		frappe.clear_cache(doctype="Stock Entry")
		c = _hand_made(issue, 5)
		c.insert(ignore_permissions=True)
		ok, msg = _refused(lambda: c.submit(), "left to take back")
	finally:
		canc.validate_cancellation_quantities = check_was
	check("STD S-2: with the save check off, the kernel refuses it itself - nothing more posts",
		ok and _bin(it, env.wh) == 7, (msg, _bin(it, env.wh)))


def _std_thirds(env):
	p = _std_setup()
	it = _std_item("_CQ-STD-THIRDS", p, sc=3.333333, month=p.cur)
	pack.make_pr(it, env.wh, 6, 3.5, posting_date=str(p.cur))
	issue = _se(pack.COMPANY, "Material Issue", it, 3, env.wh, posting_date=add_days(p.cur, 1))
	whole = -_gl(issue.name)[env.a.stock]
	parts = [_save_submit(_set_qty(_make("Stock Entry", issue.name), 1)).name for _n in range(3)]
	legs = [_gl(n).get(env.a.stock, 0) for n in parts]
	sc = [flt(e.total_sc) for n in parts for e in _ives(n) if e.std_trans == "Iss"]
	sles = [_sle(n)[0][1] for n in parts]
	check(f"STD thirds: three thirds of {whole} add up to it on GL, on the events and in the stock ledger ({legs})",
		whole == 10 and flt(sum(legs), 2) == whole and sorted(legs) == [3.33, 3.33, 3.34] and legs == sc == sles,
		(legs, sc, sles))
	check("STD thirds: the issue and its three Cancellations net to nothing in GL and stock ledger",
		_gl(issue.name, *parts) == {} and flt(sum(v for n in (issue.name, *parts) for _q, v in _sle(n)), 2) == 0,
		_gl(issue.name, *parts))


def _std_delivery(env):
	p = _std_setup()
	it = _std_item("_CQ-STD-DN", p)
	pack.make_pr(it, env.wh, 20, 10, posting_date=str(p.cur))
	dn = pack.make_dn(it, env.wh, 4, posting_date=str(add_days(p.cur, 1)))
	c = _make("Delivery Note", dn.name)
	ok, msg = _refused(lambda: _set_qty(c, 6).save(ignore_permissions=True))
	check("STD F3 DN: a Cancellation of 6 of a delivery of 4 is refused at save, nothing posted",
		ok and _posted(c.name) == 0, msg)
	c.reload()
	ok, msg = _refused(lambda: _set_qty(c, 3).save(ignore_permissions=True), "taken back whole", "Sales Return")
	check("STD DN: 3 of 4 is refused at save - a delivery is taken back whole", ok, msg)
	c.reload()
	_save_submit(c)
	check("STD DN: the whole 4 back, the delivery nets to nothing", _sle(c.name) == [(4, 40)]
		and _gl(dn.name, c.name) == {}, (_sle(c.name), _gl(dn.name, c.name)))


def _std_receipt(env):
	p = _std_setup()
	it = _std_item("_CQ-STD-PR", p)
	pack.make_pr(it, env.wh, 10, 10, posting_date=str(p.cur))
	pr = pack.make_pr(it, env.wh, 4, 12, posting_date=str(add_days(p.cur, 1)))
	c = _make("Purchase Receipt", pr.name)
	ok, msg = _refused(lambda: _set_qty(c, 6).save(ignore_permissions=True))
	check("STD F3 PR: a Cancellation of 6 of a receipt of 4 is refused at save, nothing posted",
		ok and _posted(c.name) == 0, msg)
	c.reload()
	ok, msg = _refused(lambda: _set_qty(c, 3).save(ignore_permissions=True), "taken back whole", "Purchase Return")
	check("STD PR: 3 of 4 is refused at save - a receipt is taken back whole", ok, msg)
	c.reload()
	_save_submit(c)
	check("STD PR: the whole 4 out at the standard, the receipt nets to nothing",
		_sle(c.name) == [(-4, -40)] and _gl(pr.name, c.name) == {}, _gl(pr.name, c.name))


def _std_rejected_receipt(env):
	"""W11 review S-8 (D-125's open item stays open): a standard cost receipt
	with a rejected quantity posts two events for one row; its Cancellation
	is refused at save in words that say so, not as "2 of its 8 left"."""
	p = _std_setup()
	it = _std_item("_CQ-STD-REJ", p)
	_wh, wh2 = pack.ensure_company()
	pr = frappe.get_doc({"doctype": "Purchase Receipt", "company": pack.COMPANY, "supplier": pack.SUPPLIER,
		"posting_date": str(p.cur), "set_posting_time": 1,
		"items": [{"item_code": it, "qty": 8, "received_qty": 10, "rejected_qty": 2, "rate": 10, "warehouse": env.wh,
			"rejected_warehouse": wh2}]})
	pr.insert(ignore_permissions=True)
	pr.submit()
	ok, msg = _refused(lambda: _make("Purchase Receipt", pr.name), "rejected", "return the goods to the supplier")
	check("STD S-8: the Cancellation of a receipt with a rejected quantity is refused, in words that say why", ok, msg)


def _std_un_return(env):
	p = _std_setup()
	it = _std_item("_CQ-STD-UNRET", p)
	pack.make_pr(it, env.wh, 20, 10, posting_date=str(p.cur))
	dn = pack.make_dn(it, env.wh, 6, posting_date=str(add_days(p.cur, 1)))
	ret = _return_of("Delivery Note", dn, 4, posting_date=add_days(p.cur, 2))
	c = _make("Delivery Note", ret.name)
	ok, msg = _refused(lambda: _set_qty(c, 6).save(ignore_permissions=True), "takes back at most what is left", ret.name)
	check("STD F3 un-return: the Cancellation of a return of 4 edited to 6 is refused at save, nothing posted",
		ok and _posted(c.name) == 0, msg)
	c.reload()
	ok, msg = _refused(lambda: _set_qty(c, 1).save(ignore_permissions=True), "a return is taken back whole")
	check("STD un-return: 1 of a return of 4 is refused at save - a return is taken back whole", ok, msg)


def _std_costs_in_parts(env):
	def items():
		p = _std_setup()
		return _std_item("_CQ-STD-COST-A", p, sc=11), _std_item("_CQ-STD-COST-B", p, sc=9)

	_costs_in_parts("STD costs in parts", pack.COMPANY, env.wh, items)


def _std_costs_stay_repack(env):
	"""Standard cost: a Repack of no order, 6 of raw (standard 10) into 3 of
	product (standard 40) with 50.00 of freight - the product's actual cost
	110.00 against 120.00 at standard. 2 of raw and 1 of product taken back
	leave what a Repack of 4 into 2 with 33.33 leaves, the price variance
	with it; 1 of raw and 1 of product take the product's actual cost at its
	own 36.67 and a third of its variance, not the 26.67 core prices its row
	at from the one raw row."""
	def history(raw_qty, fin_qty, freight, plan=None):
		p = _std_setup()
		raw, fin = _std_item("_CQ-STD-RAW", p, sc=10), _std_item("_CQ-STD-FIN", p, sc=40)
		pack.make_pr(raw, env.wh, 20, 10)
		rep = _repack(pack.COMPANY, env.wh, raw, fin, raw_qty, fin_qty, freight)
		return [rep.name] + ([_part(rep, plan).name] if plan else []), [raw, fin]

	_against_control("STD Repack with freight, 2 of 6 and 1 of 3 taken back",
		lambda: history(4, 2, 33.33), lambda: history(6, 3, 50, {1: 2, 2: 1}))
	(rep_name, part_name), (raw, fin) = history(6, 3, 50, {1: 1, 2: 1})

	def received(voucher):
		return [e for e in _ives(voucher) if frappe.db.get_value("Inventory Valuation Event", e.name, "item_code") == fin]

	orig = received(rep_name)
	got = received(part_name)
	want = [-flt(flt(e.total_ac) / 3, 2) for e in orig]
	check(f"STD Repack with freight, 1 of raw and 1 of product: the product's actual cost goes at a third of its own "
		f"({[flt(e.total_ac) for e in got]} for {want})", [flt(e.total_ac) for e in got] == want,
		([flt(e.total_ac) for e in got], want))
	stock = _accounts_of_stock(pack.COMPANY)
	g = _gl(part_name)
	check(f"STD Repack with freight, 1 of raw and 1 of product: the part balances, stock at standard ({g})",
		not flt(sum(g.values()), 2) and flt(sum(v for a, v in g.items() if a in stock), 2) == -30.0, g)


@contextlib.contextmanager
def _rounding(method):
	"""Every amount rounded by `method` (System Settings > Rounding Method)
	for the length of the block."""
	frappe.get_system_settings("rounding_method")
	held = frappe.local.system_settings
	frappe.local.system_settings = frappe._dict(held.as_dict() if hasattr(held, "as_dict") else dict(held or {}),
		rounding_method=method)
	try:
		yield
	finally:
		frappe.local.system_settings = held


ROUNDINGS = ("Banker's Rounding (legacy)", "Banker's Rounding", "Commercial Rounding")


def _std_ties(env):
	"""R275 / R276: parts at a half-cent tie end where the whole ends, under
	every rounding method a site can have - an issue of 7 of this month whose
	standard changed today from 10 to 10.335 (72.345), taken back 1 + 2 + 4;
	the same receipt under a legacy release switch to 10.335 (1 + 2 + 4, 3 +
	4) and 10.337; a fractional quantity, 2.5 x 10.33 (25.825), 1 + 1.5."""
	from periodic_valuation.tests import verify_std_legacy_release_switch as legacy

	today = getdate(nowdate())
	early = add_days(get_first_day(today), 1)

	def changed_today(cost, qty=7, uom="Nos"):
		def build():
			p = _std_setup()
			it = _std_item(f"_CQ-STD-TIE-{uom}", p, sc=10) if uom == "Nos" else _std_kg_item(p)
			pack.make_pr(it, env.wh, 30, 10, posting_date=str(add_days(p.prev, 1)))
			issue = _se(pack.COMPANY, "Material Issue", it, qty, env.wh, posting_date=add_days(p.cur, 1))
			pack.scv_release(it, p.cur.year, p.cur.month, cost)
			return it, issue
		return build

	def switched(cost):
		def build():
			p = _std_setup()
			it = pack.std_item("_CQ-STD-SWITCH")
			legacy._cost_as_before(it, p.prev, 10)
			pack.make_pr(it, env.wh, 30, 10, posting_date=str(early))
			rec = _se(pack.COMPANY, "Material Receipt", it, 7, env.wh, posting_date=early, basic_rate=10)
			legacy._switched(it, cost, today)
			return it, rec
		return build

	for method in ROUNDINGS:
		with _rounding(method):
			_parts_vs_whole(f"STD tie ({method}): an issue of 7, its standard changed today to 10.335",
				changed_today(10.335), (1, 2, 4), when=today)
			_parts_vs_whole(f"STD tie ({method}): an issue of 2.5, its standard changed today to 10.33",
				changed_today(10.33, qty=2.5, uom="Kg"), (1, 1.5), when=today)
			_parts_vs_whole(f"STD tie ({method}): a receipt of 7 under a release switch to 10.335",
				switched(10.335), (1, 2, 4), when=today)
	_parts_vs_whole("STD release switch to 10.335, 3 + 4", switched(10.335), (3, 4), when=today)
	_parts_vs_whole("STD release switch to 10.337, 1 + 2 + 4", switched(10.337), (1, 2, 4), when=today)


def _std_kg_item(p):
	code = "_CQ-STD-TIE-KG"
	if not frappe.db.exists("UOM", "_CQ Kg"):
		frappe.get_doc({"doctype": "UOM", "uom_name": "_CQ Kg", "must_be_whole_number": 0}).insert(ignore_permissions=True)
	if not frappe.db.exists("Item", code):
		frappe.get_doc({"doctype": "Item", "item_code": code, "item_name": code,
			"item_group": frappe.get_all("Item Group", filters={"is_group": 0}, limit=1, pluck="name")[0],
			"stock_uom": "_CQ Kg", "is_stock_item": 1, "valuation_method": "Periodic Standard Cost",
			"settlement_view": "MTD"}).insert(ignore_permissions=True)
	pack.scv_release(code, p.prev.year, p.prev.month, 10)
	return code


def _std_transfer_parts(env):
	"""S-7: a company-scope standard cost transfer taken back 2 + 1."""
	def build():
		p = _std_setup()
		it = _std_item("_CQ-STD-TRF", p)
		_wh, wh2 = pack.ensure_company()
		pack.make_pr(it, env.wh, 10, 12, posting_date=str(p.cur))
		t = frappe.get_doc({"doctype": "Stock Entry", "company": pack.COMPANY, "stock_entry_type": "Material Transfer",
			"posting_date": nowdate(), "set_posting_time": 1,
			"items": [{"item_code": it, "qty": 3, "s_warehouse": env.wh, "t_warehouse": wh2}]})
		t.insert(ignore_permissions=True)
		t.submit()
		return it, t

	_parts_vs_whole("STD company-scope transfer", build, (2, 1))


def _std_ytd_parts(env):
	"""S-7: a year-to-date item's issue of a settled month, taken back 2 + 3
	in the next (the same fiscal year: an exact reversal)."""
	from periodic_valuation.periodic_standard_cost.engine import StdEngine
	from periodic_valuation.tests.clock import steady

	def build():
		p = _std_setup()
		it = pack.std_item("_CQ-STD-YTD", view="YTD")
		pack.scv_release(it, p.prev.year, p.prev.month, 10)
		pack.make_pr(it, env.wh, 10, 12, posting_date=str(add_days(p.prev, 1)))
		issue = _se(pack.COMPANY, "Material Issue", it, 5, env.wh, posting_date=add_days(p.prev, 3))
		StdEngine(pack.COMPANY, it).close_period(year=p.prev.year, month=p.prev.month, sc=10,
			source=("Inventory Period", p.pp))
		return it, issue

	# in January the previous month is in the prior fiscal year: the case runs
	# on the last day of a month whose previous month is in the same year
	with steady(same_year=True):
		_parts_vs_whole("STD year-to-date issue of a settled month", build, (2, 3), when=getdate(nowdate()))


def _std_cost_changed_parts(env):
	"""S-7: an issue and a receipt of the previous open month taken back in
	parts after its standard changed - today (a new standard for this month)
	and backdated (a new standard for its own month)."""
	def change(it, p, backdated):
		if backdated:
			frappe.get_doc({"doctype": "Item Standard Cost Version", "company": pack.COMPANY, "item_code": it,
				"valid_from_year": p.prev.year, "valid_from_month": p.prev.month, "standard_cost": 11,
				"source_type": "MANUAL_OVERRIDE"}).insert(ignore_permissions=True).release()
		else:
			pack.scv_release(it, p.cur.year, p.cur.month, 12)

	for backdated in (False, True):
		when = "backdated" if backdated else "today"

		def issue_build():
			p = _std_setup()
			it = _std_item("_CQ-STD-CHG-I", p)
			pack.make_pr(it, env.wh, 10, 12, posting_date=str(add_days(p.prev, 1)))
			issue = _se(pack.COMPANY, "Material Issue", it, 6, env.wh, posting_date=add_days(p.prev, 3))
			change(it, p, backdated)
			return it, issue

		def receipt_build():
			p = _std_setup()
			it = _std_item("_CQ-STD-CHG-R", p)
			rec = _se(pack.COMPANY, "Material Receipt", it, 7, env.wh, posting_date=add_days(p.prev, 2), basic_rate=13)
			change(it, p, backdated)
			return it, rec

		_parts_vs_whole(f"STD issue of the previous month, its cost changed {when}", issue_build, (1, 2, 3),
			when=getdate(nowdate()))
		_parts_vs_whole(f"STD receipt of the previous month, its cost changed {when}", receipt_build, (3, 4),
			when=getdate(nowdate()))


def _std_whole_unchanged(env):
	"""A whole Cancellation of a standard cost issue posts the exact reversal
	it always did."""
	p = _std_setup()
	it = _std_item("_CQ-STD-WHOLE", p)
	pack.make_pr(it, env.wh, 10, 12, posting_date=str(p.cur))
	issue = _se(pack.COMPANY, "Material Issue", it, 4, env.wh, posting_date=add_days(p.cur, 1))
	c = _save_submit(_make("Stock Entry", issue.name))
	ev = [(e.std_trans, flt(e.qty_adj), flt(e.total_sc), flt(e.total_ac), e.reversal_of) for e in _ives(c.name)]
	check("STD whole: Iss mirrored whole - qty +4, 40 at the standard, reversal of the issue's event",
		ev == [("Iss", 4, 40, 0, _ives(issue.name)[0].name)], ev)
	check("STD whole: stock ledger +4 / +40, the issue nets to nothing",
		_sle(c.name) == [(4, 40)] and _gl(issue.name, c.name) == {}, (_sle(c.name), _gl(issue.name, c.name)))
	ok, msg = _refused(lambda: _make("Stock Entry", issue.name))
	check("STD whole: a second Cancellation is refused", ok, msg)


def _std_old_whole_history(env):
	"""Before this fix a standard cost Cancellation reversed the whole issue
	whatever its row said (W11 F4): a row of 3 that took back 4. Nothing is
	left of that issue."""
	p = _std_setup()
	it = _std_item("_CQ-STD-OLD", p)
	pack.make_pr(it, env.wh, 10, 12, posting_date=str(p.cur))
	issue = _se(pack.COMPANY, "Material Issue", it, 4, env.wh, posting_date=add_days(p.cur, 1))
	c = _save_submit(_make("Stock Entry", issue.name))
	frappe.db.set_value("Stock Entry Detail", c.items[0].name, {"qty": 3, "transfer_qty": 3}, update_modified=False)
	check("STD old history: nothing left to offer", not can_take_back("Stock Entry", issue.name))
	ok, msg = _refused(lambda: _hand_made(issue, 1).insert(ignore_permissions=True), "takes back at most what is left",
		"<strong>0</strong>")
	check("STD old history: a further Cancellation of 1 is refused at save - 0 of 4 left", ok, msg)


# ------------------------------------------------ DR-74 at the unrounded cost
def _previous_period_returns():
	wh, _wh2 = pack.ensure_company()
	frappe.db.commit()
	env = frappe._dict(wh=wh, a=_accounts())
	for case in (_a46_issue, _a46_sale_settled_first, _a46_sale_settled_after, _a46_return_taken_back_in_part,
			_a46_issue_in_thirds, _a46_returns_in_thirds, _a46_return_before_the_fix, _bridged_returns_backdated,
			_bridged_returns_release_switch):
		_case(case, env)


def _a46_month(env, code, sale=False):
	"""Standard 120; 5 bought at 125 and 4 at 132.50 (1,155 for 9); 5 out of
	stock in the month - issues of 3 and 2, or a delivery of 5."""
	p = _std_setup()
	it = _std_item(code, p, sc=120)
	pack.make_pr(it, env.wh, 5, 125, posting_date=str(add_days(p.prev, 1)))
	pack.make_pr(it, env.wh, 4, 132.5, posting_date=str(add_days(p.prev, 2)))
	if sale:
		out = [pack.make_dn(it, env.wh, 5, posting_date=str(add_days(p.prev, 4)))]
	else:
		out = [_se(pack.COMPANY, "Material Issue", it, q, env.wh, posting_date=add_days(p.prev, 4 + n))
			for n, q in enumerate((3, 2))]
	return p, it, out


def _settle(it, p):
	from periodic_valuation.periodic_standard_cost.engine import StdEngine

	return StdEngine(pack.COMPANY, it).close_period(year=p.prev.year, month=p.prev.month, sc=120,
		source=("Inventory Period", p.pp))


def _consumed(it):
	"""What the item's movements left on the expense accounts (issue
	accounts, COGS Adjustment): its consumption at actual cost."""
	return flt(frappe.db.sql("""SELECT COALESCE(SUM(g.debit - g.credit), 0) FROM `tabGL Entry` g
		JOIN `tabInventory Valuation Event` e ON e.name = g.valuation_event_id
		JOIN `tabAccount` a ON a.name = g.account
		WHERE e.item_code = %s AND g.is_cancelled = 0 AND a.root_type = 'Expense'
			AND a.name != %s""", (it, _accounts().ppv))[0][0], 2)


def _a46_issue(env):
	p, it, (_three, two) = _a46_month(env, "_CQ-A46-ISSUE")
	sett = _settle(it, p)
	check("A46 issue: the month settles 1,155 for 9 - 75 of variance, 41.67 to the 5 issued",
		flt(sett.total_ac) == 1155 and flt(sett.variance) == 75 and flt(sett.out_var) == 41.67,
		(sett.total_ac, sett.variance, sett.out_var))
	check("A46 issue: 641.67 consumed in the month", _consumed(it) == 641.67, _consumed(it))
	c = _save_submit(_make("Stock Entry", two.name), posting_date=p.today)
	sr = [e for e in _ives(c.name) if e.std_trans == "SR - Future"]
	check("A46 issue: the Cancellation of the issue of 2 recovers 2 x 128.3333 = 256.67 (SR - Future)",
		len(sr) == 1 and flt(sr[0].total_ac) == 256.67 and abs(flt(sr[0].actual_cost) - 128.334) < 1e-6, sr)
	a = env.a
	check("A46 issue: GL stock +240 / issue account -240 / COGS Adjustment -16.67 / Reserve +16.67",
		_gl(c.name) == {a.stock: 240, _expense_of(two, env): -240, a.cogs_adj: -16.67, a.reserve: 16.67},
		_gl(c.name))
	check("A46 issue: 3 x 128.3333 = 385.00 stays consumed", _consumed(it) == 385, _consumed(it))


def _a46_sale(env, code, settle_first):
	from periodic_valuation.periodic_standard_cost.engine import StdEngine

	p, it, (dn,) = _a46_month(env, code, sale=True)
	if settle_first:
		_settle(it, p)
	r2_ = _return_of("Delivery Note", dn, 2, posting_date=p.today)
	r1 = _return_of("Delivery Note", dn, 1, posting_date=p.today)
	u = _save_submit(_make("Delivery Note", r1.name), posting_date=p.today)
	if not settle_first:
		_settle(it, p)
	when = "settled first" if settle_first else "settled after (Rev Fut-Re)"
	sr = sum(flt(e.total_ac) for n in (r2_.name, r1.name, u.name) for e in _ives(n)
		if e.std_trans in ("SR - Future", "Rev Fut-Re"))
	check(f"A46 sale, {when}: +2, +1 and the Cancellation of the 1 recover 256.67", flt(sr, 2) == 256.67, sr)
	check(f"A46 sale, {when}: 385.00 stays consumed", _consumed(it) == 385, _consumed(it))
	return StdEngine


def _a46_sale_settled_first(env):
	_a46_sale(env, "_CQ-A46-SALE1", True)


def _a46_sale_settled_after(env):
	_a46_sale(env, "_CQ-A46-SALE2", False)


def _a46_return_taken_back_in_part(env):
	"""A return of 3 cannot be taken back in part (a return is taken back
	whole); taken back whole, its SR - Future goes and the month settles on
	the 5 delivered: 641.67 consumed."""
	p, it, (dn,) = _a46_month(env, "_CQ-A46-PART", sale=True)
	ret = _return_of("Delivery Note", dn, 3, posting_date=p.today)
	u = _make("Delivery Note", ret.name)
	ok, msg = _refused(lambda: _set_qty(u, 1).save(ignore_permissions=True), "a return is taken back whole")
	check("A46 part: 1 of a return of 3 is refused at save - a return is taken back whole", ok, msg)
	u.reload()
	_save_submit(u, posting_date=p.today)
	_settle(it, p)
	fut = [flt(e.total_ac) for e in _ives(ret.name) if e.std_trans == "Rev Fut-Re"]
	check("A46 part: the return taken back whole brings no Rev Fut-Re, 641.67 stays consumed",
		fut == [] and _consumed(it) == 641.67, (fut, _consumed(it)))


def _a46_issue_in_thirds(env):
	"""R278: the issue of 3 at 128.334 a unit (not a whole cent), its month
	settled, taken back next month in three parts of 1, posts what the issue
	taken back whole posts - 385.00, not 3 x 128.33 = 384.99 - and 256.67
	stays consumed."""
	today = getdate(nowdate())

	def build():
		p, it, (three, _two) = _a46_month(env, "_CQ-A46-THIRDS")
		_settle(it, p)
		return it, three

	def after(names):
		sr = [flt(e.total_ac) for n in names for e in _ives(n) if e.std_trans == "SR - Future"]
		check(f"A46 thirds: the parts come back at 128.33, 128.34 and 128.33 ({sr})", sr == [128.33, 128.34, 128.33], sr)
		check("A46 thirds: 256.67 stays consumed", _consumed(it_of(names)) == 256.67, _consumed(it_of(names)))

	def it_of(names):
		return frappe.db.get_value("Stock Entry Detail", {"parent": names[0]}, "item_code")

	_parts_vs_whole("A46 issue of 3 at 128.334, in thirds", build, (1, 1, 1), when=today, after=after)


def _a46_returns_in_thirds(env):
	"""R3-S7: plain returns of part of a delivery of the settled month are
	priced on the quantity returned so far too: three Sales Returns of 1 of
	the delivery of 5 at 128.334 a unit come back at 128.33, 128.34 and
	128.33 - 385.00, one return of 3's figure, not 3 x 128.33 - and 256.67
	stays consumed."""
	p, it, (dn,) = _a46_month(env, "_CQ-A46-RET3", sale=True)
	_settle(it, p)
	rets = [_return_of("Delivery Note", dn, 1, posting_date=p.today) for _n in range(3)]
	sr = [flt(e.total_ac) for r in rets for e in _ives(r.name) if e.std_trans == "SR - Future"]
	check(f"A46 returns 1 + 1 + 1: they come back at 128.33, 128.34 and 128.33 ({sr})", sr == [128.33, 128.34, 128.33], sr)
	check("A46 returns 1 + 1 + 1: 256.67 stays consumed", _consumed(it) == 256.67, _consumed(it))


def _bridges(it, trans, returns):
	"""The bridges the returns posted (a release's own revaluation of the
	stock on hand is no return's)."""
	return [flt(e.total_sc) for e in frappe.get_all("Inventory Valuation Event", filters={"item_code": it,
		"std_trans": trans, "is_cancelled": 0, "source_docname": ("in", [r.name for r in returns])},
		fields=["total_sc"], order_by="creation asc")]


def _returns_against_one(label, build, trans, want_parts, want_whole):
	"""R307: an SR - Future's bridge, at a standard change that is no whole
	cent, is priced on the quantity returned so far like the SR - Future
	itself: three plain returns of 1 bridge what one return of 3 bridges,
	not three times the bridge of 1. `build()` -> (item, delivery, the
	returns' date); each run is rolled back."""
	frappe.db.savepoint("cq_bridge")
	it, dn, on = build()
	whole = _bridges(it, trans, [_return_of("Delivery Note", dn, 3, posting_date=on)])
	frappe.db.rollback(save_point="cq_bridge")
	it, dn, on = build()
	rets = [_return_of("Delivery Note", dn, 1, posting_date=on) for _n in range(3)]
	parts = _bridges(it, trans, rets)
	sr = [e.std_trans for r in rets for e in _ives(r.name) if e.std_trans == "SR - Future"]
	frappe.db.rollback(save_point="cq_bridge")
	check(f"{label}: each return of 1 posts SR - Future", sr == ["SR - Future"] * 3, sr)
	check(f"{label}: one return of 3 bridges {want_whole}", whole == [want_whole], whole)
	check(f"{label}: 1 + 1 + 1 bridge {' + '.join(map(str, want_parts))} = {want_whole}, as one return of 3 "
		f"(not 3 x {want_parts[0]})", parts == want_parts and flt(sum(parts), 2) == want_whole, parts)


def _bridged_returns_backdated(env):
	"""R307, the backdate bridge (Return - Rev): a delivery of 3 two months
	back at 120; the previous month's standard 150, this month's 150.334 (a
	change of 0.334 a unit); returns of 1 dated in the previous open month
	post SR - Future there and are bridged into this month at 0.33, 0.34,
	0.33 - 1.00, one return of 3's bridge - where 3 x 0.33 = 0.99."""
	def build():
		p = _std_setup()
		before = add_months(p.prev, -1)
		pack.freeze_open_periods()
		pack.make_period(before.year, before.month, "OPEN")
		it = pack.std_item("_CQ-R307-BD")
		pack.scv_release(it, before.year, before.month, 120)
		pack.make_pr(it, env.wh, 10, 120, posting_date=str(before))
		dn = pack.make_dn(it, env.wh, 3, posting_date=str(add_days(before, 4)))
		pack.open_month_after(before)
		pack.scv_release(it, p.prev.year, p.prev.month, 150)
		pack.open_month_after(p.prev)
		pack.scv_release(it, p.cur.year, p.cur.month, 150.334)
		return it, dn, add_days(p.prev, 9)

	_returns_against_one("R307 backdated SR - Future bridged at 0.334", build, "Return - Rev", [0.33, 0.34, 0.33], 1.0)


def _bridged_returns_release_switch(env):
	"""R307, the release-switch bridge (Rev Rel): a delivery of 3 last month
	at 10; this month's cost switched today on its release to 10.334 (a
	legacy version, DR-50); returns of 1 dated earlier this month post
	SR - Future at 10 and are bridged to today's cost at 0.33, 0.34, 0.33 -
	1.00, one return of 3's bridge."""
	from periodic_valuation.tests import verify_std_legacy_release_switch as legacy

	today = getdate(nowdate())
	if today.day < 3:
		print("SKIP R307 release switch: no earlier day in this month to date the returns before the switch")
		return

	def build():
		p = _std_setup()
		it = pack.std_item("_CQ-R307-REL")
		legacy._cost_as_before(it, p.prev, 10)
		pack.make_pr(it, env.wh, 10, 10, posting_date=str(add_days(p.prev, 1)))
		dn = pack.make_dn(it, env.wh, 3, posting_date=str(add_days(p.prev, 4)))
		legacy._switched(it, 10.334, today)
		return it, dn, add_days(p.cur, 1)

	_returns_against_one("R307 SR - Future under a release switch to 10.334", build, "Rev Rel", [0.33, 0.34, 0.33],
		1.0)


def _a46_return_before_the_fix(env):
	"""R289: a return posted before the fix, at a unit cost rounded to the
	cent (2 x 128.33 = 256.66), gets one Rev Fut-Re of the difference at its
	next sync, and nothing at the one after."""
	from periodic_valuation.periodic_standard_cost.previous_period_returns import sync_scope

	p, it, (dn,) = _a46_month(env, "_CQ-A46-OLD", sale=True)
	_settle(it, p)
	ret = _return_of("Delivery Note", dn, 2, posting_date=p.today)
	sr = next(e for e in _ives(ret.name) if e.std_trans == "SR - Future")
	frappe.db.set_value("Inventory Valuation Event", sr.name, {"total_ac": 256.66, "actual_cost": 128.33},
		update_modified=False)
	sync_scope(pack.COMPANY, it)
	first = [flt(e.total_ac) for e in _ives(ret.name) if e.std_trans == "Rev Fut-Re"]
	sync_scope(pack.COMPANY, it)
	second = [flt(e.total_ac) for e in _ives(ret.name) if e.std_trans == "Rev Fut-Re"]
	check("A46 old return: its next sync brings it to 256.67 with one Rev Fut-Re of 0.01, the one after posts nothing",
		first == [0.01] and second == [0.01], (first, second))
