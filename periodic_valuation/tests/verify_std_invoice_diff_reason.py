"""Client ticket TSK-2026-01165 (01/12/2026). Run:
bench --site <site> execute periodic_valuation.tests.verify_std_invoice_diff_reason.run

  1  a Purchase Invoice price difference on a standard-cost item reads
     "invoice_diff" (point 5), still on the LC route: PPV pool +, GL PPV
     against SRBNB, the balance's value untouched
  2  its Cancellation mirrors it exactly: pool back, balance value and
     stock ledger untouched (the Moving Average reversal branches stay out)
  3  a Landed Cost Voucher still reads "landed_cost"
  4  the patch relabels an invoice difference written before
  5  the Item Standard Cost Version list shows and filters by Warehouse
     (point 3)

Savepoint-rolled-back; run on the throwaway site.
"""

import traceback

import frappe
from frappe.utils import flt, get_first_day, getdate, nowdate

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
		raise Exception("STD invoice difference reason failures: " + "; ".join(c[0] for c in failed))


def _events(doctype, name):
	return frappe.get_all("Inventory Valuation Event", filters={"source_doctype": doctype, "source_docname": name},
		fields=["name", "std_trans", "reason_code", "total_ac", "total_sc", "value_delta"])


def _state(item, d):
	from periodic_valuation.periodic_standard_cost.engine import StdEngine

	row = frappe.db.get_value("Inventory Period Balance", {"company": pack.COMPANY, "item_code": item,
		"period_year": d.year, "period_month": d.month}, ["reval_value", "closing_value", "closing_qty"], as_dict=True)
	sle = frappe.db.count("Stock Ledger Entry", {"item_code": item, "is_cancelled": 0})
	return (flt(row.reval_value, 2), flt(row.closing_value, 2), flt(row.closing_qty),
		flt(StdEngine(pack.COMPANY, item).pool_ppv(d.year, d.month), 2), sle)


def _lcv(pr, amount):
	account = frappe.db.get_value("Account", {"company": pack.COMPANY, "is_group": 0,
		"account_type": "Expenses Included In Valuation"}) or frappe.db.get_value("Account",
		{"company": pack.COMPANY, "is_group": 0, "root_type": "Expense"})
	doc = frappe.get_doc({"doctype": "Landed Cost Voucher", "company": pack.COMPANY, "posting_date": nowdate(),
		"purchase_receipts": [{"receipt_document_type": "Purchase Receipt", "receipt_document": pr.name,
			"supplier": pr.supplier, "grand_total": pr.grand_total}],
		"taxes": [{"expense_account": account, "description": "Freight", "amount": amount}],
		"distribute_charges_based_on": "Amount"})
	doc.get_items_from_purchase_receipts()
	doc.insert(ignore_permissions=True)
	doc.submit()
	return doc


def _run():
	from erpnext.stock.doctype.purchase_receipt.purchase_receipt import make_purchase_invoice

	from periodic_valuation.periodic_moving_average.cancellation import make_cancellation

	cur = get_first_day(getdate(nowdate()))
	wh, _ = pack.ensure_company()
	frappe.db.commit()
	frappe.db.savepoint("std_inv_reason")
	try:
		pack.make_period(cur.year, cur.month, "OPEN")
		frappe.db.set_single_value("Buying Settings", "maintain_same_rate", 0)
		it = pack.std_item("_STD-INV-REASON")
		pack.scv_release(it, cur.year, cur.month, 10)
		pr = pack.make_pr(it, wh, 10, 12)
		before = _state(it, cur)

		# ---- 1 ------------------------------------------------------------------
		pi = make_purchase_invoice(pr.name)
		for r in pi.items:
			r.rate = 15
		pi.bill_no, pi.bill_date = "INV-REASON-01165", nowdate()
		pi.insert(ignore_permissions=True)
		pi.submit()
		ev = _events("Purchase Invoice", pi.name)
		check("1: the invoice difference reads invoice_diff on the LC route",
			len(ev) == 1 and ev[0].std_trans == "LC" and ev[0].reason_code == "invoice_diff"
			and flt(ev[0].total_ac) == 30, ev)
		after_pi = _state(it, cur)
		check("1: PPV pool +30, balance value and stock ledger untouched",
			after_pi[3] == before[3] + 30 and after_pi[:3] == before[:3] and after_pi[4] == before[4],
			f"{before} -> {after_pi}")

		# ---- 2 ------------------------------------------------------------------
		cx = frappe.get_doc("Purchase Invoice", make_cancellation("Purchase Invoice", pi.name))
		cx.submit()
		mirror = _events("Purchase Invoice", cx.name)
		check("2: the Cancellation mirrors it exactly",
			len(mirror) == 1 and mirror[0].std_trans == "LC" and flt(mirror[0].total_ac) == -30, mirror)
		after_cx = _state(it, cur)
		check("2: pool back, balance value and stock ledger untouched", after_cx == before, f"{before} -> {after_cx}")

		# ---- 3 ------------------------------------------------------------------
		lcv = _lcv(pr, 20)
		ev = _events("Landed Cost Voucher", lcv.name)
		check("3: a Landed Cost Voucher still reads landed_cost",
			ev and all(e.reason_code == "landed_cost" for e in ev), ev)

		# ---- 4 ------------------------------------------------------------------
		pi2 = make_purchase_invoice(pr.name)
		for r in pi2.items:
			r.rate = 14
		pi2.bill_no, pi2.bill_date = "INV-REASON-01165-B", nowdate()
		pi2.insert(ignore_permissions=True)
		pi2.submit()
		name = _events("Purchase Invoice", pi2.name)[0].name
		frappe.db.set_value("Inventory Valuation Event", name, "reason_code", "landed_cost", update_modified=False)
		from periodic_valuation.patches.v1_0.std_invoice_diff_reason import execute

		execute()
		check("4: the patch relabels an invoice difference written before",
			frappe.db.get_value("Inventory Valuation Event", name, "reason_code") == "invoice_diff"
			and all(e.reason_code == "landed_cost" for e in _events("Landed Cost Voucher", lcv.name)))

		# ---- 5 ------------------------------------------------------------------
		wf = frappe.get_meta("Item Standard Cost Version").get_field("warehouse")
		check("5: the cost version list shows and filters by Warehouse", wf.in_list_view and wf.in_standard_filter)
	finally:
		frappe.db.rollback(save_point="std_inv_reason")
