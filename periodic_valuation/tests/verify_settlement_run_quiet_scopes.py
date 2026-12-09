"""Client ticket TSK-2026-01150, reopened 07/12/2026: a company-wide
September Settlement Run on badiav16 reported "No RELEASED Item Standard Cost
Version covers 2026-09-01" for every item first used in October, and after a
September cost was released for one of them (MH S53), "Nothing to settle ...
no quantity basis" - each in a red "No Standard Cost" pop-up, though the run
completed. Run:
bench --site <site> execute periodic_valuation.tests.verify_settlement_run_quiet_scopes.run

Five items in one item group, run for the previous month by item group:
  A  received in the month - settled
  B  first used in the current month, no cost version for the previous one
  C  a cost version for the previous month and no movement (S53's case)
  D  received in the month, its settlement fails
  E  quiet like C but with a variance in its pool

  1  the run completes and settles A only; B, C and E are passed over without
     a cost lookup, D's failure is recorded
  2  Remarks: D's failure; one line naming the quiet scopes; E's open pool
  3  the user sees ONE message - the run's summary - and no "No RELEASED"
     or "Nothing to settle" pop-up
  4  a run for B alone completes with nothing settled and says so

Savepoint-rolled-back; run on the throwaway site.
"""

import json
import traceback

import frappe
from frappe.utils import add_days, add_months, flt, get_first_day, getdate, nowdate

from periodic_valuation.tests import uat_std_pack as pack

CHECKS = []
GROUP = "_SRUN Quiet Test"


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
		raise Exception("Settlement Run quiet-scope failures: " + "; ".join(c[0] for c in failed))


def _item(code):
	it = pack.std_item(code)
	frappe.db.set_value("Item", it, "item_group", GROUP)
	frappe.db.set_value("Item", it, "valuation_includes_warehouse", 0)
	return it


def _messages(since):
	out = []
	for m in frappe.local.message_log[since:]:
		if isinstance(m, str):
			try:
				m = json.loads(m)
			except ValueError:
				m = {"message": m}
		out.append(frappe._dict(m))
	return out


def _run_doc(prev, **scope):
	doc = frappe.get_doc({"doctype": "Inventory Period Settlement Run", "company": pack.COMPANY,
		"period_year": prev.year, "period_month": prev.month, "run_type": "INITIAL_CLOSE", **scope})
	doc.insert(ignore_permissions=True)
	return doc


def _run():
	from periodic_valuation.periodic_standard_cost.engine import StdEngine

	cur = get_first_day(getdate(nowdate()))
	prev = add_months(cur, -1)
	wh, _wh2 = pack.ensure_company()
	if not frappe.db.exists("Item Group", GROUP):
		frappe.get_doc({"doctype": "Item Group", "item_group_name": GROUP,
			"parent_item_group": frappe.db.get_value("Item Group", {"is_group": 1, "parent_item_group": ("in", ("", None))})
				or "All Item Groups"}).insert(ignore_permissions=True)
	frappe.db.commit()
	frappe.db.savepoint("srun_quiet")
	original_close = StdEngine.close_period
	original_ppv = StdEngine.pool_ppv
	try:
		pack.make_period(prev.year, prev.month, "PREV_OPEN_UNSETTLED")
		pack.make_period(cur.year, cur.month, "OPEN")
		a, b, c, d, e = (_item(f"_SRUN-Q-{x}") for x in "ABCDE")
		for it in (a, c, d, e):
			pack.scv_release(it, prev.year, prev.month, 10)
		pack.scv_release(b, cur.year, cur.month, 10)
		pack.make_pr(a, wh, 10, 12, posting_date=str(add_days(prev, 2)))
		pack.make_pr(d, wh, 3, 10, posting_date=str(add_days(prev, 2)))
		pack.make_pr(b, wh, 5, 10)

		def failing_close(self, **kw):
			if self.item_code == d:
				frappe.throw("D cannot settle in this test", title="Test Failure")
			return original_close(self, **kw)

		def pool_with_variance(self, year, month, before=None):
			return 7.0 if self.item_code == e else original_ppv(self, year, month, before)

		StdEngine.close_period = failing_close
		StdEngine.pool_ppv = pool_with_variance
		srun = _run_doc(prev, item_group=GROUP)
		since = len(frappe.local.message_log)
		srun.submit()
		srun.reload()
		said = _messages(since)

		live = lambda it: frappe.db.exists("Inventory Period Settlement", {"item_code": it, "period_year": prev.year,
			"period_month": prev.month, "cancelled": 0})
		check("1: the run completes and settles A only", srun.status == "Completed" and srun.scopes_settled == 1
			and live(a) and not any(live(x) for x in (b, c, d, e)),
			(srun.status, srun.scopes_settled, [x for x in (a, b, c, d, e) if live(x)]))
		remarks = srun.remarks or ""
		month = f"{prev.year}-{prev.month:02d}"
		check("2: Remarks record D's failure", f"{d}: FAILED - D cannot settle in this test" in remarks, remarks)
		quiet_line = [x for x in remarks.splitlines() if x.startswith(f"Nothing to settle in {month}")]
		check("2: one Remarks line names the quiet scopes B, C and E",
			len(quiet_line) == 1 and all(x in quiet_line[0] for x in (b, c, e)) and a not in quiet_line[0]
			and d not in quiet_line[0], remarks)
		check("2: Remarks name E's variance that stays open", any(e in x and "stays open" in x
			for x in remarks.splitlines() if not x.startswith("Nothing to settle")), remarks)
		check("2: no cost-version error anywhere in Remarks", "No RELEASED" not in remarks, remarks)
		text = " ".join(str(m.get("message")) for m in said)
		check("3: the user sees one message, the run's summary", len(said) == 1
			and str(said[0].get("title") or "").startswith("Settlement Run"), [m.get("title") for m in said])
		check("3: the summary counts settled, passed over and failed",
			"1 scope(s) settled" in text and "3 scope(s) had nothing to settle" in text
			and "1 scope(s) could not be settled" in text and "D cannot settle in this test" in text, text)
		check("3: no 'No RELEASED' or 'Nothing to settle' pop-up",
			"No RELEASED" not in text and "no quantity basis" not in text, text)

		StdEngine.close_period = original_close
		StdEngine.pool_ppv = original_ppv
		solo = _run_doc(prev, item_code=b)
		since = len(frappe.local.message_log)
		solo.submit()
		solo.reload()
		said = _messages(since)
		text = " ".join(str(m.get("message")) for m in said)
		check("4: a run for B alone completes with nothing settled",
			solo.status == "Completed" and solo.scopes_settled == 0 and not live(b), (solo.status, solo.scopes_settled))
		check("4: ...and says B had nothing to settle, with no cost-version error",
			len(said) == 1 and "1 scope(s) had nothing to settle" in text and "No RELEASED" not in text, text)
	finally:
		StdEngine.close_period = original_close
		StdEngine.pool_ppv = original_ppv
		frappe.db.rollback(save_point="srun_quiet")
