# Copyright (c) 2026, Quark Cyber Systems
# License: GNU General Public License v3. See license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import flt

from periodic_valuation.periodic_standard_cost.engine import StdEngine, get_active_standard_cost


class InventoryPeriodSettlementRun(Document):
	"""Batch STD settlement for one period across every scope with activity."""

	def validate(self):
		from periodic_valuation.periodic_standard_cost.engine import assert_month_settleable

		assert_month_settleable(self.company, self.period_year, self.period_month)
		if not (1 <= (self.period_month or 0) <= 12):
			frappe.throw(_("Period Month must be 1-12."))
		if self.item_code:
			method, includes_wh, group = frappe.db.get_value("Item", self.item_code,
				["valuation_method", "valuation_includes_warehouse", "item_group"])
			if method != "Periodic Standard Cost":
				frappe.throw(_("{0} is not a Periodic Standard Cost item.").format(self.item_code))
			if self.warehouse and not includes_wh:
				frappe.throw(
					_("{0} is valued at company level, not per warehouse - clear the Warehouse; the run settles the item's single scope.").format(self.item_code),
					title=_("Company-Scope Item"),
				)
			if self.item_group:
				from frappe.utils.nestedset import get_descendants_of

				if group != self.item_group and group not in get_descendants_of("Item Group", self.item_group):
					frappe.throw(_("{0} is not in Item Group {1}. Use one filter or the other.").format(self.item_code, self.item_group))
		elif self.warehouse:
			frappe.throw(_("Choose the Item before narrowing to a Warehouse."))

	def on_submit(self):
		# optional scope filter (DR-47): settle one item, one warehouse scope or
		# one item group instead of the whole company - the settlement itself
		# was always per scope, this only narrows which scopes the run visits
		from periodic_valuation.periodic_standard_cost.kernel import std_scopes

		scopes = std_scopes(self.company, item_code=self.item_code, warehouse=self.warehouse,
			item_group=self.item_group)
		if not scopes and (self.item_code or self.item_group):
			frappe.throw(
				_("No Periodic Standard Cost activity found for the selected scope in {0}.").format(self.company),
				title=_("Nothing To Settle"),
			)
		settled, total_es, total_out = 0, 0.0, 0.0
		quiet, open_pools, failures = [], [], []
		month_label = f"{self.period_year}-{self.period_month:02d}"
		# per-scope failure isolation (m3): one scope's error must not abort
		# the whole monthly run - its writes roll back to a savepoint and the
		# remaining scopes still settle; failures land in Remarks.
		#
		# A scope with nothing to settle in the month (no stock to share a
		# variance over: beg + in <= 0, the engine's own rule, which the freeze
		# gate reads too) is passed over BEFORE its standard cost is looked up:
		# an item whose first movement is in a later month has no cost version
		# for this one and needs none (client ticket TSK-2026-01150, 07/12/2026:
		# a company-wide September run reported "No RELEASED Item Standard Cost
		# Version covers 2026-09-01" for every item first used in October).
		visited = set()
		for i, s in enumerate(scopes):
			# an item valued at company level has one scope however many
			# warehouses its events name: visit (and report) it once
			engine = StdEngine(self.company, s.item_code, s.warehouse)
			scope_key = (s.item_code, engine.warehouse or "")
			if scope_key in visited:
				continue
			visited.add(scope_key)
			key = f"{s.item_code}" + (f" @ {engine.warehouse}" if engine.warehouse else "")
			sp = f"sett_run_{i}"
			frappe.db.savepoint(sp)
			# a scope's caught error is reported once, in the run's summary and
			# Remarks - not also as a pop-up of its own
			messages = len(frappe.local.message_log)
			try:
				if engine.is_period_locked(self.period_year, self.period_month):
					continue
				if engine.settlement_basis(self.period_year, self.period_month) <= 0:
					pool = flt(engine.pool_ppv(self.period_year, self.period_month)
						+ engine.pool_rev(self.period_year, self.period_month), 2)
					quiet.append(key)
					if pool:
						open_pools.append(f"{key}: {frappe.format_value(pool, {'fieldtype': 'Currency'})}")
					continue
				scv = get_active_standard_cost(
					self.company, s.item_code, s.warehouse,
					f"{self.period_year}-{self.period_month:02d}-01",
				)
				sett = engine.close_period(
					year=self.period_year, month=self.period_month,
					sc=flt(scv.standard_cost), source=(self.doctype, self.name),
					settlement_run=self.name,
				)
				settled += 1
				total_es += flt(sett.es_var)
				total_out += flt(sett.out_var)
			except Exception as e:
				frappe.db.rollback(save_point=sp)
				del frappe.local.message_log[messages:]
				failures.append((key, frappe.utils.strip_html(str(e))))

		notes = [f"{key}: FAILED - {msg}" for key, msg in failures]
		if quiet:
			notes.append(_("Nothing to settle in {0} (no stock on hand or received): {1}").format(
				month_label, ", ".join(quiet)))
		if open_pools:
			notes.append(_("Their variance stays open and moves to the next month: {0}").format("; ".join(open_pools)))
		self.db_set({
			"status": "Completed", "scopes_settled": settled,
			"total_es_var": flt(total_es, 2), "total_out_var": flt(total_out, 2),
			"remarks": "\n".join(notes),
		})
		self._summarize(month_label, settled, quiet, open_pools, failures)

	def _summarize(self, month_label, settled, quiet, open_pools, failures):
		lines = [_("{0}: {1} scope(s) settled.").format(month_label, settled)]
		if quiet:
			lines.append(_("{0} scope(s) had nothing to settle (no stock on hand or received) and were passed over.").format(len(quiet)))
		if open_pools:
			lines.append(_("Of those, {0} carry a variance that stays open and moves to the next month - see Remarks.").format(len(open_pools)))
		if failures:
			lines.append(_("{0} scope(s) could not be settled - fix them and run again for those items:").format(len(failures)))
			lines.append("<ul>" + "".join(f"<li>{frappe.utils.escape_html(key)}: {frappe.utils.escape_html(msg)}</li>" for key, msg in failures) + "</ul>")
		frappe.msgprint("<br>".join(lines), title=_("Settlement Run {0}").format(self.name),
			indicator="orange" if failures else "green")

	def before_cancel(self):
		frappe.throw(
			_("Settlement runs cannot be cancelled. Use Sett-Reverse on individual settlements (previous month only)."),
			title=_("Immutable Ledger"),
		)
