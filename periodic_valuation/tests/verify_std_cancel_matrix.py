"""DR-66, the rule itself: a document posted and then cancelled leaves a
standard-cost item where it would stand had the document never been posted.
Run:
bench --site <site> execute periodic_valuation.tests.verify_std_cancel_matrix.run

Every case is played twice on a fresh item, with the document and its
Cancellation and without them, and compared: the quantity and value each open
month closes at from the Cancellation's month on, the stock ledger by
warehouse, and every GL account. A month before the Cancellation's still holds
the document: it must close at its quantity times its own standard. The cases cross the settlement view (MTD / YTD), the valuation scope (company /
warehouse), the document (receipt, issue, and for a per-warehouse item a
transfer), the Revaluation Posting Date option, and a history. Three months,
A, B and C; each history opens them in turn, the cost moves 10 -> 12 -> 15 as
B and C begin, and the document is:

  month      made in C, dated in C, the cost re-priced to 17 after it
  previous   made in B and dated in B, cancelled once C is open
  corrected  the same, and B's cost corrected to 13 from C, before C's change
  late       made in C, dated in B (a backdate, with its companion in C)
  older      made in B, dated in A (its companion in B), cancelled once C is
             open: the companion's month is no longer the cancellation's
  settled    made in B, B settled once C is open, then cancelled in C
  settled twice  made in A, A and B settled, then cancelled in C

After a settled history C is settled too, and the item is compared again (a
receipt or an issue; a transfer's out-leg cancelled in a later month nets that
month's issues, which the settlement shares its variance by): the
consumption share B's settlement booked with the document in it must have
come back (Vivek, 15/12/2026). The variance accounts are then compared as one
figure: the correction goes through price variance, whichever of the two
pools it came from.

with the Cancellation dated in C and, where the document's month is still
open, in B. A case core or the kernel refuses with the document is an error
here: none should be.

Savepoint-rolled-back; run on the throwaway site.
"""

import itertools
import traceback

import frappe
from frappe.utils import add_days, add_months, flt, get_first_day, get_last_day, getdate, nowdate

from periodic_valuation.tests import uat_std_pack as pack
from periodic_valuation.tests.clock import at, steady

CHECKS = []
LATEST, FIRST = "Latest day of the period", "First day of the period"
# history -> months the Cancellation is dated in
HISTORIES = {"month": "C", "previous": "CB", "corrected": "CB", "late": "CB", "older": "CB", "settled": "C",
	"settled twice": "C"}


def check(label, ok, detail=""):
	CHECKS.append((label, bool(ok)))
	if not ok:
		print(f"FAIL {label} - {detail}")


@steady(min_day=12, same_year=True)
def run():
	CHECKS.clear()
	try:
		_run()
	except Exception:
		traceback.print_exc()
		raise
	failed = [c for c in CHECKS if not c[1]]
	print(f"\n{len(CHECKS) - len(failed)}/{len(CHECKS)} checks passed")
	if failed:
		raise Exception("STD cancellation matrix failures: " + "; ".join(c[0] for c in failed))


def _run():
	c = get_first_day(getdate(nowdate()))
	months = {"A": get_first_day(add_months(c, -2)), "B": get_first_day(add_months(c, -1)), "C": c}
	if months["A"].year != c.year:
		print("SKIP: the three months do not fall in one fiscal year; verify_std_year_crossing covers the year end")
		return
	frappe.db.savepoint("std_cancel_matrix")
	try:
		pack.ensure_company()
		settings = frappe.db.get_value("Periodic Standard Cost Settings", {"company": pack.COMPANY})
		frappe.db.set_value("Periodic Standard Cost Settings", settings, {"block_negative_stock_std": 1,
			"transfer_clearing_account": pack.make_acc("STD Transfer Clearing", "Asset")})
		frappe.db.set_single_value("Stock Settings", "allow_negative_stock", 1)
		for option, view, per_warehouse in itertools.product((LATEST, FIRST), ("MTD", "YTD"), (False, True)):
			frappe.db.set_value("Periodic Standard Cost Settings", settings, "revaluation_posting_date", option)
			for history, dated in HISTORIES.items():
				if option == FIRST and history not in ("late", "previous"):
					continue
				control, _before = _play(months, view, per_warehouse, history)
				kinds = ("receipt", "transfer") if per_warehouse else ("receipt", "issue")
				for kind, cancelled_in in itertools.product(kinds, dated):
					if option == FIRST and history != "late" and (history, cancelled_in) != ("previous", "B"):
						continue  # the option only dates the bridges of what is backdated
					label = (f"{option.split()[0]} day, {view}, {'warehouse' if per_warehouse else 'company'}: {kind}, "
						f"{history}, cancelled in {cancelled_in}")
					try:
						stands, before = _play(months, view, per_warehouse, history, kind, cancelled_in)
					except frappe.ValidationError as e:
						frappe.clear_last_message()
						check(label, False, f"refused: {frappe.utils.strip_html(str(e))[:160]}")
						continue
					compared = set(stands) | {k for k in control if kind != "transfer" or not k.endswith("C settled")}
					wrong = {k: (stands.get(k), control.get(k)) for k in compared
						if not _same(stands.get(k), control.get(k)) and not (cancelled_in == "C" and k.startswith("B "))}
					if cancelled_in == "C":
						wrong.update({k: v for k, v in before.items() if v[0] != v[1]})
					check(label, not wrong, f"(with the document, without it) {wrong}")
	finally:
		frappe.db.rollback(save_point="std_cancel_matrix")


def _same(a, b):
	"""Equal, or a cent apart: a settlement rounds its shares."""
	a, b = (x if isinstance(x, tuple) else (x,) for x in (a or 0, b or 0))
	return len(a) == len(b) and all(abs(flt(x) - flt(y)) < 0.025 for x, y in zip(a, b))


def _play(months, view, per_warehouse, history, kind=None, cancelled_in=None):
	"""One history on a new item; `kind` None leaves the document out. Returns
	where the item stands, and month B's value beside quantity x its standard;
	rolls the history back."""
	from periodic_valuation.periodic_moving_average.cancellation import make_cancellation
	from periodic_valuation.periodic_standard_cost.engine import StdEngine, get_active_standard_cost

	wh, wh2 = pack.ensure_company()
	doc = None
	frappe.db.savepoint("std_cancel_case")
	try:
		pack.freeze_open_periods()
		item = pack.std_item("_STD-CANCEL-MATRIX", view=view)
		frappe.db.set_value("Item", item, "valuation_includes_warehouse", int(per_warehouse))
		frappe.clear_document_cache("Item", item)

		def cost(month, amount):
			for w, extra in ((wh, 0), (wh2, 3)) if per_warehouse else ((None, 0),):
				version = frappe.get_doc({"doctype": "Item Standard Cost Version", "company": pack.COMPANY,
					"item_code": item, "warehouse": w, "valid_from_year": month.year, "valid_from_month": month.month,
					"standard_cost": amount + extra, "source_type": "MANUAL_OVERRIDE"})
				version.insert(ignore_permissions=True)
				version.release()

		def post(day):
			day = str(day)
			if kind == "receipt":
				return pack.make_pr(item, wh, 20, 11, posting_date=day)
			if kind == "issue":
				return pack.make_dn(item, wh, 5, posting_date=day)
			se = frappe.get_doc({"doctype": "Stock Entry", "stock_entry_type": "Material Transfer",
				"company": pack.COMPANY, "posting_date": day, "set_posting_time": 1,
				"items": [{"item_code": item, "qty": 8, "s_warehouse": wh, "t_warehouse": wh2}]})
			se.insert(ignore_permissions=True)
			se.submit()
			return se

		def settle(month):
			for w in (wh, wh2) if per_warehouse else (None,):
				StdEngine(pack.COMPANY, item, w).close_period(year=month.year, month=month.month,
					sc=flt(get_active_standard_cost(pack.COMPANY, item, w, get_last_day(month)).standard_cost),
					source=("Item", item))

		a, b, c = months["A"], months["B"], months["C"]
		settled = history.startswith("settled")
		pack.make_period(a.year, a.month, "OPEN")
		with at(add_days(a, 9)):
			cost(a, 10)
			pack.make_pr(item, wh, 100, 10, posting_date=str(add_days(a, 1)))
			if per_warehouse:
				pack.make_pr(item, wh2, 40, 13, posting_date=str(add_days(a, 1)))
			if settled:
				# a variance and consumption of every month's own, for the settlements to share
				pack.make_pr(item, wh, 30, 12, posting_date=str(add_days(a, 2)))
				pack.make_dn(item, wh, 26, posting_date=str(add_days(a, 3)))
				if kind and history == "settled twice":
					doc = post(add_days(a, 4))
		pack.open_month_after(a)
		with at(add_days(b, 9)):
			cost(b, 12)
			if kind and history in ("previous", "corrected", "settled"):
				doc = post(add_days(b, 3))
			elif kind and history == "older":
				doc = post(add_days(a, 4))
			if settled:
				settle(a)
				pack.make_dn(item, wh, 14, posting_date=str(add_days(b, 5)))
		pack.open_month_after(b)
		with at(add_days(c, 5)):
			if history == "corrected":
				cost(b, 13)
			cost(c, 15)
			if kind and history == "late":
				doc = post(add_days(b, 4))
			elif kind and history == "month":
				doc = post(add_days(c, 3))
			if history == "month":
				cost(c, 17)
			if settled:
				settle(b)
				pack.make_dn(item, wh, 11, posting_date=str(add_days(c, 4)))
		if doc:
			with at(add_days(c, 9)):
				cancellation = frappe.get_doc(doc.doctype, make_cancellation(doc.doctype, doc.name))
				cancellation.posting_date = str(add_days(months[cancelled_in], 8))
				cancellation.set_posting_time = 1
				cancellation.save(ignore_permissions=True)
				cancellation.submit()
		standards = {"B": 13 if history == "corrected" else 12}
		if settled:
			stands = _stands(item, {"C": c})
			after = {}
			if kind != "transfer":
				pack.open_month_after(c)
				settle(c)
				after = _stands(item, {"C": c})
			pools = [f"GL {StdEngine(pack.COMPANY, item, wh).accounts()[x]}" for x in ("ppv", "reserve")]
			for figures in filter(None, (stands, after)):
				figures["GL variance accounts"] = flt(sum(figures.pop(x, 0) for x in pools), 2)
			return {**stands, **{f"{k}, C settled": v for k, v in after.items()}}, {}
		stands = _stands(item, {"B": b, "C": c})
		return stands, {f"{k} at its own standard": (value, flt(qty * (standards["B"] + (3 if k == f"B {wh2}" else 0)), 2))
			for k, (qty, value) in ((k, v) for k, v in stands.items() if k.startswith("B "))}
	finally:
		frappe.db.rollback(save_point="std_cancel_case")


def _stands(item, open_months):
	where = {}
	for name, d in open_months.items():
		# a month with no row of its own stands at the last one before it
		for w, qty, value in frappe.db.sql("""SELECT b.warehouse, b.closing_qty, b.closing_value
				FROM `tabInventory Period Balance` b WHERE b.company = %s AND b.item_code = %s
				AND b.period_year * 100 + b.period_month = (SELECT MAX(x.period_year * 100 + x.period_month)
					FROM `tabInventory Period Balance` x WHERE x.company = b.company AND x.item_code = b.item_code
					AND IFNULL(x.warehouse, '') = IFNULL(b.warehouse, '')
					AND x.period_year * 100 + x.period_month <= %s)""",
				(pack.COMPANY, item, d.year * 100 + d.month)):
			if flt(qty) or flt(value, 2):
				where[f"{name} {w or 'company'}"] = (flt(qty), flt(value, 2))
	for w, qty, value in frappe.db.sql("""SELECT warehouse, SUM(actual_qty), SUM(stock_value_difference)
			FROM `tabStock Ledger Entry` WHERE item_code = %s AND is_cancelled = 0 GROUP BY warehouse""", item):
		if flt(qty) or flt(value, 2):
			where[f"stock ledger {w}"] = (flt(qty), flt(value, 2))
	for account, amount in frappe.db.sql("""SELECT g.account, SUM(g.debit - g.credit) FROM `tabGL Entry` g
			JOIN `tabInventory Valuation Event` e ON e.name = g.valuation_event_id
			WHERE e.item_code = %s AND g.is_cancelled = 0 GROUP BY g.account""", item):
		if flt(amount, 2):
			where[f"GL {account}"] = flt(amount, 2)
	return where
