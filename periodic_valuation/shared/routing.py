# Copyright (c) 2026, Quark Cyber Systems
# License: GNU General Public License v3. See license.txt

"""Valuation-method routing registry.

qcs_platform's routing (core patch P1) consults this before creating SLEs:
items whose valuation_method has a registered kernel are posted through it;
everything else follows the unmodified core path. Registration happens via the
``valuation_kernels`` hook so additional kernels (Periodic Standard Cost,
Phase 3) plug in without further core edits.
"""

import frappe
from frappe.utils import flt

# Enum values added to Item.valuation_method by the fork. "Periodic Standard Cost"
# deliberately differs from core develop's "Standard Cost" (PR 56570), whose
# semantics are incompatible (see consolidated design DR-01).
KERNEL_VALUATION_METHODS = ("Periodic Moving Average", "Periodic Standard Cost")


def get_kernel_map():
	"""method -> dotted path of the posting kernel entrypoint."""
	hooks = frappe.get_hooks("valuation_kernels") or {}
	kernel_map = {}
	for method, paths in hooks.items():
		if isinstance(paths, (list, tuple)):
			kernel_map[method] = paths[-1]
		else:
			kernel_map[method] = paths
	return kernel_map


def get_kernel(valuation_method):
	"""Return the kernel callable for a method, or None for core methods."""
	path = get_kernel_map().get(valuation_method)
	return frappe.get_attr(path) if path else None


def rows_to_post(controller, sl_entries):
	"""The stock ledger rows of `sl_entries` a kernel posts now, or none.

	A kernel is handed the rows of its own valuation method; the other
	method's rows of the document belong to the other kernel, and what that
	one posted is no answer for these.

	A document that is entered twice posts once (DR-17): none, when one of
	these rows has a valuation event already. A row is told by its item and its
	document row together. The document row alone is not enough: ERPNext gives
	every part of a product bundle the row of the bundle, and the parts may be
	valued by different methods. Both legs of a transfer are one row, and a
	return, a Cancellation or a production entry names its own rows. One posted
	row stands for all: a kernel posts its rows in one transaction, and a row
	may rightly post no event (a count that found no difference).

	A Cancellation of a document this method never posted has nothing to
	reverse. That is how documents mixing the methods were posted before the
	kernels asked for their own rows."""
	if not sl_entries:
		return []
	rows = {(sle.get("item_code"), sle.get("voucher_detail_no") or "") for sle in sl_entries}
	posted = frappe.get_all(
		"Inventory Valuation Event",
		filters={"source_doctype": controller.doctype, "source_docname": controller.name, "is_cancelled": 0,
			"item_code": ("in", list({item for item, _row in rows}))},
		fields=["item_code", "source_detail_name"],
	)
	if any((event.item_code, event.source_detail_name or "") in rows for event in posted):
		return []
	return [] if _nothing_to_reverse(controller, sl_entries) else sl_entries


def _nothing_to_reverse(controller, sl_entries):
	"""Is `controller` the Cancellation of a document that has these items and
	posted none of them, but posted the other method's? The user is told. Anything
	else that finds nothing to reverse is left to the kernel, which refuses it: a
	Cancellation naming an item its original never had among them."""
	from qcs_platform.core.reversal import is_cancellation

	# asked by the kernels as they post (on submit), past the save guard
	if not is_cancellation(controller):
		return False
	original = controller.cancellation_against
	items = {sle.get("item_code") for sle in sl_entries}
	posted = set(frappe.get_all("Inventory Valuation Event", filters={
		"source_doctype": controller.doctype, "source_docname": original, "is_cancelled": 0}, pluck="item_code"))
	if not posted or items & posted:
		return False
	on_it = {row.get("item_code") for row in frappe.get_doc(controller.doctype, original).get_all_children()}
	if items - on_it:
		return False
	from frappe import _

	frappe.msgprint(
		_("{0} never posted {1}, so there is nothing to reverse for it.").format(original, ", ".join(sorted(items))),
		title=_("Nothing to Reverse"), indicator="orange")
	return True


def get_incoming_rate(args, valuation_method):
	"""Incoming-rate resolver for kernel-valued items (``valuation_incoming_rate`` hook).

	MAP items are always valued at the current period moving average from
	Inventory Period Balance - never from SLE state or the generic fallback
	chain (period-MAP-for-issues rule, signed MAP plan).
	"""
	from frappe import _

	item_code = args.get("item_code")
	company = args.get("company")
	if not company and args.get("warehouse"):
		company = frappe.get_cached_value("Warehouse", args.get("warehouse"), "company")

	if valuation_method == "Periodic Standard Cost":
		from periodic_valuation.periodic_standard_cost.engine import get_active_standard_cost

		scv = get_active_standard_cost(
			company, item_code, args.get("warehouse"), args.get("posting_date")
		)
		return flt(scv.standard_cost)

	if valuation_method != "Periodic Moving Average":
		frappe.throw(
			_("No incoming-rate resolver for valuation method {0}.").format(valuation_method)
		)

	include_warehouse = frappe.get_cached_value("Item", item_code, "valuation_includes_warehouse")
	filters = {"company": company, "item_code": item_code}
	filters["warehouse"] = (args.get("warehouse") or "") if include_warehouse else ""

	# AS OF the document's posting period - a backdated issue is valued (and
	# its form rate displayed) at that period's MAP, not the latest one
	# (client meeting 2026-08-12: issue posted 09-07 showed 996, the August
	# MAP, where July's 920 belongs).
	rows = frappe.get_all(
		"Inventory Period Balance",
		filters=filters,
		fields=["moving_avg_price", "frozen_map", "is_negative", "period_year", "period_month"],
		order_by="period_year desc, period_month desc",
		limit=60,
	)
	if args.get("posting_date"):
		from frappe.utils import getdate

		d = getdate(args.get("posting_date"))
		rows = [r for r in rows if (r.period_year, r.period_month) <= (d.year, d.month)] or rows
	row = rows[:1]
	if not row:
		return 0.0
	if row[0].is_negative:
		return row[0].frozen_map or 0.0
	return row[0].moving_avg_price or 0.0
