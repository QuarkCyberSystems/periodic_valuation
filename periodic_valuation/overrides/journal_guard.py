# Copyright (c) 2026, Quark Cyber Systems
# License: GNU General Public License v3. See license.txt

"""No-manual-drift guard (signed plan, key design rule #3).

The reconciliation gate proves kernel GL == movement table; a manual Journal
Entry against an inventory account used by periodic-valuation scopes would drift
the real account balance away from both without either noticing. Such JEs are
blocked outright - corrections go through Stock Revaluation (value), Stock
Count (quantity) or Stock Reconciliation (cutover), all of which post tagged,
event-linked GL.

Only inventory accounts are protected; expense/offset accounts (COGS, PRD,
variance, price difference) remain freely journal-able.
"""

import frappe
from frappe import _

CACHE_KEY = "valuation_protected_accounts"
CACHE_TTL = 60  # seconds; scopes change rarely, misses only defer the block


def get_protected_accounts(company):
	cached = frappe.cache.get_value(f"{CACHE_KEY}:{company}")
	if cached is not None:
		return set(cached)

	from periodic_valuation.shared.accounts import get_inventory_account

	scopes = frappe.get_all(
		"Inventory Period Balance",
		filters={"company": company},
		fields=["item_code", "warehouse"],
		distinct=True,
	)
	accounts = set()
	for scope in scopes:
		account = get_inventory_account(company, scope.item_code, scope.warehouse or None)
		if account:
			accounts.add(account)

	frappe.cache.set_value(f"{CACHE_KEY}:{company}", list(accounts), expires_in_sec=CACHE_TTL)
	return accounts


def refuse_protected_accounts(company, rows, posted_by):
	"""Refuse rows on an inventory account the kernel maintains - the one
	rule behind the Journal Entry hook and the posting guard (D-118 (1)).
	`rows` is [(row label, account)]; `posted_by` names what posts them, as
	the message's subject."""
	if not frappe.get_hooks("valuation_kernels"):
		return
	protected = get_protected_accounts(company)
	if not protected:
		return
	for label, account in rows:
		if account in protected:
			frappe.throw(
				_(
					"Row {0}: {1} is an inventory account maintained by the periodic valuation kernel. "
					"{2} against it are not allowed - use Stock Revaluation "
					"(value), Stock Count (quantity) or Stock Reconciliation instead."
				).format(label, frappe.bold(account), posted_by),
				title=_("Manual Stock Posting Blocked"),
			)


def block_manual_stock_journal(doc, method=None):
	refuse_protected_accounts(
		doc.company, [(row.idx, row.account) for row in doc.get("accounts") or []], _("Manual journal entries")
	)


def posting_guard(source, event, rows):
	"""`qcs_platform.posting` guard (D-118 (1), cross-app M-3): a document
	posting by accounting events (an Asset Value Adjustment, a scrap) is
	held to the journal rule - no row on a kernel-maintained inventory
	account. Core's own "can only be updated via Stock Transactions" check
	is Journal Entry's and does not run on these rows. A reversal is not
	guarded: it mirrors what posted."""
	refuse_protected_accounts(
		event.company,
		[(n, row.account) for n, row in enumerate(rows, 1)],
		_("Postings by {0} {1}").format(_(source[0]), source[1]),
	)
