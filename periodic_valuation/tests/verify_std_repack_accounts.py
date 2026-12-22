# Copyright (c) 2026, Quark Cyber Systems
# License: GNU General Public License v3. See license.txt

"""DR-80 (Vivek, 22/12/2026): a Stock Entry that makes stock of other stock
offsets both standard-cost sides on the account of its row. Run:
bench --site <site> execute periodic_valuation.tests.verify_std_repack_accounts.run

Before, a Repack, a Disassemble and the production entries of an order
ERPNext costs itself posted the issue to Cost of Goods Sold and the receipt
to Stock Received But Not Billed, and neither ever cleared. Now:

  1  repack, 60 bulk at standard 30 into 60 bagged at standard 32: the
     issue Dr row 1,800 / Cr Stock 1,800, the receipt Dr Stock 1,920 / Cr
     PPV 120 / Cr row 1,800; the row account nets to zero; nothing on COGS
     or SRBNB. A row with no account typed takes ERPNext's (Stock
     Adjustment) and posts there
  2  the design's example (W10 section 1): 600 bulk into 600 bagged with
     1,200 of bagging cost - Dr Stock bagged 19,200 / Cr Stock bulk 18,000 /
     Cr bagging 1,200, the entry's account empty; the bagging credit is
     ERPNext's own additional-cost leg. Under the old rule the same entry
     leaves 18,000 on COGS, 19,200 on SRBNB and 1,200 on the row account
  3  disassemble, 60 bagged at 32 into 58 bulk at 30: 180 stays on the
     entry's account, ERPNext's own difference
  4  a work order ERPNext costs: Manufacture of a standard-cost product from
     a standard-cost material; with the material first moved to work in
     progress by Material Transfer for Manufacture, which stays a transfer
  5  Material Consumption for Manufacture and the Manufacture after it
  6  one document of a moving average and a standard cost item (D-125):
     each method posts its own rows on the row account, both directions
  7  cancelled in a later month: the issue comes back as SR - Future
     (DR-74), the receipt is mirrored; with the first month unsettled and
     settled. Cases 2 to 6 the same, their first month settled: every
     account they offset on nets to zero, COGS and SRBNB never touched
  8  an entry posted under the old rule and cancelled after the change: it
     cancels to zero on COGS and SRBNB, the accounts it posted to, in the
     same month and in a later one, settled
  9  backdated into the previous open month: Issue (BD) / REC (BD) on the
     row account, their bridges (Issue (BD) - Rev on COGS Adjustment, REC
     (BD) - Rev on the Revaluation Reserve) as every backdate's; cancelled
     in either month nothing is left on any account. Across the year end:
     Issue (BY) / REC (BY) on the row account, both bridges on the Reserve
  10 unchanged: Material Issue (COGS), Material Receipt (SRBNB), a
     transfer, a capitalization and a repair issue and the reversal's
     receipt (the row's account, TSK-2026-00902), a Purchase Receipt, a
     Delivery Note and its return
  11 what Project Accounting reads with a project on both rows: actual -120
     (the bagged's price variance, as a Material Receipt of it reads), the
     material's 1,800 a source, the product's receipt a credit of 1,800 - as
     the same repack of moving average items reads, but for the variance;
     the old rule read +1,680
  12 the product's row on another cost centre: the row account +18,000 on
     the material's centre, -18,000 on the product's, zero over the entry
  13 the two rows on different accounts (typed, or ERPNext's item defaults):
     each side on its own row's account; the account nets to zero only when
     the rows share one

Every case is cancelled in its own month too: the pair leaves nothing on any
account. Savepoint-rolled-back but for the company's masters; run on the
throwaway site.
"""

import contextlib
import traceback

import frappe
from frappe.utils import add_days, flt, get_first_day, getdate, nowdate

from periodic_valuation.tests import uat_std_pack as pack
from periodic_valuation.tests.clock import at, steady

CHECKS = []
MAP, STD = "Periodic Moving Average", "Periodic Standard Cost"
IVE = "Inventory Valuation Event"


def check(label, ok, detail=""):
	CHECKS.append((label, bool(ok)))
	print(("PASS " if ok else "FAIL ") + label + (f" - {detail}" if detail and not ok else ""))


@steady(min_day=12, same_year=True)
def run():
	CHECKS.clear()
	env = _setup()  # commits the company's masters
	for case in CASES:
		frappe.db.savepoint("repack_case")
		try:
			case(env)
		except Exception as exc:
			traceback.print_exc()
			check(f"{case.__name__} ran to the end", False, f"{type(exc).__name__}: {frappe.utils.strip_html(str(exc))[:400]}")
		finally:
			frappe.db.rollback(save_point="repack_case")
			frappe.clear_cache()
	frappe.db.rollback()
	failed = [c for c in CHECKS if not c[1]]
	print(f"\nrepack accounts: {len(CHECKS) - len(failed)}/{len(CHECKS)} checks passed")
	if failed:
		raise Exception("STD repack account failures: " + "; ".join(c[0] for c in failed))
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
	row = pack.make_acc("STD Repack Difference", "Expense")
	bagging = pack.make_acc("STD Bagging Cost", "Expense")
	clearing = pack.make_acc("_Capitalization Clearing", "Asset")
	frappe.db.commit()
	from periodic_valuation.periodic_standard_cost.engine import get_std_setting

	company_accounts = frappe.db.get_value("Company", company, ["default_inventory_account",
		"stock_received_but_not_billed", "default_expense_account", "stock_adjustment_account"], as_dict=True)
	c = get_first_day(getdate(nowdate()))
	return frappe._dict(company=company, wh=wh, wh2=wh2, row=row, bagging=bagging, clearing=clearing,
		stock=pack.acct().stock, grir=company_accounts.stock_received_but_not_billed,
		cogs=company_accounts.default_expense_account, stock_adj=company_accounts.stock_adjustment_account,
		ppv=get_std_setting(company, "ppv_account"), reserve=get_std_setting(company, "std_reval_reserve_account"),
		cogs_adj=get_std_setting(company, "cogs_adjustment_account"),
		customer_cogs=get_std_setting(company, "customer_cogs_account") or company_accounts.default_expense_account,
		c=c, b=get_first_day(add_days(c, -1)))


def _this_month(env):
	pack.freeze_open_periods()
	pack.make_period(env.c.year, env.c.month, "OPEN")
	frappe.db.set_single_value("Stock Settings", "allow_negative_stock", 0)


def _last_month_open(env):
	"""The previous month OPEN, as it was then; `_next_month` moves on."""
	pack.freeze_open_periods()
	pack.make_period(env.b.year, env.b.month, "OPEN")
	frappe.db.set_single_value("Stock Settings", "allow_negative_stock", 0)


def _next_month(env):
	pack.open_month_after(env.b)


def _std(code, month, standard):
	pack.std_item(code)
	pack.scv_release(code, month.year, month.month, standard)
	return code


def _map(code):
	if not frappe.db.exists("Item", code):
		frappe.get_doc({"doctype": "Item", "item_code": code, "item_name": code, "item_group": frappe.db.get_value("Item Group", {"is_group": 0}),
			"stock_uom": "Nos", "is_stock_item": 1, "valuation_method": MAP}).insert(ignore_permissions=True)
	return code


def _entry(env, purpose, rows, day=None, **header):
	doc = frappe.get_doc({"doctype": "Stock Entry", "company": env.company, "stock_entry_type": purpose, "purpose": purpose,
		"posting_date": str(day or nowdate()), "set_posting_time": 1, **header, "items": rows})
	doc.flags.ignore_links = bool(header.get("asset_capitalization") or header.get("asset_repair"))
	doc.insert(ignore_permissions=True)
	doc.submit()
	return doc


def _out(env, item, qty, account=None, **row):
	return {"item_code": item, "qty": qty, "s_warehouse": env.wh, **({"expense_account": account} if account else {}), **row}


def _in(env, item, qty, account=None, **row):
	return {"item_code": item, "qty": qty, "t_warehouse": env.wh, **({"expense_account": account} if account else {}), **row}


def _repack(env, bulk, bag, qty_in, qty_out=None, account=None, day=None, **header):
	return _entry(env, "Repack", [_out(env, bulk, qty_in, account or env.row),
		_in(env, bag, qty_out or qty_in, account or env.row, is_finished_item=1)], day, **header)


def _cancel(doc, day=None):
	from periodic_valuation.periodic_moving_average.cancellation import make_cancellation

	out = frappe.get_doc(doc.doctype, make_cancellation(doc.doctype, doc.name))
	out.posting_date = str(day or nowdate())
	out.posting_time = "23:59:00"
	out.set_posting_time = 1
	out.save(ignore_permissions=True)
	out.submit()
	return out


@contextlib.contextmanager
def _old_rule():
	"""The kernel as it was before DR-80 for these entries: no row account
	(asset movements are not in these cases)."""
	from periodic_valuation.periodic_standard_cost import kernel

	real = getattr(kernel, "_row_offset_account", None)
	kernel._row_offset_account = lambda controller, sle: None
	try:
		yield
	finally:
		if real is None:
			del kernel._row_offset_account
		else:
			kernel._row_offset_account = real


# ------------------------------------------------------------------ readers
def _ledger(*docs, kernel_only=False, core_only=False):
	"""Net Dr - Cr by account over the documents' GL."""
	where = " AND valuation_event_id IS NOT NULL" if kernel_only else (" AND valuation_event_id IS NULL" if core_only else "")
	rows = frappe.db.sql(f"""SELECT account, SUM(debit - credit) FROM `tabGL Entry` WHERE voucher_no IN %s
		AND is_cancelled = 0{where} GROUP BY account""", (tuple(d.name for d in docs),))
	return {account: flt(amount, 2) for account, amount in rows if flt(amount, 2)}


def _gross(account, *docs):
	"""(debit, credit) on `account` over the documents."""
	d, c = frappe.db.sql("""SELECT COALESCE(SUM(debit), 0), COALESCE(SUM(credit), 0) FROM `tabGL Entry`
		WHERE voucher_no IN %s AND account = %s AND is_cancelled = 0""", (tuple(x.name for x in docs), account))[0]
	return flt(d, 2), flt(c, 2)


def _legs(doc, item, trans=None):
	"""Net Dr - Cr by account of the item's valuation events on the document."""
	filters = {"source_docname": doc.name, "item_code": item, "is_cancelled": 0}
	if trans:
		filters["std_trans"] = trans
	events = frappe.get_all(IVE, filters=filters, pluck="name")
	if not events:
		return {}
	rows = frappe.db.sql("""SELECT account, SUM(debit - credit) FROM `tabGL Entry` WHERE valuation_event_id IN %s
		AND is_cancelled = 0 GROUP BY account""", (tuple(events),))
	return {account: flt(amount, 2) for account, amount in rows if flt(amount, 2)}


def _trans(doc, item):
	return [e.std_trans for e in frappe.get_all(IVE, filters={"source_docname": doc.name, "item_code": item, "is_cancelled": 0},
		fields=["std_trans"], order_by="creation, name")]


def _qty(item):
	return flt(frappe.db.sql("""SELECT COALESCE(SUM(actual_qty), 0) FROM `tabStock Ledger Entry` WHERE item_code = %s
		AND is_cancelled = 0""", item)[0][0])


def _names(env, ledger):
	"""Account names short, for the report lines."""
	short = {v: k for k, v in env.items() if isinstance(v, str) and k in ("stock", "ppv", "row", "cogs", "grir", "bagging",
		"stock_adj", "cogs_adj", "reserve", "customer_cogs", "clearing")}
	return {short.get(a, a): v for a, v in ledger.items()}


def _is(env, label, got, want):
	got_short, want = _names(env, got), {k: flt(v, 2) for k, v in want.items() if flt(v, 2)}
	check(f"{label}: {want}", got_short == want, f"got {got_short}")


def _pair_leaves_nothing(env, label, *docs):
	check(f"{label}: the entry and its Cancellation leave nothing on any account", _ledger(*docs) == {},
		str(_names(env, _ledger(*docs))))


# -------------------------------------------------------------------- cases
def _repack_same_month(env):
	_this_month(env)
	bulk, bag = _std("_RPA-BULK", env.c, 30), _std("_RPA-BAG", env.c, 32)
	pack.make_pr(bulk, env.wh, 100, 31)
	e = _repack(env, bulk, bag, 60)
	_is(env, "1 repack: the issue of 60 bulk at 30", _legs(e, bulk), {"row": 1800, "stock": -1800})
	_is(env, "1 repack: the receipt of 60 bagged at 32 from 1,800", _legs(e, bag), {"stock": 1920, "ppv": -120, "row": -1800})
	_is(env, "1 repack: the entry nets", _ledger(e), {"stock": 120, "ppv": -120})
	check("1 repack: the row account takes 1,800 and gives 1,800", _gross(env.row, e) == (1800, 1800), str(_gross(env.row, e)))
	check("1 repack: nothing on COGS or SRBNB", not {env.cogs, env.grir} & set(_ledger(e)) and _gross(env.cogs, e) == _gross(env.grir, e) == (0, 0))
	check("1 repack: Iss and Rec, as before", (_trans(e, bulk), _trans(e, bag)) == (["Iss"], ["Rec"]), f"{_trans(e, bulk)} {_trans(e, bag)}")
	x = _cancel(e)
	_is(env, "1 repack, cancelled in its month: the Cancellation", _ledger(x), {"stock": -120, "ppv": 120})
	check("1 repack, cancelled in its month: the row account gives back 1,800 and takes back 1,800", _gross(env.row, x) == (1800, 1800),
		str(_gross(env.row, x)))
	_pair_leaves_nothing(env, "1 repack, cancelled in its month", e, x)
	check("1 repack, cancelled: 100 bulk, no bagged", (_qty(bulk), _qty(bag)) == (100, 0), f"{_qty(bulk)} {_qty(bag)}")

	# a row with no account typed takes ERPNext's own: the company's Stock Adjustment Account
	d = _entry(env, "Repack", [_out(env, bulk, 10), _in(env, bag, 10, is_finished_item=1)])
	check("1 repack without a typed account: ERPNext fills Stock Adjustment on both rows",
		{r.expense_account for r in d.items} == {env.stock_adj}, str({r.expense_account for r in d.items}))
	_is(env, "1 repack without a typed account: both sides on Stock Adjustment", _ledger(d), {"stock": 20, "ppv": -20})
	check("1 repack without a typed account: Stock Adjustment takes 300 and gives 300", _gross(env.stock_adj, d) == (300, 300),
		str(_gross(env.stock_adj, d)))
	_pair_leaves_nothing(env, "1 repack without a typed account", d, _cancel(d))


def _additional_costs(env):
	"""W10 section 1, November: 1,000 bulk bought at 31, 600 repacked with 1,200 of bagging."""
	_this_month(env)
	bulk, bag = _std("_RPA-BULK", env.c, 30), _std("_RPA-BAG", env.c, 32)
	pack.make_pr(bulk, env.wh, 1000, 31)
	costs = [{"expense_account": env.bagging, "description": "bags and bagging", "amount": 1200}]
	e = _repack(env, bulk, bag, 600, additional_costs=costs)
	out = next(r for r in e.items if r.t_warehouse)
	check("2 additional costs: ERPNext receives the bagged at 32 a tonne (18,000 + 1,200 over 600)",
		flt(out.valuation_rate, 2) == 32 and flt(out.amount, 2) == 19200, f"{out.valuation_rate} {out.amount}")
	_is(env, "2 additional costs: the issue - Cr Stock bulk 18,000", _legs(e, bulk), {"row": 18000, "stock": -18000})
	_is(env, "2 additional costs: the receipt - Dr Stock bagged 19,200, no price variance", _legs(e, bag), {"stock": 19200, "row": -19200})
	_is(env, "2 additional costs: ERPNext's own legs - Cr bagging 1,200 / Dr the row's account 1,200", _ledger(e, core_only=True),
		{"bagging": -1200, "row": 1200})
	_is(env, "2 additional costs: the entry - Stock +1,200 (19,200 - 18,000), bagging -1,200, the entry's account empty", _ledger(e),
		{"stock": 1200, "bagging": -1200})
	check("2 additional costs: the entry's account gets 18,000 + 1,200 and gives 19,200", _gross(env.row, e) == (19200, 19200),
		str(_gross(env.row, e)))
	ive = frappe.db.get_value(IVE, {"source_docname": e.name, "item_code": bag}, ["total_sc", "total_ac"], as_dict=True)
	check("2 additional costs: bagged starts with no variance (30 + 2 is its standard)", (flt(ive.total_sc), flt(ive.total_ac)) == (19200, 19200),
		str(ive))
	x = _cancel(e)
	_pair_leaves_nothing(env, "2 additional costs, cancelled in its month (the bagging comes back too)", e, x)

	with _old_rule():
		o = _repack(env, bulk, bag, 600, additional_costs=costs)
	_is(env, "2 additional costs, the old rule: 18,000 on COGS, 19,200 on SRBNB, the bags' 1,200 on the row account", _ledger(o),
		{"stock": 1200, "bagging": -1200, "cogs": 18000, "grir": -19200, "row": 1200})
	_pair_leaves_nothing(env, "2 additional costs, the old rule, cancelled after the change", o, _cancel(o))


def _disassemble(env):
	_this_month(env)
	bag, bulk = _std("_RPA-BAG", env.c, 32), _std("_RPA-BULK", env.c, 30)
	pack.make_pr(bag, env.wh, 100, 32)
	pack.make_pr(bulk, env.wh, 10, 30)  # ERPNext prices a part from its own stock
	e = _entry(env, "Disassemble", [_out(env, bag, 60, env.row, is_finished_item=1), _in(env, bulk, 58, env.row)], fg_completed_qty=60)
	part = next(r for r in e.items if r.t_warehouse)
	check("3 disassemble: ERPNext prices the parts by themselves, at 30", flt(part.basic_rate, 2) == 30, str(part.basic_rate))
	_is(env, "3 disassemble: the issue of 60 bagged at 32", _legs(e, bag), {"row": 1920, "stock": -1920})
	_is(env, "3 disassemble: the receipt of 58 bulk at 30", _legs(e, bulk), {"stock": 1740, "row": -1740})
	_is(env, "3 disassemble: 180 stays on the entry's account", _ledger(e), {"stock": -180, "row": 180})
	check("3 disassemble: nothing on COGS or SRBNB", _gross(env.cogs, e) == _gross(env.grir, e) == (0, 0))
	_pair_leaves_nothing(env, "3 disassemble, cancelled in its month", e, _cancel(e))


def _order(env, product, materials, qty, skip_transfer):
	bom = frappe.get_doc({"doctype": "BOM", "item": product, "company": env.company, "quantity": 1, "is_active": 1, "is_default": 1,
		"rm_cost_as_per": "Valuation Rate", "items": [{"item_code": m, "qty": q, "rate": 1, "source_warehouse": env.wh} for m, q in materials]})
	bom.insert(ignore_permissions=True)
	bom.submit()
	order = frappe.get_doc({"doctype": "Work Order", "production_item": product, "bom_no": bom.name, "qty": qty, "company": env.company,
		"skip_transfer": skip_transfer, "wip_warehouse": env.wh2, "fg_warehouse": env.wh, "source_warehouse": env.wh, "planned_start_date": nowdate()})
	order.get_items_and_operations_from_bom()
	order.insert(ignore_permissions=True)
	order.submit()
	return order


def _from_order(order, purpose, qty):
	from erpnext.manufacturing.doctype.work_order.work_order import make_stock_entry

	doc = frappe.get_doc(make_stock_entry(order.name, purpose, qty))
	doc.insert(ignore_permissions=True)
	doc.submit()
	return doc


def _production(env):
	"""A product at standard 25 of 2 of a material at standard 10, costed by ERPNext."""
	_this_month(env)
	rm, fg = _std("_RPA-RM", env.c, 10), _std("_RPA-FG", env.c, 25)
	pack.make_pr(rm, env.wh, 100, 11)
	made = _from_order(_order(env, fg, [(rm, 2)], 10, skip_transfer=1), "Manufacture", 10)
	check("4 manufacture: ERPNext fills the company's Stock Adjustment on its rows", {r.expense_account for r in made.items} == {env.stock_adj})
	_is(env, "4 manufacture: 20 of the material leave at 10", _legs(made, rm), {"stock_adj": 200, "stock": -200})
	_is(env, "4 manufacture: 10 of the product arrive at 25 from 200", _legs(made, fg), {"stock": 250, "ppv": -50, "stock_adj": -200})
	_is(env, "4 manufacture: the entry nets", _ledger(made), {"stock": 50, "ppv": -50})
	check("4 manufacture: nothing on COGS or SRBNB", _gross(env.cogs, made) == _gross(env.grir, made) == (0, 0))
	_pair_leaves_nothing(env, "4 manufacture, cancelled in its month", made, _cancel(made))

	order = _order(env, fg, [(rm, 2)], 5, skip_transfer=0)
	moved = _from_order(order, "Material Transfer for Manufacture", 5)
	check("4 transfer for manufacture: a transfer, as before - TR legs and no GL", _ledger(moved) == {}
		and _trans(moved, rm) == ["TR", "TR"], f"{_ledger(moved)} {_trans(moved, rm)}")
	made = _from_order(order, "Manufacture", 5)
	_is(env, "4 manufacture from work in progress: the material", _legs(made, rm), {"stock_adj": 100, "stock": -100})
	_is(env, "4 manufacture from work in progress: the product", _legs(made, fg), {"stock": 125, "ppv": -25, "stock_adj": -100})
	_pair_leaves_nothing(env, "4 manufacture from work in progress, cancelled in its month", made, _cancel(made))


def _consumption(env):
	_this_month(env)
	frappe.db.set_single_value("Manufacturing Settings", "material_consumption", 1)
	frappe.db.set_single_value("Manufacturing Settings", "get_rm_cost_from_consumption_entry", 1)
	rm, fg = _std("_RPA-RM", env.c, 10), _std("_RPA-FG", env.c, 25)
	pack.make_pr(rm, env.wh, 100, 11)
	order = _order(env, fg, [(rm, 2)], 4, skip_transfer=0)
	_from_order(order, "Material Transfer for Manufacture", 4)
	used = _from_order(order, "Material Consumption for Manufacture", 4)
	_is(env, "5 consumption for manufacture: 8 of the material at 10", _ledger(used), {"stock_adj": 80, "stock": -80})
	made = _from_order(order, "Manufacture", 4)
	_is(env, "5 the manufacture after it: 4 of the product at 25 from the 80 consumed", _ledger(made), {"stock": 100, "ppv": -20, "stock_adj": -80})
	check("5 consumption and manufacture: the account nets to zero over the two", _ledger(used, made).get(env.stock_adj) is None,
		str(_names(env, _ledger(used, made))))
	check("5 consumption and manufacture: nothing on COGS or SRBNB", _gross(env.cogs, used, made) == _gross(env.grir, used, made) == (0, 0))
	undo_made = _cancel(made)
	undo_used = _cancel(used)
	_pair_leaves_nothing(env, "5 both cancelled in their month", used, made, undo_made, undo_used)


def _mixed(env):
	"""D-125: a moving average and a standard cost item on one entry, each method its own rows."""
	_this_month(env)
	bulk_m, bag_s = _map("_RPA-BULK-M"), _std("_RPA-BAG-S", env.c, 32)
	pack.make_pr(bulk_m, env.wh, 100, 29.5)
	e = _repack(env, bulk_m, bag_s, 60)
	_is(env, "6 moving average into standard: the moving average issue of 60 at 29.50, as before", _legs(e, bulk_m), {"row": 1770, "stock": -1770})
	_is(env, "6 moving average into standard: the standard cost receipt at 32 from 1,770", _legs(e, bag_s), {"stock": 1920, "ppv": -150, "row": -1770})
	_is(env, "6 moving average into standard: the entry nets", _ledger(e), {"stock": 150, "ppv": -150})
	_pair_leaves_nothing(env, "6 moving average into standard, cancelled in its month", e, _cancel(e))

	bulk_s, bag_m = _std("_RPA-BULK-S", env.c, 30), _map("_RPA-BAG-M")
	pack.make_pr(bulk_s, env.wh, 100, 31)
	e = _repack(env, bulk_s, bag_m, 60)
	_is(env, "6 standard into moving average: the standard cost issue at 30", _legs(e, bulk_s), {"row": 1800, "stock": -1800})
	_is(env, "6 standard into moving average: the moving average receipt at 30", _legs(e, bag_m), {"stock": 1800, "row": -1800})
	check("6 standard into moving average: the entry nets to nothing", _ledger(e) == {}, str(_names(env, _ledger(e))))
	_pair_leaves_nothing(env, "6 standard into moving average, cancelled in its month", e, _cancel(e))


def _posted_last_month(env, tag, old=False, settle=False):
	"""A repack in the previous month, then that month previous-open (and
	settled) and the Cancellation dated in the current one."""
	from periodic_valuation.periodic_standard_cost.engine import StdEngine

	_last_month_open(env)
	with at(add_days(env.b, 9)):
		bulk, bag = _std(f"_RPA-{tag}-BULK", env.b, 30), _std(f"_RPA-{tag}-BAG", env.b, 32)
		pack.make_pr(bulk, env.wh, 100, 31, posting_date=str(add_days(env.b, 1)))
		with (_old_rule() if old else contextlib.nullcontext()):
			e = _repack(env, bulk, bag, 60, day=add_days(env.b, 3))
	_next_month(env)
	if settle:
		for item, standard in ((bulk, 30), (bag, 32)):
			StdEngine(env.company, item).close_period(year=env.b.year, month=env.b.month, sc=standard,
				source=("Inventory Period", frappe.db.get_value("Inventory Period", {"company": env.company,
					"period_year": env.b.year, "period_month": env.b.month})))
	with at(add_days(env.c, 9)):
		x = _cancel(e, add_days(env.c, 8))
	return bulk, bag, e, x


def _later_month(env):
	for settle in (False, True):
		frappe.db.savepoint("repack_later")
		try:
			tag = "settled" if settle else "open"
			label = f"7 cancelled in the next month, the first {'settled' if settle else 'not settled'}"
			bulk, bag, e, x = _posted_last_month(env, "L" + tag[0].upper(), settle=settle)
			# DR-79 (2): a document reversed into a settled month leaves stock alone; the settlement's consumption
			# share is worked out again through price variance. The bagged was not consumed in that month, so
			# its share does not move and nothing but its mirror posts (no Sett - Delta, no settlement LC row)
			check(f"{label}: the bulk comes back as SR - Future (DR-74), the bagged is mirrored",
				(_trans(x, bulk), _trans(x, bag)) == (["SR - Future"], ["Rec"]), f"{_trans(x, bulk)} {_trans(x, bag)}")
			check(f"{label}: the bulk's expense comes back from the row account, 1,800", _legs(x, bulk).get(env.row) == -1800,
				str(_names(env, _legs(x, bulk))))
			check(f"{label}: the bagged's offset is mirrored to the row account, 1,800", _legs(x, bag).get(env.row) == 1800,
				str(_names(env, _legs(x, bag))))
			check(f"{label}: the row account nets to zero, COGS and SRBNB untouched", _gross(env.row, e, x) == (3600, 3600)
				and _gross(env.cogs, e, x) == _gross(env.grir, e, x) == (0, 0),
				f"row {_gross(env.row, e, x)} cogs {_gross(env.cogs, e, x)} grir {_gross(env.grir, e, x)}")
			check(f"{label}: 100 bulk and no bagged again", (_qty(bulk), _qty(bag)) == (100, 0), f"{_qty(bulk)} {_qty(bag)}")
			print(f"     {label}: the Cancellation posts bulk {_names(env, _legs(x, bulk))}, bagged {_names(env, _legs(x, bag))}")
		finally:
			frappe.db.rollback(save_point="repack_later")


def _next_month_each(env):
	"""Cases 2 to 6 made in the previous month, that month settled, and
	cancelled in the current one: every account the entries offset on nets
	to zero, COGS and SRBNB are never touched, the quantities come back."""
	costs = [{"expense_account": env.bagging, "description": "bags and bagging", "amount": 1200}]

	def additional(month, day):
		bulk, bag = _std("_RPA-N2-BULK", month, 30), _std("_RPA-N2-BAG", month, 32)
		pack.make_pr(bulk, env.wh, 1000, 31, posting_date=str(add_days(month, 1)))
		before = {bulk: _qty(bulk), bag: _qty(bag)}
		return [_repack(env, bulk, bag, 600, day=day, additional_costs=costs)], before

	def disassemble(month, day):
		bag, bulk = _std("_RPA-N3-BAG", month, 32), _std("_RPA-N3-BULK", month, 30)
		pack.make_pr(bag, env.wh, 100, 33, posting_date=str(add_days(month, 1)))
		pack.make_pr(bulk, env.wh, 10, 30, posting_date=str(add_days(month, 1)))
		before = {bulk: _qty(bulk), bag: _qty(bag)}
		return [_entry(env, "Disassemble", [_out(env, bag, 60, env.row, is_finished_item=1), _in(env, bulk, 58, env.row)], day,
			fg_completed_qty=60)], before

	def manufacture(month, day):
		rm, fg = _std("_RPA-N4-RM", month, 10), _std("_RPA-N4-FG", month, 25)
		pack.make_pr(rm, env.wh, 100, 11, posting_date=str(add_days(month, 1)))
		before = {rm: _qty(rm), fg: _qty(fg)}
		return [_from_order(_order(env, fg, [(rm, 2)], 10, skip_transfer=1), "Manufacture", 10)], before

	def consumption(month, day):
		frappe.db.set_single_value("Manufacturing Settings", "material_consumption", 1)
		frappe.db.set_single_value("Manufacturing Settings", "get_rm_cost_from_consumption_entry", 1)
		rm, fg = _std("_RPA-N5-RM", month, 10), _std("_RPA-N5-FG", month, 25)
		pack.make_pr(rm, env.wh, 100, 11, posting_date=str(add_days(month, 1)))
		before = {rm: _qty(rm), fg: _qty(fg)}
		order = _order(env, fg, [(rm, 2)], 4, skip_transfer=0)
		_from_order(order, "Material Transfer for Manufacture", 4)
		return [_from_order(order, "Material Consumption for Manufacture", 4), _from_order(order, "Manufacture", 4)], before

	def mixed(month, day):
		bulk_m, bag_s = _map("_RPA-N6-BULK-M"), _std("_RPA-N6-BAG-S", month, 32)
		bulk_s, bag_m = _std("_RPA-N6-BULK-S", month, 30), _map("_RPA-N6-BAG-M")
		pack.make_pr(bulk_m, env.wh, 100, 29.5, posting_date=str(add_days(month, 1)))
		pack.make_pr(bulk_s, env.wh, 100, 31, posting_date=str(add_days(month, 1)))
		before = {i: _qty(i) for i in (bulk_m, bag_s, bulk_s, bag_m)}
		return [_repack(env, bulk_m, bag_s, 60, day=day), _repack(env, bulk_s, bag_m, 60, day=day)], before

	for label, post, accounts in (("2 additional costs", additional, ("row", "bagging")), ("3 disassemble", disassemble, ("row",)),
			("4 manufacture", manufacture, ("stock_adj",)), ("5 consumption and manufacture", consumption, ("stock_adj",)),
			("6 moving average and standard cost", mixed, ("row",))):
		_cancelled_next_month(env, label, post, accounts)


def _cancelled_next_month(env, label, post, accounts):
	from periodic_valuation.periodic_standard_cost.engine import StdEngine, get_active_standard_cost

	frappe.db.savepoint("repack_next")
	try:
		_last_month_open(env)
		with at(add_days(env.b, 9)):
			docs, before = post(env.b, add_days(env.b, 3))
		_next_month(env)
		period = frappe.db.get_value("Inventory Period", {"company": env.company, "period_year": env.b.year,
			"period_month": env.b.month})
		settled = []
		for item in before:
			engine = StdEngine(env.company, item)
			if frappe.get_cached_value("Item", item, "valuation_method") == STD and engine.needs_settlement(env.b.year, env.b.month):
				sc = get_active_standard_cost(env.company, item, None, frappe.utils.get_last_day(env.b)).standard_cost
				engine.close_period(year=env.b.year, month=env.b.month, sc=sc, source=("Inventory Period", period))
				settled.append(item)
		with at(add_days(env.c, 9)):
			undone = [_cancel(d, add_days(env.c, 8)) for d in reversed(docs)]
		everything = docs + undone
		label = f"{label}, cancelled in the next month, the first settled ({len(settled)} items)"
		for account in accounts:
			d, c = _gross(env[account], *everything)
			check(f"{label}: {account} nets to zero ({d:,.2f} each way)", d == c and d > 0, f"{d} {c}")
		check(f"{label}: COGS and SRBNB never touched", _gross(env.cogs, *everything) == _gross(env.grir, *everything) == (0, 0),
			f"cogs {_gross(env.cogs, *everything)} grir {_gross(env.grir, *everything)}")
		check(f"{label}: the quantities come back", {i: _qty(i) for i in before} == before, f"{ {i: _qty(i) for i in before} } {before}")
		print(f"     {label}: the Cancellations post {_names(env, _ledger(*undone))}")
	finally:
		frappe.db.rollback(save_point="repack_next")


def _old_rule_cancelled(env):
	"""An entry posted before the change keeps its accounts when it is cancelled after it."""
	_this_month(env)
	bulk, bag = _std("_RPA-OLD-BULK", env.c, 30), _std("_RPA-OLD-BAG", env.c, 32)
	pack.make_pr(bulk, env.wh, 100, 31)
	with _old_rule():
		e = _repack(env, bulk, bag, 60)
	_is(env, "8 posted under the old rule: COGS and SRBNB", _ledger(e), {"stock": 120, "ppv": -120, "cogs": 1800, "grir": -1800})
	x = _cancel(e)
	_is(env, "8 cancelled after the change, in its month: back from COGS and SRBNB", _ledger(x), {"stock": -120, "ppv": 120, "cogs": -1800, "grir": 1800})
	check("8 cancelled after the change, in its month: the row account is not touched", _gross(env.row, e, x) == (0, 0), str(_gross(env.row, e, x)))
	_pair_leaves_nothing(env, "8 old rule, cancelled in its month", e, x)

	for settle in (False, True):
		frappe.db.savepoint("repack_old_later")
		try:
			label = f"8 old rule, cancelled in the next month, the first {'settled' if settle else 'not settled'}"
			bulk, bag, e, x = _posted_last_month(env, "O" + ("S" if settle else "U"), old=True, settle=settle)
			check(f"{label}: the bulk's expense comes back from COGS, 1,800", _legs(x, bulk).get(env.cogs) == -1800, str(_names(env, _legs(x, bulk))))
			check(f"{label}: the bagged's offset goes back to SRBNB, 1,800", _legs(x, bag).get(env.grir) == 1800, str(_names(env, _legs(x, bag))))
			check(f"{label}: COGS and SRBNB net to zero, the row account untouched", _gross(env.cogs, e, x) == (1800, 1800)
				and _gross(env.grir, e, x) == (1800, 1800) and _gross(env.row, e, x) == (0, 0),
				f"cogs {_gross(env.cogs, e, x)} grir {_gross(env.grir, e, x)} row {_gross(env.row, e, x)}")
		finally:
			frappe.db.rollback(save_point="repack_old_later")


def _backdated(env):
	"""Dated in the previous open month while the current one is open; the
	standards moved 30 -> 31 (bulk) and 32 -> 33 (bagged) this month."""
	for cancelled_in, old in (("b", False), ("c", False), ("c", True)):
		frappe.db.savepoint("repack_backdated")
		try:
			label = f"9 backdated{' under the old rule' if old else ''}"
			_last_month_open(env)
			with at(add_days(env.b, 9)):
				bulk, bag = _std("_RPA-BD-BULK", env.b, 30), _std("_RPA-BD-BAG", env.b, 32)
				pack.make_pr(bulk, env.wh, 100, 31, posting_date=str(add_days(env.b, 1)))
			_next_month(env)
			with at(add_days(env.c, 5)):
				pack.scv_release(bulk, env.c.year, env.c.month, 31)
				pack.scv_release(bag, env.c.year, env.c.month, 33)
				with (_old_rule() if old else contextlib.nullcontext()):
					e = _repack(env, bulk, bag, 60, day=add_days(env.b, 12))
			offset_in, offset_out = ("cogs", "grir") if old else ("row", "row")
			check(f"{label}: Issue (BD) and REC (BD), each with its bridge", (_trans(e, bulk), _trans(e, bag)) == (
				["Issue (BD)", "Issue (BD) - Rev"], ["REC (BD)", "REC (BD) - Rev"]), f"{_trans(e, bulk)} {_trans(e, bag)}")
			_is(env, f"{label}: the issue at last month's 30", _legs(e, bulk, "Issue (BD)"), {offset_in: 1800, "stock": -1800})
			_is(env, f"{label}: the receipt at last month's 32 from 1,800", _legs(e, bag, "REC (BD)"), {"stock": 1920, "ppv": -120, offset_out: -1800})
			_is(env, f"{label}: the issue's bridge, 60 x (31 - 30), to COGS Adjustment", _legs(e, bulk, "Issue (BD) - Rev"), {"cogs_adj": 60, "stock": -60})
			_is(env, f"{label}: the receipt's bridge, 60 x (33 - 32), to the Revaluation Reserve", _legs(e, bag, "REC (BD) - Rev"),
				{"stock": 60, "reserve": -60})
			day = add_days(env.b, 20) if cancelled_in == "b" else add_days(env.c, 8)
			with at(add_days(env.c, 9)):
				x = _cancel(e, day)
			where = "in its own (previous) month" if cancelled_in == "b" else "in the current month"
			_pair_leaves_nothing(env, f"{label}, cancelled {where}", e, x)
			print(f"     {label}, cancelled {where}: bulk {_names(env, _legs(x, bulk))}, bagged {_names(env, _legs(x, bag))}")
		finally:
			frappe.db.rollback(save_point="repack_backdated")


def _backdated_across_year(env):
	"""The same across the year end: December previous-open, January the
	current period, the clock on 12 January (verify_std_year_crossing's)."""
	real = getdate(nowdate())
	now = getdate(f"{real.year}-01-12")
	if now > real:  # core refuses a posting dated after the real day
		now = getdate(f"{real.year - 1}-01-12")
	dec, jan = getdate(f"{now.year - 1}-12-01"), getdate(f"{now.year}-01-01")
	# a site without the year has not proved the cross-year postings: that fails, it is not passed over
	covered = frappe.db.exists("Fiscal Year", {"year_start_date": ("<=", dec), "year_end_date": (">=", dec)})
	check(f"9 across the year end: a fiscal year covers {dec}, so the case runs", covered, "create it to run the case")
	if not covered:
		return
	for cancelled_in in ("december", "january"):
		frappe.db.savepoint("repack_by")
		try:
			label = "9 backdated across the year end"
			with at(now):
				pack.freeze_open_periods()
				pack.make_period(dec.year, 12, "PREV_OPEN_UNSETTLED")
				pack.make_period(jan.year, 1, "OPEN")
				bulk, bag = _std("_RPA-BY-BULK", dec, 30), _std("_RPA-BY-BAG", dec, 32)
				pack.make_pr(bulk, env.wh, 100, 31, posting_date=str(add_days(dec, 4)))
				pack.scv_release(bulk, jan.year, jan.month, 31)
				pack.scv_release(bag, jan.year, jan.month, 33)
				e = _repack(env, bulk, bag, 60, day=add_days(dec, 14))
				check(f"{label}: Issue (BY) and REC (BY), each with its bridge", (_trans(e, bulk), _trans(e, bag)) == (
					["Issue (BY)", "Issue (BY) - Rev"], ["REC (BY)", "REC (BY) - Rev"]), f"{_trans(e, bulk)} {_trans(e, bag)}")
				_is(env, f"{label}: the issue at December's 30", _legs(e, bulk, "Issue (BY)"), {"row": 1800, "stock": -1800})
				_is(env, f"{label}: the receipt at December's 32 from 1,800", _legs(e, bag, "REC (BY)"),
					{"stock": 1920, "ppv": -120, "row": -1800})
				_is(env, f"{label}: the issue's bridge, 60 x (31 - 30), to the Revaluation Reserve (last year's expense is closed)",
					_legs(e, bulk, "Issue (BY) - Rev"), {"reserve": 60, "stock": -60})
				_is(env, f"{label}: the receipt's bridge, 60 x (33 - 32), to the Revaluation Reserve", _legs(e, bag, "REC (BY) - Rev"),
					{"stock": 60, "reserve": -60})
				x = _cancel(e, add_days(dec, 20) if cancelled_in == "december" else now)
				_pair_leaves_nothing(env, f"{label}, cancelled in {cancelled_in}", e, x)
				print(f"     {label}, cancelled in {cancelled_in}: bulk {_names(env, _legs(x, bulk))}, bagged {_names(env, _legs(x, bag))}")
		finally:
			frappe.db.rollback(save_point="repack_by")


def _project_rows(env):
	"""Project Accounting reads Expense rows carrying the project: a debit is
	a source line, a credit a standalone credit (D-082) or, from a reversing
	document, a reversal line of its own naming the line it undoes (D-088).

	With a project on both rows the repack's two sides now read as the same
	entry of moving average items reads (ERPNext's own posting): the
	material's 1,800 is a source, the product's receipt a credit of 1,800,
	and they leave the project nothing. What it keeps is the price variance
	of receiving the bagged at its standard, -120, the leg every
	standard-cost receipt on a project carries (PA-028): a Material Receipt
	of the same 60 at 30 reads -120 too. Under the old rule the material's
	1,800 stood on the project as cost (COGS) for stock still in the
	warehouse, and the receipt's credit went to SRBNB, which no project
	reads: +1,680."""
	if "project_accounting" not in frappe.get_installed_apps():
		check("11 a project on the rows: Project Accounting is not installed here, so the case is not run", True)
		return
	from project_accounting.settlement.negative import credit_rows
	from project_accounting.tests.smoke import phase37_undo_set_nets_its_line as pa_smoke

	_this_month(env)
	pa = pa_smoke._env(env.company)

	def where(gl_entry):
		account, detail = frappe.db.get_value("GL Entry", gl_entry, ["account", "voucher_detail_no"])
		return (_names(env, {account: 1}).popitem()[0], frappe.db.get_value("Stock Entry Detail", detail, "item_code"))

	def reads(project):
		"""(actual, {(account, row's item): offered}, {(account, row's item): credit})"""
		credits = {}
		for c in credit_rows(project):
			key = where(c["name"])
			credits[key] = flt(credits.get(key, 0) + flt(c["net"]), 2)
		return (pa_smoke._actual(pa, project), {where(g): flt(v, 2) for g, v in pa_smoke._offered(pa, project).items()}, credits)

	def tagged(project, *rows):
		return [dict(row, project_accounting=project) for row in rows]

	bulk, bag = _std("_RPA-PJ-BULK", env.c, 30), _std("_RPA-PJ-BAG", env.c, 32)
	pack.make_pr(bulk, env.wh, 200, 31)
	project = pa_smoke._project(pa, "repack std")
	e = _entry(env, "Repack", tagged(project, _out(env, bulk, 60, env.row), _in(env, bag, 60, env.row, is_finished_item=1)))
	got = reads(project)
	check("11 a project on both rows: actual -120, the price variance; the material's 1,800 offered as a source; "
		"the product's receipt a credit of 1,800 on the row account, and the variance's -120",
		got == (-120, {("row", bulk): 1800}, {("row", bag): -1800, ("ppv", bag): -120}), str(got))
	x = _cancel(e)
	got = reads(project)
	check("11 a project on both rows, cancelled: actual 0; the source stays offered and its reversal is a line of its own "
		"(D-088), as for every reversed document", got == (0, {("row", bulk): 1800}, {("row", bulk): -1800}), str(got))

	bulk_m, bag_m = _map("_RPA-PJ-BULK-M"), _map("_RPA-PJ-BAG-M")
	pack.make_pr(bulk_m, env.wh, 100, 30)
	project_m = pa_smoke._project(pa, "repack map")
	_entry(env, "Repack", tagged(project_m, _out(env, bulk_m, 60, env.row), _in(env, bag_m, 60, env.row, is_finished_item=1)))
	got = reads(project_m)
	check("11 the same repack of moving average items (ERPNext's own posting): actual 0, the same source and credit",
		got == (0, {("row", bulk_m): 1800}, {("row", bag_m): -1800}), str(got))

	project_r = pa_smoke._project(pa, "receipt std")
	_entry(env, "Material Receipt", tagged(project_r, _in(env, bag, 60, env.row, basic_rate=30)))
	got = reads(project_r)
	check("11 a Material Receipt of the same 60 bagged at 30 on a project: actual -120, the variance's credit, as before",
		got == (-120, {}, {("ppv", bag): -120}), str(got))

	project_o = pa_smoke._project(pa, "repack old rule")
	with _old_rule():
		_entry(env, "Repack", tagged(project_o, _out(env, bulk, 60, env.row), _in(env, bag, 60, env.row, is_finished_item=1)))
	got = reads(project_o)
	check("11 the old rule, for the record: actual +1,680, the material's 1,800 on COGS as project cost, the receipt's credit on SRBNB",
		got == (1680, {("cogs", bulk): 1800}, {("ppv", bag): -120}), str(got))


def _by_centre(*docs):
	"""Net Dr - Cr by (account, cost centre) over the documents."""
	rows = frappe.db.sql("""SELECT account, cost_center, SUM(debit - credit) FROM `tabGL Entry` WHERE voucher_no IN %s
		AND is_cancelled = 0 GROUP BY account, cost_center""", (tuple(d.name for d in docs),))
	return {(account, centre): flt(amount, 2) for account, centre, amount in rows if flt(amount, 2)}


def _cost_centres(env):
	"""The product's row on another cost centre than the material's (as
	cost_allocation's order hand-over sets it): each side on its own row's
	cost centre, so the row account nets over the entry, not per centre."""
	_this_month(env)
	main = frappe.get_cached_value("Company", env.company, "cost_center")
	abbr = frappe.get_cached_value("Company", env.company, "abbr")
	production = f"STD Repack Production - {abbr}"
	if not frappe.db.exists("Cost Center", production):
		frappe.get_doc({"doctype": "Cost Center", "cost_center_name": "STD Repack Production", "company": env.company,
			"parent_cost_center": frappe.db.get_value("Cost Center", {"company": env.company, "is_group": 1})}).insert(ignore_permissions=True)
	bulk, bag = _std("_RPA-CC-BULK", env.c, 30), _std("_RPA-CC-BAG", env.c, 32)
	pack.make_pr(bulk, env.wh, 1000, 31)
	costs = [{"expense_account": env.bagging, "description": "bags and bagging", "amount": 1200}]
	e = _entry(env, "Repack", [_out(env, bulk, 600, env.row, cost_center=main),
		_in(env, bag, 600, env.row, is_finished_item=1, cost_center=production)], additional_costs=costs)
	want = {(env.row, main): 18000, (env.stock, main): -18000, (env.stock, production): 19200, (env.row, production): -18000,
		(env.bagging, production): -1200}
	got = _by_centre(e)
	check("12 the product on another cost centre: the row account +18,000 on the material's centre and -18,000 on the product's "
		"(-19,200 received, +1,200 of ERPNext's bagging leg); stock and bagging on their own rows' centres", got == want, str(got))
	check("12 ... and the row account nets to zero over the entry", _ledger(e).get(env.row) is None, str(_names(env, _ledger(e))))
	x = _cancel(e)
	check("12 cancelled in its month: nothing left on any account and cost centre", _by_centre(e, x) == {}, str(_by_centre(e, x)))


def _different_accounts(env):
	"""The two rows of a repack carry different accounts: each side on its
	own row's account, as ERPNext and the moving average kernel post it. A
	repack's account nets to zero only when its rows share one."""
	_this_month(env)
	bulk, bag = _std("_RPA-DA-BULK", env.c, 30), _std("_RPA-DA-BAG", env.c, 32)
	other = pack.make_acc("STD Repack Difference B", "Expense")
	pack.make_pr(bulk, env.wh, 200, 31)
	e = _entry(env, "Repack", [_out(env, bulk, 60, env.row), _in(env, bag, 60, other, is_finished_item=1)])
	got = _ledger(e)
	check("13 two typed accounts: Dr the material's row account 1,800, Cr the product's 1,800, Stock +120, PPV -120",
		got == {env.row: 1800, other: -1800, env.stock: 120, env.ppv: -120}, str(_names(env, got)))
	_pair_leaves_nothing(env, "13 two typed accounts, cancelled in its month", e, _cancel(e))

	# no account typed: ERPNext fills each row with its own item's default expense account
	accounts = {}
	for item, name in ((bulk, "STD Bulk Expense"), (bag, "STD Bagged Expense")):
		accounts[item] = pack.make_acc(name, "Expense")
		doc = frappe.get_doc("Item", item)
		doc.set("item_defaults", [{"company": env.company, "default_warehouse": env.wh, "expense_account": accounts[item]}])
		doc.save(ignore_permissions=True)
	d = _entry(env, "Repack", [_out(env, bulk, 60), _in(env, bag, 60, is_finished_item=1)])
	check("13 no account typed: ERPNext fills each row with its item's default expense account",
		[r.expense_account for r in d.items] == [accounts[bulk], accounts[bag]], str([r.expense_account for r in d.items]))
	got = _ledger(d)
	check("13 ... and each side posts there: Dr the bulk's 1,800, Cr the bagged's 1,800",
		got == {accounts[bulk]: 1800, accounts[bag]: -1800, env.stock: 120, env.ppv: -120}, str(got))
	_pair_leaves_nothing(env, "13 item default accounts, cancelled in its month", d, _cancel(d))


def _unchanged(env):
	"""Everything else keeps the signed design's offsets."""
	from erpnext.controllers.sales_and_purchase_return import make_return_doc

	_this_month(env)
	item = _std("_RPA-PLAIN", env.c, 100)
	pr = pack.make_pr(item, env.wh, 50, 100)
	_is(env, "10 purchase receipt: SRBNB", _ledger(pr), {"stock": 5000, "grir": -5000})
	issue = _entry(env, "Material Issue", [_out(env, item, 3, env.row)])
	_is(env, "10 material issue: COGS, the row's account is not read", _ledger(issue), {"cogs": 300, "stock": -300})
	receipt = _entry(env, "Material Receipt", [_in(env, item, 2, env.row, basic_rate=110)])
	_is(env, "10 material receipt: SRBNB, the row's account is not read", _ledger(receipt), {"stock": 200, "ppv": 20, "grir": -220})
	moved = _entry(env, "Material Transfer", [_out(env, item, 4, t_warehouse=env.wh2)])
	check("10 material transfer: TR legs, no GL", _ledger(moved) == {} and _trans(moved, item) == ["TR", "TR"], f"{_ledger(moved)} {_trans(moved, item)}")
	cap = _entry(env, "Material Issue", [_out(env, item, 5, env.clearing)], asset_capitalization="ACC-ASC-RPA-0001")
	_is(env, "10 capitalization issue: the row's account (TSK-2026-00902)", _ledger(cap), {"clearing": 500, "stock": -500})
	rep = _entry(env, "Material Issue", [_out(env, item, 1, env.clearing)], asset_repair="ACC-ASR-RPA-0001")
	_is(env, "10 repair issue: the row's account", _ledger(rep), {"clearing": 100, "stock": -100})
	back = _entry(env, "Material Receipt", [_in(env, item, 2, env.clearing, basic_rate=100)], asset_capitalization="ACC-ASC-RPA-0002")
	_is(env, "10 the reversal's material receipt: the row's account", _ledger(back), {"stock": 200, "clearing": -200})
	dn = pack.make_dn(item, env.wh, 6)
	_is(env, "10 delivery note: COGS", _ledger(dn), {"cogs": 600, "stock": -600})
	ret = make_return_doc("Delivery Note", dn.name)
	for row in ret.items:
		row.qty = -2
	ret.posting_date, ret.set_posting_time = nowdate(), 1
	ret.insert(ignore_permissions=True)
	ret = frappe.get_doc("Delivery Note", ret.name)
	ret.submit()
	_is(env, "10 the delivery's return in its month: Customer COGS", _ledger(ret), {"stock": 200, "customer_cogs": -200})
	_pair_leaves_nothing(env, "10 material issue, cancelled", issue, _cancel(issue))
	_pair_leaves_nothing(env, "10 material receipt, cancelled", receipt, _cancel(receipt))


CASES = (_repack_same_month, _additional_costs, _disassemble, _production, _consumption, _mixed, _later_month,
	_next_month_each, _old_rule_cancelled, _backdated, _backdated_across_year, _unchanged, _project_rows, _cost_centres,
	_different_accounts)
