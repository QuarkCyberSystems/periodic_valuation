"""Standard-cost movements across a fiscal-year end: December previous-open,
January the current period (DR-74, DR-76, DR-77). Run:
bench --site <site> execute periodic_valuation.tests.verify_std_year_crossing.run

The suite sets the clock to 12 January, so it tests the same thing whatever
the day it runs on.

  1  a YTD item: a December issue returned in January posts SR - Future (its
     period is the fiscal year), at January's standard against December's cost
  2  December settled: the returned unit takes the year's consumption variance
     per unit (Rev Fut-Re 30); the settlement reversed: it is taken back
     (Rev Fut-Re -30), COGS Adjustment and the Reserve net to what they were
  3  a late entry into a reopened December posts plain and is bridged into
     January as REC (BY) - Rev / Issue (BY) - Rev, the issue's against the
     Revaluation Reserve, not COGS Adjustment: last year's expense is closed
  4  a December warehouse transfer entered in January: each leg's bridge is the
     cross-year one against the Reserve; the source's does not go to the
     target's transfer variance, as a same-year one does
  5  a December issue entered in January and returned in January: its bridge
     was charged to the Reserve, so it comes back from there and not from COGS
     Adjustment; with both units back the issue has left nothing, and January
     settles the item as it settles one that was never issued

  6  a December receipt cancelled in January, December settled: the expense
     its settlement booked is corrected through price variance, with the
     variance carried forward or FULL_SETTLE at year end, for an MTD and a YTD
     item; expense, stock and the variance accounts stand as for an item that
     never had the receipt

Savepoint-rolled-back; run on the throwaway site.
"""

import contextlib
import traceback

import frappe
from frappe.utils import flt, getdate, nowdate

from periodic_valuation.tests import uat_std_pack as pack

CHECKS = []


def check(label, ok, detail=""):
	CHECKS.append((label, bool(ok)))
	print(("PASS " if ok else "FAIL ") + label + (f" - {detail}" if detail and not ok else ""))


def run():
	CHECKS.clear()
	real = getdate(nowdate())
	now = getdate(f"{real.year}-01-12")
	if now > real:  # core refuses a posting dated after the real day
		now = getdate(f"{real.year - 1}-01-12")
	try:
		with _clock(now):
			_run(now)
	except Exception:
		traceback.print_exc()
		raise
	failed = [c for c in CHECKS if not c[1]]
	print(f"\n{len(CHECKS) - len(failed)}/{len(CHECKS)} checks passed")
	if failed:
		raise Exception("STD year-crossing failures: " + "; ".join(c[0] for c in failed))


@contextlib.contextmanager
def _clock(day):
	original = frappe.utils.nowdate
	frappe.utils.nowdate = lambda: str(day)
	try:
		yield
	finally:
		frappe.utils.nowdate = original


def _events(voucher, warehouse=None):
	return frappe.get_all("Inventory Valuation Event", filters={"source_docname": voucher, "is_cancelled": 0,
		**({"warehouse": warehouse} if warehouse else {})},
		fields=["name", "std_trans", "total_sc", "total_ac", "posting_date", "reason_code"], order_by="creation")


def _adjustments(item):
	return [flt(e.total_ac) for e in frappe.get_all("Inventory Valuation Event", filters={"item_code": item,
		"std_trans": "Rev Fut-Re", "is_cancelled": 0}, fields=["total_ac"], order_by="creation")]


def _closing(item, day, warehouse=""):
	row = frappe.db.get_value("Inventory Period Balance", {"company": pack.COMPANY, "item_code": item,
		"warehouse": warehouse, "period_year": day.year, "period_month": day.month}, ["closing_qty", "closing_value"])
	return tuple(flt(x, 2) for x in row) if row else None


def _cost(item, day, cost, warehouse=None):
	doc = frappe.get_doc({"doctype": "Item Standard Cost Version", "company": pack.COMPANY, "item_code": item,
		"warehouse": warehouse, "valid_from_year": day.year, "valid_from_month": day.month, "standard_cost": cost,
		"source_type": "MANUAL_OVERRIDE"})
	doc.insert(ignore_permissions=True)
	pack.release_or_pend(doc)


def _net(item, account):
	return flt(frappe.db.sql("""SELECT COALESCE(SUM(g.debit - g.credit), 0) FROM `tabGL Entry` g
		JOIN `tabInventory Valuation Event` e ON e.name = g.valuation_event_id
		WHERE e.item_code = %s AND g.account = %s AND g.is_cancelled = 0""", (item, account))[0][0], 2)


def _run(now):
	from periodic_valuation.periodic_moving_average.cancellation import make_cancellation
	from periodic_valuation.periodic_standard_cost.engine import StdEngine

	dec, jan = getdate(f"{now.year - 1}-12-01"), getdate(f"{now.year}-01-01")
	if not frappe.db.exists("Fiscal Year", {"year_start_date": ("<=", dec), "year_end_date": (">=", dec)}):
		raise Exception(f"this suite needs a fiscal year covering {dec}")
	items = []
	on_dec = lambda day: str(getdate(f"{dec.year}-12-{day:02d}"))
	frappe.db.savepoint("std_year_crossing")
	try:
		wh, wh2 = pack.ensure_company()
		for name in frappe.get_all("Inventory Period", filters={"company": pack.COMPANY,
				"status": ("in", ("OPEN", "PREV_OPEN_UNSETTLED"))}, pluck="name"):
			frappe.db.set_value("Inventory Period", name, "status", "SETTLED_FROZEN", update_modified=False)
		december = pack.make_period(dec.year, 12, "PREV_OPEN_UNSETTLED")
		pack.make_period(jan.year, 1, "OPEN")
		settings = frappe.db.get_value("Periodic Standard Cost Settings", {"company": pack.COMPANY})
		frappe.db.set_value("Periodic Standard Cost Settings", settings, {"block_negative_stock_std": 1,
			"revaluation_posting_date": "First day of the period",
			"transfer_clearing_account": pack.make_acc("STD Transfer Clearing", "Asset")})

		# ---- 1: the issue's period is the fiscal year ------------------------------------
		y = pack.std_item("_STD-YEAR-YTD", view="YTD")
		_cost(y, dec, 100)
		pack.make_pr(y, wh, 10, 130, posting_date=on_dec(5))          # variance 10 x 30 = 300
		dn = pack.make_dn(y, wh, 4, posting_date=on_dec(20))
		_cost(y, jan, 120)
		ret = _return(dn, 1, f"{now.year}-01-10")
		events = [(e.std_trans, flt(e.total_sc), flt(e.total_ac)) for e in _events(ret.name)]
		check("1: YTD - a December issue returned in January posts SR - Future, 120 in stock at a cost of 100",
			events == [("SR - Future", 120.0, 100.0)], events)

		# ---- 2: the settlement, and its reversal -------------------------------------------
		accounts = StdEngine(pack.COMPANY, y).accounts()
		adjustment, reserve = _net(y, accounts.cogs_adj), _net(y, accounts.reserve)
		sett = StdEngine(pack.COMPANY, y).close_period(year=dec.year, month=12, sc=100, source=("Inventory Period", december))
		check("2: December settled - 4 of 10 consumed take 120 of the 300, 30 a unit: Rev Fut-Re 30",
			flt(sett.out_var) == 120 and _adjustments(y) == [30.0], (sett.out_var, _adjustments(y)))
		frappe.get_doc("Inventory Period Settlement", sett.name).reverse()
		check("2: the settlement reversed - Rev Fut-Re -30, COGS Adjustment and the Reserve as before it",
			_adjustments(y) == [30.0, -30.0] and (_net(y, accounts.cogs_adj), _net(y, accounts.reserve)) == (adjustment, reserve),
			(_adjustments(y), _net(y, accounts.cogs_adj), adjustment, _net(y, accounts.reserve), reserve))

		# ---- 3: late entries into a reopened December -----------------------------------------
		r = pack.std_item("_STD-YEAR-REOPENED")
		_cost(r, dec, 10)
		pack.make_pr(r, wh, 20, 10, posting_date=on_dec(5))
		_cost(r, jan, 12)
		sett = StdEngine(pack.COMPANY, r).close_period(year=dec.year, month=12, sc=10, source=("Inventory Period", december))
		frappe.get_doc("Inventory Period Settlement", sett.name).reverse()
		accounts = StdEngine(pack.COMPANY, r).accounts()
		for label, doc, plain, bridge, posted, amount in (
			("receipt of 5", pack.make_pr(r, wh, 5, 10, posting_date=on_dec(15)), "Rec", "REC (BY) - Rev", 50.0, 10.0),
			("issue of 3", pack.make_dn(r, wh, 3, posting_date=on_dec(16)), "Iss", "Issue (BY) - Rev", -30.0, -6.0),
		):
			ev = _events(doc.name)
			check(f"3: a late {label} into reopened December posts {plain} and {bridge} {amount:+g} on 1 January",
				[(e.std_trans, flt(e.total_sc)) for e in ev] == [(plain, posted), (bridge, amount)]
				and getdate(ev[-1].posting_date) == jan, ev)
			gl = {k: v for k, v in pack.gl_net(event=ev[-1].name).items() if v}
			check(f"3: ...the {label}'s bridge against the Revaluation Reserve",
				gl == {accounts.stock: amount, accounts.reserve: -amount}, gl)
		check("3: December closes 22 at 10, January 22 at 12", (_closing(r, dec), _closing(r, jan)) == ((22, 220), (22, 264)),
			(_closing(r, dec), _closing(r, jan)))

		# ---- 4: a transfer across the year end ---------------------------------------------------
		t = pack.std_item("_STD-YEAR-TRANSFER")
		frappe.db.set_value("Item", t, "valuation_includes_warehouse", 1)
		_cost(t, dec, 10, wh)
		_cost(t, dec, 20, wh2)
		pack.make_pr(t, wh, 50, 10, posting_date=on_dec(5))
		_cost(t, jan, 12, wh)
		_cost(t, jan, 24, wh2)
		se = frappe.get_doc({"doctype": "Stock Entry", "stock_entry_type": "Material Transfer", "company": pack.COMPANY,
			"posting_date": on_dec(20), "set_posting_time": 1,
			"items": [{"item_code": t, "qty": 10, "s_warehouse": wh, "t_warehouse": wh2}]})
		se.insert(ignore_permissions=True)
		se.submit()
		source, target = ([(e.std_trans, flt(e.total_sc)) for e in _events(se.name, w)] for w in (wh, wh2))
		check("4: the source posts Issue (BY) -100 and its bridge -20, the target REC (BY) 200 and its bridge 40, no more",
			source == [("Issue (BY)", -100.0), ("Issue (BY) - Rev", -20.0)]
			and target == [("REC (BY)", 200.0), ("REC (BY) - Rev", 40.0)], (source, target))
		accounts = StdEngine(pack.COMPANY, t, wh).accounts()
		clearing = frappe.db.get_value("Periodic Standard Cost Settings", settings, "transfer_clearing_account")
		bridge = next((e.name for e in _events(se.name, wh) if e.std_trans == "Issue (BY) - Rev"), None)
		gl = {k: v for k, v in pack.gl_net(event=bridge).items() if v} if bridge else {}
		check("4: the source's bridge is against the Revaluation Reserve; the clearing account nets to zero",
			gl == {accounts.stock: -20, accounts.reserve: 20} and _net(t, clearing) == 0, (gl, _net(t, clearing)))
		check("4: January closes 40 at 12 in the source and 10 at 24 in the target",
			(_closing(t, jan, wh), _closing(t, jan, wh2)) == ((40, 480), (10, 240)), (_closing(t, jan, wh), _closing(t, jan, wh2)))

		# ---- 6: a settled December's receipt, cancelled in January ---------------------------------
		for setting in ("CARRY_PER_VIEW", "FULL_SETTLE_AT_YEAR_END"):
			frappe.db.set_value("Periodic Standard Cost Settings", settings, "year_end_variance_carryforward", setting)
			for view in ("MTD", "YTD"):
				pair = [pack.std_item(f"_STD-YEAR-SETTLED-{setting[:4]}-{view}-{n}", view=view) for n in (1, 2)]
				for x in pair:
					_cost(x, dec, 10)
					pack.make_pr(x, wh, 40, 12, posting_date=on_dec(3))     # variance 80
				receipt = pack.make_pr(pair[0], wh, 10, 15, posting_date=on_dec(4))   # 50 more, shared with the rest
				for x in pair:
					pack.make_dn(x, wh, 15, posting_date=on_dec(8))
					StdEngine(pack.COMPANY, x).close_period(year=dec.year, month=12, sc=10, source=("Inventory Period", december))
				cancellation = frappe.get_doc("Purchase Receipt", make_cancellation("Purchase Receipt", receipt.name))
				cancellation.posting_date, cancellation.set_posting_time = f"{now.year}-01-09", 1
				cancellation.save(ignore_permissions=True)
				cancellation.submit()
				stand = []
				for x in pair:
					a = StdEngine(pack.COMPANY, x).accounts()
					stand.append([_net(x, a.stock), _net(x, a.cogs_adj), flt(_net(x, a.ppv) + _net(x, a.reserve), 2)])
				# 15 of 50 consumed bore 130 x 0.3 = 39; without the receipt 15 of 40, 80 x 0.375 = 30
				own = {"CARRY_PER_VIEW": 30.0, "FULL_SETTLE_AT_YEAR_END": 80.0}[setting]
				check(f"6: {view}, {setting} - stock, expense ({own:g}) and variance as for an item without the receipt",
					stand[0] == stand[1] and stand[0][1] == own, stand)
		frappe.db.set_value("Periodic Standard Cost Settings", settings, "year_end_variance_carryforward", "CARRY_PER_VIEW")

		# ---- 5: the return of an issue entered across the year end -------------------------------
		for view in ("MTD", "YTD"):
			b, twin = (pack.std_item(f"_STD-YEAR-{kind}-{view}", view=view) for kind in ("BY", "TWIN"))
			for x in (b, twin):
				_cost(x, dec, 120)
				pack.make_pr(x, wh, 10, 120, posting_date=on_dec(5))
				_cost(x, jan, 150)
			accounts = StdEngine(pack.COMPANY, b).accounts()
			before = {x: _net(b, x) for x in (accounts.stock, accounts.cogs, accounts.cogs_adj, accounts.reserve)}
			dn = pack.make_dn(b, wh, 2, posting_date=on_dec(20))
			bridge = [(e.std_trans, flt(e.total_sc)) for e in _events(dn.name)]
			ret = _return(dn, 2, f"{now.year}-01-10")
			sr = [(e.std_trans, flt(e.total_sc), flt(e.total_ac)) for e in _events(ret.name)]
			check(f"5: {view} - Issue (BY) -240 with a bridge of -60; returned at 300 in stock, a cost of 240",
				bridge == [("Issue (BY)", -240.0), ("Issue (BY) - Rev", -60.0)] and sr == [("SR - Future", 300.0, 240.0)],
				(bridge, sr))
			after = {x: _net(b, x) for x in before}
			check(f"5: {view} - every account is back where it was before the issue", after == before, (before, after))
			for x in (b, twin):
				StdEngine(pack.COMPANY, x).close_period(year=dec.year, month=12, sc=120, source=("Inventory Period", december))
			items.append((view, b, twin))
		pack.open_month_after(jan)
		for view, *pair in items:
			settled = []
			for x in pair:
				sett = StdEngine(pack.COMPANY, x).close_period(year=jan.year, month=1, sc=150,
					source=("Inventory Period", december))
				settled.append(tuple(flt(sett.get(f)) for f in ("variance", "es_var", "out_var")))
			check(f"5: {view} - January settles it as an item that was never issued", settled[0] == settled[1], settled)
	finally:
		frappe.db.rollback(save_point="std_year_crossing")


def _return(dn, qty, on):
	from erpnext.controllers.sales_and_purchase_return import make_return_doc

	ret = make_return_doc("Delivery Note", dn.name)
	for row in ret.items:
		row.qty = -qty
	ret.posting_date, ret.set_posting_time = on, 1
	ret.insert(ignore_permissions=True)
	ret = frappe.get_doc("Delivery Note", ret.name)  # loaded as a return: core's return updates apply
	ret.submit()
	return ret
