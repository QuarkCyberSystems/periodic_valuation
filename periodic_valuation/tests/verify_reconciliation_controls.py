"""DR-69: the controls behind the reconciliation gate, and the repair of the
three UAT conditions (badiav16, 15/10/2026). Run:
bench --site <site> execute periodic_valuation.tests.verify_reconciliation_controls.run

  1  an inventory account cannot change while an item it values holds stock
     (Item; Company); it can while the item holds none
  2  repair, condition A: a stock leg posted to another asset account moves to
     the item's inventory account (kernel-tagged, reason account_transfer)
  3  repair, condition B: a settlement of the OPEN month is reversed
  4  repair, condition C: a balance that drifted from its events is rebuilt
  5  after the repair the gate reconciles every open month
  6  an OPEN-month transfer is dated by the period machine, not the calendar:
     with the calendar past the open month it posts on the open period's last
     day, never into a month with no period (design-conformance R062)
  7  a second run moves nothing again (each pair's earlier transfers count)
  8  ...per month: one pair misrouted +200 in one month and -40 in the next is
     not re-moved by a second run (the earlier moves are matched month by month)
  9  ...and after the period rolls: once the previous month has closed, its
     transfers still match the legs they moved (both fold into the open month),
     so a run after the roll posts nothing again (chief review A-M1)
 10  a pair never moved is moved even when its legs net to zero across months:
     +200 in the previous month and -200 in the open month are each moved on
     the first run (design-conformance R085)
 11  cumulative, as the gate measures: a leg of a month since closed, moved into
     the month then OPEN, then the period rolls and the pair gains a new leg -
     the next run leaves every open month's net on the wrong account at zero
     (chief review A3-M1)

Savepoint-rolled-back; run on the throwaway site.
"""

import traceback

import frappe
from frappe.utils import add_days, add_months, flt, get_first_day, get_last_day, getdate, nowdate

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
		raise Exception("Reconciliation control failures: " + "; ".join(c[0] for c in failed))


def _refusal(fn):
	frappe.db.savepoint("rc_refusal")
	try:
		fn()
		return ""
	except frappe.ValidationError as e:
		frappe.clear_last_message()
		return str(e) or "refused"
	finally:
		frappe.db.rollback(save_point="rc_refusal")


def _gates():
	from periodic_valuation.shared.period_close import run_reconciliation_gate

	return {p: flt(run_reconciliation_gate(frappe.get_doc("Inventory Period", p))["discrepancy"], 2)
		for p in frappe.get_all("Inventory Period", filters={"company": pack.COMPANY,
			"status": ("in", ("OPEN", "PREV_OPEN_UNSETTLED"))}, pluck="name")}


def _run():
	from periodic_valuation.overrides.account_guard import guard_inventory_account
	from periodic_valuation.periodic_standard_cost.engine import StdEngine

	today = getdate(nowdate())
	day1 = get_first_day(today)
	prev = add_months(day1, -1)
	frappe.db.savepoint("recon_controls")
	try:
		wh, _ = pack.ensure_company()
		pp = pack.make_period(prev.year, prev.month, "PREV_OPEN_UNSETTLED")
		cp = pack.make_period(today.year, today.month, "OPEN")
		# only this suite's two months are open: a committed suite run earlier on the site (uat_std_pack) can
		# leave a later month OPEN, which the repair would then take as the open month (rolled back below)
		for other_open in frappe.get_all("Inventory Period", filters={"company": pack.COMPANY,
				"status": ("in", ("OPEN", "PREV_OPEN_UNSETTLED")), "name": ("not in", (pp, cp))}, pluck="name"):
			frappe.db.set_value("Inventory Period", other_open, "status", "SETTLED_FROZEN", update_modified=False)
		frappe.db.set_single_value("Buying Settings", "maintain_same_rate", 0)
		a = pack.acct()
		other = pack.make_acc("_DR69 Fixtures", "Asset")

		# ---- 1: account lock ------------------------------------------------------
		held = pack.std_item("_DR69-HELD")
		pack.scv_release(held, prev.year, prev.month, 10)
		pack.make_pr(held, wh, 5, 10, posting_date=str(add_days(prev, 1)))
		empty = pack.std_item("_DR69-EMPTY")

		def set_item_account(item, account):
			# the guard as a save of this change would run it
			doc = frappe.get_doc("Item", item)
			doc._doc_before_save = frappe.get_doc("Item", item)
			rows = [r for r in doc.item_defaults if r.company == pack.COMPANY]
			if rows:
				rows[0].default_inventory_account = account
			else:
				doc.append("item_defaults", {"company": pack.COMPANY, "default_inventory_account": account})
			guard_inventory_account(doc)

		msg = _refusal(lambda: set_item_account(held, other))
		check("1: an item's inventory account cannot change while it holds stock", "cannot change" in msg, msg)
		check("1: it can change while the item holds none", not _refusal(lambda: set_item_account(empty, other)))
		def company_change():
			c = frappe.get_doc("Company", pack.COMPANY)
			c.default_inventory_account = other
			c.save(ignore_permissions=True)
		msg = _refusal(company_change)
		check("1: the company's default inventory account cannot change while an item holds stock",
			"cannot change" in msg, msg)

		# ---- 2-4: the three conditions -----------------------------------------------
		base = _gates()
		# A: a stock leg on another asset account (the account setup changed while stocked)
		ma = pack.std_item("_DR69-MISROUTED")
		pack.scv_release(ma, prev.year, prev.month, 20)
		pra = pack.make_pr(ma, wh, 10, 20, posting_date=str(add_days(prev, 2)))
		frappe.db.sql("""UPDATE `tabGL Entry` SET account = %s WHERE voucher_no = %s AND account = %s""",
			(other, pra.name, a.stock))
		# B: a settlement of the OPEN month (made before DR-69: carry dated into a month with no period)
		mb = pack.std_item("_DR69-OPENSETT")
		pack.scv_release(mb, today.year, today.month, 10)
		pack.make_pr(mb, wh, 10, 12, posting_date=str(day1))
		frappe.db.set_value("Inventory Period", cp, "status", "PREV_OPEN_UNSETTLED", update_modified=False)
		frappe.db.set_value("Inventory Period", pp, "status", "SETTLED_FROZEN", update_modified=False)
		sb = StdEngine(pack.COMPANY, mb).close_period(year=today.year, month=today.month, sc=10,
			source=("Inventory Period", cp))
		frappe.db.set_value("Inventory Period", cp, "status", "OPEN", update_modified=False)
		frappe.db.set_value("Inventory Period", pp, "status", "PREV_OPEN_UNSETTLED", update_modified=False)
		# C: a balance that drifted from its events
		mc = pack.std_item("_DR69-DRIFT")
		pack.scv_release(mc, prev.year, prev.month, 30)
		pack.make_pr(mc, wh, 4, 30, posting_date=str(add_days(prev, 3)))
		crow = frappe.db.get_value("Inventory Period Balance", {"company": pack.COMPANY, "item_code": mc,
			"period_year": today.year, "period_month": today.month})
		frappe.db.set_value("Inventory Period Balance", crow, {"closing_value": 999, "carryover_value": 999 - 120},
			update_modified=False)
		broken = _gates()

		from periodic_valuation.patches.v1_0 import dr69_reconcile_open_periods

		dr69_reconcile_open_periods.execute()
		after = _gates()
		moved = frappe.get_all("Inventory Valuation Event", filters={"item_code": ma, "reason_code": "account_transfer"},
			pluck="name")
		gl_moved = frappe.get_all("GL Entry", filters={"valuation_event_id": ("in", moved or [""]), "is_cancelled": 0},
			fields=["account", "debit", "credit"])
		check("2: the misrouted stock leg moves to the inventory account (kernel-tagged transfer)",
			len(moved) == 1 and sorted((g.account, flt(g.debit) - flt(g.credit)) for g in gl_moved)
			== sorted([(a.stock, 200.0), (other, -200.0)]), str(gl_moved))
		check("3: the OPEN-month settlement is reversed",
			frappe.db.get_value("Inventory Period Settlement", sb.name, "cancelled") == 1)
		check("4: the drifted balance is rebuilt from its events (4 x 30)",
			flt(frappe.db.get_value("Inventory Period Balance", crow, "closing_value"), 2) == 120.0)
		check("5: the gate reconciles every open month after the repair",
			broken != base and all(abs(v - base[k]) < 0.01 for k, v in after.items()),
			f"base {base} broken {broken} after {after}")

		# ---- 7: a second run moves nothing again ------------------------------------
		# the transfer step itself, not the whole repair: the repair's own rollback (a discrepancy grew) would
		# hide a second transfer, and a site with an unrelated opposite discrepancy would commit it
		periods = [frappe.get_doc("Inventory Period", n) for n in (pp, cp)]
		frappe.db.savepoint("dr69_second_transfer")
		try:
			dr69_reconcile_open_periods._transfer_misrouted_stock(pack.COMPANY, periods, {pp: [], cp: []})
			again = frappe.get_all("Inventory Valuation Event", filters={"item_code": ma,
				"reason_code": "account_transfer"}, pluck="name")
		finally:
			frappe.db.rollback(save_point="dr69_second_transfer")
		check("7: a second transfer step moves the misrouted leg no second time", sorted(again) == sorted(moved),
			(moved, again))

		# ---- 8: opposite moves of one pair in two months ------------------------------
		mm = pack.std_item("_DR69-MIXED")
		pack.scv_release(mm, prev.year, prev.month, 20)
		prm = pack.make_pr(mm, wh, 10, 20, posting_date=str(add_days(prev, 2)))
		dnm = pack.make_dn(mm, wh, 2)
		for voucher in (prm.name, dnm.name):
			frappe.db.sql("""UPDATE `tabGL Entry` SET account = %s WHERE voucher_no = %s AND account = %s""",
				(other, voucher, a.stock))
		dr69_reconcile_open_periods.execute()
		first = sorted(frappe.get_all("Inventory Valuation Event", filters={"item_code": mm,
			"reason_code": "account_transfer"}, pluck="name"))
		frappe.db.savepoint("dr69_mixed_second")
		try:
			dr69_reconcile_open_periods._transfer_misrouted_stock(pack.COMPANY, periods, {pp: [], cp: []})
			second = sorted(frappe.get_all("Inventory Valuation Event", filters={"item_code": mm,
				"reason_code": "account_transfer"}, pluck="name"))
		finally:
			frappe.db.rollback(save_point="dr69_mixed_second")
		check("8: a pair moved +200 and -40 in two months is moved once, and not again on a second run",
			len(first) == 2 and second == first, (first, second))

		# ---- 9: after the period rolls ---------------------------------------------
		before_roll = {i: sorted(frappe.get_all("Inventory Valuation Event", filters={"item_code": i,
			"reason_code": "account_transfer"}, pluck="name")) for i in (ma, mm)}
		frappe.db.savepoint("dr69_after_roll")
		try:
			frappe.db.set_value("Inventory Period", pp, "status", "SETTLED_FROZEN", update_modified=False)
			dr69_reconcile_open_periods._transfer_misrouted_stock(pack.COMPANY,
				[frappe.get_doc("Inventory Period", cp)], {cp: []})
			after_roll = {i: sorted(frappe.get_all("Inventory Valuation Event", filters={"item_code": i,
				"reason_code": "account_transfer"}, pluck="name")) for i in (ma, mm)}
		finally:
			frappe.db.rollback(save_point="dr69_after_roll")
		check("9: after the previous month closes, a run moves neither pair again", after_roll == before_roll,
			(before_roll, after_roll))

		# ---- 10: a never-moved pair whose legs net to zero ------------------------------
		mz = pack.std_item("_DR69-NETZERO")
		pack.scv_release(mz, prev.year, prev.month, 20)
		prz = pack.make_pr(mz, wh, 10, 20, posting_date=str(add_days(prev, 2)))
		dnz = pack.make_dn(mz, wh, 10)
		for voucher in (prz.name, dnz.name):
			frappe.db.sql("""UPDATE `tabGL Entry` SET account = %s WHERE voucher_no = %s AND account = %s""",
				(other, voucher, a.stock))
		frappe.db.savepoint("dr69_net_zero")
		try:
			dr69_reconcile_open_periods._transfer_misrouted_stock(pack.COMPANY, periods, {pp: [], cp: []})
			zt = frappe.get_all("Inventory Valuation Event", filters={"item_code": mz, "reason_code": "account_transfer"},
				fields=["period_month"])
		finally:
			frappe.db.rollback(save_point="dr69_net_zero")
		check("10: a never-moved pair netting to zero (+200 / -200 in two months) has each leg moved on the first run",
			sorted(t.period_month for t in zt) == sorted([prev.month, today.month]), str(zt))

		# ---- 11: a three-month roll, then a new leg -------------------------------------
		prev2 = add_months(day1, -2)
		frappe.db.savepoint("dr69_three_month_roll")
		try:
			p2 = pack.make_period(prev2.year, prev2.month, "PREV_OPEN_UNSETTLED")
			frappe.db.set_value("Inventory Period", pp, "status", "OPEN", update_modified=False)
			frappe.db.set_value("Inventory Period", cp, "status", "SETTLED_FROZEN", update_modified=False)
			mr = pack.std_item("_DR69-ROLL")
			pack.scv_release(mr, prev2.year, prev2.month, 20)
			prr = pack.make_pr(mr, wh, 10, 20, posting_date=str(add_days(prev2, 2)))
			frappe.db.sql("""UPDATE `tabGL Entry` SET account = %s WHERE voucher_no = %s AND account = %s""",
				(other, prr.name, a.stock))
			# the leg's month closes; the first run moves it into the month then OPEN
			frappe.db.set_value("Inventory Period", p2, "status", "SETTLED_FROZEN", update_modified=False)
			dr69_reconcile_open_periods._transfer_misrouted_stock(pack.COMPANY, [frappe.get_doc("Inventory Period", pp)],
				{pp: []})
			# the period rolls: that month is previous-open, this month opens; the pair gains a leg (-40 this month)
			frappe.db.set_value("Inventory Period", pp, "status", "PREV_OPEN_UNSETTLED", update_modified=False)
			frappe.db.set_value("Inventory Period", cp, "status", "OPEN", update_modified=False)
			dnr = pack.make_dn(mr, wh, 2)
			frappe.db.sql("""UPDATE `tabGL Entry` SET account = %s WHERE voucher_no = %s AND account = %s""",
				(other, dnr.name, a.stock))
			dr69_reconcile_open_periods._transfer_misrouted_stock(pack.COMPANY,
				[frappe.get_doc("Inventory Period", n) for n in (pp, cp)], {pp: [], cp: []})

			def net_on_other(upto):
				return flt(frappe.db.sql("""SELECT COALESCE(SUM(g.debit - g.credit), 0) FROM `tabGL Entry` g
					JOIN `tabInventory Valuation Event` e ON e.name = g.valuation_event_id
					WHERE e.item_code = %s AND g.account = %s AND g.is_cancelled = 0 AND g.posting_date <= %s""",
					(mr, other, get_last_day(upto)))[0][0], 2)

			nets = {"previous": net_on_other(prev), "open": net_on_other(day1)}
		finally:
			frappe.db.rollback(save_point="dr69_three_month_roll")
		check("11: after a three-month roll and a new leg, every open month nets to zero on the wrong account",
			nets == {"previous": 0.0, "open": 0.0}, nets)

		# ---- 6: an OPEN-month transfer, with the calendar past the open month ---------
		mo = pack.std_item("_DR69-MISROUTED-OPEN")
		pack.scv_release(mo, today.year, today.month, 20)
		pro = pack.make_pr(mo, wh, 3, 20, posting_date=str(day1))
		frappe.db.sql("""UPDATE `tabGL Entry` SET account = %s WHERE voucher_no = %s AND account = %s""",
			(other, pro.name, a.stock))
		import frappe.utils as fu

		real_nowdate = fu.nowdate
		ahead = lambda: str(add_months(day1, 1))  # noqa: E731 - the calendar has moved into a month with no period
		fu.nowdate = ahead
		# a module-level `nowdate` in the repair (as before R062) is moved too, so the old dating fails here
		own = getattr(dr69_reconcile_open_periods, "nowdate", None)
		if own:
			dr69_reconcile_open_periods.nowdate = ahead
		try:
			dr69_reconcile_open_periods.execute()
		finally:
			fu.nowdate = real_nowdate
			if own:
				dr69_reconcile_open_periods.nowdate = own
		t = frappe.get_all("Inventory Valuation Event", filters={"item_code": mo, "reason_code": "account_transfer"},
			fields=["name", "posting_date", "period_year", "period_month"])
		last_day = get_last_day(day1)
		check("6: the OPEN-month transfer posts on the open period's last day, not the calendar's today",
			len(t) == 1 and getdate(t[0].posting_date) == getdate(last_day)
			and (t[0].period_year, t[0].period_month) == (today.year, today.month), str(t))
	finally:
		frappe.db.rollback(save_point="recon_controls")
