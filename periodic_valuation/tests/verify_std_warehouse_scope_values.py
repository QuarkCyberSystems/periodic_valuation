"""Client ticket TSK-2026-01150, reopened 07/12/2026 - what else kept
September from closing on badiav16 (09/12/2026). Run:
bench --site <site> execute periodic_valuation.tests.verify_std_warehouse_scope_values.run

  A  an item valued per warehouse takes its standard cost per warehouse: a
     version without one is refused (MH S73 / S75 had blank versions that
     priced the warehouses' movements while their release revalued none of
     the warehouses' stock); a version with one is released. A blank one
     released before that prices no warehouse (DR-78): a posting is refused,
     naming the warehouse; a cost released for the warehouse revalues what
     the blank one had priced, whose receipt can then be cancelled
  B  a Standard Cost Estimate carries the warehouse to the version it
     releases; for a per-warehouse item a blank one is refused; for an item
     valued at company level the warehouse is dropped
  C  the value gate compares a per-warehouse item's balance row without a
     warehouse against nothing - at zero it is clean (S73 / S75 were flagged
     for their whole ledger), with a value it is flagged
  D  an item valued at company level holding stock in two warehouses (60 /
     40): a change of its standard writes its revaluation into the stock
     ledger shared 60 / 40 (MH S74: the row was skipped and the stock ledger
     fell behind for good); each warehouse is at its units times the new
     standard; the value gate is clean
  E  the same for a settlement: its ending-stock leg on the month's last day
     and the carry back on day 1 are shared 60 / 40 and net to zero
  F  shares when the warehouses net to zero: the whole amount to the
     warehouse of the latest movement
  G  patch std_value_rows_across_warehouses: D's rows removed (as the old
     code left them) are written back shared; the gate is clean; a second
     run writes nothing; an item whose drift is something else is left alone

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
		raise Exception("STD warehouse scope value failures: " + "; ".join(c[0] for c in failed))


def _item(code, per_warehouse):
	it = pack.std_item(code)
	frappe.db.set_value("Item", it, "valuation_includes_warehouse", 1 if per_warehouse else 0)
	frappe.db.set_value("Item", it, "settlement_view", "MTD")
	frappe.clear_document_cache("Item", it)
	return it


def _scv(item, d, sc, warehouse=None):
	doc = frappe.get_doc({"doctype": "Item Standard Cost Version", "company": pack.COMPANY, "item_code": item,
		"warehouse": warehouse, "valid_from_year": d.year, "valid_from_month": d.month, "standard_cost": sc,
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


def _rows(voucher, item):
	return frappe.get_all("Stock Ledger Entry", filters={"voucher_no": voucher, "item_code": item, "is_cancelled": 0},
		fields=["warehouse", "posting_date", "actual_qty", "stock_value_difference"], order_by="posting_date, warehouse")


def _by_wh(rows, day=None):
	out = {}
	for r in rows:
		if day is None or getdate(r.posting_date) == getdate(day):
			out[r.warehouse] = round(out.get(r.warehouse, 0) + flt(r.stock_value_difference), 2)
	return out


def _wh_value(item, wh):
	return round(flt(frappe.db.sql("""select sum(stock_value_difference) from `tabStock Ledger Entry`
		where item_code = %s and warehouse = %s and is_cancelled = 0""", (item, wh))[0][0]), 2)


def _drifts(item):
	from periodic_valuation.shared.integrity import check_sle_ipb_value_drift

	return [d for d in check_sle_ipb_value_drift(pack.COMPANY) if d["item_code"] == item]


def _refused(fn, needle):
	try:
		fn()
	except frappe.ValidationError as e:
		return needle in str(e)
	return False


def _run():
	from periodic_valuation.periodic_moving_average.cancellation import make_cancellation
	from periodic_valuation.periodic_moving_average.kernel import ScopeState, warehouse_value_shares
	from periodic_valuation.periodic_standard_cost.engine import StdEngine
	from periodic_valuation.patches.v1_0 import std_value_rows_across_warehouses

	cur = get_first_day(getdate(nowdate()))
	prev = add_months(cur, -1)
	wh, wh2 = pack.ensure_company()
	frappe.db.commit()
	frappe.db.savepoint("std_wh_scope_values")
	try:
		pack.make_period(prev.year, prev.month, "PREV_OPEN_UNSETTLED")
		pack.make_period(cur.year, cur.month, "OPEN")
		settings = frappe.db.get_value("Periodic Standard Cost Settings", {"company": pack.COMPANY})
		frappe.db.set_value("Periodic Standard Cost Settings", settings, {"block_negative_stock_std": 1,
			"revaluation_posting_date": "First day of the period", "mark_release_separation_required": 0})

		# ---- A ------------------------------------------------------------------
		w = _item("_STD-WSV-W", per_warehouse=True)
		check("A: a version without a warehouse is refused for an item valued per warehouse",
			_refused(lambda: _scv(w, cur, 10), "is valued per warehouse"))
		v = _scv(w, cur, 10, warehouse=wh)
		check("A: a version for one of its warehouses is released", v.status == "RELEASED" and v.warehouse == wh,
			(v.status, v.warehouse))
		# a version without a warehouse from before that refusal, with stock it priced
		old = _item("_STD-WSV-BLANK", per_warehouse=True)
		blank_version = _scv(old, cur, 3000, warehouse=wh)
		priced = pack.make_pr(old, wh, 5, 3000)
		frappe.db.set_value("Item Standard Cost Version", blank_version.name, "warehouse", None, update_modified=False)
		check("A: a released version without a warehouse prices no warehouse: a receipt is refused, naming the warehouse",
			_refused(lambda: pack.make_pr(old, wh, 1, 500), f"{old} in {wh}"))
		_scv(old, cur, 500, warehouse=wh)
		check("A: releasing 500 for the warehouse revalues the 5 it had priced at 3,000 to 2,500",
			_wh_value(old, wh) == 2500, _wh_value(old, wh))
		undone = frappe.get_doc("Purchase Receipt", make_cancellation("Purchase Receipt", priced.name))
		undone.submit()
		check("A: ...and the receipt it had priced can then be cancelled, leaving nothing", _wh_value(old, wh) == 0,
			_wh_value(old, wh))

		# ---- B ------------------------------------------------------------------
		def sce(item, warehouse=None):
			doc = frappe.get_doc({"doctype": "Standard Cost Estimate", "company": pack.COMPANY, "item_code": item,
				"warehouse": warehouse, "valid_from_year": cur.year, "valid_from_month": cur.month})
			doc.insert(ignore_permissions=True)
			frappe.db.set_value("Standard Cost Estimate", doc.name, {"status": "MARKED", "standard_cost": 11,
				"marked_by": pack.APPROVER})
			doc.reload()
			return doc

		est = sce(w, wh2)
		made = frappe.get_doc("Item Standard Cost Version", est.release())
		check("B: an estimate releases its version for its warehouse", made.warehouse == wh2
			and made.status == "RELEASED" and flt(made.standard_cost) == 11, (made.warehouse, made.status))
		blank = sce(w)
		check("B: an estimate without a warehouse is refused for a per-warehouse item",
			_refused(blank.release, "is valued per warehouse"))
		k0 = _item("_STD-WSV-K0", per_warehouse=False)
		made = frappe.get_doc("Item Standard Cost Version", sce(k0, wh).release())
		check("B: for an item valued at company level the warehouse is dropped", not made.warehouse, made.warehouse)

		# ---- C ------------------------------------------------------------------
		w2 = _item("_STD-WSV-W2", per_warehouse=True)
		_scv(w2, cur, 10, warehouse=wh)
		pack.make_pr(w2, wh, 10, 10)
		ScopeState(pack.COMPANY, w2, None).ensure_open_rows()
		stray = frappe.db.get_value("Inventory Period Balance", {"company": pack.COMPANY, "item_code": w2,
			"warehouse": "", "period_year": cur.year, "period_month": cur.month})
		check("C: setup - a balance row without a warehouse on the per-warehouse item", bool(stray))
		check("C: at zero the value gate leaves it alone (was: compared with the whole ledger, 100)",
			not _drifted_wh(_drifts(w2), "(company scope)"), _drifts(w2))
		frappe.db.set_value("Inventory Period Balance", stray, "closing_value", 7)
		check("C: holding value it is flagged", _drifted_wh(_drifts(w2), "(company scope)"), _drifts(w2))
		frappe.db.set_value("Inventory Period Balance", stray, "closing_value", 0)

		# ---- D ------------------------------------------------------------------
		k = _item("_STD-WSV-K", per_warehouse=False)
		_scv(k, cur, 10)
		pack.make_pr(k, wh, 100, 10)
		_transfer(k, 40, wh, wh2)
		change = _scv(k, cur, 12)
		rows = _rows(change.name, k)
		ive = round(flt(frappe.db.sql("""select sum(value_delta) from `tabInventory Valuation Event`
			where source_docname = %s and item_code = %s and is_cancelled = 0""", (change.name, k))[0][0]), 2)
		check("D: the change revalues the 100 units by 200", ive == 200, ive)
		check("D: its stock-ledger rows are shared 60 / 40 (120 / 80)", _by_wh(rows) == {wh: 120, wh2: 80}, rows)
		check("D: each warehouse is at its units times the new standard (720 / 480)",
			(_wh_value(k, wh), _wh_value(k, wh2)) == (720, 480), (_wh_value(k, wh), _wh_value(k, wh2)))
		check("D: the value gate is clean for the item", not _drifts(k), _drifts(k))

		# ---- E ------------------------------------------------------------------
		k2 = _item("_STD-WSV-K2", per_warehouse=False)
		_scv(k2, prev, 10)
		pack.make_pr(k2, wh, 100, 11, posting_date=str(add_days(prev, 1)))
		_transfer(k2, 40, wh, wh2, posting_date=str(add_days(prev, 2)))
		pp = frappe.db.get_value("Inventory Period", {"company": pack.COMPANY, "period_year": prev.year,
			"period_month": prev.month})
		sett = StdEngine(pack.COMPANY, k2, None).close_period(year=prev.year, month=prev.month, sc=10,
			source=("Inventory Period", pp))
		sett = frappe.get_doc("Inventory Period Settlement", sett.name if hasattr(sett, "name") else sett)
		rows = _rows(sett.name, k2)
		last = add_days(cur, -1)
		check("E: setup - the settlement puts the 100 variance on the ending stock", flt(sett.es_var, 2) == 100,
			sett.es_var)
		check("E: the last-day leg is shared 60 / 40", _by_wh(rows, last) == {wh: 60, wh2: 40}, rows)
		check("E: the day-1 carry is shared 60 / 40 back", _by_wh(rows, cur) == {wh: -60, wh2: -40}, rows)
		check("E: the value gate is clean for the item", not _drifts(k2), _drifts(k2))

		# ---- F ------------------------------------------------------------------
		z = _item("_STD-WSV-Z", per_warehouse=False)
		_scv(z, cur, 10)
		pack.make_pr(z, wh2, 10, 10)
		_transfer(z, 10, wh2, wh)
		pack.make_dn(z, wh, 10)
		check("F: warehouses netting to zero - the whole amount to the warehouse of the latest movement",
			warehouse_value_shares(pack.COMPANY, z, nowdate(), 50) == [(wh, 50)],
			warehouse_value_shares(pack.COMPANY, z, nowdate(), 50))
		check("F: shares of 100 over 60 / 40 units: 60 / 40",
			warehouse_value_shares(pack.COMPANY, k, nowdate(), 100) == [(wh2, 40), (wh, 60)],
			warehouse_value_shares(pack.COMPANY, k, nowdate(), 100))

		# ---- G ------------------------------------------------------------------
		frappe.db.delete("Stock Ledger Entry", {"voucher_no": change.name, "item_code": k})
		check("G: setup - with D's rows gone the gate flags 200",
			[round(flt(x["ipb_value"]) - flt(x["sle_value"]), 2) for x in _drifts(k)] == [200], _drifts(k))
		q = _item("_STD-WSV-Q", per_warehouse=False)
		_scv(q, cur, 10)
		pr_q = pack.make_pr(q, wh, 10, 10)
		_transfer(q, 4, wh, wh2)
		frappe.db.sql("""update `tabStock Ledger Entry` set stock_value_difference = stock_value_difference + 5
			where voucher_no = %s and item_code = %s""", (pr_q.name, q))
		std_value_rows_across_warehouses.execute()
		check("G: the rows are written back shared 60 / 40", _by_wh(_rows(change.name, k)) == {wh: 120, wh2: 80},
			_rows(change.name, k))
		check("G: the gate is clean for the item", not _drifts(k), _drifts(k))
		check("G: an item whose drift is not its missing rows is left alone", len(_drifts(q)) == 1, _drifts(q))
		std_value_rows_across_warehouses.execute()
		check("G: a second run writes nothing", len(_rows(change.name, k)) == 2, _rows(change.name, k))
	finally:
		frappe.db.rollback(save_point="std_wh_scope_values")


def _drifted_wh(drifts, warehouse):
	return [d for d in drifts if d["warehouse"] == warehouse]
