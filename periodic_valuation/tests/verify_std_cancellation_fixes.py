"""Two standard-cost Cancellation defects found while testing warehouse
transfers (client ticket TSK-2026-01165, 01/12/2026). Run:
bench --site <site> execute periodic_valuation.tests.verify_std_cancellation_fixes.run

  1  a receipt dated in the previous open month (standard 12 then, 15 now,
     so it carries a +60 bridge into this month) cancelled this month: this
     month's balance ends at 0 / 0 - before, the bridge's reversal was
     counted with the wrong sign and 120 stayed on a zero quantity
  2  a two-row Material Issue's Cancellation reverses each row once - before,
     its first row reversed both and the second was refused ("already
     reversed")

Savepoint-rolled-back; run on the throwaway site.
"""

import traceback

import frappe
from frappe.utils import add_days, add_months, flt, get_first_day, getdate, nowdate

from periodic_valuation.tests import uat_std_pack as pack

CHECKS = []


def check(label, ok, detail=""):
	CHECKS.append((label, bool(ok)))
	print(("PASS " if ok else "FAIL ") + label + (f" - {detail}" if detail and not ok else ""))


def run():
	try:
		_run()
	except Exception:
		traceback.print_exc()
		raise
	failed = [c for c in CHECKS if not c[1]]
	print(f"\n{len(CHECKS) - len(failed)}/{len(CHECKS)} checks passed")
	if failed:
		raise Exception("STD cancellation fixes failures: " + "; ".join(c[0] for c in failed))


def _row(item, d):
	return frappe.db.get_value("Inventory Period Balance", {"company": pack.COMPANY, "item_code": item,
		"period_year": d.year, "period_month": d.month}, ["closing_qty", "closing_value"], as_dict=True)


def _run():
	from periodic_valuation.periodic_moving_average.cancellation import make_cancellation

	cur = get_first_day(getdate(nowdate()))
	prev = add_months(cur, -1)
	wh, _ = pack.ensure_company()
	frappe.db.commit()
	frappe.db.savepoint("std_cx_fixes")
	try:
		pack.make_period(prev.year, prev.month, "PREV_OPEN_UNSETTLED")
		pack.make_period(cur.year, cur.month, "OPEN")

		# ---- 1 ------------------------------------------------------------------
		it = pack.std_item("_STD-CXFIX-BRIDGE")
		pack.scv_release(it, prev.year, prev.month, 12)
		pack.scv_release(it, cur.year, cur.month, 15)
		pr = pack.make_pr(it, wh, 20, 12, posting_date=str(add_days(prev, 3)))
		r = _row(it, cur)
		check("1: the previous-month receipt shows this month at 20 x 15 = 300", (flt(r.closing_qty), flt(r.closing_value)) == (20, 300), r)
		cx = frappe.get_doc("Purchase Receipt", make_cancellation("Purchase Receipt", pr.name))
		cx.submit()
		r = _row(it, cur)
		check("1: cancelled this month - this month's balance ends at 0 / 0", (flt(r.closing_qty), flt(r.closing_value)) == (0, 0), r)

		# ---- 2 ------------------------------------------------------------------
		mi = pack.std_item("_STD-CXFIX-ROWS")
		pack.scv_release(mi, cur.year, cur.month, 10)
		pack.make_pr(mi, wh, 30, 10)
		se = frappe.get_doc({"doctype": "Stock Entry", "stock_entry_type": "Material Issue", "company": pack.COMPANY,
			"posting_date": nowdate(), "set_posting_time": 1,
			"items": [{"item_code": mi, "qty": 5, "s_warehouse": wh}, {"item_code": mi, "qty": 7, "s_warehouse": wh}]})
		se.insert(ignore_permissions=True)
		se.submit()
		msg = ""
		try:
			cx = frappe.get_doc("Stock Entry", make_cancellation("Stock Entry", se.name))
			cx.submit()
		except frappe.ValidationError as e:
			msg = str(e)
		r = _row(mi, cur)
		check("2: a two-row Material Issue's Cancellation reverses each row once (30 back)",
			not msg and flt(r.closing_qty) == 30, msg or r)
	finally:
		frappe.db.rollback(save_point="std_cx_fixes")
