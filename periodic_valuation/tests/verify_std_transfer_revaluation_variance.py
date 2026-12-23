"""DR-77: the revaluation of units moved out of a warehouse by transfer is
the target's transfer variance, not COGS Adjustment (Vivek 03/12/2026,
follow-up to TSK-2026-01165 point 4). Run:
bench --site <site> execute periodic_valuation.tests.verify_std_transfer_revaluation_variance.run

Warehouse-scope item; the source Stores, the target Stores 2.

  A  same month, MTD: 100 received at 11 into the source (standard 10), 40
     moved to the target (standard 13), 5 issued; then the source's standard
     for the month becomes 12:
     1  REV out of the issue -10 stays on COGS Adjustment; the moved units'
        REV out -80 (reason transfer) goes to the clearing account and the
        target takes +80 on the variance route (LC, reason transfer)
     2  the change's GL: source inventory +110, Reserve -200, COGS Adjustment
        +10, PPV +80, the clearing account nets to zero
     3  the source closes 55 x 12 = 660; the target's PPV pool is
        40 x (12 - 13) = -40 (was -120)
  C  the transfer's Cancellation after the change: both warehouses back,
     the target's pool 0, COGS Adjustment only the issue's 10, the clearing
     account zero over every document
  D  transfer dated in the previous open month (source 10 then, 12 now;
     target 13): the source's bridge Issue (BD) - Rev -40 goes to the
     clearing account, the target takes +40 in its current pool; COGS
     Adjustment untouched; the source closes 30 x 12
  E  D cancelled this month: the GL of both documents nets to zero, the
     target's pools net to zero across the two months
  F  YTD view: the previous month's transfer is in the year-to-date issues -
     a change of the source's standard this month gives the moved units'
     -40 to the target, nothing to COGS Adjustment
  G  a correction of the previous month (DR-57) after the target settled
     that month: the source's moved share posts in the corrected month, the
     target's variance in the current month
  H  the period-close gates stay green (event / GL identity, no orphans,
     Bin and stock ledger)
  B  the target's settlement of the month takes the transfer variance (A's
     shape, not cancelled: PPV pool -40, all to its ending stock)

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
		raise Exception("STD transfer revaluation failures: " + "; ".join(c[0] for c in failed))


def _item(code, view="MTD"):
	it = pack.std_item(code, view=view)
	frappe.db.set_value("Item", it, "valuation_includes_warehouse", 1)
	frappe.db.set_value("Item", it, "settlement_view", view)
	ITEMS.append(it)
	return it


def _scv(item, wh, d, sc):
	doc = frappe.get_doc({"doctype": "Item Standard Cost Version", "company": pack.COMPANY, "item_code": item,
		"warehouse": wh, "valid_from_year": d.year, "valid_from_month": d.month, "standard_cost": sc,
		"source_type": "MANUAL_OVERRIDE"})
	doc.insert(ignore_permissions=True)
	pack.release_or_pend(doc)
	return doc


def _transfer(item, qty, s_wh, t_wh, posting_date=None):
	se = frappe.get_doc({"doctype": "Stock Entry", "stock_entry_type": "Material Transfer", "company": pack.COMPANY,
		"posting_date": posting_date or nowdate(), "set_posting_time": 1,
		"items": [{"item_code": item, "qty": qty, "s_warehouse": s_wh, "t_warehouse": t_wh}]})
	se.insert(ignore_permissions=True)
	se.submit()
	return se


def _row(item, wh, d):
	return frappe.db.get_value("Inventory Period Balance", {"company": pack.COMPANY, "item_code": item,
		"warehouse": wh, "period_year": d.year, "period_month": d.month},
		["closing_qty", "closing_value", "ppv_pool"], as_dict=True) or frappe._dict()


def _pool(item, wh, d):
	from periodic_valuation.periodic_standard_cost.engine import StdEngine

	return flt(StdEngine(pack.COMPANY, item, wh).own_ppv(d.year, d.month), 2)


def _gl(*vouchers):
	out = {}
	for v in vouchers:
		for a, x in frappe.db.sql("""select account, sum(debit - credit) from `tabGL Entry`
				where voucher_no = %s and is_cancelled = 0 group by account""", v):
			out[a] = round(out.get(a, 0) + flt(x), 2)
	return {a: x for a, x in out.items() if x}


def _events(source_docname, **filters):
	return frappe.get_all("Inventory Valuation Event", filters=dict(source_docname=source_docname, **filters),
		fields=["name", "warehouse", "std_trans", "reason_code", "total_sc", "total_ac", "period_year",
			"period_month", "reversal_of"], order_by="creation")


def _run():
	from periodic_valuation.periodic_moving_average.cancellation import make_cancellation
	from periodic_valuation.shared.accounts import get_inventory_account

	cur = get_first_day(getdate(nowdate()))
	prev = add_months(cur, -1)
	wh, wh2 = pack.ensure_company()
	frappe.db.commit()
	frappe.db.savepoint("std_transfer_reval")
	try:
		pack.make_period(prev.year, prev.month, "PREV_OPEN_UNSETTLED")
		pack.make_period(cur.year, cur.month, "OPEN")
		frappe.db.set_single_value("Stock Settings", "allow_negative_stock", 0)
		settings = frappe.db.get_value("Periodic Standard Cost Settings", {"company": pack.COMPANY})
		frappe.db.set_value("Periodic Standard Cost Settings", settings, {"block_negative_stock_std": 1,
			"revaluation_posting_date": "First day of the period"})
		clearing = pack.make_acc("STD Transfer Clearing", "Asset")
		frappe.db.set_value("Periodic Standard Cost Settings", settings, "transfer_clearing_account", clearing)
		a = frappe._dict(frappe.db.get_value("Periodic Standard Cost Settings", settings,
			["ppv_account", "cogs_adjustment_account", "std_reval_reserve_account"], as_dict=True))
		ppv, cogs_adj, reserve = a.ppv_account, a.cogs_adjustment_account, a.std_reval_reserve_account
		d_early, d_late = str(add_days(prev, 1)), str(add_days(prev, 3))

		# ---- A ------------------------------------------------------------------
		ia = _item("_STD-TRV-A")
		_scv(ia, wh, cur, 10)
		_scv(ia, wh2, cur, 13)
		pack.make_pr(ia, wh, 100, 11)
		se_a = _transfer(ia, 40, wh, wh2)
		pack.make_dn(ia, wh, 5)
		check("A: before the change the target's pool is 40 x (10 - 13) = -120", _pool(ia, wh2, cur) == -120,
			_pool(ia, wh2, cur))
		scv_a = _scv(ia, wh, cur, 12)
		ev = _events(scv_a.name)
		rows = sorted((e.warehouse, e.std_trans, e.reason_code, flt(e.total_sc), flt(e.total_ac)) for e in ev)
		check("A1: REV out -10 for the issue; the moved units' REV out -80 and the target's +80, both reason transfer",
			(wh, "REV out", "revaluation", -10, 0) in rows and (wh, "REV out", "transfer", -80, 0) in rows
			and (wh2, "LC", "transfer", 0, 80) in rows, rows)
		inv = get_inventory_account(pack.COMPANY, ia, wh)
		want = {inv: 110, reserve: -200, cogs_adj: 10, ppv: 80}
		gl = _gl(scv_a.name)
		check("A2: GL - inventory +110, Reserve -200, COGS Adjustment +10, PPV +80, clearing nets to zero",
			gl == want, f"{gl} vs {want}")
		src = _row(ia, wh, cur)
		check("A3: the source closes 55 x 12 = 660", (flt(src.closing_qty), flt(src.closing_value)) == (55, 660), src)
		check("A3: the target's pool is 40 x (12 - 13) = -40", _pool(ia, wh2, cur) == -40, _pool(ia, wh2, cur))

		# ---- C ------------------------------------------------------------------
		cx_a = frappe.get_doc("Stock Entry", make_cancellation("Stock Entry", se_a.name))
		cx_a.submit()
		src, tgt = _row(ia, wh, cur), _row(ia, wh2, cur)
		check("C: the Cancellation puts both back - source 95 x 12 = 1,140, target 0 / 0",
			(flt(src.closing_qty), flt(src.closing_value), flt(tgt.closing_qty), flt(tgt.closing_value))
			== (95, 1140, 0, 0), f"{src} / {tgt}")
		check("C: the target's pool is back to 0", _pool(ia, wh2, cur) == 0, _pool(ia, wh2, cur))
		back = [(e.warehouse, e.std_trans, e.reason_code, flt(e.total_sc), flt(e.total_ac)) for e in _events(cx_a.name)
			if e.std_trans in ("REV out Reverse", "LC")]
		check("C: the moved units' revaluation comes back from the target (REV out Reverse +80 / LC -80)",
			sorted(back) == sorted([(wh, "REV out Reverse", "transfer", 80, 0), (wh2, "LC", "transfer", 0, -80)]), back)
		net = _gl(se_a.name, cx_a.name, scv_a.name)
		check("C: over the transfer, the change and the Cancellation the clearing account is zero and COGS "
			"Adjustment holds only the issue's 10", clearing not in net and net.get(cogs_adj) == 10, net)

		# ---- D ------------------------------------------------------------------
		idd = _item("_STD-TRV-D")
		for w, a_sc, b_sc in ((wh, 10, 12), (wh2, 13, 13)):
			_scv(idd, w, prev, a_sc)
			_scv(idd, w, cur, b_sc)
		pack.make_pr(idd, wh, 50, 10, posting_date=d_early)
		se_d = _transfer(idd, 20, wh, wh2, posting_date=d_late)
		ev = _events(se_d.name)
		rows = sorted((e.warehouse, e.std_trans, e.reason_code, flt(e.total_sc), flt(e.total_ac),
			(e.period_year, e.period_month)) for e in ev)
		check("D: the source bridges -40 (Issue (BD) - Rev, reason transfer) and the target takes +40 in the current month",
			(wh, "Issue (BD) - Rev", "transfer", -40, 0, (cur.year, cur.month)) in rows
			and (wh2, "LC", "transfer", 0, 40, (cur.year, cur.month)) in rows, rows)
		bridge = next(e for e in ev if e.std_trans == "Issue (BD) - Rev")
		gb = pack.gl_net(event=bridge.name)
		check("D: the bridge is Dr clearing 40 / Cr source inventory 40 - not COGS Adjustment",
			gb == {clearing: 40, get_inventory_account(pack.COMPANY, idd, wh): -40}, gb)
		gd = _gl(se_d.name)
		check("D: the transfer's GL has no COGS Adjustment and the clearing account nets to zero",
			cogs_adj not in gd and clearing not in gd, gd)
		check("D: the target's pools: previous month 20 x (10 - 13) = -60, current +40",
			(_pool(idd, wh2, prev), _pool(idd, wh2, cur)) == (-60, 40), (_pool(idd, wh2, prev), _pool(idd, wh2, cur)))
		src = _row(idd, wh, cur)
		check("D: the source closes 30 x 12 = 360 this month", (flt(src.closing_qty), flt(src.closing_value)) == (30, 360), src)

		# ---- E ------------------------------------------------------------------
		cx_d = frappe.get_doc("Stock Entry", make_cancellation("Stock Entry", se_d.name))
		cx_d.submit()
		net = _gl(se_d.name, cx_d.name)
		check("E: D and its Cancellation net to zero in the GL", not net, net)
		check("E: the target's pools net to zero across the two months",
			round(_pool(idd, wh2, prev) + _pool(idd, wh2, cur), 2) == 0, (_pool(idd, wh2, prev), _pool(idd, wh2, cur)))
		src, tgt = _row(idd, wh, cur), _row(idd, wh2, cur)
		check("E: the source is back to 50 x 12 = 600, the target 0 / 0",
			(flt(src.closing_qty), flt(src.closing_value), flt(tgt.closing_qty), flt(tgt.closing_value)) == (50, 600, 0, 0),
			f"{src} / {tgt}")

		# ---- F ------------------------------------------------------------------
		iff = _item("_STD-TRV-F", view="YTD")
		for w, sc in ((wh, 10), (wh2, 13)):
			_scv(iff, w, prev, sc)
			_scv(iff, w, cur, sc)
		pack.make_pr(iff, wh, 50, 10, posting_date=d_early)
		se_f = _transfer(iff, 20, wh, wh2, posting_date=d_late)
		scv_f = _scv(iff, wh, cur, 12)
		rows = sorted((e.warehouse, e.std_trans, e.reason_code, flt(e.total_sc), flt(e.total_ac))
			for e in _events(scv_f.name))
		check("F: YTD - the moved units' REV out -40 goes to the target (+40), no REV out to COGS Adjustment",
			(wh, "REV out", "transfer", -40, 0) in rows and (wh2, "LC", "transfer", 0, 40) in rows
			and not any(r[1] == "REV out" and r[2] != "transfer" for r in rows), rows)
		gf = _gl(scv_f.name)
		check("F: the change's GL - no COGS Adjustment, PPV +40, clearing zero",
			cogs_adj not in gf and clearing not in gf and gf.get(ppv) == 40, gf)
		src = _row(iff, wh, cur)
		check("F: the source closes 30 x 12 = 360", (flt(src.closing_qty), flt(src.closing_value)) == (30, 360), src)
		ytd_pool = round(_pool(iff, wh2, prev) + _pool(iff, wh2, cur), 2)
		check("F: the target's variance for the year is 20 x (12 - 13) = -20", ytd_pool == -20, ytd_pool)

		# ---- G ------------------------------------------------------------------
		from periodic_valuation.periodic_standard_cost.engine import StdEngine

		ig = _item("_STD-TRV-G")
		for w, sc in ((wh, 10), (wh2, 13)):
			_scv(ig, w, prev, sc)
			_scv(ig, w, cur, sc)
		pack.make_pr(ig, wh, 50, 10, posting_date=d_early)
		_transfer(ig, 20, wh, wh2, posting_date=d_late)
		pp = frappe.db.get_value("Inventory Period", {"company": pack.COMPANY, "period_year": prev.year,
			"period_month": prev.month})
		StdEngine(pack.COMPANY, ig, wh2).close_period(year=prev.year, month=prev.month, sc=13,
			source=("Inventory Period", pp))
		scv_g = _scv(ig, wh, prev, 11)
		rows = sorted((e.warehouse, e.std_trans, e.reason_code, flt(e.total_sc), flt(e.total_ac),
			(e.period_year, e.period_month)) for e in _events(scv_g.name))
		check("G: correction of the previous month after the target settled it - the source's moved share in the "
			"corrected month, the target's variance in the current month",
			(wh, "REV out", "transfer", -20, 0, (prev.year, prev.month)) in rows
			and (wh2, "LC", "transfer", 0, 20, (cur.year, cur.month)) in rows, rows)
		gg = _gl(scv_g.name)
		check("G: no COGS Adjustment, PPV +20, clearing zero", cogs_adj not in gg and clearing not in gg
			and gg.get(ppv) == 20, gg)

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

		# ---- B ------------------------------------------------------------------
		ib = _item("_STD-TRV-B")
		_scv(ib, wh, cur, 10)
		_scv(ib, wh2, cur, 13)
		pack.make_pr(ib, wh, 100, 10)
		_transfer(ib, 40, wh, wh2)
		_scv(ib, wh, cur, 12)
		pack.open_month_after(cur)
		cp = frappe.db.get_value("Inventory Period", {"company": pack.COMPANY, "period_year": cur.year,
			"period_month": cur.month})
		sett = StdEngine(pack.COMPANY, ib, wh2).close_period(year=cur.year, month=cur.month, sc=13,
			source=("Inventory Period", cp))
		sett = frappe.db.get_value("Inventory Period Settlement", sett.name if hasattr(sett, "name") else sett,
			["ppv_pool", "es_var", "out_var"], as_dict=True)
		check("B: the target's settlement takes the transfer variance - PPV pool -40, all to its ending stock",
			sett and (flt(sett.ppv_pool), flt(sett.es_var), flt(sett.out_var)) == (-40, -40, 0), sett)
	finally:
		frappe.db.rollback(save_point="std_transfer_reval")
		del ITEMS[:]
