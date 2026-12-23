"""A standard-cost period balance splits its Reval Value by what each
revaluation revalued (client ticket TSK-2026-01155, 29/11/2026, MH S65: the
change 200 -> 300 showed one net 9,500; expected +8,000 on the 80 carried in,
+2,000 on the 20 received, -500 on the 5 issued). Run:
bench --site <site> execute periodic_valuation.tests.verify_std_revaluation_split.run

  1  MTD: 80 carried in, 20 received, 5 issued, standard 200 -> 300:
     Beginning +8,000, Receipt +2,000, Issue -500, and the four parts add up
     to Reval Value
  2  YTD: the year is the item's period (DR-74 ruling), so stock received
     earlier in the year is revalued as the year's receipts; the four parts
     add up and the YTD fields sum the year's months
  3  the patch fills rows written before (fields cleared, patch run, same
     figures)

Savepoint-rolled-back; run on the throwaway site.
"""

import traceback

import frappe
from frappe.utils import add_days, add_months, flt, get_first_day, getdate, nowdate

from periodic_valuation.tests import uat_std_pack as pack

CHECKS = []
SPLIT = ("reval_beginning_value", "reval_receipt_value", "reval_issue_value", "reval_other_value")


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
		raise Exception("STD revaluation split failures: " + "; ".join(c[0] for c in failed))


def _row(item, d):
	return frappe.db.get_value("Inventory Period Balance", {"company": pack.COMPANY, "item_code": item,
		"period_year": d.year, "period_month": d.month},
		["name", "reval_value", *SPLIT, "ytd_reval_value", *(f"ytd_{f}" for f in SPLIT)], as_dict=True)


def _scenario(code, view, wh, prev, cur):
	it = pack.std_item(code, view=view)
	pack.scv_release(it, prev.year, prev.month, 200)
	pack.make_pr(it, wh, 80, 200, posting_date=str(add_days(prev, 2)))
	pack.scv_release(it, cur.year, cur.month, 200)
	pack.make_pr(it, wh, 20, 200, posting_date=str(cur))
	pack.make_dn(it, wh, 5, posting_date=str(cur))
	pack.scv_release(it, cur.year, cur.month, 300)
	return it


def _split_ok(r):
	return r and abs(sum(flt(r[f]) for f in SPLIT) - flt(r.reval_value)) < 0.01


def _run():
	today = getdate(nowdate())
	cur = get_first_day(today)
	prev = add_months(cur, -1)
	wh, _ = pack.ensure_company()
	frappe.db.commit()
	frappe.db.savepoint("std_reval_split")
	try:
		pp = pack.make_period(prev.year, prev.month, "PREV_OPEN_UNSETTLED")
		cp = pack.make_period(cur.year, cur.month, "OPEN")
		# only this suite's two months are open: a committed suite run earlier on the site (uat_std_pack) can leave a
		# later month OPEN, where the release would then write its split (rolled back with the savepoint)
		for other_open in frappe.get_all("Inventory Period", filters={"company": pack.COMPANY,
				"status": ("in", ("OPEN", "PREV_OPEN_UNSETTLED")), "name": ("not in", (pp, cp))}, pluck="name"):
			frappe.db.set_value("Inventory Period", other_open, "status", "SETTLED_FROZEN", update_modified=False)

		# ---- 1 ------------------------------------------------------------------
		it = _scenario("_STD-REVSPLIT-MTD", "MTD", wh, prev, cur)
		r = _row(it, cur)
		got = (flt(r.reval_beginning_value), flt(r.reval_receipt_value), flt(r.reval_issue_value))
		check("1: MTD - Beginning +8,000, Receipt +2,000, Issue -500", got == (8000, 2000, -500), f"{got} other {r.reval_other_value}")
		check("1: MTD - the four parts add up to Reval Value", _split_ok(r), r)

		# ---- 2 ------------------------------------------------------------------
		yt = _scenario("_STD-REVSPLIT-YTD", "YTD", wh, prev, cur)
		r = _row(yt, cur)
		p = _row(yt, prev)
		# a YTD item's period is its fiscal year (DR-74 ruling): the 80 received
		# earlier in the year are the year's receipts, not its beginning balance
		want = (8000, 2000, -500) if prev.year != cur.year else (0, 10000, -500)
		got = (flt(r.reval_beginning_value), flt(r.reval_receipt_value), flt(r.reval_issue_value))
		check(f"2: YTD - the year's split: Beginning {want[0]:+,}, Receipt {want[1]:+,}, Issue {want[2]:+,}",
			got == want, f"{got} other {r.reval_other_value}")
		check("2: YTD - the four parts add up to Reval Value", _split_ok(r), r)
		ytd_ok = all(abs(flt(r[f"ytd_{f}"]) - (flt(r[f]) + (flt(p[f]) if prev.year == cur.year else 0))) < 0.01 for f in SPLIT)
		check("2: YTD - the YTD fields sum the year's months", ytd_ok,
			{f: (r[f"ytd_{f}"], r[f], p and p[f]) for f in SPLIT})

		# ---- 3 ------------------------------------------------------------------
		before = {f: flt(_row(it, cur)[f]) for f in SPLIT}
		frappe.db.sql(f"""update `tabInventory Period Balance` set {", ".join(f"{f} = 0" for f in SPLIT)}
			where company = %s and item_code in (%s, %s)""", (pack.COMPANY, it, yt))
		from periodic_valuation.patches.v1_0.std_revaluation_split import execute

		execute()
		after = {f: flt(_row(it, cur)[f]) for f in SPLIT}
		check("3: the patch fills existing rows with the same figures", before == after, f"{before} vs {after}")
	finally:
		frappe.db.rollback(save_point="std_reval_split")
