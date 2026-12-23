"""DR-79 (2) for a document with value and no quantity (conformance 22/12/2026, GA-0003-02-R240). Run:
bench --site <site> execute periodic_valuation.tests.verify_std_settled_value_docs.run

A standard-cost item received 100 at its standard 10 and sold 60 in a month that is then settled; an invoice
price difference (30 dearer) or a landed cost (30) of that month is cancelled in the next one. The settlement
shared the 30 as 18 to consumption (COGS Adjustment) and 12 to ending stock; cancelled, the consumption share is
worked out again without it and moved back to price variance, so every account of the item ends where a twin
that never had the document stands. Before, COGS Adjustment kept 18 and price variance -18.

  1  invoice price difference, cancelled next month
  2  landed cost, cancelled next month
  3  the same invoice difference cancelled in its own month, still open: no settlement row

Savepoint-rolled-back; run on the throwaway site.
"""

import traceback

import frappe
from frappe.utils import add_days, add_months, flt, get_first_day, getdate, nowdate

from periodic_valuation.tests import uat_std_pack as pack
from periodic_valuation.tests.clock import at, steady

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
		raise Exception("STD settled value document failures: " + "; ".join(c[0] for c in failed))


def _stands(item):
	"""Net Dr - Cr by account (short names) of the item's valuation events."""
	from periodic_valuation.periodic_standard_cost.engine import StdEngine

	a = StdEngine(pack.COMPANY, item).accounts()
	short = {a.stock: "stock", a.ppv: "ppv", a.cogs_adj: "cogs_adj", a.grir: "grir", a.cogs: "cogs"}
	rows = frappe.db.sql("""SELECT g.account, SUM(g.debit - g.credit) FROM `tabGL Entry` g
		JOIN `tabInventory Valuation Event` e ON e.name = g.valuation_event_id
		WHERE e.item_code = %s AND g.is_cancelled = 0 GROUP BY g.account""", item)
	return {short.get(k, k): flt(v, 2) for k, v in rows if flt(v, 2)}


def _lcv(pr, amount, on):
	account = frappe.db.get_value("Account", {"company": pack.COMPANY, "is_group": 0,
		"account_type": "Expenses Included In Valuation"}) or frappe.db.get_value("Account",
		{"company": pack.COMPANY, "is_group": 0, "root_type": "Expense"})
	doc = frappe.get_doc({"doctype": "Landed Cost Voucher", "company": pack.COMPANY, "posting_date": str(on),
		"purchase_receipts": [{"receipt_document_type": "Purchase Receipt", "receipt_document": pr.name,
			"supplier": pr.supplier, "grand_total": pr.grand_total}],
		"taxes": [{"expense_account": account, "description": "Freight", "amount": amount}],
		"distribute_charges_based_on": "Amount"})
	doc.get_items_from_purchase_receipts()
	doc.insert(ignore_permissions=True)
	doc.submit()
	return doc


def _invoice(pr, rate, on, ref):
	from erpnext.stock.doctype.purchase_receipt.purchase_receipt import make_purchase_invoice

	inv = make_purchase_invoice(pr.name)
	inv.items[0].rate = rate
	inv.bill_no, inv.bill_date = ref, str(on)
	inv.posting_date, inv.set_posting_time = str(on), 1
	inv.insert(ignore_permissions=True)
	inv.submit()
	return inv


def _cancel(doctype, name, on):
	from periodic_valuation.periodic_moving_average.cancellation import make_cancellation

	doc = frappe.get_doc(doctype, make_cancellation(doctype, name))
	doc.posting_date, doc.set_posting_time = str(on), 1
	doc.save(ignore_permissions=True)
	doc.submit()
	return doc


def _settled_then_cancelled(wh, tag, kind, c, b, settle=True):
	from periodic_valuation.periodic_standard_cost.engine import StdEngine

	frappe.db.savepoint("std_value_docs")
	try:
		pack.freeze_open_periods()
		pack.make_period(b.year, b.month, "OPEN")
		with at(add_days(b, 9)):
			doc, twin = (pack.std_item(f"_STD-VALUE-{tag}-{n}") for n in ("DOC", "TWIN"))
			receipts = {}
			for i in (doc, twin):
				pack.scv_release(i, b.year, b.month, 10)
				receipts[i] = pack.make_pr(i, wh, 100, 10, posting_date=str(add_days(b, 1)))
			original = (_invoice(receipts[doc], 10.3, add_days(b, 2), f"INV-VALUE-{tag}") if kind == "invoice"
				else _lcv(receipts[doc], 30, add_days(b, 2)))
			for i in (doc, twin):
				pack.make_dn(i, wh, 60, posting_date=str(add_days(b, 5)))
		if not settle:
			with at(add_days(b, 9)):
				_cancel(original.doctype, original.name, add_days(b, 8))
			return doc, twin, None, original
		pack.open_month_after(b)
		sett = None
		for i in (doc, twin):
			period = frappe.db.get_value("Inventory Period", {"company": pack.COMPANY, "period_year": b.year, "period_month": b.month})
			s = StdEngine(pack.COMPANY, i).close_period(year=b.year, month=b.month, sc=10, source=("Inventory Period", period))
			sett = sett or s
		with at(add_days(c, 9)):
			x = _cancel(original.doctype, original.name, add_days(c, 8))
		return doc, twin, sett, x
	except Exception:
		frappe.db.rollback(save_point="std_value_docs")
		raise


def _case(label, wh, tag, kind, c, b):
	try:
		doc, twin, sett, x = _settled_then_cancelled(wh, tag, kind, c, b)
		check(f"{label}: the month's settlement shared the 30 as 18 to consumption and 12 to ending stock",
			(flt(sett.variance), flt(sett.out_var), flt(sett.es_var)) == (30, 18, 12),
			(sett.variance, sett.out_var, sett.es_var))
		rows = frappe.get_all("Inventory Valuation Event", filters={"source_docname": x.name, "is_cancelled": 0},
			fields=["std_trans", "reason_code", "total_ac"])
		check(f"{label}: the Cancellation mirrors the document and moves the consumption share back (an LC row, reason settlement)",
			any(r.reason_code == "settlement" and r.std_trans == "LC" and flt(r.total_ac) == 18 for r in rows), rows)
		check(f"{label}: every account of the item ends where its twin stands (COGS Adjustment and price variance at nothing)",
			_stands(doc) == _stands(twin), f"{_stands(doc)} twin {_stands(twin)}")
	finally:
		frappe.db.rollback(save_point="std_value_docs")


@steady(min_day=12, same_year=True)
def _run():
	c = get_first_day(getdate(nowdate()))
	b = get_first_day(add_months(c, -1))
	wh, _ = pack.ensure_company()
	frappe.db.set_single_value("Buying Settings", "maintain_same_rate", 0)
	frappe.db.set_single_value("Accounts Settings", "over_billing_allowance", 100)
	frappe.db.commit()
	_case("1 invoice difference", wh, "INV", "invoice", c, b)
	_case("2 landed cost", wh, "LCV", "lcv", c, b)
	try:
		doc, twin, _sett, _x = _settled_then_cancelled(wh, "OWN", "invoice", c, b, settle=False)
		check("3 cancelled in its own open month: no settlement row, the item ends where its twin stands",
			not frappe.db.exists("Inventory Valuation Event", {"item_code": doc, "reason_code": "settlement", "is_cancelled": 0})
			and _stands(doc) == _stands(twin), f"{_stands(doc)} twin {_stands(twin)}")
	finally:
		frappe.db.rollback(save_point="std_value_docs")
