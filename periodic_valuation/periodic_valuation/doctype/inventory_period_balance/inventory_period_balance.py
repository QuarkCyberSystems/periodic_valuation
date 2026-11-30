# Copyright (c) 2026, Quark Cyber Systems
# License: GNU General Public License v3. See license.txt

import frappe
from frappe import _
from frappe.model.document import Document

from periodic_valuation.shared.immutable import KERNEL_FLAG, kernel_only_insert


class InventoryPeriodBalance(Document):
	"""Maintained by the posting kernel. Who may insert is this app's rule
	(below); that a row never changes by hand and never deletes is the
	platform's - registered in platform.py as a ledger doctype whose
	`rows_may_change` is the kernel flag."""

	def before_insert(self):
		kernel_only_insert(self)
		self.valuation_method = balance_valuation_method(self.item_code, self.company)

	def validate(self):
		self.validate_unique_scope()
		self.validate_opening_fixed()
		self.set_revaluation_split()

	def set_revaluation_split(self):
		"""Standard cost: Reval Value split into beginning balance, receipts,
		issues and the rest, kept in step with every save (client ticket
		TSK-2026-01155). Display only."""
		if self.valuation_method != "Periodic Standard Cost" or not self.period_year:
			return
		from periodic_valuation.periodic_standard_cost.engine import revaluation_split

		self.update(revaluation_split(self.company, self.item_code, self.warehouse,
			self.period_year, self.period_month, self.reval_value))

	def validate_opening_fixed(self):
		"""Opening is fixed when the row is created and never changes (DR-68;
		consolidated design, Apr-22 decision 3); a later posting into an
		earlier month appends to Carryover. Only the sanctioned repair (DR-68
		data repair) may set it, under its own flag."""
		if self.is_new() or self.flags.allow_opening_repair:
			return
		before = frappe.db.get_value("Inventory Period Balance", self.name,
			["opening_qty", "opening_value"], as_dict=True)
		if before and (round(float(before.opening_qty or 0), 6) != round(float(self.opening_qty or 0), 6)
				or round(float(before.opening_value or 0), 2) != round(float(self.opening_value or 0), 2)):
			frappe.throw(
				_("The opening of {0} is fixed when the period opens. A later posting into an earlier month goes to Carryover.").format(self.name),
				title=_("Opening Is Fixed"),
			)

	def validate_unique_scope(self):
		filters = {
			"company": self.company,
			"item_code": self.item_code,
			"warehouse": self.warehouse or "",
			"period_year": self.period_year,
			"period_month": self.period_month,
			"name": ("!=", self.name),
		}
		if frappe.db.exists("Inventory Period Balance", filters):
			frappe.throw(
				_("Inventory Period Balance already exists for {0} / {1} / {2}-{3}.").format(
					self.item_code, self.warehouse or self.company, self.period_year, self.period_month
				),
				title=_("Duplicate Period Balance"),
			)

	def on_update(self):
		# Mutable only through the kernel (buckets), never by hand. Opening is
		# fixed forever; the kernel appends backdated deltas to carryover_*.
		if self.is_new() or self.flags.in_insert:
			return
		if not frappe.flags.get(KERNEL_FLAG):
			frappe.throw(
				_("Inventory Period Balance is maintained by the posting kernel and cannot be edited manually."),
				title=_("Immutable Ledger"),
			)

	@property
	def effective_opening_qty(self):
		return (self.opening_qty or 0) + (self.carryover_qty or 0)

	@property
	def effective_opening_value(self):
		return (self.opening_value or 0) + (self.carryover_value or 0)

	@frappe.whitelist()
	def settlement_state(self):
		"""What the form needs to offer 'Settle This Item' (DR-47): rendered
		from the server's own predicates, not re-derived on the client."""
		from periodic_valuation.periodic_standard_cost.engine import StdEngine

		self.check_permission("read")
		is_std = frappe.get_cached_value("Item", self.item_code, "valuation_method") == "Periodic Standard Cost"
		status = frappe.db.get_value("Inventory Period", {"company": self.company,
			"period_year": self.period_year, "period_month": self.period_month}, "status")
		settled = False
		if is_std:
			settled = StdEngine(self.company, self.item_code, self.warehouse or None).is_period_locked(
				self.period_year, self.period_month)
		# Settle This Item is offered for the previous-open month only (DR-69)
		return {"is_std": is_std, "postable": status == "PREV_OPEN_UNSETTLED",
			"period_status": status, "settled": settled}


def balance_valuation_method(item_code, company):
	"""The method a balance row belongs to. Standard Cost rows reuse the
	unit-value column for the active standard cost (kernel), so the row has
	to say which it is — the form and list read it (client ticket STD-001,
	28/09: STD balances were headed "Moving Average Price"). An item's
	method is fixed for its lifetime, so the stamp never goes stale."""
	from erpnext.stock.utils import get_valuation_method

	return get_valuation_method(item_code, company)

