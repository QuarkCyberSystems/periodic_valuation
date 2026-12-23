"""What a Cancellation takes back (W11 F2, F3, F4; D-123 amendment; DR-74). Run:
env/bin/python run_suite.py <site> periodic_valuation.tests.verify_cancellation_quantities.run

F3  a Cancellation row takes back at most what of its original row is still
    unreversed, refused at save (before anything posts) with the row, the
    original and what is left named - moving average and standard cost, for
    a Stock Entry, a Delivery Note, a Purchase Receipt and the Cancellation
    of a return. What is left is read from the events the earlier
    Cancellations posted: the UAT history of MAT-STE-2026-00023 (row 300 of
    an issue of 500, its value reversed in full) leaves nothing, and a
    standard cost Cancellation that reversed the whole issue while its row
    says 3 leaves nothing.
F4  a standard cost Cancellation takes back its row's quantity: 3 of an
    issue of 4 in the issue's month, in a later month (settled and not), a
    second Cancellation takes the last 1, a third is refused; a receipt taken
    back in two parts in a later settled month posts what one whole
    Cancellation posts. Parts are rounded so they add up (three thirds).
    A moving average Cancellation in part keeps quantity, value, stock ledger
    and GL in step (the shape of MAT-STE-2026-00023 cannot be made again).
F2  DR-74 recovers at the issue's unrounded cost (handoff A46): 1,155 / 9 =
    128.3333 a unit, 2 of 5 returned recover 256.67 and 385.00 stays - by a
    Cancellation of the issue of 2, and by a sale returned +2, +1 and -1,
    settled before the returns or after them (Rev Fut-Re), with a return
    taken back in part.
A whole Cancellation posts what it always posted (its figures are checked
here; the existing cancellation suites hold the rest).

Every case rolls back to its own savepoint; run on a throwaway site.
"""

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
	_case(_map_transfer_parts, env)
	_case(_map_delivery, env)
	_case(_map_receipt, env)
	_case(_map_un_return, env)
	_case(_map_uat_history, env)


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
	check(f"MAP thirds: three thirds of {whole} add up to it on GL and on the events",
		flt(sum(legs), 2) == whole and flt(sum(events), 2) == whole
		and all(abs(x - whole / 3) < 0.01 for x in legs) and legs == events, (whole, legs, events))
	check("MAP thirds: the issue and its three Cancellations net to nothing", _gl(issue.name, *parts) == {},
		_gl(issue.name, *parts))


def _map_two_rows(env):
	"""Rows pair by what they take back, not by position: a Cancellation
	that left out the first of two rows of one item takes back the second,
	and the next one the first."""
	it = env.item("_CQ-MAP-ROWS")
	_map_pr(env, it, 20, 10)
	issue = frappe.get_doc({"doctype": "Stock Entry", "company": env.company, "stock_entry_type": "Material Issue",
		"posting_date": nowdate(), "set_posting_time": 1,
		"items": [{"item_code": it, "qty": q, "s_warehouse": env.wh} for q in (1, 2)]})
	issue.insert(ignore_permissions=True)
	issue.submit()
	c = _make("Stock Entry", issue.name)
	c.items = [c.items[1]]
	c.items[0].idx = 1
	_save_submit(c)
	second = _ives(c.name)
	check("MAP rows: a Cancellation of the second row only (as row 1) takes back that row's 2",
		_sle(c.name) == [(2, 20)] and len(second) == 1
		and frappe.db.get_value("Inventory Valuation Event", second[0].reversal_of, "source_detail_name")
		== issue.items[1].name, (_sle(c.name), second))
	c2 = _make("Stock Entry", issue.name)
	check("MAP rows: the next Cancellation offers the first row, 1", [flt(r.qty) for r in c2.items] == [1],
		[flt(r.qty) for r in c2.items])
	_save_submit(c2)
	ok, msg = _refused(lambda: _make("Stock Entry", issue.name), "nothing left to cancel")
	check("MAP rows: then nothing is left, the issue nets to nothing",
		ok and _gl(issue.name, c.name, c2.name) == {} and _bin(it, env.wh) == 20, msg)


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
	_save_submit(_set_qty(c, 3))
	check("MAP DN part 1: 3 back at the delivery's 10, in step", _sle(c.name) == [(3, 30)], _sle(c.name))
	c2 = _make("Delivery Note", dn.name)
	check("MAP DN part 2: the next Cancellation offers 1", [flt(r.qty) for r in c2.items] == [-1],
		[flt(r.qty) for r in c2.items])
	_save_submit(c2)
	ok, msg = _refused(lambda: _make("Delivery Note", dn.name))
	check("MAP DN: a third is refused", ok and _bin(it, env.wh) == 20, msg)


def _map_receipt(env):
	it = env.item("_CQ-MAP-PR")
	_map_pr(env, it, 10, 10)
	pr = _map_pr(env, it, 4, 10)
	c = _make("Purchase Receipt", pr.name)
	ok, msg = _refused(lambda: _set_qty(c, 6).save(ignore_permissions=True))
	check("MAP F3 PR: a Cancellation of 6 of a receipt of 4 is refused at save, nothing posted",
		ok and _posted(c.name) == 0 and _bin(it, env.wh) == 14, msg)
	c.reload()
	_save_submit(_set_qty(c, 3))
	check("MAP PR part 1: 3 out at 10", _sle(c.name) == [(-3, -30)], _sle(c.name))
	c2 = _make("Purchase Receipt", pr.name)
	check("MAP PR part 2: the next Cancellation offers 1", [flt(r.qty) for r in c2.items] == [-1],
		[flt(r.qty) for r in c2.items])
	_save_submit(c2)
	ok, msg = _refused(lambda: _make("Purchase Receipt", pr.name))
	check("MAP PR: a third is refused, the Bin back to 10", ok and _bin(it, env.wh) == 10, msg)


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


def _map_uat_history(env):
	"""MAT-STE-2026-00023 on UAT (15/07/2026): its row reads 300 of an issue
	of 500 at 10, its stock ledger row -300 / +3,000, and its event and GL
	reversed the whole 5,000. Today's code cannot post that (_map_partial_in_step),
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
	check("UAT 00023 shape: nothing is left to offer", not can_take_back("Stock Entry", issue.name))
	ok, msg = _refused(lambda: _make("Stock Entry", issue.name), "nothing left to cancel")
	check("UAT 00023 shape: a further Cancellation is refused by Create Cancellation", ok, msg)
	ok, msg = _refused(lambda: _hand_made(issue, 200).insert(ignore_permissions=True), "takes back at most what is left",
		"<strong>0</strong>")
	check("UAT 00023 shape: a further Cancellation of 200 typed by hand is refused at save - 0 of 500 left", ok, msg)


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
			_std_receipt_later_settled, _std_thirds, _std_delivery, _std_receipt, _std_un_return,
			_std_whole_unchanged, _std_old_whole_history):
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
	share's correction)."""
	from periodic_valuation.periodic_standard_cost.engine import StdEngine

	def setup(code):
		p = _std_setup()
		it = _std_item(code, p)
		pack.make_pr(it, env.wh, 10, 10, posting_date=str(add_days(p.prev, 1)))
		pr = pack.make_pr(it, env.wh, 10, 12, posting_date=str(add_days(p.prev, 2)))
		_se(pack.COMPANY, "Material Issue", it, 4, env.wh, posting_date=add_days(p.prev, 4))
		StdEngine(pack.COMPANY, it).close_period(year=p.prev.year, month=p.prev.month, sc=10,
			source=("Inventory Period", p.pp))
		return p, it, pr

	def state(it, p, names):
		row = pack.ipb(it, p.cur.year, p.cur.month)
		by_account = {}
		for n in names:
			for acct, v in _gl(n).items():
				by_account[acct] = flt(by_account.get(acct, 0) + v, 2)
		return {k: v for k, v in by_account.items() if v}, (flt(row.closing_qty), flt(row.closing_value, 2))

	frappe.db.savepoint("cq_whole")
	p, it, pr = setup("_CQ-STD-RCPT")
	whole = _save_submit(_make("Purchase Receipt", pr.name), posting_date=p.today)
	want = state(it, p, [whole.name])
	lc_whole = [flt(e.total_ac) for e in _ives(whole.name) if e.std_trans == "LC"]
	frappe.db.rollback(save_point="cq_whole")

	p, it, pr = setup("_CQ-STD-RCPT")
	c1 = _save_submit(_set_qty(_make("Purchase Receipt", pr.name), 4), posting_date=p.today)
	c2 = _make("Purchase Receipt", pr.name)
	check("STD F4 receipt, later settled: after 4 of 10 the next Cancellation offers 6",
		[flt(r.qty) for r in c2.items] == [-6], [flt(r.qty) for r in c2.items])
	_save_submit(c2, posting_date=p.today)
	got = state(it, p, [c1.name, c2.name])
	lc_parts = [flt(e.total_ac) for n in (c1.name, c2.name) for e in _ives(n) if e.std_trans == "LC"]
	check("STD F4 receipt, later settled: 4 + 6 post by account what the whole Cancellation posts, and the month "
		"closes the same", got == want, (got, want))
	check("STD F4 receipt, later settled: the settled share's correction comes in the same total",
		flt(sum(lc_parts), 2) == flt(sum(lc_whole), 2) and bool(lc_whole), (lc_parts, lc_whole))
	ok, msg = _refused(lambda: _make("Purchase Receipt", pr.name))
	check("STD F4 receipt, later settled: a third is refused", ok, msg)


def _std_thirds(env):
	p = _std_setup()
	it = _std_item("_CQ-STD-THIRDS", p, sc=3.333333, month=p.cur)
	pack.make_pr(it, env.wh, 6, 3.5, posting_date=str(p.cur))
	issue = _se(pack.COMPANY, "Material Issue", it, 3, env.wh, posting_date=add_days(p.cur, 1))
	whole = -_gl(issue.name)[env.a.stock]
	parts = [_save_submit(_set_qty(_make("Stock Entry", issue.name), 1)).name for _n in range(3)]
	legs = [_gl(n).get(env.a.stock, 0) for n in parts]
	sc = [flt(e.total_sc) for n in parts for e in _ives(n) if e.std_trans == "Iss"]
	check(f"STD thirds: three thirds of {whole} add up to it on GL and on the events ({legs})",
		whole == 10 and flt(sum(legs), 2) == whole and sorted(legs) == [3.33, 3.33, 3.34] and legs == sc, (legs, sc))
	check("STD thirds: the issue and its three Cancellations net to nothing", _gl(issue.name, *parts) == {},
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
	_save_submit(_set_qty(c, 3))
	check("STD F4 DN: 3 of 4 back", _sle(c.name) == [(3, 30)], _sle(c.name))
	c2 = _make("Delivery Note", dn.name)
	check("STD F4 DN: the next Cancellation offers 1", [flt(r.qty) for r in c2.items] == [-1],
		[flt(r.qty) for r in c2.items])
	_save_submit(c2)
	ok, msg = _refused(lambda: _make("Delivery Note", dn.name))
	check("STD F4 DN: a third is refused, the delivery nets to nothing", ok and _gl(dn.name, c.name, c2.name) == {},
		(msg, _gl(dn.name, c.name, c2.name)))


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
	_save_submit(_set_qty(c, 3))
	check("STD F4 PR: 3 of 4 out at the standard", _sle(c.name) == [(-3, -30)], _sle(c.name))
	c2 = _make("Purchase Receipt", pr.name)
	_save_submit(c2)
	check("STD F4 PR: the next takes the last 1, the receipt nets to nothing",
		[flt(r.qty) for r in c2.items] == [-1] and _gl(pr.name, c.name, c2.name) == {}, _gl(pr.name, c.name, c2.name))
	ok, msg = _refused(lambda: _make("Purchase Receipt", pr.name))
	check("STD F4 PR: a third is refused", ok, msg)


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
	for case in (_a46_issue, _a46_sale_settled_first, _a46_sale_settled_after, _a46_return_taken_back_in_part):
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
	"""A return of 3 taken back in part (1) before the month settles: the 2
	standing are brought to the issue's cost when it settles (Rev Fut-Re on
	what stands, not skipped because part of the return was undone)."""
	p, it, (dn,) = _a46_month(env, "_CQ-A46-PART", sale=True)
	ret = _return_of("Delivery Note", dn, 3, posting_date=p.today)
	u = _save_submit(_set_qty(_make("Delivery Note", ret.name), 1), posting_date=p.today)
	check("A46 part: the Cancellation of 1 of a return of 3 takes back 1 (at 120)",
		[(flt(e.qty_adj), flt(e.total_ac)) for e in _ives(u.name) if e.std_trans == "SR - Future"] == [(-1, -120)],
		_ives(u.name))
	_settle(it, p)
	fut = [flt(e.total_ac) for e in _ives(ret.name) if e.std_trans == "Rev Fut-Re"]
	check("A46 part: the 2 standing are brought to 2 x 128.3333: Rev Fut-Re 16.67", fut == [16.67], fut)
	check("A46 part: 385.00 stays consumed", _consumed(it) == 385, _consumed(it))
