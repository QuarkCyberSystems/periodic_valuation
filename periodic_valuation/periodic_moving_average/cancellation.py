# Copyright (c) 2026, Quark Cyber Systems
# License: GNU General Public License v3. See license.txt

"""Create Cancellation - the only legal way to undo a posted document that
contains periodic-valuation items (signed MAP plan; May 6 universal rule).

Creates a new draft of the SAME doctype with is_cancellation = 1 and
cancellation_against set, items copied from the original, posting_date
defaulted to today. On submit the kernel posts dated mirror events, on the
cancellation's own posting date; both documents survive at docstatus 1.

A receipt, delivery or invoice cancellation is built as the ERPNext return of
the original, so it shows negative quantities and totals (client ticket
STD-014, 08/10/2026). The cancellation of a RETURN is the return's copy with
every quantity and amount sign-flipped - an "un-return" (DR-72): it keeps
`is_return` and `return_against`, so core nets the original's returned
quantity and status back, and its positive rows pass core's return
validation, which only measures negative ones (TSK-2026-00952 point 3:
"Cannot return more than 0.0" on a full return's cancellation). A
cancellation can never be dated before the document it cancels.
"""

import frappe
from frappe import _
from frappe.utils import cint, flt, nowdate

from qcs_platform.core.reversal import RETURN_MIRRORED, is_cancellation, reversed_ones

# RETURN_MIRRORED, the platform's one list: the doctypes whose Cancellation is
# built as the native return (negative quantities and totals, STD-014) and
# which the platform's test reads as a mirror only when it is that return

CANCELLABLE = (
	"Purchase Receipt",
	"Delivery Note",
	"Stock Entry",
	"Purchase Invoice",
	"Sales Invoice",
	"Subcontracting Receipt",
	"Landed Cost Voucher",
	"Item Cost Adjustment",
)
# the documents whose rows carry quantities a Cancellation takes back
QUANTITY_DOCTYPES = (
	"Purchase Receipt",
	"Delivery Note",
	"Stock Entry",
	"Purchase Invoice",
	"Sales Invoice",
	"Subcontracting Receipt",
)
# A Cancellation is an exact mirror of its original; the one exception is the
# D-123 amendment: a Stock Entry of no Work Order may be taken back in part,
# by as many Cancellations as it takes. Every other document is taken back
# whole or refused (a part of a receipt, a delivery or an invoice is a return).
PARTIAL_DOCTYPES = ("Stock Entry",)


@frappe.whitelist()
def make_cancellation(doctype, name):
	return _make_cancellation(doctype, name, check_permission=True)


def _make_cancellation(doctype, name, check_permission=True):
	"""`check_permission=False` is for a document raised by another app's
	posting and undone by that app's reversal (CAR-38): its user holds the
	reversing app's role, not this doctype's cancel permission."""
	if doctype not in CANCELLABLE:
		frappe.throw(_("{0} does not support Cancellation documents.").format(_(doctype)))

	original = frappe.get_doc(doctype, name)
	if check_permission:
		original.check_permission("cancel")

	if original.docstatus != 1:
		frappe.throw(_("Only submitted documents can be cancelled."))
	if is_cancellation(original):
		frappe.throw(_("{0} is itself a Cancellation document.").format(name))
	# one Cancellation at a time; after one that took back part of a Stock
	# Entry, another may take back what is left (D-123 amendment: an entry of
	# no order can still be cancelled in part)
	earlier = _cancellations(doctype, name, include_drafts=True)
	if any(c.docstatus == 0 for c in earlier) or (earlier and doctype not in PARTIAL_DOCTYPES):
		frappe.throw(
			_("A Cancellation document already exists for {0}.").format(name),
			title=_("Double Reversal Blocked"),
		)

	_block_if_has_dependents(doctype, name, original)

	if doctype in RETURN_MIRRORED and original.get("is_return"):
		# ERPNext has no return of a return: the un-return is the return's
		# copy with the signs reversed (DR-72, below)
		cancellation = _un_return(original)
	elif doctype in RETURN_MIRRORED:
		# A PI/SI reversal is a debit/credit note: this reverses the party
		# accounting (creditor/debtor, SRBNB/GRIR) and nets the receipt's
		# billing status natively, so the receipt returns to 'To Bill' and can
		# be re-invoiced (WA-0003-01 item 10). A positive copy would instead
		# re-post the party GL and over-bill the receipt. The valuation-side
		# events are still reversed by on_purchase_invoice_submit's
		# is_cancellation branch.
		from erpnext.controllers.sales_and_purchase_return import make_return_doc

		cancellation = make_return_doc(doctype, name)
		place_as_original(cancellation, original)
	else:
		cancellation = frappe.copy_doc(original)
	cancellation.is_cancellation = 1
	cancellation.cancellation_against = name
	if earlier:
		_trim_to_what_is_left(cancellation, original, [c.name for c in earlier])
	cancellation.posting_date = nowdate()
	_retype_reversal(cancellation)
	if cancellation.meta.has_field("set_posting_time"):
		cancellation.set_posting_time = 1
	# a reversal carries the ORIGINAL's dates for valuation, but its own
	# supplier-invoice/bill dates must not trip forward-looking validations
	# (e.g. "Due Date cannot be before Supplier Invoice Date", WA-0003-01 #13)
	for fld in ("bill_date", "bill_no", "due_date"):
		if cancellation.meta.has_field(fld):
			cancellation.set(fld, None)
	cancellation.flags.ignore_permissions = not check_permission
	cancellation.insert()
	return cancellation.name


# the signed quantity and money fields a return carries negative; the
# un-return flips each one it finds (a doctype without the field skips it)
UN_RETURN_ROW_FIELDS = ("qty", "stock_qty", "received_qty", "received_stock_qty", "rejected_qty")
UN_RETURN_DOC_FIELDS = ("discount_amount", "paid_amount", "base_paid_amount")


def _un_return(original):
	"""The cancellation of a return: its copy with every signed quantity and
	amount reversed, `is_return` and `return_against` kept (DR-72).

	Why not a copy as it is: core validates a return's negative rows against
	what is still returnable on the original, and a full return left nothing
	- the copy was refused as a further return ("Row #1: Cannot return more
	than 0.0", TSK-2026-00952). Why not a plain receipt: core nets the
	original's `returned_qty`, `per_returned` and status over the rows that
	link to it (`purchase_receipt_item` / `dn_detail`, signed), which only a
	return document feeds. The positive rows pass `validate_returned_items`
	(it measures negative rows only), the status updater nets the original
	back to un-returned, and the platform's net-returns patch (P10) keeps
	core's returnable-quantity maps signed, so the original can be returned
	again. The kernel reads the mirror's sign from the original event, never
	from the document's shape.
	"""
	cancellation = frappe.copy_doc(original)
	for row in cancellation.get("items") or []:
		for fld in UN_RETURN_ROW_FIELDS:
			if row.meta.has_field(fld) and flt(row.get(fld)):
				row.set(fld, -flt(row.get(fld)))
	for row in cancellation.get("packed_items") or []:
		if flt(row.get("qty")):
			row.qty = -flt(row.qty)
	for tax in cancellation.get("taxes") or []:
		if tax.get("charge_type") == "Actual" and flt(tax.get("tax_amount")):
			tax.tax_amount = -flt(tax.tax_amount)
	for fld in UN_RETURN_DOC_FIELDS:
		if cancellation.meta.has_field(fld) and flt(cancellation.get(fld)):
			cancellation.set(fld, -flt(cancellation.get(fld)))
	for payment in cancellation.get("payments") or []:
		for fld in ("amount", "base_amount"):
			if flt(payment.get(fld)):
				payment.set(fld, -flt(payment.get(fld)))
	return cancellation


def _retype_reversal(cancellation):
	"""Label a Stock Entry reversal with its own transaction type.

	A reversal of a Material Issue is mechanically still an issue-shaped Stock
	Entry - the kernel decides direction from `is_cancellation`, not from the
	purpose - but a document that reverses an issue should not announce itself
	as "Material Issue" (WA-0003-01 item 5).

	The reversal Stock Entry Types carry the SAME `purpose` as the originals
	(Stock Entry.purpose is read-only and fetched from the type), so this
	changes the label only: every ERPNext validation, warehouse rule and
	downstream report behaves exactly as before.
	"""
	if cancellation.doctype != "Stock Entry":
		return
	from periodic_valuation.setup.custom_fields import REVERSAL_STOCK_ENTRY_TYPES

	target = {v: k for k, v in REVERSAL_STOCK_ENTRY_TYPES.items()}.get(cancellation.purpose)
	if not target or not frappe.db.exists("Stock Entry Type", target):
		return          # type not seeded (older site) - keep the original label
	cancellation.stock_entry_type = target


def _still_standing(doctype, names):
	"""Of `names`, the ones not already reversed.

	A dependent that has itself been reversed no longer stands, so it must not
	block the parent - otherwise the sanctioned order the client asked for
	("reverse the return, then reverse the original") is impossible: the return
	stays docstatus 1 forever (immutable ledger), so a guard keyed on docstatus
	alone never clears (WA-0003-01 item 11).
	"""
	if not names:
		return []
	standing = reversed_ones(doctype, names)
	return [n for n in names if n not in standing]


def standing_dependents(doctype, name, original):
	"""What must be reversed before `name` can be: standing returns against
	it, standing invoices of it, landed cost applied to it. One answer, read
	by the platform adapter (`dependents`) for the dialog and by
	`make_cancellation` for its own refusal. Returns (doctype, name, why)."""
	out = []
	_block_if_has_dependents(doctype, name, original, _collect=out)
	return out


def _block_if_has_dependents(doctype, name, original, _collect=None):
	"""Warn-and-block (client decision 2026-07): a document cannot be reversed
	while dependent documents still stand - the user must reverse those first
	(WA-0003-01 #11 returns, #12 invoices). Prevents the dangling-invoice /
	dangling-return corruption seen in UAT. With `_collect` the dependents
	are appended to it as (doctype, name, why) instead of thrown."""

	def refuse(dep_doctype, names, why):
		if _collect is not None:
			_collect.extend((dep_doctype, n, why) for n in names)
			return
		frappe.throw(
			_("{0} has {1} against it ({2}). {3}").format(name, _(dep_doctype).lower() + "(s)", ", ".join(names), why),
			title=_("Reverse Dependents First"),
		)
	# (a) returns raised against this document
	# (Stock Entry has is_return but no return_against - guard on the
	# field actually queried, or every Stock Entry reversal crashes.)
	if original.meta.has_field("return_against"):
		returns = frappe.get_all(
			doctype,
			filters={"return_against": name, "docstatus": 1, "is_cancellation": 0},
			pluck="name",
		)
		returns = _still_standing(doctype, returns)
		if returns:
			refuse(doctype, returns, _("Reverse the return(s) first, then reverse this document."))

	# (b) this receipt/delivery has been invoiced
	if flt(original.get("per_billed")) > 0:
		child_map = {
			"Purchase Receipt": ("Purchase Invoice Item", "purchase_receipt"),
			"Delivery Note": ("Sales Invoice Item", "delivery_note"),
		}
		if doctype in child_map:
			child_dt, link = child_map[doctype]
			parent_dt = child_dt.replace(" Item", "")
			invoices = frappe.get_all(
				child_dt,
				filters={link: name, "docstatus": 1},
				pluck="parent",
			)
			# A reversal credit note also carries the receipt link, so it
			# comes back from the query above. Listing it tells the user to
			# reverse a reversal - which the loop guard refuses. Drop the
			# reversal documents themselves, then drop the originals they
			# have already reversed (WA-0003-01 item 12).
			invoices = frappe.get_all(
				parent_dt,
				filters={"name": ("in", sorted(set(invoices))), "is_cancellation": 0},
				pluck="name",
			) if invoices else []
			invoices = _still_standing(parent_dt, sorted(set(invoices)))
			if invoices:
				refuse(parent_dt, invoices, _("Reverse the invoice(s) first, then reverse this receipt."))

	# (c) landed cost has been applied to this document. The charge lives in
	# the variance pool (or the item value, under MAP) against THIS receipt's
	# quantity; reversing the receipt underneath it strands the charge exactly
	# the way a dangling invoice did in UAT.
	if doctype in ("Purchase Receipt", "Subcontracting Receipt", "Purchase Invoice"):
		lcvs = frappe.get_all(
			"Landed Cost Purchase Receipt",
			filters={"receipt_document_type": doctype, "receipt_document": name, "docstatus": 1},
			pluck="parent",
		)
		lcvs = frappe.get_all(
			"Landed Cost Voucher",
			filters={"name": ("in", sorted(set(lcvs))), "is_cancellation": 0},
			pluck="name",
		) if lcvs else []
		lcvs = _still_standing("Landed Cost Voucher", sorted(set(lcvs)))
		if lcvs:
			refuse("Landed Cost Voucher", lcvs, _("Reverse the landed cost voucher(s) first, then reverse this document."))


def validate_cancellation_date(doc, method=None):
	"""A cancellation is dated on or after the document it cancels: stock
	cannot be taken back before it arrived, nor put back before it left
	(client ticket STD-014, 08/10/2026: a 20-09 cancellation of a 02-10
	receipt was accepted). Its own posting date is the date the reversal
	posts on. A validate row, after the platform's pair guard: a document
	carrying the pair is a mirror (`is_cancellation`)."""
	if not is_cancellation(doc):
		return
	from frappe.utils import get_datetime

	fields = ["posting_date"] + (["posting_time"] if doc.meta.has_field("posting_time") else [])
	original = frappe.db.get_value(doc.doctype, doc.cancellation_against, fields, as_dict=True)
	if not original or not original.posting_date:
		return

	def stamp(d):
		return get_datetime(f"{d.posting_date} {d.get('posting_time') or '00:00:00'}")

	if stamp(doc) < stamp(original):
		frappe.throw(
			_("The cancellation cannot be dated before {0} ({1} {2}). Set its posting date to {1} or later.").format(
				doc.cancellation_against, frappe.utils.formatdate(original.posting_date), original.posting_time or ""
			),
			title=_("Cancellation Date Before Original"),
		)


# ------------------------------------------------- what is left to take back
#
# A Cancellation is an exact mirror of its original (the desk leaves only its
# posting date to edit). One exception, the D-123 amendment: a Stock Entry of
# no Work Order may be taken back in part, each row its original's row in its
# own place, by as many Cancellations as it takes - its Additional Costs with
# it: the platform gives each part its share of each cost
# (core/stock/cancelled_costs.py), and the kernels value the part at its
# share of the original's events, never at the figure the part's own row
# shows (core prices a Repack's product from the part's raw rows). Every
# other document is taken back whole or refused (DR-81). What is left of a
# row is read from the valuation events the earlier Cancellations posted,
# never from their rows: UAT's MAT-STE-2026-00023 (15/07/2026) reads
# 300 on its row and reversed the whole 5,000 of the issue of 500 it cancels;
# a standard cost Cancellation before fix/cancellation-quantities reversed
# the whole issue whatever its row said.

IVE = "Inventory Valuation Event"
SR_FUTURE = "SR - Future"
EPS = 1e-6
# a reversing row's link to the row it undoes, when the Cancellation is the
# native return of its original (core's return links); a Cancellation of a
# return (DR-72) is the return's copy, whose links name the grand-original
ROW_LINKS = ("purchase_receipt_item", "dn_detail", "delivery_note_item", "purchase_invoice_item",
	"sales_invoice_item")
# the quantity fields a further Cancellation's row is cut down by, each kept
# in proportion
QTY_FIELDS = ("qty", "transfer_qty", "stock_qty", "received_qty", "received_stock_qty", "rejected_qty")
# What puts a Cancellation's row where its original row sits, on all six
# quantity doctypes and on every row, stock or not: the item and its unit, its
# warehouses, its account, its cost centre and project, and every accounting
# dimension the row carries (`_row_place`; project_accounting's project and WBS
# are two). Each is compared as the row holds it, and the row's attribution as
# core posts it besides (the row's value, else the header's, else the
# company's cost centre). A row off its original's place would post the
# reversal there and leave the pair apart: an invoice's -100.00 on one cost
# centre and its +100.00 on another, a receipt's 3 taken out of a warehouse
# they never entered. The platform's Additional Costs share and
# project_accounting's reversal lines and routing read the original's row by
# its idx, so the row there must be this row.
ROW_PLACE = ("item_code", "uom", "conversion_factor", "s_warehouse", "t_warehouse", "warehouse", "from_warehouse",
	"target_warehouse", "rejected_warehouse", "expense_account", "income_account", "cost_center", "project")
# ...and the header's fields that a posting is made from, on each doctype: the
# project and every accounting dimension (core's get_gl_dict and the stock GL
# take them from the header where a row has none, and so does the kernels'
# attribution), the cost centre (an invoice's party, tax and rounding legs, a
# subcontracting receipt's legs, the kernels' attribution where a row has
# none) and, where raw materials are consumed from it, the supplier's
# warehouse (`supplied_items`). The set warehouses, a header's rejected
# warehouse and a Stock Entry's default warehouses are not held: core only
# fills an empty row warehouse from them, and every row's warehouses are held.
HEADER_PLACE = ("project", "cost_center")
# ...and, on a sales or purchase invoice, whether it moves stock (Update
# Stock): core posts the invoice's stock ledger and its stock legs from it. A
# sales invoice's Cancellation with it switched off took the money back and
# left the stock out, the pair leaving the stock account and the cost of goods
# sold standing; so the Cancellation carries its original's.
MOVES_STOCK = "update_stock"
# A document taken back whole (every doctype but a Stock Entry) is its
# original's mirror at its figures too, on every row - a row without an item
# and a service row included - and in its totals and its taxes: a credit note
# made by core's return maker, its rates halved and the pair set, would
# otherwise post -30.00 as "the Cancellation" of a 60.00 invoice. Quantities
# and amounts carry the return's sign (RETURN_MIRRORED: the opposite of the
# original's); rates the same sign.
ROW_FIGURES = ("qty", "stock_qty", "received_qty", "rejected_qty", "amount", "base_amount", "net_amount",
	"base_net_amount")
ROW_RATES = ("rate", "base_rate", "net_rate", "base_net_rate")
HEADER_FIGURES = ("total", "base_total", "net_total", "base_net_total", "discount_amount", "base_discount_amount",
	"total_taxes_and_charges", "base_total_taxes_and_charges", "grand_total", "base_grand_total")
TAX_PLACE = ("charge_type", "account_head", "cost_center", "rate", "row_id", "category", "add_deduct_tax",
	"included_in_print_rate")
TAX_FIGURES = ("tax_amount", "base_tax_amount")
def _for_a_part(doctype):
	"""How a part of each document is taken back instead (each phrase a
	literal, for the translations)."""
	if doctype == "Purchase Receipt":
		return _("make a Purchase Return of it")
	if doctype == "Delivery Note":
		return _("make a Sales Return of it")
	if doctype == "Purchase Invoice":
		return _("make a Debit Note of it")
	if doctype == "Sales Invoice":
		return _("make a Credit Note of it")
	return _("make a return of it")


def _cancellations(doctype, name, include_drafts=False, exclude=None):
	"""The Cancellation documents standing against `name`, oldest first."""
	filters = {"cancellation_against": name, "is_cancellation": 1, "docstatus": ("<", 2) if include_drafts else 1}
	if exclude:
		filters["name"] = ("!=", exclude)
	return frappe.get_all(doctype, filters=filters, fields=["name", "docstatus"], order_by="creation asc")


def _n(x):
	"""A quantity as people write it: 4, 0.5, 1,250."""
	return f"{flt(x, 6):,.6f}".rstrip("0").rstrip(".")


def stock_qty(row):
	"""A row's quantity in the stock unit, unsigned."""
	if row.doctype == "Stock Entry Detail":
		q = flt(row.get("transfer_qty")) or flt(row.get("qty")) * flt(row.get("conversion_factor") or 1)
	else:
		q = flt(row.get("stock_qty")) or flt(row.get("qty")) * flt(row.get("conversion_factor") or 1)
	return abs(flt(q, 6))


def takes_part(doctype, original):
	"""May `original` be taken back in part? A Stock Entry (one of a Work
	Order is taken back whole by the platform, `require_whole`)."""
	return doctype in PARTIAL_DOCTYPES


# ------------------------------------------------------------- the ledger
def ledger(doctype, original, exclude=None):
	"""What of the original's valuation events has been taken back, read once:
	frappe._dict(events=[...], taken={event: frappe._dict(share, mirrored)},
	reversed_by={event: [documents]}). Four queries for any document.

	`mirrored`: the share the event's exact reversals carry (`reversal_of`);
	`share` adds what came back as SR - Future (DR-74, an issue taken back in
	a later period, linked by reference, less what of it was reversed in turn)
	and, where reversals carried more of the event's value than of its
	quantity, the value's share. A value-only event is taken whole by any
	reversal. `exclude`: a document whose own reversals are left out."""
	events = frappe.get_all(IVE, filters={"source_doctype": doctype, "source_docname": original, "is_cancelled": 0,
		"reversal_of": ("is", "not set")}, fields=["name", "qty_basis", "value_delta", "source_detail_name", "item_code"])
	names = [e.name for e in events]
	keep = lambda rows: [r for r in rows if not exclude or r.source_docname != exclude]
	mirrors = keep(frappe.get_all(IVE, filters={"reversal_of": ("in", names), "is_cancelled": 0},
		fields=["reversal_of", "qty_basis", "value_delta", "source_docname"])) if names else []
	returns = keep(frappe.get_all(IVE, filters={"reference_receipt_event": ("in", names), "std_trans": SR_FUTURE,
		"is_cancelled": 0}, fields=["name", "reference_receipt_event", "qty_basis", "source_docname"])) if names else []
	undone = keep(frappe.get_all(IVE, filters={"reversal_of": ("in", [r.name for r in returns]), "is_cancelled": 0},
		fields=["reversal_of", "qty_basis", "source_docname"])) if returns else []
	by = {}
	for m in mirrors:
		by.setdefault(m.reversal_of, []).append(m)
	back = {}
	for r in returns:
		standing = flt(r.qty_basis) - sum(flt(u.qty_basis) for u in undone if u.reversal_of == r.name)
		back[r.reference_receipt_event] = back.get(r.reference_receipt_event, 0.0) + max(standing, 0.0)
	taken = {}
	for e in events:
		ms = by.get(e.name, [])
		q = flt(e.qty_basis)
		if q <= 0:
			taken[e.name] = frappe._dict(share=1.0 if ms else 0.0, mirrored=1.0 if ms else 0.0, mirrored_qty=0.0)
			continue
		# the quantity, not its share: a part's amounts are rounded at
		# (taken + this) / qty and at taken / qty, and the next part must meet
		# the same figures to the last digit to add up (`mirrored_qty`)
		mirrored_qty = flt(sum(flt(m.qty_basis) for m in ms), 6)
		mirrored = mirrored_qty / q
		share = mirrored + back.get(e.name, 0.0) / q
		value = flt(e.value_delta)
		if ms and abs(value) >= 0.01:
			by_value = -sum(flt(m.value_delta) for m in ms) / value
			# each mirror's value is rounded to the cent: only an excess beyond
			# that rounding says the value went back ahead of the quantity
			if (by_value - mirrored) * abs(value) > 0.01 * len(ms):
				share = max(share, by_value + back.get(e.name, 0.0) / q)
		taken[e.name] = frappe._dict(share=min(share, 1.0), mirrored=min(mirrored, 1.0), mirrored_qty=mirrored_qty)
	return frappe._dict(events=events, taken=taken,
		reversed_by={k: [m.source_docname for m in v] for k, v in by.items()})


def row_left(doctype, original, row, led, doc_taken=None):
	"""What of the original's `row` is still unreversed, in the stock unit:
	frappe._dict(qty, left, taken). A row the kernels posted answers from its
	events of its own item - the least left of them, a transfer's two legs. A
	row they did not post (an item core values; a product bundle's row, whose
	parts post) answers from the rows of the submitted Cancellations
	(`doc_taken`, from `_taken_by_rows`)."""
	events = [e for e in led.events if e.source_detail_name == row.name and e.item_code == row.item_code
		and flt(e.qty_basis) > 0]
	if events:
		qty = max(flt(e.qty_basis) for e in events)
		left = min(flt(e.qty_basis) * (1 - led.taken[e.name].share) for e in events)
	else:
		qty = stock_qty(row)
		left = qty - (doc_taken or {}).get(row.name, 0.0)
	left = max(flt(left, 6), 0.0)
	return frappe._dict(qty=qty, left=left if left > EPS else 0.0, taken=flt(qty - max(left, 0.0), 6))


def _taken_by_rows(doctype, original, exclude=None):
	"""{original row: quantity} the rows of the submitted Cancellations take
	back - for rows no kernel posted, which have no events to read."""
	taken = {}
	for c in _cancellations(doctype, original.name, exclude=exclude):
		for row, theirs in original_rows(frappe.get_doc(doctype, c.name), original):
			if theirs is not None:
				taken[theirs.name] = taken.get(theirs.name, 0.0) + stock_qty(row)
	return taken


# ------------------------------------------------------------ the pairing
def original_rows(cancellation, original=None):
	"""[(row of `cancellation`, the original's row it takes back, or None)].

	By a link where the row has one: a native return's row names the row it
	returns; a Cancellation of a return names the grand-original's row, as
	the return's own rows do. A copy (a Stock Entry's Cancellation) has no
	link: its row is the original's row at the same idx - the rule the
	platform's Additional Costs share and project_accounting's reversal lines
	read by - and the quantity check refuses a row that is not that row.
	Every row pairs, one without an item too (an invoice's service line typed
	without one): where it sits is held as well."""
	original = original or frappe.get_doc(cancellation.doctype, cancellation.cancellation_against)
	theirs = list(original.get("items") or [])
	by_name = {r.name: r for r in theirs}
	by_idx = {r.idx: r for r in theirs}
	return [(row, _linked(row, by_name, theirs) or by_idx.get(row.idx)) for row in cancellation.get("items") or []]


def _linked(row, by_name, theirs):
	for link in ROW_LINKS:
		if row.get(link) and row.get(link) in by_name:
			return by_name[row.get(link)]
	for link in ROW_LINKS:
		if row.get(link):
			same = [r for r in theirs if r.get(link) == row.get(link) and r.item_code == row.item_code]
			if same:
				return next((r for r in same if r.idx == row.idx), same[0])
	return None


def original_row_of(cancellation, detail):
	"""The name of the original's row the Cancellation's row `detail` takes
	back, or None (the kernels ask; read once per posting)."""
	if not cancellation.get("cancellation_against") or not frappe.db.exists(
			cancellation.doctype, cancellation.cancellation_against):
		return None
	key = tuple((r.name, r.idx) for r in cancellation.get("items") or [])
	cached = cancellation.flags.get("original_rows")
	if not cached or cached[0] != key:
		cached = (key, {row.name: (theirs.name if theirs is not None else None)
			for row, theirs in original_rows(cancellation)})
		cancellation.flags.original_rows = cached
	return cached[1].get(detail)


# --------------------------------------------- the kernels' running state
def taken_state(cancellation):
	"""The original's ledger for the Cancellation being posted, read once
	with its own reversals left out and moved on as it posts (note_taken):
	one read of the original's events per document, whatever its rows."""
	state = cancellation.flags.get("taken_state")
	if state is None:
		led = ledger(cancellation.doctype, cancellation.cancellation_against, exclude=cancellation.name)
		state = cancellation.flags.taken_state = frappe._dict(taken=led.taken, reversed_by=led.reversed_by,
			drawn=set())
	return state


def taken_of(cancellation, event):
	"""frappe._dict(share, mirrored, mirrored_qty) of an original event, this
	document's parts posted so far included."""
	t = taken_state(cancellation).taken.get(event)
	return frappe._dict(t) if t else frappe._dict(share=0.0, mirrored=0.0, mirrored_qty=0.0)


def note_taken(cancellation, event, qty, of, mirrored=True):
	"""This document has taken back `qty` of `event`'s `of` (an exact
	reversal, or an SR - Future when not `mirrored`); `of` 0: a value-only
	event, taken whole."""
	state = taken_state(cancellation)
	t = state.taken.setdefault(event, frappe._dict(share=0.0, mirrored=0.0, mirrored_qty=0.0))
	if not of:
		t.share = t.mirrored = 1.0
	else:
		t.share = min(t.share + qty / of, 1.0)
		if mirrored:
			t.mirrored_qty = flt(t.mirrored_qty + qty, 6)
			t.mirrored = min(t.mirrored_qty / of, 1.0)
	state.drawn.add(event)


# ------------------------------------------------------------ the checks
def validate_cancellation_quantities(doc, method=None):
	"""validate: what a Cancellation's rows may take back, refused at save,
	before anything posts, for both methods.

	- The document is its original taken back as it was posted
	  (`refuse_unlike_original`, held at before_save and before_submit by
	  `validate_cancellation_mirror`): its header (an invoice's Update
	  Stock among it), and each row - stock or not,
	  with an item or without - where its original row sits (ROW_PLACE:
	  item, unit, warehouses, account, cost centre, project, every
	  accounting dimension; and the row's attribution as core posts it);
	  and, for every document but a Stock Entry, each row's quantity, rate
	  and amount, the totals and the taxes. Rows pair as `original_rows`
	  pairs them: a return's by their link, a copy's by idx.
	- A row takes back at most what of its original row is still unreversed
	  (W11 F3: an issue of 4 whose Cancellation row was edited to 6 put 6
	  back, 2 of them from nothing, and credited the issue's account 60 for a
	  charge of 40).
	- Every document but a Stock Entry of no Work Order is taken back whole:
	  each row of the original, all that is left of it.
	- A row received with a rejected quantity is not taken back (it posted
	  two events of one row; D-125's open item): it is returned instead.
	A validate row, after the platform's pair guard (the "*" before_validate
	row `refuse_not_a_mirror`, feature cancellation_pair_guard): a document
	carrying the pair, or half of it, that is not its original's
	Cancellation - a new receipt of +3 naming a receipt of 3, which would
	post that receipt's mirror - has been refused there, in the words this
	module used to refuse it in; so a document carrying the pair here is a
	mirror (`is_cancellation`)."""
	if doc.doctype not in QUANTITY_DOCTYPES or not is_cancellation(doc):
		return
	original = frappe.get_doc(doc.doctype, doc.cancellation_against)
	pairs = original_rows(doc, original)
	for row, theirs in pairs:
		if theirs is not None and flt(theirs.get("rejected_qty")) and stock_qty(row):
			frappe.throw(
				_("Row {0} of {1} was received with {2} rejected into {3}. A receipt with a rejected quantity cannot "
					"be taken back by a Cancellation in this release: return the goods to the supplier instead.").format(
					theirs.idx, original.name, _n(theirs.rejected_qty), theirs.get("rejected_warehouse") or ""),
				title=_("Rejected Quantity"),
			)
	wanted = {}
	for row, theirs in pairs:
		if theirs is None or not stock_qty(row):
			continue
		w = wanted.setdefault(theirs.name, frappe._dict(theirs=theirs, qty=0.0, rows=[]))
		w.qty += stock_qty(row)
		w.rows.append(row)
	led = ledger(doc.doctype, original.name, exclude=doc.name)
	doc_taken = None
	part = takes_part(doc.doctype, original)
	for theirs in original.get("items") or []:
		if not theirs.get("item_code"):
			continue
		if doc_taken is None and not any(e.source_detail_name == theirs.name for e in led.events):
			doc_taken = _taken_by_rows(doc.doctype, original, exclude=doc.name)
		state = row_left(doc.doctype, original.name, theirs, led, doc_taken)
		w = wanted.get(theirs.name) or frappe._dict(theirs=theirs, qty=0.0, rows=[])
		if flt(w.qty - state.left, 6) > 0:
			_refuse_more_than_left(doc, original, w, state)
		if not part and flt(state.left - w.qty, 6) > 0:
			_refuse_part(doc, original, w, state)
	# that it is its original taken back as it was posted is held after
	# every app's validate (validate_cancellation_mirror), and so after the
	# quantity rule, whose words say how a part is taken back


def validate_cancellation_mirror(doc, method=None):
	"""before_save and before_submit of the six quantity doctypes: a
	Cancellation is its original taken back as it was posted
	(`refuse_unlike_original`: the header, Update Stock, every row's place,
	and for a document taken back whole its figures, totals and taxes).

	Not a validate row: frappe runs the controller's validate and every
	app's validate rows, then before_save on a save or before_submit on a
	submit (an insert sent submitted included; document.py
	run_before_save_methods), so this reads the document as it will post,
	after every later validate row has done its part. Core recomputes a
	withholding row on the return its maker builds, and
	treasury_management's validate takes a payment-mode one off the note
	again; held at validate, this app's rows ran between the two and refused
	the real Cancellation of such an invoice. With flags.ignore_validate
	frappe skips validate, before_save and before_submit alike, as it skipped
	this check when it was a validate row; the platform's pair guard still
	runs there (before_validate), so what passes there is a mirror."""
	if doc.doctype not in QUANTITY_DOCTYPES or not is_cancellation(doc):
		return
	original = frappe.get_doc(doc.doctype, doc.cancellation_against)
	refuse_unlike_original(doc, original, original_rows(doc, original))


def _row_place(row):
	"""The fields of `row` that place it (ROW_PLACE and the accounting
	dimensions its doctype carries)."""
	from qcs_platform.ledger import attribution as attr

	return [f for f in (*ROW_PLACE, *attr.dimension_fields(row.doctype)) if row.meta.has_field(f)]


def _header_place(doc):
	from qcs_platform.ledger import attribution as attr

	held = [*HEADER_PLACE, *attr.dimension_fields(doc.doctype)]
	if doc.get("supplied_items"):
		# a subcontracting receipt's raw materials (or a receipt's or invoice's
		# under the old subcontracting flow) are consumed from it
		held.append("supplier_warehouse")
	return [f for f in held if doc.meta.has_field(f)]


def _differs(fieldname, mine, its):
	if fieldname == "conversion_factor":
		return flt(mine) != flt(its)
	return (mine or None) != (its or None)


def refuse_unlike_original(doc, original, pairs):
	"""A Cancellation takes its original back as it was posted: its header
	where the original's sits and, on an invoice, moving stock as the
	original did (MOVES_STOCK), every row where its original row sits
	(ROW_PLACE, and the row's attribution as core posts it), and - for a
	document taken back whole - every row's quantity, rate and amount, the
	totals and each taxes row (ROW_FIGURES, ROW_RATES, HEADER_FIGURES, the
	TAX_ fields), the return's sign aside. One refusal names every field that
	differs, by its label."""
	from qcs_platform.ledger import attribution as attr

	whole = doc.doctype not in PARTIAL_DOCTYPES
	sign = -1 if doc.doctype in RETURN_MIRRORED else 1
	unlike = []
	moved = [_label(doc, f) for f in _header_place(doc) if _differs(f, doc.get(f), original.get(f))]
	if moved:
		unlike.append(_("the document is not where {0} was posted ({1})").format(original.name, ", ".join(moved)))
	if doc.meta.has_field(MOVES_STOCK) and cint(doc.get(MOVES_STOCK)) != cint(original.get(MOVES_STOCK)):
		unlike.append(_("the document does not move stock as {0} did ({1})").format(original.name,
			_label(doc, MOVES_STOCK)))
	if whole:
		moved = [_label(doc, f) for f in HEADER_FIGURES if doc.meta.has_field(f)
			and _figure_differs(doc, f, doc.get(f), sign * flt(original.get(f)))]
		if moved:
			unlike.append(_("the document's figures are not {0}'s ({1})").format(original.name, ", ".join(moved)))
		if doc.meta.has_field("taxes"):
			unlike += _taxes_unlike(doc, original, sign)
	for row, theirs in pairs:
		if theirs is None:
			unlike.append(_("row {0} is no row of {1}").format(row.idx, original.name))
			continue
		moved = [_label(row, f) for f in _row_place(row) if _differs(f, row.get(f), theirs.get(f))]
		mine, its = attr.row_attribution(doc, row), attr.row_attribution(original, theirs)
		moved += [_label(row, f) for f in attr.attribution_fields() if f != "voucher_detail_no" and mine.get(f) != its.get(f)]
		if whole:
			moved += [_label(row, f) for f in ROW_FIGURES if row.meta.has_field(f)
				and _figure_differs(row, f, row.get(f), sign * flt(theirs.get(f)))]
			moved += [_label(row, f) for f in ROW_RATES if row.meta.has_field(f)
				and _figure_differs(row, f, row.get(f), theirs.get(f))]
		if moved:
			unlike.append(_("row {0} is not row {1} of {2} ({3})").format(row.idx, theirs.idx, original.name,
				", ".join(dict.fromkeys(moved))))
	if unlike:
		frappe.throw(
			_("This Cancellation is not {0} taken back as it was posted: {1}. A Cancellation takes its document back "
				"whole, each row in its own place and at its own quantity, rate and amount; only a Stock Entry's row "
				"may take back less. Make it with Create Cancellation on {0} and change only its posting date.").format(
				original.name, "; ".join(unlike)),
			title=_("Not the Original's Mirror"),
		)


def _taxes_unlike(doc, original, sign):
	from qcs_platform.ledger import attribution as attr

	mine, theirs = doc.get("taxes") or [], original.get("taxes") or []
	table = _(doc.meta.get_label("taxes"))
	if len(mine) != len(theirs):
		return [_("{0} has {1} rows where {2} has {3}").format(table, len(mine), original.name, len(theirs))]
	out = []
	for row, their in zip(mine, theirs):
		place = [f for f in (*TAX_PLACE, *attr.dimension_fields(row.doctype)) if row.meta.has_field(f)]
		moved = [_label(row, f) for f in place if _differs(f, row.get(f), their.get(f))]
		moved += [_label(row, f) for f in TAX_FIGURES if row.meta.has_field(f)
			and _figure_differs(row, f, row.get(f), sign * flt(their.get(f)))]
		if moved:
			out.append(_("{0} row {1} is not row {2} of {3} ({4})").format(table, row.idx, their.idx, original.name,
				", ".join(moved)))
	return out


def _figure_differs(doc, fieldname, mine, its):
	places = doc.precision(fieldname) if doc.meta.get_field(fieldname) else None
	places = 6 if places in (None, "") else int(places)
	return flt(mine, places) != flt(its, places)


def place_as_original(cancellation, original):
	"""Put a Cancellation built as core's return back where its original was
	posted: core's return maker puts a returned delivery or sales row into
	the company's return warehouse, where one is set, and does not copy a
	delivery row's cost centre (no_copy). A Cancellation is its original's
	mirror, so each place field of the header and of every row is the
	original's. (The header's set warehouse it leaves as core's maker set it:
	nothing posts from it.)"""
	for f in _header_place(cancellation):
		cancellation.set(f, original.get(f))
	for row, theirs in original_rows(cancellation, original):
		if theirs is not None:
			for f in _row_place(row):
				row.set(f, theirs.get(f))


# A Landed Cost Voucher's or an Item Cost Adjustment's Cancellation posts the
# mirror of its original's valuation events whatever its own rows say
# (landed_cost.reverse_cost_events): it is its original's exact copy - the
# receipts, the items, the charges and the amounts, row for row - or it is
# refused at save. None: the header's fields.
COPY_FIELDS = {
	"Landed Cost Voucher": {
		None: ("company", "distribute_charges_based_on", "total_taxes_and_charges", "total_vendor_invoices_cost"),
		"purchase_receipts": ("receipt_document_type", "receipt_document"),
		"items": ("item_code", "receipt_document_type", "receipt_document", "purchase_receipt_item", "stock_entry_item",
			"qty", "amount", "applicable_charges", "cost_center"),
		"taxes": ("expense_account", "amount", "base_amount", "exchange_rate"),
		"vendor_invoices": ("vendor_invoice", "amount"),
	},
	"Item Cost Adjustment": {
		None: ("company", "total_amount"),
		"items": ("handover_key", "item_code", "warehouse", "bucket", "amount", "allocation_account", "cost_center",
			"basis_qty"),
	},
}
NUMBERS = ("Currency", "Float", "Int", "Percent")


def validate_cancellation_copy(doc, method=None):
	"""validate of a Landed Cost Voucher (doc_events) and of an Item Cost
	Adjustment (its controller): a Cancellation of either is its original's
	exact copy (COPY_FIELDS), refused at save where any of it differs. Both
	run after the platform's pair guard (a "*" before_validate row): a
	document carrying the pair here is a mirror."""
	if doc.doctype not in COPY_FIELDS or not is_cancellation(doc):
		return
	original = frappe.get_doc(doc.doctype, doc.cancellation_against)
	from qcs_platform.ledger import attribution as attr

	moved = []
	for table, fields in COPY_FIELDS[doc.doctype].items():
		if table is None:
			head = [_label(doc, f) for f in fields if doc.meta.has_field(f) and _not_equal(doc, f, doc.get(f), original.get(f))]
			moved += [", ".join(head)] if head else []
			continue
		if not doc.meta.has_field(table):
			continue
		mine, theirs = doc.get(table) or [], original.get(table) or []
		label = _(doc.meta.get_label(table))
		if len(mine) != len(theirs):
			moved.append(_("{0}: {1} rows where it has {2}").format(label, len(mine), len(theirs)))
			continue
		for row, their in zip(mine, theirs):
			held = [f for f in (*fields, *attr.dimension_fields(row.doctype)) if row.meta.has_field(f)]
			fields_moved = [_label(row, f) for f in held if _not_equal(row, f, row.get(f), their.get(f))]
			if fields_moved:
				moved.append(_("{0} row {1}: {2}").format(label, row.idx, ", ".join(fields_moved)))
	if moved:
		frappe.throw(
			_("This Cancellation is not a copy of {0} ({1}). A {2}'s Cancellation takes back exactly what {0} posted: "
				"make it with Create Cancellation on {0}, and change only its posting date.").format(
				original.name, "; ".join(moved), _(doc.doctype)),
			title=_("Not the Original's Copy"),
		)


def _not_equal(doc, fieldname, mine, its):
	df = doc.meta.get_field(fieldname)
	if df and df.fieldtype in NUMBERS:
		return flt(mine, 6) != flt(its, 6)
	return (mine or None) != (its or None)


def _label(row, fieldname):
	"""What the form calls a field of the row: its label, an accounting
	dimension's own label where the row has no such field."""
	if row.meta.has_field(fieldname):
		return _(row.meta.get_label(fieldname))
	label = frappe.db.get_value("Accounting Dimension", {"fieldname": fieldname}, "label")
	return _(label) if label else _(fieldname.replace("_", " ").title())


def _refuse_more_than_left(doc, original, w, state):
	by = [c.name for c in _cancellations(doc.doctype, original.name, exclude=doc.name)]
	uom = w.theirs.get("stock_uom") or ""
	earlier = _(" ({0} already taken back by {1})").format(
		frappe.bold(_n(state.taken)), ", ".join(by)) if state.taken and by else ""
	frappe.throw(
		_("Row {0} of this Cancellation takes back {1} {2} of {3}, but row {4} of {5} has {6} of its {7} {2} left "
			"to take back{8}. A Cancellation takes back at most what is left of the row it cancels: set the row to "
			"{9} or less.").format(
			", ".join(str(r.idx) for r in w.rows), frappe.bold(_n(w.qty)), uom, w.theirs.item_code, w.theirs.idx,
			original.name, frappe.bold(_n(state.left)), _n(state.qty), earlier, _n(state.left)),
		title=_("More Than the Original"),
	)


def _refuse_part(doc, original, w, state):
	uom = w.theirs.get("stock_uom") or ""
	if original.get("is_return"):
		why = _("a return is taken back whole or not at all")
		how = _("enter a new {0} for what goes the other way again").format(_(doc.doctype))
	else:
		why = _("a {0} is taken back whole or not at all").format(_(doc.doctype))
		how = _for_a_part(doc.doctype)
	frappe.throw(
		_("Row {0} of {1} has {2} {3} of {4} to take back and this Cancellation takes back {5}: {6}. A "
			"Cancellation is the exact mirror of its document; to take back a part, {7}.").format(
			w.theirs.idx, original.name, frappe.bold(_n(state.left)), uom, w.theirs.item_code,
			frappe.bold(_n(w.qty)), why, how),
		title=_("Take It Back Whole"),
	)


def can_take_back(doctype, name):
	"""Can a Cancellation of `name` be made now? None stands (a draft
	included), or, for a Stock Entry taken back in part, something of it is
	left (the platform's Create Cancellation offer asks)."""
	earlier = _cancellations(doctype, name, include_drafts=True)
	if not earlier:
		return True
	if any(c.docstatus == 0 for c in earlier) or doctype not in PARTIAL_DOCTYPES:
		return False
	original = frappe.get_doc(doctype, name)
	if not takes_part(doctype, original):
		return False
	led = ledger(doctype, name)
	doc_taken = None
	for r in original.get("items") or []:
		if not r.get("item_code"):
			continue
		if doc_taken is None and not any(e.source_detail_name == r.name for e in led.events):
			doc_taken = _taken_by_rows(doctype, original)
		if row_left(doctype, name, r, led, doc_taken).left:
			return True
	return False


def _trim_to_what_is_left(cancellation, original, earlier):
	"""A further Cancellation of a Stock Entry is built from the original's
	rows and what is left of each: the copy's rows are the original's, in its
	order and with its idx; a row with nothing left goes, a row taken back in
	part keeps the rest. Refused when nothing is left at all."""
	if not takes_part(original.doctype, original):
		keep = []
	else:
		led = ledger(original.doctype, original.name)
		doc_taken = None
		keep = []
		for row, theirs in zip(cancellation.get("items") or [], original.get("items") or []):
			if not theirs.get("item_code"):
				continue
			if doc_taken is None and not any(e.source_detail_name == theirs.name for e in led.events):
				doc_taken = _taken_by_rows(original.doctype, original)
			left = row_left(original.doctype, original.name, theirs, led, doc_taken).left
			want = stock_qty(theirs)
			if not left:
				continue
			if want and flt(want - left, 6) > 0:
				factor = left / want
				for f in QTY_FIELDS:
					if row.meta.has_field(f) and flt(row.get(f)):
						row.set(f, flt(flt(row.get(f)) * factor, row.precision(f) or 6))
			row.idx = theirs.idx
			keep.append(row)
	if not keep:
		frappe.throw(
			_("Everything of {0} has been taken back by {1}: there is nothing left to cancel.").format(
				original.name, ", ".join(earlier)),
			title=_("Double Reversal Blocked"),
		)
	cancellation.set("items", keep)
