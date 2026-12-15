"""Block Negative Stock holds for every standard-cost posting that takes
quantity out, not issues only (DR-10, STD design premise #7; client ticket
TSK-2026-01151, 24/11/2026: MH S51 returned 100 to the supplier with 50 on
hand and went to -50). Run:
bench --site <site> execute periodic_valuation.tests.verify_std_block_negative_outflows.run

ERPNext's own negative-stock check is switched off for the run, so only the
standard-cost block can refuse.

  1  an issue beyond stock is refused (as before)
  2  a purchase return beyond stock is refused; a return within stock posts
  3  a receipt's Cancellation after part of it was issued is refused
  4  with Block Negative Stock off, the over-return posts (the setting rules)
  5  the block reads the month the outflow is dated in, and every later one
     (design-conformance R054): the previous month closes at 0 while the open
     month holds 50 - a return or an issue dated in the previous month is
     refused, naming it; an issue dated in the open month still posts
  6  ...and every later month (R083): the previous month closes at 20, the open
     month is issued down to 3 - a return of 5 dated in the previous month is
     refused, naming the open month
  7  a cancellation is held by its own date (M-2): cancelling a receipt, and a
     sales return, dated in a previous month that closes at 0 is refused
  8  a Stock Count that lowers the quantity is held too (M-1): a count dated in
     the previous month that would leave the open month negative is refused
  9  a warehouse-scope transfer is an outflow of its source: dated in the
     previous month, in which the source closes at 0, it is refused, naming
     that month, though the open month holds 50; dated in the open month it
     posts
  10 cancelling a transfer takes its quantity out of the target: dated in the
     previous month, in which the target closes at 0, it is refused, naming
     that month, though the target holds 30 in the open month
  11 an item valued at company level: 10 transferred, 6 of them issued from
     the target, then the transfer cancelled - refused whichever of the two
     warehouses is the target (it depended on their names), naming the
     target; with the 6 back in the target it posts and both warehouses are
     where they were; with the block off it posts
  12 ...and by month: the target empty at the end of the previous month and
     holding 30 in the open month - the cancellation dated in the previous
     month is refused, dated in the open month it posts; and the other way
     round, enough at the end of the previous month but 5 left in the open
     month: dated in the previous month it is refused, naming the open month
  13 one document that moves an item to the target and part of it back: its
     cancellation is judged on what it takes out of the target in all, posts,
     and both warehouses are where they were
  14 a count correcting two warehouses of an item valued at company level, one
     down from 10 to 2 and one up from -6 to 0, posts whichever row is first

Savepoint-rolled-back; run on the throwaway site.
"""

import traceback

import frappe
from frappe.utils import add_days, add_months, flt, get_first_day, getdate, nowdate

from periodic_valuation.tests import uat_std_pack as pack

CHECKS = []
BLOCKED = "negative stock is blocked"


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
		raise Exception("STD negative-stock block failures: " + "; ".join(c[0] for c in failed))


def _refusal(fn):
	frappe.db.savepoint("sbn_refusal")
	try:
		fn()
		return ""
	except frappe.ValidationError as e:
		frappe.clear_last_message()
		return str(e) or "refused"
	finally:
		frappe.db.rollback(save_point="sbn_refusal")


def _return(pr, qty, posting_date=None):
	from erpnext.controllers.sales_and_purchase_return import make_return_doc

	ret = make_return_doc("Purchase Receipt", pr.name)
	for r in ret.items:
		r.qty = r.received_qty = -qty
		r.rejected_qty = 0
	if posting_date:
		ret.posting_date, ret.set_posting_time = posting_date, 1
	ret.insert(ignore_permissions=True)
	ret.submit()
	return ret


def _sales_return(dn, qty, posting_date=None):
	from erpnext.controllers.sales_and_purchase_return import make_return_doc

	ret = make_return_doc("Delivery Note", dn.name)
	for r in ret.items:
		r.qty = -qty
	if posting_date:
		ret.posting_date, ret.set_posting_time = posting_date, 1
	ret.insert(ignore_permissions=True)
	ret.submit()
	return ret


def _on_hand(item):
	from periodic_valuation.periodic_standard_cost.engine import StdEngine

	eng = StdEngine(pack.COMPANY, item)
	periods = eng._periods_present()
	return flt(eng.end_qty_mtd(*periods[-1])) if periods else 0.0


def _run():
	from periodic_valuation.periodic_moving_average.cancellation import make_cancellation
	from periodic_valuation.periodic_standard_cost.engine import StdEngine

	cur = get_first_day(getdate(nowdate()))
	wh, wh2 = pack.ensure_company()
	frappe.db.commit()
	frappe.db.savepoint("std_block_negative")
	try:
		pack.make_period(cur.year, cur.month, "OPEN")
		frappe.db.set_single_value("Stock Settings", "allow_negative_stock", 1)
		settings = frappe.db.get_value("Periodic Standard Cost Settings", {"company": pack.COMPANY})
		frappe.db.set_value("Periodic Standard Cost Settings", settings, "block_negative_stock_std", 1)

		it = pack.std_item("_STD-BLOCK-NEG")
		pack.scv_release(it, cur.year, cur.month, 10)
		pr = pack.make_pr(it, wh, 10, 12)
		pack.make_dn(it, wh, 6)
		check("setup: 10 received, 6 issued, 4 on hand", _on_hand(it) == 4, _on_hand(it))

		# ---- 1 ------------------------------------------------------------------
		msg = _refusal(lambda: pack.make_dn(it, wh, 5))
		check("1: an issue of 5 with 4 on hand is refused", BLOCKED in msg, msg)

		# ---- 2 ------------------------------------------------------------------
		msg = _refusal(lambda: _return(pr, 10))
		check("2: a purchase return of 10 with 4 on hand is refused", BLOCKED in msg, msg)
		_return(pr, 3)
		check("2: a purchase return of 3 posts, 1 left", _on_hand(it) == 1, _on_hand(it))

		# ---- 3 ------------------------------------------------------------------
		pr2 = pack.make_pr(it, wh, 5, 12)
		pack.make_dn(it, wh, 4)
		msg = _refusal(lambda: frappe.get_doc("Purchase Receipt",
			make_cancellation("Purchase Receipt", pr2.name)).submit())
		check("3: cancelling a receipt of 5 with 2 on hand is refused", BLOCKED in msg, msg)

		# ---- 4 ------------------------------------------------------------------
		frappe.db.set_value("Periodic Standard Cost Settings", settings, "block_negative_stock_std", 0)
		msg = _refusal(lambda: _return(pr2, 5))
		check("4: with the block off, a purchase return of 5 with 2 on hand is not refused by it",
			BLOCKED not in msg, msg)

		# ---- 5 (R054) -----------------------------------------------------------
		frappe.db.set_value("Periodic Standard Cost Settings", settings, "block_negative_stock_std", 1)
		prev = get_first_day(add_months(cur, -1))
		pack.make_period(prev.year, prev.month, "PREV_OPEN_UNSETTLED")
		dated = pack.std_item("_STD-BLOCK-NEG-DATED")
		pack.scv_release(dated, prev.year, prev.month, 10)
		on_prev = str(add_days(prev, 4))
		pr_prev = pack.make_pr(dated, wh, 10, 12, posting_date=on_prev)
		pack.make_dn(dated, wh, 10, posting_date=str(add_days(prev, 5)))
		pack.make_pr(dated, wh, 50, 12)
		eng = StdEngine(pack.COMPANY, dated)
		check("5: setup - the previous month closes at 0, the open month at 50",
			flt(eng.end_qty_mtd(prev.year, prev.month)) == 0 and flt(eng.end_qty_mtd(cur.year, cur.month)) == 50,
			(eng.end_qty_mtd(prev.year, prev.month), eng.end_qty_mtd(cur.year, cur.month)))
		month = f"{prev.year}-{prev.month:02d}"
		msg = _refusal(lambda: _return(pr_prev, 5, posting_date=str(add_days(prev, 6))))
		check("5: a purchase return of 5 dated in the previous month (closing 0) is refused, naming it",
			BLOCKED in msg and month in msg, msg)
		msg = _refusal(lambda: pack.make_dn(dated, wh, 5, posting_date=str(add_days(prev, 6))))
		check("5: an issue of 5 dated in the previous month is refused, naming it", BLOCKED in msg and month in msg, msg)
		msg = _refusal(lambda: pack.make_dn(dated, wh, 5))
		check("5: an issue of 5 dated in the open month (50 on hand) posts", not msg, msg)
		open_month = f"{cur.year}-{cur.month:02d}"

		# ---- 6 (R083): a later month ------------------------------------------------
		later = pack.std_item("_STD-BLOCK-NEG-LATER")
		pack.scv_release(later, prev.year, prev.month, 10)
		pr_later = pack.make_pr(later, wh, 20, 12, posting_date=on_prev)
		pack.make_dn(later, wh, 17)
		el = StdEngine(pack.COMPANY, later)
		check("6: setup - the previous month closes at 20, the open month at 3",
			flt(el.end_qty_mtd(prev.year, prev.month)) == 20 and flt(el.end_qty_mtd(cur.year, cur.month)) == 3,
			(el.end_qty_mtd(prev.year, prev.month), el.end_qty_mtd(cur.year, cur.month)))
		msg = _refusal(lambda: _return(pr_later, 5, posting_date=str(add_days(prev, 6))))
		check("6: a return of 5 dated in the previous month is refused, naming the open month it would empty",
			BLOCKED in msg and open_month in msg, msg)

		# ---- 7 (M-2): cancellations by their own date ----------------------------------
		cx = pack.std_item("_STD-BLOCK-NEG-CANCEL")
		pack.scv_release(cx, prev.year, prev.month, 10)
		pr_cx = pack.make_pr(cx, wh, 10, 12, posting_date=on_prev)
		dn_cx = pack.make_dn(cx, wh, 10, posting_date=str(add_days(prev, 5)))
		sr = _sales_return(dn_cx, 4, posting_date=str(add_days(prev, 6)))
		pack.make_dn(cx, wh, 4, posting_date=str(add_days(prev, 7)))
		pack.make_pr(cx, wh, 50, 12)
		ec = StdEngine(pack.COMPANY, cx)
		check("7: setup - the previous month closes at 0, the open month at 50",
			flt(ec.end_qty_mtd(prev.year, prev.month)) == 0 and flt(ec.end_qty_mtd(cur.year, cur.month)) == 50,
			(ec.end_qty_mtd(prev.year, prev.month), ec.end_qty_mtd(cur.year, cur.month)))
		on_cancel = str(add_days(prev, 8))

		def cancel(doctype, name):
			doc = frappe.get_doc(doctype, make_cancellation(doctype, name))
			doc.posting_date, doc.set_posting_time = on_cancel, 1
			doc.save(ignore_permissions=True)
			doc.submit()

		msg = _refusal(lambda: cancel("Purchase Receipt", pr_cx.name))
		check("7: cancelling a receipt of 10, dated in the previous month (closing 0), is refused, naming it",
			BLOCKED in msg and month in msg, msg)
		msg = _refusal(lambda: cancel("Delivery Note", sr.name))
		check("7: cancelling a sales return of 4, dated in the previous month, is refused, naming it",
			BLOCKED in msg and month in msg, msg)

		# ---- 8 (M-1): a Stock Count -----------------------------------------------------
		ct = pack.std_item("_STD-BLOCK-NEG-COUNT")
		pack.scv_release(ct, prev.year, prev.month, 10)
		pack.make_pr(ct, wh, 10, 12, posting_date=on_prev)
		pack.make_dn(ct, wh, 8)
		count = frappe.get_doc({"doctype": "Stock Count", "company": pack.COMPANY, "posting_date": str(add_days(prev, 6)),
			"set_posting_time": 1, "items": [{"item_code": ct, "warehouse": wh, "counted_qty": 0}]})

		def submit_count():
			count.insert(ignore_permissions=True)
			count.submit()

		msg = _refusal(submit_count)
		check("8: a count of 0 dated in the previous month, which would leave the open month at -8, is refused",
			BLOCKED in msg and open_month in msg, msg)

		# ---- 9: a warehouse transfer (warehouse scope) ----------------------------------
		tr = pack.std_item("_STD-BLOCK-NEG-TRANSFER")
		frappe.db.set_value("Item", tr, "valuation_includes_warehouse", 1)
		frappe.db.set_value("Periodic Standard Cost Settings", settings, "transfer_clearing_account",
			pack.make_acc("STD Transfer Clearing", "Asset"))
		for w in (wh, wh2):
			scv = frappe.get_doc({"doctype": "Item Standard Cost Version", "company": pack.COMPANY, "item_code": tr,
				"warehouse": w, "valid_from_year": prev.year, "valid_from_month": prev.month, "standard_cost": 10,
				"source_type": "MANUAL_OVERRIDE"}).insert(ignore_permissions=True)
			pack.release_or_pend(scv)
		pack.make_pr(tr, wh, 10, 12, posting_date=on_prev)
		pack.make_dn(tr, wh, 10, posting_date=str(add_days(prev, 5)))
		pack.make_pr(tr, wh, 50, 12)
		et = StdEngine(pack.COMPANY, tr, wh)
		check("9: setup - the source closes the previous month at 0, the open month at 50",
			flt(et.end_qty_mtd(prev.year, prev.month)) == 0 and flt(et.end_qty_mtd(cur.year, cur.month)) == 50,
			(et.end_qty_mtd(prev.year, prev.month), et.end_qty_mtd(cur.year, cur.month)))

		def transfer(day):
			se = frappe.get_doc({"doctype": "Stock Entry", "stock_entry_type": "Material Transfer",
				"company": pack.COMPANY, "posting_date": day, "set_posting_time": 1,
				"items": [{"item_code": tr, "qty": 5, "s_warehouse": wh, "t_warehouse": wh2}]})
			se.insert(ignore_permissions=True)
			se.submit()

		msg = _refusal(lambda: transfer(str(add_days(prev, 6))))
		check("9: a transfer of 5 dated in the previous month (source closing 0) is refused, naming it",
			BLOCKED in msg and month in msg, msg)
		msg = _refusal(lambda: transfer(nowdate()))
		check("9: a transfer of 5 dated in the open month (50 at the source) posts", not msg, msg)

		# ---- 10: the Cancellation of a transfer --------------------------------------------
		tc = pack.std_item("_STD-BLOCK-NEG-TRANSFER-CX")
		frappe.db.set_value("Item", tc, "valuation_includes_warehouse", 1)
		for w in (wh, wh2):
			scv = frappe.get_doc({"doctype": "Item Standard Cost Version", "company": pack.COMPANY, "item_code": tc,
				"warehouse": w, "valid_from_year": prev.year, "valid_from_month": prev.month, "standard_cost": 10,
				"source_type": "MANUAL_OVERRIDE"}).insert(ignore_permissions=True)
			pack.release_or_pend(scv)
		pack.make_pr(tc, wh, 50, 10, posting_date=on_prev)
		moved = frappe.get_doc({"doctype": "Stock Entry", "stock_entry_type": "Material Transfer",
			"company": pack.COMPANY, "posting_date": str(add_days(prev, 5)), "set_posting_time": 1,
			"items": [{"item_code": tc, "qty": 20, "s_warehouse": wh, "t_warehouse": wh2}]})
		moved.insert(ignore_permissions=True)
		moved.submit()
		pack.make_dn(tc, wh2, 20, posting_date=str(add_days(prev, 6)))
		pack.make_pr(tc, wh2, 30, 10)
		target = StdEngine(pack.COMPANY, tc, wh2)
		check("10: setup - the target closes the previous month at 0, the open month at 30",
			flt(target.end_qty_mtd(prev.year, prev.month)) == 0 and flt(target.end_qty_mtd(cur.year, cur.month)) == 30,
			(target.end_qty_mtd(prev.year, prev.month), target.end_qty_mtd(cur.year, cur.month)))
		msg = _refusal(lambda: cancel("Stock Entry", moved.name))
		check("10: cancelling a transfer of 20, dated in the previous month (target closing 0), is refused, naming it",
			BLOCKED in msg and month in msg, msg)

		# ---- 11, 12: the Cancellation of a company-scope transfer ---------------------------
		def move(item, qty, source, target, day):
			se = frappe.get_doc({"doctype": "Stock Entry", "stock_entry_type": "Material Transfer",
				"company": pack.COMPANY, "posting_date": day, "set_posting_time": 1,
				"items": [{"item_code": item, "qty": qty, "s_warehouse": source, "t_warehouse": target}]})
			se.insert(ignore_permissions=True)
			se.submit()
			return se

		def cancel_on(name, day):
			doc = frappe.get_doc("Stock Entry", make_cancellation("Stock Entry", name))
			doc.posting_date, doc.set_posting_time = day, 1
			doc.save(ignore_permissions=True)
			doc.submit()

		def held(item, warehouse):
			return flt(frappe.db.get_value("Bin", {"item_code": item, "warehouse": warehouse}, "actual_qty"))

		for n, (source, target) in enumerate(((wh, wh2), (wh2, wh)), 1):
			cs = pack.std_item(f"_STD-BLOCK-NEG-SCOPE-{n}")
			pack.scv_release(cs, cur.year, cur.month, 10)
			pack.make_pr(cs, source, 10, 10)
			se = move(cs, 10, source, target, nowdate())
			dn = pack.make_dn(cs, target, 6)
			msg = _refusal(lambda: cancel_on(se.name, nowdate()))
			check(f"11: {source} to {target}: cancelling a transfer of 10 with 4 left in the target is refused, naming it",
				BLOCKED in msg and target in msg, msg or (held(cs, source), held(cs, target)))
			frappe.db.set_value("Periodic Standard Cost Settings", settings, "block_negative_stock_std", 0)
			msg = _refusal(lambda: cancel_on(se.name, nowdate()))
			check(f"11: {source} to {target}: with the block off it is not refused", not msg, msg)
			frappe.db.set_value("Periodic Standard Cost Settings", settings, "block_negative_stock_std", 1)
			_sales_return(dn, 6)
			cancel_on(se.name, nowdate())
			check(f"11: {source} to {target}: with the 6 back it posts, 10 in the source and 0 in the target",
				(held(cs, source), held(cs, target)) == (10, 0), (held(cs, source), held(cs, target)))

		cm = pack.std_item("_STD-BLOCK-NEG-SCOPE-M")
		pack.scv_release(cm, prev.year, prev.month, 10)
		pack.make_pr(cm, wh, 50, 10, posting_date=on_prev)
		se = move(cm, 20, wh, wh2, str(add_days(prev, 5)))
		pack.make_dn(cm, wh2, 20, posting_date=str(add_days(prev, 6)))
		pack.make_pr(cm, wh2, 30, 10)
		msg = _refusal(lambda: cancel_on(se.name, on_cancel))
		check("12: dated in the previous month, when the target held 0, the cancellation is refused, naming the month",
			BLOCKED in msg and month in msg and wh2 in msg, msg)
		msg = _refusal(lambda: cancel_on(se.name, nowdate()))
		check("12: dated in the open month, when the target holds 30, it posts", not msg, msg)
		cl = pack.std_item("_STD-BLOCK-NEG-SCOPE-L")
		pack.scv_release(cl, prev.year, prev.month, 10)
		pack.make_pr(cl, wh, 50, 10, posting_date=on_prev)
		se = move(cl, 20, wh, wh2, str(add_days(prev, 5)))
		pack.make_dn(cl, wh2, 15)
		msg = _refusal(lambda: cancel_on(se.name, on_cancel))
		check("12: dated in the previous month, when the target held 20 but holds 5 now, it is refused, naming the open month",
			BLOCKED in msg and open_month in msg and wh2 in msg, msg)

		# ---- 13 -------------------------------------------------------------------------------
		for n, (source, target) in enumerate(((wh, wh2), (wh2, wh)), 1):
			sw = pack.std_item(f"_STD-BLOCK-NEG-SWAP-{n}")
			pack.scv_release(sw, cur.year, cur.month, 10)
			pack.make_pr(sw, source, 10, 10)
			se = frappe.get_doc({"doctype": "Stock Entry", "stock_entry_type": "Material Transfer",
				"company": pack.COMPANY, "posting_date": nowdate(), "set_posting_time": 1,
				"items": [{"item_code": sw, "qty": 10, "s_warehouse": source, "t_warehouse": target},
					{"item_code": sw, "qty": 4, "s_warehouse": target, "t_warehouse": source}]})
			se.insert(ignore_permissions=True)
			se.submit()
			before = (held(sw, source), held(sw, target))
			msg = _refusal(lambda: cancel_on(se.name, nowdate()))
			if not msg:
				cancel_on(se.name, nowdate())
			check(f"13: {source} to {target}: 10 over and 4 back, cancelled: it posts, 10 in the source and 0 in the target",
				before == (4, 6) and not msg and (held(sw, source), held(sw, target)) == (10, 0),
				(before, msg, held(sw, source), held(sw, target)))

		# ---- 14 -------------------------------------------------------------------------------
		for n, down_first in enumerate((True, False), 1):
			cw = pack.std_item(f"_STD-BLOCK-NEG-COUNT-WH-{n}")
			pack.scv_release(cw, cur.year, cur.month, 10)
			pack.make_pr(cw, wh, 10, 10)
			pack.make_dn(cw, wh2, 6)       # the company total covers it: the warehouse goes to -6
			rows = [{"item_code": cw, "warehouse": wh, "counted_qty": 2}, {"item_code": cw, "warehouse": wh2, "counted_qty": 0}]
			count = frappe.get_doc({"doctype": "Stock Count", "company": pack.COMPANY, "posting_date": nowdate(),
				"items": rows if down_first else rows[::-1]})
			before = (held(cw, wh), held(cw, wh2))

			def post_count():
				count.insert(ignore_permissions=True)
				count.submit()

			msg = _refusal(post_count)
			check(f"14: a count of 10 to 2 and -6 to 0 posts, the {'lowering' if down_first else 'raising'} row first",
				before == (10, -6) and not msg, (before, msg))
	finally:
		frappe.db.rollback(save_point="std_block_negative")
