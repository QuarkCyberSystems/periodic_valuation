"""Client ticket TSK-2026-01165 point 6 (03/12/2026): what kept September
from closing on badiav16, and the repairs. Run:
bench --site <site> execute periodic_valuation.tests.verify_september_close_repairs.run

  A  a backdated receipt that mixes a standard-cost item with a core (Moving
     Average) item queues core's item-and-warehouse reposts for both; the
     kernel item's Bin stays at its stock-ledger quantity (15). Before
     qcs_platform's walk left kernel Bins alone, the repost set it to the
     quantity before the receipt's time (0).
  B  patch kernel_bins_from_stock_ledger: a company-scope item moved between
     two warehouses whose Bin was overwritten - each warehouse's Bin is
     re-derived from its own stock-ledger rows (6 and 4); a scope whose
     stock ledger disagrees with its period balance is left alone; a second
     run changes nothing
  C  patch std_settlement_carry_stock_ledger: a previous-month settlement
     whose day-1 carry row is missing from the stock ledger (as the 08/09
     settlements on badiav16) - the row is written against the settlement
     on day 1 and the value gate is clean for the item; a scope whose drift
     is something else is left alone; a second run writes nothing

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
		raise Exception("September close repair failures: " + "; ".join(c[0] for c in failed))


def _bin(item, wh):
	return flt(frappe.db.get_value("Bin", {"item_code": item, "warehouse": wh}, "actual_qty"))


def _sle_qty(item, wh):
	return flt(frappe.db.sql("""select sum(actual_qty) from `tabStock Ledger Entry`
		where item_code = %s and warehouse = %s and is_cancelled = 0""", (item, wh))[0][0])


def _pr(rows, posting_date=None, posting_time=None):
	doc = frappe.get_doc({"doctype": "Purchase Receipt", "company": pack.COMPANY, "supplier": pack.SUPPLIER,
		"posting_date": posting_date or nowdate(), "set_posting_time": 1,
		**({"posting_time": posting_time} if posting_time else {}),
		"items": [{"item_code": i, "qty": q, "rate": r, "warehouse": w} for i, q, r, w in rows]})
	doc.insert(ignore_permissions=True)
	doc.submit()
	return doc


def _core_item(code):
	if not frappe.db.exists("Item", code):
		frappe.get_doc({"doctype": "Item", "item_code": code, "item_name": code,
			"item_group": frappe.get_all("Item Group", filters={"is_group": 0}, limit=1, pluck="name")[0],
			"stock_uom": "Nos" if frappe.db.exists("UOM", "Nos") else frappe.get_all("UOM", limit=1, pluck="name")[0],
			"is_stock_item": 1, "valuation_method": "Moving Average"}).insert(ignore_permissions=True)
	return code


def _drifted(check_fn, item):
	return [d for d in check_fn(pack.COMPANY) if d["item_code"] == item]


def _run():
	from periodic_valuation.patches.v1_0 import kernel_bins_from_stock_ledger, std_settlement_carry_stock_ledger
	from periodic_valuation.periodic_standard_cost.engine import StdEngine
	from periodic_valuation.shared.integrity import check_bin_ipb_drift, check_sle_ipb_value_drift

	cur = get_first_day(getdate(nowdate()))
	prev = add_months(cur, -1)
	wh, wh2 = pack.ensure_company()
	frappe.db.commit()
	frappe.db.savepoint("sept_close_repairs")
	try:
		pack.make_period(prev.year, prev.month, "PREV_OPEN_UNSETTLED")
		pack.make_period(cur.year, cur.month, "OPEN")
		frappe.db.set_single_value("Stock Settings", "allow_negative_stock", 0)

		# ---- A ------------------------------------------------------------------
		k = pack.std_item("_STD-RKB-K")
		pack.scv_release(k, cur.year, cur.month, 10)
		c = _core_item("_STD-RKB-C")
		frappe.db.set_single_value("Stock Reposting Settings", "item_based_reposting", 1)
		_pr([(k, 10, 10, wh), (c, 10, 5, wh)])
		in_test = frappe.in_test
		frappe.in_test = True   # core runs a repost on submit in tests, without committing
		try:
			pr2 = _pr([(k, 5, 10, wh), (c, 5, 5, wh)], posting_time="00:00:01")
		finally:
			frappe.in_test = in_test
		ran = frappe.get_all("Repost Item Valuation", filters={"based_on": "Item and Warehouse",
			"item_code": ("in", (k, c)), "creation": (">=", pr2.creation)}, fields=["item_code", "status"])
		check("A: the backdated mixed receipt queued and ran an item-and-warehouse repost for the kernel item",
			any(r.item_code == k and r.status == "Completed" for r in ran), ran)
		check("A: the kernel item's Bin stays at its stock-ledger quantity (15)",
			_bin(k, wh) == 15 == _sle_qty(k, wh), (_bin(k, wh), _sle_qty(k, wh)))
		check("A: the core item's Bin is core's (15)", _bin(c, wh) == 15, _bin(c, wh))

		# ---- B ------------------------------------------------------------------
		b = pack.std_item("_STD-RKB-B")
		pack.scv_release(b, cur.year, cur.month, 10)
		_pr([(b, 10, 10, wh)])
		se = frappe.get_doc({"doctype": "Stock Entry", "stock_entry_type": "Material Transfer", "company": pack.COMPANY,
			"posting_date": nowdate(), "set_posting_time": 1,
			"items": [{"item_code": b, "qty": 4, "s_warehouse": wh, "t_warehouse": wh2}]})
		se.insert(ignore_permissions=True)
		se.submit()
		frappe.db.set_value("Bin", {"item_code": b, "warehouse": wh}, "actual_qty", 0)
		check("B: setup - the Bin gate flags the overwritten Bin", _drifted(check_bin_ipb_drift, b))
		b2 = pack.std_item("_STD-RKB-B2")
		pack.scv_release(b2, cur.year, cur.month, 10)
		pr_b2 = _pr([(b2, 10, 10, wh)])
		frappe.db.set_value("Bin", {"item_code": b2, "warehouse": wh}, "actual_qty", 4)
		frappe.db.sql("""update `tabStock Ledger Entry` set actual_qty = 9 where voucher_no = %s and item_code = %s""",
			(pr_b2.name, b2))
		kernel_bins_from_stock_ledger.execute()
		check("B: each warehouse's Bin is re-derived from its stock ledger (6 and 4)",
			(_bin(b, wh), _bin(b, wh2)) == (6, 4), (_bin(b, wh), _bin(b, wh2)))
		check("B: the gate is clean for the item", not _drifted(check_bin_ipb_drift, b), _drifted(check_bin_ipb_drift, b))
		check("B: a scope whose stock ledger (9) disagrees with its balance (10) is left alone (Bin 4)",
			_bin(b2, wh) == 4, _bin(b2, wh))
		kernel_bins_from_stock_ledger.execute()
		check("B: a second run changes nothing", (_bin(b, wh), _bin(b, wh2), _bin(b2, wh)) == (6, 4, 4),
			(_bin(b, wh), _bin(b, wh2), _bin(b2, wh)))

		# ---- C ------------------------------------------------------------------
		pp = frappe.db.get_value("Inventory Period", {"company": pack.COMPANY, "period_year": prev.year,
			"period_month": prev.month})
		setts = {}
		for code in ("_STD-RKB-P", "_STD-RKB-Q"):
			it = pack.std_item(code)
			pack.scv_release(it, prev.year, prev.month, 10)
			pack.scv_release(it, cur.year, cur.month, 10)
			pr = _pr([(it, 10, 12, wh)], posting_date=str(add_days(prev, 1)))
			sett = StdEngine(pack.COMPANY, it, wh).close_period(year=prev.year, month=prev.month, sc=10,
				source=("Inventory Period", pp))
			sett = frappe.get_doc("Inventory Period Settlement", sett.name if hasattr(sett, "name") else sett)
			frappe.db.delete("Stock Ledger Entry", {"voucher_no": sett.name, "item_code": it, "posting_date": cur})
			setts[code] = (it, sett, pr)
		p, sett_p, _ = setts["_STD-RKB-P"]
		q, sett_q, pr_q = setts["_STD-RKB-Q"]
		carry = flt(frappe.db.get_value("Inventory Valuation Event", sett_p.sett_rev_event, "value_delta"))
		check("C: setup - a settlement of 20 with its day-1 carry missing from the stock ledger; the value gate flags it",
			carry == -20 and _drifted(check_sle_ipb_value_drift, p), (carry, _drifted(check_sle_ipb_value_drift, p)))
		frappe.db.sql("""update `tabStock Ledger Entry` set stock_value_difference = stock_value_difference + 5
			where voucher_no = %s and item_code = %s""", (pr_q.name, q))
		std_settlement_carry_stock_ledger.execute()
		row = frappe.get_all("Stock Ledger Entry", filters={"voucher_no": sett_p.name, "item_code": p, "posting_date": cur,
			"is_cancelled": 0}, fields=["voucher_type", "stock_value_difference", "actual_qty"])
		check("C: the carry row is written against the settlement on day 1 (-20, no quantity)",
			[(r.voucher_type, flt(r.stock_value_difference), flt(r.actual_qty)) for r in row]
			== [("Inventory Period Settlement", -20, 0)], row)
		check("C: the value gate is clean for the item", not _drifted(check_sle_ipb_value_drift, p),
			_drifted(check_sle_ipb_value_drift, p))
		check("C: a scope whose drift is not a missing carry is left alone",
			not frappe.db.exists("Stock Ledger Entry", {"voucher_no": sett_q.name, "item_code": q, "posting_date": cur}))
		std_settlement_carry_stock_ledger.execute()
		check("C: a second run writes nothing", frappe.db.count("Stock Ledger Entry", {"voucher_no": sett_p.name,
			"item_code": p, "posting_date": cur}) == 1)
	finally:
		frappe.db.rollback(save_point="sept_close_repairs")
