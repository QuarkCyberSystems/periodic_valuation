"""Warehouse transfers of standard-cost items (client ticket TSK-2026-01165
point 4, 01/12/2026; client design 5.8, STD plan test case 29). Run:
bench --site <site> execute periodic_valuation.tests.verify_std_warehouse_transfer.run

  A  warehouse scope: source standard 10, target 12; 100 received at 11 into
     the source; 40 transferred:
     1  source issues 40 at 10 (-400), target receives 40 at 12 (+480) with
        actual 400: transfer variance -80 in the target's PPV pool
     2  GL: source inventory Cr 400, target inventory Dr 480, PPV Cr 80, the
        clearing account nets to zero
     3  balances: source Issues 40, closing 60 / 600; target Receipts 40,
        closing 40 / 480
     4  a transfer of more than the source holds is refused (Block Negative
        Stock)
     5  the transfer's Cancellation reverses each leg in its own warehouse:
        balances, PPV pool and clearing back to where they were
  B  company scope: 50 received at standard 10 into one warehouse; 20
     transferred: TR events on both legs, no settlement quantity or
     variance, the balance's buckets and closing unchanged, the stock ledger
     moves 20 between the warehouses; its Cancellation leaves the balance as
     it was
  C  a warehouse-scope transfer without a clearing account is refused with
     the setting named
  D  dated in the previous open month (standards 10 / 12 then, 10 / 15 now):
     the legs post as Issue (BD) / REC (BD) and the target's bridge carries
     its 20 units to today's 15 (REC (BD) - Rev +60)
  E  the period-close gates stay green (event / GL identity, no orphans)
  F  two rows of one item in one transfer post per row, and the transfer's
     Cancellation reverses each row once
  G  a previous-month transfer cancelled this month with the standards
     changed: an exact reversal of both legs (no SR - Future), the source
     back to 50 at today's 11 = 550, the target 0 / 0, the GL net zero
  H  company scope with a per-warehouse inventory account: the GL moves the
     value between the two accounts and the identity gate stays green;
     both accounts are protected from manual and event postings (the journal
     guard reads the gate's account set)
  I  a warehouse-scope transfer into a warehouse without a standard names it

Savepoint-rolled-back; run on the throwaway site.
"""

import traceback

import frappe
from frappe.utils import flt, get_first_day, getdate, nowdate

from periodic_valuation.tests import uat_std_pack as pack
from periodic_valuation.tests.clock import steady

CHECKS = []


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
		raise Exception("STD warehouse transfer failures: " + "; ".join(c[0] for c in failed))


def _refusal(fn):
	frappe.db.savepoint("swt_refusal")
	try:
		fn()
		return ""
	except frappe.ValidationError as e:
		frappe.clear_last_message()
		return str(e) or "refused"
	finally:
		frappe.db.rollback(save_point="swt_refusal")


def _scv(item, wh, d, sc):
	doc = frappe.get_doc({"doctype": "Item Standard Cost Version", "company": pack.COMPANY, "item_code": item,
		"warehouse": wh, "valid_from_year": d.year, "valid_from_month": d.month, "standard_cost": sc,
		"source_type": "MANUAL_OVERRIDE"})
	doc.insert(ignore_permissions=True)
	pack.release_or_pend(doc)
	return doc


def _transfer(item, qty, s_wh, t_wh):
	se = frappe.get_doc({"doctype": "Stock Entry", "stock_entry_type": "Material Transfer", "company": pack.COMPANY,
		"posting_date": nowdate(), "set_posting_time": 1,
		"items": [{"item_code": item, "qty": qty, "s_warehouse": s_wh, "t_warehouse": t_wh}]})
	se.insert(ignore_permissions=True)
	se.submit()
	return se


def _row(item, wh, d):
	return frappe.db.get_value("Inventory Period Balance", {"company": pack.COMPANY, "item_code": item,
		"warehouse": wh, "period_year": d.year, "period_month": d.month},
		["receipt_qty", "issue_qty", "closing_qty", "closing_value", "ppv_pool"], as_dict=True)


def _bin(item, wh):
	"""Per-warehouse quantity: a company-scope item's stock-ledger rows carry
	the scope's running total; the Bin follows each warehouse's movements."""
	return flt(frappe.db.get_value("Bin", {"item_code": item, "warehouse": wh}, "actual_qty"))


def _gl(voucher, accounts=None):
	rows = frappe.db.sql("""select account, sum(debit - credit) from `tabGL Entry`
		where voucher_no = %s and is_cancelled = 0 group by account""", voucher)
	return {a: flt(v, 2) for a, v in rows if flt(v, 2)}


def _run():
	from periodic_valuation.overrides.journal_guard import CACHE_KEY, refuse_protected_accounts
	from periodic_valuation.periodic_moving_average.cancellation import make_cancellation
	from periodic_valuation.shared.accounts import get_inventory_account

	cur = get_first_day(getdate(nowdate()))
	wh, wh2 = pack.ensure_company()
	frappe.db.commit()
	frappe.db.savepoint("std_wh_transfer")
	try:
		pack.make_period(cur.year, cur.month, "OPEN")
		frappe.db.set_single_value("Stock Settings", "allow_negative_stock", 0)
		settings = frappe.db.get_value("Periodic Standard Cost Settings", {"company": pack.COMPANY})
		frappe.db.set_value("Periodic Standard Cost Settings", settings, "block_negative_stock_std", 1)

		# ---- C (before the account is set) ----------------------------------------
		c_item = pack.std_item("_STD-WHT-C")
		frappe.db.set_value("Item", c_item, "valuation_includes_warehouse", 1)
		_scv(c_item, wh, cur, 10)
		_scv(c_item, wh2, cur, 12)
		pack.make_pr(c_item, wh, 10, 11)
		frappe.db.set_value("Periodic Standard Cost Settings", settings, "transfer_clearing_account", None)
		msg = _refusal(lambda: _transfer(c_item, 5, wh, wh2))
		check("C: a warehouse-scope transfer without a clearing account is refused, naming the setting",
			"Stock Transfer Clearing Account" in msg, msg)

		clearing = pack.make_acc("STD Transfer Clearing", "Asset")
		frappe.db.set_value("Periodic Standard Cost Settings", settings, "transfer_clearing_account", clearing)

		# ---- A ------------------------------------------------------------------
		it = pack.std_item("_STD-WHT-A")
		frappe.db.set_value("Item", it, "valuation_includes_warehouse", 1)
		_scv(it, wh, cur, 10)
		_scv(it, wh2, cur, 12)
		pack.make_pr(it, wh, 100, 11)
		src_before, tgt_before = _row(it, wh, cur), _row(it, wh2, cur)
		se = _transfer(it, 40, wh, wh2)
		ev = {e.warehouse: e for e in frappe.get_all("Inventory Valuation Event",
			filters={"source_docname": se.name}, fields=["warehouse", "std_trans", "reason_code", "qty_adj", "total_sc", "total_ac"])}
		o, i = ev.get(wh), ev.get(wh2)
		check("A1: source issues 40 at 10, target receives 40 at 12 with actual 400, both reason transfer",
			o and i and (o.std_trans, flt(o.qty_adj), flt(o.total_sc), o.reason_code) == ("Iss", -40, -400, "transfer")
			and (i.std_trans, flt(i.qty_adj), flt(i.total_sc), flt(i.total_ac), i.reason_code) == ("Rec", 40, 480, 400, "transfer"), ev)
		acc_src, acc_tgt = get_inventory_account(pack.COMPANY, it, wh), get_inventory_account(pack.COMPANY, it, wh2)
		ppv = frappe.db.get_value("Periodic Standard Cost Settings", settings, "ppv_account")
		gl = _gl(se.name)
		inv = {acc_src: -400, acc_tgt: 480} if acc_src != acc_tgt else {acc_src: 80}
		want = dict(inv, **{ppv: -80})
		check("A2: GL - source Cr 400, target Dr 480, PPV Cr 80, clearing nets to zero",
			gl == want and clearing not in gl, f"{gl} vs {want}")
		src, tgt = _row(it, wh, cur), _row(it, wh2, cur)
		check("A3: source Issues 40, closing 60 / 600; target Receipts 40, closing 40 / 480, PPV pool -80",
			(flt(src.issue_qty), flt(src.closing_qty), flt(src.closing_value)) == (40, 60, 600)
			and (flt(tgt.receipt_qty), flt(tgt.closing_qty), flt(tgt.closing_value), flt(tgt.ppv_pool)) == (40, 40, 480, -80),
			f"{src} / {tgt}")
		msg = _refusal(lambda: _transfer(it, 70, wh, wh2))
		check("A4: a transfer of 70 with 60 at the source is refused", "egative" in msg, msg)
		cx = frappe.get_doc("Stock Entry", make_cancellation("Stock Entry", se.name))
		cx.submit()
		src, tgt = _row(it, wh, cur), _row(it, wh2, cur)
		check("A5: the Cancellation puts both warehouses back (closing 100 / 1,000 and 0 / 0, PPV pool 0)",
			(flt(src.closing_qty), flt(src.closing_value)) == (100, 1000)
			and (flt(tgt.closing_qty), flt(tgt.closing_value), flt(tgt.ppv_pool)) == (0, 0, 0), f"{src} / {tgt}")
		net = _gl(cx.name)
		check("A5: the Cancellation's GL is the exact mirror", all(abs(net.get(a, 0) + v) < 0.01 for a, v in gl.items())
			and set(net) == set(gl), f"{net} vs {gl}")

		# ---- B ------------------------------------------------------------------
		b = pack.std_item("_STD-WHT-B")
		pack.scv_release(b, cur.year, cur.month, 10)
		pack.make_pr(b, wh, 50, 10)
		before = _row(b, "", cur)
		se_b = _transfer(b, 20, wh, wh2)
		evb = frappe.get_all("Inventory Valuation Event", filters={"source_docname": se_b.name},
			fields=["warehouse", "std_trans", "qty_adj", "in_flag", "out_flag", "ppv_without_sett", "reason_code"])
		check("B: TR on both legs (-20 / +20), no settlement quantity or variance flags",
			sorted((e.std_trans, flt(e.qty_adj)) for e in evb) == [("TR", -20), ("TR", 20)]
			and not any(e.in_flag or e.out_flag or e.ppv_without_sett for e in evb)
			and all(e.reason_code == "transfer" for e in evb), evb)
		after = _row(b, "", cur)
		check("B: the balance's buckets and closing are unchanged (50 / 500)",
			(flt(after.receipt_qty), flt(after.issue_qty), flt(after.closing_qty), flt(after.closing_value))
			== (flt(before.receipt_qty), flt(before.issue_qty), 50, 500), f"{before} -> {after}")
		check("B: the warehouses hold 30 / 20",
			(_bin(b, wh), _bin(b, wh2)) == (30, 20), (_bin(b, wh), _bin(b, wh2)))
		cxb = frappe.get_doc("Stock Entry", make_cancellation("Stock Entry", se_b.name))
		cxb.submit()
		check("B: its Cancellation leaves the balance as it was, 50 back in one warehouse",
			(flt(_row(b, "", cur).closing_qty), _bin(b, wh), _bin(b, wh2)) == (50, 50, 0),
			(_row(b, "", cur).closing_qty, _bin(b, wh), _bin(b, wh2)))
		# ---- D ------------------------------------------------------------------
		from frappe.utils import add_days, add_months

		prev = add_months(cur, -1)
		pack.make_period(prev.year, prev.month, "PREV_OPEN_UNSETTLED")
		d = pack.std_item("_STD-WHT-D")
		frappe.db.set_value("Item", d, "valuation_includes_warehouse", 1)
		for w, a_sc, b_sc in ((wh, 10, 10), (wh2, 12, 15)):
			_scv(d, w, prev, a_sc)
			_scv(d, w, cur, b_sc)
		pack.make_pr(d, wh, 50, 10, posting_date=str(add_days(prev, 2)))
		se_d = frappe.get_doc({"doctype": "Stock Entry", "stock_entry_type": "Material Transfer", "company": pack.COMPANY,
			"posting_date": str(add_days(prev, 5)), "set_posting_time": 1,
			"items": [{"item_code": d, "qty": 20, "s_warehouse": wh, "t_warehouse": wh2}]})
		se_d.insert(ignore_permissions=True)
		se_d.submit()
		evd = frappe.get_all("Inventory Valuation Event", filters={"source_docname": se_d.name},
			fields=["warehouse", "std_trans", "total_sc"])
		trans = sorted((e.warehouse == wh2, e.std_trans, flt(e.total_sc)) for e in evd)
		check("D: previous-month transfer posts Issue (BD) / REC (BD) and bridges the target to today's 15 (+60)",
			(False, "Issue (BD)", -200) in trans and (True, "REC (BD)", 240) in trans
			and (True, "REC (BD) - Rev", 60) in trans, trans)
		row = _row(d, wh2, cur)
		check("D: the target's current month holds 20 at 15 = 300", row and (flt(row.closing_qty), flt(row.closing_value)) == (20, 300), row)

		# ---- E ------------------------------------------------------------------
		from periodic_valuation.shared.period_close import assert_event_gl_identity, assert_no_orphans

		for d0 in (prev, cur):
			period = frappe.get_doc("Inventory Period", frappe.db.get_value("Inventory Period",
				{"company": pack.COMPANY, "period_year": d0.year, "period_month": d0.month}))
			ident, orph = assert_event_gl_identity(period), assert_no_orphans(period)
			check(f"E: {d0.year}-{d0.month:02d} gates green (identity, orphans)",
				ident["ok"] and orph["no_orphan_gl"] and orph["no_orphan_events"], f"{ident} {orph}")
		# ---- F ------------------------------------------------------------------
		f = pack.std_item("_STD-WHT-F")
		frappe.db.set_value("Item", f, "valuation_includes_warehouse", 1)
		_scv(f, wh, cur, 10)
		_scv(f, wh2, cur, 12)
		pack.make_pr(f, wh, 30, 10)
		se_f = frappe.get_doc({"doctype": "Stock Entry", "stock_entry_type": "Material Transfer", "company": pack.COMPANY,
			"posting_date": nowdate(), "set_posting_time": 1,
			"items": [{"item_code": f, "qty": 10, "s_warehouse": wh, "t_warehouse": wh2},
				{"item_code": f, "qty": 15, "s_warehouse": wh, "t_warehouse": wh2}]})
		se_f.insert(ignore_permissions=True)
		se_f.submit()
		check("F: two rows post per row (source 5 left, target 25 at 12 = 300)",
			(flt(_row(f, wh, cur).closing_qty), flt(_row(f, wh2, cur).closing_value)) == (5, 300))
		msg = ""
		try:
			cx_f = frappe.get_doc("Stock Entry", make_cancellation("Stock Entry", se_f.name))
			cx_f.submit()
		except frappe.ValidationError as e:
			msg = str(e)
		check("F: the two-row Cancellation reverses each row once (source 30, target 0)",
			not msg and (flt(_row(f, wh, cur).closing_qty), flt(_row(f, wh2, cur).closing_qty)) == (30, 0), msg)

		# ---- G ------------------------------------------------------------------
		g = pack.std_item("_STD-WHT-G")
		frappe.db.set_value("Item", g, "valuation_includes_warehouse", 1)
		for w, a_sc, b_sc in ((wh, 10, 11), (wh2, 12, 15)):
			_scv(g, w, prev, a_sc)
			_scv(g, w, cur, b_sc)
		pack.make_pr(g, wh, 50, 10, posting_date=str(add_days(prev, 1)))
		se_g = frappe.get_doc({"doctype": "Stock Entry", "stock_entry_type": "Material Transfer", "company": pack.COMPANY,
			"posting_date": str(add_days(prev, 3)), "set_posting_time": 1,
			"items": [{"item_code": g, "qty": 20, "s_warehouse": wh, "t_warehouse": wh2}]})
		se_g.insert(ignore_permissions=True)
		se_g.submit()
		cx_g = frappe.get_doc("Stock Entry", make_cancellation("Stock Entry", se_g.name))
		cx_g.submit()
		trans = {e.std_trans for e in frappe.get_all("Inventory Valuation Event", filters={"source_docname": cx_g.name},
			fields=["std_trans"])}
		src, tgt = _row(g, wh, cur), _row(g, wh2, cur)
		check("G: an exact reversal of both legs, no SR - Future", "SR - Future" not in trans, trans)
		check("G: source back to 50 at 11 = 550, target 0 / 0",
			(flt(src.closing_qty), flt(src.closing_value), flt(tgt.closing_qty), flt(tgt.closing_value)) == (50, 550, 0, 0),
			f"{src} / {tgt}")
		net = {}
		for v in (se_g.name, cx_g.name):
			for a, x in _gl(v).items():
				net[a] = round(net.get(a, 0) + x, 2)
		check("G: the transfer and its Cancellation net to zero in the GL", not any(net.values()), net)

		# ---- H ------------------------------------------------------------------
		h = pack.std_item("_STD-WHT-H")
		pack.scv_release(h, cur.year, cur.month, 10)
		other = pack.make_acc("STD Stock Wh2", "Asset", "Stock")
		item = frappe.get_doc("Item", h)
		item.append("item_default_warehouse_accounts", {"company": pack.COMPANY, "warehouse": wh2,
			"default_inventory_account": other})
		item.save(ignore_permissions=True)
		pack.make_pr(h, wh, 50, 10)
		se_h = _transfer(h, 20, wh, wh2)
		gh = _gl(se_h.name)
		check("H: company scope, own account per warehouse - GL moves 200 between the accounts",
			gh == {get_inventory_account(pack.COMPANY, h, wh): -200, other: 200}, gh)
		period = frappe.get_doc("Inventory Period", frappe.db.get_value("Inventory Period",
			{"company": pack.COMPANY, "period_year": cur.year, "period_month": cur.month}))
		check("H: the identity gate stays green", assert_event_gl_identity(period)["ok"],
			assert_event_gl_identity(period))
		key = f"{CACHE_KEY}:{pack.COMPANY}"
		frappe.cache.delete_value(key)
		try:
			held = [bool(_refusal(lambda a=a: refuse_protected_accounts(pack.COMPANY, [(1, a)], "Test postings")))
				for a in (get_inventory_account(pack.COMPANY, h, wh), other)]
		finally:
			frappe.cache.delete_value(key)
		check("H: the item's account and the second warehouse's own account are both protected", held == [True, True], held)

		# ---- I ------------------------------------------------------------------
		i_item = pack.std_item("_STD-WHT-I")
		frappe.db.set_value("Item", i_item, "valuation_includes_warehouse", 1)
		_scv(i_item, wh, cur, 10)
		pack.make_pr(i_item, wh, 10, 10)
		msg = _refusal(lambda: _transfer(i_item, 5, wh, wh2))
		check("I: a target warehouse without a standard is named", wh2 in msg, msg)
	finally:
		frappe.db.rollback(save_point="std_wh_transfer")
