# Copyright (c) 2026, Quark Cyber Systems
# License: GNU General Public License v3. See license.txt

"""Standard Cost Estimate - single-level BOM roll-up feeding the cost-version
catalog. Multi-level roll-up is out of scope in this release (OI-3)."""

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import flt, now_datetime


class StandardCostEstimate(Document):
	def validate(self):
		if self.is_new():
			return
		old_status = frappe.db.get_value(self.doctype, self.name, "status")
		if old_status in ("MARKED", "RELEASED") and not self.flags.via_sce_flow:
			frappe.throw(
				_("A {0} estimate is locked. Create a new estimate to re-cost.").format(old_status),
				title=_("Immutable"),
			)

	@frappe.whitelist()
	def calculate(self):
		"""Explode the BOM one level and price each component."""
		if self.status in ("MARKED", "RELEASED"):
			frappe.throw(_("A {0} estimate is locked. Create a new estimate to re-cost.").format(self.status))
		# a costing variant supplies the assumptions the estimate leaves blank
		# (DR-43): overhead % and the rate source of BOM-exploded components
		variant = None
		if self.costing_variant:
			variant = frappe.get_cached_doc("Standard Cost Costing Variant", self.costing_variant)
			if variant.disabled:
				frappe.throw(_("Costing Variant {0} is disabled.").format(self.costing_variant))
			if variant.company != self.company:
				frappe.throw(_("Costing Variant {0} belongs to {1}.").format(self.costing_variant, variant.company))
			if not flt(self.overhead_percent):
				self.overhead_percent = flt(variant.overhead_percent)
		if self.bom and not self.components:
			bom = frappe.get_doc("BOM", self.bom)
			for row in bom.items:
				self.append("components", {
					"item_code": row.item_code,
					"qty": flt(row.qty) / flt(bom.quantity or 1),
					"rate_source": (variant and variant.default_rate_source) or "LEAF_STD",
				})
		if not self.components:
			frappe.throw(_("Add components or link a BOM first."))
		for row in self.components:
			if not row.rate_source:
				row.rate_source = (variant and variant.default_rate_source) or "LEAF_STD"

		from periodic_valuation.periodic_standard_cost.engine import get_active_standard_cost

		total = 0.0
		target_date = f"{self.valid_from_year}-{self.valid_from_month:02d}-01"
		for row in self.components:
			if row.rate_source == "LEAF_STD":
				from erpnext.stock.utils import get_valuation_method

				if get_valuation_method(row.item_code, self.company) == "Periodic Standard Cost":
					scv = get_active_standard_cost(self.company, row.item_code, None, target_date)
					row.rate = flt(scv.standard_cost)
				else:
					row.rate = flt(frappe.get_cached_value("Item", row.item_code, "valuation_rate"))
			elif row.rate_source == "VALUATION_RATE":
				row.rate = flt(frappe.get_cached_value("Item", row.item_code, "valuation_rate"))
			if not flt(row.rate):
				frappe.throw(_("Row {0}: no rate resolvable for {1}.").format(row.idx, row.item_code))
			row.amount = flt(flt(row.qty) * flt(row.rate), 2)
			total += row.amount

		self.material_cost = flt(total, 2)
		self.overhead_amount = flt(total * flt(self.overhead_percent) / 100, 2)
		self.standard_cost = flt(self.material_cost + self.overhead_amount, 6)
		self.status = "CALCULATED"
		self.flags.via_sce_flow = True
		self.save(ignore_permissions=True)
		return self.standard_cost

	@frappe.whitelist()
	def mark(self):
		"""Lock the calculation for approval (plan lifecycle: CALCULATED -> MARKED)."""
		if self.status != "CALCULATED":
			frappe.throw(_("Calculate the estimate first."))
		self.db_set({"status": "MARKED", "marked_by": frappe.session.user,
			"marked_on": now_datetime()})
		return self.name

	@frappe.whitelist()
	def release(self):
		"""Create and release the resulting Item Standard Cost Version."""
		if self.status != "MARKED":
			frappe.throw(_("Mark the estimate first (Calculate -> Mark -> Release)."))

		from periodic_valuation.periodic_standard_cost.engine import get_std_setting

		if get_std_setting(self.company, "mark_release_separation_required") \
				and self.marked_by == frappe.session.user:
			frappe.throw(
				_("Segregation of duties: {0} marked this estimate and cannot also release it.").format(
					self.marked_by
				),
				title=_("Approval Required"),
			)
		scv = frappe.get_doc({
			"doctype": "Item Standard Cost Version", "company": self.company,
			# an item valued per warehouse takes its cost per warehouse
			# (TSK-2026-01150); the version refuses a blank one for it
			"item_code": self.item_code, "warehouse": self.get("warehouse"),
			"valid_from_year": self.valid_from_year,
			"valid_from_month": self.valid_from_month, "standard_cost": self.standard_cost,
			"source_type": "SCE", "remarks": _("Released from {0}").format(self.name),
		})
		scv.insert(ignore_permissions=True)
		scv.release()
		self.db_set({"status": "RELEASED", "cost_version": scv.name})
		return scv.name
