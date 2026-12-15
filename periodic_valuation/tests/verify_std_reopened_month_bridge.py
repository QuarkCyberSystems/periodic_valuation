"""A late entry into a reopened month (its settlement reversed, the month
still the previous open period) keeps its plain label (V2.03 base #23) and is
bridged into the current period when the standard changed (client ticket
TSK-2026-01165 point 7, 02/12/2026: MH S71, 5 units received 09/09 at 1,200
after September's settlement was reversed; October held 14,000 for 13 units
at a 1,000 standard). Run:
bench --site <site> execute periodic_valuation.tests.verify_std_reopened_month_bridge.run

  A  the ticket: 8 received (backdate), month settled and reversed, 5 more
     received at 1,200 - plain Rec, a REC (BD) - Rev bridge of -1,000 into
     the current period, which closes 13 x 1,000; the bridge's GL
  B  an issue into the reopened month: plain Iss, Issue (BD) - Rev +600
  C  standard unchanged: plain Rec and no bridge row (workbook row 23)
  D  a purchase return into the reopened month: Return - Rev bridge
  E  cancelling the bridged receipt of A gives everything back
  F  a warehouse transfer out of a reopened warehouse scope: plain Iss with
     its bridge; the target (not reopened) keeps REC (BD) with its companion
  G  the patch bridges an entry posted before the fix, and only once
  H  the period-close gates stay green (identity, orphans, Bin/Stock Ledger)

Savepoint-rolled-back; run on the throwaway site.
"""

import traceback

import frappe
from frappe.utils import add_days, add_months, flt, get_first_day, getdate, nowdate

from periodic_valuation.tests import uat_std_pack as pack
from periodic_valuation.tests.clock import steady

CHECKS = []
ITEMS = []


def check(label, ok, detail=""):
	CHECKS.append((label, bool(ok)))
	print(("PASS " if ok else "FAIL ") + label + (f" - {detail}" if detail and not ok else ""))


@steady(same_year=True)
def run():
	try:
		_run()
	except Exception:
		traceback.print_exc()
		raise
	failed = [c for c in CHECKS if not c[1]]
	print(f"\n{len(CHECKS) - len(failed)}/{len(CHECKS)} checks passed")
	if failed:
		raise Exception("STD reopened-month bridge failures: " + "; ".join(c[0] for c in failed))


def _item(code, prev, cur, sc_prev, sc_cur):
	it = pack.std_item(code)
	ITEMS.append(it)
	pack.scv_release(it, prev.year, prev.month, sc_prev)
	pack.scv_release(it, cur.year, cur.month, sc_cur)
	return it


def _reopen(item, prev, sp, sc, warehouse=None):
	"""Settle the previous open month and reverse the settlement."""
	from periodic_valuation.periodic_standard_cost.engine import StdEngine

	s = StdEngine(pack.COMPANY, item, warehouse).close_period(year=prev.year, month=prev.month, sc=sc,
		source=("Inventory Period", sp))
	frappe.get_doc("Inventory Period Settlement", s.name).reverse()
	return s


def _events(doc, item=None):
	return frappe.get_all("Inventory Valuation Event", filters={"source_docname": doc.name, "is_cancelled": 0,
		**({"item_code": item} if item else {})},
		fields=["name", "std_trans", "total_sc", "total_ac", "period_year", "period_month", "warehouse", "reversal_of"],
		order_by="creation")


def _row(item, d, warehouse=""):
	r = frappe.db.get_value("Inventory Period Balance", {"company": pack.COMPANY, "item_code": item,
		"warehouse": warehouse, "period_year": d.year, "period_month": d.month},
		["closing_qty", "closing_value"], as_dict=True)
	return (flt(r.closing_qty), flt(r.closing_value, 2)) if r else None


def _bridge(events, label, cur):
	return [e for e in events if e.std_trans == label and (e.period_year, e.period_month) == (cur.year, cur.month)]


def _return(pr, qty, posting_date):
	from erpnext.stock.doctype.purchase_receipt.purchase_receipt import make_purchase_return

	ret = make_purchase_return(pr.name)
	ret.posting_date = posting_date
	ret.set_posting_time = 1
	ret.items[0].qty = -qty
	ret.insert(ignore_permissions=True)
	ret.submit()
	return ret


def _scv(item, wh, d, sc):
	doc = frappe.get_doc({"doctype": "Item Standard Cost Version", "company": pack.COMPANY, "item_code": item,
		"warehouse": wh, "valid_from_year": d.year, "valid_from_month": d.month, "standard_cost": sc,
		"source_type": "MANUAL_OVERRIDE"})
	doc.insert(ignore_permissions=True)
	pack.release_or_pend(doc)


def _run():
	from periodic_valuation.periodic_moving_average.cancellation import make_cancellation
	from periodic_valuation.periodic_standard_cost import kernel
	from periodic_valuation.shared.accounts import get_inventory_account

	cur = get_first_day(getdate(nowdate()))
	prev = add_months(cur, -1)
	wh, wh2 = pack.ensure_company()
	frappe.db.commit()
	frappe.db.savepoint("std_reopened_bridge")
	try:
		sp = pack.make_period(prev.year, prev.month, "PREV_OPEN_UNSETTLED")
		pack.make_period(cur.year, cur.month, "OPEN")
		d_early, d_late = str(add_days(prev, 1)), str(add_days(prev, 8))

		# ---- A ------------------------------------------------------------------
		ia = _item("_STD-REOPEN-A", prev, cur, 1200, 1000)
		pack.make_pr(ia, wh, 8, 1250, posting_date=d_early)
		_reopen(ia, prev, sp, 1200)
		pr_a = pack.make_pr(ia, wh, 5, 1350, posting_date=d_late)
		ev = _events(pr_a)
		prim = [e for e in ev if (e.period_year, e.period_month) == (prev.year, prev.month)]
		check("A: the late receipt posts plain Rec at the month's standard",
			len(prim) == 1 and prim[0].std_trans == "Rec" and flt(prim[0].total_sc) == 6000, ev)
		br = _bridge(ev, "REC (BD) - Rev", cur)
		check("A: a REC (BD) - Rev bridge of -1,000 into the current period",
			len(br) == 1 and flt(br[0].total_sc) == -1000, ev)
		check("A: the previous month closes 13 x 1,200", _row(ia, prev) == (13, 15600), _row(ia, prev))
		check("A: the current month closes 13 x 1,000", _row(ia, cur) == (13, 13000), _row(ia, cur))
		from periodic_valuation.periodic_standard_cost.engine import StdEngine

		a = StdEngine(pack.COMPANY, ia, wh).accounts()
		gl = pack.gl_net(event=br[0].name) if br else {}
		check("A: the bridge's GL - Stock In Hand -1,000 against the Revaluation Reserve",
			gl.get(a.stock) == -1000 and gl.get(a.reserve) == 1000, gl)

		# ---- B ------------------------------------------------------------------
		ib = _item("_STD-REOPEN-B", prev, cur, 1200, 1000)
		pack.make_pr(ib, wh, 10, 1200, posting_date=d_early)
		_reopen(ib, prev, sp, 1200)
		dn = pack.make_dn(ib, wh, 3, posting_date=d_late)
		ev = _events(dn)
		check("B: the late issue posts plain Iss with an Issue (BD) - Rev bridge of +600",
			any(e.std_trans == "Iss" for e in ev) and [flt(e.total_sc) for e in _bridge(ev, "Issue (BD) - Rev", cur)] == [600],
			ev)
		check("B: the current month closes 7 x 1,000", _row(ib, cur) == (7, 7000), _row(ib, cur))

		# ---- C ------------------------------------------------------------------
		ic = _item("_STD-REOPEN-C", prev, cur, 1000, 1000)
		pack.make_pr(ic, wh, 8, 1000, posting_date=d_early)
		_reopen(ic, prev, sp, 1000)
		pr_c = pack.make_pr(ic, wh, 5, 1100, posting_date=d_late)
		ev = _events(pr_c)
		check("C: standard unchanged - plain Rec and no bridge row (workbook V2.03 row 23)",
			[e.std_trans for e in ev] == ["Rec"], ev)
		check("C: the current month closes 13 x 1,000", _row(ic, cur) == (13, 13000), _row(ic, cur))

		# ---- D ------------------------------------------------------------------
		idd = _item("_STD-REOPEN-D", prev, cur, 1200, 1000)
		pr_d = pack.make_pr(idd, wh, 10, 1200, posting_date=d_early)
		_reopen(idd, prev, sp, 1200)
		ret = _return(pr_d, 4, d_late)
		ev = _events(ret)
		check("D: the late purchase return posts PR with a Return - Rev bridge of +800",
			any(e.std_trans == "PR" for e in ev) and [flt(e.total_sc) for e in _bridge(ev, "Return - Rev", cur)] == [800],
			ev)
		check("D: the current month closes 6 x 1,000", _row(idd, cur) == (6, 6000), _row(idd, cur))

		# ---- E ------------------------------------------------------------------
		cx = frappe.get_doc("Purchase Receipt", make_cancellation("Purchase Receipt", pr_a.name))
		cx.submit()
		left = [e for e in _events(pr_a) if not frappe.db.exists("Inventory Valuation Event",
			{"reversal_of": e.name, "is_cancelled": 0})]
		check("E: the cancellation reverses the receipt and its bridge", not left, left)
		check("E: the current month is back to 8 x 1,000", _row(ia, cur) == (8, 8000), _row(ia, cur))

		# ---- F ------------------------------------------------------------------
		settings = frappe.db.get_value("Periodic Standard Cost Settings", {"company": pack.COMPANY})
		clearing = pack.make_acc("STD Transfer Clearing", "Asset")
		frappe.db.set_value("Periodic Standard Cost Settings", settings, "transfer_clearing_account", clearing)
		iff = pack.std_item("_STD-REOPEN-F")
		ITEMS.append(iff)
		frappe.db.set_value("Item", iff, "valuation_includes_warehouse", 1)
		for w, sp_, sc_ in ((wh, 600, 500), (wh2, 600, 550)):
			_scv(iff, w, prev, sp_)
			_scv(iff, w, cur, sc_)
		pack.make_pr(iff, wh, 10, 600, posting_date=d_early)
		_reopen(iff, prev, sp, 600, warehouse=wh)
		se = frappe.get_doc({"doctype": "Stock Entry", "stock_entry_type": "Material Transfer",
			"company": pack.COMPANY, "posting_date": d_late, "set_posting_time": 1,
			"items": [{"item_code": iff, "qty": 4, "s_warehouse": wh, "t_warehouse": wh2}]})
		se.insert(ignore_permissions=True)
		se.submit()
		ev = _events(se)
		src = [(e.std_trans, flt(e.total_sc)) for e in ev if e.warehouse == wh]
		tgt = [(e.std_trans, flt(e.total_sc)) for e in ev if e.warehouse == wh2]
		check("F: the reopened source posts plain Iss with an Issue (BD) - Rev bridge of +400",
			("Iss", -2400) in src and ("Issue (BD) - Rev", 400) in src, src)
		check("F: the target (not reopened) keeps REC (BD) with its -200 companion",
			("REC (BD)", 2400) in tgt and ("REC (BD) - Rev", -200) in tgt, tgt)
		# DR-77: the source's bridge of the moved units is the target's transfer
		# variance - clearing account, then PPV in the target's pool
		bridge = next(e for e in ev if e.warehouse == wh and e.std_trans == "Issue (BD) - Rev")
		ppv = frappe.db.get_value("Periodic Standard Cost Settings", settings, "ppv_account")
		lc = [flt(e.total_ac) for e in ev if e.warehouse == wh2 and e.std_trans == "LC"]
		check("F: the source's bridge goes through the clearing account to the target's transfer variance (-400)",
			pack.gl_net(event=bridge.name) == {clearing: -400, get_inventory_account(pack.COMPANY, iff, wh): 400}
			and lc == [-400], (pack.gl_net(event=bridge.name), lc))
		check("F: the source closes 6 x 500 and the target 4 x 550 in the current month",
			_row(iff, cur, wh) == (6, 3000) and _row(iff, cur, wh2) == (4, 2200),
			(_row(iff, cur, wh), _row(iff, cur, wh2)))

		# ---- G ------------------------------------------------------------------
		ig = _item("_STD-REOPEN-G", prev, cur, 1200, 1000)
		pack.make_pr(ig, wh, 10, 1200, posting_date=d_early)
		_reopen(ig, prev, sp, 1200)
		real = kernel._reopened_late_entry
		kernel._reopened_late_entry = lambda period, cross_month: False   # the code before the fix
		try:
			pr_g = pack.make_pr(ig, wh, 5, 1200, posting_date=d_late)
		finally:
			kernel._reopened_late_entry = real
		check("G: before the fix the current month held 15 for 16,000 (the defect)",
			_row(ig, cur) == (15, 16000), _row(ig, cur))
		from periodic_valuation.patches.v1_0.std_reopened_month_bridge import execute

		execute()
		check("G: the patch bridges it - REC (BD) - Rev -1,000, the current month 15 x 1,000",
			[flt(e.total_sc) for e in _bridge(_events(pr_g), "REC (BD) - Rev", cur)] == [-1000]
			and _row(ig, cur) == (15, 15000), (_events(pr_g), _row(ig, cur)))
		n = frappe.db.count("Inventory Valuation Event", {"item_code": ("in", ITEMS)})
		execute()
		check("G: run again, the patch posts nothing",
			frappe.db.count("Inventory Valuation Event", {"item_code": ("in", ITEMS)}) == n)
		check("G: the patch left A (cancelled) and C (unchanged) alone",
			_row(ia, cur) == (8, 8000) and _row(ic, cur) == (13, 13000), (_row(ia, cur), _row(ic, cur)))

		# ---- H ------------------------------------------------------------------
		from periodic_valuation.shared.period_close import (
			assert_bin_ledger_consistency,
			assert_event_gl_identity,
			assert_no_orphans,
		)

		for d0 in (prev, cur):
			period = frappe.get_doc("Inventory Period", frappe.db.get_value("Inventory Period",
				{"company": pack.COMPANY, "period_year": d0.year, "period_month": d0.month}))
			ident, orph = assert_event_gl_identity(period), assert_no_orphans(period)
			check(f"H: {d0.year}-{d0.month:02d} event / GL identity and no orphans",
				ident["ok"] and orph["no_orphan_gl"] and orph["no_orphan_events"], f"{ident} {orph}")
		shadow = assert_bin_ledger_consistency(period)
		mine = [d for d in shadow["drifts"] + shadow["value_drifts"] if any(i in str(d) for i in ITEMS)]
		check("H: Bin and Stock Ledger agree with the valuation ledger for these items", not mine, mine)
	finally:
		frappe.db.rollback(save_point="std_reopened_bridge")
		del ITEMS[:]
