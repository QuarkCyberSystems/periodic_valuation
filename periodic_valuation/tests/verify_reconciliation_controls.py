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
     (chief review A3-M1); 13 the same with the new leg in the previous month,
     14 with a Create Cancellation of the moved receipt (the real trigger)
 12  a company-scope item whose legs carry a warehouse and none (settlement-family
     events) is moved without failing (chief review A4-M1)
 15  the lock of check 1 on every other record that decides an inventory account
     (design-conformance R056): the Item Default of an Item Group and of a Brand,
     and the per-warehouse tables of an Item and of an Item Group. Each is saved
     as a user saves it, so the hook is tested with the rule. A stocked item
     cannot move to an Item Group or Brand with another inventory account either;
     to one with the same account it can
 16  Item Settlement View Change settles what it can and refuses an item with
     movements in the OPEN month (design-conformance R059); the previous
     settlement's carry there is not a movement
 17  the repair is rolled back for the company, every step of it, when any one
     open month's discrepancy grows - even while the other month's shrinks
     (design-conformance R065)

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


def _attempt(fn):
	"""Like _refusal, but what a successful call wrote stays."""
	frappe.db.savepoint("rc_attempt")
	try:
		fn()
		return ""
	except frappe.ValidationError as e:
		frappe.clear_last_message()
		frappe.db.rollback(save_point="rc_attempt")
		return str(e) or "refused"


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

		_account_tables(wh)
		_view_change(wh, today, prev)
		_repair_rolled_back(wh, a, other, today, prev, pp, cp)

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
			zt = {r.period_month: flt(r.v, 2) for r in frappe.db.sql("""SELECT e.period_month, SUM(g.debit - g.credit) v
				FROM `tabInventory Valuation Event` e JOIN `tabGL Entry` g ON g.valuation_event_id = e.name
				WHERE e.item_code = %s AND e.reason_code = 'account_transfer' AND g.account = %s AND g.is_cancelled = 0
				GROUP BY e.period_month""", (mz, a.stock), as_dict=True)}
		finally:
			frappe.db.rollback(save_point="dr69_net_zero")
		check("10: a never-moved pair netting to zero has each leg moved on the first run: +200 previous, -200 open",
			zt == {prev.month: 200.0, today.month: -200.0}, str(zt))

		# ---- 11, 13, 14: a three-month roll, then a new leg ------------------------------
		prev2 = add_months(day1, -2)

		def three_month_roll(code, new_leg):
			"""A leg of a month since closed is moved into the month then OPEN; the period rolls; `new_leg(item,
			receipt)` adds a leg; the next run must leave every open month's net on the wrong account at zero."""
			frappe.db.savepoint("dr69_three_month_roll")
			try:
				p2 = pack.make_period(prev2.year, prev2.month, "PREV_OPEN_UNSETTLED")
				frappe.db.set_value("Inventory Period", pp, "status", "OPEN", update_modified=False)
				frappe.db.set_value("Inventory Period", cp, "status", "SETTLED_FROZEN", update_modified=False)
				mr = pack.std_item(code)
				pack.scv_release(mr, prev2.year, prev2.month, 20)
				prr = pack.make_pr(mr, wh, 10, 20, posting_date=str(add_days(prev2, 2)))
				frappe.db.sql("""UPDATE `tabGL Entry` SET account = %s WHERE voucher_no = %s AND account = %s""",
					(other, prr.name, a.stock))
				frappe.db.set_value("Inventory Period", p2, "status", "SETTLED_FROZEN", update_modified=False)
				dr69_reconcile_open_periods._transfer_misrouted_stock(pack.COMPANY,
					[frappe.get_doc("Inventory Period", pp)], {pp: []})
				frappe.db.set_value("Inventory Period", pp, "status", "PREV_OPEN_UNSETTLED", update_modified=False)
				frappe.db.set_value("Inventory Period", cp, "status", "OPEN", update_modified=False)
				new_leg(mr, prr)
				dr69_reconcile_open_periods._transfer_misrouted_stock(pack.COMPANY,
					[frappe.get_doc("Inventory Period", n) for n in (pp, cp)], {pp: [], cp: []})

				def net_on_other(upto):
					return flt(frappe.db.sql("""SELECT COALESCE(SUM(g.debit - g.credit), 0) FROM `tabGL Entry` g
						JOIN `tabInventory Valuation Event` e ON e.name = g.valuation_event_id
						WHERE e.item_code = %s AND g.account = %s AND g.is_cancelled = 0 AND g.posting_date <= %s""",
						(mr, other, get_last_day(upto)))[0][0], 2)

				return {"previous": net_on_other(prev), "open": net_on_other(day1)}
			finally:
				frappe.db.rollback(save_point="dr69_three_month_roll")

		def misrouted_dn(on):
			def leg(item, _receipt):
				dn = pack.make_dn(item, wh, 2, posting_date=str(on) if on else None)
				frappe.db.sql("""UPDATE `tabGL Entry` SET account = %s WHERE voucher_no = %s AND account = %s""",
					(other, dn.name, a.stock))
			return leg

		def cancelled(item, receipt):
			from periodic_valuation.periodic_moving_average.cancellation import make_cancellation

			doc = frappe.get_doc("Purchase Receipt", make_cancellation("Purchase Receipt", receipt.name))
			doc.posting_date, doc.set_posting_time = str(today), 1
			doc.save(ignore_permissions=True)
			doc.submit()

		zero = {"previous": 0.0, "open": 0.0}
		nets = three_month_roll("_DR69-ROLL", misrouted_dn(None))
		check("11: after a three-month roll and a new leg in the open month, every open month nets to zero on the "
			"wrong account", nets == zero, nets)
		nets = three_month_roll("_DR69-ROLL-PREV", misrouted_dn(add_days(prev, 5)))
		check("13: ...and with the new leg in the previous month", nets == zero, nets)
		nets = three_month_roll("_DR69-ROLL-CANCEL", cancelled)
		check("14: ...and with a Create Cancellation of the moved receipt dated in the open month", nets == zero, nets)

		# ---- 12: legs with a warehouse and without one ------------------------------------
		mw = pack.std_item("_DR69-MIXWH")
		pack.scv_release(mw, prev.year, prev.month, 20)
		pw1 = pack.make_pr(mw, wh, 10, 20, posting_date=str(add_days(prev, 2)))
		pw2 = pack.make_pr(mw, wh, 5, 20, posting_date=str(add_days(prev, 3)))
		for voucher in (pw1.name, pw2.name):
			frappe.db.sql("""UPDATE `tabGL Entry` SET account = %s WHERE voucher_no = %s AND account = %s""",
				(other, voucher, a.stock))
		# as a settlement-family event of a company-scope item carries it
		frappe.db.sql("UPDATE `tabInventory Valuation Event` SET warehouse = NULL WHERE source_docname = %s", pw2.name)
		frappe.db.savepoint("dr69_mixed_warehouse")
		try:
			error = None
			try:
				dr69_reconcile_open_periods._transfer_misrouted_stock(pack.COMPANY, periods, {pp: [], cp: []})
			except Exception as exc:
				error = f"{type(exc).__name__}: {exc}"
			moved_mw = flt(frappe.db.sql("""SELECT COALESCE(SUM(g.debit - g.credit), 0) FROM `tabGL Entry` g
				JOIN `tabInventory Valuation Event` e ON e.name = g.valuation_event_id
				WHERE e.item_code = %s AND e.reason_code = 'account_transfer' AND g.account = %s AND g.is_cancelled = 0""",
				(mw, a.stock))[0][0], 2)
		finally:
			frappe.db.rollback(save_point="dr69_mixed_warehouse")
		check("12: legs with a warehouse and without one are moved without failing (300 in all)",
			not error and moved_mw == 300.0, error or moved_mw)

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


def _account_tables(wh):
	"""15 (R056): one stocked item per record that can decide its inventory account."""
	from periodic_valuation.shared.accounts import get_inventory_account

	first = pack.make_acc("_DR69 Stock A", "Asset", "Stock")
	second = pack.make_acc("_DR69 Stock B", "Asset", "Stock")
	root_group = frappe.db.get_value("Item Group", {"is_group": 1, "parent_item_group": ("in", ("", None))})
	frappe.db.savepoint("dr69_account_tables")
	try:
		for n, (doctype, table, level, what) in enumerate((
				("Item Group", "item_group_defaults", {"default_warehouse": wh}, "an Item Group's Item Default"),
				("Brand", "brand_defaults", {"default_warehouse": wh}, "a Brand's Item Default"),
				("Item", "item_default_warehouse_accounts", {"warehouse": wh}, "an Item's per-warehouse account"),
				("Item Group", "item_group_default_warehouse_accounts", {"warehouse": wh},
					"an Item Group's per-warehouse account")), start=1):
			# an Item Group of its own: an account left on a shared group would decide for the next item
			item, group = pack.std_item(f"_DR69-TABLE-{n}"), f"_DR69 Group {n}"
			frappe.get_doc({"doctype": "Item Group", "item_group_name": group, "is_group": 0,
				"parent_item_group": root_group}).insert(ignore_permissions=True)
			frappe.db.set_value("Item", item, "item_group", group)
			record = {"Item": item, "Item Group": group, "Brand": f"_DR69 Brand {n}"}[doctype]
			if doctype == "Brand":
				frappe.get_doc({"doctype": "Brand", "brand": record}).insert(ignore_permissions=True)
				frappe.db.set_value("Item", item, "brand", record)

			def save(account):
				doc = frappe.get_doc(doctype, record)
				doc.set(table, [{"company": pack.COMPANY, "default_inventory_account": account, **level}] if account else [])
				doc.save(ignore_permissions=True)

			# nothing held yet: the account can be set, and the item's stock posts to it
			msg = _attempt(lambda: save(first))
			today = getdate(nowdate())
			pack.scv_release(item, today.year, today.month, 10)
			pr = pack.make_pr(item, wh, 5, 10)
			check(f"15: {what} can be set while its item holds nothing, and the item's stock posts to it",
				not msg and pack.gl_net(voucher_no=pr.name).get(first) == 50.0, msg or pack.gl_net(voucher_no=pr.name))
			changed, cleared = _refusal(lambda: save(second)), _refusal(lambda: save(None))
			check(f"15: {what} can be neither changed nor cleared while its item holds stock",
				all("cannot change" in msg and item in msg for msg in (changed, cleared)), (changed, cleared))
			pack.make_dn(item, wh, 5)
			msg = _attempt(lambda: save(second))
			check(f"15: {what} can change once the stock is out",
				not msg and get_inventory_account(pack.COMPANY, item, wh) == second, msg)

		# the item moved to another Item Group or Brand, instead of the record changed
		for n, (doctype, table, field) in enumerate((("Item Group", "item_group_defaults", "item_group"),
				("Brand", "brand_defaults", "brand")), start=1):
			item, names = pack.std_item(f"_DR69-REGROUP-{n}"), {}
			plain = frappe.get_doc({"doctype": "Item Group", "item_group_name": f"_DR69 Plain Group {n}", "is_group": 0,
				"parent_item_group": root_group}).insert(ignore_permissions=True)
			frappe.db.set_value("Item", item, "item_group", plain.name)   # no account of its own: the record under test decides
			for key, account in (("now", first), ("same", first), ("other", second)):
				names[key] = f"_DR69 {doctype} {key}"
				frappe.get_doc({"doctype": doctype, table: [{"company": pack.COMPANY, "default_inventory_account": account,
					"default_warehouse": wh}], **({"item_group_name": names[key], "is_group": 0,
					"parent_item_group": root_group} if doctype == "Item Group" else {"brand": names[key]})}).insert(
					ignore_permissions=True)

			def move(key):
				doc = frappe.get_doc("Item", item)
				doc.set(field, names[key])
				doc.save(ignore_permissions=True)

			move("now")
			today = getdate(nowdate())
			pack.scv_release(item, today.year, today.month, 10)
			pack.make_pr(item, wh, 5, 10)
			msg = _refusal(lambda: move("other"))
			check(f"15: a stocked item cannot move to {_article(doctype)} with another inventory account",
				"cannot change" in msg and item in msg, msg)
			msg = _attempt(lambda: move("same"))
			check(f"15: ...it can move to one with the same account ({doctype})", not msg, msg)
			issue = pack.make_dn(item, wh, 5)
			check(f"15: ...and its stock leaves the account it was on ({doctype})",
				pack.gl_net(voucher_no=issue.name).get(first) == -50.0, pack.gl_net(voucher_no=issue.name))
			msg = _attempt(lambda: move("other"))
			check(f"15: ...and, with the stock out, to the other one ({doctype})", not msg, msg)
	finally:
		frappe.db.rollback(save_point="dr69_account_tables")


def _article(doctype):
	return "an Item Group" if doctype == "Item Group" else "a Brand"


def _view_change(wh, today, prev):
	"""16 (R059): the settlement view changes only over settled months."""
	from periodic_valuation.periodic_standard_cost.engine import StdEngine

	def view_change(item):
		doc = frappe.get_doc({"doctype": "Item Settlement View Change", "company": pack.COMPANY,
			"item_code": item, "to_view": "YTD", "reason": "DR-69 (2)"}).insert(ignore_permissions=True)
		doc.db_set({"status": "Approved", "approved_by": pack.APPROVER})   # approval itself: smoke_std_vouchers
		return doc.name

	def submit(name):
		frappe.get_doc("Item Settlement View Change", name).submit()

	def state(item):
		return {"view": frappe.db.get_value("Item", item, "settlement_view"),
			"settled": {(s.period_year, s.period_month): (s.settlement_view, flt(s.es_var, 2)) for s in frappe.get_all(
				"Inventory Period Settlement", filters={"item_code": item, "cancelled": 0},
				fields=["period_year", "period_month", "settlement_view", "es_var"])}}

	last, this = (prev.year, prev.month), (today.year, today.month)
	frappe.db.savepoint("dr69_view_change")
	try:
		for item in ("_DR69-VIEW-PENDING", "_DR69-VIEW-CARRY", "_DR69-VIEW-BUSY"):
			pack.std_item(item)
			pack.scv_release(item, *last, 10)
			pack.make_pr(item, wh, 10, 11, posting_date=str(add_days(prev, 1)))   # previous-month variance 10
		pending, carry, busy = "_DR69-VIEW-PENDING", "_DR69-VIEW-CARRY", "_DR69-VIEW-BUSY"
		for item in (carry, busy):
			StdEngine(pack.COMPANY, item).close_period(year=prev.year, month=prev.month, sc=10, source=("Item", item))
		pack.make_pr(busy, wh, 10, 12)   # a movement of the OPEN month

		msg = _attempt(lambda: submit(view_change(pending)))
		check("16: the previous month's open variance settles under the old view, then the view changes",
			state(pending) == {"view": "YTD", "settled": {last: ("MTD", 10.0)}}, msg or state(pending))
		msg = _attempt(lambda: submit(view_change(carry)))
		check("16: the settlement's carry into the OPEN month does not hold the view change back",
			state(carry) == {"view": "YTD", "settled": {last: ("MTD", 10.0)}}, msg or state(carry))
		request, before = view_change(busy), state(busy)
		msg = _refusal(lambda: submit(request))
		check("16: a movement in the OPEN month refuses the view change, and the view stays",
			f"{busy} has activity in the open month {today.year}-{today.month:02d}" in msg
			and state(busy) == before == {"view": "MTD", "settled": {last: ("MTD", 10.0)}}, msg or state(busy))
		# a variance with no stock value: an invoice 3 dearer than its receipt of last month
		priced = pack.std_item("_DR69-VIEW-PRICED")
		pack.scv_release(priced, *last, 10)
		receipt = pack.make_pr(priced, wh, 10, 10, posting_date=str(add_days(prev, 1)))
		StdEngine(pack.COMPANY, priced).close_period(year=prev.year, month=prev.month, sc=10, source=("Item", priced))
		from erpnext.stock.doctype.purchase_receipt.purchase_receipt import make_purchase_invoice

		frappe.db.set_single_value("Buying Settings", "maintain_same_rate", 0)
		frappe.db.set_single_value("Accounts Settings", "over_billing_allowance", 100)
		invoice = make_purchase_invoice(receipt.name)
		invoice.items[0].rate = 13
		invoice.bill_no, invoice.bill_date = "INV-DR69-VIEW", nowdate()
		invoice.insert(ignore_permissions=True)
		invoice.submit()
		msg = _refusal(lambda: submit(view_change(priced)))
		check("16: an invoice price difference of 30 in the OPEN month refuses it too",
			f"{priced} has activity in the open month" in msg and state(priced)["view"] == "MTD", msg or state(priced))
		pack.open_month_after(today)
		msg = _attempt(lambda: submit(request))
		# pool 10 carried + 20 of the month over 20 units, all on hand
		check("16: after Open Next Period the same request settles that month under the old view and changes the view",
			state(busy) == {"view": "YTD", "settled": {last: ("MTD", 10.0), this: ("MTD", 30.0)}}, msg or state(busy))
	finally:
		frappe.db.rollback(save_point="dr69_view_change")


def _repair_rolled_back(wh, a, other, today, prev, pp, cp):
	"""17 (R065): a drift the repair does not mend hides a misrouted receipt from the previous month's gate,
	so mending the receipt alone takes that month from 0 to 200 - while the open month goes from -200 to 0."""
	from periodic_valuation.patches.v1_0 import dr69_reconcile_open_periods
	from periodic_valuation.periodic_standard_cost.engine import StdEngine
	from periodic_valuation.shared.immutable import KERNEL_FLAG

	def written():
		"""Everything the repair can write, for the company."""
		rows = lambda doctype, *fields: sorted(map(str, frappe.get_all(doctype,  # noqa: E731
			filters={"company": pack.COMPANY}, fields=["name", *fields])))
		return {"events": rows("Inventory Valuation Event", "is_cancelled"),
			"gl": rows("GL Entry", "account", "debit", "credit", "is_cancelled"),
			"settlements": rows("Inventory Period Settlement", "cancelled"),
			"balances": rows("Inventory Period Balance", "opening_value", "carryover_value", "receipt_value",
				"issue_value", "reval_value", "closing_qty", "closing_value", "settlement"),
			"log": sorted(frappe.get_all("Comment", filters={"reference_doctype": "Inventory Period",
				"reference_name": ("in", (pp, cp))}, pluck="name"))}

	frappe.db.savepoint("dr69_rolled_back")
	try:
		# one case for each step of the repair: a misrouted leg, a settlement of the OPEN month, a drifted balance
		leg = pack.std_item("_DR69-RB-LEG")
		pack.scv_release(leg, prev.year, prev.month, 20)
		pr = pack.make_pr(leg, wh, 10, 20, posting_date=str(add_days(prev, 2)))
		frappe.db.sql("""UPDATE `tabGL Entry` SET account = %s WHERE voucher_no = %s AND account = %s""",
			(other, pr.name, a.stock))
		settled = pack.std_item("_DR69-RB-SETT")
		pack.scv_release(settled, today.year, today.month, 10)
		pack.make_pr(settled, wh, 10, 12)
		for status in (("SETTLED_FROZEN", "PREV_OPEN_UNSETTLED"), ("PREV_OPEN_UNSETTLED", "OPEN")):
			frappe.db.set_value("Inventory Period", pp, "status", status[0], update_modified=False)
			frappe.db.set_value("Inventory Period", cp, "status", status[1], update_modified=False)
			if status[1] == "PREV_OPEN_UNSETTLED":
				StdEngine(pack.COMPANY, settled).close_period(year=today.year, month=today.month, sc=10,
					source=("Inventory Period", cp))
		drift = pack.std_item("_DR69-RB-DRIFT")
		pack.scv_release(drift, today.year, today.month, 30)
		pack.make_pr(drift, wh, 4, 30)
		frappe.db.set_value("Inventory Period Balance", {"company": pack.COMPANY, "item_code": drift,
			"period_year": today.year, "period_month": today.month}, "receipt_value", 999, update_modified=False)
		# the drift it does not mend (it rebuilds standard-cost balances only): what the previous month's gate is
		# out by, on a moving-average balance, so that the gate reads 0; nothing of it in the open month
		unmended = frappe.get_doc({"doctype": "Item", "item_code": "_DR69-RB-MAP", "item_name": "_DR69-RB-MAP",
			"item_group": frappe.db.get_value("Item", leg, "item_group"), "stock_uom": frappe.db.get_value("Item", leg,
			"stock_uom"), "is_stock_item": 1, "valuation_method": "Periodic Moving Average"}).insert(ignore_permissions=True)
		for day, value in ((prev, _gates()[pp]), (today, 0)):
			frappe.flags[KERNEL_FLAG] = True
			try:
				frappe.get_doc({"doctype": "Inventory Period Balance", "company": pack.COMPANY, "item_code": unmended.name,
					"warehouse": wh, "period_year": day.year, "period_month": day.month, "closing_value": value}).insert(
					ignore_permissions=True)
			finally:
				frappe.flags[KERNEL_FLAG] = False

		before, gates = written(), _gates()
		frappe.db.savepoint("dr69_step_alone")
		dr69_reconcile_open_periods._transfer_misrouted_stock(pack.COMPANY,
			[frappe.get_doc("Inventory Period", n) for n in (pp, cp)], {pp: [], cp: []})
		step_alone = _gates()
		frappe.db.rollback(save_point="dr69_step_alone")
		check("17: the case: mending the misrouted receipt takes the previous month from 0 to 200 out, the open "
			"month from -200 to 0", (gates, step_alone) == ({pp: 0.0, cp: -200.0}, {pp: 200.0, cp: 0.0}), (gates, step_alone))
		dr69_reconcile_open_periods.execute()
		after = written()
		check("17: one month's discrepancy would grow: the company's whole repair is rolled back, nothing is written",
			after == before, {k: (len(before[k]), len(after[k])) for k in before if before[k] != after[k]})
	finally:
		frappe.db.rollback(save_point="dr69_rolled_back")
