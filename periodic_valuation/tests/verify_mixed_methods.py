# Copyright (c) 2026, Quark Cyber Systems
# License: GNU General Public License v3. See license.txt

"""One document with a moving average item and a standard cost item. Run:
bench --site <site> execute periodic_valuation.tests.verify_mixed_methods.run

Each valuation method posts its own rows. Before, the method whose row came
first posted and the other's rows were lost: no valuation event, no balance,
no ledger, on a document that read Submitted.

Every document is posted twice: both items on one document, and the same rows
as two documents of twin items. Events, balances and stock ledger have to be
the same item by item, and the ledger account by account; the main figures are
also written out here. The whole chain runs with either item in the first row.

Moving average item: received at 11. Standard cost item: standard 10,
received at 12. Savepoint-rolled-back; run on the throwaway site.
"""

import frappe
from frappe.utils import add_days, flt, get_first_day, getdate, nowdate

from periodic_valuation.tests import uat_std_pack as pack

CHECKS = []
MAP, STD = "Periodic Moving Average", "Periodic Standard Cost"
IVE, IPB = "Inventory Valuation Event", "Inventory Period Balance"


def check(label, ok, detail=""):
	CHECKS.append((label, bool(ok)))
	print(("PASS " if ok else "FAIL ") + label + (f" - {detail}" if detail and not ok else ""))


def run():
	env = _setup()  # commits the company and its accounts
	for case in CASES:
		frappe.db.savepoint("mixed_case")
		try:
			case(env)
		except Exception as exc:
			check(f"{case.__name__} ran to the end", False, f"{type(exc).__name__}: {frappe.utils.strip_html(str(exc))[:400]}")
			if frappe.conf.get("mixed_raise"):
				raise
		finally:
			frappe.db.rollback(save_point="mixed_case")
			frappe.clear_cache()
	frappe.db.rollback()
	failed = [c for c in CHECKS if not c[1]]
	print(f"\nmixed methods: {len(CHECKS) - len(failed)}/{len(CHECKS)} checks passed")
	if failed:
		raise Exception("mixed methods failures: " + "; ".join(c[0] for c in failed))
	return True


# ----------------------------------------------------------------- fixtures
def _setup():
	wh, wh2 = pack.ensure_company()
	company = pack.COMPANY
	if not frappe.db.exists("Periodic Moving Average Settings", {"company": company}):
		frappe.get_doc({"doctype": "Periodic Moving Average Settings", "company": company,
			"prd_account": pack.make_acc("MAP PRD", "Expense"),
			"price_difference_account": pack.make_acc("MAP Price Difference", "Expense"),
			"fx_gain_loss_account": pack.make_acc("MAP FX", "Expense"),
			"stock_rounding_adjustment_account": pack.make_acc("MAP Rounding", "Expense"),
			"inventory_variance_account": pack.make_acc("MAP Count Variance", "Expense"),
			"stock_revaluation_account": pack.make_acc("MAP Revaluation", "Expense")}).insert(ignore_permissions=True)
	frappe.db.commit()
	stock = frappe.db.get_value("Company", company, ["default_inventory_account", "stock_received_but_not_billed", "default_expense_account"], as_dict=True)
	std = frappe.db.get_value("Periodic Standard Cost Settings", {"company": company}, "ppv_account")
	return frappe._dict(company=company, wh=wh, wh2=wh2, stock=stock.default_inventory_account, grir=stock.stock_received_but_not_billed,
		cogs=stock.default_expense_account, ppv=std, freight=f"STD Freight Charges - {pack.ABBR}")


def _open_month(env):
	day = get_first_day(getdate(nowdate()))
	pack.make_period(day.year, day.month, "OPEN")
	frappe.db.set_single_value("Stock Settings", "allow_negative_stock", 0)
	return day


def _item(code, method, standard=10):
	pack.std_item(code) if method == STD else None
	if method == MAP and not frappe.db.exists("Item", code):
		frappe.get_doc({"doctype": "Item", "item_code": code, "item_name": code, "item_group": frappe.db.get_value("Item Group", {"is_group": 0}),
			"stock_uom": "Nos", "is_stock_item": 1, "valuation_method": MAP}).insert(ignore_permissions=True)
	if method == STD:
		day = getdate(nowdate())
		pack.scv_release(code, day.year, day.month, standard)
	return code


class Pair:
	"""The two items, on one document (`together`) or on one each."""

	def __init__(self, env, tag, together, std_first=False):
		self.env, self.together = env, together
		self.m, self.s = _item(f"_MX-{tag}-M", MAP), _item(f"_MX-{tag}-S", STD)
		self.std_first = std_first
		self.docs = []

	def post(self, doctype, rows, **header):
		"""`rows`: {item: row}. Returns the documents submitted."""
		order = [self.s, self.m] if self.std_first else [self.m, self.s]
		groups = [[rows[i] for i in order]] if self.together else [[rows[i]] for i in order]
		out = []
		for group in groups:
			doc = frappe.get_doc({"doctype": doctype, "company": self.env.company, "posting_date": nowdate(), "set_posting_time": 1,
				**header, "items": [dict(row) for row in group]})
			doc.insert(ignore_permissions=True)
			doc.submit()
			out.append(doc)
		self.docs = out
		return out

	def each(self, qty_m, qty_s=None, rate_m=11, rate_s=12, **row):
		base = {"warehouse": self.env.wh, **row}
		return {self.m: {**base, "item_code": self.m, "qty": qty_m, "rate": rate_m},
			self.s: {**base, "item_code": self.s, "qty": qty_m if qty_s is None else qty_s, "rate": rate_s}}


def _pairs(env, tag, std_first):
	return Pair(env, f"{tag}{int(std_first)}", True, std_first), Pair(env, f"{tag}{int(std_first)}T", False, std_first)


# ------------------------------------------------------------------ readers
def _events(item, docs=None):
	"""What was booked for the item: kind, quantity and values of each event."""
	filters = {"item_code": item, "is_cancelled": 0}
	if docs is not None:
		filters["source_docname"] = ("in", [d.name for d in docs])
	return [(e.std_trans or e.reason_code, flt(e.qty_adj if e.std_trans else e.qty_basis), flt(e.value_delta, 2), flt(e.total_sc, 2), flt(e.total_ac, 2))
		for e in frappe.get_all(IVE, filters=filters, fields=["std_trans", "reason_code", "qty_adj", "qty_basis", "value_delta", "total_sc", "total_ac"],
			order_by="creation, name")]


def _movements(item, docs):
	return [(m.movement_type, flt(m.qty_delta)) for m in frappe.get_all("Stock Movement Event", filters={"item_code": item,
		"source_docname": ("in", [d.name for d in docs])}, fields=["movement_type", "qty_delta"], order_by="creation, name")]


def _balance(item):
	return [tuple(flt(v, 2) for v in row) for row in frappe.get_all(IPB, filters={"item_code": item}, order_by="period_year, period_month",
		fields=["receipt_qty", "receipt_value", "issue_qty", "issue_value", "adjust_qty", "adjust_value", "closing_qty", "closing_value", "ppv_pool"], as_list=True)]


def _closing(item):
	row = _balance(item)
	return (row[-1][6], row[-1][7]) if row else (0, 0)


def _stock_ledger(item, docs=None):
	where, values = "", [item]
	if docs is not None:
		where, values = " and voucher_no in %s", [item, tuple(d.name for d in docs)]
	return [tuple(flt(x, 2) if not isinstance(x, str) else x for x in row) for row in frappe.db.sql(f"""select warehouse, sum(actual_qty), sum(stock_value_difference)
		from `tabStock Ledger Entry` where item_code = %s and is_cancelled = 0 {where} group by warehouse order by warehouse""", values)]


def _ledger(docs):
	rows = frappe.db.sql("""select account, sum(debit - credit) from `tabGL Entry` where voucher_no in %s and is_cancelled = 0 group by account""",
		(tuple(d.name for d in docs),))
	return {account: flt(amount, 2) for account, amount in rows if flt(amount, 2)}


def _same(label, one, two):
	"""The mixed document against the separate ones, and its ledger balances."""
	for name, a, b in (("moving average", one.m, two.m), ("standard cost", one.s, two.s)):
		check(f"{label}: the {name} row posts what it posts alone", _events(a, one.docs) == _events(b, two.docs) != []
			and _movements(a, one.docs) == _movements(b, two.docs) and _balance(a) == _balance(b)
			and _stock_ledger(a, one.docs) == _stock_ledger(b, two.docs),
			f"{_events(a, one.docs)} {_events(b, two.docs)} | {_balance(a)} {_balance(b)}")
	mixed, apart = _ledger(one.docs), _ledger(two.docs)
	check(f"{label}: so does the ledger, and it balances", mixed == apart and not flt(sum(mixed.values()), 2), f"{mixed} {apart}")
	return mixed


def _cancel(doc, edit=None):
	from periodic_valuation.periodic_moving_average.cancellation import make_cancellation

	out = frappe.get_doc(doc.doctype, make_cancellation(doc.doctype, doc.name))
	if edit:
		edit(out)
		out.save(ignore_permissions=True)
	out.submit()
	return out


def _cancel_all(label, one, two):
	"""Cancels what each posted last: the two stay equal, and the mixed
	document and its Cancellation leave nothing on any account."""
	before = {i: _closing(i) for i in (one.m, one.s)}
	docs = one.docs
	one.docs, two.docs = [_cancel(d) for d in reversed(docs)], [_cancel(d) for d in reversed(two.docs)]
	_same(f"{label}, cancelled", one, two)
	check(f"{label}, cancelled: nothing is left of it on the ledger", _ledger(docs + one.docs) == {}, str(_ledger(docs + one.docs)))
	return before


def _refusal(act):
	frappe.db.savepoint("mixed_refusal")
	try:
		act()
		return ""
	except Exception as exc:
		frappe.clear_last_message()
		return frappe.utils.strip_html(str(exc)) or "refused"
	finally:
		frappe.db.rollback(save_point="mixed_refusal")


# -------------------------------------------------------------------- cases
def _chain(env, std_first):
	"""Receipt, delivery, issue, transfer, invoices that move stock, returns."""
	_open_month(env)
	tag = "standard cost first" if std_first else "moving average first"
	one, two = _pairs(env, "C", std_first)
	step = lambda what: f"{what} ({tag})"

	receipts = [p.post("Purchase Receipt", p.each(100), supplier=pack.SUPPLIER) for p in (one, two)]
	ledger = _same(step("receipt of 100 each"), one, two)
	check(step("receipt: 1,100 and 1,000 into stock, 200 variance, 2,300 owed"), ledger == {env.stock: 2100, env.ppv: 200, env.grir: -2300}
		and (_closing(one.m), _closing(one.s)) == ((100, 1100), (100, 1000)), f"{ledger} {_closing(one.m)} {_closing(one.s)}")

	deliveries = [p.post("Delivery Note", p.each(30, rate_m=25, rate_s=25), customer=pack.CUSTOMER) for p in (one, two)]
	ledger = _same(step("delivery of 30 each"), one, two)
	check(step("delivery: 330 and 300 to cost of goods sold"), ledger == {env.stock: -630, env.cogs: 630}
		and (_closing(one.m), _closing(one.s)) == ((70, 770), (70, 700)), str(ledger))
	_cancel_all(step("delivery"), one, two)
	check(step("delivery, cancelled: 100 each again"), (_closing(one.m), _closing(one.s)) == ((100, 1100), (100, 1000)))
	deliveries = [p.post("Delivery Note", p.each(30, rate_m=25, rate_s=25), customer=pack.CUSTOMER) for p in (one, two)]

	issue = lambda p: {i: {"item_code": i, "qty": 10, "s_warehouse": env.wh, "expense_account": env.freight} for i in (p.m, p.s)}
	for p in (one, two):
		p.post("Stock Entry", issue(p), stock_entry_type="Material Issue")
	ledger = _same(step("material issue of 10 each"), one, two)
	check(step("issue: 110 and 100 leave stock"), ledger.get(env.stock) == -210, str(ledger))
	_cancel_all(step("material issue"), one, two)

	move = lambda p: {i: {"item_code": i, "qty": 5, "s_warehouse": env.wh, "t_warehouse": env.wh2} for i in (p.m, p.s)}
	for p in (one, two):
		p.post("Stock Entry", move(p), stock_entry_type="Material Transfer")
	_same(step("transfer of 5 each"), one, two)
	check(step("transfer: 5 of each arrive, the value stays"), [flt(frappe.db.get_value("Bin", {"item_code": i, "warehouse": env.wh2}, "actual_qty"))
		for i in (one.m, one.s)] == [5, 5] and (_closing(one.m), _closing(one.s)) == ((70, 770), (70, 700)))
	_cancel_all(step("transfer"), one, two)

	for p in (one, two):
		p.post("Purchase Invoice", p.each(10), supplier=pack.SUPPLIER, update_stock=1)
	ledger = _same(step("purchase invoice that moves stock"), one, two)
	check(step("purchase invoice: 110 and 100 into stock, 20 variance"), (ledger.get(env.stock), ledger.get(env.ppv)) == (210, 20), str(ledger))
	_cancel_all(step("purchase invoice that moves stock"), one, two)

	for p in (one, two):
		p.post("Sales Invoice", p.each(4, rate_m=25, rate_s=25), customer=pack.CUSTOMER, update_stock=1)
	ledger = _same(step("sales invoice that moves stock"), one, two)
	check(step("sales invoice: 44 and 40 leave stock"), ledger.get(env.stock) == -84, str(ledger))
	_cancel_all(step("sales invoice that moves stock"), one, two)

	for p, docs in ((one, deliveries[0]), (two, deliveries[1])):
		p.docs = [_return(d, 5) for d in docs]
	ledger = _same(step("customers return 5 each"), one, two)
	check(step("return: 55 and 50 back into stock"), ledger.get(env.stock) == 105 and (_closing(one.m), _closing(one.s)) == ((75, 825), (75, 750)), str(ledger))
	_cancel_all(step("customers' return"), one, two)

	for p, docs in ((one, receipts[0]), (two, receipts[1])):
		p.docs = [_return(d, 10) for d in docs]
	ledger = _same(step("10 each go back to the supplier"), one, two)
	check(step("return to the supplier: 110 and 100 leave stock, 20 variance back"), ledger == {env.stock: -210, env.ppv: -20, env.grir: 230}, str(ledger))
	_cancel_all(step("return to the supplier"), one, two)
	check(step("after all of it 70 each are left, at 770 and 700"), (_closing(one.m), _closing(one.s)) == ((70, 770), (70, 700)),
		f"{_closing(one.m)} {_closing(one.s)}")


def _return(doc, qty):
	from erpnext.controllers.sales_and_purchase_return import make_return_doc

	back = make_return_doc(doc.doctype, doc.name)
	back.posting_date, back.set_posting_time = nowdate(), 1
	for row in back.items:
		row.qty = -qty
		if row.meta.has_field("received_qty"):
			row.received_qty = -qty
	back.insert(ignore_permissions=True)
	back.submit()
	return back


def _map_first(env):
	_chain(env, False)


def _std_first(env):
	_chain(env, True)


def _charges(env):
	"""A landed cost voucher and an invoice at another price, on a mixed receipt."""
	_open_month(env)
	for std_first in (False, True):
		tag = "standard cost first" if std_first else "moving average first"
		one, two = _pairs(env, "L", std_first)
		receipts = [p.post("Purchase Receipt", p.each(100), supplier=pack.SUPPLIER) for p in (one, two)]
		for p, docs in ((one, receipts[0]), (two, receipts[1])):
			p.docs = [_landed(env, d, 40 if p.together else 20) for d in docs]
		ledger = _same(f"freight on the receipt ({tag})", one, two)
		check(f"freight: 20 into the moving average item, 20 into the variance ({tag})", ledger == {env.stock: 20, env.ppv: 20, env.freight: -40}
			and (_closing(one.m), _closing(one.s)) == ((100, 1120), (100, 1000)), f"{ledger} {_closing(one.m)}")
		_cancel_all(f"freight ({tag})", one, two)
		for p, docs in ((one, receipts[0]), (two, receipts[1])):
			p.docs = [_invoiced(d, 1) for d in docs]
		ledger = _same(f"invoiced 1 a unit dearer ({tag})", one, two)
		check(f"invoice: 100 into the moving average item, 100 into the variance ({tag})", (ledger.get(env.stock), ledger.get(env.ppv)) == (100, 100)
			and (_closing(one.m), _closing(one.s)) == ((100, 1200), (100, 1000)), f"{ledger} {_closing(one.m)}")
		_cancel_all(f"invoice ({tag})", one, two)
		for p, docs in ((one, receipts[0]), (two, receipts[1])):
			p.docs = docs
		_cancel_all(f"receipt ({tag})", one, two)
		check(f"receipt, cancelled: nothing left ({tag})", (_closing(one.m), _closing(one.s)) == ((0, 0), (0, 0)), f"{_closing(one.m)} {_closing(one.s)}")


def _landed(env, receipt, amount):
	doc = frappe.get_doc({"doctype": "Landed Cost Voucher", "company": env.company, "posting_date": nowdate(), "distribute_charges_based_on": "Qty",
		"purchase_receipts": [{"receipt_document_type": "Purchase Receipt", "receipt_document": receipt.name, "supplier": receipt.supplier,
			"grand_total": receipt.grand_total}],
		"taxes": [{"expense_account": env.freight, "description": "freight", "amount": amount}]})
	doc.get_items_from_purchase_receipts()
	doc.insert(ignore_permissions=True)
	doc.submit()
	return doc


def _invoiced(receipt, dearer):
	from erpnext.stock.doctype.purchase_receipt.purchase_receipt import make_purchase_invoice

	doc = make_purchase_invoice(receipt.name)
	doc.posting_date, doc.set_posting_time = nowdate(), 1
	for row in doc.items:
		row.rate = flt(row.rate) + dearer
	doc.insert(ignore_permissions=True)
	doc.submit()
	return doc


def _counts(env):
	"""The opening entry and a count, in either order."""
	_open_month(env)
	for std_first in (False, True):
		tag = "standard cost first" if std_first else "moving average first"
		one, two = _pairs(env, "R", std_first)
		for p in (one, two):
			p.post("Stock Reconciliation", {i: {"item_code": i, "warehouse": env.wh, "qty": 10, "valuation_rate": rate} for i, rate in ((p.m, 11), (p.s, 12))},
				purpose="Opening Stock", expense_account=frappe.db.get_value("Account", {"company": env.company, "account_name": "Temporary Opening"}))
		_same(f"stock reconciliation ({tag})", one, two)
		check(f"reconciliation: 10 each, at 110 and 100 ({tag})", (_closing(one.m), _closing(one.s)) == ((10, 110), (10, 100)), f"{_closing(one.m)} {_closing(one.s)}")
		posted = lambda: [(_events(i), frappe.db.count("Stock Ledger Entry", {"item_code": i})) for i in (one.m, one.s)]  # noqa: E731
		held, opening = posted(), one.docs[0]
		opening.update_stock_ledger()
		check(f"entered twice, it posts once ({tag})", posted() == held and _closing(one.m) == (10, 110), f"{held} {posted()}")
		for p in (one, two):
			p.post("Stock Count", {i: {"item_code": i, "warehouse": env.wh, "counted_qty": 8} for i in (p.m, p.s)})
		_same(f"stock count ({tag})", one, two)
		check(f"count: 2 of each missing, 88 and 80 left ({tag})", (_closing(one.m), _closing(one.s)) == ((8, 88), (8, 80)), f"{_closing(one.m)} {_closing(one.s)}")
		held = posted()
		opening.update_stock_ledger()
		check(f"the reconciliation entered again does not undo the count ({tag})", posted() == held and (_closing(one.m), _closing(one.s)) == ((8, 88), (8, 80)),
			f"{_closing(one.m)} {_closing(one.s)}")


def _production(env):
	"""One component of each method; the product of each."""
	_open_month(env)
	one = Pair(env, "P", True)
	one.post("Purchase Receipt", one.each(100), supplier=pack.SUPPLIER)
	for method, standard, stock, ppv in ((STD, 25, 50, 0), (MAP, None, 0, 0)):
		product = _item(f"_MX-FG-{'S' if method == STD else 'M'}", method, standard or 10)
		before = _closing(one.m), _closing(one.s)
		entry = _made(env, product, [one.m, one.s], 10)
		# 10 made of 10 x 11 and 10 x 10: 210; a standard of 25 receives them at 250
		value = 250 if method == STD else 210
		check(f"production of a {method} product: both components leave stock and the product arrives", (_closing(one.m), _closing(one.s), _closing(product)) == (
			(before[0][0] - 10, before[0][1] - 110), (before[1][0] - 10, before[1][1] - 100), (10, value)),
			f"{_closing(one.m)} {_closing(one.s)} {_closing(product)}")
		ledger = _ledger([entry])
		check(f"... and the ledger balances ({method})", ledger.get(env.stock) == value - 210 or (value == 210 and env.stock not in ledger), str(ledger))
		check(f"... and balances to nothing ({method})", not flt(sum(ledger.values()), 2), str(ledger))
		undone = _cancel(entry)
		check(f"cancelled, everything is where it was ({method})", (_closing(one.m), _closing(one.s), _closing(product)) == (*before, (0, 0))
			and _ledger([entry, undone]) == {}, f"{_closing(one.m)} {_closing(one.s)} {_closing(product)} {_ledger([entry, undone])}")


def _made(env, product, components, qty):
	from erpnext.manufacturing.doctype.work_order.work_order import make_stock_entry

	bom = frappe.get_doc({"doctype": "BOM", "item": product, "company": env.company, "quantity": 1, "is_active": 1, "is_default": 1,
		"currency": frappe.get_cached_value("Company", env.company, "default_currency"), "conversion_rate": 1,
		"items": [{"item_code": c, "qty": 1, "rate": 10, "source_warehouse": env.wh} for c in components]})
	bom.insert(ignore_permissions=True)
	bom.submit()
	order = frappe.get_doc({"doctype": "Work Order", "production_item": product, "bom_no": bom.name, "qty": qty, "company": env.company, "skip_transfer": 1,
		"wip_warehouse": env.wh2, "fg_warehouse": env.wh, "source_warehouse": env.wh, "planned_start_date": nowdate()})
	order.get_items_and_operations_from_bom()
	for row in order.required_items:
		row.source_warehouse = env.wh
	order.insert(ignore_permissions=True)
	order.submit()
	entry = frappe.get_doc(make_stock_entry(order.name, "Manufacture", qty))
	entry.insert(ignore_permissions=True)
	entry.submit()
	return entry


def _bundle(env):
	"""The parts of a product bundle share one delivery row."""
	_open_month(env)
	one = Pair(env, "B", True)
	one.post("Purchase Receipt", one.each(100), supplier=pack.SUPPLIER)
	kit = "_MX-KIT"
	if not frappe.db.exists("Item", kit):
		frappe.get_doc({"doctype": "Item", "item_code": kit, "item_name": kit, "item_group": frappe.db.get_value("Item Group", {"is_group": 0}),
			"stock_uom": "Nos", "is_stock_item": 0}).insert(ignore_permissions=True)
	frappe.get_doc({"doctype": "Product Bundle", "new_item_code": kit, "items": [{"item_code": one.m, "qty": 2}, {"item_code": one.s, "qty": 3}]}).insert(
		ignore_permissions=True)
	delivery = frappe.get_doc({"doctype": "Delivery Note", "company": env.company, "customer": pack.CUSTOMER, "posting_date": nowdate(), "set_posting_time": 1,
		"items": [{"item_code": kit, "qty": 10, "rate": 100, "warehouse": env.wh}]})
	delivery.insert(ignore_permissions=True)
	delivery.submit()
	check("a kit of 2 and 3, ten times: 20 and 30 leave stock", (_closing(one.m), _closing(one.s)) == ((80, 880), (70, 700)), f"{_closing(one.m)} {_closing(one.s)}")
	check("... at 220 and 300", _ledger([delivery]) == {env.stock: -520, env.cogs: 520}, str(_ledger([delivery])))
	held = [_events(i) for i in (one.m, one.s)]
	delivery.update_stock_ledger()
	check("entered twice, it posts once", [_events(i) for i in (one.m, one.s)] == held)


def _earlier_month(env):
	"""Dated in the previous month while it is open: each item's own carry."""
	day = _open_month(env)
	last = getdate(add_days(day, -1))
	pack.make_period(last.year, last.month, "PREV_OPEN_UNSETTLED")
	for std_first in (False, True):
		tag = "standard cost first" if std_first else "moving average first"
		one, two = _pairs(env, "E", std_first)
		for p in (one, two):
			pack.scv_release(p.s, last.year, last.month, 10) if not frappe.db.exists("Item Standard Cost Version", {"item_code": p.s, "valid_from_month": last.month,
				"valid_from_year": last.year}) else None
			p.post("Purchase Receipt", p.each(20), supplier=pack.SUPPLIER, posting_date=str(last))
		_same(f"receipt dated last month ({tag})", one, two)
		check(f"last month closes at 220 and 200, and this month too ({tag})", [[row[6:8] for row in _balance(i)] for i in (one.m, one.s)] == [
			[(20, 220), (20, 220)], [(20, 200), (20, 200)]], f"{_balance(one.m)} {_balance(one.s)}")


def _entered_twice(env):
	"""DR-17, and the retry after one method posted and the other did not."""
	from periodic_valuation.periodic_standard_cost import kernel

	_open_month(env)
	one = Pair(env, "T", True)
	receipt, = one.post("Purchase Receipt", one.each(100), supplier=pack.SUPPLIER)
	held = [(_events(i), _balance(i), _stock_ledger(i)) for i in (one.m, one.s)], _ledger([receipt])
	receipt.update_stock_ledger()
	check("a receipt entered twice posts once", held == ([(_events(i), _balance(i), _stock_ledger(i)) for i in (one.m, one.s)], _ledger([receipt])))

	delivery = _half_posted(env, one, "Delivery Note", one.each(30, rate_m=25, rate_s=25), customer=pack.CUSTOMER)
	check("as it was before: the standard cost row of the delivery is lost", (_closing(one.m), _closing(one.s), _ledger([delivery])) == (
		(70, 770), (100, 1000), {env.stock: -330, env.cogs: 330}), f"{_closing(one.m)} {_closing(one.s)}")
	delivery.update_stock_ledger()
	check("entered again, only the lost row posts", (_closing(one.m), _closing(one.s), _ledger([delivery])) == (
		(70, 770), (70, 700), {env.stock: -630, env.cogs: 630}), f"{_closing(one.m)} {_closing(one.s)} {_ledger([delivery])}")
	check("... on the document's own row", frappe.db.get_value(IVE, {"source_docname": delivery.name, "item_code": one.s}, "source_detail_name") == next(
		row.name for row in delivery.items if row.item_code == one.s))

	other = _half_posted(env, one, "Delivery Note", one.each(10, rate_m=25, rate_s=25), customer=pack.CUSTOMER)
	frappe.clear_messages()
	undone = _cancel(other)
	check("a document that lost a row can still be cancelled: what it posted is reversed, and the rest is said", (_closing(one.m), _closing(one.s)) == ((70, 770), (70, 700))
		and _ledger([other, undone]) == {} and "nothing to reverse" in str(frappe.get_message_log()), f"{_closing(one.m)} {_closing(one.s)} {frappe.get_message_log()}")

	last, = one.post("Delivery Note", one.each(5, rate_m=25, rate_s=25), customer=pack.CUSTOMER)
	stranger = _item("_MX-OTHER", MAP)
	pack.make_pr(stranger, env.wh, 10, 11)

	def swap(doc):
		doc.items = [row for row in doc.items if row.item_code == one.m]
		doc.items[0].item_code, doc.items[0].idx = stranger, 1

	said = _refusal(lambda: _cancel(last, swap))
	check("a Cancellation of an item the document does not have is still refused", bool(said), "accepted")
	check("the standard cost kernel asks the same question", "rows_to_post" in kernel.post_via_std_kernel.__code__.co_names)


def _moving_average_lost(env):
	"""The other direction: the standard cost row came first and the moving
	average row was lost."""
	_open_month(env)
	one = Pair(env, "TM", True)
	one.post("Purchase Receipt", one.each(100), supplier=pack.SUPPLIER)
	rows = lambda qty: one.each(qty, rate_m=25, rate_s=25)
	delivery = _half_posted(env, one, "Delivery Note", rows(30), lost=one.m, customer=pack.CUSTOMER)
	check("the moving average row of the delivery is lost", (_closing(one.m), _closing(one.s), _ledger([delivery])) == (
		(100, 1100), (70, 700), {env.stock: -300, env.cogs: 300}), f"{_closing(one.m)} {_closing(one.s)}")
	delivery.update_stock_ledger()
	check("entered again, only that row posts", (_closing(one.m), _closing(one.s), _ledger([delivery])) == (
		(70, 770), (70, 700), {env.stock: -630, env.cogs: 630}), f"{_closing(one.m)} {_closing(one.s)}")

	other = _half_posted(env, one, "Delivery Note", rows(10), lost=one.m, customer=pack.CUSTOMER)
	frappe.clear_messages()
	undone = _cancel(other)
	check("cancelled, its standard cost row is reversed and the moving average item is named", (_closing(one.m), _closing(one.s)) == ((70, 770), (70, 700))
		and _ledger([other, undone]) == {} and f"never posted {one.m}" in str(frappe.get_message_log()), f"{_closing(one.m)} {_closing(one.s)}")

	whole, = one.post("Delivery Note", rows(5), customer=pack.CUSTOMER)
	undone = _cancel(whole)
	held = [(_events(i), _balance(i), _stock_ledger(i)) for i in (one.m, one.s)], _ledger([whole, undone])
	undone.update_stock_ledger()
	check("a Cancellation entered twice posts once", held == ([(_events(i), _balance(i), _stock_ledger(i)) for i in (one.m, one.s)], _ledger([whole, undone])))


def _strangers(env):
	"""A Cancellation has the items of its original. One that names another item
	is refused, also where the original posted nothing of that item's method."""
	_open_month(env)
	have, other = Pair(env, "TS", True), Pair(env, "TO", True)
	for pair in (have, other):
		pair.post("Purchase Receipt", pair.each(100), supplier=pack.SUPPLIER)
	for mine, stranger, what in ((have.m, other.s, "a standard cost item on the Cancellation of a moving average issue"),
			(have.s, other.m, "a moving average item on the Cancellation of a standard cost issue")):
		issue = frappe.get_doc({"doctype": "Stock Entry", "stock_entry_type": "Material Issue", "company": pack.COMPANY, "items": [
			{"item_code": mine, "qty": 10, "s_warehouse": env.wh, "expense_account": env.freight}]}).insert(ignore_permissions=True)
		issue.submit()

		def swapped(doc):
			doc.items[0].update({"item_code": stranger, "item_name": stranger})

		def added(doc):
			row = doc.items[0].as_dict()
			doc.append("items", {**{field: row[field] for field in ("qty", "s_warehouse", "t_warehouse", "expense_account", "uom", "stock_uom",
				"conversion_factor", "transfer_qty", "cost_center")}, "item_code": stranger})

		# refused at save since fix/cancellation-quantities: a Stock Entry
		# Cancellation's row is its original's row in its own place (it was
		# refused at submit by the kernel, "no valuation events found")
		for how, edit in (("in place of it", swapped), ("beside it", added)):
			said = _refusal(lambda edit=edit: _cancel(issue, edit))
			check(f"{what}, {how}, is refused", "taken back as it was posted" in said
				and ("is not row" in said or "is no row" in said), said or "accepted")
		check(f"{what}: the issue can still be cancelled as it is", _refusal(lambda: _cancel(issue)) == "")


def _half_posted(env, pair, doctype, rows, lost=None, **header):
	"""The document as the kernels left it when the second one stood down."""
	from periodic_valuation.shared import routing

	real, lost = routing.rows_to_post, lost or pair.s
	routing.rows_to_post = lambda doc, entries: [] if entries and entries[0].get("item_code") == lost else real(doc, entries)
	try:
		doc, = pair.post(doctype, rows, **header)
	finally:
		routing.rows_to_post = real
	return doc


CASES = (_map_first, _std_first, _charges, _counts, _production, _bundle, _earlier_month, _entered_twice, _moving_average_lost, _strangers)
