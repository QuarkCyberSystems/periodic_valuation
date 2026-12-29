# Copyright (c) 2026, Quark Cyber Systems
# License: GNU General Public License v3. See license.txt

"""Keep a Cancellation document's displayed rate equal to the original's.

`make_cancellation` copies the source document, so the reversal starts with the
original rates. ERPNext's Stock Entry then recalculates them: `validate()` calls
`calculate_rate_and_amount(reset_outgoing_rate=True)`, and
`set_rate_for_outgoing_items` overwrites `basic_rate` on every row carrying an
`s_warehouse` with `get_incoming_rate()` - i.e. the valuation at *reversal* time.

The result is a document whose face contradicts its own posting: the client's
MAT-STE-2026-00029 reversed a 79,411.76 issue while displaying 102,500.00,
because the moving average had moved from 158.82 to 205 in between
(WA-0003-01 item 5).

The design is explicit that a reversal is measured at the original basis -
"a referenced reversal always uses the original STD; a current-date posting at
today's STD is not a reversal", and Sett-Reverse rows are "exact mirrors of the
rows they cancel". MAP UAT TC-D2 likewise expects the balance to move by "the
receipt's original value".

This is display-only: the kernel never reads `basic_rate` (valuation flows from
the IVE/IPB path), which is why the GL was already correct. Restoring the rate
makes the paperwork agree with the ledger: each row's amount is its restored
basic amount and its share of the Additional Costs, as core states it.

Runs as a `validate` doc_event, so it re-applies on every save - ERPNext
recalculates on each validate, and doc_events run after the controller method.
"""

import frappe
from frappe.utils import flt

from qcs_platform.core.reversal import is_cancellation


def restore_original_rates(doc, method=None):
	if doc.doctype != "Stock Entry":
		# Only Stock Entry re-derives its rate from live valuation. Purchase
		# Receipt / Delivery Note carry the transacted price, which copy_doc
		# already preserves.
		return
	# A validate row: the platform's pair guard, a "*" before_validate row,
	# has refused any document carrying the pair that is no mirror (frappe
	# runs the whole before_validate event before validate), so the pair is
	# a mirror's and its original exists and is submitted.
	if not is_cancellation(doc):
		return
	original = frappe.get_doc(doc.doctype, doc.cancellation_against)

	# each row's own original row, paired as the kernels pair it (a further
	# Cancellation leaves out the rows already taken back, so the positions
	# no longer line up)
	from periodic_valuation.periodic_moving_average.cancellation import original_rows

	restored = False
	for row, src in original_rows(doc, original):
		if not src:
			continue
		if flt(row.basic_rate) == flt(src.basic_rate):
			continue
		row.basic_rate = flt(src.basic_rate)
		row.basic_amount = flt(flt(row.transfer_qty or row.qty) * flt(src.basic_rate),
			row.precision("basic_amount"))
		restored = True
	if restored:
		_restate_amounts(doc)


def _restate_amounts(doc):
	"""Each row's amount and valuation rate as core states them - the basic
	amount and the row's share of the Additional Costs - on the restored
	basic amounts: a receiving row shows what it posts, not its basic amount
	alone (a Repack's product of 1 read 20.00 where 36.67 is posted). Core
	spread the costs before the rates were restored, and the platform has
	turned them since (they read negative), so they are spread again here,
	as core spreads them (StockEntry.distribute_additional_costs)."""
	receives = (lambda r: r.is_finished_item) if doc.purpose in ("Repack", "Manufacture") else (lambda r: r.t_warehouse)
	costs = abs(flt(doc.get("total_additional_costs")))
	basic = sum(flt(r.basic_amount) for r in doc.items if receives(r))
	for row in doc.items:
		share = flt(row.basic_amount) / basic * costs if basic and receives(row) else 0.0
		row.additional_cost = share
		if row.meta.has_field("amount"):
			row.amount = flt(flt(row.basic_amount) + share, row.precision("amount"))
		if row.meta.has_field("valuation_rate") and flt(row.transfer_qty or row.qty):
			row.valuation_rate = flt(row.basic_rate) + share / flt(row.transfer_qty or row.qty)
