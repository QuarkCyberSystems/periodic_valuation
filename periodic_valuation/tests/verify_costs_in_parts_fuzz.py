"""Material Receipts with Additional Costs taken back in parts, at random, against
one whole Cancellation of each (chief review of 28/12/2026, S-1; D-127). Run:
env/bin/python run_suite.py <site> periodic_valuation.tests.verify_costs_in_parts_fuzz.run

40 receipts a method, from a fixed seed (moving average 11, standard cost 12,
the reviewer's): 1 to 3 rows of 1 to 9 at 0.50 to 60.00, a freight of 1.00 to
200.00 and half the time a fee, the rows on one account and cost centre, on
three cost centres or on three accounts; each taken back in 2 to 4 parts of
random rows and quantities, then the same receipt taken back whole.

What the rule promises, checked in every receipt: the stock - each item's
stock ledger, its events, its balances, its Bins and the stock accounts -
ends where one whole Cancellation ends, and nothing is left to take back.

What holds in most, counted: every account by cost centre ends where one
whole Cancellation ends. Core rounds the cost legs once a receiving row and
cost account and merges the row's account legs with the valuation legs
before rounding them; the platform gives each part, of each cost account, the
original's legs at the rows' share so far less what earlier parts posted
there (qcs_platform core/stock/cancelled_costs.py), but a part of several
rows has one amount a cost to spread over them, and core's rounding of it
can put a cent on a row of another account or cost centre, or on Round Off.
The residue is cents on cost, row and Round Off accounts, never on stock,
and it grows with the receiving rows: 0.03 at most at these seeds (1 to 3
rows), 0.04 at seeds 21 and 22, 0.05 on Round Off in a receipt of five
rows (the chief review's harder run, 28/12/2026). `MOST` is that measured
0.05, not a bound.

Measured at the release heads (28/12/2026): moving average 34/40, standard
cost 37/40 equal on every account (30/40 each with each cost's share of the
entry rounded on its own, qcs_platform 2ff10dc). `FLOOR` holds those counts
as a ratchet against regression, not as a promise: a change that ends more
receipts right raises it.

Every receipt rolls back; run on a throwaway site.
"""

import random
import traceback

import frappe
from frappe.utils import flt, nowdate

from periodic_valuation.tests import uat_std_pack as pack
from periodic_valuation.tests import verify_cancellation_quantities as v

CHECKS = []
SEEDS = {"map": 11, "std": 12}
RECEIPTS = 40
# a ratchet: the counts measured at the release heads (see the docstring)
FLOOR = {"map": 34, "std": 37}
# the largest residue measured on one account (five receiving rows), not a bound
MOST = 0.05


def check(label, ok, detail=""):
	CHECKS.append((label, bool(ok)))
	print(("PASS " if ok else "FAIL ") + label + (f" - {detail}" if detail and not ok else ""))


def run():
	del CHECKS[:]
	try:
		for method in ("map", "std"):
			_fuzz(method)
	except Exception:
		traceback.print_exc()
		raise
	failed = [c for c in CHECKS if not c[1]]
	print(f"\n{len(CHECKS) - len(failed)}/{len(CHECKS)} checks passed")
	if failed:
		raise Exception("Costs in parts fuzz failures: " + "; ".join(c[0] for c in failed))


def _setup(method):
	if method == "map":
		from periodic_valuation.tests.smoke_edges import make_item
		from periodic_valuation.tests.smoke_kernel import ensure_masters, get_company

		wh, company = ensure_masters(), get_company()

		def items(codes, sc):
			return [make_item(c) for c in codes]
	else:
		wh, _wh2 = pack.ensure_company()
		company = pack.COMPANY

		def items(codes, sc):
			p = v._std_setup()
			return [v._std_item(c.replace("_CQ-FZ-", "_CQ-FZ-STD-"), p, sc=sc[i]) for i, c in enumerate(codes)]

	abbr = frappe.get_cached_value("Company", company, "abbr")
	root = frappe.db.get_value("Cost Center", {"company": company, "is_group": 1, "parent_cost_center": ("is", "not set")})
	ccs = []
	for n in (1, 2, 3):
		name = f"_CQ CC{n} - {abbr}"
		if not frappe.db.exists("Cost Center", name):
			frappe.get_doc({"doctype": "Cost Center", "cost_center_name": f"_CQ CC{n}", "company": company,
				"parent_cost_center": root}).insert(ignore_permissions=True)
		ccs.append(name)
	env = frappe._dict(method=method, company=company, wh=wh, make_items=items, ccs=ccs,
		freight=v._expense_account(company, "_CQ Freight"), fee=v._expense_account(company, "_CQ Fee"),
		diffs=[v._expense_account(company, f"_CQ Diff {x}") for x in "ABC"],
		stock=v._accounts_of_stock(company))
	frappe.db.commit()  # the masters only; every receipt rolls back
	return env


def _receipts(env):
	"""The reviewer's generator (probe fuzz of 28/12/2026), draw for draw."""
	rnd = random.Random(SEEDS[env.method])
	for _i in range(RECEIPTS):
		nrows = rnd.choice([1, 2, 2, 3])
		qtys = [rnd.randint(1, 9) for _ in range(nrows)]
		rates = [round(rnd.uniform(0.5, 60), 2) for _ in range(nrows)]
		costs = [(env.freight, round(rnd.uniform(1, 200), 2))] + (
			[(env.fee, round(rnd.uniform(0.5, 30), 2))] if rnd.random() < 0.5 else [])
		attrib = rnd.choice(["same", "same", "cc", "acct"])
		nparts = rnd.randint(2, 4)
		plans = [dict() for _ in range(nparts)]
		for r, q in enumerate(qtys, 1):
			left = q
			order = list(range(nparts))
			rnd.shuffle(order)
			for j, p in enumerate(order):
				take = left if j == nparts - 1 else rnd.randint(0, left)
				if take:
					plans[p][r] = take
				left -= take
		plans = [p for p in plans if p]
		sc = [round(r * rnd.uniform(0.8, 1.2), 2) for r in rates]
		yield frappe._dict(codes=["_CQ-FZ-A", "_CQ-FZ-B", "_CQ-FZ-C"][:nrows], qtys=qtys, rates=rates, costs=costs,
			attrib=attrib, plans=plans, sc=sc)


def _receipt(env, case):
	its = env.make_items(case.codes, case.sc)
	rows = []
	for i, it in enumerate(its):
		row = {"item_code": it, "qty": case.qtys[i], "t_warehouse": env.wh, "basic_rate": case.rates[i]}
		if case.attrib == "cc":
			row["cost_center"] = env.ccs[i]
		if case.attrib == "acct":
			row["expense_account"] = env.diffs[i]
		rows.append(row)
	doc = frappe.get_doc({"doctype": "Stock Entry", "company": env.company, "stock_entry_type": "Material Receipt",
		"posting_date": nowdate(), "set_posting_time": 1, "items": rows,
		"additional_costs": [{"expense_account": a, "description": a, "amount": x} for a, x in case.costs]})
	doc.insert(ignore_permissions=True)
	doc.submit()
	return its, doc


def _cancel(doc, plan=None):
	c = v._make("Stock Entry", doc.name)
	if plan is not None:
		c.items = [r for r in c.items if plan.get(r.idx)]
		for r in c.items:
			r.qty = plan[r.idx]
	return v._save_submit(c)


def _books(env, its, names):
	gl = {}
	for account, cc, amount in frappe.db.sql("""SELECT account, cost_center, SUM(debit - credit) FROM `tabGL Entry`
			WHERE voucher_no IN %s AND is_cancelled = 0 GROUP BY account, cost_center""", (tuple(names),)):
		if flt(amount, 2):
			gl[(account, cc)] = flt(amount, 2)
	stock = {}
	for it in its:
		sle = frappe.db.sql("""SELECT SUM(actual_qty), SUM(stock_value_difference) FROM `tabStock Ledger Entry`
			WHERE item_code = %s AND is_cancelled = 0""", it)[0]
		events = frappe.db.sql("""SELECT SUM(value_delta) FROM `tabInventory Valuation Event` WHERE item_code = %s
			AND is_cancelled = 0""", it)[0][0]
		ipb = frappe.get_all("Inventory Period Balance", filters={"item_code": it},
			fields=["warehouse", "period_year", "period_month", "closing_qty", "closing_value"],
			order_by="period_year, period_month, warehouse")
		stock[it] = (flt(sle[0], 6), flt(sle[1], 2), flt(events, 2),
			[(r.warehouse, r.period_year, r.period_month, flt(r.closing_qty, 6), flt(r.closing_value, 2)) for r in ipb],
			{b.warehouse: flt(b.actual_qty, 6) for b in frappe.get_all("Bin", filters={"item_code": it},
				fields=["warehouse", "actual_qty"])})
	stock["stock accounts"] = flt(sum(x for (a, _cc), x in gl.items() if a in env.stock), 2)
	return gl, stock


def _fuzz(method):
	env = _setup(method)
	equal, stock_equal, worst, apart = 0, 0, 0.0, []
	for i, case in enumerate(_receipts(env)):
		frappe.db.savepoint("cq_fuzz")
		try:
			its, doc = _receipt(env, case)
			want = _books(env, its, [doc.name, _cancel(doc).name])
			frappe.db.rollback(save_point="cq_fuzz")
			its, doc = _receipt(env, case)
			names = [doc.name] + [_cancel(doc, plan).name for plan in case.plans]
			got = _books(env, its, names)
			left = v.can_take_back("Stock Entry", doc.name)
		except Exception:
			traceback.print_exc()
			got, want, left = None, (), True
		finally:
			frappe.db.rollback(save_point="cq_fuzz")
			frappe.local.message_log = []
		if got is None:
			apart.append((i, "error"))
			continue
		stock_equal += got[1] == want[1] and not left
		if got[0] == want[0]:
			equal += 1
		else:
			diff = {k: flt(got[0].get(k, 0) - want[0].get(k, 0), 2) for k in set(got[0]) | set(want[0])}
			diff = {k: x for k, x in diff.items() if x}
			worst = max([worst, *(abs(x) for x in diff.values())])
			apart.append((i, case.attrib, case.plans, diff))
	print(f"{method}: {equal}/{RECEIPTS} end where one whole Cancellation ends on every account; apart: {apart}")
	check(f"{method} fuzz (seed {SEEDS[method]}): in all {RECEIPTS}, the stock ends where one whole Cancellation "
		f"ends and nothing is left ({stock_equal}/{RECEIPTS})", stock_equal == RECEIPTS, apart)
	check(f"{method} fuzz: {equal}/{RECEIPTS} end where one whole Cancellation ends on every account and cost centre "
		f"(at least {FLOOR[method]})", equal >= FLOOR[method], apart)
	check(f"{method} fuzz: where they do not, cents within the measured {MOST} an account ({worst})", worst <= MOST, apart)
