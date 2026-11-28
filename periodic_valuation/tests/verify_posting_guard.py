"""The no-manual-drift rule on accounting-event postings (D-118 (1),
cross-app M-3). Run with the bench python from `sites/`:

    env/bin/python <runner> <site> periodic_valuation.tests.verify_posting_guard.run

  1  a manual journal on a kernel-maintained inventory account is refused,
     as before (the rule behind both paths is one function)
  2  an Asset Value Adjustment posted by accounting events whose difference
     account is that inventory account is refused with the same rule; it
     does not submit and posts nothing (the cross-app probe G3)
  3  the same adjustment on an ordinary expense account posts
  4  a Reversal AVA of an adjustment posted before the account was protected
     is not guarded: it mirrors what posted and nets the account to zero
  5  the guard is registered on the platform's posting_guards socket and the
     registration requires it

The protected account is seeded in the guard's own cache, as the kernel's
scopes would make it. Savepoint-rolled-back; run on the throwaway site with
asset_enterprise installed (it posts the adjustments).
"""

import traceback

import frappe
from frappe.utils import flt, nowdate

CHECKS = []
GUARD = "periodic_valuation.overrides.journal_guard.posting_guard"


def check(label, ok, detail=""):
	CHECKS.append((label, bool(ok)))
	print(("PASS " if ok else "FAIL ") + label + (f" - {detail}" if detail and not ok else ""))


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
		raise Exception("Posting guard failures: " + "; ".join(c[0] for c in failed))


def _refused(fn):
	frappe.clear_messages()
	try:
		fn()
		return ""
	except frappe.ValidationError as e:
		frappe.clear_messages()
		return str(e) or type(e).__name__


def _ava(company, asset, account, new_value=99000):
	doc = frappe.get_doc({"doctype": "Asset Value Adjustment", "asset": asset.name, "company": company, "date": nowdate(),
		"transaction_type": "Initial Impairment", "new_asset_value": new_value, "difference_account": account})
	doc.flags.ignore_permissions = True
	doc.insert()
	doc.submit()
	doc.reload()
	return doc


def _gl(voucher):
	return frappe.get_all("GL Entry", filters={"voucher_no": voucher, "is_cancelled": 0},
		fields=["voucher_type", "account", "debit", "credit"])


def _expense(company):
	abbr = frappe.get_cached_value("Company", company, "abbr")
	full = f"PV Guard Impairment - {abbr}"
	if not frappe.db.exists("Account", full):
		parent = frappe.db.get_value("Account", {"company": company, "root_type": "Expense", "is_group": 1,
			"parent_account": ("is", "set")}, "name")
		frappe.get_doc({"doctype": "Account", "account_name": "PV Guard Impairment", "company": company,
			"parent_account": parent, "root_type": "Expense", "report_type": "Profit and Loss"}).insert(ignore_permissions=True)
	return full


def _run():
	from periodic_valuation.overrides.journal_guard import CACHE_KEY, block_manual_stock_journal
	from periodic_valuation.platform import REQUIRES

	company = frappe.defaults.get_global_default("company") or frappe.db.get_value("Company", {}, "name")
	hooked = GUARD in (frappe.get_hooks("posting_guards") or [])
	check("5 the guard is registered on the platform's posting_guards socket and the registration requires it",
		hooked and "posting_guards" in REQUIRES, frappe.get_hooks("posting_guards"))
	if "asset_enterprise" not in frappe.get_installed_apps():
		check("2-4 NOT VERIFIABLE: asset_enterprise is not installed, nothing here posts an adjustment by events", False)
		return
	from asset_enterprise import ae_events, reversal
	from asset_enterprise.setup.test_fixtures import make_test_asset

	if not ae_events.enabled():
		check("2-4 NOT VERIFIABLE: the posting engine is not on this site", False)
		return
	stock = frappe.db.get_value("Account", {"company": company, "account_type": "Stock", "is_group": 0}, "name")
	cash = frappe.db.get_value("Account", {"company": company, "account_type": "Cash", "is_group": 0}, "name")
	key = f"{CACHE_KEY}:{company}"
	frappe.db.savepoint("pv_posting_guard")
	try:
		# 4 first: an adjustment posted while the account is not yet protected
		frappe.cache.set_value(key, [], expires_in_sec=600)
		earlier = _ava(company, make_test_asset(company, gross=100000, submit=True), stock)

		frappe.cache.set_value(key, [stock], expires_in_sec=600)

		# the Journal Entry hook itself: core's own stock-account check runs
		# ahead of it on a real journal, so the hook is called on the rows
		je = frappe._dict(company=company, accounts=[frappe._dict(idx=1, account=cash), frappe._dict(idx=2, account=stock)])
		message = _refused(lambda: block_manual_stock_journal(je))
		real = frappe.get_doc({"doctype": "Journal Entry", "company": company, "posting_date": nowdate(), "accounts": [
			{"account": stock, "debit_in_account_currency": 100},
			{"account": cash, "credit_in_account_currency": 100}]})
		check("1 a manual journal on a kernel-maintained inventory account is refused, as before",
			"Row 2" in message and "Manual journal entries against it are not allowed" in message
			and bool(_refused(lambda: real.insert(ignore_permissions=True))), message)

		asset = make_test_asset(company, gross=100000, submit=True)
		holder = {}
		message = _refused(lambda: holder.setdefault("doc", _ava(company, asset, stock)))
		name = frappe.db.get_value("Asset Value Adjustment", {"asset": asset.name}, "name")
		check("2 an AVA posted by events on that inventory account is refused by the same rule; it posts nothing",
			"maintained by the periodic valuation kernel" in message and "Asset Value Adjustment" in message
			and not holder and bool(name) and not _gl(name)
			and not frappe.db.exists("Accounting Event", {"source_doctype": "Asset Value Adjustment", "source_name": name}),
			message)

		plain = _ava(company, make_test_asset(company, gross=100000, submit=True), _expense(company))
		rows = _gl(plain.name)
		check("3 the same adjustment on an ordinary expense account posts, under the AVA",
			plain.docstatus == 1 and not plain.get("journal_entry") and len(rows) == 2
			and all(r.voucher_type == "Asset Value Adjustment" for r in rows), rows)

		message = _refused(lambda: reversal.reverse("Asset Value Adjustment", earlier.name, posting_date=nowdate(),
			check_permission=False))
		counter = frappe.db.get_value("Asset Value Adjustment", {"reversal_of_ava": earlier.name, "docstatus": 1}, "name")
		net = sum(flt(r.debit) - flt(r.credit) for v in (earlier.name, counter) if v for r in _gl(v) if r.account == stock)
		check("4 a Reversal AVA of an adjustment posted before the account was protected is not guarded; it nets to zero",
			not message and counter and round(net, 2) == 0.0, message or (counter, net))
	finally:
		frappe.db.rollback(save_point="pv_posting_guard")
		frappe.cache.delete_value(key)
