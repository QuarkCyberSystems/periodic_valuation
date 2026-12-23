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
from frappe.utils import flt, nowdate

from qcs_platform.core.reversal import reversed_ones

# built as the native return: negative quantities and totals (STD-014)
RETURN_SHAPED = ("Purchase Invoice", "Sales Invoice", "Purchase Receipt", "Delivery Note")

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
# ...and those whose original may be taken back by more than one
# Cancellation, each taking part of what is left (D-123 amendment)
PARTIAL_DOCTYPES = ("Stock Entry", "Purchase Receipt", "Delivery Note")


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
	if original.get("is_cancellation"):
		frappe.throw(_("{0} is itself a Cancellation document.").format(name))
	# one Cancellation at a time; after one that took back part of a receipt,
	# a delivery or a stock entry, another may take back what is left (D-123
	# amendment: an entry of no order can still be cancelled in part)
	earlier = _cancellations(doctype, name, include_drafts=True)
	if any(c.docstatus == 0 for c in earlier) or (earlier and doctype not in PARTIAL_DOCTYPES):
		frappe.throw(
			_("A Cancellation document already exists for {0}.").format(name),
			title=_("Double Reversal Blocked"),
		)

	_block_if_has_dependents(doctype, name, original)

	if doctype in RETURN_SHAPED and original.get("is_return"):
		# ERPNext has no return of a return: the un-return is the return's
		# copy with the signs reversed (DR-72, below)
		cancellation = _un_return(original)
	elif doctype in RETURN_SHAPED:
		# A PI/SI reversal is a debit/credit note: this reverses the party
		# accounting (creditor/debtor, SRBNB/GRIR) and nets the receipt's
		# billing status natively, so the receipt returns to 'To Bill' and can
		# be re-invoiced (WA-0003-01 item 10). A positive copy would instead
		# re-post the party GL and over-bill the receipt. The valuation-side
		# events are still reversed by on_purchase_invoice_submit's
		# is_cancellation branch.
		from erpnext.controllers.sales_and_purchase_return import make_return_doc

		cancellation = make_return_doc(doctype, name)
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
	posts on."""
	if not doc.get("is_cancellation") or not doc.get("cancellation_against"):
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
# A Cancellation is an editable copy of its original (or the original's
# return). A row may take back at most what of its original row is still
# unreversed - and what is unreversed is read from the valuation events the
# earlier Cancellations actually posted, never from their rows: a
# Cancellation whose row says less than it reversed has taken back what it
# reversed (UAT MAT-STE-2026-00023: its row reads 300 of an issue of 500 and
# it reversed the whole 5,000; a standard cost Cancellation before
# fix/cancellation-quantities reversed the whole issue whatever its row said).

IVE = "Inventory Valuation Event"
SR_FUTURE = "SR - Future"
EPS = 1e-6
# a reversing row's link to the row it undoes, when the Cancellation is the
# native return of its original (core's return links); a Cancellation of a
# return (DR-72) is the return's copy, whose links name the grand-original
ROW_LINKS = ("purchase_receipt_item", "dn_detail", "delivery_note_item", "purchase_invoice_item",
	"sales_invoice_item")
# the quantity fields a Cancellation row is cut down by, each kept in
# proportion (a return carries them negative, a copy positive)
QTY_FIELDS = ("qty", "transfer_qty", "stock_qty", "received_qty", "received_stock_qty", "rejected_qty")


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


def event_taken(event, exclude=None):
	"""How much of valuation event `event` (a movement of an original
	document) has been taken back, as a share of its quantity:
	frappe._dict(share=..., mirrored=...).

	`mirrored` is the share its exact reversals carry (the kernels' mirrors,
	`reversal_of`); `share` adds what came back as SR - Future (DR-74: a
	standard cost issue taken back in a later period, linked by reference,
	less what of it was reversed in turn) and, when a reversal carried more
	of the event's value than of its quantity - a Cancellation whose value
	was reversed in full while its quantity says part - takes the value's
	share. `exclude`: a document whose own reversals are left out."""
	q = flt(event.get("qty_basis"))
	if q <= 0:
		return frappe._dict(share=0.0, mirrored=0.0)
	mirrors = [m for m in frappe.get_all(IVE, filters={"reversal_of": event.name, "is_cancelled": 0},
		fields=["qty_basis", "value_delta", "source_docname"]) if not exclude or m.source_docname != exclude]
	returned = 0.0
	for sr in frappe.get_all(IVE, filters={"reference_receipt_event": event.name, "std_trans": SR_FUTURE,
			"is_cancelled": 0}, fields=["name", "qty_basis", "source_docname"]):
		if exclude and sr.source_docname == exclude:
			continue
		undone = sum(flt(m.qty_basis) for m in frappe.get_all(IVE, filters={"reversal_of": sr.name,
			"is_cancelled": 0}, fields=["qty_basis", "source_docname"]) if not exclude or m.source_docname != exclude)
		returned += max(flt(sr.qty_basis) - undone, 0.0)
	mirrored = sum(flt(m.qty_basis) for m in mirrors) / q
	share = mirrored + returned / q
	value = flt(event.get("value_delta"))
	if mirrors and abs(value) >= 0.01:
		by_value = -sum(flt(m.value_delta) for m in mirrors) / value
		# each mirror's value is rounded to the cent: only an excess beyond
		# that rounding says the value went back ahead of the quantity
		if (by_value - mirrored) * abs(value) > 0.01 * len(mirrors):
			share = max(share, by_value + returned / q)
	return frappe._dict(share=min(flt(share, 9), 1.0), mirrored=min(flt(mirrored, 9), 1.0))


def _row_events(doctype, original, row):
	"""The movement events the original's row posted of its own item (two
	for a transfer; none for a product bundle's row, whose parts post)."""
	return frappe.get_all(IVE, filters={"source_doctype": doctype, "source_docname": original,
		"source_detail_name": row.name, "item_code": row.item_code, "is_cancelled": 0, "qty_basis": (">", 0),
		"reversal_of": ("is", "not set")}, fields=["name", "qty_basis", "value_delta"])


def row_left(doctype, original, row, exclude=None, _doc_taken=None):
	"""What of the original's `row` is still unreversed:
	frappe._dict(qty=..., left=..., taken=...), in the stock unit.

	A row the valuation kernels posted answers from its events, the least
	left of them (a transfer's two legs). A row they did not post (an item
	core values, on the same document; a product bundle's row, whose parts
	post) answers from the rows of the submitted Cancellations that take it
	back."""
	events = _row_events(doctype, original, row)
	if events:
		qty = max(flt(e.qty_basis) for e in events)
		left = min(flt(e.qty_basis) * (1 - event_taken(e, exclude).share) for e in events)
	else:
		qty = stock_qty(row)
		taken = (_doc_taken if _doc_taken is not None else _taken_by_rows(doctype, original, exclude)).get(row.name, 0.0)
		left = qty - taken
	left = max(flt(left, 6), 0.0)
	return frappe._dict(qty=qty, left=left if left > EPS else 0.0, taken=flt(qty - left, 6))


def _taken_by_rows(doctype, original, exclude=None):
	"""{original row: quantity} the rows of the submitted Cancellations take
	back - for the rows no kernel posted, which have no events to read."""
	taken = {}
	doc = frappe.get_doc(doctype, original)
	for c in _cancellations(doctype, original, exclude=exclude):
		for row, theirs in original_rows(frappe.get_doc(doctype, c.name), doc, _rows_only=True):
			if theirs is not None:
				taken[theirs.name] = taken.get(theirs.name, 0.0) + stock_qty(row)
	return taken


def original_rows(cancellation, original=None, _rows_only=False):
	"""[(row of `cancellation`, the original's row it takes back, or None)].

	By a link where the row has one: a native return's row names the row it
	returns; a Cancellation of a return names the grand-original's row, as
	the return's own rows do. A copy has no link: its row pairs with the
	original's row of the same item in the same place (warehouses), the one
	whose remaining quantity is what the row takes back first, then the one
	at the same position, then one that still holds the quantity. One
	answer for the quantity check (validate) and both kernels, so the row
	that is checked is the row that posts. `_rows_only`: rank by the
	original rows' own quantities, for a Cancellation already submitted."""
	original = original or frappe.get_doc(cancellation.doctype, cancellation.cancellation_against)
	theirs = [r for r in original.get("items") or [] if r.get("item_code")]
	by_name = {r.name: r for r in theirs}
	held = {}

	def left(r):
		if r.name not in held:
			held[r.name] = stock_qty(r) if _rows_only else row_left(
				cancellation.doctype, original.name, r, exclude=cancellation.name, _doc_taken={}).left
		return held[r.name]

	claimed, pairs = {}, []
	for row in cancellation.get("items") or []:
		match = _linked(row, by_name, theirs)
		if match is None:
			want = stock_qty(row)
			same = [r for r in theirs if r.item_code == row.item_code]
			if same:
				match = min(same, key=lambda r: (
					not _same_place(r, row),
					flt(left(r) - claimed.get(r.name, 0.0) - want, 6) != 0,
					r.idx != row.idx,
					flt(left(r) - claimed.get(r.name, 0.0) - want, 6) < 0,
					r.idx,
				))
		if match is not None:
			claimed[match.name] = claimed.get(match.name, 0.0) + stock_qty(row)
		pairs.append((row, match))
	return pairs


def original_row_of(cancellation, detail):
	"""The name of the original's row the Cancellation's row `detail` takes
	back, or None (the kernels ask)."""
	if not cancellation.get("cancellation_against") or not frappe.db.exists(
			cancellation.doctype, cancellation.cancellation_against):
		return None
	# read once per posting: the pairing leaves this document's own
	# reversals out, so the rows it posts first do not move it
	key = tuple((r.name, stock_qty(r)) for r in cancellation.get("items") or [])
	cached = cancellation.flags.get("original_rows")
	if not cached or cached[0] != key:
		cached = (key, {row.name: (theirs.name if theirs is not None else None)
			for row, theirs in original_rows(cancellation)})
		cancellation.flags.original_rows = cached
	return cached[1].get(detail)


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


def _same_place(theirs, row):
	fields = ("s_warehouse", "t_warehouse") if row.doctype == "Stock Entry Detail" else ("warehouse",)
	return all((theirs.get(f) or None) == (row.get(f) or None) for f in fields)


def validate_cancellation_quantities(doc, method=None):
	"""validate: a Cancellation row takes back at most what of its original
	row is still unreversed (W11 F3: an issue of 4 whose Cancellation row was
	edited to 6 put 6 back, 2 of them from nothing, and credited the issue's
	account 60 for a charge of 40). Refused before anything posts, for both
	methods; the kernels pair the rows the same way (original_rows)."""
	if not doc.get("is_cancellation") or not doc.get("cancellation_against") or doc.doctype not in QUANTITY_DOCTYPES:
		return
	if not frappe.db.exists(doc.doctype, doc.cancellation_against):
		return
	original = frappe.get_doc(doc.doctype, doc.cancellation_against)
	wanted = {}
	for row, theirs in original_rows(doc, original):
		if theirs is None or not stock_qty(row):
			continue
		w = wanted.setdefault(theirs.name, frappe._dict(theirs=theirs, qty=0.0, rows=[]))
		w.qty += stock_qty(row)
		w.rows.append(row)
	by = None
	for w in wanted.values():
		state = row_left(doc.doctype, original.name, w.theirs, exclude=doc.name)
		if flt(w.qty - state.left, 6) <= 0:
			continue
		if by is None:
			by = [c.name for c in _cancellations(doc.doctype, original.name, exclude=doc.name)]
		rows = ", ".join(str(r.idx) for r in w.rows)
		uom = w.theirs.get("stock_uom") or ""
		earlier = _(" ({0} already taken back by {1})").format(
			frappe.bold(_n(state.taken)), ", ".join(by)) if state.taken and by else ""
		frappe.throw(
			_("Row {0} of this Cancellation takes back {1} {2} of {3}, but row {4} of {5} has {6} of its {7} {2} left "
				"to take back{8}. A Cancellation takes back at most what is left of the row it cancels: set the row to "
				"{9} or less.").format(
				rows, frappe.bold(_n(w.qty)), uom, w.theirs.item_code, w.theirs.idx, original.name,
				frappe.bold(_n(state.left)), _n(state.qty), earlier, _n(state.left)),
			title=_("More Than the Original"),
		)


def can_take_back(doctype, name):
	"""Can a Cancellation of `name` be made now? None stands (a draft
	included), or, for a document taken back in part, something of it is
	left (the platform's Create Cancellation offer asks)."""
	earlier = _cancellations(doctype, name, include_drafts=True)
	if not earlier:
		return True
	if any(c.docstatus == 0 for c in earlier) or doctype not in PARTIAL_DOCTYPES:
		return False
	original = frappe.get_doc(doctype, name)
	taken = _taken_by_rows(doctype, name)
	return any(row_left(doctype, name, r, _doc_taken=taken).left for r in original.get("items") or []
		if r.get("item_code"))


def _trim_to_what_is_left(cancellation, original, earlier):
	"""A further Cancellation offers what is left of each row: a row with
	nothing left goes, a row taken back in part keeps the rest. Refused
	when nothing is left at all."""
	taken = _taken_by_rows(original.doctype, original.name)
	keep = []
	for row, theirs in original_rows(cancellation, original):
		if theirs is None:
			keep.append(row)
			continue
		left = row_left(original.doctype, original.name, theirs, _doc_taken=taken).left
		want = stock_qty(row)
		if not left:
			continue
		if want and flt(want - left, 6) > 0:
			factor = left / want
			for f in QTY_FIELDS:
				if row.meta.has_field(f) and flt(row.get(f)):
					row.set(f, flt(flt(row.get(f)) * factor, row.precision(f) or 6))
		keep.append(row)
	if not any(r.get("item_code") for r in keep):
		frappe.throw(
			_("Everything of {0} has been taken back by {1}: there is nothing left to cancel.").format(
				original.name, ", ".join(earlier)),
			title=_("Double Reversal Blocked"),
		)
	cancellation.set("items", keep)
